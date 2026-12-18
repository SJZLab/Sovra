#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload"
"""FTF-R006-P3 -- the approved immutable export on the REAL stack: argilla-server 2.8.0 (the
pinned compose stack: OpenSearch 2.19.x, Redis 7.2.x, worker), Sovra's own PostgreSQL 16 migrated
to head and used as the restricted `sovra_app` role, the live SeaweedFS S3 API (the compose `s3`
service, booted here when nothing answers) and, in CI, a real OpenBao built from the pinned commit.

Sections (each check names its rule; FTF-R006-P3 rules 1-6 of the slice brief):

  X1  migration 0046 upgrade / downgrade / upgrade, one Alembic head; ENABLE + FORCE RLS and one
      non-allow-all `tenant_isolation` policy on both tables; exact app-role privileges; triggers
  X2  rule 1: approved responses read from the real server become a new dataset version written
      through the real upload store + SeaweedFS (verified bytes), canonical (re-imported through
      the real FTF-0502 JSONL importer they give back the queued normalized hashes), with real
      reviewer provenance in every line and in `review_export_approvals`
  X3  rule 4: replay of the same key creates nothing and calls nothing; the same read under a new
      key is `duplicate_export` (failed, visible); eight concurrent runs of one key create one
      dataset
  X4  rule 3: a revoked reviewer's accept stays in the export created before the revocation and is
      excluded after it, unless a non-revoked reviewer re-approves
  X5  rule 2: target / split / grant refusals write nothing; Law 12 against a real locked FTF-0519
      manifest (final-suite content and development content never exported into training)
  X6  rule 4: Argilla really stopped -> pending + last_error, no dataset; resume with the same key;
      a record changed between read and write and a response deleted on the server -> failed, no
      dataset, no upload session, the written object deleted from SeaweedFS
  X7  rule 6: the database refuses, for the app role: changing a completed / failed export, adding
      provenance to it, DELETE, cross-tenant reads, writes and references
  X8  rule 5: the P2 advisories on the real server -- the identity row is share-locked through a
      response (a concurrent revoke waits); record_replaced, foreign_record, a discarded response
      and the crash-adoption path, previously pinned only against the fake server
  X9  no API key in either new table or any export audit row; audit rows are content-free

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, ARGILLA_OWNER_API_KEY, a
`bao` binary (CI builds the pinned commit) and docker (compose `s3`). Local development without
OpenBao may set SOVRA_R006P2_LOCAL_NO_OPENBAO=1; the OpenBao leg is then NOT RUN.
Run: python3 tests/integration/test_argilla_review_export.py
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

import argilla_real_support as real_argilla  # noqa: E402
import test_argilla_review_queue as P2  # noqa: E402 -- the P2 real-stack world and helpers
import test_ftf_0519_p1_split_manifests as T  # noqa: E402
from packages.integrations.argilla import export as ex  # noqa: E402
from packages.integrations.argilla import review_mapping as rm  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.data import import_common as ic  # noqa: E402
from workers.data.jsonl_importer import jsonl_events  # noqa: E402

import app.reviews.argilla_identity_store as identity_store  # noqa: E402
import app.reviews.review_export_store as xstore  # noqa: E402
import app.reviews.review_queue_store as store  # noqa: E402
from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-R006-P3"
FAILURES: list[str] = []
ISSUER = P2.ISSUER
CANARY = "CANARY-FINAL-SUITE-7f3a21"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / "integration" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


s3lab = _load("test_ftf_0501_direct_upload_s3.py")


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("All FTF-R006-P3 integration checks passed.")
    sys.exit(0)


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except (xstore.ReviewExportError, store.ReviewQueueError) as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001
        return f"unexpected:{type(exc).__name__}:{exc}"
    return None


# ------------------------------------------------------------------------------- the world


class S3Objects(dict):
    """`World.dataset` stores each seeded dataset's bytes here; they go to the real SeaweedFS
    bucket at the real upload session's object key."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        super().__init__()
        self.client, self.bucket = client, bucket

    def __setitem__(self, key: str, value: bytes) -> None:
        self.client.put_object(self.bucket, key, value)
        super().__setitem__(key, value)


class S3Storage:
    def __init__(self, client: S3Client, bucket: str) -> None:
        self.objects = S3Objects(client, bucket)


class World(P2.World):
    def __init__(self, env, openbao, server, s3: S3Client, settings: UploadStorageSettings):
        super().__init__(env, openbao, server)
        self.s3 = s3
        self.settings = settings
        self.storage = S3Storage(s3, settings.bucket)
        self.read_storage = DatasetObjectStorage(s3, settings.bucket)

    def create(self, dataset: Any, **overrides: Any) -> store.ReviewQueueRecord:
        overrides.setdefault("storage", self.read_storage)
        return super().create(dataset, **overrides)

    def export(
        self, queue: Any, key: str, purpose: str = "training", name: str = "reviewed", **kw: Any
    ):
        kwargs: dict[str, Any] = dict(
            context=self.ctx,
            queue_id=queue.id,
            idempotency_key=key,
            target_purpose=purpose,
            dataset_name=name,
            mapping=P2.MAPPING,
            storage=self.read_storage,
            upload_storage=self.settings,
            owner_api=self.api,
            actor_type="user",
            actor_id="exporter-1",
            request_id=f"req-{uuid.uuid4().hex[:8]}",
        )
        kwargs.update(kw)
        return xstore.create_review_export(self.env.factory, **kwargs)

    def counts(self) -> tuple[int, ...]:
        e = self.env
        return (
            int(e.scalar("SELECT count(*) FROM review_exports")),
            int(e.scalar("SELECT count(*) FROM review_export_approvals")),
            int(e.scalar("SELECT count(*) FROM datasets")),
            int(e.scalar("SELECT count(*) FROM dataset_upload_sessions")),
        )

    def object_bytes(self, dataset_id: Any) -> bytes:
        key = self.env.scalar(
            "SELECT s.object_key FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :d",
            d=dataset_id,
        )
        return b"".join(self.s3.stream_object(self.settings.bucket, key))

    def export_row(self, export_id: Any) -> dict[str, Any]:
        rows = self.env.rows(
            "SELECT status, failure_code, last_error, dataset_id, record_count FROM review_exports WHERE id = :i",
            i=export_id,
        )
        return dict(
            zip(
                ("status", "failure_code", "last_error", "dataset_id", "record_count"),
                rows[0],
                strict=True,
            )
        )

    def export_by_key(self, key: str) -> dict[str, Any]:
        export_id = self.env.scalar(
            "SELECT id FROM review_exports WHERE idempotency_key = :k", k=key
        )
        return {"id": export_id, **self.export_row(export_id)}


def reimport(data: bytes) -> list[dict[str, Any]]:
    """The exported bytes through the REAL FTF-0502 JSONL importer and the export mapping."""
    mapping = ic.mapping_from_object(dict(ex.EXPORT_MAPPING_DOCUMENT))
    sha = hashlib.sha256(data).hexdigest()
    reader = ic.ChunkReader(
        iter([data]), expected_size=len(data), expected_sha256=sha, limits=ic.DEFAULT_LIMITS
    )
    events = list(
        jsonl_events(reader, mapping, verified_content_type="application/jsonl", dataset_sha256=sha)
    )
    return (
        [e.candidate for e in events if isinstance(e, ic.AcceptedRecord)]
        if all(isinstance(e, ic.AcceptedRecord) for e in events)
        else [{"rejected": [type(e).__name__ for e in events]}]
    )


def item_hashes(env: Any, queue: Any) -> dict[str, str]:
    return {
        r[0]: r[1]
        for r in env.rows(
            "SELECT record_id, record_sha256 FROM review_items WHERE queue_id = :q", q=queue.id
        )
    }


def provenance(env: Any, export_id: Any) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for record_id, identity in env.rows(
        "SELECT record_id, identity_id FROM review_export_approvals WHERE export_id = :e",
        e=export_id,
    ):
        out.setdefault(record_id, set()).add(str(identity))
    return out


# ---------------------------------------------------------------------------------- sections


def section_migration(env: Any, migration_url: str) -> None:
    for args in (
        ["upgrade", "head"],
        ["downgrade", "0045_dataset_mappings_p7"],
        ["upgrade", "head"],
    ):
        result = T._alembic(args, migration_url)
        check(
            f"X1: alembic {' '.join(args)} (exit {result.returncode})\n{result.stderr[-800:]}",
            result.returncode == 0,
        )
        if result.returncode != 0:
            _finish()
    heads = T._alembic(["heads"], migration_url)
    check(f"X1: exactly one Alembic head: {heads.stdout!r}", heads.stdout.count("(head)") == 1)
    expected = {
        "review_exports": {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": True,
            "DELETE": False,
            "TRUNCATE": False,
        },
        "review_export_approvals": {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": False,
            "DELETE": False,
            "TRUNCATE": False,
        },
    }
    for table, wanted in expected.items():
        check(
            f"X1: {table}: ENABLE and FORCE row-level security",
            env.rows(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t",
                t=table,
            )
            == [(True, True)],
        )
        policies = env.rows(
            "SELECT policyname, qual, with_check, cmd FROM pg_policies WHERE tablename = :t",
            t=table,
        )
        check(
            f"X1: {table}: one tenant_isolation policy keyed on the tenant setting (not allow-all)",
            len(policies) == 1
            and policies[0][0] == "tenant_isolation"
            and policies[0][3] == "ALL"
            and "app.current_organization_id" in (policies[0][1] or "")
            and "app.current_organization_id" in (policies[0][2] or ""),
        )
        got = {
            p: bool(env.scalar("SELECT has_table_privilege('sovra_app', :t, :p)", t=table, p=p))
            for p in wanted
        }
        check(f"X1: {table}: sovra_app privileges are exactly {wanted}: {got}", got == wanted)
    triggers = {
        r[0]
        for r in env.rows(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'tr_review_export%'"
        )
    }
    check(
        f"X1: both guard triggers exist: {triggers}",
        triggers == {"tr_review_exports_update_guard", "tr_review_export_approvals_insert_guard"},
    )


def section_export(world: World) -> dict[str, Any]:
    env = world.env
    data = world.dataset("export-src", "training", P2.rows_n(6, "exp"))
    queue = world.create(data)
    alice, bob = world.reviewer("alice-x"), world.reviewer("bob-x")
    world.respond(queue, 0, data, alice, "accept", "fine")
    world.respond(queue, 1, data, bob, "accept")
    world.respond(queue, 2, data, alice, "reject", "bad")
    world.respond(queue, 2, data, bob, "accept")  # one eligible reject blocks the record
    world.respond(queue, 4, data, alice, "accept")
    world.respond(queue, 4, data, bob, "accept")
    world.respond(queue, 5, data, bob, "reject")  # item 3: no response at all
    before = world.counts()
    calls_before = len(world.server.review_calls)
    first = world.export(queue, "k-first")
    after = world.counts()
    check(
        f"X2: the export is completed with the three approved records: {first}",
        first.status == "completed"
        and first.record_count == 3
        and first.target_purpose == "training",
    )
    check(
        "X2: one export, one dataset version, one verified upload session, four provenance rows (record 4 has two approvers)",
        after == (before[0] + 1, before[1] + 4, before[2] + 1, before[3] + 1),
    )
    drow = env.rows(
        "SELECT d.name, d.purpose, d.version, d.verified_sha256, s.status, s.dataset_source_connection_id, s.verified_content_type FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :d",
        d=first.dataset_id,
    )[0]
    source_conn = env.scalar(
        "SELECT s.dataset_source_connection_id FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :d",
        d=data.id,
    )
    check(
        f"X2: the dataset was created by the existing upload store on the SOURCE's own connection: {drow}",
        drow[0] == "reviewed"
        and drow[1] == "training"
        and drow[2] == first.dataset_version
        and drow[3] == first.content_sha256
        and drow[4] == "verified"
        and drow[5] == source_conn
        and drow[6] == "application/jsonl",
    )
    raw = world.object_bytes(first.dataset_id)
    check(
        "X2: the bytes in SeaweedFS are exactly the recorded content sha256",
        hashlib.sha256(raw).hexdigest() == first.content_sha256,
    )
    hashes = item_hashes(env, queue)
    candidates = reimport(raw)
    exported_ids = [f"{data.id}:{p}" for p in (0, 1, 4)]
    check(
        "X2: canonical form -- re-imported through the real JSONL importer, every record gives back its queued normalized hash, in position order",
        [c.get("normalized_sha256") for c in candidates] == [hashes[r] for r in exported_ids],
    )
    lines = [json.loads(line) for line in raw.splitlines()]
    check(
        "X2: every line carries its Factory record id and hash",
        [(line["review"]["record_id"], line["review"]["record_sha256"]) for line in lines]
        == [(r, hashes[r]) for r in exported_ids],
    )
    a_id, b_id = str(alice.identity.id), str(bob.identity.id)
    expected = {exported_ids[0]: {a_id}, exported_ids[1]: {b_id}, exported_ids[2]: {a_id, b_id}}
    check(
        f"X2: provenance rows name exactly the approving reviewers: {provenance(env, first.id)}",
        provenance(env, first.id) == expected,
    )
    real_responses = world.server.responses
    in_lines = {
        line["review"]["record_id"]: {
            (a["identity_id"], a["argilla_user_id"], a["argilla_response_id"])
            for a in line["review"]["approvals"]
        }
        for line in lines
    }
    users = {a_id: alice.identity.argilla_user_id, b_id: bob.identity.argilla_user_id}
    check(
        "X2: every approval in a line is a real submitted accept on the real server by that reviewer's real user",
        all(
            real_responses.get(rid, {}).get("user_id") == users[ident]
            and real_responses[rid]["status"] == "submitted"
            and real_responses[rid]["values"]["decision"]["value"] == "accept"
            for approvals in in_lines.values()
            for ident, _u, rid in approvals
        )
        and {r: {i for i, _u, _r in a} for r, a in in_lines.items()} == expected,
    )
    group_ids = {
        r[0]: r[1]
        for r in env.rows(
            "SELECT record_id, group_id FROM review_items WHERE queue_id = :q", q=queue.id
        )
    }
    check(
        "X2: the group id travels as group_key",
        [line["group_key"] for line in lines] == [group_ids[r] for r in exported_ids],
    )
    check(
        "X2: the export calls Argilla only to read (no POST / PUT / DELETE)",
        all(c[0] == "GET" for c in world.server.review_calls[calls_before:]),
    )
    # The read digest, recomputed independently from the real server's records.
    items = env.rows(
        "SELECT record_id, record_sha256, argilla_record_id, status FROM review_items WHERE queue_id = :q",
        q=queue.id,
    )
    real = {r["external_id"]: r for r in world.queue_records(queue).values()}
    recomputed = ex.read_sha256(
        queue_id=str(queue.id),
        queue_snapshot_sha256=queue.queue_snapshot_sha256,
        argilla_dataset_id=queue.argilla_dataset_id,
        items=[
            ex.ReadItem(
                record_id=i[0],
                record_sha256=i[1],
                argilla_record_id=i[2],
                status=i[3],
                responses=tuple(
                    ex.ReadResponse(
                        id=str(r["id"]),
                        user_id=str(r["user_id"]),
                        submitted=r["status"] == "submitted",
                        decision=r["values"]["decision"]["value"],
                        rationale_sha256=hashlib.sha256(
                            ((r["values"].get("rationale") or {}).get("value") or "").encode()
                        ).hexdigest(),
                    )
                    for r in real[i[0]]["responses"] or []
                ),
            )
            for i in items
        ],
        approved=exported_ids,
    )
    check(
        "X2: read_sha256 is the digest of exactly what the real server held",
        first.read_sha256 == recomputed,
    )
    return {"data": data, "queue": queue, "first": first, "alice": alice, "bob": bob, "raw": raw}


def section_replay(world: World, built: dict[str, Any]) -> None:
    env, queue, first = world.env, built["queue"], built["first"]
    before, calls = world.counts(), len(world.server.review_calls)
    again = world.export(queue, "k-first")
    check("X3: a replay of the same key returns the same completed export", again == first)
    check(
        "X3: the replay wrote nothing and called Argilla not at all",
        world.counts() == before and len(world.server.review_calls) == calls,
    )
    dup_code = code_of(lambda: world.export(queue, "k-dup"))
    check(
        f"X3: the same read under a new key is duplicate_export ({dup_code})",
        dup_code == "duplicate_export",
    )
    row = world.export_by_key("k-dup")
    check(
        "X3: the duplicate is a visible failed export with no dataset, and nothing else was written",
        row["status"] == "failed"
        and row["failure_code"] == "duplicate_export"
        and row["dataset_id"] is None
        and world.counts() == (before[0] + 1, before[1], before[2], before[3]),
    )
    check(
        "X3: an idempotency key reused for another target is refused",
        code_of(lambda: world.export(queue, "k-first", purpose="validation"))
        == "idempotency_key_reused",
    )
    # Eight concurrent runs of one fresh key (a new purpose, so not a duplicate): one dataset.
    before = world.counts()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(
            pool.map(
                lambda _: _try(
                    lambda: world.export(queue, "k-race", purpose="validation", name="reviewed-val")
                ),
                range(8),
            )
        )
    done = [o for o in outcomes if isinstance(o, xstore.ReviewExportRecord)]
    check(
        f"X3: 8 concurrent runs of one key: every success is the same completed export, the rest export_in_progress: {[o if isinstance(o, str) else o.status for o in outcomes]}",
        done
        and len({o.id for o in done}) == 1
        and all(o.status == "completed" for o in done)
        and all(o == "export_in_progress" for o in outcomes if isinstance(o, str)),
    )
    check(
        "X3: exactly one export row and one dataset version for the race",
        world.counts()[0] == before[0] + 1 and world.counts()[2] == before[2] + 1,
    )
    env.rows("SELECT 1")


def _try(fn: Any) -> Any:
    try:
        return fn()
    except (xstore.ReviewExportError, store.ReviewQueueError) as exc:
        return exc.code


def section_revocation(world: World, built: dict[str, Any]) -> None:
    env, data, queue, first = world.env, built["data"], built["queue"], built["first"]
    alice, bob = built["alice"], built["bob"]
    prov_before = provenance(env, first.id)
    raw_before = world.object_bytes(first.dataset_id)
    identity_store.revoke_reviewer_identity(
        env.factory,
        organization_id=world.org,
        issuer=ISSUER,
        subject=alice.subject,
        client=world.client,
    )
    # An interrupted revoke (identity revoked, membership row still active): the identity status
    # alone must exclude her approval.
    env.execute(
        "UPDATE argilla_workspace_members SET status = 'active' WHERE identity_id = :i",
        i=alice.identity.id,
    )
    interrupted = world.export(
        queue, "k-interrupted-revoke", purpose="validation", name="reviewed-int"
    )
    check(
        f"X4: with the membership still active, a revoked identity's accept is still excluded ({sorted(provenance(env, interrupted.id))})",
        f"{data.id}:0" not in provenance(env, interrupted.id)
        and str(alice.identity.id) not in set().union(*provenance(env, interrupted.id).values()),
    )
    env.execute(
        "UPDATE argilla_workspace_members SET status = 'revoked' WHERE identity_id = :i",
        i=alice.identity.id,
    )
    after_revoke = world.export(queue, "k-after-revoke")
    ids = {p: f"{data.id}:{p}" for p in range(6)}
    prov_after = provenance(env, after_revoke.id)
    check(
        f"X4: after the revocation, alice's lone accept (record 0) is excluded: {sorted(prov_after)}",
        ids[0] not in prov_after,
    )
    check(
        "X4: a record bob also accepted stays, with bob as its only approver; alice's reject no longer blocks record 2",
        prov_after.get(ids[4]) == {str(bob.identity.id)}
        and prov_after.get(ids[2]) == {str(bob.identity.id)}
        and prov_after.get(ids[1]) == {str(bob.identity.id)}
        and after_revoke.record_count == 3,
    )
    check(
        "X4: the export created BEFORE the revocation is unchanged: same provenance (alice kept), same bytes",
        provenance(env, first.id) == prov_before
        and str(alice.identity.id) in prov_before[ids[0]]
        and world.object_bytes(first.dataset_id) == raw_before
        and world.export_row(first.id)["status"] == "completed",
    )
    world.respond(queue, 0, data, bob, "accept", "re-approved")
    reapproved = world.export(queue, "k-reapproved")
    prov_re = provenance(env, reapproved.id)
    check(
        f"X4: a non-revoked reviewer's re-approval brings record 0 back, attributed to bob only: {prov_re.get(ids[0])}",
        prov_re.get(ids[0]) == {str(bob.identity.id)},
    )
    built["after_revoke"] = after_revoke


def section_refusals(world: World, built: dict[str, Any]) -> None:
    env, queue = world.env, built["queue"]
    for purpose, code in (
        ("held_out_evaluation", "target_purpose_refused"),
        ("baseline_only", "target_purpose_refused"),
        ("candidate_development", "split_role_conflict"),
    ):
        before = world.counts()
        got = code_of(lambda purpose=purpose: world.export(queue, f"k-{purpose}", purpose=purpose))
        check(f"X5: target {purpose} is {code} ({got})", got == code)
        check(f"X5: the {purpose} refusal wrote nothing", world.counts() == before)
    # a source whose connection grants only `training` cannot be exported as validation
    narrow = world.w.conns["train"]
    rows = P2.rows_n(2, "narrow")
    data = P2.jsonl(rows)
    digest = hashlib.sha256(data).hexdigest()

    def build(session: Any) -> Any:
        opened = P2.ustore.create_upload_session(
            session,
            world.w.ctx,
            project_id=world.project,
            connection_id=narrow,
            purpose="training",
            declared_size_bytes=len(data),
            declared_sha256=digest,
            declared_content_type="application/jsonl",
            max_bytes=len(data),
            actor=env.upload_actor,
        )
        return P2.ustore.record_upload_verified_and_create_dataset(
            session,
            world.w.ctx,
            project_id=world.project,
            upload_session_id=opened.id,
            dataset_name="narrow",
            verified_size_bytes=len(data),
            verified_sha256=digest,
            verified_content_type="application/jsonl",
            actor=env.upload_actor,
        )

    narrow_ds, error = env.run(world.w.ctx, build)
    check(f"X5: a training-only source seeds ({error!r})", error is None)
    world.storage.objects[
        env.scalar(
            "SELECT object_key FROM dataset_upload_sessions WHERE id=:i",
            i=narrow_ds.upload_session_id,
        )
    ] = data
    env.quality(world.w, narrow_ds)
    nq = world.create(narrow_ds)
    world.respond(nq, 0, narrow_ds, built["bob"], "accept")
    before = world.counts()
    got = code_of(lambda: world.export(nq, "k-narrow", purpose="validation"))
    check(
        f"X5: a source permission is never expanded: training-only source -> validation is purpose_not_granted ({got})",
        got == "purpose_not_granted",
    )
    check("X5: purpose_not_granted wrote nothing", world.counts() == before)
    env.execute(
        "UPDATE dataset_source_connections SET connection_status = 'revoked' WHERE id = :c",
        c=narrow,
    )
    got = code_of(lambda: world.export(nq, "k-narrow-revoked"))
    check(f"X5: a revoked source grant is grant_changed, live ({got})", got == "grant_changed")
    check("X5: grant_changed wrote nothing", world.counts() == before)
    env.execute(
        "UPDATE dataset_source_connections SET connection_status = 'active' WHERE id = :c", c=narrow
    )


def section_law12(world: World, built: dict[str, Any]) -> None:
    """A real locked FTF-0519 manifest whose final_qualification / development_eval roles hold the
    normalized hashes of records queued (and approved) in an ordinary training queue."""
    env = world.env
    src = world.dataset(
        "law12-src", "training", [{"prompt": CANARY, "completion": "sealed"}] + P2.rows_n(3, "l12")
    )
    queue = world.create(src)
    hashes = item_hashes(env, queue)
    bob = built["bob"]
    for position in range(4):
        world.respond(queue, position, src, bob, "accept")
    w2 = env.world("law12-split")
    d_train = env.dataset(w2, "l12-train", "training", 200)
    d_val = env.dataset(w2, "l12-val", "validation", 40)
    d_dev = env.dataset(w2, "l12-dev", "candidate_development", 8)
    # The canary record itself is stored in the held-out source (FTF-0513-F1b: a split record's
    # hashes are the stored version's own), so its normalized hash is the queued one.
    d_held = env.dataset(
        w2,
        "l12-held",
        "held_out_evaluation",
        8,
        rows=[
            {"prompt": CANARY, "completion": "sealed"},
            *(T._row(f"l12-held-{w2.label}", i) for i in range(1, 8)),
        ],
    )
    check(
        "X5: the stored canary's normalized hash is the queued record's",
        env.records[d_held.id][0].normalized_sha256 == hashes[f"{src.id}:0"],
    )
    manifest, error = env.propose(w2, "law12", [d_train, d_val, d_dev, d_held])
    check(f"X5: the split manifest proposes ({error!r})", error is None)
    approved, error = env.approve(w2, manifest)
    check(f"X5: and locks ({error!r})", error is None and approved.status == "locked")
    role = env.scalar(
        "SELECT a.role FROM dataset_split_assignments a WHERE a.manifest_id = :m AND a.normalized_sha256 = :h",
        m=approved.id,
        h=hashes[f"{src.id}:0"],
    )
    check(
        f"X5: the canary's hash is really in the locked final_qualification role ({role})",
        role == "final_qualification",
    )
    before = world.counts()
    got = code_of(lambda: world.export(queue, "k-sealed"))
    check(
        f"X5: final-suite content (another project's locked manifest) is sealed_content_refused ({got})",
        got == "sealed_content_refused",
    )
    row = world.export_by_key("k-sealed")
    check(
        "X5: the refusal is a visible failed export with no dataset; nothing but that row was written",
        row["status"] == "failed"
        and row["dataset_id"] is None
        and world.counts() == (before[0] + 1, before[1], before[2], before[3]),
    )
    check(
        "X5: the canary is in no stored object",
        not any(CANARY.encode() in v for k, v in world.storage.objects.items() if "law12" in k),
    )

    # development content of THIS project's locked manifest never goes into training
    src2 = world.dataset("law12-dev-src", "training", P2.rows_n(3, "l12dev"))
    q2 = world.create(src2)
    h2 = item_hashes(env, q2)
    for position in range(3):
        world.respond(q2, position, src2, bob, "accept")

    # Unrelated records (random words, as the split proof seeds) so the scan is clear, and the
    # queued record's own row stored in the development source (FTF-0513-F1b).
    def unrelated(tag: str, n: int) -> list[dict[str, Any]]:
        return [T._row(f"{tag}-{uuid.uuid4().hex[:8]}", i) for i in range(n)]

    p_train = world.dataset("p-train", "training", unrelated("pt", 200), split=True)
    p_val = world.dataset("p-val", "validation", unrelated("pv", 40), split=True)
    p_dev = world.dataset(
        "p-dev",
        "candidate_development",
        [P2.rows_n(3, "l12dev")[1], *unrelated("pd", 7)],
        split=True,
    )
    p_held = world.dataset("p-held", "held_out_evaluation", unrelated("ph", 8), split=True)
    check(
        "X5: the stored development record's normalized hash is the queued record's",
        env.records[p_dev.id][0].normalized_sha256 == h2[f"{src2.id}:1"],
    )
    m2, error = env.propose(world.w, "law12-dev", [p_train, p_val, p_dev, p_held])
    check(f"X5: the project's own manifest proposes ({error!r})", error is None)
    a2, error = env.approve(world.w, m2)
    check(f"X5: and locks ({error!r})", error is None and a2.status == "locked")
    got = code_of(lambda: world.export(q2, "k-dev-into-train"))
    check(
        f"X5: development_eval content into training is split_role_conflict ({got})",
        got == "split_role_conflict",
    )
    check(
        "X5: ... and failed, no dataset",
        world.export_by_key("k-dev-into-train")["dataset_id"] is None,
    )


class DriftingApi(rm.ArgillaReviewApi):
    """The real owner API; after its FIRST `list_records` it changes the real server behind the
    export's back (between the read and the write)."""

    def __init__(self, transport: Any, change: Any) -> None:
        super().__init__(transport)
        self.change, self.calls = change, 0

    def list_records(self, dataset_id: str):
        records = super().list_records(dataset_id)
        self.calls += 1
        if self.calls == 1:
            self.change()
        return records


def section_outage_and_drift(world: World, built: dict[str, Any]) -> None:
    bob = built["bob"]
    data = world.dataset("outage-src", "training", P2.rows_n(3, "out"))
    queue = world.create(data)
    for position in range(3):
        world.respond(queue, position, data, bob, "accept")
    before = world.counts()
    world.server.stop()
    try:
        got = code_of(lambda: world.export(queue, "k-outage"))
    finally:
        world.server.start()
    row = world.export_by_key("k-outage")
    check(
        f"X6: Argilla really stopped is argilla_unavailable ({got})", got == "argilla_unavailable"
    )
    check(
        f"X6: the export stays visibly pending with last_error, and no dataset / session / provenance exists: {row}",
        row["status"] == "pending"
        and row["last_error"] == "argilla_unavailable"
        and row["dataset_id"] is None
        and world.counts() == (before[0] + 1, before[1], before[2], before[3]),
    )
    resumed = world.export(queue, "k-outage")
    check(
        "X6: the same key resumes the same export to completed once Argilla is back",
        resumed.id == row["id"]
        and resumed.status == "completed"
        and resumed.last_error is None
        and resumed.record_count == 3,
    )

    # a record changed on the real server between the read and the write
    data2 = world.dataset("drift-src", "training", P2.rows_n(3, "drf"))
    q2 = world.create(data2)
    for position in range(3):
        world.respond(q2, position, data2, bob, "accept")
    target = world.queue_records(q2)[f"{data2.id}:1"]["id"]
    drifting = DriftingApi(
        world.client.transport,
        lambda: world.server.edit_record_fields(
            str(target), rm.FIELD_NAME, "edited behind the Factory's back"
        ),
    )
    before = world.counts()
    objects_before = _bucket_keys(world)
    got = code_of(lambda: world.export(q2, "k-drift", owner_api=drifting))
    row = world.export_by_key("k-drift")
    check(
        f"X6: a record changed between read and write is export_source_changed ({got})",
        got == "export_source_changed",
    )
    check(
        f"X6: ... failed with no dataset, no upload session, no provenance: {row}",
        row["status"] == "failed"
        and row["failure_code"] == "export_source_changed"
        and row["dataset_id"] is None
        and world.counts() == (before[0] + 1, before[1], before[2], before[3]),
    )
    check(
        "X6: ... and the object it had written is deleted from SeaweedFS (no partial dataset bytes)",
        _bucket_keys(world) == objects_before,
    )

    # a response missing on the real server (deleted with the reviewer's own key)
    data3 = world.dataset("missing-src", "training", P2.rows_n(2, "mis"))
    q3 = world.create(data3)
    r0 = world.respond(q3, 0, data3, bob, "accept")
    world.respond(q3, 1, data3, bob, "accept")
    key = world.server.users[bob.identity.argilla_user_id]["api_key"]
    world.server.raw(key, "DELETE", f"/responses/{r0.argilla_response_id}")
    before = world.counts()
    got = code_of(lambda: world.export(q3, "k-missing"))
    check(
        f"X6: a response missing on the real server is export_source_drift ({got})",
        got == "export_source_drift",
    )
    check(
        "X6: ... nothing exported",
        world.export_by_key("k-missing")["dataset_id"] is None and world.counts()[1:] == before[1:],
    )


def _bucket_keys(world: World) -> set[str]:
    return {
        str(o.get("Key"))
        for o in world.s3.list_object_versions(world.settings.bucket)
        if not o.get("IsDeleteMarker")
    }


def section_database(world: World, built: dict[str, Any]) -> None:
    env, first = world.env, built["first"]
    ctx_org = world.org

    def as_app(sql: str, _ctx: Any = None, **params: Any) -> str | None:
        def run(session: Any) -> Any:
            return session.execute(text(sql), params).fetchall()

        _rows, error = env.run(_ctx or env.ctx1, run)
        return None if error is None else type(error).__name__ + ":" + str(error).splitlines()[0]

    refused = as_app("UPDATE review_exports SET last_error = 'x' WHERE id = :i", i=first.id)
    check(
        f"X7: a completed export cannot be changed ({refused})",
        refused is not None and "immutable" in refused,
    )
    failed_id = world.export_by_key("k-dup")["id"]
    refused = as_app(
        "UPDATE review_exports SET status = 'pending', failure_code = NULL WHERE id = :i",
        i=failed_id,
    )
    check(
        f"X7: a failed export cannot be reopened ({refused})",
        refused is not None and "immutable" in refused,
    )
    refused = as_app("DELETE FROM review_exports WHERE id = :i", i=first.id)
    check(
        f"X7: DELETE on review_exports is refused ({refused})",
        refused is not None and "permission" in refused.lower(),
    )
    refused = as_app("DELETE FROM review_export_approvals WHERE export_id = :i", i=first.id)
    check(
        f"X7: DELETE on provenance is refused ({refused})",
        refused is not None and "permission" in refused.lower(),
    )
    refused = as_app(
        "UPDATE review_export_approvals SET line_position = 9 WHERE export_id = :i", i=first.id
    )
    check(
        f"X7: UPDATE on provenance is refused ({refused})",
        refused is not None and "permission" in refused.lower(),
    )
    sample = env.rows(
        "SELECT queue_id, item_id, response_id, identity_id, record_id, record_sha256, line_sha256, response_sha256, argilla_response_id, argilla_user_id FROM review_export_approvals WHERE export_id = :e LIMIT 1",
        e=first.id,
    )[0]
    refused = as_app(
        "INSERT INTO review_export_approvals (organization_id, export_id, queue_id, item_id, response_id, identity_id, record_id, record_sha256, line_position, line_sha256, decision, response_sha256, argilla_response_id, argilla_user_id) "
        "VALUES (:org, :e, :q, :item, :resp, :ident, :rid, :rs, 99, :ls, 'accept', :ps, :ar, :au)",
        org=ctx_org,
        e=first.id,
        q=sample[0],
        item=sample[1],
        resp=sample[2],
        ident=sample[3],
        rid=sample[4],
        rs=sample[5],
        ls=sample[6],
        ps=sample[7],
        ar=sample[8],
        au=sample[9],
    )
    check(
        f"X7: provenance cannot be added to a completed export ({refused})",
        refused is not None and "pending" in refused,
    )
    # cross tenant: org2 sees nothing and cannot write org1's export
    seen = []

    def read_other(session: Any) -> Any:
        seen.extend(session.execute(text("SELECT count(*) FROM review_exports")).fetchall())
        seen.extend(
            session.execute(text("SELECT count(*) FROM review_export_approvals")).fetchall()
        )

    env.run(env.ctx2, read_other)
    check(
        f"X7: another organization reads zero exports and zero provenance rows ({seen})",
        seen == [(0,), (0,)],
    )
    refused = as_app(
        "INSERT INTO review_exports (organization_id, project_id, queue_id, idempotency_key, target_purpose, target_dataset_name, export_mapping_sha256, created_by) "
        "VALUES (:org, :p, :q, 'x', 'training', 'x', :m, 'x')",
        org=env.org2,
        p=world.project,
        q=built["queue"].id,
        m=xstore.EXPORT_MAPPING_SHA256,
    )
    check(
        f"X7: a row for another organization is refused by the policy ({refused})",
        refused is not None,
    )
    refused = as_app(
        "INSERT INTO review_exports (organization_id, project_id, queue_id, idempotency_key, target_purpose, target_dataset_name, export_mapping_sha256, created_by) "
        "VALUES (:org, :p, :q, 'x', 'training', 'x', :m, 'x')",
        _ctx=env.ctx2,
        org=env.org2,
        p=uuid.uuid4(),
        q=built["queue"].id,
        m=xstore.EXPORT_MAPPING_SHA256,
    )
    check(
        f"X7: org2 cannot reference org1's queue even under its own tenant ({refused})",
        refused is not None,
    )
    refused = as_app(
        "UPDATE review_exports SET status = 'completed', dataset_id = :d, dataset_version = 1, read_sha256 = :s, content_sha256 = :s, record_count = 1, completed_at = now() WHERE idempotency_key = 'k-dup'",
        d=built["first"].dataset_id,
        s="0" * 64,
    )
    check(
        f"X7: an export cannot claim a dataset whose lineage it does not match ({refused})",
        refused is not None,
    )


def section_p2_advisories(world: World) -> None:
    env = world.env
    data = world.dataset("advisory-src", "training", P2.rows_n(4, "adv"))
    queue = world.create(data)
    carol = world.reviewer("carol-x")
    # (1) the in-lock re-check share-locks the identity row: a concurrent revoke waits
    entered, release = threading.Event(), threading.Event()

    class Paused(rm.ArgillaReviewApi):
        def submit_response(self, record_id: str, decision: str, rationale: str):
            entered.set()
            release.wait(30)
            return super().submit_response(record_id, decision, rationale)

    submit = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    pending_submit = submit.submit(
        lambda: _try(
            lambda: world.respond(
                queue,
                0,
                data,
                carol,
                "accept",
                reviewer_api_factory=lambda key: Paused(world.server.client(api_key=key).transport),
            )
        )
    )
    check("X8: the submit reached the Argilla write", entered.wait(30))
    revoke = submit.submit(
        lambda: identity_store.revoke_reviewer_identity(
            env.factory,
            organization_id=world.org,
            issuer=ISSUER,
            subject="carol-x",
            client=world.client,
        )
    )
    time.sleep(2.0)
    status_while = env.scalar(
        "SELECT status FROM argilla_reviewer_identities WHERE id = :i", i=carol.identity.id
    )
    check(
        f"X8: while the response is being written, a concurrent revoke waits on the identity row (status {status_while!r})",
        status_while == "active" and not revoke.done(),
    )
    release.set()
    result = pending_submit.result(60)
    revoke.result(60)
    submit.shutdown()
    created, revoked_at = (
        env.rows(
            "SELECT r.created_at, i.revoked_at FROM review_responses r JOIN argilla_reviewer_identities i ON i.id = r.identity_id WHERE r.identity_id = :i",
            i=carol.identity.id,
        )[0]
        if env.rows("SELECT 1 FROM review_responses WHERE identity_id = :i", i=carol.identity.id)
        else (None, None)
    )
    check(
        f"X8: the response committed BEFORE the revocation, never after it ({type(result).__name__})",
        isinstance(result, store.ReviewResponseRecord)
        and created is not None
        and revoked_at is not None
        and created < revoked_at,
    )

    # (1b) the export itself share-locks the responding identities: a revoke waits for it
    erin = world.reviewer("erin-x")
    world.respond(queue, 1, data, erin, "accept")
    in_read, go_on = threading.Event(), threading.Event()

    def hold() -> None:
        in_read.set()
        go_on.wait(30)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    exporting = pool.submit(
        lambda: _try(
            lambda: world.export(
                queue, "k-lock", owner_api=DriftingApi(world.client.transport, hold)
            )
        )
    )
    check("X8: the export reached its Argilla read", in_read.wait(30))
    revoking = pool.submit(
        lambda: identity_store.revoke_reviewer_identity(
            env.factory,
            organization_id=world.org,
            issuer=ISSUER,
            subject="erin-x",
            client=world.client,
        )
    )
    time.sleep(2.0)
    held = env.scalar(
        "SELECT status FROM argilla_reviewer_identities WHERE id = :i", i=erin.identity.id
    )
    check(
        f"X8: while an export reads, a revoke of a responding reviewer waits on the identity row ({held!r})",
        held == "active" and not revoking.done(),
    )
    go_on.set()
    exported = exporting.result(60)
    revoking.result(60)
    pool.shutdown()
    check(
        f"X8: the export completed with erin's approval, the revoke right after it ({exported if isinstance(exported, str) else exported.status})",
        not isinstance(exported, str)
        and exported.status == "completed"
        and env.scalar(
            "SELECT status FROM argilla_reviewer_identities WHERE id = :i", i=erin.identity.id
        )
        == "revoked",
    )

    dave = world.reviewer("dave-x")
    # (2) record_replaced: the original record deleted and recreated with the same external id
    records = world.queue_records(queue)
    original = records[f"{data.id}:1"]
    world.server.raw(world.server.owner_key, "DELETE", f"/records/{original['id']}")
    world.api.create_records(
        queue.argilla_dataset_id,
        [
            {
                "fields": original["fields"],
                "metadata": original["metadata"],
                "external_id": original["external_id"],
            }
        ],
    )
    # (3) foreign_record: a record the Factory never queued
    world.api.create_records(
        queue.argilla_dataset_id,
        [
            {
                "fields": {rm.FIELD_NAME: "foreign"},
                "metadata": dict(original["metadata"], record_id="foreign-1"),
                "external_id": "foreign-1",
            }
        ],
    )
    # (4) a discarded response: dave's submitted response set to discarded with dave's own key
    resp = world.respond(queue, 2, data, dave, "accept")
    dave_key = world.server.users[dave.identity.argilla_user_id]["api_key"]
    world.server.raw(
        dave_key,
        "PUT",
        f"/responses/{resp.argilla_response_id}",
        body={"values": {"decision": {"value": "accept"}}, "status": "discarded"},
    )
    # (5) crash adoption: a response reached Argilla but never the Factory; the retry adopts it
    rec3 = world.queue_records(queue)[f"{data.id}:3"]["id"]
    world.server.raw(
        dave_key,
        "POST",
        f"/records/{rec3}/responses",
        body={"values": {"decision": {"value": "reject"}}, "status": "submitted"},
    )
    findings = {(f.record_id, f.reason) for f in world.reconcile(queue)}
    # Phase 2 of reconcile re-reads by the STORED Argilla id, which the real server answers 404
    # once the original was deleted: the replaced record is sticky drift as `record_missing`.
    check(
        f"X8: a real deleted-and-recreated record is sticky drift ({findings})",
        (f"{data.id}:1", "record_missing") in findings
        and world.env.scalar(
            "SELECT status FROM review_items WHERE record_id = :r", r=f"{data.id}:1"
        )
        == "drift",
    )
    check("X8: real foreign_record is reported", ("foreign-1", "foreign_record") in findings)
    check(
        "X8: a real discarded response is response_drift",
        (f"{data.id}:2", "response_drift") in findings,
    )
    check(
        "X8: an untracked response by an active reviewer is pending adoption, not drift",
        (f"{data.id}:3", "response_pending_adoption") in findings,
    )
    adopted = world.respond(queue, 3, data, dave, "accept", "adopted")
    real = world.server.responses[adopted.argilla_response_id]
    check(
        "X8: the reviewer's retry adopts the crashed response on the real server and overwrites it with the decision sent",
        adopted.row_version == 1
        and real["values"]["decision"]["value"] == "accept"
        and str(real["user_id"]) == dave.identity.argilla_user_id,
    )
    check(
        "X8: an export of a drifted queue is review_item_drift",
        code_of(lambda: world.export(queue, "k-drifted")) == "review_item_drift",
    )


def section_secrecy(world: World) -> None:
    env = world.env
    keys = [k for k in world.seen_keys if k]
    keys += [u["api_key"] for u in world.server.users.values() if u.get("api_key")]
    dumps = [
        str(env.rows("SELECT * FROM review_exports")),
        str(env.rows("SELECT * FROM review_export_approvals")),
        str(
            env.rows(
                "SELECT details_json::text FROM audit_events WHERE resource_type = 'review_export'"
            )
        ),
    ]
    check(
        "X9: no Argilla API key in either table or any export audit row",
        not any(k in d for k in keys for d in dumps),
    )
    check(
        "X9: export audit rows are content-free",
        "question" not in dumps[2] and "answer" not in dumps[2] and CANARY not in dumps[2],
    )


def main() -> None:
    migration_url = T._required_env("SOVRA_DATABASE_URL")
    app_password = T._required_env("SOVRA_APP_DB_PASSWORD")
    binary = P2._bao_binary()
    local_only = os.environ.get("SOVRA_R006P2_LOCAL_NO_OPENBAO") == "1"
    if binary is None and not local_only:
        print(
            "BLOCKED_EXTERNAL: no 'bao' binary on PATH and SOVRA_BAO_BINARY is not set",
            file=sys.stderr,
        )
        sys.exit(1)
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    s3 = S3Client(endpoint, credentials, timeout_seconds=60.0)
    bucket = f"sovra-r006p3-{uuid.uuid4().hex[:12]}"
    s3.create_bucket(bucket)
    settings = UploadStorageSettings(endpoint=endpoint, credentials=credentials, bucket=bucket)

    env = T.Env()
    env.owner = create_engine(migration_url)
    section_migration(env, migration_url)
    app_engine = create_engine(T._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    T.seed(env)

    bao_process = None
    openbao: OpenBaoConfig | None = None
    vault = P2.LocalVault()
    saved = (identity_store.store_secret_ref, store.resolve_secret_ref)
    server = real_argilla.from_env()
    try:
        if binary is not None:
            bao_process = subprocess.Popen(
                [
                    binary,
                    "server",
                    "-dev",
                    f"-dev-listen-address={P2.BAO_ADDRESS.removeprefix('http://')}",
                    f"-dev-root-token-id={P2.BAO_ROOT_TOKEN}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            P2._wait_for_bao()
            openbao = OpenBaoConfig(address=P2.BAO_ADDRESS, token=P2.BAO_ROOT_TOKEN)
        else:
            print("NOT RUN: the OpenBao leg (local development only; CI always runs it)")
            identity_store.store_secret_ref = vault.store
            store.resolve_secret_ref = vault.resolve
        world = World(env, openbao, server, s3, settings)
        built = section_export(world)
        section_replay(world, built)
        section_revocation(world, built)
        section_refusals(world, built)
        section_law12(world, built)
        section_outage_and_drift(world, built)
        section_database(world, built)
        section_p2_advisories(world)
        section_secrecy(world)
    finally:
        identity_store.store_secret_ref, store.resolve_secret_ref = saved
        if bao_process is not None:
            bao_process.terminate()
            try:
                bao_process.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                bao_process.kill()
                bao_process.wait(timeout=10)
    _finish()


if __name__ == "__main__":
    main()
