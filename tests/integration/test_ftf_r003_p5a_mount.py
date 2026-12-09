#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-R003-P5a -- real PostgreSQL 16 proof for the training dataset mount
(`workers/training/training_data_mount.py::TrainingDataMount`).

What `tests/tasks/test_ftf_r003_p5a.py` proves over recording doubles is proved here live, as the
restricted `sovra_app` role, over real rows written by the real stores:

  - the sources are real `datasets` rows created through the FTF-0501 upload store, whose REAL
    JSONL bytes sit in an object-storage stand-in under the upload session's own object key (the
    `MemoryStorage` of tests/integration/test_argilla_review_queue.py); each dataset's mapping is
    proposed and approved through `dataset_mapping_store`; the split's `SourceRecord`s are the
    records `read_dataset_records` yields for those bytes (so every assignment's normalized hash is
    the importer's own), and the manifest is proposed and locked through the FTF-0519 store
    (training, validation, candidate_development and held_out_evaluation sources, as the 0701-P2
    fixture does);
  - M1 the happy mount writes only `data/train.jsonl` and `data/validation.jsonl`; `splits_of`
    holds the real records' canonical messages in row order; the counts equal the manifest's role
    counts and the compiler's own `role_sha256(rows)` equals the manifest's role hash;
  - M2 Law 12 and scope, live: a final-qualification row of the locked manifest
    (`heldout_split_refused`), a held-out / development source (`dataset_purpose_refused`), a
    mapping for another purpose (the store and the database both refuse to create one: see M2c),
    another project of the same organization and another organization (`dataset_not_found`);
  - M3 content binding, live: the stored bytes changed after the lock (`record_content_changed`
    for a changed record, `source_unreadable` for a whitespace-only change caught by the sha256
    check and for an appended line caught by the size check) and a row whose batch position the
    version does not hold (`record_missing`);
  - M4 the shared reader itself, live as `sovra_app`: it reads the dataset in its own
    organization and project, and nothing for another project, in another organization's session,
    when the caller claims this organization inside another organization's session (the tenant
    guard) and on a session with no tenant context; raw SQL as `sovra_app` in another
    organization's session sees neither the dataset nor its upload session (row-level security
    alone);
  - every refusal is all-or-none (no `data/`, no `data.mounting`) and writes nothing to the
    database (this test's organizations' row counts unchanged).

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_r003_p5a_mount.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

import test_ftf_0519_p1_split_manifests as split_proof  # noqa: E402 -- the real-store seeding chain
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from test_argilla_review_queue import MemoryStorage, jsonl  # noqa: E402 -- the storage stand-in
from workers.data import immutable_split_manifest as ism  # noqa: E402
from workers.data import import_common as ic  # noqa: E402
from workers.data.immutable_split_manifest import AssignmentRow  # noqa: E402
from workers.training.training_data_mount import (  # noqa: E402
    TrainingDataMount,
    TrainingDataMountError,
)

from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.datasets import dataset_mapping_store as mstore  # noqa: E402
from app.datasets import dataset_split_manifest_store as sstore  # noqa: E402
from app.datasets import dataset_upload_store as ustore  # noqa: E402
from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.dataset_record_reader import (  # noqa: E402
    DatasetRecordReadError,
    read_dataset_records,
)

CID = "FTF-R003-P5a"
FAILURES: list[str] = []
CHECKS = [0]
MAPPING_DOCUMENT = {
    "shape": "prompt_completion",
    "prompt": {"key": "prompt"},
    "completion": {"key": "completion"},
}
MAPPING = ic.mapping_from_object(MAPPING_DOCUMENT)
MAP_ADMIN = mstore.MappingActor("user", "p5a-mapping-admin", "workspace_admin", "req-p5a-map")
COUNTED = (
    "datasets",
    "dataset_upload_sessions",
    "dataset_quality_reports",
    "dataset_mappings",
    "dataset_split_manifests",
    "dataset_split_manifest_roles",
    "dataset_split_manifest_sources",
    "dataset_split_assignments",
    "audit_events",
)


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} training mount real proof: {len(FAILURES)} of {CHECKS[0]} checks failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} training mount real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _plain(value: object) -> Any:
    """Mappings / tuples as plain JSON values, the form the mount's files hold."""
    return json.loads(json.dumps(value))


class Proof:
    """One project of org 1 with four real datasets, approved mappings and a locked manifest."""

    def __init__(self, env: split_proof.Env) -> None:
        self.env = env
        self.storage = MemoryStorage()
        self.store = DatasetObjectStorage(self.storage, "bucket")
        self.tag = uuid.uuid4().hex[:8]
        self.w = env.world(f"p5a-{self.tag}")
        self.keys: dict[uuid.UUID, str] = {}
        self.rows: dict[uuid.UUID, list[dict[str, Any]]] = {}
        self.content: dict[str, Any] = {}  # record_id -> the reader's canonical content
        self.normalized: dict[str, str] = {}  # record_id -> the reader's normalized hash
        self.tmp = Path(tempfile.mkdtemp(prefix="ftf-r003-p5a-"))

    # ---- seeding through the real stores --------------------------------------------------
    def upload(self, name: str, purpose: str, count: int, *, quality: bool = True) -> Any:
        rows = [
            {
                "prompt": split_proof._words(f"{self.tag}-{name}-prompt-{i}"),
                "completion": split_proof._words(f"{self.tag}-{name}-completion-{i}"),
            }
            for i in range(count)
        ]
        data = jsonl(rows)
        digest = _sha(data)
        env, w = self.env, self.w

        def build(session: Session) -> Any:
            opened = ustore.create_upload_session(
                session,
                w.ctx,
                project_id=w.project_id,
                connection_id=w.conns["all"],
                purpose=purpose,
                declared_size_bytes=len(data),
                declared_sha256=digest,
                declared_content_type="application/jsonl",
                max_bytes=len(data),
                actor=env.upload_actor,
            )
            return ustore.record_upload_verified_and_create_dataset(
                session,
                w.ctx,
                project_id=w.project_id,
                upload_session_id=opened.id,
                dataset_name=name,
                verified_size_bytes=len(data),
                verified_sha256=digest,
                verified_content_type="application/jsonl",
                actor=env.upload_actor,
            )

        dataset, error = env.run(w.ctx, build)
        if error is not None:
            raise error
        key = env.scalar(
            "SELECT object_key FROM dataset_upload_sessions WHERE id=:i",
            i=dataset.upload_session_id,
        )
        self.storage.objects[key] = data
        self.keys[dataset.id] = key
        self.rows[dataset.id] = rows
        if quality:
            env.quality(w, dataset)
        return dataset

    def propose_mapping(self, dataset: Any) -> Any:
        proposed, error = self.env.run(
            self.w.ctx,
            lambda s: mstore.propose_dataset_mapping(
                s,
                self.w.ctx,
                project_id=self.w.project_id,
                dataset_id=dataset.id,
                mapping_document=MAPPING_DOCUMENT,
                storage=self.store,
                actor=MAP_ADMIN,
            ),
        )
        if error is not None:
            raise error
        return proposed

    def approve_mapping(self, proposed: Any, purpose: str) -> tuple[Any, BaseException | None]:
        return self.env.run(
            self.w.ctx,
            lambda s: mstore.approve_dataset_mapping(
                s,
                self.w.ctx,
                project_id=self.w.project_id,
                mapping_id=proposed.id,
                expected_preview_sha256=proposed.preview_sha256,
                purpose=purpose,
                acknowledged_ignored_keys=[],
                storage=self.store,
                actor=MAP_ADMIN,
            ),
        )

    def import_records(self, dataset: Any) -> None:
        """The split's SourceRecords are the real reader's records of the stored bytes."""
        records, error = self.env.run(
            self.w.ctx,
            lambda s: list(
                read_dataset_records(
                    s,
                    self.w.ctx,
                    project_id=self.w.project_id,
                    dataset_id=dataset.id,
                    mapping=MAPPING,
                    storage=self.store,
                ).records
            ),
        )
        if error is not None:
            raise error
        source = []
        for record in records:
            self.content[record.record_id] = record.content
            self.normalized[record.record_id] = record.normalized_sha256
            source.append(
                sstore.SourceRecord(
                    batch_position=record.batch_position,
                    content=record.content,
                    # The reader exposes no raw-row hash; the lineage hash is the record's
                    # canonical content (the mount binds the normalized hash, not this one).
                    record_sha256=_sha(_canonical(_plain(record.content)).encode()),
                    normalized_sha256=record.normalized_sha256,
                    group_keys=(),
                )
            )
        self.env.records[dataset.id] = tuple(source)

    def seed(self) -> None:
        self.train = self.upload("p5a-train", "training", 60)
        self.val = self.upload("p5a-val", "validation", 20)
        self.dev = self.upload("p5a-dev", "candidate_development", 8)
        self.held = self.upload("p5a-held", "held_out_evaluation", 8)
        for dataset in (self.train, self.val):
            _, error = self.approve_mapping(self.propose_mapping(dataset), dataset.purpose)
            if error is not None:
                raise error
        for dataset in (self.train, self.val, self.dev, self.held):
            self.import_records(dataset)
        proposed, error = self.env.propose(
            self.w, f"p5a-campaign-{self.tag}", [self.train, self.val, self.dev, self.held]
        )
        if error is not None:
            raise error
        _, error = self.env.approve(self.w, proposed)
        if error is not None:
            raise error
        self.manifest_id = proposed.id
        status = self.env.scalar(
            "SELECT status FROM dataset_split_manifests WHERE id=:m", m=self.manifest_id
        )
        check(f"the manifest is locked through the real store: {status!r}", status == "locked")
        view, error = self.env.training(self.w, self.manifest_id)
        if error is not None:
            raise error
        self.view = view
        summary, error = self.env.run(
            self.w.ctx,
            lambda s: sstore.get_split_manifest(
                s, self.w.ctx, project_id=self.w.project_id, manifest_id=self.manifest_id
            ),
        )
        if error is not None:
            raise error
        self.role_sha256 = {r.role: r.role_sha256 for r in summary.roles}
        self.role_count = {r.role: r.record_count for r in summary.roles}

    # ---- the mount ------------------------------------------------------------------------
    def mount(
        self,
        rows: Any = None,
        *,
        organization_id: uuid.UUID | None = None,
        project_id: uuid.UUID | None = None,
    ) -> TrainingDataMount:
        return TrainingDataMount(
            self.env.factory,
            organization_id=organization_id or self.env.org1,
            project_id=project_id or self.w.project_id,
            rows=self.view.rows if rows is None else rows,
            role_sha256={r: self.role_sha256[r] for r in ism.TRAINING_ROLES},
            storage=self.store,
        )

    def job(self) -> Path:
        path = self.tmp / f"job-{uuid.uuid4().hex[:8]}"
        path.mkdir()
        return path

    def counts(self) -> tuple[int, ...]:
        return tuple(
            int(
                self.env.scalar(
                    f"SELECT count(*) FROM {table} WHERE organization_id IN (:a, :b)",
                    a=self.env.org1,
                    b=self.env.org2,
                )
                or 0
            )
            for table in COUNTED
        )

    def expect_refusal(self, description: str, code: str, mount: TrainingDataMount) -> None:
        """The refusal has its code, is BLOCKED, leaves nothing in the job directory and writes
        nothing to the database."""
        job = self.job()
        before = self.counts()
        got: str | None = None
        state: str | None = None
        try:
            mount.mount(job / "data")
        except TrainingDataMountError as refused:
            got, state = refused.code, refused.state
        except Exception as other:  # noqa: BLE001 -- the check reports it
            got = repr(other)
        check(f"{description}: refused with {code!r}, got {got!r}", got == code)
        check(f"{description}: the refusal is BLOCKED ({state!r})", state == "blocked")
        left = sorted(p.name for p in job.iterdir())
        check(f"{description}: nothing is left in the job directory: {left}", left == [])
        check(f"{description}: nothing is written to the database", self.counts() == before)

    def assignment(self, dataset: Any, position: int, role: str = "train") -> AssignmentRow:
        record_id = f"{dataset.id}:{position}"
        normalized = self.normalized.get(record_id, _sha(record_id.encode()))
        return AssignmentRow(
            record_id=record_id,
            source_dataset_id=str(dataset.id),
            batch_position=position,
            role=role,
            group_id=record_id,
            record_sha256=_sha(record_id.encode()),
            normalized_sha256=normalized,
        )


# ----------------------------------------------------------------------------------------
# M1 the happy mount
# ----------------------------------------------------------------------------------------


def section_happy(p: Proof) -> None:
    rows = p.view.rows
    sources = {r.source_dataset_id for r in rows}
    check(
        "the training view holds train and validation rows of the training and validation "
        f"datasets only: {sorted({r.role for r in rows})}",
        {r.role for r in rows} == {"train", "validation"}
        and sources <= {str(p.train.id), str(p.val.id)},
    )
    check(
        "every served row's normalized hash is the real importer's for that record",
        all(p.normalized.get(r.record_id) == r.normalized_sha256 for r in rows),
    )
    job = p.job()
    before = p.counts()
    mount = p.mount()
    try:
        mounted = mount.mount(job / "data")
    except Exception as exc:  # noqa: BLE001
        check(f"the happy mount succeeds as sovra_app: {exc!r}", False)
        return
    check("the happy mount writes nothing to the database", p.counts() == before)
    check(
        f"only data/ is left beside the job: {sorted(x.name for x in job.iterdir())}",
        sorted(x.name for x in job.iterdir()) == ["data"],
    )
    check(
        "data/ holds exactly train.jsonl and validation.jsonl",
        sorted(x.name for x in (job / "data").iterdir()) == ["train.jsonl", "validation.jsonl"],
    )
    check(
        f"the mounted roles are train and validation: {mounted.roles}",
        mounted.roles == ("train", "validation") and mounted.directory == job / "data",
    )
    splits = mount.splits_of(mounted)
    again = mount.splits_of(mounted)
    check("splits_of may be called again with the same result", splits == again)
    for split in splits:
        role_rows = [r for r in rows if r.role == split.role]
        check(
            f"{split.role}: the split rows are the manifest's rows in row order",
            list(split.rows) == role_rows,
        )
        check(
            f"{split.role}: {len(split.conversations)} conversations == the manifest's role "
            f"count {p.role_count[split.role]}",
            len(split.conversations) == len(role_rows) == p.role_count[split.role],
        )
        check(
            f"{split.role}: every conversation's messages are the real record's canonical "
            "messages, in row order",
            [c.messages for c in split.conversations]
            == [_plain(p.content[r.record_id]["messages"]) for r in role_rows],
        )
        check(
            f"{split.role}: the records are non-trivial (user + assistant turns from the bytes)",
            all(
                [m["role"] for m in c.messages] == ["user", "assistant"]
                for c in split.conversations
            ),
        )
        check(
            f"{split.role}: the tool schemas are the project's live ones (none)",
            all(c.tool_schemas == {} for c in split.conversations),
        )
        check(
            f"{split.role}: the compiler's own row binding role_sha256(rows) equals the "
            "manifest's role hash",
            ism.role_sha256(split.rows) == p.role_sha256[split.role] == split.role_sha256,
        )
        lines = (job / "data" / f"{split.role}.jsonl").read_text("ascii").splitlines()
        check(
            f"{split.role}: the file holds one canonical JSON line per row",
            lines
            == [
                _canonical(
                    {"messages": _plain(p.content[r.record_id]["messages"]), "tool_schemas": {}}
                )
                for r in role_rows
            ],
        )
    p.expect_refusal(
        "a mount into an existing data/ directory",
        "mount_directory_exists",
        _ExistingDir(mount, job / "data"),
    )
    check(
        "the refused re-mount left the mounted files as they were",
        sorted(x.name for x in (job / "data").iterdir()) == ["train.jsonl", "validation.jsonl"],
    )


class _ExistingDir:
    """Mounts into a directory that already exists (the job dir of an earlier mount)."""

    def __init__(self, mount: TrainingDataMount, existing: Path) -> None:
        self._mount = mount
        self._existing = existing

    def mount(self, _ignored: Path) -> Any:
        return self._mount.mount(self._existing)


# ----------------------------------------------------------------------------------------
# M2 Law 12 and scope
# ----------------------------------------------------------------------------------------


def section_law12_scope(p: Proof) -> None:
    env = p.env
    # (a) a final-qualification row of the locked manifest, read from the database as the owner
    held_rows = env.rows(
        "SELECT record_id, source_dataset_id, batch_position, role, group_id, record_sha256, "
        "normalized_sha256 FROM dataset_split_assignments "
        "WHERE manifest_id=:m AND role='final_qualification' ORDER BY record_id",
        m=p.manifest_id,
    )
    held_ids = {f"{p.held.id}:{i}" for i in range(len(p.rows[p.held.id]))}
    check(
        f"the locked manifest's final_qualification role holds every held-out record "
        f"({len(held_rows)} rows)",
        len(held_rows) == p.role_count["final_qualification"] > 0
        and held_ids <= {r[0] for r in held_rows},
    )
    from_held = [r for r in held_rows if str(r[1]) == str(p.held.id)]
    from_free = [r for r in held_rows if str(r[1]) != str(p.held.id)]
    first = from_held[0]
    held_row = AssignmentRow(
        record_id=first[0],
        source_dataset_id=str(first[1]),
        batch_position=first[2],
        role=first[3],
        group_id=first[4],
        record_sha256=first[5],
        normalized_sha256=first[6],
    )
    p.expect_refusal(
        "Law 12: the locked manifest's own final_qualification row appended to the training rows",
        "heldout_split_refused",
        p.mount((*p.view.rows, held_row)),
    )
    check(
        "the allocation placed some training / validation records in final_qualification",
        bool(from_free),
    )
    if from_free:
        # a record of a TRAINING / VALIDATION dataset the allocation placed in final_qualification:
        # the dataset's purpose is trainable, the row's role is not, and the role decides
        f = from_free[0]
        p.expect_refusal(
            "Law 12: a training-dataset record the manifest placed in final_qualification",
            "heldout_split_refused",
            p.mount((*p.view.rows, AssignmentRow(f[0], str(f[1]), f[2], f[3], f[4], f[5], f[6]))),
        )
    dev_rows = env.rows(
        "SELECT record_id, source_dataset_id, batch_position, role, group_id, record_sha256, "
        "normalized_sha256 FROM dataset_split_assignments "
        "WHERE manifest_id=:m AND role='development_eval' ORDER BY record_id LIMIT 1",
        m=p.manifest_id,
    )
    check("the locked manifest has development_eval rows", bool(dev_rows))
    if dev_rows:
        d = dev_rows[0]
        p.expect_refusal(
            "Law 12: the locked manifest's own development_eval row appended to the training rows",
            "heldout_split_refused",
            p.mount(
                (
                    *p.view.rows,
                    AssignmentRow(d[0], str(d[1]), d[2], d[3], d[4], d[5], d[6]),
                )
            ),
        )
    # (b) a source whose purpose is not trainable, relabelled as a train row
    p.expect_refusal(
        "a held_out_evaluation dataset's record relabelled as a train row",
        "dataset_purpose_refused",
        p.mount((*p.view.rows, p.assignment(p.held, 0, "train"))),
    )
    p.expect_refusal(
        "a held_out_evaluation dataset's record relabelled as a validation row, alone",
        "dataset_purpose_refused",
        p.mount((p.assignment(p.held, 1, "validation"),)),
    )
    p.expect_refusal(
        "a candidate_development dataset's record relabelled as a train row",
        "dataset_purpose_refused",
        p.mount((*p.view.rows, p.assignment(p.dev, 0, "train"))),
    )
    # (c) a mapping approved for another purpose. Neither the store nor the database lets one
    # exist: `approve_dataset_mapping` refuses a purpose other than the dataset's own
    # (`purpose_mismatch`, Section 9) and migration 0035's CHECK
    # `ck_dataset_mappings_approved_purpose_is_dataset_purpose` refuses it even for the
    # migration owner. So the mount's `mapping_purpose_refused` branch cannot be reached live;
    # what is proved here is that both layers refuse, and that a dataset with no approved
    # mapping keeps the store's own code through the mount.
    extra = p.upload("p5a-train-unapproved", "training", 4, quality=False)
    p.import_records(extra)
    proposed = p.propose_mapping(extra)
    before = p.counts()
    _, error = p.approve_mapping(proposed, "validation")
    check(
        f"the mapping store refuses to approve a training dataset's mapping for validation: "
        f"{error!r}",
        isinstance(error, mstore.MappingStoreError) and error.code == "purpose_mismatch",
    )
    check("the refused approval wrote nothing", p.counts() == before)
    check(
        "the refused mapping stays proposed",
        env.scalar("SELECT status FROM dataset_mappings WHERE id=:i", i=proposed.id) == "proposed",
    )
    approved_id = env.scalar(
        "SELECT id FROM dataset_mappings WHERE dataset_id=:d AND status='approved'", d=p.train.id
    )
    tamper: BaseException | None = None
    try:
        env.execute(
            "UPDATE dataset_mappings SET approved_purpose='validation' WHERE id=:i", i=approved_id
        )
    except DBAPIError as exc:
        tamper = exc
    check(
        f"the database refuses, even for the migration owner, re-purposing an approved mapping "
        f"(update guard): {str(tamper)[:120]!r}",
        tamper is not None and "an approved or rejected mapping never changes" in str(tamper),
    )
    raw_approve: BaseException | None = None
    try:
        env.execute(
            "UPDATE dataset_mappings SET status='approved', approved_purpose='validation', "
            "approved_by='raw', approver_role='workspace_admin', approved_at=now() WHERE id=:i",
            i=proposed.id,
        )
    except DBAPIError as exc:
        raw_approve = exc
    check(
        f"the database refuses, even for the migration owner, approving a training dataset's "
        f"mapping for validation (CHECK): {str(raw_approve)[:160]!r}",
        raw_approve is not None
        and "ck_dataset_mappings_approved_purpose_is_dataset_purpose" in str(raw_approve),
    )
    check(
        "the approved mapping keeps its own purpose",
        env.scalar("SELECT approved_purpose FROM dataset_mappings WHERE id=:i", i=approved_id)
        == "training",
    )
    p.expect_refusal(
        "a training dataset whose mapping is only proposed (the store's own code is kept)",
        "mapping_not_found",
        p.mount((p.assignment(extra, 0, "train"),)),
    )
    # (d) another project of the same organization
    other = env.world(f"p5a-other-{p.tag}")
    p.expect_refusal(
        "the mount bound to another project of the same organization",
        "dataset_not_found",
        p.mount(project_id=other.project_id),
    )
    # (e) another organization (row-level security)
    p.expect_refusal(
        "the mount bound to another organization's context (row-level security)",
        "dataset_not_found",
        p.mount(organization_id=env.org2),
    )


# ----------------------------------------------------------------------------------------
# M3 content binding
# ----------------------------------------------------------------------------------------


def _swap_word(text: str) -> str:
    """The same text with its first six-character word replaced: same length, other words."""
    return "qqqqqq" + text[6:]


def section_content(p: Proof) -> None:
    key = p.keys[p.train.id]
    original = p.storage.objects[key]
    rows = p.rows[p.train.id]
    # The allocation also places free-source records in development / final roles; the record
    # changed must be one the mount binds, i.e. one of the training view's rows.
    bound = min(r.batch_position for r in p.view.rows if r.source_dataset_id == str(p.train.id))
    unbound = sorted(
        set(range(len(rows)))
        - {r.batch_position for r in p.view.rows if r.source_dataset_id == str(p.train.id)}
    )
    try:
        # (i) one bound record's text changed, same byte length: the per-record normalized-hash
        # binding fires while that record is read, before the stream-end size / sha256 check.
        changed = [dict(r) for r in rows]
        changed[bound]["prompt"] = _swap_word(changed[bound]["prompt"])
        data = jsonl(changed)
        check(
            "the changed object keeps the stored size but not the stored sha256",
            len(data) == len(original) and _sha(data) != _sha(original),
        )
        p.storage.objects[key] = data
        p.expect_refusal(
            "a bound training record's text changed in storage after the lock",
            "record_content_changed",
            p.mount(),
        )
        check("the training version holds records the training view does not bind", bool(unbound))
        if unbound:
            # a record of the same version that the training view does not bind (the allocation
            # put it in a development / final role): no row checks it, the sha256 check does
            changed = [dict(r) for r in rows]
            changed[unbound[0]]["prompt"] = _swap_word(changed[unbound[0]]["prompt"])
            p.storage.objects[key] = jsonl(changed)
            p.expect_refusal(
                "an unbound record of the training version changed in storage after the lock "
                "(the sha256 check)",
                "source_unreadable",
                p.mount(),
            )
        # (ii) the same records, re-serialized with no spaces and padded back to the same size:
        # the canonical content is unchanged, so only the verified sha256 catches it.
        first = json.dumps(rows[0], separators=(",", ":"))
        line = json.dumps(rows[0]).encode()
        padded = first.encode() + b" " * (len(line) - len(first))
        data = padded + b"\n" + jsonl(rows[1:])
        check(
            "the whitespace-only change keeps the stored size and every record's content",
            len(data) == len(original) and _sha(data) != _sha(original),
        )
        p.storage.objects[key] = data
        p.expect_refusal(
            "a whitespace-only byte change in storage after the lock (the sha256 check)",
            "source_unreadable",
            p.mount(),
        )
        # (iii) an extra row appended: every bound record still matches; the size check refuses.
        p.storage.objects[key] = original + jsonl([{"prompt": "late row", "completion": "late"}])
        p.expect_refusal(
            "a row appended to the stored object after the lock (the size check)",
            "source_unreadable",
            p.mount(),
        )
    finally:
        p.storage.objects[key] = original
    # (iv) a batch position the version does not hold
    p.expect_refusal(
        "a row pointing at a batch position the training version does not hold",
        "record_missing",
        p.mount((*p.view.rows, p.assignment(p.train, 10_000, "train"))),
    )
    # the restored bytes mount again: the refusals above were the bytes, not the fixture
    job = p.job()
    try:
        p.mount().mount(job / "data")
        ok = sorted(x.name for x in (job / "data").iterdir()) == [
            "train.jsonl",
            "validation.jsonl",
        ]
    except Exception:  # noqa: BLE001
        ok = False
    check("with the original bytes restored the same mount succeeds again", ok)


# ----------------------------------------------------------------------------------------
# M4 the shared reader's own scope (the mount's dataset check is not in the way here)
# ----------------------------------------------------------------------------------------


def _reader_outcome(
    p: Proof, session: Session, ctx: Any, project_id: uuid.UUID
) -> tuple[int, str | None]:
    """(records read, refusal) of `read_dataset_records` on the training dataset."""
    try:
        opened = read_dataset_records(
            session,
            ctx,
            project_id=project_id,
            dataset_id=p.train.id,
            mapping=MAPPING,
            storage=p.store,
        )
        return len(list(opened.records)), None
    except DatasetRecordReadError as refused:
        return 0, refused.code
    except (DBAPIError, TenantContextError) as refused:
        return 0, type(refused).__name__


def section_reader_scope(p: Proof) -> None:
    env, w = p.env, p.w
    expected = len(p.rows[p.train.id])
    own, error = env.run(w.ctx, lambda s: _reader_outcome(p, s, w.ctx, w.project_id))
    check(
        f"control: sovra_app reads the training dataset's {expected} records in its own "
        f"organization and project: {own!r} {error!r}",
        own == (expected, None),
    )
    other = env.world(f"p5a-reader-{p.tag}")
    got, error = env.run(w.ctx, lambda s: _reader_outcome(p, s, w.ctx, other.project_id))
    check(
        f"the reader given another project of the same organization reads nothing: {got!r} "
        f"{error!r}",
        got == (0, "source_unreadable"),
    )
    got, error = env.run(env.ctx2, lambda s: _reader_outcome(p, s, env.ctx2, w.project_id))
    check(
        f"the reader in another organization's session reads nothing: {got!r} {error!r}",
        got == (0, "source_unreadable"),
    )
    # A caller that claims organization 1's context inside a session bound to organization 2 is
    # refused by the query guard before any row is asked for.
    got, error = env.run(env.ctx2, lambda s: _reader_outcome(p, s, w.ctx, w.project_id))
    check(
        f"the reader claiming this organization inside another organization's session is "
        f"refused by the tenant guard: {got!r} {error!r}",
        got == (0, "TenantContextError"),
    )
    # Row-level security itself, with no application filter in the way: raw SQL as sovra_app.
    upload_session_id = env.scalar(
        "SELECT upload_session_id FROM datasets WHERE id=:d", d=p.train.id
    )

    def visible(session: Session) -> tuple[int, int]:
        return (
            int(
                session.execute(
                    text("SELECT count(*) FROM datasets WHERE id=:d"), {"d": p.train.id}
                ).scalar()
                or 0
            ),
            int(
                session.execute(
                    text("SELECT count(*) FROM dataset_upload_sessions WHERE id=:u"),
                    {"u": upload_session_id},
                ).scalar()
                or 0
            ),
        )

    mine, error = env.run(w.ctx, visible)
    theirs, error2 = env.run(env.ctx2, visible)
    check(
        f"the database's policy: sovra_app sees the dataset and its upload session in its own "
        f"organization's session ({mine!r} {error!r}) and neither row in another "
        f"organization's ({theirs!r} {error2!r})",
        mine == (1, 1) and theirs == (0, 0),
    )
    # No tenant context at all: a bare sovra_app session (the setting was never made). The
    # query guard refuses before any row is asked for.
    with env.factory() as bare:
        try:
            got = _reader_outcome(p, bare, w.ctx, w.project_id)
        finally:
            bare.rollback()
    check(
        f"the reader on a sovra_app session with no tenant context reads nothing: {got!r}",
        got == (0, "TenantContextError"),
    )


def main() -> None:
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    migrated = split_proof._alembic(["upgrade", "head"], migration_url)
    check(
        f"alembic upgrade head runs cleanly (exit {migrated.returncode})\n{migrated.stdout}\n"
        f"{migrated.stderr}",
        migrated.returncode == 0,
    )
    if migrated.returncode != 0:
        _finish()
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_engine = create_engine(split_proof._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    proof = Proof(env)
    try:
        proof.seed()
        section_happy(proof)
        section_law12_scope(proof)
        section_content(proof)
        section_reader_scope(proof)
    finally:
        shutil.rmtree(proof.tmp, ignore_errors=True)
    if split_proof.FAILURES:
        FAILURES.extend(split_proof.FAILURES)
    _finish()


if __name__ == "__main__":
    main()
