#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,assignment"
"""FTF-0712-P2: the checkpoint pointer (`apps/api/app/training/checkpoint_pointer_store.py`,
migration 0072 `training_checkpoint_publications`). No database: the real PostgreSQL half -- the
guard, the compare-and-swap, the CHECKs, row-level security, the privileges as `sovra_app` -- is
tests/integration/test_ftf_0712_p2_pointer.py.

  - A validation: well-formed ids, holder, epoch, generation, step, prefix and sha256 digests, a
    previous digest that is null or a digest other than the new one; anything else is
    `invalid_request` and nothing reaches the session;
  - B the refusal mapping: each guard code raised by the database becomes its typed code; a unique
    violation is `duplicate_point`; any other database error propagates untouched;
  - C the head read: the largest (generation, step) of this organization's job, one row, and a
    job id that is not a UUID is refused;
  - D migration 0072 as alembic renders it offline: ENABLE + FORCE row-level security, a tenant
    policy on USING and WITH CHECK, SELECT plus INSERT on every column but `published_at` for the
    application role (no UPDATE, no DELETE), the guard's seven refusals in order, the advisory
    lock before the head is read, the sha256 and range CHECKs, the downgrade;
  - E the audit event: one content-free event per advance (job, generation, step, epoch, digest).
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402

from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.training import checkpoint_pointer_store as cp  # noqa: E402

CID = "FTF-0712-P2"
FAILURES: list[str] = []
ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
PROJECT = uuid.UUID("22222222-2222-4222-8222-222222222222")
JOB = uuid.UUID("33333333-3333-4333-8333-333333333333")
LEASE = uuid.UUID("44444444-4444-4444-8444-444444444444")
SHA_A, SHA_B = "a" * 64, "b" * 64
ACTOR = DeviceLeaseActor(actor_type="worker", actor_id="training-worker", request_id="req-0712")
PUBLISHED_AT = datetime(2026, 12, 17, tzinfo=UTC)


def check(label: str, description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {label} {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


class _Orig(Exception):
    def __init__(self, text: str, sqlstate: str | None = None) -> None:
        super().__init__(text)
        self.sqlstate = sqlstate


class Session:
    """Records what reaches it; `execute` serves the tenant read-back and one stored row."""

    def __init__(self, flush_error: BaseException | None = None, head: Any = None) -> None:
        self.flush_error = flush_error
        self.head = head
        self.added: list[Any] = []
        self.statements: list[Any] = []

    @contextlib.contextmanager
    def begin_nested(self) -> Any:
        yield self

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        if self.flush_error is not None:
            raise self.flush_error
        for row in self.added:
            if isinstance(row, cp.CheckpointPublicationRow) and row.published_at is None:
                row.published_at = PUBLISHED_AT

    def execute(self, statement: Any, params: Any = None) -> Any:
        text = str(statement)
        if "current_setting" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: str(ORG))
        self.statements.append(statement)
        head = self.head
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: head))


def advance(session: Session, **over: Any) -> cp.CheckpointHead:
    kwargs: dict[str, Any] = {
        "project_id": PROJECT,
        "job_id": JOB,
        "lease_id": LEASE,
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "generation": 1,
        "step": 4,
        "manifest_prefix": f"organizations/{ORG}/checkpoints/{JOB}/1/1/step-4",
        "manifest_sha256": SHA_A,
        "previous_manifest_sha256": None,
        "actor": ACTOR,
    }
    kwargs.update(over)
    return cp.advance_pointer(session, TenantContext(organization_id=ORG), **kwargs)


def refused(label: str, description: str, code: str, session: Session, **over: Any) -> None:
    try:
        advance(session, **over)
    except cp.CheckpointPointerError as error:
        check(label, f"{description}: {code} (got {error.code})", error.code == code)
    else:
        check(label, f"{description}: {code} (got no refusal)", False)


def part_a_validation() -> None:
    session = Session()
    head = advance(session)
    rows = [r for r in session.added if isinstance(r, cp.CheckpointPublicationRow)]
    check("A1", "a well-formed advance adds exactly one row", len(rows) == 1)
    row = rows[0]
    check(
        "A2",
        "the row carries every identity field exactly as given (organization from the context)",
        (row.organization_id, row.project_id, row.job_id, row.lease_id)
        == (ORG, PROJECT, JOB, LEASE)
        and (row.holder_ref, row.fencing_epoch, row.generation, row.step) == ("holder-1", 7, 1, 4)
        and (row.manifest_sha256, row.previous_manifest_sha256) == (SHA_A, None)
        and row.manifest_prefix.endswith("/step-4"),
    )
    check(
        "A3",
        "the row never carries a client timestamp (the database stamps it)",
        row.__dict__.get("published_at") in (None, PUBLISHED_AT)
        and row.published_at == PUBLISHED_AT,
    )
    check(
        "A4",
        "the returned head is the new row",
        (head.job_id, head.generation, head.step, head.manifest_sha256, head.fencing_epoch)
        == (JOB, 1, 4, SHA_A, 7)
        and head.previous_manifest_sha256 is None
        and head.published_at == PUBLISHED_AT,
    )
    advance(Session(), previous_manifest_sha256=SHA_B)
    advance(Session(), generation=cp.MAX_GENERATION, step=cp.MAX_STEP, fencing_epoch=2**62)
    advance(Session(), holder_ref="h" * cp.MAX_HOLDER, manifest_prefix="p" * cp.MAX_PREFIX)
    check(
        "A5", "a previous digest, the largest bounds and the longest holder and prefix pass", True
    )

    bad: dict[str, dict[str, Any]] = {
        "project id not a uuid": {"project_id": str(PROJECT)},
        "job id not a uuid": {"job_id": str(JOB)},
        "lease id not a uuid": {"lease_id": str(LEASE)},
        "empty holder": {"holder_ref": ""},
        "holder too long": {"holder_ref": "h" * (cp.MAX_HOLDER + 1)},
        "holder not text": {"holder_ref": 7},
        "epoch 0": {"fencing_epoch": 0},
        "epoch a bool": {"fencing_epoch": True},
        "epoch a float": {"fencing_epoch": 7.0},
        "epoch too large": {"fencing_epoch": 2**62 + 1},
        "generation 0": {"generation": 0},
        "generation above the bound": {"generation": cp.MAX_GENERATION + 1},
        "generation a bool": {"generation": True},
        "step 0": {"step": 0},
        "step above the bound": {"step": cp.MAX_STEP + 1},
        "step a float": {"step": 4.0},
        "step a string": {"step": "4"},
        "empty prefix": {"manifest_prefix": ""},
        "prefix too long": {"manifest_prefix": "p" * (cp.MAX_PREFIX + 1)},
        "prefix not text": {"manifest_prefix": None},
        "sha too short": {"manifest_sha256": "a" * 63},
        "sha too long": {"manifest_sha256": "a" * 65},
        "sha upper case": {"manifest_sha256": "A" * 64},
        "sha not hex": {"manifest_sha256": "g" * 64},
        "sha with a trailing newline": {"manifest_sha256": "a" * 64 + "\n"},
        "sha not text": {"manifest_sha256": None},
        "previous malformed": {"previous_manifest_sha256": "xyz"},
        "previous with a trailing newline": {"previous_manifest_sha256": "b" * 64 + "\n"},
        "previous the new digest": {"previous_manifest_sha256": SHA_A},
    }
    for name, over in bad.items():
        session = Session()
        refused("A6", f"{name}", "invalid_request", session, **over)
        check("A7", f"{name}: nothing reached the session", session.added == [])


def part_b_mapping() -> None:
    for code in (
        "lease_not_found",
        "lease_not_active",
        "stale_epoch",
        "not_this_job",
        "stale_generation",
        "stale_step",
        "previous_mismatch",
    ):
        orig = _Orig(f"ERROR: checkpoint_pointer_{code}\nCONTEXT: PL/pgSQL function", "23514")
        refused(
            "B1",
            f"the guard's checkpoint_pointer_{code}",
            code,
            Session(IntegrityError("INSERT", {}, orig)),
        )
    refused(
        "B2",
        "a unique violation (the same generation and step again)",
        "duplicate_point",
        Session(
            IntegrityError(
                "INSERT", {}, _Orig("duplicate key value violates unique constraint", "23505")
            )
        ),
    )
    for label, error in {
        "a CHECK violation with no guard code": IntegrityError(
            "INSERT", {}, _Orig("violates check constraint", "23514")
        ),
        "a lost connection": OperationalError("INSERT", {}, _Orig("server closed the connection")),
    }.items():
        try:
            advance(Session(error))
        except cp.CheckpointPointerError as mapped:
            check("B3", f"{label} propagates untouched (got {mapped.code})", False)
        except type(error):
            check("B3", f"{label} propagates untouched", True)
        else:
            check(
                "B3",
                f"{label} propagates untouched (got no error: a write reported as done)",
                False,
            )
    refused(
        "B4",
        "a guard code on a non-integrity database error",
        "previous_mismatch",
        Session(
            OperationalError("INSERT", {}, _Orig("ERROR: checkpoint_pointer_previous_mismatch"))
        ),
    )
    session = Session(IntegrityError("INSERT", {}, _Orig("ERROR: checkpoint_pointer_stale_epoch")))
    refused("B5", "a refused advance", "stale_epoch", session)
    check(
        "B6",
        "a refused advance writes no audit event",
        [r for r in session.added if not isinstance(r, cp.CheckpointPublicationRow)] == [],
    )


def part_c_head() -> None:
    row = cp.CheckpointPublicationRow(
        organization_id=ORG,
        project_id=PROJECT,
        job_id=JOB,
        lease_id=LEASE,
        holder_ref="holder-1",
        fencing_epoch=9,
        generation=2,
        step=8,
        manifest_prefix="p/step-8",
        manifest_sha256=SHA_B,
        previous_manifest_sha256=SHA_A,
        published_at=PUBLISHED_AT,
    )
    session = Session(head=row)
    head = cp.checkpoint_head(session, TenantContext(organization_id=ORG), JOB)
    check(
        "C1",
        "the head is the stored row",
        head is not None
        and (head.generation, head.step, head.manifest_sha256, head.previous_manifest_sha256)
        == (2, 8, SHA_B, SHA_A)
        and (head.project_id, head.job_id, head.fencing_epoch) == (PROJECT, JOB, 9)
        and head.manifest_prefix == "p/step-8"
        and head.published_at == PUBLISHED_AT,
    )
    sql = str(
        session.statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    flat = " ".join(sql.split())
    check(
        "C2",
        f"one row, the largest generation then step first ({flat})",
        flat.endswith(
            "ORDER BY training_checkpoint_publications.generation DESC, "
            "training_checkpoint_publications.step DESC LIMIT 1"
        ),
    )
    check(
        "C3",
        "only this organization's job",
        f"organization_id = '{ORG}'" in flat and f"job_id = '{JOB}'" in flat,
    )
    check(
        "C4",
        "no row: None, never a fabricated head",
        cp.checkpoint_head(Session(head=None), TenantContext(organization_id=ORG), JOB) is None,
    )
    for bad in (str(JOB), None, 7):
        try:
            cp.checkpoint_head(Session(), TenantContext(organization_id=ORG), bad)
        except cp.CheckpointPointerError as error:
            check("C5", f"a job id {bad!r} is invalid_request", error.code == "invalid_request")
        else:
            check("C5", f"a job id {bad!r} is refused", False)


def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check("D0", f"alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


def part_d_migration() -> None:
    up = alembic_sql("upgrade", "0068_gateway_alias_bindings:0072_checkpoint_publications")
    down = alembic_sql("downgrade", "0072_checkpoint_publications:0068_gateway_alias_bindings")
    table = "training_checkpoint_publications"
    flat_up = " ".join(up.split())
    check(
        "D1",
        "ENABLE and FORCE row-level security",
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in up
        and f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in up,
    )
    policy = re.search(rf"CREATE POLICY tenant_isolation ON {table}[^;]*;", up)
    check(
        "D2",
        "one tenant policy on USING and WITH CHECK, never allow-all",
        policy is not None
        and policy.group(0).count(
            "organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
        )
        == 2
        and "true)"
        not in policy.group(0).replace("current_setting('app.current_organization_id', true)", ""),
    )
    grants = re.findall(rf'GRANT [^;]* ON {table} TO "sovra_app"', up)
    check("D3", f"exactly two grants to the application role ({grants})", len(grants) == 2)
    insert = [g for g in grants if g.startswith("GRANT INSERT")]
    check(
        "D4",
        f"INSERT is column-level and leaves out published_at ({insert})",
        len(insert) == 1
        and "published_at" not in insert[0]
        and all(
            c in insert[0]
            for c in (
                "organization_id",
                "project_id",
                "job_id",
                "lease_id",
                "holder_ref",
                "fencing_epoch",
                "generation",
                "step",
                "manifest_prefix",
                "manifest_sha256",
                "previous_manifest_sha256",
            )
        ),  # fmt: skip
    )
    check(
        "D5",
        f"the other grant is SELECT only ({grants})",
        any(g == f'GRANT SELECT ON {table} TO "sovra_app"' for g in grants)
        and not re.search(r"GRANT [^;]*(UPDATE|DELETE|ALL|TRUNCATE)[^;]* ON " + table, up),
    )
    codes = [
        "lease_not_found",
        "lease_not_active",
        "stale_epoch",
        "not_this_job",
        "stale_generation",
        "stale_step",
        "previous_mismatch",
    ]
    positions = [flat_up.find(f"checkpoint_pointer_{c}") for c in codes]
    check("D6", f"every guard refusal is raised ({positions})", min(positions) > 0)
    check("D7", "the refusals are raised in the contract's order", positions == sorted(positions))
    check(
        "D8",
        "every refusal is SQLSTATE 23514",
        flat_up.count("USING ERRCODE = '23514'") >= len(codes),
    )
    lock = flat_up.find("pg_advisory_xact_lock")
    head_read = flat_up.find(f"FROM {table} WHERE organization_id = NEW.organization_id")
    check(
        "D9",
        f"the advisory lock is taken before the head is read ({lock}, {head_read})",
        0 < lock < head_read,
    )
    check(
        "D10",
        "the head is the largest generation then step",
        "ORDER BY generation DESC, step DESC LIMIT 1" in flat_up,
    )
    check(
        "D11",
        "the database stamps published_at",
        "NEW.published_at := now()" in flat_up
        and "published_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in flat_up,
    )
    check(
        "D12",
        "the compare-and-swap covers a first row (a previous digest with no head) and a later one",
        "IF NEW.previous_manifest_sha256 IS DISTINCT FROM h.manifest_sha256" in flat_up
        and "ELSIF NEW.previous_manifest_sha256 IS NOT NULL" in flat_up,
    )
    check(
        "D13",
        "stale generation is below the head's, stale step is not above it within the generation",
        "IF NEW.generation < h.generation" in flat_up
        and "IF NEW.generation = h.generation AND NEW.step <= h.step" in flat_up,
    )
    check(
        "D14",
        "the replaced-worker rule: a larger fencing epoch bound to the same job",
        "hb.job_id = NEW.job_id AND hb.fencing_epoch > NEW.fencing_epoch" in flat_up,
    )
    check(
        "D15",
        "the lease is the row's organization's: another organization's reads as not found",
        "l.organization_id IS DISTINCT FROM NEW.organization_id" in flat_up,
    )
    check(
        "D16",
        "the sha256 and range CHECKs",
        "manifest_sha256 ~ '^[0-9a-f]{64}$'" in flat_up
        and "previous_manifest_sha256 ~ '^[0-9a-f]{64}$'" in flat_up
        and "previous_manifest_sha256 IS DISTINCT FROM manifest_sha256" in flat_up
        and "step BETWEEN 1 AND 10000000" in flat_up
        and "generation BETWEEN 1 AND 1000000" in flat_up
        and "fencing_epoch > 0" in flat_up,
    )
    check(
        "D17",
        "the primary key is organization, job, generation, step",
        "PRIMARY KEY (organization_id, job_id, generation, step)" in flat_up,
    )
    check(
        "D18",
        "the downgrade drops the policy, the grants, the guard and the table",
        all(
            s in down
            for s in (
                f"DROP POLICY IF EXISTS tenant_isolation ON {table}",
                f"DROP FUNCTION IF EXISTS {table}_guard()",
                f"DROP TABLE {table}",
            )
        ),
    )


def part_e_audit() -> None:
    session = Session()
    advance(session)
    audits = [r for r in session.added if not isinstance(r, cp.CheckpointPublicationRow)]
    check(
        "E1",
        f"one content-free audit event: job, generation, step, epoch and digest ({[getattr(a, 'details_json', None) for a in audits]})",
        len(audits) == 1
        and audits[0].action == "training_checkpoint_pointer.advance"
        and audits[0].resource_type == "training_job"
        and audits[0].resource_id == str(JOB)
        and audits[0].actor_id == "training-worker"
        and audits[0].request_id == "req-0712"
        and audits[0].details_json
        == {"generation": 1, "step": 4, "fencing_epoch": 7, "manifest_sha256": SHA_A},
    )


def main() -> None:
    part_a_validation()
    part_b_mapping()
    part_c_head()
    part_d_migration()
    part_e_audit()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} checkpoint pointer (store, mapping, head read, migration 0072, audit): all checks passed"
    )


if __name__ == "__main__":
    main()
