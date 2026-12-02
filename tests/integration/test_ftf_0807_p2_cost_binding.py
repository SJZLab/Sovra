#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0807-P2 real proof: the actual-cost binding (`actual_cost_binding.load_cost_inputs`) and the
`compute-cost` worker entry on a live PostgreSQL 16, as the restricted `sovra_app` role.

- the three stores the binding reads (device/job leases, reconciliation records, cost profiles) have
  row-level security ENABLED + FORCED with a tenant policy (Law 18);
- own tenant resolves: the lease's acquisition and release, the CLEARED record (termination verified),
  the dated rate profile;
- another organisation answers EXACTLY like a missing row, and row-level security does the refusing,
  not only application code: raw SQL as `sovra_app` under the other organisation's context (and with
  no context at all) sees none of the three rows, while the owner sees them;
- the REAL CLI (`python -m workers.training compute-cost`, app-role URL): a settled local cost, a
  BYOC cost that stays PENDING without an invoice, another organisation's lease / profile reading as
  missing (usage error `lease_not_found`, BLOCKED `rate_profile_unavailable`), a lease whose record is
  RECONCILIATION_REQUIRED is PENDING `termination_unverified` + `pending_charges_open`, never SETTLED;
- the CLI writes nothing (row counts of all three tables are unchanged).

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0807_p2_cost_binding.py`.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import uuid
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_real_for_0807", "tests/integration/test_ftf_0803_p2_device_leases.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import actual_cost_binding as binding  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute import device_lease_store as leases  # noqa: E402
from app.compute import reconciliation_store as rs  # noqa: E402
from app.costs.cost_profile_crud import ActorInfo, create_cost_profile  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402

CID = "FTF-0807-P2"
TABLES = ("compute_device_leases", "compute_reconciliation_records", "cost_profiles")
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1024**3
SCOPE = "a" * 64


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} cost binding real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} cost binding real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def raised(fn: Any) -> str | None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        _finish()
    owner = create_engine(migration_url)
    app_url = p2._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url, pool_size=8, max_overflow=8)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    env = p2.Env(owner, factory)

    for table in TABLES:
        flags = env.rows(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=table
        )[0]
        check(
            f"{table}: row-level security ENABLED and FORCED",
            flags["relrowsecurity"] is True and flags["relforcerowsecurity"] is True,
        )
        policies = env.rows(
            "SELECT qual, with_check FROM pg_policies WHERE tablename = :t", t=table
        )
        check(
            f"{table}: every policy is tenant-scoped, none allows all ({len(policies)})",
            len(policies) >= 1
            and all("app.current_organization_id" in (p["qual"] or "") for p in policies),
        )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme C {suffix}", slug=f"acme-c-{suffix}"),
            Organization(name=f"Globex C {suffix}", slug=f"globex-c-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id
    ctx_a, ctx_b = TenantContext(org_a), TenantContext(org_b)
    actor = leases.DeviceLeaseActor("worker", "cost-proof", "req-cost")

    # --- A's stored facts: a released local lease, a released BYOC job lease, a CLEARED record,
    #     a dated rate profile. B has a lease of its own, no profile, no record.
    device = leases.DeviceCandidate(0, "NVIDIA TEST-0", f"GPU-c-{suffix}", 80 * GIB, 79 * GIB)
    with tenant_scoped_session_for(factory, ctx_a) as session:
        local = leases.acquire_device_lease(
            session,
            ctx_a,
            actor,
            holder_ref="job-local",
            min_vram_bytes=10 * GIB,
            candidates=(device,),
        ).lease
        local_id = local.id
    with tenant_scoped_session_for(factory, ctx_a) as session:
        leases.release_device_lease(session, ctx_a, actor, local_id)
    with tenant_scoped_session_for(factory, ctx_a) as session:
        job = leases.acquire_job_lease(
            session, ctx_a, actor, holder_ref="job-byoc", resource_id=f"job-{suffix}"
        ).lease
        byoc_id = job.id
    with tenant_scoped_session_for(factory, ctx_a) as session:
        leases.release_job_lease(session, ctx_a, actor, byoc_id)
    with tenant_scoped_session_for(factory, ctx_a) as session:
        open_lease = leases.acquire_device_lease(
            session,
            ctx_a,
            actor,
            holder_ref="job-open",
            min_vram_bytes=10 * GIB,
            candidates=(device,),
        ).lease
        open_id = open_lease.id
    with tenant_scoped_session_for(factory, ctx_b) as session:
        b_lease = leases.acquire_device_lease(
            session,
            ctx_b,
            actor,
            holder_ref="job-b",
            min_vram_bytes=10 * GIB,
            candidates=(
                leases.DeviceCandidate(0, "NVIDIA TEST-1", f"GPU-d-{suffix}", 80 * GIB, 79 * GIB),
            ),
        ).lease
        b_lease_id = b_lease.id
    rs_actor = rs.ReconciliationActor("worker", "cost-proof", "req-cost")
    cleared_key = f"{org_a}/job-local/{local_id}"
    with tenant_scoped_session_for(factory, ctx_a) as session:
        rs.insert_record(
            session,
            ctx_a,
            rs_actor,
            rs.RecordValues(
                record_key=cleared_key,
                project_id=str(uuid.UUID(int=9)),
                job_id="job-local",
                lease_id=str(local_id),
                provider="local_nvidia",
                scope_digest=SCOPE,
                state="CLEARED",
                attempts=1,
                last_code="verified_absent",
                pending_charges_open=False,
                request_id="req-cost",
            ),
        )
    with tenant_scoped_session_for(factory, ctx_a) as session:
        rs.insert_record(
            session,
            ctx_a,
            rs_actor,
            rs.RecordValues(
                record_key=f"{org_a}/job-byoc/{byoc_id}",
                project_id=str(uuid.UUID(int=9)),
                job_id="job-byoc",
                lease_id=str(byoc_id),
                provider="byoc_kubernetes",
                scope_digest=SCOPE,
                state="RECONCILIATION_REQUIRED",
                attempts=3,
                last_code="attempts_exhausted",
                pending_charges_open=True,
                request_id="req-cost",
            ),
        )
    with tenant_scoped_session_for(factory, ctx_a) as session:
        profile = create_cost_profile(
            session,
            ctx_a,
            profile_type="local_hardware",
            label="proof rate",
            rate_unit="per_gpu_hour",
            rate_amount=Decimal("2.40"),
            currency="USD",
            source="proof worksheet",
            rate_recorded_at=datetime.now(UTC) - timedelta(days=1),
            expires_at=None,
            actor=ActorInfo("worker", "cost-proof", "req-cost"),
        )
        profile_id = profile.id

    def load(org: uuid.UUID, provider: str, job_id: str, lease: uuid.UUID, profile: uuid.UUID):
        return binding.load_cost_inputs(
            factory, org, provider=provider, job_id=job_id, lease_id=lease, cost_profile_id=profile
        )

    # --- own tenant resolves -------------------------------------------------------------------
    own = load(org_a, "local_nvidia", "job-local", local_id, profile_id)
    check(
        "A's local lease: the acquisition and the release are the stored times",
        own.lifetime.started_at is not None
        and own.lifetime.ended_at is not None
        and own.lifetime.ended_at >= own.lifetime.started_at,
    )
    check(
        "the CLEARED record makes the termination verified, no pending charge",
        own.lifetime.termination_verified is True and own.pending_charges_open is False,
    )
    check(
        "the rate is A's stored profile (2.40 per GPU hour, USD)",
        own.rate_profile is not None
        and own.rate_profile.rate_amount == Decimal("2.40")
        and own.rate_profile.currency == "USD",
    )
    byoc = load(org_a, "byoc_kubernetes", "job-byoc", byoc_id, profile_id)
    check(
        "A's BYOC job lease resolves; its RECONCILIATION_REQUIRED record is NOT a verified termination and its open pending charge is carried",
        byoc.lifetime.ended_at is not None
        and byoc.lifetime.termination_verified is False
        and byoc.pending_charges_open is True,
    )
    active = load(org_a, "local_nvidia", "job-open", open_id, profile_id)
    check("an active lease has an open end", active.lifetime.ended_at is None)
    check(
        "the local getter does not read BYOC rows and the BYOC getter does not read local ones",
        raised(lambda: load(org_a, "byoc_kubernetes", "job-local", local_id, profile_id))
        is not None
        and raised(lambda: load(org_a, "local_nvidia", "job-byoc", byoc_id, profile_id))
        is not None,
    )

    # --- another organisation reads exactly like a missing row ----------------------------------
    missing = raised(lambda: load(org_b, "local_nvidia", "job-local", uuid.uuid4(), profile_id))
    foreign = raised(lambda: load(org_b, "local_nvidia", "job-local", local_id, profile_id))
    check(
        f"B asking for A's lease answers exactly like a missing lease ({foreign!r} vs {missing!r})",
        foreign is not None and foreign == missing and "lease_not_found" in foreign,
    )
    b_own = load(org_b, "local_nvidia", "job-b", b_lease_id, profile_id)
    check(
        "B's own lease with A's profile id: the profile reads as missing (rate None, never free)",
        b_own.rate_profile is None,
    )
    check(
        "B with A's record key (B's lease, A's job): no record, not verified",
        b_own.lifetime.termination_verified is False and b_own.pending_charges_open is False,
    )

    # --- row-level security does the refusing, not only application code ------------------------
    probes = (
        ("compute_device_leases", "id", str(local_id)),
        ("compute_reconciliation_records", "record_key", cleared_key),
        ("cost_profiles", "id", str(profile_id)),
    )
    for table, column, value in probes:
        sql = f"SELECT count(*) AS n FROM {table} WHERE {column}::text = :v"
        check(f"{table}: the owner sees A's row", env.rows(sql, v=value)[0]["n"] == 1)
        check(
            f"{table}: raw SQL as sovra_app under A sees it",
            env.app_rows(org_a, sql, v=value)[0]["n"] == 1,
        )
        check(
            f"{table}: raw SQL as sovra_app under B sees NOTHING (RLS)",
            env.app_rows(org_b, sql, v=value)[0]["n"] == 0,
        )
        check(
            f"{table}: raw SQL as sovra_app with no tenant context sees NOTHING (default deny)",
            env.app_rows(None, sql, v=value)[0]["n"] == 0,
        )

    # --- the real CLI as sovra_app ---------------------------------------------------------------
    def counts() -> dict[str, int]:
        return {t: env.rows(f"SELECT count(*) AS n FROM {t}")[0]["n"] for t in TABLES}

    def entry(
        provider: str, org: uuid.UUID, job_id: str, lease: Any, profile: uuid.UUID, *extra: str
    ):
        argv = [
            sys.executable,
            "-m",
            "workers.training",
            "compute-cost",
            "--provider",
            provider,
            "--organization-id",
            str(org),
            "--project-id",
            str(uuid.UUID(int=9)),
            "--job-id",
            job_id,
            "--lease-id",
            str(lease),
            "--cost-profile-id",
            str(profile),
            *extra,
        ]
        done = subprocess.run(
            argv,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "SOVRA_DATABASE_URL": app_url},
        )
        body = json.loads(done.stdout) if done.stdout.strip() else None
        return done.returncode, body, done.stderr

    before = counts()
    code, body, err = entry("local_nvidia", org_a, "job-local", local_id, profile_id)
    check(
        f"CLI: A's released, CLEARED local lease is SETTLED at a positive amount ({body} {err})",
        code == 0
        and body["kind"] == "actual"
        and body["status"] == "SETTLED"
        and Decimal(body["settled_cost"]) > 0
        and body["rate_profile_id"] == str(profile_id),
    )
    code, body, _ = entry("byoc_kubernetes", org_a, "job-byoc", byoc_id, profile_id)
    check(
        f"CLI: A's BYOC lease is PENDING (unresolved record, no invoice), the cost visible ({body})",
        code == 0
        and body["status"] == "PENDING"
        and set(body["pending_reasons"])
        == {"termination_unverified", "pending_charges_open", "invoice_missing"}
        and body["settled_cost"] is None
        and Decimal(body["accrued_cost"]) > 0,
    )
    code, body, _ = entry("local_nvidia", org_a, "job-open", open_id, profile_id)
    check(
        f"CLI: A's still-active lease is PENDING with lifetime_open ({body})",
        code == 0 and body["status"] == "PENDING" and "lifetime_open" in body["pending_reasons"],
    )
    code, body, _ = entry(
        "byoc_kubernetes",
        org_a,
        "job-byoc",
        byoc_id,
        profile_id,
        "--facts",
        str(Path(os.environ.get("RUNNER_TEMP") or "/tmp") / f"facts-{suffix}.json"),
    )
    check("CLI: an unreadable facts file is a usage error", code == 2 and body is None)
    code_b, body_b, err_b = entry("local_nvidia", org_b, "job-local", local_id, profile_id)
    code_m, body_m, err_m = entry("local_nvidia", org_b, "job-local", uuid.uuid4(), profile_id)
    check(
        f"CLI: B naming A's lease is the same usage error as a missing lease ({err_b!r})",
        code_b == 2
        and code_m == 2
        and body_b is None
        and err_b == err_m
        and "lease_not_found" in err_b,
    )
    code, body, _ = entry("local_nvidia", org_b, "job-b", b_lease_id, profile_id)
    check(
        f"CLI: B's own lease with A's profile is BLOCKED rate_profile_unavailable ({body})",
        code == 3 and body["status"] == "BLOCKED" and body["code"] == "rate_profile_unavailable",
    )
    check("CLI: nothing was written (row counts unchanged)", counts() == before)
    _finish()


if __name__ == "__main__":
    main()
