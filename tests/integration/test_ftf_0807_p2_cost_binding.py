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
  missing (BLOCKED `lease_not_found`, BLOCKED `rate_profile_unavailable`), a lease whose record is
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

from sqlalchemy import create_engine, text  # noqa: E402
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


LEDGER_TABLES = ("compute_cost_bindings", "compute_cost_ledger")
LEDGER_INSERT = (
    "INSERT INTO compute_cost_ledger (organization_id, lease_id, project_id, job_id, provider, "
    "gpu_count, record_key, status, currency, accrued_cost, settled_cost, outstanding, "
    "pending_reasons, basis, instance_seconds, cancelled, rate_profile_id, components) VALUES "
    "(:oid, :lease, :project, :job, :provider, 1, :key, :status, 'USD', :accrued, :settled, "
    ":outstanding, :reasons, 'lifetime_and_meter', 1, false, NULL, '{}'::jsonb)"
)


def _profile(factory: Any, ctx: TenantContext, label: str, rate: str = "1.10") -> uuid.UUID:
    with tenant_scoped_session_for(factory, ctx) as session:
        return create_cost_profile(
            session,
            ctx,
            profile_type="local_hardware",
            label=label,
            rate_unit="per_gpu_hour",
            rate_amount=Decimal(rate),
            currency="USD",
            source="proof worksheet",
            rate_recorded_at=datetime.now(UTC) - timedelta(days=1),
            expires_at=None,
            actor=ActorInfo("worker", "cost-proof", "req-cost"),
        ).id


def check_ledger(
    env: Any,
    entry: Any,
    *,
    owner_counts: Any,
    orgs: tuple[uuid.UUID, uuid.UUID],
    leases_: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
    profile_id: uuid.UUID,
    suffix: str,
    factory: Any,
) -> None:
    """The durable half (migration 0059): the ledger and the lease's cost binding."""
    org_a, org_b = orgs
    local_id, byoc_id, open_id, b_lease_id = leases_
    ctx_a, ctx_b = TenantContext(org_a), TenantContext(org_b)
    other_a = _profile(factory, ctx_a, "second rate")
    profile_b = _profile(factory, ctx_b, "B rate")
    tmp = Path(os.environ.get("RUNNER_TEMP") or "/tmp")

    def facts(name: str, document: dict[str, Any]) -> str:
        path = tmp / f"facts-{name}-{suffix}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return str(path)

    def rows(table: str, lease: uuid.UUID) -> list[dict[str, Any]]:
        order = "seq" if table == "compute_cost_ledger" else "lease_id"
        return env.rows(f"SELECT * FROM {table} WHERE lease_id = :l ORDER BY {order}", l=lease)

    def total() -> dict[str, int]:
        return {t: env.rows(f"SELECT count(*) AS n FROM {t}")[0]["n"] for t in LEDGER_TABLES}

    for table in LEDGER_TABLES:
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
            and all(
                "app.current_organization_id" in (p["qual"] or "")
                and "app.current_organization_id" in (p["with_check"] or "")
                for p in policies
            ),
        )
        for privilege, expected in (
            ("SELECT", True),
            ("INSERT", True),
            ("UPDATE", False),
            ("DELETE", False),
            ("TRUNCATE", False),
        ):
            got = env.rows(
                "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=table, p=privilege
            )[0]["ok"]
            check(f"{table}: sovra_app {privilege} is {expected}", got is expected)

    # --- a settled local lease: appended, replayed, never counted twice -------------------------
    before = total()
    code, body, err = entry("local_nvidia", org_a, "job-local", local_id, profile_id, "--record")
    check(
        f"record: A's CLEARED local lease is SETTLED and appended ({body} {err})",
        code == 0
        and body["status"] == "SETTLED"
        and body["recorded"]["appended"] is True
        and total()
        == {
            "compute_cost_bindings": before["compute_cost_bindings"] + 1,
            "compute_cost_ledger": before["compute_cost_ledger"] + 1,
        },
    )
    ledger = rows("compute_cost_ledger", local_id)
    bound = rows("compute_cost_bindings", local_id)
    check(
        "the ledger row is the reconciled amount (settled = accrued, nothing outstanding) and the "
        "binding names the profile and one GPU",
        len(ledger) == 1
        and ledger[0]["status"] == "SETTLED"
        and ledger[0]["settled_cost"] == ledger[0]["accrued_cost"] == Decimal(body["settled_cost"])
        and ledger[0]["outstanding"] == 0
        and len(bound) == 1
        and bound[0]["cost_profile_id"] == profile_id
        and bound[0]["gpu_count"] == 1,
    )
    code, body2, _ = entry("local_nvidia", org_a, "job-local", local_id, profile_id, "--record")
    check(
        "replay: recording the same reconciliation again appends nothing (idempotent)",
        code == 0
        and body2["recorded"]["appended"] is False
        and body2["recorded"]["seq"] == ledger[0]["seq"]
        and len(rows("compute_cost_ledger", local_id)) == 1,
    )
    code, body3, _ = entry("local_nvidia", org_a, "job-local", local_id, None, "--record")
    check(
        "the bound profile and GPU count are used when the caller names none",
        code == 0 and body3["recorded"]["appended"] is False,
    )

    # --- the profile and GPU count are the lease's, not the caller's ----------------------------
    for label, extra, profile in (
        ("another profile", (), other_a),
        ("another GPU count", ("--gpu-count", "2"), profile_id),
    ):
        before = total()
        code, body_x, err_x = entry(
            "local_nvidia", org_a, "job-local", local_id, profile, "--record", *extra
        )
        check(
            f"binding: {label} is refused cost_binding_mismatch and writes nothing ({err_x!r})",
            code == 3 and body_x["code"] == "cost_binding_mismatch" and total() == before,
        )
    code, body_r, err_r = entry("local_nvidia", org_a, "job-local", local_id, other_a)
    check(
        f"binding: even the read-only entry refuses another profile ({body_r})",
        code == 3 and body_r["code"] == "cost_binding_mismatch",
    )

    # --- a SETTLED entry is final ---------------------------------------------------------------
    higher = facts(
        "higher",
        {"meter": {"amount": "5.0", "currency": "USD", "as_of": datetime.now(UTC).isoformat()}},
    )
    before = total()
    code, body_s, err_s = entry(
        "local_nvidia", org_a, "job-local", local_id, profile_id, "--record", "--facts", higher
    )
    check(
        f"final: a later, different reconciliation of a SETTLED lease is refused ({err_s!r})",
        code == 2 and "cost_ledger_lease_settled" in err_s and total() == before,
    )
    check(
        "final: as the owner, UPDATE and DELETE of the SETTLED row are refused by the trigger",
        "cost_ledger_immutable"
        in (
            env.owner_fails(
                "UPDATE compute_cost_ledger SET basis = 'x' WHERE lease_id = :l", l=local_id
            )
            or ""
        )
        and "cost_ledger_immutable"
        in (
            env.owner_fails("DELETE FROM compute_cost_ledger WHERE lease_id = :l", l=local_id) or ""
        ),
    )
    for sql in (
        "UPDATE compute_cost_ledger SET basis = 'x' WHERE lease_id = :l",
        "DELETE FROM compute_cost_ledger WHERE lease_id = :l",
    ):
        err_u = env.app_fails(org_a, sql, l=local_id)
        check(
            f"final: as sovra_app, {sql.split()[0]} of the ledger is refused ({(err_u or '')[:50]})",
            err_u is not None and "permission denied" in err_u,
        )
    check(
        "final: the binding is final too (owner UPDATE refused)",
        "cost_binding_immutable"
        in (
            env.owner_fails(
                "UPDATE compute_cost_bindings SET gpu_count = 2 WHERE lease_id = :l", l=local_id
            )
            or ""
        ),
    )

    # --- a late or partial bill stays PENDING with the outstanding charge -----------------------
    code, bp, err_p = entry("byoc_kubernetes", org_a, "job-byoc", byoc_id, profile_id, "--record")
    check(
        f"pending: the BYOC lease (no invoice, unverified termination) is appended PENDING ({bp} {err_p})",
        code == 0 and bp["status"] == "PENDING" and bp["recorded"]["appended"] is True,
    )
    partial = facts(
        "partial",
        {"invoice": {"invoice_id": "inv-1", "amount": "0.0001", "currency": "USD", "final": False}},
    )
    below = facts(
        "below",
        {"invoice": {"invoice_id": "inv-2", "amount": "0.0001", "currency": "USD", "final": True}},
    )
    code, bq, _ = entry(
        "byoc_kubernetes", org_a, "job-byoc", byoc_id, profile_id, "--record", "--facts", partial
    )
    code2, br, _ = entry(
        "byoc_kubernetes", org_a, "job-byoc", byoc_id, profile_id, "--record", "--facts", below
    )
    byoc_rows = rows("compute_cost_ledger", byoc_id)
    check(
        f"pending: a partial bill and a final bill below the accrual each add a PENDING row; none "
        f"reads as settled and the outstanding charge is kept ({code} {code2} {bq} {br} {byoc_rows})",
        code == 0
        and code2 == 0
        and len(byoc_rows) == 3
        and all(r["status"] == "PENDING" and r["settled_cost"] is None for r in byoc_rows)
        and all(r["outstanding"] > 0 for r in byoc_rows)
        and "termination_unverified" in byoc_rows[-1]["pending_reasons"]
        and byoc_rows[0]["outstanding"] == Decimal(bp["accrued_cost"]),
    )
    bind_byoc = rows("compute_cost_bindings", byoc_id)
    check("pending: the BYOC lease has one binding", len(bind_byoc) == 1)

    # --- cancellation after start still records the started cost --------------------------------
    code, bc, err_c = entry(
        "local_nvidia", org_a, "job-open", open_id, profile_id, "--record", "--cancelled"
    )
    cancelled = rows("compute_cost_ledger", open_id)
    check(
        f"cancel: a cancelled, still-running lease records its started cost ({bc} {err_c})",
        code == 0
        and len(cancelled) == 1
        and cancelled[0]["cancelled"] is True
        and cancelled[0]["accrued_cost"] > 0
        and cancelled[0]["status"] == "PENDING"
        and "lifetime_open" in cancelled[0]["pending_reasons"],
    )

    # --- the "rounded up" money rule, through the CLI, the ledger and the database ---------------
    # A rate of 0.0001 per GPU hour makes any lifetime up to an hour cost far less than 0.0001:
    # rounded UP it is exactly 0.0001, half-even or floor would print and store 0.0000.
    tiny_profile = _profile(factory, ctx_a, "tiny rate", "0.0001")
    tiny_device = leases.DeviceCandidate(0, "NVIDIA TINY", f"GPU-tiny-{suffix}", 80 * GIB, 79 * GIB)
    actor_t = leases.DeviceLeaseActor("worker", "cost-proof", "req-tiny")
    with tenant_scoped_session_for(factory, ctx_a) as session:
        acquired = leases.acquire_device_lease(
            session,
            ctx_a,
            actor_t,
            holder_ref="job-tiny",
            min_vram_bytes=10 * GIB,
            candidates=(tiny_device,),
        ).lease
        tiny_id, tiny_epoch = acquired.id, acquired.fencing_epoch
    with tenant_scoped_session_for(factory, ctx_a) as session:
        leases.release_device_lease(
            session, ctx_a, actor_t, tiny_id, holder_ref="job-tiny", fencing_epoch=tiny_epoch
        )
    code, tiny_body, tiny_err = entry(
        "local_nvidia", org_a, "job-tiny", tiny_id, tiny_profile, "--record"
    )
    tiny_rows = rows("compute_cost_ledger", tiny_id)
    check(
        f"rounding: a started instance at a tiny rate is PRINTED as 0.0001, never 0.0000 "
        f"({tiny_body} {tiny_err})",
        code == 0
        and tiny_body["accrued_cost"] == "0.0001"
        and tiny_body["components"]["lifetime"] == "0.0001",
    )
    check(
        "rounding: the amount RECORDED in the ledger (numeric(24,4)) is the printed, rounded-up one",
        len(tiny_rows) == 1
        and tiny_rows[0]["accrued_cost"] == Decimal("0.0001")
        and tiny_rows[0]["outstanding"] == Decimal("0.0001")
        and str(tiny_rows[0]["accrued_cost"]) == "0.0001",
    )

    # --- BLOCKED writes nothing, stays visible with its code ------------------------------------
    eur = facts(
        "eur",
        {"meter": {"amount": "1.0", "currency": "EUR", "as_of": datetime.now(UTC).isoformat()}},
    )
    before = total()
    code, bb, _ = entry(
        "local_nvidia", org_b, "job-b", b_lease_id, profile_b, "--record", "--facts", eur
    )
    check(
        f"blocked: a currency mismatch is BLOCKED with its code and writes nothing ({bb})",
        code == 3
        and bb["status"] == "BLOCKED"
        and bb["code"] == "currency_mismatch"
        and total() == before
        and rows("compute_cost_bindings", b_lease_id) == [],
    )
    code, bn, err_n = entry("local_nvidia", org_b, "job-b", b_lease_id, profile_id, "--record")
    check(
        f"blocked: another organization's profile reads as missing: BLOCKED, nothing bound ({bn})",
        code == 3
        and bn["code"] == "rate_profile_unavailable"
        and total() == before
        and rows("compute_cost_bindings", b_lease_id) == [],
    )
    code, bo, _ = entry("local_nvidia", org_b, "job-b", b_lease_id, profile_b, "--record")
    check(
        "B records its own lease under its own profile",
        code == 0 and bo["recorded"]["appended"] is True,
    )

    # --- another organization sees and writes nothing of A's ------------------------------------
    for table in LEDGER_TABLES:
        sql = f"SELECT count(*) AS n FROM {table} WHERE lease_id = :l"
        check(
            f"{table}: as sovra_app, A sees its rows, B and no context see none (RLS)",
            env.app_rows(org_a, sql, l=local_id)[0]["n"] >= 1
            and env.app_rows(org_b, sql, l=local_id)[0]["n"] == 0
            and env.app_rows(None, sql, l=local_id)[0]["n"] == 0,
        )
    code_f, body_f, err_f = entry(
        "local_nvidia", org_b, "job-local", local_id, profile_b, "--record"
    )
    code_m, body_m, err_m = entry(
        "local_nvidia", org_b, "job-local", uuid.uuid4(), profile_b, "--record"
    )
    check(
        f"B recording A's lease answers exactly like a missing lease ({err_f!r})",
        code_f == 3 and code_m == 3 and body_f == body_m and body_f["code"] == "lease_not_found",
    )
    # --- a recorded charge is never lowered by a later reconciliation ---------------------------
    now_iso = datetime.now(UTC).isoformat()
    big = facts("big", {"meter": {"amount": "10.0", "currency": "USD", "as_of": now_iso}})
    stale = facts("stale", {"meter": {"amount": "3.0", "currency": "USD", "as_of": now_iso}})
    code, r1, e1 = entry(
        "local_nvidia", org_a, "job-open", open_id, None, "--record", "--facts", big
    )
    code2, r2, e2 = entry("local_nvidia", org_a, "job-open", open_id, None, "--record")
    code3, r3, e3 = entry(
        "local_nvidia", org_a, "job-open", open_id, None, "--record", "--facts", stale
    )
    open_rows = rows("compute_cost_ledger", open_id)
    check(
        f"floor: a meter of 10, then no facts, then a stale meter of 3 never lower the recorded "
        f"charge ({r1 and r1['accrued_cost']} {r2 and r2['accrued_cost']} {r3 and r3['accrued_cost']} {e1}{e2}{e3})",
        code == code2 == code3 == 0
        and Decimal(r1["accrued_cost"]) == Decimal("10")
        and Decimal(r2["accrued_cost"]) >= Decimal("10")
        and Decimal(r3["accrued_cost"]) >= Decimal("10")
        and all(row["outstanding"] >= Decimal("10") for row in open_rows[-3:]),
    )
    # --- SETTLED is final under concurrency ----------------------------------------------------
    import threading

    race_params = {
        "lease": b_lease_id,
        "project": uuid.UUID(int=9),
        "job": "job-b",
        "provider": "local_nvidia",
        "status": "SETTLED",
        "outstanding": Decimal("0"),
        "reasons": [],
    }
    holder = factory()
    holder.execute(
        text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_b)}
    )
    holder.execute(
        text(LEDGER_INSERT),
        {
            **race_params,
            "oid": org_b,
            "key": "a1" * 32,
            "accrued": Decimal("7"),
            "settled": Decimal("7"),
        },
    )
    outcome: dict[str, Any] = {}

    def second() -> None:
        outcome["err"] = env.app_fails(
            org_b,
            LEDGER_INSERT,
            oid=org_b,
            **{**race_params, "key": "b2" * 32, "accrued": Decimal("9"), "settled": Decimal("9")},
        )
        outcome["done"] = True

    thread = threading.Thread(target=second)
    thread.start()
    thread.join(timeout=3)
    blocked_while_open = thread.is_alive()
    holder.commit()
    holder.close()
    thread.join(timeout=20)
    settled = env.rows(
        "SELECT settled_cost FROM compute_cost_ledger WHERE lease_id = :l AND status = 'SETTLED'",
        l=b_lease_id,
    )
    check(
        f"race: two concurrent SETTLED writers are serialised: the second waits for the first, "
        f"then is refused cost_ledger_lease_settled ({outcome.get('err')!r})",
        blocked_while_open
        and outcome.get("done") is True
        and "cost_ledger_lease_settled" in (outcome.get("err") or "")
        and [r["settled_cost"] for r in settled] == [Decimal("7")],
    )
    # --- the floor holds even for a writer that read a stale one ---------------------------------
    pend_params = {
        "lease": open_id,
        "project": uuid.UUID(int=9),
        "job": "job-open",
        "provider": "local_nvidia",
        "settled": None,
        "reasons": ["lifetime_open"],
    }
    floor_row = env.rows(
        "SELECT max(accrued_cost) AS m FROM compute_cost_ledger WHERE lease_id = :l", l=open_id
    )[0]["m"]
    low = env.app_fails(
        org_a,
        LEDGER_INSERT,
        oid=org_a,
        **{
            **pend_params,
            "status": "PENDING",
            "key": "c3" * 32,
            "accrued": floor_row - Decimal("1"),
            "outstanding": floor_row - Decimal("1"),
        },
    )
    check(
        f"floor: direct SQL cannot append a LOWER accrual to a lease ({(low or '')[:60]})",
        low is not None and "cost_ledger_accrual_lowered" in low,
    )
    big_row = floor_row + Decimal("1000")
    holder = factory()
    holder.execute(
        text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_a)}
    )
    holder.execute(
        text(LEDGER_INSERT),
        {
            **pend_params,
            "oid": org_a,
            "status": "PENDING",
            "key": "d4" * 32,
            "accrued": big_row,
            "outstanding": big_row,
        },
    )
    outcome2: dict[str, Any] = {}

    def stale_writer() -> None:
        # read the (old) floor, then append a SETTLED row below the row the holder is committing
        outcome2["err"] = env.app_fails(
            org_a,
            LEDGER_INSERT,
            oid=org_a,
            **{
                **pend_params,
                "status": "SETTLED",
                "key": "e5" * 32,
                "accrued": floor_row,
                "settled": floor_row,
                "outstanding": Decimal("0"),
                "reasons": [],
            },
        )
        outcome2["done"] = True

    thread2 = threading.Thread(target=stale_writer)
    thread2.start()
    thread2.join(timeout=3)
    waited = thread2.is_alive()
    holder.commit()
    holder.close()
    thread2.join(timeout=20)
    check(
        f"floor race: a stale writer waits for the committing one, then is refused "
        f"cost_ledger_accrual_lowered ({outcome2.get('err')!r:.80})",
        waited
        and outcome2.get("done") is True
        and "cost_ledger_accrual_lowered" in (outcome2.get("err") or "")
        and env.rows(
            "SELECT count(*) AS n FROM compute_cost_ledger WHERE lease_id = :l AND status = 'SETTLED'",
            l=open_id,
        )[0]["n"]
        == 0,
    )
    code_cur = env.app_fails(
        org_a,
        LEDGER_INSERT.replace("'USD'", "'EUR'"),
        oid=org_a,
        **{
            **pend_params,
            "status": "PENDING",
            "key": "f6" * 32,
            "accrued": big_row + 1,
            "outstanding": big_row + 1,
        },
    )
    check(
        "floor: a row in another currency than the lease's recorded one is refused",
        code_cur is not None and "cost_ledger_accrual_lowered" in code_cur,
    )
    check(
        "race: the database also holds one SETTLED row per lease by a partial unique index",
        env.rows(
            "SELECT count(*) AS n FROM pg_indexes WHERE indexname = 'uq_compute_cost_ledger_settled'"
        )[0]["n"]
        == 1,
    )
    check(
        "bindings: a local lease cannot be bound as byoc_kubernetes (the trigger checks the provider)",
        "cost_binding_lease_not_found"
        in (
            env.app_fails(
                org_a,
                "INSERT INTO compute_cost_bindings (lease_id, organization_id, project_id, job_id, "
                "provider, cost_profile_id, gpu_count) VALUES (:l, :o, :p, 'job-x', "
                "'byoc_kubernetes', :c, 1)",
                l=open_id,
                o=org_a,
                p=uuid.UUID(int=9),
                c=profile_id,
            )
            or ""
        ),
    )
    params = {
        "lease": local_id,
        "project": uuid.UUID(int=9),
        "job": "job-local",
        "provider": "local_nvidia",
        "key": "ab" * 32,
        "status": "SETTLED",
        "accrued": Decimal("1"),
        "settled": Decimal("1"),
        "outstanding": Decimal("0"),
        "reasons": [],
    }
    err_1 = env.app_fails(org_b, LEDGER_INSERT, oid=org_a, **{k: v for k, v in params.items()})
    err_2 = env.app_fails(org_b, LEDGER_INSERT, oid=org_b, **params)
    err_3 = env.app_fails(org_a, LEDGER_INSERT, oid=org_a, **params)
    check(
        f"direct SQL: B writing a row for A's organization or A's lease is refused ({(err_1 or '')[:40]} / {(err_2 or '')[:40]})",
        err_1 is not None
        and ("row-level security" in err_1 or "cost_ledger_lease_not_found" in err_1)
        and err_2 is not None
        and "cost_ledger_lease_not_found" in err_2,
    )
    check(
        f"direct SQL: even A cannot add a different row to a SETTLED lease ({(err_3 or '')[:50]})",
        err_3 is not None and "cost_ledger_lease_settled" in err_3,
    )
    pend = {**params, "lease": byoc_id, "job": "job-byoc", "provider": "byoc_kubernetes"}
    shape_a = env.app_fails(
        org_a,
        LEDGER_INSERT,
        oid=org_a,
        **{**pend, "key": "cd" * 32, "status": "SETTLED", "outstanding": Decimal("1")},
    )
    shape_b = env.app_fails(
        org_a,
        LEDGER_INSERT,
        oid=org_a,
        **{
            **pend,
            "key": "ef" * 32,
            "status": "PENDING",
            "settled": Decimal("1"),
            "reasons": ["invoice_missing"],
        },
    )
    shape_c = env.app_fails(
        org_a, LEDGER_INSERT, oid=org_a, **{**pend, "key": "01" * 32, "provider": "local_nvidia"}
    )
    check(
        "direct SQL: a SETTLED row with an outstanding amount, a PENDING row with a settled cost "
        "and a row whose provider differs from the binding are all refused",
        all(e is not None for e in (shape_a, shape_b, shape_c))
        and "ck_compute_cost_ledger_shape" in (shape_a or "")
        and "ck_compute_cost_ledger_shape" in (shape_b or "")
        and "cost_ledger_binding_mismatch" in (shape_c or ""),
    )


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
        local_id, local_epoch = local.id, local.fencing_epoch
    with tenant_scoped_session_for(factory, ctx_a) as session:
        leases.release_device_lease(
            session, ctx_a, actor, local_id, holder_ref="job-local", fencing_epoch=local_epoch
        )
    with tenant_scoped_session_for(factory, ctx_a) as session:
        job = leases.acquire_job_lease(
            session, ctx_a, actor, holder_ref="job-byoc", resource_id=f"job-{suffix}"
        ).lease
        byoc_id, byoc_epoch = job.id, job.fencing_epoch
    with tenant_scoped_session_for(factory, ctx_a) as session:
        leases.release_job_lease(
            session, ctx_a, actor, byoc_id, holder_ref="job-byoc", fencing_epoch=byoc_epoch
        )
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
            factory,
            org,
            provider=provider,
            job_id=job_id,
            lease_id=lease,
            project_id=uuid.UUID(int=9),
            cost_profile_id=profile,
            gpu_count=None,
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
        provider: str,
        org: uuid.UUID,
        job_id: str,
        lease: Any,
        profile: uuid.UUID | None,
        *extra: str,
    ):
        profile_args = [] if profile is None else ["--cost-profile-id", str(profile)]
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
            "--context",
            "proof-context",
            "--namespace",
            "sovra-jobs",
            *profile_args,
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
        f"CLI: B naming A's lease is the same BLOCKED answer as a missing lease ({body_b})",
        code_b == 3
        and code_m == 3
        and body_b == body_m
        and body_b["status"] == "BLOCKED"
        and body_b["code"] == "lease_not_found",
    )
    code, body, _ = entry("local_nvidia", org_b, "job-b", b_lease_id, profile_id)
    check(
        f"CLI: B's own lease with A's profile is BLOCKED rate_profile_unavailable ({body})",
        code == 3 and body["status"] == "BLOCKED" and body["code"] == "rate_profile_unavailable",
    )
    check("CLI: nothing was written (row counts unchanged)", counts() == before)
    check_ledger(
        env,
        entry,
        owner_counts=counts,
        orgs=(org_a, org_b),
        leases_=(local_id, byoc_id, open_id, b_lease_id),
        profile_id=profile_id,
        suffix=suffix,
        factory=factory,
    )
    _finish()


if __name__ == "__main__":
    main()
