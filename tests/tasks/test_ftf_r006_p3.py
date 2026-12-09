#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload,override"
"""FTF-R006-P3 -- approved immutable export: the checks that need no server.

The real-stack proof (argilla-server 2.8.0, PostgreSQL 16 as `sovra_app`, SeaweedFS, OpenBao) is
`tests/integration/test_argilla_review_export.py` (CI job `argilla-review-export-integration`).
This script pins, without I/O:

  A  the approval rule (`export.is_approved`): eligible accept and no eligible reject
  B  the exported line: canonical bytes, deterministic, provenance carried, refusals; and the
     round trip through the REAL FTF-0502 JSONL importer with `EXPORT_MAPPING_DOCUMENT` gives back
     the source record's normalized sha256 (prompt/completion, multi-turn with a system turn, and
     every canonical metadata name)
  C  the read digest: order-free, and sensitive to every field it binds
  D  the target / split rules (`target_verdict`, `locked_role_verdict`) over every purpose and
     role, from FTF-0519's own role map
  E  migration 0046: one Alembic head, chained on 0045; ENABLE + FORCE RLS, one tenant policy,
     grants (provenance INSERT-only) and both guard triggers, literally per table
  F  the store's outcome codes: verdicts end `failed`, outages stay `pending`, never both
Run: python3 tests/tasks/test_ftf_r006_p3.py
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import re
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_r006_p2 as P2T  # noqa: E402 -- P2's SQLite + fake-Argilla world
from packages.integrations.argilla import export as ex  # noqa: E402
from packages.integrations.argilla import review_mapping as rm  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from workers.data import import_common as ic  # noqa: E402
from workers.data.immutable_split_manifest import ROLE_PURPOSE  # noqa: E402
from workers.data.jsonl_importer import jsonl_events  # noqa: E402
from workers.data.quality_issue_engine import QualityBlockedError  # noqa: E402

import app.reviews.review_export_store as xstore  # noqa: E402
from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.dataset_quality_store import QualityReportNotFoundError  # noqa: E402
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    DatasetSourceAuthorizationError,
    DatasetSourceConnectionNotFoundError,
)
from app.datasets.dataset_upload_store import (  # noqa: E402
    DatasetNotFoundError,
    DatasetVersionConflictError,
    UploadSessionNotFoundError,
)
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint, S3Error  # noqa: E402

CID = "FTF-R006-P3"
FAILURES: list[str] = []
CHECKS = 0
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0046_review_exports.py"
# sha256 of the recorded upgrade + downgrade calls of 0046 (test H). Any change to the migration's
# DDL changes it; update it only together with a reviewed migration change.
MIGRATION_FINGERPRINT = "0fd82b7e5fe5c90209289e8d3705b8fab0b934a9d40527a22e7cfbbcb06295a8"


def check(section: str, description: str, condition: bool) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {section}: {description}")


def _events(data: bytes, mapping: ic.ImportMapping) -> list[object]:
    sha = hashlib.sha256(data).hexdigest()
    reader = ic.ChunkReader(
        iter([data]), expected_size=len(data), expected_sha256=sha, limits=ic.DEFAULT_LIMITS
    )
    return list(
        jsonl_events(reader, mapping, verified_content_type="application/jsonl", dataset_sha256=sha)
    )


def _accepted(data: bytes, mapping: ic.ImportMapping) -> list[dict[str, object]]:
    events = _events(data, mapping)
    if not all(isinstance(e, ic.AcceptedRecord) for e in events):
        return []
    return [e.candidate for e in events if isinstance(e, ic.AcceptedRecord)]


APPROVAL = ex.Approval(
    identity_id="11111111-1111-1111-1111-111111111111",
    argilla_user_id="22222222-2222-2222-2222-222222222222",
    argilla_response_id="33333333-3333-3333-3333-333333333333",
    response_sha256="a" * 64,
)
APPROVAL_2 = ex.Approval(
    identity_id="44444444-4444-4444-4444-444444444444",
    argilla_user_id="55555555-5555-5555-5555-555555555555",
    argilla_response_id="00000000-0000-0000-0000-000000000001",
    response_sha256="b" * 64,
)


def test_a_approval_rule() -> None:
    cases = [
        ([], False),
        ([("accept", True)], True),
        ([("reject", True)], False),
        ([("accept", False)], False),  # a revoked reviewer's accept alone never counts
        ([("accept", True), ("reject", True)], False),  # one eligible reject blocks
        ([("accept", True), ("reject", False)], True),  # an ineligible reject counts for nothing
        ([("accept", False), ("accept", True)], True),  # re-approved by an active reviewer
        ([("reject", False), ("accept", False)], False),
    ]
    for decisions, expected in cases:
        check("A", f"is_approved({decisions}) is {expected}", ex.is_approved(decisions) is expected)
    check("A", "a generator is consumed once, correctly", ex.is_approved(iter([("accept", True)])))


def _source(rows: list[dict[str, object]], mapping: ic.ImportMapping) -> list[dict[str, object]]:
    data = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
    return _accepted(data, mapping)


def test_b_line_and_round_trip() -> None:
    export_mapping = ic.mapping_from_object(dict(ex.EXPORT_MAPPING_DOCUMENT))
    check(
        "B",
        "the export mapping parses as an FTF-0502 messages mapping",
        export_mapping.shape == "messages",
    )
    check(
        "B",
        "EXPORT_MAPPING_SHA256 is the canonical digest of the mapping document",
        xstore.EXPORT_MAPPING_SHA256 == ex.canonical_sha256(ex.EXPORT_MAPPING_DOCUMENT),
    )
    pc = ic.mapping_from_object(
        {"shape": "prompt_completion", "prompt": {"key": "p"}, "completion": {"key": "c"}}
    )
    rich = ic.mapping_from_object(
        {
            "shape": "messages",
            "messages_pointer": "/m",
            "role_key": "r",
            "content_key": "t",
            "tool_calls_key": "calls",
            "tool_call_id_key": "call_id",
            "name_key": "n",
            "role_map": {"u": "user", "a": "assistant", "s": "system", "t": "tool"},
            "on_unmapped_message_keys": "reject",
            "group_key": {"key": "case"},
            "metadata": {name: {"key": name} for name in ex.METADATA_NAMES},
        }
    )
    metadata = {
        "consent": "granted",
        "event_timestamp": "2026-11-30T10:00:00Z",
        "language": "en",
        "quality_label": "gold",
        "source_record_id": "src-7",
        "task_category": "support",
    }
    rich_rows: list[dict[str, object]] = [
        {
            "case": "c-1",
            "m": [
                {"r": "s", "t": "be brief"},
                {"r": "u", "t": "weather in Riyadh? ü 中"},
                {"r": "a", "t": "31 degrees"},
                {"r": "u", "t": "thanks"},
                {"r": "a", "t": "you are welcome"},
            ],
            **metadata,
        }
    ]
    sources = _source([{"p": "q1", "c": "a1"}, {"p": "q2", "c": "a2"}], pc)
    sources += _source(rich_rows, rich)
    check("B", f"three source records were imported ({len(sources)})", len(sources) == 3)
    lines = []
    for index, candidate in enumerate(sources):
        content = candidate["content"]
        assert isinstance(content, dict)
        lines.append(
            ex.export_line(
                content=content,
                group_id=f"{index:064x}",
                record_id=f"rec:{index}",
                record_sha256=str(candidate["normalized_sha256"]),
                approvals=[APPROVAL, APPROVAL_2] if index == 2 else [APPROVAL],
            )
        )
    back = _accepted(b"".join(lines), export_mapping)
    check(
        "B",
        "every exported line re-imports through the real JSONL importer",
        len(back) == len(sources),
    )
    check(
        "B",
        "re-import gives back each record's normalized sha256 (multi-turn, metadata)",
        [c["normalized_sha256"] for c in back] == [c["normalized_sha256"] for c in sources],
    )
    check(
        "B",
        "the canonical metadata travels unchanged",
        len(back) == 3 and back[2]["content"]["metadata"] == metadata,  # type: ignore[index]
    )
    for index, line in enumerate(lines):
        document = json.loads(line)
        check(
            "B",
            "a line ends with exactly one newline",
            line.endswith(b"\n") and line.count(b"\n") == 1,
        )
        check(
            "B",
            "a line is canonical JSON (sorted keys, no whitespace, UTF-8)",
            line[:-1]
            == json.dumps(
                document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8"),
        )
        check("B", "the group id travels as group_key", document["group_key"] == f"{index:064x}")
        review = document["review"]
        check(
            "B",
            "the line names its Factory record and hash and the export schema",
            review["record_id"] == f"rec:{index}"
            and review["record_sha256"] == sources[index]["normalized_sha256"]
            and review["schema_version"] == ex.EXPORT_SCHEMA_VERSION,
        )
    two = json.loads(lines[2])["review"]["approvals"]
    check(
        "B",
        "every approval (identity, user, response id, hash) is carried, sorted by response id",
        [a["argilla_response_id"] for a in two]
        == sorted([APPROVAL.argilla_response_id, APPROVAL_2.argilla_response_id])
        and {(a["identity_id"], a["argilla_user_id"], a["response_sha256"]) for a in two}
        == {
            (APPROVAL.identity_id, APPROVAL.argilla_user_id, APPROVAL.response_sha256),
            (APPROVAL_2.identity_id, APPROVAL_2.argilla_user_id, APPROVAL_2.response_sha256),
        },
    )
    content = sources[0]["content"]
    assert isinstance(content, dict)
    kwargs = dict(content=content, group_id="0" * 64, record_id="r", record_sha256="1" * 64)
    check(
        "B",
        "equal input gives equal bytes; approval order does not matter",
        ex.export_line(**kwargs, approvals=[APPROVAL, APPROVAL_2])  # type: ignore[arg-type]
        == ex.export_line(**kwargs, approvals=[APPROVAL_2, APPROVAL]),  # type: ignore[arg-type]
    )
    for label, bad in (
        ("no approvals", dict(kwargs, approvals=[])),
        (
            "no messages",
            dict(kwargs, content={"messages": [], "metadata": {}}, approvals=[APPROVAL]),
        ),
        (
            "an unknown metadata name",
            dict(
                kwargs,
                content={"messages": content["messages"], "metadata": {"secret": "x"}},
                approvals=[APPROVAL],
            ),
        ),
        (
            "a non-text metadata value",
            dict(
                kwargs,
                content={"messages": content["messages"], "metadata": {"language": 3}},
                approvals=[APPROVAL],
            ),
        ),
    ):
        try:
            ex.export_line(**bad)  # type: ignore[arg-type]
            refused = False
        except ValueError:
            refused = True
        check("B", f"{label} is refused, never silently dropped", refused)


def _item(**overrides: object) -> ex.ReadItem:
    response = ex.ReadResponse(
        id="r-1", user_id="u-1", submitted=True, decision="accept", rationale_sha256="c" * 64
    )
    base: dict[str, object] = dict(
        record_id="d:0",
        record_sha256="d" * 64,
        argilla_record_id="a-0",
        status="pending",
        responses=(response,),
    )
    base.update(overrides)
    return ex.ReadItem(**base)  # type: ignore[arg-type]


def _digest(items: list[ex.ReadItem], approved: list[str], **overrides: str) -> str:
    args = dict(queue_id="q", queue_snapshot_sha256="e" * 64, argilla_dataset_id="ds")
    args.update(overrides)
    return ex.read_sha256(items=items, approved=approved, **args)


def test_c_read_digest() -> None:
    other = _item(record_id="d:1", argilla_record_id="a-1", responses=())
    base = _digest([_item(), other], ["d:0"])
    check("C", "the digest is order-free", base == _digest([other, _item()], ["d:0"]))
    response = _item().responses[0]
    variants = {
        "queue id": _digest([_item(), other], ["d:0"], queue_id="q2"),
        "queue snapshot": _digest([_item(), other], ["d:0"], queue_snapshot_sha256="f" * 64),
        "Argilla dataset": _digest([_item(), other], ["d:0"], argilla_dataset_id="ds2"),
        "approved set": _digest([_item(), other], ["d:0", "d:1"]),
        "record hash": _digest([_item(record_sha256="0" * 64), other], ["d:0"]),
        "Argilla record id": _digest([_item(argilla_record_id="a-9"), other], ["d:0"]),
        "item status": _digest([_item(status="drift"), other], ["d:0"]),
        "a missing item": _digest([_item()], ["d:0"]),
        "response id": _digest(
            [_item(responses=(ex.ReadResponse("r-2", "u-1", True, "accept", "c" * 64),)), other],
            ["d:0"],
        ),
        "response user": _digest(
            [_item(responses=(ex.ReadResponse("r-1", "u-2", True, "accept", "c" * 64),)), other],
            ["d:0"],
        ),
        "submitted flag": _digest(
            [_item(responses=(ex.ReadResponse("r-1", "u-1", False, "accept", "c" * 64),)), other],
            ["d:0"],
        ),
        "decision": _digest(
            [_item(responses=(ex.ReadResponse("r-1", "u-1", True, "reject", "c" * 64),)), other],
            ["d:0"],
        ),
        "rationale": _digest(
            [_item(responses=(ex.ReadResponse("r-1", "u-1", True, "accept", "0" * 64),)), other],
            ["d:0"],
        ),
        "an extra response": _digest(
            [
                _item(
                    responses=(response, ex.ReadResponse("r-0", "u-3", True, "accept", "c" * 64))
                ),
                other,
            ],
            ["d:0"],
        ),
    }
    for label, digest in variants.items():
        check("C", f"the digest changes with the {label}", digest != base)
    check("C", "the digest is 64 lowercase hex", re.fullmatch(r"[0-9a-f]{64}", base) is not None)


def test_d_split_rules() -> None:
    purposes = (
        "training",
        "validation",
        "candidate_development",
        "held_out_evaluation",
        "baseline_only",
        "Training",
    )
    free = {"training", "validation"}
    for source in ("training", "validation", "candidate_development"):
        for target in purposes:
            got = xstore.target_verdict(source, target)
            if target not in ("training", "validation", "candidate_development"):
                want = "target_purpose_refused"
            elif (source in free) == (target in free):
                want = None
            else:
                want = "split_role_conflict"
            check("D", f"target_verdict({source} -> {target}) is {want} ({got})", got == want)
    roles = tuple(ROLE_PURPOSE)
    check(
        "D",
        "FTF-0519's four roles",
        set(roles) == {"train", "validation", "development_eval", "final_qualification"},
    )
    for role in roles:
        for same in (True, False):
            for target in ("training", "validation", "candidate_development"):
                got = xstore.locked_role_verdict(role, same, target)
                if role == "final_qualification":
                    want = "sealed_content_refused"
                elif not same:
                    want = None
                elif (role == "development_eval") == (target == "candidate_development"):
                    want = None
                else:
                    want = "split_role_conflict"
                check(
                    "D",
                    f"locked_role_verdict({role}, same_project={same}, {target}) is {want} ({got})",
                    got == want,
                )
    check(
        "D",
        "an unknown locked role is treated as sealed",
        xstore.locked_role_verdict("heldout_test", False, "training") == "sealed_content_refused",
    )


def test_e_migration() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(ROOT / "apps" / "api" / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "apps" / "api" / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    check("E", f"one Alembic head ({heads})", len(heads) == 1)
    revision = script.get_revision("0046_review_exports")
    check(
        "E",
        "0046 chains on 0045_dataset_mappings_p7",
        revision is not None and revision.down_revision == "0045_dataset_mappings_p7",
    )
    source = MIGRATION.read_text(encoding="utf-8")
    for table in ("review_exports", "review_export_approvals"):
        check("E", f"{table}: ENABLE", f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in source)
        check("E", f"{table}: FORCE", f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in source)
        check(
            "E",
            f"{table}: one tenant policy on the tenant setting",
            source.count(f"CREATE POLICY tenant_isolation ON {table} FOR ALL") == 1,
        )
    check("E", "the policy is keyed on the tenant setting", "app.current_organization_id" in source)
    check(
        "E",
        "review_exports: SELECT, INSERT, UPDATE (guarded) only",
        'GRANT SELECT, INSERT, UPDATE ON review_exports TO "{APP_ROLE_NAME}"' in source,
    )
    check(
        "E",
        "review_export_approvals: SELECT, INSERT only",
        'GRANT SELECT, INSERT ON review_export_approvals TO "{APP_ROLE_NAME}"' in source
        and "UPDATE ON review_export_approvals" not in source,
    )
    check(
        "E",
        "no DELETE grant",
        re.search(r"GRANT [A-Z, ]*DELETE", source) is None and "GRANT ALL" not in source,
    )
    check(
        "E",
        "both guard triggers are created",
        "CREATE TRIGGER tr_review_exports_update_guard BEFORE UPDATE" in source
        and "CREATE TRIGGER tr_review_export_approvals_insert_guard BEFORE INSERT" in source,
    )
    check(
        "E",
        "the export carries the dataset lineage foreign key",
        "fk_review_exports_dataset_lineage" in source and '"datasets.verified_sha256"' in source,
    )
    check(
        "E",
        "a completed read is unique per purpose",
        "uq_review_exports_completed_read" in source and "status = 'completed'" in source,
    )


def test_f_codes() -> None:
    terminal, transient = xstore._TERMINAL, xstore._TRANSIENT
    check("F", "a code is a verdict or an outage, never both", not terminal & transient)
    check("F", "every stored code is a public code", (terminal | transient) <= xstore.CODES)
    check(
        "F",
        "outages stay pending (Law 17)",
        {"argilla_unavailable", "storage_unavailable"} <= transient,
    )
    check(
        "F",
        "drift, a changed source, sealed content and a duplicate end the export",
        {
            "export_source_drift",
            "export_source_changed",
            "sealed_content_refused",
            "duplicate_export",
            "review_item_drift",
        }
        <= terminal,
    )
    for code in xstore.CODES:
        check(
            "F",
            f"{code} fits the failure_code CHECK",
            re.fullmatch(r"[a-z][a-z_]{0,63}", code) is not None,
        )
    try:
        xstore.ReviewExportError("made_up")
        refused = False
    except ValueError:
        refused = True
    check("F", "an unknown code is refused", refused)


# ======================================================================== G: the store, end to end
# P2's SQLite + real-socket fake Argilla world (`test_ftf_r006_p2.Env`), plus an in-memory S3 that
# the REAL `verify_and_complete` reads back. The real-stack proof is the integration suite; this
# section makes every branch of `review_export_store.py` reachable by the mutation gate.

X_DDL = """
CREATE TABLE review_exports (
  id UUID PRIMARY KEY DEFAULT (gen_uuid()), organization_id UUID NOT NULL, project_id UUID NOT NULL,
  queue_id UUID NOT NULL, idempotency_key VARCHAR(128) NOT NULL, target_purpose VARCHAR(32) NOT NULL,
  target_dataset_name VARCHAR(200) NOT NULL, export_mapping_sha256 VARCHAR(64) NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'pending', failure_code VARCHAR(64), last_error VARCHAR(64),
  read_sha256 VARCHAR(64), content_sha256 VARCHAR(64), record_count INTEGER, upload_session_id UUID,
  dataset_id UUID, dataset_version INTEGER, created_by VARCHAR(200) NOT NULL, updated_at TEXT,
  completed_at TEXT, UNIQUE (organization_id, queue_id, idempotency_key));
CREATE UNIQUE INDEX uq_review_exports_completed_read ON review_exports
  (organization_id, queue_id, target_purpose, read_sha256) WHERE status = 'completed';
CREATE TABLE review_export_approvals (
  id UUID PRIMARY KEY DEFAULT (gen_uuid()), organization_id UUID NOT NULL, export_id UUID NOT NULL,
  queue_id UUID NOT NULL, item_id UUID NOT NULL, response_id UUID NOT NULL, identity_id UUID NOT NULL,
  record_id VARCHAR(300) NOT NULL, record_sha256 VARCHAR(64) NOT NULL, line_position INTEGER NOT NULL,
  line_sha256 VARCHAR(64) NOT NULL, decision VARCHAR(16) NOT NULL, response_sha256 VARCHAR(64) NOT NULL,
  argilla_response_id VARCHAR(36) NOT NULL, argilla_user_id VARCHAR(36) NOT NULL,
  UNIQUE (export_id, response_id));
CREATE TABLE x_datasets (
  id UUID PRIMARY KEY, project_id UUID NOT NULL, name VARCHAR(200) NOT NULL,
  purpose VARCHAR(32) NOT NULL, version INTEGER NOT NULL, verified_sha256 VARCHAR(64) NOT NULL,
  upload_session_id UUID NOT NULL, UNIQUE (project_id, name, version));
CREATE TABLE x_sessions (
  id UUID PRIMARY KEY, connection_id UUID NOT NULL, purpose VARCHAR(32) NOT NULL,
  object_key VARCHAR(512) NOT NULL, size INTEGER NOT NULL, sha VARCHAR(64) NOT NULL,
  status VARCHAR(16) NOT NULL);
CREATE TABLE dataset_split_assignments (
  manifest_id UUID NOT NULL, organization_id UUID NOT NULL, role VARCHAR(24) NOT NULL,
  normalized_sha256 VARCHAR(64) NOT NULL);
ALTER TABLE dataset_split_manifests ADD COLUMN project_id UUID;
"""


class MemoryS3:
    """The S3 surface `verify_and_complete` and `abort_upload` use, in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_error: BaseException | None = None
        self.corrupt: bytes | None = None
        self.head_error: BaseException | None = None
        self.head_calls = 0
        self.delete_error: BaseException | None = None
        self.deleted: list[str] = []

    def put_object(self, bucket: str, key: str, body: bytes, **_: Any) -> dict[str, str]:
        if self.put_error is not None:
            raise self.put_error
        self.objects[key] = self.corrupt if self.corrupt is not None else body
        return {"etag": "e", "version_id": "", "status": "200"}

    def list_multipart_uploads(self, bucket: str, *, prefix: str) -> list[dict[str, str]]:
        return []

    def head_object(self, bucket: str, key: str) -> dict[str, str]:
        self.head_calls += 1
        if self.head_error is not None:
            raise self.head_error
        if key not in self.objects:
            raise S3Error(404, "NoSuchKey", "missing")
        return {"content-length": str(len(self.objects[key]))}

    def stream_object_windows(
        self, bucket: str, key: str, *, chunk_size: int = 1 << 20, **_kw: Any
    ) -> Any:
        # FTF-0501-F4: finalize reads in windows; the same object
        return self.stream_object(bucket, key, chunk_size=chunk_size)

    def stream_object(self, bucket: str, key: str, *, chunk_size: int = 1 << 20) -> Any:
        data = self.objects[key]
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    def delete_object(self, bucket: str, key: str) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(key)
        self.objects.pop(key, None)


@dataclasses.dataclass(frozen=True)
class MemorySettings(UploadStorageSettings):
    memory: Any = None

    def client(self) -> Any:
        return self.memory


def _sql_for_sqlite(sql: str, params: Any) -> tuple[str, Any]:
    for lock in (" FOR UPDATE NOWAIT", " FOR UPDATE", " FOR SHARE OF r, i", " FOR SHARE OF m, i"):
        sql = sql.replace(lock, "")
    sql = sql.replace(" FOR SHARE", "")
    if "= ANY(:hashes)" in sql:
        sql = sql.replace("= ANY(:hashes)", "IN (SELECT value FROM json_each(:hashes))")
        params = dict(params, hashes=json.dumps(list(params["hashes"])))
    return sql, params


class XEnv(P2T.Env):
    """P2's world plus the export's own collaborators, substituted by name in
    `review_export_store` (the P2 convention): the dataset row, upload session and grant come
    from `self`, and the bytes go to `MemoryS3` through the real verifier."""

    _NAMES = (
        "execute_tenant_scoped",
        "tenant_scoped_session",
        "get_dataset",
        "get_upload_session",
        "authorize_dataset_source_purpose",
        "excluded_batch_positions",
        "create_upload_session",
        "record_upload_verified_and_create_dataset",
        "write_audit_event",
        "load_resolved_quality_report",
        "assert_clear_for_split",
        "assert_clear_for_training",
    )

    def __init__(self, records: int = 4, **kwargs: Any) -> None:
        super().__init__(records, **kwargs)
        dbapi: Any = self.engine.raw_connection().driver_connection
        dbapi.executescript(X_DDL)
        self.s3 = MemoryS3()
        self.settings = MemorySettings(
            endpoint=S3Endpoint("http", "s3.invalid", 9, "us-east-1"),
            credentials=S3Credentials("a", "b"),
            bucket="exports",
            memory=self.s3,
        )
        self.connection_id = uuid.uuid4()
        self.allowed = {"training", "validation", "candidate_development"}
        self.connection_missing = False
        self.session_missing = False
        self.finalize_error: BaseException | None = None
        self.lock_busy = False
        self.session_create_error: BaseException | None = None
        self.on_lock: Any = None
        self.lock_error_state: str | None = "55P03"
        self.after_first_list: Any = None
        self.x_audits: list[dict[str, Any]] = []
        self.x_statements: list[str] = []
        # P5b (Section 78.4 revalidation): each report load takes the next verdict ("clear",
        # "split", "training" -- the assert that refuses -- or "missing"); empty means clear.
        self.x_quality_plan: list[str] = []
        self.x_quality_calls: list[str] = []
        self._x_saved = {n: getattr(xstore, n) for n in self._NAMES}
        env = self

        def passthrough(session: Any, organization_id: Any, statement: Any, params: Any = None):
            if organization_id != env.org:
                raise AssertionError("a statement was scoped to the wrong organization")
            raw = statement.text if hasattr(statement, "text") else str(statement)
            env.x_statements.append(raw)
            if env.on_lock is not None and "FOR UPDATE NOWAIT" in raw:
                hook, env.on_lock = env.on_lock, None
                hook(session)
            if env.lock_busy and "FOR UPDATE NOWAIT" in raw:
                orig = SimpleNamespace(sqlstate=env.lock_error_state)
                raise OperationalError(raw, {}, orig)  # type: ignore[arg-type]
            sql, bound = _sql_for_sqlite(raw, params or {})
            return session.execute(text(sql), bound)

        def get_dataset(session: Any, context: Any, **kw: Any) -> Any:
            if env.not_found:
                raise DatasetNotFoundError("missing")
            check("G", "the export asks for held-out datasets too", kw["include_held_out"] is True)
            return SimpleNamespace(purpose=env.purpose, upload_session_id=uuid.uuid4())

        def get_upload_session(session: Any, context: Any, project_id: Any, sid: Any) -> Any:
            if env.session_missing:
                raise UploadSessionNotFoundError("missing")
            return SimpleNamespace(dataset_source_connection_id=env.connection_id)

        def authorize(session: Any, context: Any, project_id: Any, conn: Any, purpose: str) -> Any:
            check(
                "G",
                "the grant is checked on the source's own connection",
                conn == env.connection_id,
            )
            if env.connection_missing:
                raise DatasetSourceConnectionNotFoundError("missing")
            if purpose not in env.allowed:
                raise DatasetSourceAuthorizationError("not granted")
            return SimpleNamespace()

        def create_session(session: Any, context: Any, **kw: Any) -> Any:
            if env.session_create_error is not None:
                raise env.session_create_error
            authorize(session, context, kw["project_id"], kw["connection_id"], kw["purpose"])
            sid = uuid.uuid4()
            key = f"tenants/{env.org}/uploads/{sid}/source"
            session.execute(
                text(
                    "INSERT INTO x_sessions (id, connection_id, purpose, object_key, size, sha, "
                    "status) VALUES (:i, :c, :p, :k, :s, :h, 'open')"
                ),
                {
                    "i": sid,
                    "c": kw["connection_id"],
                    "p": kw["purpose"],
                    "k": key,
                    "s": kw["declared_size_bytes"],
                    "h": kw["declared_sha256"],
                },
            )
            check(
                "G",
                "the upload session declares exactly the exported bytes",
                kw["max_bytes"] == kw["declared_size_bytes"]
                and kw["declared_content_type"] == "application/jsonl",
            )
            return SimpleNamespace(
                id=sid,
                object_key=key,
                declared_size_bytes=kw["declared_size_bytes"],
                declared_sha256=kw["declared_sha256"],
                declared_content_type=kw["declared_content_type"],
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                declared_encoding="utf-8",
            )

        def finalize(session: Any, context: Any, **kw: Any) -> Any:
            if env.finalize_error is not None:
                raise env.finalize_error
            row = session.execute(
                text("SELECT purpose, size, sha FROM x_sessions WHERE id = :i"),
                {"i": kw["upload_session_id"]},
            ).one()
            check(
                "G",
                "the dataset is finalized with the verified values the session declared",
                (row[1], row[2]) == (kw["verified_size_bytes"], kw["verified_sha256"]),
            )
            latest = session.execute(
                text("SELECT max(version) FROM x_datasets WHERE project_id = :p AND name = :n"),
                {"p": kw["project_id"], "n": kw["dataset_name"]},
            ).scalar()
            dataset_id = uuid.uuid4()
            session.execute(
                text(
                    "INSERT INTO x_datasets (id, project_id, name, purpose, version, "
                    "verified_sha256, upload_session_id) VALUES (:i, :p, :n, :pu, :v, :s, :u)"
                ),
                {
                    "i": dataset_id,
                    "p": kw["project_id"],
                    "n": kw["dataset_name"],
                    "pu": row[0],
                    "v": (latest or 0) + 1,
                    "s": kw["verified_sha256"],
                    "u": kw["upload_session_id"],
                },
            )
            session.execute(
                text("UPDATE x_sessions SET status = 'verified' WHERE id = :i"),
                {"i": kw["upload_session_id"]},
            )
            return SimpleNamespace(id=dataset_id, version=(latest or 0) + 1)

        def load_report(session: Any, context: Any, **kw: Any) -> Any:
            check(
                "G",
                "the quality report is the source dataset's, held-out included",
                kw["include_held_out"] is True
                and context.organization_id == env.org
                and kw["project_id"] == env.project
                and kw["dataset_id"] == env.dataset_id,
            )
            verdict = env.x_quality_plan.pop(0) if env.x_quality_plan else "clear"
            env.x_quality_calls.append("load")
            if verdict == "missing":
                raise QualityReportNotFoundError("missing")
            return SimpleNamespace(verdict=verdict)

        def clear_for(kind: str) -> Any:
            def assert_clear(report: Any) -> None:
                env.x_quality_calls.append(kind)
                if report.verdict == kind:
                    raise QualityBlockedError(kind, ("issue-1",))

            return assert_clear

        xstore.load_resolved_quality_report = load_report
        xstore.assert_clear_for_split = clear_for("split")
        xstore.assert_clear_for_training = clear_for("training")
        xstore.execute_tenant_scoped = passthrough
        xstore.tenant_scoped_session = store_scoped(self)
        xstore.get_dataset = get_dataset
        xstore.get_upload_session = get_upload_session
        xstore.authorize_dataset_source_purpose = authorize
        xstore.excluded_batch_positions = lambda *a, **k: env.excluded
        xstore.create_upload_session = create_session
        xstore.record_upload_verified_and_create_dataset = finalize
        xstore.write_audit_event = lambda session, **kw: env.x_audits.append(kw)

    def close(self) -> None:
        for name, value in self._x_saved.items():
            setattr(xstore, name, value)
        super().close()

    def export(self, queue: Any, key: str = "k1", **overrides: Any) -> xstore.ReviewExportRecord:
        api = self.owner_api
        if self.after_first_list is not None:
            api = ChangingApi(self.owner_client.transport, self.after_first_list)
        kwargs: dict[str, Any] = dict(
            context=self.context,
            queue_id=queue.id,
            idempotency_key=key,
            target_purpose="training",
            dataset_name="reviewed",
            mapping=self.mapping,
            storage=DatasetObjectStorage(object(), "bucket"),
            upload_storage=self.settings,
            owner_api=api,
            actor_type="user",
            actor_id="exporter-1",
            request_id="req-export",
        )
        kwargs.update(overrides)
        return xstore.create_review_export(self.factory, **kwargs)

    def counts(self) -> tuple[int, ...]:
        return (
            self.sql("SELECT count(*) FROM review_exports")[0][0],
            self.sql("SELECT count(*) FROM review_export_approvals")[0][0],
            self.sql("SELECT count(*) FROM x_datasets")[0][0],
            self.sql("SELECT count(*) FROM x_sessions")[0][0],
            len(self.s3.objects),
        )

    def row(self, key: str) -> dict[str, Any]:
        found = self.sql(
            "SELECT status, failure_code, last_error, dataset_id, record_count, read_sha256 "
            "FROM review_exports WHERE idempotency_key = :k",
            k=key,
        )
        names = ("status", "failure_code", "last_error", "dataset_id", "record_count", "read")
        return dict(zip(names, found[0], strict=True)) if found else {}

    def approvals(self, export_id: Any) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for record_id, identity in self.sql(
            "SELECT record_id, identity_id FROM review_export_approvals WHERE export_id = :e",
            e=export_id,
        ):
            out.setdefault(record_id, set()).add(str(identity))
        return out


def store_scoped(env: Any) -> Any:
    @contextlib.contextmanager
    def scoped(session_factory: Any, organization_id: Any) -> Iterator[Any]:
        session = session_factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    return scoped


class ChangingApi(rm.ArgillaReviewApi):
    def __init__(self, transport: Any, change: Any) -> None:
        super().__init__(transport)
        self.change, self.calls = change, 0

    def list_records(self, dataset_id: str) -> Any:
        records = super().list_records(dataset_id)
        self.calls += 1
        if self.calls == 1:
            self.change()
        return records


@contextlib.contextmanager
def xenv(**kwargs: Any) -> Iterator[XEnv]:
    env = XEnv(**kwargs)
    try:
        yield env
    finally:
        env.close()


def xcode(fn: Any) -> str | None:
    try:
        fn()
    except xstore.ReviewExportError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001
        return f"unexpected:{type(exc).__name__}:{exc}"
    return None


def reviewed(env: XEnv, plan: dict[int, list[tuple[Any, str]]]) -> Any:
    queue = env.create()
    for position, answers in plan.items():
        for who, decision in answers:
            env.respond(queue.id, f"{env.dataset_id}:{position}", who, decision)
    return queue


def test_g_happy_path_and_replay() -> None:
    with xenv(records=5) as env:
        alice, bob = env.reviewer("alice"), env.reviewer("bob")
        queue = reviewed(
            env,
            {
                0: [(alice, "accept")],
                1: [(bob, "accept")],
                2: [(alice, "reject"), (bob, "accept")],
                4: [(alice, "accept"), (bob, "accept")],
            },
        )
        before = env.counts()
        done = env.export(queue)
        check(
            "G",
            f"completed with records 0, 1, 4 ({done})",
            done.status == "completed" and done.record_count == 3,
        )
        check(
            "G",
            "one export, four approvals, one dataset, one session, one object",
            env.counts()
            == (before[0] + 1, before[1] + 4, before[2] + 1, before[3] + 1, before[4] + 1),
        )
        rid = {p: f"{env.dataset_id}:{p}" for p in range(5)}
        a, b = str(alice.identity_id), str(bob.identity_id)
        check(
            "G",
            "provenance names exactly the approvers",
            env.approvals(done.id) == {rid[0]: {a}, rid[1]: {b}, rid[4]: {a, b}},
        )
        dataset = env.sql("SELECT purpose, name, version, verified_sha256 FROM x_datasets")[0]
        check(
            "G",
            "the dataset row is the target purpose, name, first version, content sha",
            tuple(dataset) == ("training", "reviewed", 1, done.content_sha256),
        )
        check(
            "G",
            "the export names that dataset",
            done.dataset_id is not None and done.dataset_version == 1,
        )
        body = next(iter(env.s3.objects.values()))
        check(
            "G",
            "the stored bytes are the content sha",
            hashlib.sha256(body).hexdigest() == done.content_sha256,
        )
        lines = [json.loads(line) for line in body.splitlines()]
        check(
            "G",
            "lines are in position order",
            [line["review"]["record_id"] for line in lines] == [rid[0], rid[1], rid[4]],
        )
        positions = env.sql(
            "SELECT record_id, line_position, line_sha256 FROM review_export_approvals ORDER BY line_position"
        )
        line_shas = [hashlib.sha256(line + b"\n").hexdigest() for line in body.splitlines()]
        check(
            "G",
            "each approval row carries its line's position and sha",
            all(line_shas[p] == s for _r, p, s in positions)
            and sorted({p for _r, p, _s in positions}) == [0, 1, 2],
        )
        items = {r[0]: r[1] for r in env.sql("SELECT record_id, record_sha256 FROM review_items")}
        back = _accepted(body, ic.mapping_from_object(dict(ex.EXPORT_MAPPING_DOCUMENT)))
        check(
            "G",
            "re-imported, each line gives back its queued normalized hash",
            [c["normalized_sha256"] for c in back] == [items[rid[p]] for p in (0, 1, 4)],
        )
        responses = {
            r[0]: r[1:]
            for r in env.sql(
                "SELECT r.id, r.response_sha256, r.argilla_response_id, i.argilla_user_id FROM review_responses r JOIN argilla_reviewer_identities i ON i.id = r.identity_id"
            )
        }
        stored = env.sql(
            "SELECT response_id, response_sha256, argilla_response_id, argilla_user_id, decision, record_sha256, record_id FROM review_export_approvals"
        )
        check(
            "G",
            "each approval row copies its response's hash, Argilla ids and the record hash",
            all(
                tuple(responses[s[0]]) == (s[1], s[2], s[3])
                and s[4] == "accept"
                and s[5] == items[s[6]]
                for s in stored
            ),
        )
        check(
            "G",
            "one completion audit, content-free",
            [a["action"] for a in env.x_audits] == ["review_export.completed"]
            and "question" not in json.dumps(env.x_audits, default=str),
        )
        audit = env.x_audits[0]
        check(
            "G",
            "the audit names the export, dataset, counts and hashes, by the actor",
            audit["resource_id"] == str(done.id)
            and audit["actor_id"] == "exporter-1"
            and audit["request_id"] == "req-export"
            and audit["details"]["dataset_id"] == str(done.dataset_id)
            and audit["details"]["record_count"] == 3
            and audit["details"]["read_sha256"] == done.read_sha256
            and audit["details"]["content_sha256"] == done.content_sha256
            and audit["details"]["target_purpose"] == "training"
            and audit["details"]["queue_id"] == str(queue.id),
        )
        calls, counts = len(env.server.review_calls), env.counts()
        again = env.export(queue)
        check(
            "G",
            "a replay returns the same export, writes nothing, calls nothing",
            again == done and env.counts() == counts and len(env.server.review_calls) == calls,
        )
        check(
            "G",
            "a reused key for another target is refused",
            xcode(lambda: env.export(queue, "k1", target_purpose="validation"))
            == "idempotency_key_reused",
        )
        check(
            "G",
            "a reused key for another name is refused",
            xcode(lambda: env.export(queue, "k1", dataset_name="other"))
            == "idempotency_key_reused",
        )
        check(
            "G",
            "the same read under a new key is duplicate_export",
            xcode(lambda: env.export(queue, "k2")) == "duplicate_export",
        )
        check(
            "G",
            "... visible as failed",
            env.row("k2")["status"] == "failed"
            and env.row("k2")["failure_code"] == "duplicate_export",
        )
        check(
            "G",
            "... with a failure audit",
            env.x_audits[-1]["action"] == "review_export.failed"
            and env.x_audits[-1]["details"] == {"failure_code": "duplicate_export"},
        )
        failed = env.export(queue, "k2")
        check(
            "G",
            "a failed key replays as that failed export",
            failed.status == "failed" and failed.failure_code == "duplicate_export",
        )
        other = env.export(queue, "k3", target_purpose="validation", dataset_name="reviewed-val")
        check(
            "G",
            "the same read into another purpose is a new export",
            other.status == "completed" and other.read_sha256 == done.read_sha256,
        )
        check(
            "G",
            "get_review_export reads it back",
            xstore.get_review_export(env.factory, context=env.context, export_id=done.id) == done,
        )
        check(
            "G",
            "an unknown export id is export_not_found",
            xcode(
                lambda: xstore.get_review_export(
                    env.factory, context=env.context, export_id=uuid.uuid4()
                )
            )
            == "export_not_found",
        )
        check(
            "G",
            "a non-uuid export id is invalid_request",
            xcode(lambda: xstore.get_review_export(env.factory, context=env.context, export_id="x"))
            == "invalid_request",
        )


def test_g_eligibility() -> None:
    with xenv(records=4) as env:
        alice, bob, carol = env.reviewer("alice"), env.reviewer("bob"), env.reviewer("carol")
        queue = reviewed(
            env,
            {
                0: [(alice, "accept")],
                1: [(alice, "accept"), (bob, "accept")],
                2: [(alice, "reject"), (bob, "accept")],
                3: [(carol, "accept")],
            },
        )
        rid = {p: f"{env.dataset_id}:{p}" for p in range(4)}
        first = env.export(queue, "before")
        check(
            "G", "before: records 0, 1, 3", set(env.approvals(first.id)) == {rid[0], rid[1], rid[3]}
        )
        # alice revoked (Argilla deletion still pending: her responses are still on the server)
        env.sql(
            "UPDATE argilla_reviewer_identities SET status = 'revoked' WHERE id = :i",
            i=alice.identity_id,
        )
        # carol's membership of the queue's scope removed
        env.sql(
            "UPDATE argilla_workspace_members SET status = 'revoked' WHERE identity_id = :i",
            i=carol.identity_id,
        )
        after = env.export(queue, "after")
        got = env.approvals(after.id)
        check(
            "G",
            f"after: alice's lone accept and carol's accept no longer count; alice's reject no longer blocks ({sorted(got)})",
            got == {rid[1]: {str(bob.identity_id)}, rid[2]: {str(bob.identity_id)}},
        )
        check(
            "G",
            "the earlier export still holds alice's provenance",
            env.approvals(first.id)[rid[0]] == {str(alice.identity_id)},
        )
        # alice's Argilla user deleted: her responses vanish on the server, the rows stay
        for response in list(env.server.responses.values()):
            if response["user_id"] == alice.user.id:
                del env.server.responses[response["id"]]
        env.sql(
            "UPDATE argilla_reviewer_identities SET argilla_user_deleted_at = 'x' WHERE id = :i",
            i=alice.identity_id,
        )
        env.respond(queue.id, rid[0], bob, "accept")
        again = env.export(queue, "again")
        check(
            "G",
            "with her user deleted it is not drift, and bob's re-approval brings record 0 back as bob's",
            env.approvals(again.id).get(rid[0]) == {str(bob.identity_id)}
            and again.status == "completed",
        )
        none = XEnv(records=2)
        try:
            dave = none.reviewer("dave")
            q = reviewed(none, {0: [(dave, "reject")]})
            check(
                "G",
                "nothing approved is no_approved_records",
                xcode(lambda: none.export(q)) == "no_approved_records",
            )
            check(
                "G",
                "... failed, nothing written",
                none.row("k1")["status"] == "failed" and none.counts()[1:] == (0, 0, 0, 0),
            )
        finally:
            none.close()


def test_g_refusals_write_nothing() -> None:
    with xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {0: [(bob, "accept")]})
        cases = [
            (
                "held_out target",
                dict(target_purpose="held_out_evaluation"),
                {},
                "target_purpose_refused",
            ),
            ("baseline target", dict(target_purpose="baseline_only"), {}, "target_purpose_refused"),
            ("a case variant", dict(target_purpose="Training"), {}, "target_purpose_refused"),
            (
                "free into pinned",
                dict(target_purpose="candidate_development"),
                {},
                "split_role_conflict",
            ),
            ("sealed source", {}, {"purpose": "held_out_evaluation"}, "sealed_purpose_refused"),
            (
                "pinned source into training",
                {},
                {"purpose": "candidate_development"},
                "split_role_conflict",
            ),
            ("source dataset gone", {}, {"not_found": True}, "dataset_not_found"),
            ("upload session gone", {}, {"session_missing": True}, "grant_changed"),
            ("connection gone", {}, {"connection_missing": True}, "grant_changed"),
            ("source purpose ungranted", {}, {"allowed": {"validation"}}, "grant_changed"),
            (
                "target purpose ungranted",
                dict(target_purpose="validation"),
                {"allowed": {"training"}},
                "purpose_not_granted",
            ),
            ("unknown queue", dict(queue_id=uuid.uuid4()), {}, "queue_not_found"),
            ("non-uuid queue", dict(queue_id="x"), {}, "invalid_request"),
            ("blank key", dict(idempotency_key=""), {}, "invalid_request"),
            ("padded name", dict(dataset_name=" n"), {}, "invalid_request"),
            ("long name", dict(dataset_name="n" * 201), {}, "invalid_request"),
            ("bad actor", dict(actor_id=""), {}, "invalid_request"),
            ("bad actor type", dict(actor_type="t" * 33), {}, "invalid_request"),
            ("bad request id", dict(request_id=""), {}, "invalid_request"),
            ("non-str purpose", dict(target_purpose=1), {}, "invalid_request"),
            ("bad mapping", dict(mapping=object()), {}, "invalid_request"),
            ("bad storage", dict(storage=object()), {}, "invalid_request"),
            ("bad upload storage", dict(upload_storage=object()), {}, "invalid_request"),
            ("bad api", dict(owner_api=object()), {}, "invalid_request"),
        ]
        for label, kwargs, state, code in cases:
            saved = {k: getattr(env, k) for k in state}
            for k, v in state.items():
                setattr(env, k, v)
            before, calls = env.counts(), len(env.server.review_calls)
            got = xcode(
                lambda kwargs=kwargs, label=label: env.export(queue, f"k-{label}", **kwargs)
            )
            for k, v in saved.items():
                setattr(env, k, v)
            check("G", f"{label}: {code} ({got})", got == code)
            check(
                "G",
                f"{label}: wrote nothing, called nothing",
                env.counts() == before and len(env.server.review_calls) == calls,
            )
        env.sql("UPDATE review_queues SET status = 'building'")
        check(
            "G",
            "a queue still building is queue_not_ready",
            xcode(lambda: env.export(queue, "k-building")) == "queue_not_ready",
        )
        env.sql("UPDATE review_queues SET status = 'ready', argilla_dataset_id = NULL")
        check(
            "G",
            "a queue with no Argilla dataset is queue_not_ready",
            xcode(lambda: env.export(queue, "k-nods")) == "queue_not_ready",
        )
        check("G", "neither wrote anything", env.counts()[0] == 0)


def test_g_drift_and_change() -> None:
    def scenario(label: str, act: Any, code: str, records: int = 3) -> None:
        with xenv(records=records) as env:
            bob = env.reviewer("bob")
            queue = reviewed(env, {p: [(bob, "accept")] for p in range(records)})
            act(env, queue, bob)
            before = env.counts()
            got = xcode(lambda: env.export(queue, "k"))
            check("G", f"{label}: {code} ({got})", got == code)
            row = env.row("k")
            check(
                "G",
                f"{label}: failed with that code, nothing else written",
                row.get("status") == "failed"
                and row.get("failure_code") == code
                and env.counts()[1:] == before[1:],
            )

    def edit(env: XEnv, queue: Any, bob: Any) -> None:
        record = env.server_record(f"{env.dataset_id}:1")
        env.server.records[record["id"]]["fields"][rm.FIELD_NAME] = "edited"

    def drop_response(env: XEnv, queue: Any, bob: Any) -> None:
        victim = next(r for r in env.server.responses.values())
        del env.server.responses[victim["id"]]

    def foreign(env: XEnv, queue: Any, bob: Any) -> None:
        env.owner_api.create_records(
            queue.argilla_dataset_id,
            [{"fields": {rm.FIELD_NAME: "f"}, "metadata": {}, "external_id": "foreign"}],
        )

    def drifted_item(env: XEnv, queue: Any, bob: Any) -> None:
        env.sql(
            "UPDATE review_items SET status = 'drift', drift_reason = 'record_missing' WHERE batch_position = 2"
        )

    def changed_bytes(env: XEnv, queue: Any, bob: Any) -> None:
        env.payload = P2T.jsonl(P2T.rows_n(2) + [{"prompt": "changed", "completion": "x"}])

    def excluded_changed(env: XEnv, queue: Any, bob: Any) -> None:
        env.excluded = (1,)

    def fewer_records(env: XEnv, queue: Any, bob: Any) -> None:
        env.payload = P2T.jsonl(P2T.rows_n(2))

    def unreadable_changed(env: XEnv, queue: Any, bob: Any) -> None:
        env.expected_sha_override = "0" * 64

    scenario("an Argilla-side edit", edit, "export_source_drift")
    scenario("a response missing on Argilla", drop_response, "export_source_drift")
    scenario("a record the Factory never queued", foreign, "export_source_drift")
    scenario("an item already in drift", drifted_item, "review_item_drift")
    scenario("source bytes giving another record", changed_bytes, "export_source_changed")
    scenario("source with fewer records", fewer_records, "export_source_changed")
    scenario("the excluded positions changed", excluded_changed, "export_source_changed")
    scenario("the source hash no longer verifies", unreadable_changed, "export_source_changed")

    with xenv(records=3) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {p: [(bob, "accept")] for p in range(3)})
        record = env.server_record(f"{env.dataset_id}:2")
        env.after_first_list = lambda: env.server.records[record["id"]]["fields"].__setitem__(
            rm.FIELD_NAME, "late edit"
        )
        before = env.counts()
        got = xcode(lambda: env.export(queue, "late"))
        check(
            "G",
            f"a record changed between read and write is export_source_changed ({got})",
            got == "export_source_changed",
        )
        check(
            "G",
            "... no dataset, no session, the object deleted",
            env.counts()[1:] == before[1:] and len(env.s3.deleted) == 1,
        )
    with xenv(records=3) as env:
        bob, eve = env.reviewer("bob"), env.reviewer("eve")
        queue = reviewed(env, {p: [(bob, "accept")] for p in range(3)})
        record = env.server_record(f"{env.dataset_id}:0")

        def late_response() -> None:
            late = str(uuid.uuid4())
            env.server.responses[late] = {
                "id": late,
                "record_id": record["id"],
                "user_id": eve.user.id,
                "values": {"decision": {"value": "accept"}},
                "status": "submitted",
            }

        env.after_first_list = late_response
        got = xcode(lambda: env.export(queue, "late-response"))
        check(
            "G",
            f"a response that lands between read and write is export_source_changed ({got})",
            got == "export_source_changed",
        )


def test_g_outages() -> None:
    with xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {0: [(bob, "accept")], 1: [(bob, "accept")]})
        env.server.healthy = False
        got = xcode(lambda: env.export(queue, "out"))
        env.server.healthy = True
        row = env.row("out")
        check(
            "G",
            f"Argilla down: argilla_unavailable, pending with last_error ({got}, {row})",
            got == "argilla_unavailable"
            and row["status"] == "pending"
            and row["last_error"] == "argilla_unavailable"
            and row["dataset_id"] is None,
        )
        check(
            "G",
            "an outage writes no audit and no dataset",
            env.x_audits == [] and env.counts()[1:] == (0, 0, 0, 0),
        )
        done = env.export(queue, "out")
        check(
            "G",
            "the same key resumes to completed and clears last_error",
            done.status == "completed" and done.last_error is None,
        )

        def storage_case(label: str, setup: Any, code: str, status: str) -> None:
            q2_env = XEnv(records=2)
            try:
                who = q2_env.reviewer("bob")
                q2 = reviewed(q2_env, {0: [(who, "accept")]})
                setup(q2_env)
                got = xcode(lambda: q2_env.export(q2, "s"))
                row = q2_env.row("s")
                check("G", f"{label}: {code} ({got})", got == code)
                check(
                    "G",
                    f"{label}: {status}, no dataset, no session",
                    row["status"] == status and q2_env.counts()[1:4] == (0, 0, 0),
                )
                check("G", f"{label}: nothing left in storage", q2_env.s3.objects == {})
                if label == "put fails":
                    check(
                        "G",
                        "a failed put is reported at once, never verified as if stored",
                        q2_env.s3.head_calls == 0,
                    )
            finally:
                q2_env.close()

        storage_case(
            "put fails",
            lambda e: setattr(e.s3, "put_error", OSError("down")),
            "storage_unavailable",
            "pending",
        )
        storage_case(
            "stored bytes differ",
            lambda e: setattr(e.s3, "corrupt", b"x" * 7),
            "storage_rejected",
            "failed",
        )
        storage_case(
            "head fails",
            lambda e: setattr(e.s3, "head_error", OSError("down")),
            "storage_unavailable",
            "pending",
        )
        storage_case(
            "finalize sees a revoked grant",
            lambda e: setattr(e, "finalize_error", DatasetSourceAuthorizationError("x")),
            "grant_changed",
            "failed",
        )
        storage_case(
            "finalize version race",
            lambda e: setattr(e, "finalize_error", DatasetVersionConflictError("x")),
            "dataset_version_conflict",
            "pending",
        )

        def cleanup_fails(e: XEnv) -> None:
            e.s3.corrupt = b"y" * 3
            e.s3.delete_error = OSError("down")

        q3 = XEnv(records=2)
        try:
            who = q3.reviewer("bob")
            q = reviewed(q3, {0: [(who, "accept")]})
            cleanup_fails(q3)
            got = xcode(lambda: q3.export(q, "c"))
            check(
                "G",
                f"a failing cleanup makes the outage win, never a silent rejection ({got})",
                got == "storage_unavailable",
            )
            check("G", "... and the export stays pending", q3.row("c")["status"] == "pending")
        finally:
            q3.close()
        q4 = XEnv(records=2)
        try:
            who = q4.reviewer("bob")
            q = reviewed(q4, {0: [(who, "accept")]})
            q4.lock_busy = True
            got = xcode(lambda: q4.export(q, "busy"))
            check(
                "G",
                f"a concurrent run of the same key is export_in_progress ({got})",
                got == "export_in_progress",
            )
            check(
                "G",
                "... and it leaves the export pending with no error recorded",
                q4.row("busy")["status"] == "pending" and q4.row("busy")["last_error"] is None,
            )
            q4.lock_error_state = "40001"
            got = xcode(lambda: q4.export(q, "busy"))
            check(
                "G",
                f"any other database error is not dressed up as in-progress ({got})",
                got is not None and got.startswith("unexpected:OperationalError"),
            )
            q4.lock_busy = False
            check("G", "the export then completes", q4.export(q, "busy").status == "completed")
        finally:
            q4.close()


def test_g_unexpected_error_cleans_storage() -> None:
    with xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {0: [(bob, "accept")]})
        env.finalize_error = RuntimeError("boom")
        got = xcode(lambda: env.export(queue, "boom"))
        check(
            "G",
            f"an unexpected error propagates ({got})",
            got is not None and got.startswith("unexpected:RuntimeError"),
        )
        check(
            "G",
            "... and the bytes it wrote are deleted",
            env.s3.objects == {} and len(env.s3.deleted) == 1,
        )


def test_g_law12() -> None:
    with xenv(records=3) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {p: [(bob, "accept")] for p in range(3)})
        hashes = {r[0]: r[1] for r in env.sql("SELECT record_id, record_sha256 FROM review_items")}
        manifest, other = uuid.uuid4(), uuid.uuid4()

        def lock(role: str, project: Any, position: int, status: str = "locked") -> None:
            env.sql("DELETE FROM dataset_split_assignments")
            env.sql("DELETE FROM dataset_split_manifests")
            env.sql(
                "INSERT INTO dataset_split_manifests (id, organization_id, status, project_id) VALUES (:m, :o, :s, :p)",
                m=manifest,
                o=env.org,
                s=status,
                p=project,
            )
            env.sql(
                "INSERT INTO dataset_split_assignments (manifest_id, organization_id, role, normalized_sha256) VALUES (:m, :o, :r, :h)",
                m=manifest,
                o=env.org,
                r=role,
                h=hashes[f"{env.dataset_id}:{position}"],
            )

        cases = [
            (
                "final suite, another project",
                "final_qualification",
                other,
                "training",
                "locked",
                "sealed_content_refused",
            ),
            (
                "final suite, this project",
                "final_qualification",
                env.project,
                "validation",
                "locked",
                "sealed_content_refused",
            ),
            (
                "development content into training",
                "development_eval",
                env.project,
                "training",
                "locked",
                "split_role_conflict",
            ),
            ("training content, this project", "train", env.project, "training", "locked", None),
            (
                "development content, another project",
                "development_eval",
                other,
                "training",
                "locked",
                None,
            ),
            (
                "final suite of an unlocked manifest",
                "final_qualification",
                other,
                "training",
                "proposed",
                None,
            ),
        ]
        for n, (label, role, project, target, status, code) in enumerate(cases):
            lock(role, project, n % 3, status)
            got = xcode(
                lambda target=target, n=n: env.export(
                    queue, f"l{n}", target_purpose=target, dataset_name=f"d{n}"
                )
            )
            if code is None:
                # allowed: completed, or (same read, same purpose as an earlier case) a duplicate
                check("G", f"Law 12, {label}: allowed ({got})", got in (None, "duplicate_export"))
            else:
                check("G", f"Law 12, {label}: {code} ({got})", got == code)
        env.sql("UPDATE dataset_split_assignments SET organization_id = :o", o=uuid.uuid4())
        got = xcode(lambda: env.export(queue, "foreign-org", dataset_name="dx"))
        check("G", "another organization's manifest is not read", got in (None, "duplicate_export"))


def test_g_partial_unique_race() -> None:
    """The partial unique index is the backstop when two keys finish the same read at once."""
    with xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {0: [(bob, "accept")]})
        first = env.export(queue, "a")
        original = xstore.execute_tenant_scoped

        def hide_duplicate(session: Any, org: Any, statement: Any, params: Any = None) -> Any:
            raw = statement.text if hasattr(statement, "text") else str(statement)
            if "status = 'completed' AND target_purpose" in raw:
                return session.execute(text("SELECT 1 WHERE 0"))
            return original(session, org, statement, params)

        xstore.execute_tenant_scoped = hide_duplicate
        try:
            got = xcode(lambda: env.export(queue, "b"))
        finally:
            xstore.execute_tenant_scoped = original
        check(
            "G",
            f"the unique index turns a racing duplicate into duplicate_export ({got})",
            got == "duplicate_export",
        )
        check(
            "G",
            "... and only the first export holds a dataset",
            env.row("b")["dataset_id"] is None and env.row("a")["dataset_id"] == first.dataset_id,
        )


def test_g_mutation_pins() -> None:
    """Each branch the first mutation-gate run showed unpinned, pinned by its own observable."""
    check(
        "I",
        "only an exact outage code is transient",
        xstore._Stop("argilla_unavailable").transient
        and not xstore._Stop(" argilla_unavailable").transient
        and not xstore._Stop("Argilla_Unavailable").transient,
    )
    check(
        "I",
        "a verdict code is never transient",
        not any(xstore._Stop(c).transient for c in xstore._TERMINAL),
    )
    for name in ("Language", " language", "language "):
        try:
            ex.export_line(
                content={"messages": [{"role": "user", "content": []}], "metadata": {name: "en"}},
                group_id="0" * 64,
                record_id="r",
                record_sha256="1" * 64,
                approvals=[APPROVAL],
            )
            refused = False
        except ValueError:
            refused = True
        check("I", f"a variant metadata name {name!r} is refused, never normalized", refused)
    for bad in ("Duplicate_Export", " duplicate_export", "duplicate_export "):
        try:
            xstore.ReviewExportError(bad)
            refused = False
        except ValueError:
            refused = True
        check("I", f"ReviewExportError({bad!r}) is refused (exact codes only)", refused)
    check(
        "I",
        "a case variant of a locked role is treated as sealed",
        xstore.locked_role_verdict("Train", True, "training") == "sealed_content_refused",
    )
    check(
        "I",
        "a padded locked role is treated as sealed",
        xstore.locked_role_verdict(" train", False, "training") == "sealed_content_refused",
    )
    with xenv(records=3) as env:
        bob = env.reviewer("bob")
        queue = reviewed(env, {p: [(bob, "accept")] for p in range(3)})
        env.sql("UPDATE review_queues SET status = 'Ready'")
        check(
            "I",
            "a case-variant queue status is not ready",
            xcode(lambda: env.export(queue, "case-status")) == "queue_not_ready",
        )
        env.sql("UPDATE review_queues SET status = 'ready'")
        env.purpose = "Training"
        check(
            "I",
            "a case-variant source purpose is sealed_purpose_refused",
            xcode(lambda: env.export(queue, "case-purpose")) == "sealed_purpose_refused",
        )
        env.purpose = "training"
        # excluded positions whose hash differs while the queued records stay the same
        env.excluded = (99,)
        check(
            "I",
            "a changed exclusion set is export_source_changed even when the records match",
            xcode(lambda: env.export(queue, "excl-99")) == "export_source_changed",
        )
        env.excluded = ()
        stored = env.sql("SELECT excluded_positions_sha256 FROM review_queues")[0][0]
        env.sql("UPDATE review_queues SET excluded_positions_sha256 = :s", s=stored.upper())
        check(
            "I",
            "the exclusion hash is compared exactly",
            xcode(lambda: env.export(queue, "excl-case")) == "export_source_changed",
        )
        env.sql("UPDATE review_queues SET excluded_positions_sha256 = :s", s=stored)
        # the re-read gives one record fewer / one changed record (the importer itself agreed)
        real_reader = xstore._read_queue_items
        for label, edit in (
            ("one record fewer", lambda items: items[:-1]),
            (
                "a changed group id",
                lambda items: [dataclasses.replace(items[0], group_id="0" * 64), *items[1:]],
            ),
            (
                "a changed rendered text",
                lambda items: [dataclasses.replace(items[0], fields_sha256="0" * 64), *items[1:]],
            ),
            (
                "a changed record hash",
                lambda items: [dataclasses.replace(items[0], record_sha256="0" * 64), *items[1:]],
            ),
        ):
            xstore._read_queue_items = lambda *a, edit=edit, **k: edit(real_reader(*a, **k))
            try:
                got = xcode(lambda label=label: env.export(queue, f"reread-{label}"))
            finally:
                xstore._read_queue_items = real_reader
            check(
                "I",
                f"a re-read with {label} is export_source_changed ({got})",
                got == "export_source_changed",
            )
        env.source_error = UploadSessionNotFoundError("gone")
        got = xcode(lambda: env.export(queue, "unreadable"))
        env.source_error = None
        check(
            "I",
            f"an unreadable source is an outage: source_unreadable, pending ({got})",
            got == "source_unreadable" and env.row("unreadable")["status"] == "pending",
        )

        # the server refuses the listing (not an outage): a verdict, failed
        class Refusing(rm.ArgillaReviewApi):
            def list_records(self, dataset_id: str) -> Any:
                raise P2T.ArgillaRejectedError("refused")

        got = xcode(
            lambda: env.export(queue, "refused", owner_api=Refusing(env.owner_client.transport))
        )
        check(
            "I",
            f"a refused listing is argilla_rejected and failed ({got})",
            got == "argilla_rejected" and env.row("refused")["status"] == "failed",
        )
        # a create_upload_session refusal after the preflight passed
        env.session_create_error = DatasetSourceAuthorizationError("revoked")
        got = xcode(lambda: env.export(queue, "session-refused"))
        env.session_create_error = None
        check(
            "I",
            f"a grant revoked before the upload session is grant_changed ({got})",
            got == "grant_changed" and env.row("session-refused")["status"] == "failed",
        )
        # the second Argilla read fails as an outage: stays an outage, never a 'change'
        env.after_first_list = lambda: setattr(env.server, "healthy", False)
        got = xcode(lambda: env.export(queue, "second-read-down"))
        env.server.healthy = True
        env.after_first_list = None
        check(
            "I",
            f"an outage on the re-read is argilla_unavailable and pending ({got})",
            got == "argilla_unavailable" and env.row("second-read-down")["status"] == "pending",
        )
        check("I", "... and the object it wrote is gone", env.s3.objects == {})
        # a re-read that differs without any drift (only the digest shows it)
        real_read = xstore._read
        calls = {"n": 0}

        def differing(*a: Any, **k: Any) -> Any:
            calls["n"] += 1
            got_read = real_read(*a, **k)
            return got_read if calls["n"] == 1 else dataclasses.replace(got_read, digest="0" * 64)

        xstore._read = differing
        try:
            got = xcode(lambda: env.export(queue, "digest-differs"))
        finally:
            xstore._read = real_read
        check(
            "I",
            f"a re-read with another digest is export_source_changed ({got})",
            got == "export_source_changed",
        )
        # an export whose row is no longer pending when the lock is taken is returned as it is
        export_calls = len(env.server.review_calls)

        def finished_meanwhile(session: Any) -> None:
            session.execute(
                text(
                    "UPDATE review_exports SET status = 'Pending' WHERE idempotency_key = 'meanwhile'"
                )
            )

        env.on_lock = finished_meanwhile
        got_row = env.export(queue, "meanwhile")
        check(
            "I",
            f"a row that left 'pending' before the lock is returned untouched ({got_row.status})",
            got_row.status == "Pending" and len(env.server.review_calls) == export_calls,
        )
        nowait = sum("FOR UPDATE NOWAIT" in s for s in env.x_statements)
        again = env.export(queue, "meanwhile")
        check(
            "I",
            "a replay of a non-pending row never reaches the locked run",
            again.status == "Pending"
            and sum("FOR UPDATE NOWAIT" in s for s in env.x_statements) == nowait,
        )
        # the duplicate pre-check stops before any upload (the index is only the backstop)
        done = env.export(queue, "first")
        sessions, deleted = env.counts()[3], list(env.s3.deleted)
        check(
            "I",
            "the same read again is duplicate_export",
            xcode(lambda: env.export(queue, "second")) == "duplicate_export",
        )
        check(
            "I",
            "... refused before any upload session or object",
            env.counts()[3] == sessions
            and env.s3.deleted == deleted
            and done.status == "completed",
        )
    # the size bound: exactly the limit is allowed, one byte under it is export_too_large
    sizes = {}
    for label in ("measure", "at-limit", "over-limit"):
        with xenv(records=2) as env:
            bob = env.reviewer("bob")
            queue = reviewed(env, {0: [(bob, "accept")]})
            saved = xstore.MAX_UPLOAD_BYTES
            if label != "measure":
                xstore.MAX_UPLOAD_BYTES = sizes["measure"] - (1 if label == "over-limit" else 0)
            try:
                got = xcode(lambda queue=queue, label=label: env.export(queue, label))
            finally:
                xstore.MAX_UPLOAD_BYTES = saved
            sizes[label] = len(next(iter(env.s3.objects.values()), b""))
            want = "export_too_large" if label == "over-limit" else None
            check("I", f"size bound, {label}: {want} ({got})", got == want)


# =================================================================== H: migration 0046 executed


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, args, kwargs))

        return record


def _migration() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("migration_0046", MIGRATION)
    assert spec is not None and spec.loader is not None
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _describe(item: Any) -> object:
    """A canonical, comparable description of one schema item a migration hands to `op`."""
    kind = item.__class__.__name__
    if kind == "Column":
        default = item.server_default
        return [
            "column",
            item.name,
            str(item.type),
            item.nullable,
            item.primary_key,
            None if default is None else str(default.arg),
            sorted(fk.target_fullname for fk in item.foreign_keys),
            sorted(str(fk.ondelete) for fk in item.foreign_keys),
            sorted(str(fk.name) for fk in item.foreign_keys),
        ]
    if kind == "ForeignKeyConstraint":
        return [
            "fk",
            item.name,
            list(item._colspec_names if hasattr(item, "_colspec_names") else []),
            [str(e._colspec) for e in item.elements],
            [str(c) for c in item._pending_colargs] if hasattr(item, "_pending_colargs") else [],
            item.ondelete,
        ]
    if kind == "UniqueConstraint":
        return ["unique", item.name, [str(c) for c in item._pending_colargs]]
    if kind == "CheckConstraint":
        return ["check", item.name, str(item.sqltext)]
    return [kind, repr(item)]


def _fingerprint(calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]]) -> list[object]:
    out: list[object] = []
    for name, args, kwargs in calls:
        if name == "create_table":
            out.append([name, args[0], [_describe(a) for a in args[1:]]])
        else:
            out.append(
                [
                    name,
                    [a if isinstance(a, str | int | list) else repr(a) for a in args],
                    {
                        k: v if isinstance(v, str | bool | list) else str(v)
                        for k, v in kwargs.items()
                    },
                ]
            )
    return out


def test_h_migration_executed() -> None:
    mod = _migration()
    rec = _Recorder()
    mod.op = rec
    mod.upgrade()
    created = {a[0]: a[1:] for n, a, _ in rec.calls if n == "create_table"}
    check(
        "H",
        "upgrade adds the queue's (org, project, id) key, then creates exports before approvals",
        [n for n, _a, _k in rec.calls][:1] == ["create_unique_constraint"]
        and rec.calls[0][1]
        == (
            "uq_review_queues_org_project_id",
            "review_queues",
            ["organization_id", "project_id", "id"],
        )
        and list(created) == ["review_exports", "review_export_approvals"],
    )
    for table, items in created.items():
        columns = {c.name: c for c in items if c.__class__.__name__ == "Column"}
        check(
            "H",
            f"{table}.id is the uuid primary key defaulting to gen_random_uuid()",
            columns["id"].primary_key is True
            and "gen_random_uuid()" in str(columns["id"].server_default.arg),
        )
        org = columns["organization_id"]
        check(
            "H",
            f"{table}.organization_id is NOT NULL and references organizations (cascade)",
            org.nullable is False
            and [fk.target_fullname for fk in org.foreign_keys] == ["organizations.id"]
            and [fk.ondelete for fk in org.foreign_keys] == ["CASCADE"],
        )
        check(
            "H",
            f"{table}.created_at is NOT NULL defaulting to now()",
            columns["created_at"].nullable is False
            and "now()" in str(columns["created_at"].server_default.arg),
        )
    exports = {c.name: c for c in created["review_exports"] if c.__class__.__name__ == "Column"}
    required = (
        "project_id",
        "queue_id",
        "idempotency_key",
        "target_purpose",
        "target_dataset_name",
        "export_mapping_sha256",
        "status",
        "created_by",
        "updated_at",
    )
    optional = (
        "failure_code",
        "last_error",
        "read_sha256",
        "content_sha256",
        "record_count",
        "upload_session_id",
        "dataset_id",
        "dataset_version",
        "completed_at",
    )
    check(
        "H",
        "review_exports: identity, target and status are NOT NULL",
        all(exports[c].nullable is False for c in required),
    )
    check(
        "H",
        "review_exports: progress columns stay NULL until set",
        all(exports[c].nullable is True for c in optional),
    )
    check(
        "H",
        "review_exports.status defaults to pending",
        str(exports["status"].server_default.arg) == "pending",
    )
    approvals = {
        c.name: c for c in created["review_export_approvals"] if c.__class__.__name__ == "Column"
    }
    check(
        "H",
        "review_export_approvals: every column but id/created_at is NOT NULL",
        all(c.nullable is False for n, c in approvals.items()),
    )
    constraints = {
        getattr(i, "name", None): i
        for items in created.values()
        for i in items
        if i.__class__.__name__ in ("ForeignKeyConstraint", "UniqueConstraint", "CheckConstraint")
    }
    lineage = constraints["fk_review_exports_dataset_lineage"]
    check(
        "H",
        "the export's dataset is pinned by the whole lineage key (purpose, version, sha included)",
        [str(e._colspec) for e in lineage.elements]
        == [
            "datasets.organization_id",
            "datasets.project_id",
            "datasets.id",
            "datasets.name",
            "datasets.purpose",
            "datasets.version",
            "datasets.verified_sha256",
        ]
        and list(lineage._pending_colargs)
        == [
            "organization_id",
            "project_id",
            "dataset_id",
            "target_dataset_name",
            "target_purpose",
            "dataset_version",
            "content_sha256",
        ]
        and lineage.ondelete == "RESTRICT",
    )
    for name, target in (
        (
            "fk_review_exports_org_project_queue",
            ["review_queues.organization_id", "review_queues.project_id", "review_queues.id"],
        ),
        (
            "fk_review_exports_org_upload_session",
            ["dataset_upload_sessions.organization_id", "dataset_upload_sessions.id"],
        ),
        (
            "fk_review_export_approvals_org_export",
            ["review_exports.organization_id", "review_exports.id"],
        ),
        (
            "fk_review_export_approvals_org_queue_item",
            ["review_items.organization_id", "review_items.queue_id", "review_items.id"],
        ),
        (
            "fk_review_export_approvals_org_response",
            ["review_responses.organization_id", "review_responses.id"],
        ),
        (
            "fk_review_export_approvals_org_identity",
            ["argilla_reviewer_identities.organization_id", "argilla_reviewer_identities.id"],
        ),
    ):
        fk = constraints[name]
        check(
            "H",
            f"{name} carries organization_id and refuses deletes",
            [str(e._colspec) for e in fk.elements] == target
            and fk.ondelete == "RESTRICT"
            and list(fk._pending_colargs)[0] == "organization_id",
        )
    for name, cols in (
        ("uq_review_exports_org_id", ["organization_id", "id"]),
        ("uq_review_exports_queue_key", ["organization_id", "queue_id", "idempotency_key"]),
        ("uq_review_exports_dataset_id", ["dataset_id"]),
        ("uq_review_export_approvals_export_response", ["export_id", "response_id"]),
    ):
        check(
            "H",
            f"{name} is unique on {cols}",
            [str(c) for c in constraints[name]._pending_colargs] == cols,
        )
    sqltext = {
        n: str(c.sqltext)
        for n, c in constraints.items()
        if c.__class__.__name__ == "CheckConstraint"
    }
    for name, needles in (
        ("ck_review_exports_status", ["'pending'", "'completed'", "'failed'"]),
        (
            "ck_review_exports_target_purpose",
            ["'training'", "'validation'", "'candidate_development'"],
        ),
        (
            "ck_review_exports_completed_complete",
            [
                "status = 'completed'",
                "dataset_id IS NOT NULL",
                "dataset_version IS NOT NULL",
                "read_sha256 IS NOT NULL",
                "content_sha256 IS NOT NULL",
                "record_count IS NOT NULL",
                "completed_at IS NOT NULL",
            ],
        ),
        ("ck_review_exports_failed_has_code", ["(status = 'failed') = (failure_code IS NOT NULL)"]),
        ("ck_review_exports_record_count", ["BETWEEN 1 AND 100000"]),
        ("ck_review_exports_failure_code_shape", ["^[a-z][a-z_]{0,63}$"]),
        ("ck_review_exports_last_error_shape", ["^[a-z][a-z_]{0,63}$"]),
        (
            "ck_review_exports_text_not_blank",
            ["idempotency_key <> ''", "target_dataset_name <> ''", "created_by <> ''"],
        ),
        ("ck_review_exports_mapping_sha_shape", ["export_mapping_sha256 ~ '^[0-9a-f]{64}$'"]),
        (
            "ck_review_exports_read_sha256_shape",
            ["read_sha256 IS NULL OR read_sha256 ~ '^[0-9a-f]{64}$'"],
        ),
        (
            "ck_review_exports_content_sha256_shape",
            ["content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'"],
        ),
        ("ck_review_export_approvals_decision", ["decision = 'accept'"]),
        ("ck_review_export_approvals_position", ["line_position >= 0"]),
        (
            "ck_review_export_approvals_argilla_ids_shape",
            ["argilla_response_id ~", "argilla_user_id ~", "[0-9a-f]{12}$"],
        ),
        (
            "ck_review_export_approvals_sha_shape",
            ["record_sha256 ~", "line_sha256 ~", "response_sha256 ~"],
        ),
    ):
        check("H", f"{name}: {needles}", all(n in sqltext.get(name, "") for n in needles))
    index = [(a, k) for n, a, k in rec.calls if n == "create_index"]
    check(
        "H",
        "a completed read is unique per (queue, purpose) through a partial unique index",
        len(index) == 1
        and index[0][0]
        == (
            "uq_review_exports_completed_read",
            "review_exports",
            ["organization_id", "queue_id", "target_purpose", "read_sha256"],
        )
        and index[0][1]["unique"] is True
        and str(index[0][1]["postgresql_where"]) == "status = 'completed'",
    )
    executed = [a[0] for n, a, _ in rec.calls if n == "execute"]
    tenant = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
    expected = [
        'GRANT SELECT, INSERT, UPDATE ON review_exports TO "sovra_app"',
        "ALTER TABLE review_exports ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE review_exports FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY tenant_isolation ON review_exports FOR ALL USING (organization_id = {tenant}) WITH CHECK (organization_id = {tenant})",
        'GRANT SELECT, INSERT ON review_export_approvals TO "sovra_app"',
        "ALTER TABLE review_export_approvals ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE review_export_approvals FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY tenant_isolation ON review_export_approvals FOR ALL USING (organization_id = {tenant}) WITH CHECK (organization_id = {tenant})",
    ]
    check(
        "H", "grants, ENABLE + FORCE RLS and the tenant policies, exactly", executed[:8] == expected
    )
    guard, approvals_guard = executed[8], executed[10]
    progress = [
        "status",
        "failure_code",
        "last_error",
        "read_sha256",
        "content_sha256",
        "record_count",
        "upload_session_id",
        "dataset_id",
        "dataset_version",
        "completed_at",
        "updated_at",
    ]
    check(
        "H",
        "the export guard freezes everything but the progress columns, and a final row entirely",
        guard.startswith("CREATE FUNCTION review_exports_update_guard()")
        and "IF OLD.status <> 'pending' THEN" in guard
        and guard.count("(to_jsonb(NEW) - " + " - ".join(f"'{c}'" for c in progress) + ")") == 1
        and guard.count("(to_jsonb(OLD) - " + " - ".join(f"'{c}'" for c in progress) + ")") == 1
        and "tr_review_exports_update_guard_final" in guard
        and "tr_review_exports_update_guard_frozen" in guard
        and guard.count("RAISE EXCEPTION") == 2,
    )
    check(
        "H",
        "the export guard is a BEFORE UPDATE row trigger",
        executed[9]
        == "CREATE TRIGGER tr_review_exports_update_guard BEFORE UPDATE ON review_exports FOR EACH ROW EXECUTE FUNCTION review_exports_update_guard()",
    )
    check(
        "H",
        "provenance may be inserted only while its export (same organization) is pending",
        "e.id = NEW.export_id" in approvals_guard
        and "e.organization_id = NEW.organization_id" in approvals_guard
        and "e.status = 'pending'" in approvals_guard
        and "IF NOT EXISTS" in approvals_guard,
    )
    check(
        "H",
        "the provenance guard is a BEFORE INSERT row trigger",
        executed[11]
        == "CREATE TRIGGER tr_review_export_approvals_insert_guard BEFORE INSERT ON review_export_approvals FOR EACH ROW EXECUTE FUNCTION review_export_approvals_insert_guard()",
    )
    check("H", "nothing else is executed on upgrade", len(executed) == 12)
    check("H", "_in renders a quoted list", mod._in(("a", "b")) == "('a', 'b')")
    sha_check = mod._sha_check("t", "c")
    check(
        "H",
        "_sha_check allows NULL or 64 hex",
        sha_check.name == "ck_t_c_shape"
        and str(sha_check.sqltext) == "c IS NULL OR c ~ '^[0-9a-f]{64}$'",
    )
    down = _Recorder()
    mod.op = down
    mod.downgrade()
    names = [n for n, _a, _k in down.calls]
    downs = [a[0] if a else None for _n, a, _k in down.calls]
    check(
        "H",
        "downgrade drops triggers, functions, policies, grants, tables, the index and the key, in order",
        downs
        == [
            "DROP TRIGGER IF EXISTS tr_review_export_approvals_insert_guard ON review_export_approvals",
            "DROP FUNCTION IF EXISTS review_export_approvals_insert_guard()",
            "DROP TRIGGER IF EXISTS tr_review_exports_update_guard ON review_exports",
            "DROP FUNCTION IF EXISTS review_exports_update_guard()",
            "DROP POLICY IF EXISTS tenant_isolation ON review_export_approvals",
            'REVOKE ALL ON review_export_approvals FROM "sovra_app"',
            "DROP POLICY IF EXISTS tenant_isolation ON review_exports",
            'REVOKE ALL ON review_exports FROM "sovra_app"',
            "review_export_approvals",
            "uq_review_exports_completed_read",
            "review_exports",
            "uq_review_queues_org_project_id",
        ]
        and names[-4:] == ["drop_table", "drop_index", "drop_table", "drop_constraint"]
        and down.calls[-3][2] == {"table_name": "review_exports"}
        and down.calls[-1][1][1] == "review_queues"
        and down.calls[-1][2] == {"type_": "unique"},
    )
    digest = hashlib.sha256(
        json.dumps(
            _fingerprint(rec.calls) + _fingerprint(down.calls), sort_keys=True, default=str
        ).encode()
    ).hexdigest()
    check(
        "H",
        f"the whole recorded DDL is the reviewed one (fingerprint {digest})",
        digest == MIGRATION_FINGERPRINT,
    )


def main() -> None:
    for fn in (
        test_a_approval_rule,
        test_b_line_and_round_trip,
        test_c_read_digest,
        test_d_split_rules,
        test_e_migration,
        test_f_codes,
        test_g_happy_path_and_replay,
        test_g_eligibility,
        test_g_refusals_write_nothing,
        test_g_drift_and_change,
        test_g_outages,
        test_g_unexpected_error_cleans_storage,
        test_g_law12,
        test_g_partial_unique_race,
        test_g_mutation_pins,
        test_h_migration_executed,
    ):
        fn()
    FAILURES.extend(P2T.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s) of {CHECKS} checks")
        sys.exit(1)
    print(f"All FTF-R006-P3 checks passed ({CHECKS} checks).")


if __name__ == "__main__":
    main()
