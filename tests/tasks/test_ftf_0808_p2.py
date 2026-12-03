#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,no-redef,operator"
# ruff: noqa: E501
"""FTF-0808-P2 task proof (no network, no cluster, no GPU): the durable reconciliation record and
the live callers that make FTF-0808's verified termination real.

A  migration 0052: the reviewed SQL, upgrade and downgrade, pinned exactly (Law 18: ENABLE + FORCE
   row-level security, the tenant policy, column-scoped grants, no DELETE, the fenced trigger);
B  `app.compute.reconciliation_store` on a real SQLite database (errors reported as psycopg would):
   insert, the key race, the fenced conditional update, every refusal;
C  `reconciliation_binding.SqlReconciliationStore`: generation fencing across store instances,
   write-before-read refused, the scope digest, the record mapping, the tenant context;
D  the closed `reconciliation_alert` event kind (FTF-0903 sink);
E  `device-lease terminate-verified|reconcile` end to end through the real CLI, the real
   LocalNvidiaProvider and the real store: CLEARED, RECONCILIATION_REQUIRED with ONE alert,
   replay without a provider call, identical answers for unknown and other-tenant keys, scope
   mismatch, an absent store, the lower-only limits;
F  `byoc-kubernetes terminate-verified|reconcile` through the real CLI and BYOC provider on
   FTF-0804's scripted cluster: a deleted Job clears, a Job that will not die ends
   RECONCILIATION_REQUIRED with one alert and clears on reconcile once it is gone.

Live proofs: tests/integration/test_ftf_0808_p2_reconciliation.py (Postgres: RLS, trigger,
grants, concurrency, the CLI) and the kind steps of byoc-kubernetes-integration.

Run: `uv run python3 tests/tasks/test_ftf_0808_p2.py`
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.byoc_kubernetes_provider as bkp  # noqa: E402,F401
import workers.training.device_lease_binding as dlb  # noqa: E402,F401
import workers.training.reconciliation_binding as rb  # noqa: E402
from packages.security import content_free_telemetry as cft  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.schema import CreateTable  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import verified_termination as vt  # noqa: E402

# FTF-0808-P2-F1 proves these directly (section A55, G): the lease store, its binding, the BYOC
# provider and migration apps/api/alembic/versions/0054_byoc_lease_scope.py.
import app.compute.device_lease_store as dls  # noqa: E402,F401
import app.compute.reconciliation_store as rs  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-0808-P2"
CHECKS = [0]
FAILURES: list[str] = []
ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER = uuid.UUID("33333333-3333-4333-8333-333333333333")
PROJ = "22222222-2222-4222-8222-222222222222"
JOB = "44444444-4444-4444-8444-444444444444"
LEASE = "55555555-5555-4555-8555-555555555555"
SCOPE = hashlib.sha256(b"local_nvidia").hexdigest()
ORIGINALS = {
    "store": worker.RECONCILIATION_STORE,
    "sleep": worker.VERIFIED_SLEEP,
    "sink": worker._event_to_stderr,
    "tav": vt.terminate_and_verify,
    "facts": worker.TRAINER_FACTS,
    "scoped": rb.tenant_scoped_session_for,
    "exec": rs.execute_tenant_scoped,
    "audit": rs.write_audit_event,
}

EXPECTED_UP = [
    "CREATE TABLE compute_reconciliation_records ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, record_key VARCHAR(300) NOT NULL, project_id VARCHAR(128) NOT NULL, job_id VARCHAR(128) NOT NULL, lease_id VARCHAR(128) NOT NULL, provider VARCHAR(32) NOT NULL, scope_digest VARCHAR(64) NOT NULL, state VARCHAR(32) NOT NULL, attempts INTEGER NOT NULL, last_code VARCHAR(64) NOT NULL, pending_charges_open BOOLEAN NOT NULL, request_id VARCHAR(128) NOT NULL, generation BIGINT NOT NULL, created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, PRIMARY KEY (id), CONSTRAINT uq_compute_reconciliation_records_key UNIQUE (organization_id, record_key), CONSTRAINT ck_compute_reconciliation_records_provider CHECK (provider IN ('local_nvidia', 'byoc_kubernetes')), CONSTRAINT ck_compute_reconciliation_records_state CHECK (state IN ('TERMINATING', 'CLEARED', 'RECONCILIATION_REQUIRED')), CONSTRAINT ck_compute_reconciliation_records_charge CHECK (pending_charges_open = (state <> 'CLEARED')), CONSTRAINT ck_compute_reconciliation_records_code CHECK (last_code IN ('intent', 'verified_absent', 'already_absent', 'attempts_exhausted', 'deadline_exceeded', 'termination_refused', 'termination_blocked', 'reconciliation_record_unwritten')), CONSTRAINT ck_compute_reconciliation_records_numbers CHECK (attempts BETWEEN 0 AND 5 AND generation > 0), CONSTRAINT ck_compute_reconciliation_records_ids CHECK (project_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' AND job_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' AND lease_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' AND request_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'), CONSTRAINT ck_compute_reconciliation_records_scope CHECK (scope_digest ~ '^[0-9a-f]{64}$'), CONSTRAINT ck_compute_reconciliation_records_key CHECK (record_key = organization_id::text || '/' || job_id || '/' || lease_id), CONSTRAINT fk_compute_reconciliation_records_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE INDEX ix_compute_reconciliation_records_organization_id ON compute_reconciliation_records (organization_id);",
    "CREATE FUNCTION compute_reconciliation_records_fenced() RETURNS trigger AS $$ BEGIN IF OLD.state = 'CLEARED' OR NEW.generation IS DISTINCT FROM OLD.generation + 1 OR NEW.id IS DISTINCT FROM OLD.id OR NEW.organization_id IS DISTINCT FROM OLD.organization_id OR NEW.record_key IS DISTINCT FROM OLD.record_key OR NEW.project_id IS DISTINCT FROM OLD.project_id OR NEW.job_id IS DISTINCT FROM OLD.job_id OR NEW.lease_id IS DISTINCT FROM OLD.lease_id OR NEW.provider IS DISTINCT FROM OLD.provider OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN RAISE EXCEPTION 'compute_reconciliation_record_fenced' USING ERRCODE = '23514'; END IF; NEW.updated_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "CREATE TRIGGER compute_reconciliation_records_fenced BEFORE UPDATE ON compute_reconciliation_records FOR EACH ROW EXECUTE FUNCTION compute_reconciliation_records_fenced();",
    'GRANT SELECT, INSERT ON compute_reconciliation_records TO "sovra_app";',
    'GRANT UPDATE (state, attempts, last_code, pending_charges_open, request_id, generation) ON compute_reconciliation_records TO "sovra_app";',
    "ALTER TABLE compute_reconciliation_records ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE compute_reconciliation_records FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON compute_reconciliation_records FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    "UPDATE alembic_version SET version_num='0052_compute_reconciliations' WHERE alembic_version.version_num = '0051_byoc_job_leases';",
]
EXPECTED_DOWN = [
    "ALTER TABLE compute_reconciliation_records NO FORCE ROW LEVEL SECURITY;",
    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM compute_reconciliation_records) THEN RAISE EXCEPTION 'compute_reconciliation_records_not_empty'; END IF; END $$;",
    "DROP POLICY IF EXISTS tenant_isolation ON compute_reconciliation_records;",
    'REVOKE ALL ON compute_reconciliation_records FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS compute_reconciliation_records_fenced ON compute_reconciliation_records;",
    "DROP FUNCTION IF EXISTS compute_reconciliation_records_fenced();",
    "DROP INDEX ix_compute_reconciliation_records_organization_id;",
    "DROP TABLE compute_reconciliation_records;",
    "UPDATE alembic_version SET version_num='0051_byoc_job_leases' WHERE alembic_version.version_num = '0052_compute_reconciliations';",
]


# FTF-0808-P2-F1: migration 0054, exactly as alembic renders it offline (reviewed SQL).
EXPECTED_UP_0054 = [
    "ALTER TABLE compute_device_leases ADD COLUMN scope_digest VARCHAR(64);",
    "ALTER TABLE compute_device_leases ADD CONSTRAINT ck_compute_device_leases_scope_digest CHECK (scope_digest IS NULL OR (provider = 'byoc_kubernetes' AND scope_digest ~ '^[0-9a-f]{64}$'));",
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN IF OLD.state <> 'active' OR NEW.state <> 'released' OR NEW.id IS DISTINCT FROM OLD.id OR NEW.organization_id IS DISTINCT FROM OLD.organization_id OR NEW.provider IS DISTINCT FROM OLD.provider OR NEW.device_uuid IS DISTINCT FROM OLD.device_uuid OR NEW.device_index IS DISTINCT FROM OLD.device_index OR NEW.device_name IS DISTINCT FROM OLD.device_name OR NEW.device_memory_total_bytes IS DISTINCT FROM OLD.device_memory_total_bytes OR NEW.holder_ref IS DISTINCT FROM OLD.holder_ref OR NEW.min_vram_bytes IS DISTINCT FROM OLD.min_vram_bytes OR NEW.resource_id IS DISTINCT FROM OLD.resource_id OR NEW.fencing_epoch IS DISTINCT FROM OLD.fencing_epoch OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "UPDATE alembic_version SET version_num='0054_byoc_lease_scope' WHERE alembic_version.version_num = '0053_preflight_calibrations';",
]
EXPECTED_DOWN_0054 = [
    "ALTER TABLE compute_device_leases NO FORCE ROW LEVEL SECURITY;",
    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM compute_device_leases WHERE scope_digest IS NOT NULL) THEN RAISE EXCEPTION 'compute_device_leases_scope_digest_present'; END IF; END $$;",
    "ALTER TABLE compute_device_leases FORCE ROW LEVEL SECURITY;",
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN IF OLD.state <> 'active' OR NEW.state <> 'released' OR NEW.id IS DISTINCT FROM OLD.id OR NEW.organization_id IS DISTINCT FROM OLD.organization_id OR NEW.provider IS DISTINCT FROM OLD.provider OR NEW.device_uuid IS DISTINCT FROM OLD.device_uuid OR NEW.device_index IS DISTINCT FROM OLD.device_index OR NEW.device_name IS DISTINCT FROM OLD.device_name OR NEW.device_memory_total_bytes IS DISTINCT FROM OLD.device_memory_total_bytes OR NEW.holder_ref IS DISTINCT FROM OLD.holder_ref OR NEW.min_vram_bytes IS DISTINCT FROM OLD.min_vram_bytes OR NEW.resource_id IS DISTINCT FROM OLD.resource_id OR NEW.fencing_epoch IS DISTINCT FROM OLD.fencing_epoch OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "ALTER TABLE compute_device_leases DROP CONSTRAINT ck_compute_device_leases_scope_digest;",
    "ALTER TABLE compute_device_leases DROP COLUMN scope_digest;",
    "UPDATE alembic_version SET version_num='0053_preflight_calibrations' WHERE alembic_version.version_num = '0054_byoc_lease_scope';",
]


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except rs.ReconciliationRecordError as exc:
        return exc.code if str(exc) == exc.code else f"text-leak:{exc}"
    except Exception as exc:  # noqa: BLE001
        return f"other:{type(exc).__name__}"
    return None


# --- the SQLite world ---------------------------------------------------------------------------


class PgOrig:
    """The `orig` psycopg would attach: a `diag` naming the violated constraint."""

    def __init__(self, name: str | None) -> None:
        self.diag = type("Diag", (), {"constraint_name": name})()

    def __str__(self) -> str:
        return f"violates {self.diag.constraint_name}"


RACE = {"name": None}


def pg_name(message: str) -> str | None:
    if RACE["name"] is not None:
        return RACE["name"]
    if "compute_reconciliation_records.organization_id" in message and "record_key" in message:
        return "uq_compute_reconciliation_records_key"
    return None


class PgLikeSession(Session):
    def flush(self, objects=None):
        try:
            return super().flush(objects)
        except IntegrityError as exc:
            raise IntegrityError(
                exc.statement, exc.params, PgOrig(pg_name(str(exc.orig)))
            ) from exc.orig


class Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, session, **kw: Any) -> None:
        self.events.append(kw)


class World:
    def __init__(self) -> None:
        self.engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        # SQLite gives a column named UUID numeric affinity (an all-digit UUID would be stored as
        # a float), so the same DDL is created with TEXT ids.
        ddl = str(CreateTable(rs.ComputeReconciliationRecord.__table__).compile(self.engine))
        with self.engine.begin() as conn:
            conn.execute(text(ddl.replace(" UUID", " TEXT")))
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX uq_compute_reconciliation_records_key "
                    "ON compute_reconciliation_records (organization_id, record_key)"
                )
            )
        self.factory = sessionmaker(bind=self.engine, class_=PgLikeSession)
        self.audit = Audit()
        self.contexts: list[TenantContext] = []
        self.session = self.factory()

    def rows(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            got = conn.execute(
                text("SELECT * FROM compute_reconciliation_records ORDER BY created_at, record_key")
            ).mappings()
            return [dict(r) for r in got]

    def store(self, org: uuid.UUID = ORG, scope: str = SCOPE, request_id: str = "req-1"):
        return rb.SqlReconciliationStore(self.factory, org, scope=scope, request_id=request_id)


@contextlib.contextmanager
def world():
    w = World()

    @contextlib.contextmanager
    def scoped(factory, context):
        w.contexts.append(context)
        session = factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    rs.execute_tenant_scoped = lambda session, org, statement, params=None: session.execute(
        statement
    )
    rs.write_audit_event = w.audit
    rb.tenant_scoped_session_for = scoped
    try:
        yield w
    finally:
        rs.execute_tenant_scoped = ORIGINALS["exec"]
        rs.write_audit_event = ORIGINALS["audit"]
        rb.tenant_scoped_session_for = ORIGINALS["scoped"]
        w.session.close()
        w.engine.dispose()


def values(org: uuid.UUID = ORG, **over: Any) -> rs.RecordValues:
    job, lease = over.pop("job_id", JOB), over.pop("lease_id", LEASE)
    base: dict[str, Any] = {
        "record_key": f"{org}/{job}/{lease}",
        "project_id": PROJ,
        "job_id": job,
        "lease_id": lease,
        "provider": "local_nvidia",
        "scope_digest": SCOPE,
        "state": "TERMINATING",
        "attempts": 0,
        "last_code": "intent",
        "pending_charges_open": True,
        "request_id": "req-1",
    }
    base.update(over)
    return rs.RecordValues(**base)


def record(org: uuid.UUID = ORG, **over: Any) -> vt.ReconciliationRecord:
    state = over.pop("state", "TERMINATING")
    base: dict[str, Any] = {
        "key": f"{org}/{JOB}/{LEASE}",
        "organization_id": str(org),
        "project_id": PROJ,
        "job_id": JOB,
        "lease_id": LEASE,
        "provider": "local_nvidia",
        "state": state,
        "attempts": 0,
        "last_code": "intent",
        "pending_charges_open": state != "CLEARED",
        "request_id": "req-1",
    }
    base.update(over)
    return vt.ReconciliationRecord(**base)


ACTOR = rs.ReconciliationActor(actor_type="worker", actor_id="training-worker", request_id="req-a")
CTX = TenantContext(organization_id=ORG)
CTX2 = TenantContext(organization_id=OTHER)


# --- A: the migration ---------------------------------------------------------------------------


def rendered(action: str, revisions: str) -> list[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env=env,
    )
    check("A0", f"alembic {action} --sql exits 0 ({result.stderr[-200:]})", result.returncode == 0)
    blocks = [" ".join(b.split()) for b in result.stdout.split("\n\n")]
    return [b for b in blocks if b and not b.startswith("--") and b not in ("BEGIN;", "COMMIT;")]


def section_a54() -> None:
    """0054: the lease scope column, its CHECK and the one-way trigger, as reviewed SQL."""
    up = rendered("upgrade", "0053_preflight_calibrations:0054_byoc_lease_scope")
    down = rendered("downgrade", "0054_byoc_lease_scope:0053_preflight_calibrations")
    check("A54-1", "the 0054 upgrade is exactly the reviewed SQL", up == EXPECTED_UP_0054)
    check("A54-2", "the 0054 downgrade is exactly the reviewed SQL", down == EXPECTED_DOWN_0054)
    spec = importlib.util.spec_from_file_location(
        "m0051", ROOT / "apps" / "api" / "alembic" / "versions" / "0051_byoc_job_leases.py"
    )
    m0051 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m0051)
    restored = [s for s in down if s.startswith("CREATE OR REPLACE FUNCTION")]
    check(
        "A54-3",
        "the downgrade restores exactly 0051's one-way trigger function",
        restored == [" ".join(m0051._ONE_WAY.split()) + ";"],
    )
    check(
        "A54-4",
        "the upgraded trigger is 0051's plus exactly one clause: scope_digest never changes",
        [s for s in up if s.startswith("CREATE OR REPLACE FUNCTION")]
        == [
            restored[0].replace(
                " THEN RAISE", " OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest THEN RAISE"
            )
        ],
    )


def section_a() -> None:
    up = rendered("upgrade", "0051_byoc_job_leases:0052_compute_reconciliations")
    down = rendered("downgrade", "0052_compute_reconciliations:0051_byoc_job_leases")
    check("A1", "the upgrade is exactly the reviewed SQL", up == EXPECTED_UP)
    check("A2", "the downgrade is exactly the reviewed SQL", down == EXPECTED_DOWN)
    joined = "\n".join(up)
    check(
        "A3",
        "Law 18: ENABLE and FORCE row-level security and one tenant policy on USING and WITH CHECK",
        "ENABLE ROW LEVEL SECURITY" in joined
        and "FORCE ROW LEVEL SECURITY" in joined
        and joined.count("CREATE POLICY") == 1
        and joined.count("current_setting('app.current_organization_id', true)") == 2,
    )
    check(
        "A4",
        "sovra_app: SELECT and INSERT, UPDATE on the mutable columns only, never DELETE",
        "GRANT SELECT, INSERT ON compute_reconciliation_records" in joined
        and "GRANT UPDATE (state, attempts, last_code, pending_charges_open, request_id, generation)"
        in joined
        and not any("GRANT" in b and ("DELETE" in b or "TRUNCATE" in b or "ALL" in b) for b in up)
        and joined.count("GRANT") == 2,
    )
    check(
        "A5",
        "the downgrade lifts FORCE first, then refuses while any record exists",
        down[0] == "ALTER TABLE compute_reconciliation_records NO FORCE ROW LEVEL SECURITY;"
        and "RAISE EXCEPTION 'compute_reconciliation_records_not_empty'" in down[1],
    )
    import importlib

    migration = (
        importlib.import_module("alembic.versions.0052_compute_reconciliations") if False else None
    )
    del migration
    path = ROOT / "apps" / "api" / "alembic" / "versions" / "0052_compute_reconciliations.py"
    source = path.read_text(encoding="utf-8")
    check(
        "A6",
        "revision fits alembic_version (32) and the store's code set is the table's",
        len("0052_compute_reconciliations") <= 32
        and all(f"'{c}'" in joined for c in rs.LAST_CODES)
        and 'revision = "0052_compute_reconciliations"' in source,
    )


# --- B: the store -------------------------------------------------------------------------------


def section_b() -> None:
    with world() as w:
        s = w.session
        row = rs.insert_record(s, CTX, ACTOR, values())
        s.commit()
        check(
            "B1",
            "insert: generation 1, every value stored, the organization is the context's",
            (row.generation, row.state, row.attempts, row.last_code, row.pending_charges_open)
            == (1, "TERMINATING", 0, "intent", True)
            and (row.organization_id, row.record_key, row.scope_digest, row.request_id)
            == (ORG, f"{ORG}/{JOB}/{LEASE}", SCOPE, "req-1")
            and (row.project_id, row.job_id, row.lease_id, row.provider)
            == (PROJ, JOB, LEASE, "local_nvidia"),
        )
        check(
            "B2",
            "insert writes one content-free audit row in the same session",
            w.audit.events
            == [
                {
                    "organization_id": ORG,
                    "actor_type": "worker",
                    "actor_id": "training-worker",
                    "action": "compute_reconciliation_record.insert",
                    "resource_type": "compute_reconciliation_record",
                    "resource_id": str(row.id),
                    "request_id": "req-a",
                    "details": {
                        "provider": "local_nvidia",
                        "state": "TERMINATING",
                        "attempts": 0,
                        "last_code": "intent",
                        "generation": 1,
                    },
                }
            ],
        )
        got = rs.read_record(s, CTX, f"{ORG}/{JOB}/{LEASE}")
        check("B3", "read returns the stored row", got is not None and got.id == row.id)
        check(
            "B4",
            "another organization's context reads nothing (the store filters by tenant too)",
            rs.read_record(s, CTX2, f"{ORG}/{JOB}/{LEASE}") is None,
        )
        check(
            "B5", "an unknown key reads nothing", rs.read_record(s, CTX, f"{ORG}/{JOB}/x") is None
        )
        check(
            "B6",
            "a non-string key is invalid_request",
            code_of(lambda: rs.read_record(s, CTX, 7)) == "invalid_request",
        )
        check(
            "B7",
            "a second insert of the key is record_conflict, never a second row",
            code_of(lambda: rs.insert_record(s, CTX, ACTOR, values())) == "record_conflict"
            and len(w.rows()) == 1,
        )
        RACE["name"] = "some_other_constraint"
        try:
            try:
                rs.insert_record(
                    s,
                    CTX,
                    ACTOR,
                    values(lease_id="66666666-6666-4666-8666-666666666666", job_id=JOB),
                )
                other = None
                rs.insert_record(
                    s,
                    CTX,
                    ACTOR,
                    values(lease_id="66666666-6666-4666-8666-666666666666", job_id=JOB),
                )
            except IntegrityError as exc:
                other = exc
            except rs.ReconciliationRecordError as exc:
                other = exc
        finally:
            RACE["name"] = None
        check(
            "B8",
            "an integrity error that is not the key race propagates as itself (Law 17)",
            isinstance(other, IntegrityError),
        )
        s.rollback()
        updated = rs.update_record(
            s,
            CTX,
            ACTOR,
            values(
                state="RECONCILIATION_REQUIRED",
                attempts=3,
                last_code="attempts_exhausted",
                request_id="req-2",
            ),
            expected_generation=1,
        )
        s.commit()
        check(
            "B9",
            "update: exactly the seen generation becomes the next, the mutable values change",
            (
                updated.generation,
                updated.state,
                updated.attempts,
                updated.last_code,
                updated.request_id,
            )
            == (2, "RECONCILIATION_REQUIRED", 3, "attempts_exhausted", "req-2")
            and updated.pending_charges_open is True
            and updated.id == row.id,
        )
        check(
            "B10",
            "update audits the new state and generation",
            w.audit.events[-1]["action"] == "compute_reconciliation_record.update"
            and w.audit.events[-1]["details"]
            == {
                "provider": "local_nvidia",
                "state": "RECONCILIATION_REQUIRED",
                "attempts": 3,
                "last_code": "attempts_exhausted",
                "generation": 2,
            },
        )
        before = len(w.audit.events)
        check(
            "B11",
            "a writer holding a stale generation is record_conflict and changes nothing",
            code_of(lambda: rs.update_record(s, CTX, ACTOR, values(), expected_generation=1))
            == "record_conflict"
            and w.rows()[0]["generation"] == 2
            and len(w.audit.events) == before,
        )
        check(
            "B12",
            "an update from another scope matches nothing (record_conflict)",
            code_of(
                lambda: rs.update_record(
                    s, CTX, ACTOR, values(scope_digest="0" * 64), expected_generation=2
                )
            )
            == "record_conflict",
        )
        check(
            "B13",
            "an update in another organization's context matches nothing",
            code_of(lambda: rs.update_record(s, CTX2, ACTOR, values(OTHER), expected_generation=2))
            == "record_conflict",
        )
        for i, bad in enumerate((0, -1, True, "2", 2.0, None)):
            check(
                "B14",
                f"a malformed expected generation is invalid_request ({i})",
                code_of(
                    lambda b=bad: rs.update_record(s, CTX, ACTOR, values(), expected_generation=b)
                )
                == "invalid_request",
            )
        s.rollback()
        last = rs.update_record(
            s,
            CTX,
            ACTOR,
            values(
                state="CLEARED", attempts=5, last_code="verified_absent", pending_charges_open=False
            ),
            expected_generation=2,
        )
        check(
            "B15",
            "the bounds are inclusive: 5 attempts, a CLEARED record without a charge",
            last.generation == 3,
        )
        s.commit()
        long_id = "a" * 128
        ok = rs.insert_record(
            s,
            CTX,
            ACTOR,
            values(job_id=long_id, lease_id=long_id, project_id=long_id, request_id=long_id),
        )
        check("B16", "128-character ids are accepted", ok.generation == 1)
        s.commit()
    bad_cases = {
        "not RecordValues": "x",
        "project id": values(project_id="-bad"),
        "job id": values(job_id="a/b"),
        "lease id": values(lease_id=""),
        "request id": values(request_id="r" * 129),
        "job id 129": values(job_id="j" * 129),
        "key of another org": values(record_key=f"{OTHER}/{JOB}/{LEASE}"),
        "key out of order": values(record_key=f"{ORG}/{LEASE}/{JOB}"),
        "key with a trailing space": values(record_key=f"{ORG}/{JOB}/{LEASE} "),
        "key differing in case": values(job_id="JOB-A", record_key=f"{ORG}/job-a/{LEASE}"),
        "provider in upper case": values(provider="LOCAL_NVIDIA"),
        "provider with a space": values(provider=" local_nvidia"),
        "code in upper case": values(last_code="INTENT"),
        "code with a space": values(last_code="intent "),
        "provider": values(provider="aws"),
        "scope uppercase": values(scope_digest="A" * 64),
        "scope short": values(scope_digest="a" * 63),
        "scope long": values(scope_digest="a" * 65),
        "scope not str": values(scope_digest=None),
        "state": values(state="DONE"),
        "code": values(last_code="cluster_unreachable"),
        "attempts -1": values(attempts=-1),
        "attempts 6": values(attempts=6),
        "attempts bool": values(attempts=True),
        "attempts str": values(attempts="1"),
        "cleared with a charge": values(
            state="CLEARED", last_code="verified_absent", pending_charges_open=True
        ),
        "unresolved without a charge": values(
            state="RECONCILIATION_REQUIRED", pending_charges_open=False
        ),
        "charge not bool": values(pending_charges_open=1),
        "id not str": values(project_id=5),
    }
    with world() as w:
        for name, bad in bad_cases.items():
            check(
                "B17",
                f"{name} -> invalid_request, nothing stored",
                code_of(lambda b=bad: rs.insert_record(w.session, CTX, ACTOR, b))
                == "invalid_request"
                and not w.rows(),
            )
            check(
                "B18",
                f"{name} -> invalid_request on update too",
                code_of(
                    lambda b=bad: rs.update_record(w.session, CTX, ACTOR, b, expected_generation=1)
                )
                == "invalid_request",
            )
    check(
        "B19",
        "a refusal's text is its code only",
        str(rs.ReconciliationRecordError("record_conflict")) == "record_conflict",
    )
    try:
        rs.ReconciliationRecordError("nope")
        unknown = False
    except ValueError:
        unknown = True
    check("B20", "an unknown error code is refused", unknown)
    for i, near in enumerate(
        (" record_conflict", "RECORD_CONFLICT", "Record_conflict", "record_conflict\n")
    ):
        try:
            rs.ReconciliationRecordError(near)
            loose = True
        except ValueError:
            loose = False
        check("B20b", f"an error code is matched exactly, never normalized ({i})", not loose)
    check(
        "B21",
        "the store's closed sets",
        rs.STATES == vt.STATES[:1] + (vt.CLEARED, vt.RECONCILIATION_REQUIRED)
        and rs.PROVIDERS == ("local_nvidia", "byoc_kubernetes")
        and set(rs.LAST_CODES)
        == {"intent", "verified_absent", "already_absent", *vt.RECONCILIATION_CODES}
        and rs.MAX_ATTEMPTS == vt.MAX_ATTEMPTS_CAP,
    )


# --- C: the binding -----------------------------------------------------------------------------


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def section_c() -> None:
    with world() as w:
        a = w.store()
        key = f"{ORG}/{JOB}/{LEASE}"
        check("C1", "an absent key reads None", run(a.read(key)) is None)
        run(a.write(record()))
        check(
            "C2",
            "the first write of a key read absent inserts generation 1",
            [r["generation"] for r in w.rows()] == [1],
        )
        check(
            "C3",
            "every unit of work runs in this organization's tenant context",
            w.contexts and all(c == TenantContext(organization_id=ORG) for c in w.contexts),
        )
        run(
            a.write(
                record(state="RECONCILIATION_REQUIRED", attempts=2, last_code="attempts_exhausted")
            )
        )
        check(
            "C4",
            "a later write is the fenced update to the next generation",
            [(r["generation"], r["state"]) for r in w.rows()] == [(2, "RECONCILIATION_REQUIRED")],
        )
        b = w.store()
        got = run(b.read(key))
        check(
            "C5",
            "a read maps the stored row field for field",
            got
            == record(state="RECONCILIATION_REQUIRED", attempts=2, last_code="attempts_exhausted"),
        )
        run(a.write(record()))
        try:
            run(b.write(record(state="CLEARED", attempts=1, last_code="verified_absent")))
            stale = None
        except Exception as exc:  # noqa: BLE001
            stale = exc
        check(
            "C6",
            "a second store that read an older generation cannot overwrite (record_conflict)",
            isinstance(stale, rs.ReconciliationRecordError)
            and stale.code == "record_conflict"
            and w.rows()[0]["state"] == "TERMINATING",
        )
        try:
            run(b.write(record()))
            still = None
        except Exception as exc:  # noqa: BLE001
            still = exc
        check(
            "C7",
            "a refused writer stays stale (its seen generation is unchanged)",
            isinstance(still, rs.ReconciliationRecordError),
        )
        c = w.store()
        try:
            run(c.write(record()))
            unread = None
        except rb.StaleRecordError as exc:
            unread = str(exc)
        check(
            "C8",
            "a write for a key this store never read is refused",
            unread == "record_not_read" and w.rows()[0]["generation"] == 3,
        )
        run(c.read(key))
        try:
            run(c.write(record(OTHER, key=key)))
            mismatch = None
        except rs.ReconciliationRecordError as exc:
            mismatch = exc.code
        check(
            "C9",
            "a record naming another organization is invalid_request",
            mismatch == "invalid_request",
        )
        for i, near in enumerate((str(ORG) + " ", " " + str(ORG), str(ORG).replace("-", ""))):
            try:
                run(c.write(record(organization_id=near)))
                loose = True
            except rs.ReconciliationRecordError:
                loose = False
            check(
                "C9b", f"the record's organization must equal the store's exactly ({i})", not loose
            )
        try:
            run(c.write({"key": key}))
            typed = False
        except TypeError:
            typed = True
        check("C10", "a non-record is refused", typed)
        other_scope = w.store(scope=hashlib.sha256(b"byoc_kubernetes\nkind-x\nns").hexdigest())
        try:
            run(other_scope.read(key))
            scoped = None
        except rb.ScopeMismatchError as exc:
            scoped = str(exc)
        check(
            "C11",
            "a record from another scope reads as reconciliation_scope_mismatch",
            scoped == "reconciliation_scope_mismatch",
        )
        try:
            run(other_scope.write(record()))
            blind = None
        except rb.StaleRecordError as exc:
            blind = str(exc)
        check(
            "C12",
            "...and that store cannot write it either",
            blind == "record_not_read" and w.rows()[0]["generation"] == 3,
        )
        check(
            "C13",
            "another organization's store reads the key as absent",
            run(w.store(OTHER).read(key)) is None,
        )
        run(c.write(record(state="CLEARED", attempts=1, last_code="verified_absent")))
        check(
            "C14",
            "the written row carries this store's scope",
            w.rows()[0]["scope_digest"] == SCOPE and w.rows()[0]["state"] == "CLEARED",
        )
    check(
        "C15",
        "scope_digest is sha256 over newline-joined parts",
        rb.scope_digest("byoc_kubernetes", "ctx", "ns")
        == hashlib.sha256(b"byoc_kubernetes\nctx\nns").hexdigest()
        and rb.scope_digest("local_nvidia") == SCOPE,
    )
    check(
        "C16",
        "a different context or namespace is a different scope",
        len(
            {
                rb.scope_digest("byoc_kubernetes", "a", "n"),
                rb.scope_digest("byoc_kubernetes", "b", "n"),
                rb.scope_digest("byoc_kubernetes", "a", "m"),
            }
        )
        == 3,
    )
    for i, parts in enumerate(
        (("byoc_kubernetes\n", "a"), ("byoc_kubernetes", "a\nb"), ("byoc_kubernetes", "a", "n\n"))
    ):
        try:
            rb.scope_digest(*parts)
            refused = False
        except ValueError:
            refused = True
        check("C17", f"a newline in any scope part is refused ({i})", refused)
    try:
        rb.SqlReconciliationStore(lambda: None, str(ORG), scope=SCOPE, request_id="r")
        typed = False
    except TypeError:
        typed = True
    check("C18", "the organization must be a UUID", typed)
    try:
        rb.SqlReconciliationStore.from_environment({}, ORG, scope=SCOPE, request_id="r")
        no_url = False
    except ValueError:
        no_url = True
    check("C19", "from_environment needs SOVRA_DATABASE_URL", no_url)
    built = rb.SqlReconciliationStore.from_environment(
        {"SOVRA_DATABASE_URL": "sqlite://"}, ORG, scope=SCOPE, request_id="req-z"
    )
    check(
        "C20",
        "from_environment binds organization, scope and actor",
        (built._context.organization_id, built._scope, built._actor)
        == (ORG, SCOPE, rs.ReconciliationActor("worker", "training-worker", "req-z")),
    )
    check(
        "C21",
        "the binding satisfies FTF-0808's ReconciliationStore port",
        asyncio.iscoroutinefunction(rb.SqlReconciliationStore.read)
        and asyncio.iscoroutinefunction(rb.SqlReconciliationStore.write),
    )


# --- D: the alert event -------------------------------------------------------------------------


def alert_fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "organization_id": str(ORG),
        "project_id": PROJ,
        "job_id": JOB,
        "lease_id": LEASE,
        "request_id": "req-1",
        "provider": "local_nvidia",
        "code": "attempts_exhausted",
        "attempts": 3,
    }
    base.update(over)
    return base


def accepted(fields: dict[str, Any]) -> bool:
    try:
        cft.emit_event("reconciliation_alert", fields)
    except cft.ContentFreeTelemetryError:
        return False
    return True


def section_d() -> None:
    schema = cft.EVENT_SCHEMAS["reconciliation_alert"]
    check(
        "D1",
        "a closed kind with exactly these fields, all required but the attempt count",
        "reconciliation_alert" in cft.EVENT_KINDS
        and set(schema) == set(alert_fields())
        and {n for n, spec in schema.items() if not spec.required} == {"attempts"}
        and schema["attempts"].kind == "count",
    )
    check("D2", "a well-formed alert is accepted", accepted(alert_fields()))
    for code in vt.RECONCILIATION_CODES:
        check(
            "D3",
            f"every FTF-0808 reconciliation code is an alert code ({code})",
            accepted(alert_fields(code=code)),
        )
    check(
        "D4",
        "the alert's code set is exactly FTF-0808's",
        cft.RECONCILIATION_ALERT_CODES == vt.RECONCILIATION_CODES
        and cft.COMPUTE_PROVIDERS == ("local_nvidia", "byoc_kubernetes"),
    )
    for name, bad in {
        "a provider code": alert_fields(code="cluster_unreachable"),
        "free text code": alert_fields(code="Job sovra-x in ns stuck"),
        "another provider": alert_fields(provider="aws"),
        "negative attempts": alert_fields(attempts=-1),
        "text attempts": alert_fields(attempts="3"),
        "an open-charge field": {**alert_fields(), "pending_charges_open": True},
        "float attempts": alert_fields(attempts=1.0),
        "namespace field": {**alert_fields(), "namespace": "sovra-jobs"},
        "job name field": {**alert_fields(), "job_name": "sovra-job-x"},
        "holder field": {**alert_fields(), "holder_ref": "holder-1"},
        "detail field": {**alert_fields(), "detail": "x"},
        "id with spaces": alert_fields(job_id="a b"),
    }.items():
        check("D5", f"refused: {name}", not accepted(bad))
    for field in alert_fields():
        partial = alert_fields()
        del partial[field]
        check(
            "D6",
            f"without {field}: {'accepted' if field == 'attempts' else 'refused'}",
            accepted(partial) is (field == "attempts"),
        )


# --- E: the local CLI ---------------------------------------------------------------------------


class Leases:
    """The local_nvidia provider's LeaseStore port: one lease, releasable or stuck."""

    def __init__(self, holder: str = "holder-1") -> None:
        self.row = lp.LeaseRow(
            lease_id=LEASE,
            holder_ref=holder,
            state="active",
            device_index=0,
            device_uuid="GPU-sim-0001",
            device_name="SIMULATED",
            device_memory_total_bytes=80 * 1024**3,
            min_vram_bytes=1,
            fencing_epoch=1,
            acquired_at="2026-12-02T00:00:00+00:00",
            released_at=None,
        )
        self.stuck = False
        self.broken_get = False
        self.calls: list[str] = []
        self.release_args: list[tuple[str, int]] = []

    def acquire(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("not used")

    def get(self, lease_id: uuid.UUID) -> lp.LeaseRow:
        self.calls.append("get")
        if self.broken_get:
            raise RuntimeError("down")
        if str(lease_id) != LEASE:
            raise lp.LeaseStoreRefused("lease_not_found")
        return self.row

    def release(self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int) -> Any:
        # FTF-0802-F1: the release is bound to the lease's holder AND fencing epoch.
        self.calls.append("release")
        self.release_args.append((holder_ref, fencing_epoch))
        if (holder_ref, fencing_epoch) != (self.row.holder_ref, self.row.fencing_epoch):
            raise lp.LeaseStoreRefused(
                "lease_holder_mismatch" if holder_ref != self.row.holder_ref else "stale_epoch"
            )
        if self.stuck:
            raise (
                lp.LeaseStoreRefused("lease_store_unavailable")
                if hasattr(lp, "LeaseStoreRefused")
                else RuntimeError()
            )
        already = self.row.state == "released"
        if not already:
            self.row = lp.LeaseRow(
                **{
                    **self.row.__dict__,
                    "state": "released",
                    "released_at": "2026-12-02T00:01:00+00:00",
                }
            )
        return self.row, already


async def _no_sleep(_s: float) -> None:
    return None


# FTF-0802-F1 (CLAUDE.md "GPU evidence until release"): a local terminate kills and verifies the
# lease's trainer and probes the device free with nvidia-smi before it releases. Here nvidia-smi
# is SIMULATED by a scripted HostAccess (the CLI's `host`), the trainer facts are a fake
# (worker.TRAINER_FACTS patched), and the trainer is a REAL process group on this host that the
# real kill_group_and_verify kills and verifies gone. Production never fakes a GPU.
SIM_DEVICE = "GPU-sim-0001"
GPU_LIST_ARGV = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
GPU_APPS_ARGV = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader")


class SimHost:
    """Scripted nvidia-smi: `gpus` lists this host's devices, `apps` its compute processes; a
    None answer exits nonzero."""

    def __init__(self, gpus: str | None = SIM_DEVICE + "\n", apps: str | None = "") -> None:
        self.answers = {GPU_LIST_ARGV: gpus, GPU_APPS_ARGV: apps}
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Any, timeout: float) -> Any:
        from workers.training.nvidia_environment_validation import CommandResult

        argv = tuple(argv)
        self.calls.append(argv)
        answer = self.answers.get(argv)
        if answer is None:
            return CommandResult(returncode=9, stdout="", stderr="simulated failure")
        return CommandResult(returncode=0, stdout=answer, stderr="")

    def system(self) -> str:
        return "Linux"

    def read_text(self, path: str) -> str | None:
        return None

    def exists(self, path: str) -> bool:
        return False


class Trainer:
    """A real trainer stand-in: a process group leader on THIS host (`sleep`), with the identity
    the supervisor would record for it."""

    def __init__(self) -> None:
        from workers.training import process_identity as pi

        self.proc = subprocess.Popen(["sleep", "120"], start_new_session=True)
        identity = None
        for _ in range(100):
            identity = pi.identity_of(self.proc.pid)
            if identity is not None:
                break
            import time

            time.sleep(0.01)
        self.identity: Any = identity

    def gone(self) -> bool:
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return False
        return True

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()


class Facts:
    """Fake termination facts: the trainer identities recorded for the lease, the reap-due answer,
    or a store that cannot be read."""

    def __init__(self, trainers: list[Any] | None = None, *, due: bool = False, fail: bool = False):
        self._trainers = list(trainers or [])
        self._due, self._fail = due, fail
        self.asked: list[str] = []

    def trainers(self, lease_id: uuid.UUID) -> list[Any]:
        self.asked.append(str(lease_id))
        if self._fail:
            raise RuntimeError("trainer store down")
        return list(self._trainers)

    def reap_due(self, lease_id: uuid.UUID) -> bool:
        return self._due


class CLI:
    def __init__(self, w: World) -> None:
        self.w = w
        self.leases = Leases()
        self.store_calls: list[tuple[uuid.UUID, str]] = []
        self.no_store = False
        self.host: Any = SimHost()
        # Default: no trainer recorded and the lease past its expiry + grace (reap due), so the
        # device verified free on the simulated host is what lets the lease release.
        self.facts: Any = Facts(due=True)
        self.facts_calls: list[uuid.UUID] = []
        worker.VERIFIED_SLEEP = _no_sleep

        def factory(environ, org, scope):
            self.store_calls.append((org, scope))
            return None if self.no_store else w.store(org, scope, request_id="req-cli")

        def trainer_facts(environ, org):
            self.facts_calls.append(org)
            return self.facts

        worker.RECONCILIATION_STORE = factory
        worker.TRAINER_FACTS = trainer_facts

    def __call__(
        self, *argv: str, env: dict | None = None, host: Any = "default"
    ) -> tuple[int, dict, list[dict]]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = worker.main(
                list(argv),
                env=env or {},
                host=self.host if host == "default" else host,
                lease_store=self.leases,
            )
        try:
            payload = json.loads(out.getvalue())
        except ValueError:
            payload = {}
        events = []
        for line in err.getvalue().splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                events.append({"raw": line})
        return rc, payload, events


def local(op: str, *extra: str, org: str = str(ORG)) -> list[str]:
    if op == "terminate-verified":
        return [
            "device-lease",
            op,
            "--organization-id",
            org,
            "--project-id",
            PROJ,
            "--job-id",
            JOB,
            "--lease-id",
            LEASE,
            "--holder-ref",
            "holder-1",
            "--fencing-epoch",
            "1",
            *extra,
        ]
    return [
        "device-lease",
        op,
        "--organization-id",
        org,
        "--holder-ref",
        "holder-1",
        "--fencing-epoch",
        "1",
        *extra,
    ]


def alerts(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("event") == "reconciliation_alert"]


def restore() -> None:
    worker.RECONCILIATION_STORE = ORIGINALS["store"]
    worker.VERIFIED_SLEEP = ORIGINALS["sleep"]
    worker._event_to_stderr = ORIGINALS["sink"]
    worker.TRAINER_FACTS = ORIGINALS["facts"]
    vt.terminate_and_verify = ORIGINALS["tav"]


def section_e() -> None:
    key = f"{ORG}/{JOB}/{LEASE}"
    try:
        with world() as w:
            cli = CLI(w)
            trainer = Trainer()
            try:
                cli.facts = Facts([trainer.identity])
                rc, out, events = cli(*local("terminate-verified"))
                trainer_gone = trainer.gone()
            finally:
                trainer.stop()
            check(
                "E1",
                f"terminate-verified on a releasable lease: CLEARED, exit 0 ({rc} {out.get('code')})",
                rc == 0
                and out.get("status") == "CLEARED"
                and out.get("attempts") == 1
                and out.get("pending_charges_open") is False,
            )
            check(
                "E1a",
                "FTF-0802-F1: CLEARED only after the lease's recorded trainer (a real process "
                "group on this host) was killed and verified gone, this host's (simulated) "
                "nvidia-smi listed the device and showed no compute process on it, and the "
                "release was bound to the holder and fencing epoch",
                trainer.identity is not None
                and trainer_gone
                and cli.facts.asked == [LEASE]
                and cli.facts_calls == [ORG]
                and cli.host.calls == [GPU_LIST_ARGV, GPU_APPS_ARGV]
                and cli.leases.release_args == [("holder-1", 1)]
                and cli.leases.row.state == "released",
            )
            check(
                "E2",
                "the record went TERMINATING then CLEARED (two fenced writes)",
                [(r["state"], r["generation"], r["last_code"]) for r in w.rows()]
                == [("CLEARED", 2, "verified_absent")]
                and [e["details"]["state"] for e in w.audit.events] == ["TERMINATING", "CLEARED"],
            )
            check(
                "E3",
                "the lease was released exactly once, after a holder pre-read",
                cli.leases.calls.count("release") == 1 and cli.leases.calls[0] == "get",
            )
            check(
                "E4",
                "the store is bound to the organization and the local scope",
                cli.store_calls == [(ORG, SCOPE)],
            )
            check(
                "E5",
                "progress events are content-free log events; no alert",
                alerts(events) == []
                and any(
                    e.get("message_code") == "reconciliation_cleared" and e.get("job_id") == JOB
                    for e in events
                )
                and all(e.get("event") == "log" for e in events),
            )
            calls = len(cli.leases.calls)
            rc, out, events = cli(*local("reconcile", "--key", key))
            check(
                "E6",
                "reconcile on a CLEARED key: replay, exit 0, no provider call at all",
                rc == 0
                and out.get("status") == "CLEARED"
                and out.get("replayed") is True
                and len(cli.leases.calls) == calls
                and events == [],
            )
            check("E7", "...and the record is untouched", w.rows()[0]["generation"] == 2)
        # FTF-0802-F1 (the decertifying fault: a local terminate-verified cleared while the trainer
        # ran): a local terminate that cannot verify the device free is RECONCILIATION_REQUIRED
        # with the charge open and ONE alert -- never CLEARED, and the lease is never released.
        real_provider = worker.LocalNvidiaProvider
        blocked_cases = (
            ("no-trainer-facts", {"facts": None}, None, False),
            ("trainer-unverified", {}, "unverified", True),
            ("trainer-store-unavailable", {"facts": Facts(fail=True)}, None, True),
            ("device-busy", {"host": SimHost(apps=SIM_DEVICE + ", 4242\n")}, None, True),
            ("device-on-another-host", {"host": SimHost(gpus="GPU-sim-9999\n")}, None, True),
            ("gpu-probe-unreadable", {"host": SimHost(gpus=None)}, None, True),
            ("no-trainer-not-expired", {"facts": Facts(due=False)}, None, False),
            ("trainer-on-another-host", {"other_host_trainer": True}, None, True),
        )
        for name, setup, kill_verdict, with_trainer in blocked_cases:
            with world() as w:
                cli = CLI(w)
                trainer = Trainer() if with_trainer else None
                try:
                    if trainer is not None:
                        cli.facts = Facts([trainer.identity])
                    if "facts" in setup:
                        cli.facts = setup["facts"]
                    if "host" in setup:
                        cli.host = setup["host"]
                    if setup.get("other_host_trainer"):
                        cli.facts = Facts([dataclasses.replace(trainer.identity, host_id="0" * 64)])
                    if kill_verdict is not None:

                        def injected(verdict: str = kill_verdict, **kw: Any) -> Any:
                            return real_provider(**kw, kill_and_verify=lambda _identity: verdict)

                        worker.LocalNvidiaProvider = injected
                    try:
                        rc, out, events = cli(*local("terminate-verified"))
                    finally:
                        worker.LocalNvidiaProvider = real_provider
                    still_running = trainer is not None and trainer.proc.poll() is None
                finally:
                    if trainer is not None:
                        trainer.stop()
                rows = w.rows()
                check(
                    f"E1-blocked-{name}",
                    f"{name}: RECONCILIATION_REQUIRED termination_blocked, exit 3, the charge "
                    f"open, one alert, the lease never released ({rc} {out.get('code')})",
                    rc == 3
                    and out.get("status") == "RECONCILIATION_REQUIRED"
                    and out.get("code") == "termination_blocked"
                    and out.get("pending_charges_open") is True
                    and [(r["state"], r["pending_charges_open"]) for r in rows]
                    == [("RECONCILIATION_REQUIRED", 1)]
                    and len(alerts(events)) == 1
                    and "release" not in cli.leases.calls
                    and cli.leases.row.state == "active",
                )
                if name in ("trainer-unverified", "trainer-on-another-host"):
                    check(
                        f"E1-running-{name}",
                        "the trainer that could not be verified gone is still running (never "
                        "touched on another host), and the lease stays held",
                        still_running,
                    )
        with world() as w:
            cli = CLI(w)
            cli.leases.stuck = True
            rc, out, events = cli(*local("terminate-verified"))
            check(
                "E8",
                f"a lease that will not release: RECONCILIATION_REQUIRED, exit 3 ({rc} {out.get('code')})",
                rc == 3
                and out.get("status") == "RECONCILIATION_REQUIRED"
                and out.get("code") == "attempts_exhausted"
                and out.get("attempts") == vt.DEFAULT_MAX_ATTEMPTS
                and out.get("pending_charges_open") is True,
            )
            check(
                "E9",
                "the record keeps the pending charge open",
                [(r["state"], r["pending_charges_open"], r["attempts"]) for r in w.rows()]
                == [("RECONCILIATION_REQUIRED", True, vt.DEFAULT_MAX_ATTEMPTS)],
            )
            got = alerts(events)
            check(
                "E10",
                "exactly one reconciliation_alert, delivered",
                len(got) == 1
                and out.get("alert_raised") is True
                and out.get("alert_delivered") is True,
            )
            check(
                "E11",
                "the alert carries exactly the closed fields",
                got
                and got[0]
                == {
                    "event": "reconciliation_alert",
                    "organization_id": str(ORG),
                    "project_id": PROJ,
                    "job_id": JOB,
                    "lease_id": LEASE,
                    "request_id": got[0].get("request_id"),
                    "provider": "local_nvidia",
                    "code": "attempts_exhausted",
                    "attempts": vt.DEFAULT_MAX_ATTEMPTS,
                }
                and str(got[0].get("request_id", "")).startswith("terminate-"),
            )
            check(
                "E12",
                "no holder, device or free text reaches the event stream",
                "holder-1" not in json.dumps(events) and "GPU-sim" not in json.dumps(events),
            )
            rc, out, events = cli(*local("reconcile", "--key", key))
            check(
                "E13",
                "reconcile of a still-stuck lease: one more alert for this run, exit 3",
                rc == 3
                and len(alerts(events)) == 1
                and w.rows()[0]["state"] == "RECONCILIATION_REQUIRED",
            )
            cli.leases.stuck = False
            rc, out, events = cli(*local("reconcile", "--key", key))
            check(
                "E14",
                "reconcile once the lease releases: CLEARED, exit 0, no alert",
                rc == 0
                and out.get("status") == "CLEARED"
                and alerts(events) == []
                and w.rows()[0]["state"] == "CLEARED"
                and not w.rows()[0]["pending_charges_open"],
            )
            check(
                "E15",
                "reconcile drove a fresh request id and the stored ids",
                str(out.get("record", {}).get("request_id", "")).startswith("reconcile-")
                and out["record"]["job_id"] == JOB
                and out["record"]["project_id"] == PROJ,
            )
        with world() as w:
            cli = CLI(w)
            cli.leases.stuck = True

            def broken(event):
                if event.kind == "reconciliation_alert":
                    raise OSError("sink down")
                ORIGINALS["sink"](event)

            worker._event_to_stderr = broken
            rc, out, events = cli(*local("terminate-verified"))
            worker._event_to_stderr = ORIGINALS["sink"]
            check(
                "E16",
                "a failing alert sink: reported undelivered, the stored state unchanged",
                rc == 3
                and out.get("alert_raised") is True
                and out.get("alert_delivered") is False
                and w.rows()[0]["state"] == "RECONCILIATION_REQUIRED"
                and w.rows()[0]["pending_charges_open"] == 1,
            )
            orig_emit = worker.emit_event

            def refusing(kind, fields):
                if kind == "reconciliation_alert":
                    raise cft.ContentRefusedError("x")
                return orig_emit(kind, fields)

            worker.emit_event = refusing
            rc, out, events = cli(*local("reconcile", "--key", key))
            worker.emit_event = orig_emit
            check(
                "E17",
                "an alert the schema refuses is undelivered; the state is still stored",
                rc == 3
                and out.get("alert_delivered") is False
                and w.rows()[0]["state"] == "RECONCILIATION_REQUIRED",
            )
        with world() as w:
            cli = CLI(w)
            rs.insert_record(w.session, TenantContext(organization_id=OTHER), ACTOR, values(OTHER))
            w.session.commit()
            unknown = cli(*local("reconcile", "--key", f"{ORG}/{JOB}/{uuid.uuid4()}"))
            foreign = cli(*local("reconcile", "--key", f"{OTHER}/{JOB}/{LEASE}"))
            check(
                "E18",
                "an unknown key and another organization's key answer identically",
                unknown == foreign
                and unknown[0] == 3
                and unknown[1].get("code") == "reconciliation_record_not_found"
                and unknown[1].get("status") == "REFUSED"
                and unknown[1].get("attempts") == 0
                and unknown[1].get("record") is None,
            )
            check("E19", "...with no provider call", cli.leases.calls == [])
            rs.insert_record(w.session, CTX, ACTOR, values(provider="byoc_kubernetes"))
            w.session.commit()
            rc, out, _ = cli(*local("reconcile", "--key", f"{ORG}/{JOB}/{LEASE}"))
            check(
                "E20",
                "a record of another provider is not this command's (not found)",
                (rc, out.get("code")) == (3, "reconciliation_record_not_found")
                and cli.leases.calls == [],
            )
        with world() as w:
            cli = CLI(w)
            rs.insert_record(
                w.session,
                CTX,
                ACTOR,
                values(scope_digest=rb.scope_digest("byoc_kubernetes", "kind-x", "ns")),
            )
            w.session.commit()
            for op in ("terminate-verified", "reconcile"):
                extra = () if op == "terminate-verified" else ("--key", f"{ORG}/{JOB}/{LEASE}")
                rc, out, _ = cli(*local(op, *extra))
                check(
                    "E21",
                    f"{op}: a record written from another scope is refused, nothing terminated",
                    (rc, out.get("status"), out.get("code"))
                    == (3, "REFUSED", "reconciliation_scope_mismatch")
                    and "release" not in cli.leases.calls,
                )
        with world() as w:
            cli = CLI(w)
            cli.no_store = True
            for op in ("terminate-verified", "reconcile"):
                extra = () if op == "terminate-verified" else ("--key", f"{ORG}/{JOB}/{LEASE}")
                rc, out, _ = cli(*local(op, *extra))
                check(
                    "E22",
                    f"{op}: no database -> REFUSED reconciliation_store_not_configured, no provider call",
                    (rc, out.get("status"), out.get("code"), out.get("attempts"))
                    == (3, "REFUSED", "reconciliation_store_not_configured", 0)
                    and cli.leases.calls == [],
                )
        with world() as w:
            cli = CLI(w)

            class Down:
                async def read(self, key):
                    raise RuntimeError("db down")

                async def write(self, record):
                    raise AssertionError("never")

            worker.RECONCILIATION_STORE = lambda environ, org, scope: Down()
            rc, out, _ = cli(*local("terminate-verified"))
            check(
                "E23",
                "an unreadable record store terminates nothing",
                (rc, out.get("code")) == (3, "reconciliation_store_unavailable")
                and cli.leases.calls == [],
            )
        with world() as w:
            cli = CLI(w)
            cli.leases = Leases(holder="someone-else")
            rc, out, _ = cli(*local("terminate-verified"))
            check(
                "E24",
                "another holder's lease: REFUSED cleanup_owner_mismatch, not released",
                (rc, out.get("code")) == (3, "cleanup_owner_mismatch")
                and "release" not in cli.leases.calls,
            )
        seen: list[vt.TerminationRequest] = []

        async def capture(request, **kw):
            seen.append(request)
            return vt.TerminationResult(status="CLEARED", code="cleared", attempts=1)

        with world() as w:
            cli = CLI(w)
            vt.terminate_and_verify = capture
            for flags, expect in (
                ((), (vt.DEFAULT_MAX_ATTEMPTS, vt.DEFAULT_DEADLINE_SECONDS)),
                (("--max-attempts", "1", "--deadline-seconds", "0.5"), (1, 0.5)),
                (("--max-attempts", "5", "--deadline-seconds", "900"), (5, 900.0)),
            ):
                seen.clear()
                rc, _, _ = cli(*local("terminate-verified", *flags))
                req = seen[0] if seen else None
                check(
                    "E25",
                    f"limits {flags} reach the request",
                    rc == 0
                    and req is not None
                    and (req.max_attempts, req.deadline_seconds) == expect,
                )
                check(
                    "E26",
                    "the request is exactly the command's",
                    req is not None
                    and (
                        req.organization_id,
                        req.project_id,
                        req.job_id,
                        req.lease_id,
                        req.provider,
                        req.holder_ref,
                        req.fencing_epoch,
                    )
                    == (str(ORG), PROJ, JOB, LEASE, "local_nvidia", "holder-1", 1)
                    and req.request_id.startswith("terminate-")
                    and req.backoff_seconds == vt.DEFAULT_BACKOFF_SECONDS,
                )
            rs.insert_record(
                w.session,
                CTX,
                ACTOR,
                values(state="RECONCILIATION_REQUIRED", attempts=3, last_code="attempts_exhausted"),
            )
            w.session.commit()
            seen.clear()
            rc, _, _ = cli(
                *local(
                    "reconcile",
                    "--key",
                    f"{ORG}/{JOB}/{LEASE}",
                    "--max-attempts",
                    "2",
                    "--deadline-seconds",
                    "60",
                )
            )
            req = seen[0] if seen else None
            check(
                "E27",
                "reconcile builds the request from the stored record and the given limits",
                rc == 0
                and req is not None
                and (
                    req.organization_id,
                    req.project_id,
                    req.job_id,
                    req.lease_id,
                    req.provider,
                    req.holder_ref,
                    req.fencing_epoch,
                    req.max_attempts,
                    req.deadline_seconds,
                )
                == (str(ORG), PROJ, JOB, LEASE, "local_nvidia", "holder-1", 1, 2, 60.0)
                and req.request_id.startswith("reconcile-"),
            )
            vt.terminate_and_verify = ORIGINALS["tav"]
            for flags in (
                ("--deadline-seconds", "0"),
                ("--deadline-seconds", "-1"),
                ("--deadline-seconds", "900.001"),
                ("--deadline-seconds", "nan"),
                ("--max-attempts", "0"),
                ("--max-attempts", "6"),
            ):
                for op in ("terminate-verified", "reconcile"):
                    extra = () if op == "terminate-verified" else ("--key", f"{ORG}/{JOB}/{LEASE}")
                    calls = list(cli.leases.calls)
                    rc, out, _ = cli(*local(op, *extra, *flags))
                    check(
                        "E28",
                        f"{op} {flags}: usage error (the limits may only lower), nothing run",
                        rc == 2 and out == {} and cli.leases.calls == calls,
                    )
            for name, argv in {
                "undashed org": local("terminate-verified", org=ORG.hex),
                "braced org": local("terminate-verified", org="{" + str(ORG) + "}"),
                "project not a UUID": [
                    a if a != PROJ else "proj-1" for a in local("terminate-verified")
                ],
                "job not a UUID": [a if a != JOB else "job-1" for a in local("terminate-verified")],
                "lease not a UUID": [
                    a if a != LEASE else "lease-1" for a in local("terminate-verified")
                ],
            }.items():
                rc, out, _ = cli(*argv)
                check("E29", f"{name}: usage error", rc == 2 and out == {})
            for name, org in (
                ("undashed", ORG.hex),
                ("braced", "{" + str(ORG) + "}"),
                ("space-padded", " " + str(ORG)),
                ("upper-case", "AAAAAAAA-1111-4111-8111-111111111111"),
            ):
                before = list(cli.leases.calls)
                rc, out, _ = cli(
                    "device-lease", "status", "--organization-id", org, "--lease-id", LEASE
                )
                check(
                    "E32",
                    f"device-lease status with a {name} organization id: usage error, no lease read",
                    rc == 2 and out == {} and cli.leases.calls == before,
                )
        with world() as w:
            cli = CLI(w)
            built: list[dict[str, Any]] = []
            real = worker.LocalNvidiaProvider

            def spy(**kw: Any) -> Any:
                built.append(kw)
                return real(**kw)

            worker.LocalNvidiaProvider = spy
            try:
                # FTF-0802-F1: no simulated host -- the product path, which probes THIS machine's
                # real nvidia-smi before any release (none here, or one without the lease's
                # device): the lease can never be verified free, so it is never cleared.
                rc, out, _ = cli(
                    *local("terminate-verified"),
                    env={"SOVRA_TRAINING_WORK_DIR": "/srv/work"},
                    host=None,
                )
            finally:
                worker.LocalNvidiaProvider = real
            kw = built[0] if built else {}
            check(
                "E31",
                "terminate-verified builds the real provider (no provision-time machine probe; "
                "the real host and the trainer facts for its organization)",
                kw.get("work_dir") == "/srv/work"
                and kw.get("min_free_storage_bytes") == 1
                and kw.get("object_store") is None
                and kw.get("allow_development_host") is False
                and kw.get("host") is None
                and kw.get("lease_store") is cli.leases
                and kw.get("termination_facts") is cli.facts
                and cli.facts_calls == [ORG],
            )
            check(
                "E31b",
                "...and on a machine whose real nvidia-smi does not list the simulated lease's "
                "device the terminate is RECONCILIATION_REQUIRED, the lease never released",
                (rc, out.get("status"), out.get("code"))
                == (3, "RECONCILIATION_REQUIRED", "termination_blocked")
                and "release" not in cli.leases.calls,
            )
        worker.RECONCILIATION_STORE = ORIGINALS["store"]
        check(
            "E30",
            "the real factory: no database URL -> no store",
            worker._sql_reconciliation_store({}, ORG, SCOPE) is None,
        )
        made = worker._sql_reconciliation_store({"SOVRA_DATABASE_URL": "sqlite://"}, ORG, SCOPE)
        check(
            "E30",
            "the real factory binds the organization, the scope and a fresh reconcile request id",
            isinstance(made, rb.SqlReconciliationStore)
            and made._context.organization_id == ORG
            and made._scope == SCOPE
            and made._actor.request_id.startswith("reconcile-")
            and len(made._actor.request_id) == len("reconcile-") + 36,
        )
        check(
            "E30",
            "the worker's default factory is the SQL one",
            ORIGINALS["store"] is worker._sql_reconciliation_store,
        )
        parser = worker._parser()
        base = [
            "byoc-kubernetes",
            "{op}",
            "--context",
            "c",
            "--namespace",
            "n",
            "--organization-id",
            str(ORG),
            "--project-id",
            PROJ,
            "--lease-id",
            LEASE,
        ]

        def parses(op: str, *extra: str) -> bool:
            try:
                with redirect_stderr(io.StringIO()):
                    parser.parse_args([a.replace("{op}", op) for a in base] + list(extra))
            except SystemExit:
                return False
            return True

        check(
            "E33",
            "only byoc-kubernetes logs takes --limit-bytes",
            parses("logs", "--limit-bytes", "10")
            and not parses("status", "--limit-bytes", "10")
            and not parses("cancel", "--limit-bytes", "10"),
        )
    finally:
        restore()


# --- F: the BYOC CLI ----------------------------------------------------------------------------


def _load_0804():
    spec = importlib.util.spec_from_file_location(
        "t0804", ROOT / "tests" / "tasks" / "test_ftf_0804.py"
    )
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


def section_f() -> None:
    t4 = _load_0804()
    saved = {
        n: getattr(worker, n)
        for n in ("KUBECTL_FACTORY", "BYOC_CONTROLS", "BYOC_JOB_LEASES", "BYOC_IDENTITY_KEY")
    }
    # FTF-0808-P2-F1: the scope is the cluster's kube-system UID (FakeK8s: "ks-uid") and the
    # namespace, read live -- never the CLI's context name.
    byoc_scope = rb.scope_digest("byoc_kubernetes", "ks-uid", t4.NS)

    def cli(k, *argv):
        rc, payload, err = t4.run_cli(list(argv), k)
        events = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
        return rc, payload, events

    try:
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            # FTF-0802-F1: a request at another fencing epoch is refused stale_epoch before any
            # delete: never CLEARED, nothing deleted, the lease still active, the charge open.
            rc, out, _ = cli(
                k,
                "byoc-kubernetes",
                "terminate-verified",
                *t4.scope(),
                "--job-id",
                str(uuid.uuid4()),
                "--lease-id",
                lease.lease_id,
                "--fencing-epoch",
                str(lease.fencing_epoch + 1),
            )
            check(
                "F0",
                f"BYOC terminate-verified at a stale fencing epoch: never CLEARED, the Job and "
                f"its lease untouched ({rc} {out.get('status')} {out.get('code')})",
                rc == 3
                and out.get("status") == "RECONCILIATION_REQUIRED"
                and out.get("code") == "termination_refused"
                and out.get("pending_charges_open") is True
                and [(r["state"], r["pending_charges_open"]) for r in w.rows()]
                == [("RECONCILIATION_REQUIRED", 1)]
                and lease.job_name in k.jobs
                and all(c[0][0] != "delete" for c in k.calls)
                and t4.leases_of(k).rows[lease.lease_record_id].state == "active",
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            job = str(uuid.uuid4())
            argv = [
                "byoc-kubernetes",
                "terminate-verified",
                *t4.scope(),
                "--job-id",
                job,
                "--lease-id",
                lease.lease_id,
                "--fencing-epoch",
                str(lease.fencing_epoch),
            ]
            rc, out, events = cli(k, *argv)
            check(
                "F1",
                f"BYOC terminate-verified: CLEARED, exit 0 ({rc} {out.get('code')})",
                rc == 0 and out.get("status") == "CLEARED" and not k.jobs,
            )
            check(
                "F2",
                "the Job's durable lease was released by the provider's own terminate",
                t4.leases_of(k).rows[lease.lease_record_id].state == "released",
            )
            row = w.rows()[0]
            check(
                "F3",
                "the record is CLEARED in the BYOC scope of this cluster (kube-system UID) and "
                "namespace",
                (row["state"], row["provider"], row["scope_digest"], row["project_id"])
                == ("CLEARED", "byoc_kubernetes", byoc_scope, t4.PROJ),
            )
            key = row["record_key"]
            epoch = ("--fencing-epoch", str(lease.fencing_epoch))
            kube_calls = len(k.calls)
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *t4.scope(), "--key", key, *epoch)
            check(
                "F4",
                "BYOC reconcile of a CLEARED key replays, exit 0; its only cluster call is the "
                "kube-system identity read",
                rc == 0
                and out.get("replayed") is True
                and [c[0] for c in k.calls[kube_calls:]]
                == [("get", "namespace", "kube-system", "-o", "json")],
            )
            other_ctx = [
                "--context" if a == "--context" else ("kind-y" if a == "kind-x" else a)
                for a in t4.scope()
            ]
            k.fail["kube-system"] = t4.R(
                0, json.dumps({"metadata": {"name": "kube-system", "uid": "other-uid"}}), ""
            )
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *other_ctx, "--key", key, *epoch)
            check(
                "F5",
                "another cluster (another kube-system UID): reconciliation_scope_mismatch",
                (rc, out.get("code")) == (3, "reconciliation_scope_mismatch"),
            )
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *t4.scope(), "--key", key, *epoch)
            check(
                "F5b",
                "the SAME context name reused for another cluster: reconciliation_scope_mismatch",
                (rc, out.get("code")) == (3, "reconciliation_scope_mismatch"),
            )
            del k.fail["kube-system"]
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *other_ctx, "--key", key, *epoch)
            check(
                "F5c",
                "another context NAME for the same cluster (same UID) is the same scope: replays",
                rc == 0 and out.get("replayed") is True,
            )
            other_proj = [
                "66666666-6666-4666-8666-666666666666" if a == t4.PROJ else a for a in t4.scope()
            ]
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *other_proj, "--key", key, *epoch)
            check(
                "F6",
                "another project: answered as not found",
                (rc, out.get("code")) == (3, "reconciliation_record_not_found"),
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            k.delete_keeps = True
            job = str(uuid.uuid4())
            rc, out, events = cli(
                k,
                "byoc-kubernetes",
                "terminate-verified",
                *t4.scope(),
                "--job-id",
                job,
                "--lease-id",
                lease.lease_id,
                "--fencing-epoch",
                str(lease.fencing_epoch),
            )
            got = alerts(events)
            check(
                "F7",
                f"a Job that will not die: RECONCILIATION_REQUIRED, exit 3, one alert ({rc} {out.get('code')} {len(got)})",
                rc == 3
                and out.get("status") == "RECONCILIATION_REQUIRED"
                and out.get("pending_charges_open") is True
                and len(got) == 1
                and got[0]["provider"] == "byoc_kubernetes"
                and got[0]["lease_id"] == lease.lease_id,
            )
            check(
                "F8",
                "the stored record keeps the charge open; the Job still exists",
                w.rows()[0]["state"] == "RECONCILIATION_REQUIRED"
                and w.rows()[0]["pending_charges_open"] == 1
                and lease.job_name in k.jobs,
            )
            check(
                "F9",
                "no namespace or job name reaches the alert",
                t4.NS not in json.dumps(got) and lease.job_name not in json.dumps(got),
            )
            k.delete_keeps = False
            rc, out, events = cli(
                k,
                "byoc-kubernetes",
                "reconcile",
                *t4.scope(),
                "--key",
                w.rows()[0]["record_key"],
                "--fencing-epoch",
                str(lease.fencing_epoch),
            )
            check(
                "F10",
                f"reconcile once the Job can go: CLEARED, exit 0, no alert ({rc} {out.get('code')})",
                rc == 0
                and out.get("status") == "CLEARED"
                and alerts(events) == []
                and not k.jobs
                and w.rows()[0]["state"] == "CLEARED",
            )
    finally:
        for n, v in saved.items():
            setattr(worker, n, v)
        restore()


# --- G: FTF-0808-P2-F1 (certifier return B1/B2): scope from the lease, not the CLI ---------------


def section_g() -> None:
    t4 = _load_0804()
    saved = {
        n: getattr(worker, n)
        for n in ("KUBECTL_FACTORY", "BYOC_CONTROLS", "BYOC_JOB_LEASES", "BYOC_IDENTITY_KEY")
    }
    right = rb.scope_digest("byoc_kubernetes", "ks-uid", t4.NS)

    def cli(k, *argv):
        rc, payload, err = t4.run_cli(list(argv), k)
        return rc, payload, err

    def other_cluster(k, uid="other-uid"):
        """Another cluster: its own kube-system UID, no Job, the SAME shared lease store."""
        k2 = t4.FakeK8s()
        k2.job_leases = t4.leases_of(k)
        k2.fail["kube-system"] = t4.R(
            0, json.dumps({"metadata": {"name": "kube-system", "uid": uid}}), ""
        )
        return k2

    def terminate(k, lease, *scope_args):
        return cli(
            k,
            "byoc-kubernetes",
            "terminate-verified",
            *(scope_args or t4.scope()),
            "--job-id",
            JOB,
            "--lease-id",
            lease.lease_id,
            "--fencing-epoch",
            str(getattr(lease, "fencing_epoch", 1)),
        )

    def ctx(name):
        return [
            "--context" if a == "--context" else (name if a == "kind-x" else a) for a in t4.scope()
        ]

    def ns(name):
        return [name if a == t4.NS else a for a in t4.scope()]

    def no_store(k):
        p = t4.provider(k)
        p._job_leases = None
        return p

    def row(k, lease):
        return t4.leases_of(k).rows[lease.lease_record_id]

    try:
        # G1: provision writes the live cluster scope into the lease row.
        k = t4.FakeK8s()
        lease = t4.provider(k).provision_now(t4.request())
        check(
            "G1",
            "provision stores sha256(byoc_kubernetes, kube-system UID, namespace) on the lease",
            row(k, lease).scope_digest == right,
        )
        k0 = t4.FakeK8s()
        k0.fail["kube-system"] = t4.R(1, "", "Error from server (Forbidden): nope")
        blocked = t4.provider(k0).provision_now(t4.request())
        check(
            "G2",
            "kube-system unreadable at provision: BLOCKED cluster_unreachable, no lease, " "no Job",
            (blocked.status, blocked.code) == ("BLOCKED", "cluster_unreachable")
            and not t4.leases_of(k0).rows
            and not k0.jobs,
        )

        # G3-G9: the certifier's repro -- a wrong-cluster FIRST run, then the right one.
        for tag, label, wrong in (
            (
                "G3",
                "another context (another cluster)",
                lambda k, ls: terminate(other_cluster(k), ls, *ctx("kind-y")),
            ),
            (
                "G4",
                "the same context name reused for another cluster",
                lambda k, ls: terminate(other_cluster(k), ls),
            ),
            (
                "G5",
                "another namespace of the right cluster",
                lambda k, ls: terminate(k, ls, *ns("other-ns")),
            ),
        ):
            with world() as w:
                CLI(w)
                k = t4.FakeK8s()
                lease = t4.provider(k).provision_now(t4.request())
                before = len(k.calls)
                rc, out, _ = wrong(k, lease)
                own = [c[0][:3] for c in k.calls[before:]]
                check(
                    tag,
                    f"{label} FIRST: REFUSED reconciliation_scope_mismatch, exit 3, no record, "
                    f"the charge open, the Job untouched ({rc} {out.get('code')})",
                    (rc, out.get("status"), out.get("code"))
                    == (3, "REFUSED", "reconciliation_scope_mismatch")
                    and w.rows() == []
                    and row(k, lease).state == "active"
                    and lease.job_name in k.jobs
                    and all(c[0] != "delete" for c in own),
                )
                rc, out, _ = terminate(k, lease)
                check(
                    tag + "b",
                    f"...then the right scope: CLEARED, exit 0, the lease released, the Job gone ({rc})",
                    (rc, out.get("status")) == (0, "CLEARED")
                    and row(k, lease).state == "released"
                    and lease.job_name not in k.jobs
                    and w.rows()[0]["scope_digest"] == right,
                )

        # G6: a Job removed out of band in the RIGHT cluster is verified absent; the provider
        # releases its own lease and the record clears (what the no-column variant could not decide).
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            k.jobs.clear()
            rc, out, _ = terminate(k, lease)
            check(
                "G6",
                f"Job deleted out of band in the right cluster: CLEARED, lease released ({rc} {out.get('code')})",
                (rc, out.get("status")) == (0, "CLEARED")
                and row(k, lease).state == "released"
                and w.rows()[0]["state"] == "CLEARED",
            )

        # G6b/G6c (review round 1): in the RIGHT scope, a "not found" whose shared lease does not
        # come back released is never CLEARED -- a pod of the lease still running, or no lease.
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            labels = dict(k.jobs[lease.job_name]["metadata"]["labels"])
            k.jobs.clear()
            k.pods.append({"metadata": {"name": "left-pod", "labels": labels}})
            rc, out, _ = terminate(k, lease)
            check(
                "G6b",
                f"Job gone but a pod of the lease still runs: RECONCILIATION_REQUIRED, exit 3, the "
                f"lease active, the pod kept ({rc} {out.get('status')})",
                (rc, out.get("status")) == (3, "RECONCILIATION_REQUIRED")
                and out.get("pending_charges_open") is True
                and row(k, lease).state == "active"
                and len(k.pods) == 1,
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            ghost = types.SimpleNamespace(lease_id=str(uuid.uuid4()))
            rc, out, _ = terminate(k, ghost)
            check(
                "G6c",
                f"a lease id with no lease row: never CLEARED ({rc} {out.get('status')})",
                (rc, out.get("status")) == (3, "RECONCILIATION_REQUIRED"),
            )

        # G7: the same out-of-band removal, but a wrong-cluster reconcile cannot clear it.
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            k.delete_keeps = True
            terminate(k, lease)
            key = w.rows()[0]["record_key"]
            k.delete_keeps = False
            k.jobs.clear()
            epoch = ("--fencing-epoch", str(lease.fencing_epoch))
            rc, out, _ = cli(
                other_cluster(k), "byoc-kubernetes", "reconcile", *t4.scope(), "--key", key, *epoch
            )
            check(
                "G7",
                "reconcile from another cluster under the same context name: "
                "reconciliation_scope_mismatch, the record and the lease untouched",
                (rc, out.get("code")) == (3, "reconciliation_scope_mismatch")
                and w.rows()[0]["state"] == "RECONCILIATION_REQUIRED"
                and row(k, lease).state == "active",
            )
            rc, out, _ = cli(k, "byoc-kubernetes", "reconcile", *t4.scope(), "--key", key, *epoch)
            check(
                "G7b",
                "...the right cluster's reconcile: verified absent, lease released, CLEARED",
                (rc, out.get("status")) == (0, "CLEARED") and row(k, lease).state == "released",
            )

            # Certifier advisory: a local `device-lease reconcile` of this BYOC record reads it in
            # the local scope, so the answer is the scope mismatch (no cluster or GPU call).
            rc, out, _ = CLI(w)(*local("reconcile", "--key", key))
            check(
                "G7c",
                "device-lease reconcile of a BYOC record: reconciliation_scope_mismatch, exit 3",
                (rc, out.get("code")) == (3, "reconciliation_scope_mismatch"),
            )

        # G8-G11: unverifiable scopes fail closed before anything is written or deleted.
        def unscoped(k, lease, state="active"):
            leases = t4.leases_of(k)
            leases.rows[lease.lease_record_id] = dataclasses.replace(
                row(k, lease), scope_digest=None, state=state
            )

        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            unscoped(k, lease)
            rc, out, _ = terminate(k, lease)
            check(
                "G8",
                "an active lease with NULL scope (before 0054): REFUSED "
                "reconciliation_scope_unverified, nothing written, the Job untouched",
                (rc, out.get("code")) == (3, "reconciliation_scope_unverified")
                and w.rows() == []
                and lease.job_name in k.jobs,
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            k.fail["kube-system"] = t4.R(1, "", "Unable to connect to the server")
            rc, out, _ = terminate(k, lease)
            check(
                "G9",
                "the kube-system UID unreadable: REFUSED cluster_identity_unavailable, nothing "
                "written, the Job untouched",
                (rc, out.get("code")) == (3, "cluster_identity_unavailable")
                and w.rows() == []
                and lease.job_name in k.jobs,
            )
            rc, out, _ = cli(
                k,
                "byoc-kubernetes",
                "reconcile",
                *t4.scope(),
                "--key",
                "a/b/c",
                "--fencing-epoch",
                "1",
            )
            check(
                "G9b",
                "...and the same for reconcile, before any record is read",
                (rc, out.get("code")) == (3, "cluster_identity_unavailable"),
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())

            def broken(_resource_id):
                raise RuntimeError("store down")

            t4.leases_of(k).find = broken
            rc, out, _ = terminate(k, lease)
            check(
                "G10",
                "the lease store unreadable: REFUSED lease_store_unavailable, nothing written",
                (rc, out.get("code")) == (3, "lease_store_unavailable")
                and w.rows() == []
                and lease.job_name in k.jobs,
            )
        with world() as w:
            CLI(w)
            k = t4.FakeK8s()
            lease = t4.provider(k).provision_now(t4.request())
            t4.provider(k).terminate_now(lease.lease_id)
            unscoped(k, lease, state="released")
            rc, out, _ = terminate(k, lease)
            check(
                "G11",
                "a RELEASED lease with NULL scope: the store is authoritative, already absent, "
                f"CLEARED ({rc} {out.get('code')})",
                (rc, out.get("status")) == (0, "CLEARED"),
            )

        # G27: a kube-system namespace without a usable UID never yields a scope.
        bad_uids = []
        for meta in ({}, {"uid": ""}, {"uid": 7}, {"uid": "a\nb"}):
            kb = t4.FakeK8s()
            kb.fail["kube-system"] = t4.R(0, json.dumps({"metadata": meta}), "")
            got_scope = t4.provider(kb).cluster_scope_now()
            bad_uids.append(getattr(got_scope, "code", got_scope))
        check(
            "G27",
            "kube-system with no uid, an empty, non-string or multi-line uid: BLOCKED "
            "cluster_unreachable, never a digest",
            bad_uids == ["cluster_unreachable"] * 4,
        )

        # G28: the BYOC inventory says WHY a "not found" is not believed.
        class NotFound:
            def __init__(self, lease_state):
                self.lease_state = lease_state

            async def terminate(self, lease_id):
                raise AssertionError("not used")

            async def get_status(self, lease_id):
                return types.SimpleNamespace(status="REFUSED", code="job_not_found")

            async def job_lease_state(self, lease_id):
                return self.lease_state

        seen = []
        for lease_state in ("active", "unverified", "absent", "unknown", "released"):
            try:
                seen.append(
                    asyncio.run(vt.adapt_byoc_provider(NotFound(lease_state)).inventory(LEASE))
                )
            except Exception as exc:  # noqa: BLE001
                seen.append(type(exc).__name__)
        check(
            "G28",
            "job_not_found is UNKNOWN job_lease_<state> unless the shared lease is released",
            seen
            == [
                vt.Inventory(kind=vt.InventoryKind.UNKNOWN, code=f"job_lease_{state}")
                for state in ("active", "unverified", "absent", "unknown")
            ]
            + [vt.Inventory(kind=vt.InventoryKind.ABSENT)],
        )

        # G12-G18: the provider's "not found" read-back, branch by branch.
        def state(k, lease):
            return t4.provider(k).job_lease_state_now(lease.lease_id)

        k = t4.FakeK8s()
        lease = t4.provider(k).provision_now(t4.request())
        k.jobs.clear()
        k.pods.append({"metadata": {"name": "p1", "labels": dict(lease_labels(k, lease, t4))}})
        check(
            "G12",
            "right scope, no Job but a pod of the lease left: active, the lease kept",
            state(k, lease) == "active" and row(k, lease).state == "active",
        )
        k.pods.clear()
        k.fail["pods"] = t4.R(1, "", "connection refused")
        check(
            "G13",
            "pods unreadable: unknown, the lease kept",
            state(k, lease) == "unknown" and row(k, lease).state == "active",
        )
        k.fail.pop("pods")
        check(
            "G14",
            "another cluster: active (the Job may run there), the lease kept",
            t4.provider(other_cluster(k)).job_lease_state_now(lease.lease_id) == "active"
            and row(k, lease).state == "active",
        )
        k.fail["kube-system"] = t4.R(1, "", "Unable to connect")
        check("G15", "cluster identity unreadable: unknown", state(k, lease) == "unknown")
        k.fail.pop("kube-system")
        t4.leases_of(k).release_fails = RuntimeError("down")
        check(
            "G16",
            "the release fails: unknown, nothing cleared",
            state(k, lease) == "unknown" and row(k, lease).state == "active",
        )
        t4.leases_of(k).release_fails = None
        check(
            "G17",
            "all clear in the right scope: released by the provider",
            state(k, lease) == "released" and row(k, lease).state == "released",
        )
        k = t4.FakeK8s()
        lease = t4.provider(k).provision_now(t4.request())
        k.jobs.clear()
        before = len(k.calls)
        released = state(k, lease)
        lists = [c[0][3] for c in k.calls[before:] if "-l" in c[0] and c[0][3] in ("jobs", "pods")]
        check(
            "G17b",
            "FTF-0808-F1: jobs and pods are listed before AND after the release (a create that "
            f"raced the release is never believed cleared) ({released} {lists})",
            released == "released" and lists == ["jobs", "pods", "jobs", "pods"],
        )
        check(
            "G18",
            "an unknown Job: absent; no store: unknown",
            t4.provider(k).job_lease_state_now(str(uuid.uuid4())) == "absent"
            and no_store(k).job_lease_state_now(lease.lease_id) == "unknown",
        )
        k = t4.FakeK8s()
        lease = t4.provider(k).provision_now(t4.request())
        unscoped(k, lease)
        k.jobs.clear()
        check(
            "G19",
            "an active NULL-scope lease is unverified and never released",
            state(k, lease) == "unverified" and row(k, lease).state == "active",
        )
        check(
            "G20",
            "lease_scope_now: unverified (active, NULL) / absent / unknown (no store)",
            [
                t4.provider(k).lease_scope_now(lease.lease_id, right),
                t4.provider(k).lease_scope_now(str(uuid.uuid4()), right),
                no_store(k).lease_scope_now(lease.lease_id, right),
            ]
            == ["unverified", "absent", "unknown"],
        )
        k = t4.FakeK8s()
        lease = t4.provider(k).provision_now(t4.request())
        other = rb.scope_digest("byoc_kubernetes", "other-uid", t4.NS)
        check(
            "G21",
            "lease_scope_now: the stored scope against the live one",
            (
                t4.provider(k).lease_scope_now(lease.lease_id, right),
                t4.provider(k).lease_scope_now(lease.lease_id, other),
            )
            == ("match", "mismatch"),
        )
        unscoped(k, lease, state="released")
        check(
            "G22",
            "a released NULL-scope lease is released_unscoped",
            t4.provider(k).lease_scope_now(lease.lease_id, right) == "released_unscoped",
        )

        # G23: the store refuses a replay in another scope and never rewrites the stored scope.
        t2 = t4._load_0803_p2()
        store = t2.store
        actor = store.DeviceLeaseActor("worker", "training-worker", "req-g")
        res = str(uuid.uuid4())
        with t4.job_world(t2) as jw:
            got = store.acquire_job_lease(
                jw.session, jw.ctx1, actor, holder_ref="h-g", resource_id=res, scope_digest=right
            )
            again = store.acquire_job_lease(
                jw.session, jw.ctx1, actor, holder_ref="h-g", resource_id=res, scope_digest=right
            )
            try:
                store.acquire_job_lease(
                    jw.session,
                    jw.ctx1,
                    actor,
                    holder_ref="h-g",
                    resource_id=res,
                    scope_digest=other,
                )
                moved = None
            except store.DeviceLeaseError as exc:
                moved = exc.code
            codes = []
            for bad in ("A" * 64, "a" * 63, "g" * 64, 7):
                try:
                    store.acquire_job_lease(
                        jw.session,
                        jw.ctx1,
                        actor,
                        holder_ref="h-bad",
                        resource_id=str(uuid.uuid4()),
                        scope_digest=bad,
                    )
                    codes.append(None)
                except store.DeviceLeaseError as exc:
                    codes.append(exc.code)
            check(
                "G23",
                "store: the digest is stored in the INSERT; the same scope replays; another scope "
                "is holder_conflict; a malformed digest is invalid_request",
                got.lease.scope_digest == right
                and again.replayed is True
                and moved == "holder_conflict"
                and codes == ["invalid_request"] * 4
                and jw.rows()[0]["scope_digest"] == right,
            )
            # G24: find_job_lease, the shared answer to "does this Job's lease still hold".
            found = dls.find_job_lease(jw.session, jw.ctx1, res)
            check(
                "G24",
                "find_job_lease: this organization's lease of the Job; another organization and an "
                "unknown Job read None",
                found is not None
                and (found.id, found.resource_id, found.scope_digest) == (got.lease.id, res, right)
                and dls.find_job_lease(jw.session, jw.ctx2, res) is None
                and dls.find_job_lease(jw.session, jw.ctx1, str(uuid.uuid4())) is None,
            )
            bad_ids = []
            for bad in (None, 7, "", "x" * 129, "a b"):
                try:
                    dls.find_job_lease(jw.session, jw.ctx1, bad)
                    bad_ids.append(None)
                except dls.DeviceLeaseError as exc:
                    bad_ids.append(exc.code)
            check(
                "G25",
                "find_job_lease: a malformed resource id is invalid_request, never a query",
                bad_ids == ["invalid_request"] * 5,
            )

            # G26: the worker binding's find over the same store (scope mapped, tenant, codes).
            @contextlib.contextmanager
            def scoped(_factory, _ctx):
                yield jw.session
                jw.session.commit()

            saved_scoped = dlb.tenant_scoped_session_for
            dlb.tenant_scoped_session_for = scoped
            try:
                sql = dlb.SqlJobLeaseStore(lambda: jw.session, t2.ORG1, request_id="req-g")
                mapped = sql.find(res)
                missing = sql.find(str(uuid.uuid4()))
                try:
                    sql.find("a b")
                    refused = None
                except lp.LeaseStoreRefused as exc:
                    refused = exc.code
            finally:
                dlb.tenant_scoped_session_for = saved_scoped
            check(
                "G26",
                "binding find: the stored row with its scope digest; None for an unknown Job; "
                "a malformed id is the store's invalid_request refusal",
                mapped is not None
                and (mapped.lease_record_id, mapped.resource_id, mapped.scope_digest)
                == (str(got.lease.id), res, right)
                and missing is None
                and refused == "invalid_request",
            )

            # G24b: after a release and a new lease of the same Job, find answers the newest.
            store.release_job_lease(
                jw.session,
                jw.ctx1,
                actor,
                got.lease.id,
                holder_ref="h-g",
                fencing_epoch=got.lease.fencing_epoch,
            )
            newer = store.acquire_job_lease(
                jw.session, jw.ctx1, actor, holder_ref="h-g2", resource_id=res, scope_digest=right
            )
            newest = dls.find_job_lease(jw.session, jw.ctx1, res)
            check(
                "G24b",
                "find_job_lease answers the newest lease of the Job (the active one, not the "
                "released one)",
                newest is not None and (newest.id, newest.state) == (newer.lease.id, "active"),
            )
    finally:
        for n, v in saved.items():
            setattr(worker, n, v)
        restore()


def lease_labels(k, lease, t4) -> dict:
    return dict(k.jobs.get(lease.job_name, {}).get("metadata", {}).get("labels") or {}) or {
        t4.bk.LEASE_LABEL: lease.lease_id,
        **t4.provider(k)._tenant_labels(),
    }


# --- H: B2 -- no database answers the typed refusal, in a clean interpreter -------------------


def section_h() -> None:
    cases = (
        (
            "H1",
            "device-lease reconcile",
            [
                "device-lease",
                "reconcile",
                "--organization-id",
                str(ORG),
                "--key",
                "a/b/c",
                "--holder-ref",
                "h",
                "--fencing-epoch",
                "1",
            ],
        ),
        ("H2", "device-lease terminate-verified", local("terminate-verified")),
        (
            "H3",
            "byoc-kubernetes reconcile",
            [
                "byoc-kubernetes",
                "reconcile",
                "--context",
                "c",
                "--namespace",
                "n",
                "--organization-id",
                str(ORG),
                "--project-id",
                PROJ,
                "--key",
                "a/b/c",
                "--fencing-epoch",
                "1",
            ],
        ),
        (
            "H4",
            "byoc-kubernetes terminate-verified",
            [
                "byoc-kubernetes",
                "terminate-verified",
                "--context",
                "c",
                "--namespace",
                "n",
                "--organization-id",
                str(ORG),
                "--project-id",
                PROJ,
                "--job-id",
                JOB,
                "--lease-id",
                LEASE,
                "--fencing-epoch",
                "1",
            ],
        ),
    )
    env = {k: v for k, v in os.environ.items() if k not in ("SOVRA_DATABASE_URL", "PYTHONPATH")}
    env["PATH"] = "/nonexistent"  # no kubectl, no nvidia-smi: nothing below may need one
    for tag, label, argv in cases:
        code = (
            "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
            "sys.argv = ['workers.training', *sys.argv[2:]]; "
            "runpy.run_module('workers.training', run_name='__main__')"
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, str(ROOT), *argv],
            capture_output=True,
            text=True,
            env=env,
            cwd="/",
            timeout=120,
        )
        try:
            out = json.loads(done.stdout)
        except ValueError:
            out = {}
        check(
            tag,
            f"{label} with no database, apps/api NOT on sys.path: REFUSED "
            f"reconciliation_store_not_configured, exit 3 ({done.returncode} {done.stderr[-200:]!r})",
            (done.returncode, out.get("status"), out.get("code"))
            == (3, "REFUSED", "reconciliation_store_not_configured")
            and "ModuleNotFoundError" not in done.stderr,
        )


def main() -> None:
    section_a()
    section_a54()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()
    section_h()
    if FAILURES:
        for failure in FAILURES[:120]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
