#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,call-arg,return-value,type-var,func-returns-value,var-annotated,method-assign"
# ruff: noqa: E501
"""FTF-0807-P2 negative-test proof (no network, no cluster, no GPU, no database server): the
durable actual-cost ledger, its lease binding and `get_cost` on both providers.

What PostgreSQL alone can prove (row-level security, the insert-only grants, the final-row triggers,
true cross-tenant refusal) is proven on a live server by
`tests/integration/test_ftf_0807_p2_cost_binding.py`. This file proves the code around it, over a
real SQLite database:

A  the P1 reviewer nits: `unbounded_pending`, a bound on `meter.as_of`, never_started with a
   positive invoice, the string form of `outstanding`;
B  `get_cost` on both providers delegates to the `CostReader` port: no reader, a refusal, a faulting
   reader and a wrong answer are each a typed BLOCKED, never a cost;
C  the store: the binding is written once and refuses any other profile / GPU count / job / project
   / provider; a replay appends nothing; a race returns the winner's row; the migration's own
   codes become the store's; an unrelated database error propagates; another organization's rows
   are never read;
D  the worker binding: the lease's own profile and GPU count win, a different one is refused, the
   record key moves with every fact it covers, BLOCKED is never recorded, store refusals keep
   their code;
E  the `compute-cost --record` entry: reads by default, writes only a reconciled cost, a BLOCKED
   cost writes nothing and stays visible with its code;
F  migration 0059 as the SQL `alembic --sql` renders it (offline): Law 18 restated independently;
G  the 08 contract: enums byte-equal the module constants, real output validates, tampered output
   does not, both providers really have `get_cost`.

Run: `uv run python3 tests/tasks/test_ftf_0807_p2.py`
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import jsonschema  # noqa: E402
import yaml  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from workers.training import __main__ as entry  # noqa: E402
from workers.training import actual_compute_cost as ac  # noqa: E402
from workers.training import actual_cost_binding as binding  # noqa: E402
from workers.training import byoc_kubernetes_provider as bk  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.compute_estimation import RateProfile  # noqa: E402

from app.compute import cost_ledger_store as store  # noqa: E402
from app.costs.cost_profile_crud import CostProfileNotFoundError  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-0807-P2"
FAILURES: list[str] = []
CHECKS = [0]
D = Decimal
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ORG1 = uuid.UUID("1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
ORG2 = uuid.UUID("2a2a2a2a-3b3b-4c3c-8d4d-6e6e6e6e6e6e")
PROJECT = uuid.UUID("3a3a3a3a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
PROFILE = uuid.UUID("4a4a4a4a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
OTHER_PROFILE = uuid.UUID("5a5a5a5a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
LEASE = uuid.UUID("6a6a6a6a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
OPENAPI = ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml"
SCHEMA = ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json"
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0059_compute_cost_ledger.py"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def rate(**kw: Any) -> RateProfile:
    base: dict[str, Any] = {
        "profile_id": str(PROFILE),
        "profile_type": "local_hardware",
        "rate_unit": "per_gpu_hour",
        "rate_amount": D("2.00"),
        "currency": "USD",
        "source": "owner",
        "effective_at": T0 - timedelta(days=1),
        "verified_at": T0 - timedelta(days=1),
        "expires_at": None,
    }
    base.update(kw)
    return RateProfile(**base)


def life(hours: float | None = 1, *, verified: bool = True, never: bool = False):
    if never:
        return ac.InstanceLifetime(None, None, verified, never_started=True)
    ended = None if hours is None else T0 + timedelta(hours=hours)
    return ac.InstanceLifetime(T0, ended, verified)


def req(**kw: Any) -> ac.CostRequest:
    base: dict[str, Any] = {
        "organization_id": "org-1",
        "project_id": "proj-1",
        "job_id": "job-1",
        "lease_id": "lease-1",
        "provider": "local_nvidia",
        "invoice_required": False,
        "lifetime": life(),
        "as_of": T0 + timedelta(hours=5),
        "rate_profile": rate(),
    }
    base.update(kw)
    return ac.CostRequest(**base)


def blocked(result: Any, code: str) -> bool:
    return isinstance(result, ac.BlockedCost) and result.code == code and result.status == "BLOCKED"


# --- A: the P1 reviewer nits --------------------------------------------------------------------
def part_a2_recorded_floor() -> None:
    """The ledger's latest accrual is a floor: a later reconciliation cannot lower a charge."""
    rec = {"recorded_accrual": D("10.0000"), "recorded_currency": "USD"}
    byoc = {"invoice_required": True, "provider": "byoc_kubernetes"}
    five = ac.ProviderInvoice("inv-5", D("5"), "USD", True)
    got = ac.reconcile_actual_cost(req(invoice=five, **byoc, **rec))
    check(
        "R1",
        "a final invoice BELOW the recorded accrual stays PENDING with the difference outstanding",
        got.status == "PENDING"
        and "invoice_below_accrual" in got.pending_reasons
        and got.accrued_cost == D("10.0000")
        and got.outstanding == D("5.0000")
        and got.settled_cost is None,
    )
    check(
        "R2",
        "without the recorded floor the same invoice would settle at 5 (the floor is what holds it)",
        ac.reconcile_actual_cost(req(invoice=five, **byoc)).status == "SETTLED",
    )
    none = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False), **rec))
    check(
        "R3",
        "a reconciliation with no facts keeps the recorded charge (accrued and outstanding)",
        none.accrued_cost == D("10.0000") and none.outstanding == D("10.0000"),
    )
    stale = ac.ProviderMeter(D("3"), "USD", T0 + timedelta(hours=1))
    got = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False), meter=stale, **rec))
    check(
        "R4",
        "a lower, stale meter reading cannot lower the recorded charge",
        got.accrued_cost == D("10.0000") and got.outstanding == D("10.0000"),
    )
    got = ac.reconcile_actual_cost(
        req(invoice=ac.ProviderInvoice("inv-9", D("12"), "USD", True), **byoc, **rec)
    )
    check(
        "R5",
        "a final invoice at or above the recorded accrual settles at the invoice",
        got.status == "SETTLED" and got.settled_cost == D("12.0000"),
    )
    check(
        "R6",
        "a recorded accrual of zero and no record are the same (nothing to floor)",
        ac.reconcile_actual_cost(req(recorded_accrual=D("0"), recorded_currency="USD")).accrued_cost
        == ac.reconcile_actual_cost(req()).accrued_cost,
    )
    check(
        "R7",
        "a recorded accrual in another currency is BLOCKED currency_mismatch",
        blocked(
            ac.reconcile_actual_cost(req(recorded_accrual=D("1"), recorded_currency="EUR")),
            "currency_mismatch",
        ),
    )
    for tag, kw in (
        ("negative", {"recorded_accrual": D("-1"), "recorded_currency": "USD"}),
        ("float", {"recorded_accrual": 1.5, "recorded_currency": "USD"}),
        ("not finite", {"recorded_accrual": D("NaN"), "recorded_currency": "USD"}),
        ("no currency", {"recorded_accrual": D("1"), "recorded_currency": None}),
        ("bad currency", {"recorded_accrual": D("1"), "recorded_currency": "usd"}),
    ):
        check(
            "R8",
            f"a {tag} recorded accrual is BLOCKED amount_invalid",
            blocked(ac.reconcile_actual_cost(req(**kw)), "amount_invalid"),
        )
    a = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False), **rec)).to_dict()
    b = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False), **rec)).to_dict()
    check("R9", "the same recorded floor gives the same result (replay is idempotent)", a == b)


def part_a_nits() -> None:
    big = ac.ProviderInvoice("inv-9", D("5"), "USD", True)
    check(
        "A12",
        "a final invoice on an ENDED but UNVERIFIED lifetime is only a floor (partial basis)",
        ac.reconcile_actual_cost(req(lifetime=life(1, verified=False), invoice=big)).basis
        == "partial_invoice_and_accrual",
    )
    check(
        "A13",
        "a final invoice on a VERIFIED but still OPEN lifetime is only a floor (partial basis)",
        ac.reconcile_actual_cost(req(lifetime=life(None, verified=True), invoice=big)).basis
        == "partial_invoice_and_accrual",
    )
    check(
        "A14",
        "a final invoice on an ended, verified lifetime is the answer",
        ac.reconcile_actual_cost(req(lifetime=life(1, verified=True), invoice=big)).basis
        == "final_invoice",
    )
    settled = ac.reconcile_actual_cost(req())
    check(
        "A1",
        "a settled cost is not unbounded",
        settled.status == "SETTLED" and settled.unbounded_pending is False,
    )
    for tag, kwargs in (
        ("lifetime open", {"lifetime": life(None)}),
        ("termination unverified", {"lifetime": life(1, verified=False)}),
        ("open pending charge", {"pending_charges_open": True}),
    ):
        got = ac.reconcile_actual_cost(req(**kwargs))
        check(
            "A2",
            f"{tag}: PENDING and unbounded (the accrual can still grow)",
            got.status == "PENDING" and got.unbounded_pending is True,
        )
    missing = ac.reconcile_actual_cost(req(invoice_required=True))
    check(
        "A3",
        "a missing invoice alone is PENDING but BOUNDED (the accrual is final, only the bill is late)",
        missing.status == "PENDING"
        and missing.pending_reasons == ("invoice_missing",)
        and missing.unbounded_pending is False,
    )
    low = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            invoice=ac.ProviderInvoice("inv-1", D("0.10"), "USD", True),
        )
    )
    check(
        "A4",
        "a final invoice below the accrual is PENDING, outstanding, bounded",
        low.status == "PENDING"
        and "invoice_below_accrual" in low.pending_reasons
        and low.unbounded_pending is False
        and low.outstanding > 0,
    )
    check(
        "A5",
        "unbounded_pending is in to_dict, a boolean",
        settled.to_dict()["unbounded_pending"] is False
        and ac.reconcile_actual_cost(req(lifetime=life(None))).to_dict()["unbounded_pending"]
        is True,
    )
    for cost, expected in (
        (settled, "0.0000"),
        (ac.reconcile_actual_cost(req(invoice_required=True)), "2.0000"),
        (low, "1.9000"),
    ):
        check(
            "A6",
            f"outstanding is always four places ({cost.outstanding} -> {expected})",
            cost.to_dict()["outstanding"] == expected,
        )
    never = ac.reconcile_actual_cost(req(lifetime=life(never=True), rate_profile=None))
    check(
        "A7",
        "a never-started instance reads 0.0000 for outstanding too",
        never.to_dict()["outstanding"] == "0.0000" and never.to_dict()["accrued_cost"] == "0.0000",
    )
    future = ac.ProviderMeter(D("1"), "USD", T0 + timedelta(hours=6))
    now = ac.ProviderMeter(D("1"), "USD", T0 + timedelta(hours=5))
    check(
        "A8",
        "a meter reading from the future is BLOCKED amount_invalid",
        blocked(ac.reconcile_actual_cost(req(meter=future)), "amount_invalid"),
    )
    check(
        "A9",
        "a meter reading exactly at as_of is accepted",
        isinstance(ac.reconcile_actual_cost(req(meter=now)), ac.ActualCost),
    )
    for tag, final in (("final", True), ("partial", False)):
        inv = ac.ProviderInvoice("inv-1", D("5"), "USD", final)
        check(
            "A10",
            f"never_started with a positive {tag} invoice is BLOCKED lifetime_invalid",
            blocked(
                ac.reconcile_actual_cost(req(lifetime=life(never=True), invoice=inv)),
                "lifetime_invalid",
            ),
        )
    zero = ac.ProviderInvoice("inv-0", D("0"), "USD", True)
    check(
        "A11",
        "never_started with a zero final invoice is a zero cost, not an error",
        isinstance(
            ac.reconcile_actual_cost(req(lifetime=life(never=True), invoice=zero)), ac.ActualCost
        ),
    )


# --- B: get_cost on both providers --------------------------------------------------------------
class Reader:
    def __init__(self, result: Any = None, raises: BaseException | None = None) -> None:
        self.result, self.raises, self.calls = result, raises, []

    def read(self, provider: str, query: ac.CostQuery) -> Any:
        self.calls.append((provider, query))
        if self.raises is not None:
            raise self.raises
        return self.result


QUERY = ac.CostQuery(lease_id=str(LEASE), project_id=str(PROJECT), job_id="job-1")


def local(reader: Any) -> lp.LocalNvidiaProvider:
    return lp.LocalNvidiaProvider(
        approved_paths=lp.ApprovedLocalPaths(roots=()),
        work_dir="/x",
        min_free_storage_bytes=1,
        object_store=None,
        cost_reader=reader,
    )


def byoc(reader: Any) -> bk.BYOCKubernetesProvider:
    return bk.BYOCKubernetesProvider(
        kubectl=object(),
        organization_id=str(ORG1),
        project_id=str(PROJECT),
        namespace="sovra-jobs",
        cost_reader=reader,
    )


def part_b_get_cost() -> None:
    good = ac.reconcile_actual_cost(req())
    for kind, make in (("local_nvidia", local), ("byoc_kubernetes", byoc)):
        reader = Reader(good)
        got = make(reader).get_cost_now(QUERY)
        check(
            "B1",
            f"{kind}: get_cost returns the reader's actual cost for its own provider kind",
            got is good and reader.calls == [(kind, QUERY)],
        )
        check(
            "B2",
            f"{kind}: the async get_cost is the same answer",
            asyncio.run(make(Reader(good)).get_cost(QUERY)) is good,
        )
        none = make(None).get_cost_now(QUERY)
        check(
            "B3",
            f"{kind}: no reader is BLOCKED cost_store_not_configured",
            blocked(none, "cost_store_not_configured"),
        )
        for code in ac.STORE_BLOCKED_CODES:
            refused = make(Reader(raises=ac.CostReaderRefused(code))).get_cost_now(QUERY)
            check("B4", f"{kind}: a refusal keeps its code {code}", blocked(refused, code))
        fault = make(Reader(raises=RuntimeError("secret connection string"))).get_cost_now(QUERY)
        check(
            "B5",
            f"{kind}: a failing store is BLOCKED cost_store_unavailable, content-free",
            blocked(fault, "cost_store_unavailable")
            and "secret" not in fault.detail
            and "RuntimeError" in fault.detail,
        )
        wrong = make(Reader({"status": "SETTLED"})).get_cost_now(QUERY)
        check(
            "B6",
            f"{kind}: a store answering with anything else is BLOCKED, never a cost",
            blocked(wrong, "cost_store_unavailable"),
        )
        passthrough = make(Reader(ac.BlockedCost("rate_profile_unavailable", "x"))).get_cost_now(
            QUERY
        )
        check(
            "B7",
            f"{kind}: the reader's own BLOCKED passes through unchanged",
            blocked(passthrough, "rate_profile_unavailable"),
        )
        check(
            "B8",
            f"{kind}: a non-CostQuery is BLOCKED invalid_request and the reader is not called",
            blocked(make(Reader(good)).get_cost_now("lease"), "invalid_request"),
        )
    try:
        ac.CostReaderRefused("rate_profile_unavailable")
        unknown = False
    except ValueError:
        unknown = True
    check("B9", "an unknown reader refusal code is refused at construction", unknown)
    check(
        "B10",
        "the reader refusal's text is its code",
        str(ac.CostReaderRefused("lease_not_found")) == "lease_not_found",
    )
    check(
        "B11",
        "the invoice rule table covers exactly the two shipped providers",
        ac.INVOICE_REQUIRED == {"local_nvidia": False, "byoc_kubernetes": True},
    )


# --- C: the store over SQLite --------------------------------------------------------------------
class PgOrig:
    def __init__(self, message: str) -> None:
        self.message = message

    def __str__(self) -> str:
        return self.message


class PgLikeSession(Session):
    """A real SQLite session. `rivals` are run just before the store's savepoint (a competitor
    commits first); `fail_with` makes the next flush raise an IntegrityError carrying a message
    the way psycopg reports a trigger's RAISE."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rivals: list[Any] = []
        self.fail_with: str | None = None
        self.fail_class: Any = IntegrityError
        self.savepoints = 0

    def begin_nested(self):
        self.savepoints += 1
        if self.rivals:
            self.rivals.pop(0)(self)
        return super().begin_nested()

    def flush(self, objects=None):
        if self.fail_with is not None and self.new:
            message, self.fail_with = self.fail_with, None
            raise self.fail_class("INSERT", {}, PgOrig(message))
        return super().flush(objects)


def passthrough(session: Session, organization_id: uuid.UUID, statement: Any, params: Any = None):
    return session.execute(statement)


@contextlib.contextmanager
def world():
    engine = create_engine("sqlite://")
    store.ComputeCostBinding.__table__.create(engine)
    store.ComputeCostLedgerEntry.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_compute_cost_ledger_record ON compute_cost_ledger "
                "(organization_id, lease_id, record_key)"
            )
        )
    saved = (store.execute_tenant_scoped, store.get_cost_profile)
    state = {"profile_exists": True}

    def get_profile(session: Any, context: Any, profile_id: Any) -> Any:
        if not state["profile_exists"]:
            raise CostProfileNotFoundError(str(profile_id))
        return SimpleNamespace(id=profile_id)

    store.execute_tenant_scoped = passthrough
    store.get_cost_profile = get_profile
    try:
        with PgLikeSession(engine) as session:
            yield session, TenantContext(organization_id=ORG1), state
    finally:
        store.execute_tenant_scoped, store.get_cost_profile = saved
        engine.dispose()


def bind(session, ctx, **over):
    values = {
        "lease_id": LEASE,
        "provider": "local_nvidia",
        "project_id": PROJECT,
        "job_id": "job-1",
        "cost_profile_id": PROFILE,
        "gpu_count": 1,
    }
    values.update(over)
    return store.bind_cost_profile(session, ctx, **values)


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except store.CostLedgerError as exc:
        check("ERR", f"a refusal's text is its code only ({exc})", str(exc) == exc.code)
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def entry_kwargs(binding_row, key: str = "ab" * 32, **over) -> dict[str, Any]:
    values = {
        "record_key": key,
        "status": "PENDING",
        "currency": "USD",
        "accrued_cost": D("1.5000"),
        "settled_cost": None,
        "outstanding": D("1.5000"),
        "pending_reasons": ("invoice_missing",),
        "basis": "lifetime_and_meter",
        "instance_seconds": 2700,
        "cancelled": False,
        "rate_profile_id": PROFILE,
        "components": {"lifetime": "1.5000", "meter": None},
    }
    values.update(over)
    return values


def part_c_store() -> None:
    from sqlalchemy.exc import DataError

    # a non-integrity database error: the migration's code still maps; anything else propagates
    with world() as (s, ctx, state):
        s.fail_class, s.fail_with = DataError, "cost_binding_lease_not_found"
        check(
            "C25",
            "binding: a non-integrity database error carrying the migration's code maps to it",
            code_of(lambda: bind(s, ctx)) == "lease_not_found",
        )
        s.fail_class, s.fail_with = DataError, "some data problem"
        got = code_of(lambda: bind(s, ctx))
        check(
            "C26",
            f"binding: another database error propagates ({got})",
            (got or "").startswith("DataError"),
        )
        row = bind(s, ctx)
        s.fail_class, s.fail_with = DataError, "cost_ledger_lease_settled"
        check(
            "C27",
            "append: a non-integrity database error carrying the migration's code maps to it",
            code_of(lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row)))
            == "cost_ledger_lease_settled",
        )
        s.fail_class, s.fail_with = DataError, "some data problem"
        got = code_of(lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row)))
        check(
            "C28",
            f"append: another database error propagates ({got})",
            (got or "").startswith("DataError"),
        )
    for bad in (" lease_not_found", "LEASE_NOT_FOUND", "lease_not_found "):
        for cls in (store.CostLedgerError, ac.CostReaderRefused):
            try:
                cls(bad)
                tolerated = True
            except ValueError:
                tolerated = False
            check("C29", f"{cls.__name__}: a code is exact, {bad!r} is refused", not tolerated)
    with world() as (s, ctx, state):
        s.fail_class, s.fail_with = DataError, "cost_ledger_lease_settled"
        check(
            "C32",
            "binding: a non-integrity error maps to ITS OWN code, not a fallback",
            code_of(lambda: bind(s, ctx)) == "cost_ledger_lease_settled",
        )
    with world() as (s, ctx, state):
        saved_get = store.get_cost_binding
        store.get_cost_binding = lambda session, context, lease: None
        try:
            got = code_of(lambda: bind(s, ctx))
        finally:
            store.get_cost_binding = saved_get
        check(
            "C33",
            "binding: a lease id whose binding is not visible after the insert is lease_not_found",
            got == "lease_not_found",
        )
    with world() as (s, ctx, state):
        bind(s, ctx, job_id="JOB-1")
        check(
            "C34",
            "a stored upper-case job id is not the lower-case one",
            code_of(lambda: bind(s, ctx, job_id="job-1")) == "cost_binding_mismatch",
        )
    with world() as (s, ctx, state):
        for bad in (" local_nvidia", "LOCAL_NVIDIA", "local_nvidia "):
            check(
                "C30",
                f"a provider is exact, {bad!r} is invalid_request",
                code_of(lambda bad=bad: bind(s, ctx, provider=bad)) == "invalid_request",
            )
        bind(s, ctx)
        check(
            "C31",
            "a stored provider and job id are compared exactly (no case or whitespace tolerance)",
            code_of(lambda: bind(s, ctx, job_id="JOB-1")) == "cost_binding_mismatch"
            and code_of(lambda: bind(s, ctx, provider="byoc_kubernetes"))
            == "cost_binding_mismatch",
        )
    with world() as (s, ctx, state):
        first = bind(s, ctx)
        check(
            "C1",
            "the first record writes the binding as given",
            first.lease_id == LEASE
            and first.organization_id == ORG1
            and first.cost_profile_id == PROFILE
            and first.gpu_count == 1
            and first.job_id == "job-1"
            and first.project_id == PROJECT
            and first.provider == "local_nvidia",
        )
        again = bind(s, ctx)
        rows = s.execute(text("SELECT count(*) FROM compute_cost_bindings")).scalar()
        check(
            "C2",
            "the same binding again is the same row, no second one",
            again is first and rows == 1,
        )
        for tag, over in (
            ("another profile", {"cost_profile_id": OTHER_PROFILE}),
            ("another GPU count", {"gpu_count": 2}),
            ("another job", {"job_id": "job-2"}),
            ("another project", {"project_id": uuid.uuid4()}),
            ("another provider", {"provider": "byoc_kubernetes"}),
        ):
            check(
                "C3",
                f"{tag} is cost_binding_mismatch",
                code_of(lambda over=over: bind(s, ctx, **over)) == "cost_binding_mismatch",
            )
        check(
            "C4",
            "get_cost_binding reads it; an unknown lease reads None",
            store.get_cost_binding(s, ctx, LEASE) is first
            and store.get_cost_binding(s, ctx, uuid.uuid4()) is None,
        )
        other = TenantContext(organization_id=ORG2)
        check(
            "C5",
            "another organization's context reads no binding of this one",
            store.get_cost_binding(s, other, LEASE) is None,
        )
    with world() as (s, ctx, state):
        state["profile_exists"] = False
        check(
            "C6",
            "a profile the organization cannot read is cost_profile_not_found and binds nothing",
            code_of(lambda: bind(s, ctx)) == "cost_profile_not_found"
            and s.execute(text("SELECT count(*) FROM compute_cost_bindings")).scalar() == 0,
        )
    with world() as (s, ctx, state):
        bad_ids: dict[str, Any] = {
            "lease_id": "x",
            "project_id": "x",
            "cost_profile_id": "x",
            "provider": "aws",
            "job_id": "a b",
            "gpu_count": 0,
        }
        for field, value in {**bad_ids, "gpu_count": 4097}.items():
            check(
                "C7",
                f"{field}={value!r} is invalid_request",
                code_of(lambda f=field, v=value: bind(s, ctx, **{f: v})) == "invalid_request",
            )
        check(
            "C7",
            "a bool GPU count and an empty job id are invalid_request",
            code_of(lambda: bind(s, ctx, gpu_count=True)) == "invalid_request"
            and code_of(lambda: bind(s, ctx, job_id="")) == "invalid_request",
        )
        check(
            "C7",
            "the GPU count bounds 1 and 4096 are inclusive",
            bind(s, ctx, gpu_count=1) is not None
            and bind(s, ctx, lease_id=uuid.uuid4(), gpu_count=4096).gpu_count == 4096,
        )
        check(
            "C7",
            "a non-uuid lease id is invalid_request for the reader too",
            code_of(lambda: store.get_cost_binding(s, ctx, "x")) == "invalid_request",
        )
    # a race: a rival commits the binding between this call's read and its insert
    with world() as (s, ctx, state):

        def rival(session, profile=PROFILE):
            session.add(
                store.ComputeCostBinding(
                    lease_id=LEASE,
                    organization_id=ORG1,
                    project_id=PROJECT,
                    job_id="job-1",
                    provider="local_nvidia",
                    cost_profile_id=profile,
                    gpu_count=1,
                )
            )
            session.flush()

        s.rivals.append(rival)
        won = bind(s, ctx)
        check(
            "C8",
            "a rival that bound the same first wins: its row is returned, no second row",
            won.cost_profile_id == PROFILE
            and s.execute(text("SELECT count(*) FROM compute_cost_bindings")).scalar() == 1,
        )
    with world() as (s, ctx, state):
        s.rivals.append(lambda session: rival_other(session))

        def rival_other(session):
            session.add(
                store.ComputeCostBinding(
                    lease_id=LEASE,
                    organization_id=ORG1,
                    project_id=PROJECT,
                    job_id="job-1",
                    provider="local_nvidia",
                    cost_profile_id=OTHER_PROFILE,
                    gpu_count=1,
                )
            )
            session.flush()

        check(
            "C9",
            "a rival that bound a DIFFERENT profile first makes this call a cost_binding_mismatch",
            code_of(lambda: bind(s, ctx)) == "cost_binding_mismatch",
        )
    # the migration's own codes become the store's codes
    for message, expected in (
        ("cost_binding_lease_not_found", "lease_not_found"),
        ("cost_ledger_lease_not_found", "lease_not_found"),
        ("cost_ledger_binding_mismatch", "cost_binding_mismatch"),
        ("cost_ledger_lease_settled", "cost_ledger_lease_settled"),
        ("cost_ledger_accrual_lowered", "cost_ledger_accrual_lowered"),
    ):
        with world() as (s, ctx, state):
            s.fail_with = message
            check(
                "C10",
                f"binding: the database's {message} is {expected}",
                code_of(lambda: bind(s, ctx)) == expected,
            )
        with world() as (s, ctx, state):
            row = bind(s, ctx)
            s.fail_with = message
            got = code_of(lambda row=row: store.append_cost_entry(s, ctx, row, **entry_kwargs(row)))
            check("C11", f"append: the database's {message} is {expected}", got == expected)
    with world() as (s, ctx, state):
        s.fail_with = "some other integrity problem"
        got = code_of(lambda: bind(s, ctx))
        check(
            "C12",
            f"binding: an unrelated integrity error with no winner row propagates ({got})",
            got is not None and got.startswith("IntegrityError"),
        )
        row = bind(s, ctx)
        s.fail_with = "some other integrity problem"
        got = code_of(lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row)))
        check(
            "C13",
            f"append: an unrelated integrity error with no winner row propagates ({got})",
            got is not None and got.startswith("IntegrityError"),
        )
    # append: new, replay, race
    with world() as (s, ctx, state):
        row = bind(s, ctx)
        entry1, new1 = store.append_cost_entry(s, ctx, row, **entry_kwargs(row))
        check(
            "C14",
            "a new reconciliation is appended with the binding's own ids",
            new1 is True
            and entry1.lease_id == LEASE
            and entry1.organization_id == ORG1
            and entry1.project_id == PROJECT
            and entry1.job_id == "job-1"
            and entry1.provider == "local_nvidia"
            and entry1.gpu_count == 1
            and entry1.status == "PENDING"
            and entry1.accrued_cost == D("1.5")
            and entry1.settled_cost is None
            and entry1.outstanding == D("1.5")
            and list(entry1.pending_reasons) == ["invoice_missing"]
            and entry1.basis == "lifetime_and_meter"
            and entry1.instance_seconds == 2700
            and entry1.cancelled is False
            and entry1.rate_profile_id == PROFILE
            and entry1.components == {"lifetime": "1.5000", "meter": None}
            and entry1.currency == "USD"
            and entry1.record_key == "ab" * 32,
        )
        saves = s.savepoints
        entry2, new2 = store.append_cost_entry(s, ctx, row, **entry_kwargs(row))
        check(
            "C15",
            "the same reconciliation again appends nothing and attempts no write",
            new2 is False
            and entry2.seq == entry1.seq
            and s.savepoints == saves
            and s.execute(text("SELECT count(*) FROM compute_cost_ledger")).scalar() == 1,
        )
        entry3, new3 = store.append_cost_entry(
            s,
            ctx,
            row,
            **entry_kwargs(row, key="cd" * 32, accrued_cost=D("2.0"), outstanding=D("2.0")),
        )
        check(
            "C16",
            "a changed reconciliation is a new row; the lease's cost is its latest row",
            new3 is True
            and entry3.seq > entry1.seq
            and [e.seq for e in store.read_cost_entries(s, ctx, LEASE)] == [entry1.seq, entry3.seq],
        )
        check(
            "C17",
            "another organization's context reads no entry; an unknown lease reads none",
            store.read_cost_entries(s, TenantContext(organization_id=ORG2), LEASE) == []
            and store.read_cost_entries(s, ctx, uuid.uuid4()) == [],
        )
        check(
            "C18",
            "an invalid status or record key is invalid_request and writes nothing",
            code_of(
                lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row, status="DONE"))
            )
            == "invalid_request"
            and code_of(
                lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row, key="xyz"))
            )
            == "invalid_request"
            and code_of(
                lambda: store.append_cost_entry(s, ctx, row, **entry_kwargs(row, key="AB" * 32))
            )
            == "invalid_request"
            and s.execute(text("SELECT count(*) FROM compute_cost_ledger")).scalar() == 2,
        )
        check(
            "C19",
            "a non-uuid lease id is invalid_request for the entry reader",
            code_of(lambda: store.read_cost_entries(s, ctx, "x")) == "invalid_request",
        )
        check(
            "C20",
            "a settled shape is stored as given",
            store.append_cost_entry(
                s,
                ctx,
                row,
                **entry_kwargs(
                    row,
                    key="ef" * 32,
                    status="SETTLED",
                    settled_cost=D("2.0"),
                    outstanding=D("0"),
                    pending_reasons=(),
                ),
            )[0].settled_cost
            == D("2.0"),
        )
    with world() as (s, ctx, state):
        row = bind(s, ctx)

        def rival_entry(session):
            session.add(
                store.ComputeCostLedgerEntry(
                    organization_id=ORG1,
                    lease_id=LEASE,
                    project_id=PROJECT,
                    job_id="job-1",
                    provider="local_nvidia",
                    gpu_count=1,
                    record_key="ab" * 32,
                    status="PENDING",
                    currency="USD",
                    accrued_cost=D("1.5"),
                    settled_cost=None,
                    outstanding=D("1.5"),
                    pending_reasons=["invoice_missing"],
                    basis="rival",
                    instance_seconds=1,
                    cancelled=False,
                    rate_profile_id=PROFILE,
                    components={},
                )
            )
            session.flush()

        s.rivals.append(rival_entry)
        won, appended = store.append_cost_entry(s, ctx, row, **entry_kwargs(row))
        check(
            "C21",
            "the same reconciliation committed concurrently is the same row, never counted twice",
            appended is False
            and won.basis == "rival"
            and s.execute(text("SELECT count(*) FROM compute_cost_ledger")).scalar() == 1,
        )
    key_a = store.record_key_for(LEASE, {"x": 1})
    check(
        "C22",
        "the record key is a stable sha256 of the lease and the identity, and moves with either",
        key_a == store.record_key_for(LEASE, {"x": 1})
        and re.fullmatch(r"[0-9a-f]{64}", key_a) is not None
        and key_a != store.record_key_for(LEASE, {"x": 2})
        and key_a != store.record_key_for(uuid.uuid4(), {"x": 1}),
    )
    check(
        "C23",
        "the declared providers, statuses and codes are exactly the contract's",
        store.PROVIDERS == ("local_nvidia", "byoc_kubernetes")
        and store.STATUSES == ("SETTLED", "PENDING")
        and "cost_ledger_lease_settled" in store.ERROR_CODES,
    )
    try:
        store.CostLedgerError("nope")
        unknown = False
    except ValueError:
        unknown = True
    check("C24", "an unknown store error code is refused at construction", unknown)


# --- D: the worker binding ----------------------------------------------------------------------
def part_d_binding() -> None:
    org, lease_id = ORG1, LEASE
    state: dict[str, Any] = {
        "lease": SimpleNamespace(acquired_at=T0, released_at=T0 + timedelta(hours=1)),
        "record": SimpleNamespace(state="CLEARED", pending_charges_open=False),
        "binding": None,
        "profile": SimpleNamespace(
            id=PROFILE,
            profile_type="local_hardware",
            rate_unit="per_gpu_hour",
            rate_amount=D("2.00"),
            currency="USD",
            source="worksheet",
            rate_recorded_at=T0 - timedelta(days=1),
            verified_at=None,
            expires_at=None,
        ),
    }

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        yield "session"

    saved = (
        binding.tenant_scoped_session_for,
        binding.get_device_lease,
        binding.get_job_lease,
        binding.read_record,
        binding.get_cost_profile,
        binding.get_cost_binding,
        binding.read_cost_entries,
    )
    state["entries"] = []
    binding.read_cost_entries = lambda session, context, lease: state["entries"]
    binding.tenant_scoped_session_for = scoped
    binding.get_device_lease = binding.get_job_lease = lambda session, context, lease: state[
        "lease"
    ]
    binding.read_record = lambda session, context, key: state["record"]
    binding.get_cost_profile = lambda session, context, profile: state["profile"]
    binding.get_cost_binding = lambda session, context, lease: state["binding"]

    def load(**over: Any) -> Any:
        values = {
            "provider": "local_nvidia",
            "job_id": "job-1",
            "lease_id": lease_id,
            "cost_profile_id": PROFILE,
            "project_id": PROJECT,
            "gpu_count": None,
        }
        values.update(over)
        return binding.load_cost_inputs("f", org, **values)

    def refusal(**over: Any) -> str:
        try:
            load(**over)
        except ValueError as exc:
            return str(exc)
        return ""

    try:
        unbound = load()
        check(
            "D1",
            "an unbound lease uses the caller's profile and one GPU, and says it is not bound",
            unbound.bound is False
            and unbound.cost_profile_id == PROFILE
            and unbound.gpu_count == 1,
        )
        check(
            "D2", "an unbound lease takes the caller's GPU count", load(gpu_count=4).gpu_count == 4
        )
        check(
            "D3",
            "an unbound lease with no profile is refused cost_profile_required",
            "cost_profile_required" in refusal(cost_profile_id=None),
        )
        state["binding"] = SimpleNamespace(
            cost_profile_id=PROFILE,
            gpu_count=3,
            project_id=PROJECT,
            job_id="job-1",
            provider="local_nvidia",
        )
        bound = load(cost_profile_id=None)
        check(
            "D4",
            "a bound lease supplies its own profile and GPU count when the caller names none",
            bound.bound is True and bound.cost_profile_id == PROFILE and bound.gpu_count == 3,
        )
        check(
            "D5",
            "a bound lease accepts the same profile and GPU count",
            load(gpu_count=3).gpu_count == 3,
        )
        for tag, over in (
            ("another profile", {"cost_profile_id": OTHER_PROFILE}),
            ("another GPU count", {"gpu_count": 2}),
            ("another project", {"project_id": uuid.uuid4()}),
            ("another job", {"job_id": "job-9"}),
            ("another provider", {"provider": "byoc_kubernetes"}),
        ):
            check(
                "D6",
                f"{tag} is refused cost_binding_mismatch",
                refusal(**over) == "cost ledger refused: cost_binding_mismatch",
            )
        state["binding"].provider = "byoc_kubernetes"
        check(
            "D6b",
            "a bound provider is compared exactly",
            refusal(provider="BYOC_KUBERNETES") == "provider is not a shipped compute provider"
            and refusal(provider="byoc_kubernetes ") != "",
        )
        state["binding"].provider = "local_nvidia"
        state["binding"].job_id = "JOB-1"
        check(
            "D6d",
            "a stored upper-case job id is not the caller's lower-case one",
            refusal(job_id="JOB-1") == ""
            and refusal(job_id="job-1") == "cost ledger refused: cost_binding_mismatch",
        )
        state["binding"].job_id = "job-1"
        check(
            "D6c",
            "a bound job id is compared exactly (no case folding)",
            refusal(job_id="JOB-1") == "cost ledger refused: cost_binding_mismatch",
        )
        check(
            "D6e",
            "no ledger row means no floor",
            load().recorded_accrual is None and load().recorded_currency is None,
        )
        state["entries"] = [
            SimpleNamespace(accrued_cost=D("4.0000"), currency="USD"),
            SimpleNamespace(accrued_cost=D("10.0000"), currency="USD"),
        ]
        got_floor = load()
        check(
            "D6f",
            "the floor is the LATEST ledger row's accrual and currency",
            got_floor.recorded_accrual == D("10.0000") and got_floor.recorded_currency == "USD",
        )
        state["entries"] = []
        check(
            "D7",
            "a caller that does not name the project is not refused for it",
            load(project_id=None).bound is True,
        )
    finally:
        (
            binding.tenant_scoped_session_for,
            binding.get_device_lease,
            binding.get_job_lease,
            binding.read_record,
            binding.get_cost_profile,
            binding.get_cost_binding,
            binding.read_cost_entries,
        ) = saved

    # the record key moves with every fact it covers
    def key_for(**over: Any) -> str:
        request = req(**over)
        result = ac.reconcile_actual_cost(request)
        return store.record_key_for(LEASE, binding._identity(request, result))

    base = key_for()
    check("D8", "the same facts give the same key", base == key_for())
    meter = ac.ProviderMeter(D("1"), "USD", T0 + timedelta(hours=2))
    inv = ac.ProviderInvoice("inv-1", D("2"), "USD", False)
    for tag, over in (
        ("a meter reading", {"meter": meter}),
        ("an invoice", {"invoice": inv}),
        (
            "a different invoice amount",
            {"invoice": ac.ProviderInvoice("inv-1", D("3"), "USD", False)},
        ),
        ("a different invoice id", {"invoice": ac.ProviderInvoice("inv-2", D("2"), "USD", False)}),
        ("the final flag", {"invoice": ac.ProviderInvoice("inv-1", D("2"), "USD", True)}),
        ("a committed minimum", {"committed_minimum": ac.CommittedMinimum(D("9"), "USD")}),
        ("the pending-charge flag", {"pending_charges_open": True}),
        ("the termination state", {"lifetime": life(1, verified=False)}),
        ("the end of life", {"lifetime": life(2)}),
        (
            "the start of life",
            {
                "lifetime": ac.InstanceLifetime(
                    T0 - timedelta(hours=1), T0 + timedelta(hours=1), True
                )
            },
        ),
        ("the GPU count", {"gpu_count": 2}),
        ("cancellation", {"cancelled": True}),
    ):
        check("D9", f"the key moves with {tag}", key_for(**over) != base)
    later = ac.ProviderMeter(D("1"), "USD", T0 + timedelta(hours=3))
    check(
        "D9b",
        "the same amount read at another time is another meter record, so another key",
        key_for(meter=meter) != key_for(meter=later),
    )
    check(
        "D9c",
        "the same amount under another invoice id is another record, so another key",
        key_for(invoice=inv) != key_for(invoice=ac.ProviderInvoice("inv-7", D("2"), "USD", False)),
    )
    first = key_for(meter=meter, invoice=inv)
    check(
        "D10",
        "the key is independent of the call time for a lease whose result did not change",
        first == key_for(meter=meter, invoice=inv, as_of=T0 + timedelta(hours=9)),
    )
    check(
        "D11",
        "the key moves with the accrual of a lease still running",
        key_for(lifetime=life(None)) != key_for(lifetime=life(None), as_of=T0 + timedelta(hours=9)),
    )

    # record_actual_cost: bind + append in one unit; refuses what the store refuses
    calls: list[Any] = []
    saved_store = (
        binding.tenant_scoped_session_for,
        binding.bind_cost_profile,
        binding.append_cost_entry,
    )

    def fake_bind(session: Any, context: Any, **kw: Any) -> Any:
        calls.append(("bind", kw))
        return SimpleNamespace(**kw)

    def fake_append(session: Any, context: Any, bound: Any, **kw: Any) -> Any:
        calls.append(("append", kw))
        return SimpleNamespace(seq=7), True

    binding.tenant_scoped_session_for = scoped
    binding.bind_cost_profile, binding.append_cost_entry = fake_bind, fake_append
    try:
        request = req(meter=meter, gpu_count=2)
        result = ac.reconcile_actual_cost(request)
        stored = binding.StoredCostInputs(
            life(1), rate(), False, cost_profile_id=PROFILE, gpu_count=2, bound=False
        )
        recorded = binding.record_actual_cost(
            "f",
            ORG1,
            lease_id=LEASE,
            project_id=PROJECT,
            stored=stored,
            request=request,
            result=result,
        )
        bind_call = next(kw for name, kw in calls if name == "bind")
        append_call = next(kw for name, kw in calls if name == "append")
        check(
            "D12",
            "record binds the stored profile / GPU count / job / project, then appends the result",
            recorded.seq == 7
            and recorded.appended is True
            and bind_call["cost_profile_id"] == PROFILE
            and bind_call["gpu_count"] == 2
            and bind_call["job_id"] == "job-1"
            and bind_call["project_id"] == PROJECT
            and bind_call["provider"] == "local_nvidia"
            and bind_call["lease_id"] == LEASE
            and append_call["status"] == result.status
            and append_call["accrued_cost"] == result.accrued_cost
            and append_call["settled_cost"] == result.settled_cost
            and append_call["outstanding"] == result.outstanding
            and append_call["pending_reasons"] == result.pending_reasons
            and append_call["basis"] == result.basis
            and append_call["instance_seconds"] == result.instance_seconds
            and append_call["cancelled"] == result.cancelled
            and append_call["currency"] == result.currency
            and append_call["components"] == result.components
            and append_call["rate_profile_id"] == uuid.UUID(result.rate_profile_id)
            and re.fullmatch(r"[0-9a-f]{64}", append_call["record_key"]) is not None
            and recorded.record_key == append_call["record_key"],
        )
        check(
            "D13",
            "a cost with no rate profile (never started) records no rate id",
            (
                calls.clear()
                or binding.record_actual_cost(
                    "f",
                    ORG1,
                    lease_id=LEASE,
                    project_id=PROJECT,
                    stored=stored,
                    request=req(lifetime=life(never=True)),
                    result=ac.reconcile_actual_cost(req(lifetime=life(never=True))),
                )
                and calls[-1][1]["rate_profile_id"] is None
            ),
        )
        try:
            binding.record_actual_cost(
                "f",
                ORG1,
                lease_id=LEASE,
                project_id=PROJECT,
                stored=binding.StoredCostInputs(life(1), rate(), False),
                request=request,
                result=result,
            )
            missing = ""
        except ValueError as exc:
            missing = str(exc)
        check(
            "D14", "record without a cost profile is refused", "cost profile is required" in missing
        )

        def refusing(session: Any, context: Any, **kw: Any) -> Any:
            raise store.CostLedgerError("cost_binding_mismatch")

        binding.bind_cost_profile = refusing
        try:
            binding.record_actual_cost(
                "f",
                ORG1,
                lease_id=LEASE,
                project_id=PROJECT,
                stored=stored,
                request=request,
                result=result,
            )
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(
            "D15",
            "a store refusal reaches the entry as a ValueError carrying its code",
            refused == "cost ledger refused: cost_binding_mismatch",
        )
    finally:
        (
            binding.tenant_scoped_session_for,
            binding.bind_cost_profile,
            binding.append_cost_entry,
        ) = saved_store

    # the reader port: store refusals keep their codes, nothing is written
    check(
        "D16b",
        "a refusal is matched exactly (no case folding)",
        binding._store_code("LEASE_NOT_FOUND") == "cost_store_unavailable"
        and binding._store_code("COST_BINDING_MISMATCH") == "cost_store_unavailable",
    )
    for message, code in (
        ("lease refused: lease_not_found", "lease_not_found"),
        ("cost ledger refused: cost_binding_mismatch", "cost_binding_mismatch"),
        ("cost_profile_required: a cost profile id is needed", "cost_profile_required"),
        ("something else", "cost_store_unavailable"),
    ):
        check("D16", f"{message!r} maps to {code}", binding._store_code(message) == code)
    saved_get_binding = binding.get_cost_binding

    def raising(session: Any, context: Any, lease: Any) -> Any:
        raise store.CostLedgerError("invalid_request")

    binding.get_cost_binding = raising
    binding.tenant_scoped_session_for = scoped
    binding.get_device_lease = lambda session, context, lease: state["lease"]
    try:
        binding.load_cost_inputs(
            "f",
            ORG1,
            provider="local_nvidia",
            job_id="job-1",
            lease_id=LEASE,
            cost_profile_id=PROFILE,
        )
        raised_msg = ""
    except ValueError as exc:
        raised_msg = str(exc)
    finally:
        binding.get_cost_binding = saved_get_binding
        binding.tenant_scoped_session_for = saved[0]
        binding.get_device_lease = saved[1]
    saved_entries = binding.read_cost_entries
    binding.read_cost_entries = lambda session, context, lease: (_ for _ in ()).throw(
        store.CostLedgerError("invalid_request")
    )
    binding.tenant_scoped_session_for = scoped
    binding.get_device_lease = lambda session, context, lease: state["lease"]
    binding.get_cost_binding = lambda session, context, lease: None
    binding.read_record = lambda session, context, key: state["record"]
    binding.get_cost_profile = lambda session, context, profile: state["profile"]
    try:
        binding.load_cost_inputs(
            "f",
            ORG1,
            provider="local_nvidia",
            job_id="job-1",
            lease_id=LEASE,
            cost_profile_id=PROFILE,
        )
        entries_msg = ""
    except ValueError as exc:
        entries_msg = str(exc)
    finally:
        binding.read_cost_entries = saved_entries
        (
            binding.tenant_scoped_session_for,
            binding.get_device_lease,
            binding.get_job_lease,
            binding.read_record,
            binding.get_cost_profile,
            binding.get_cost_binding,
        ) = saved[:6]
    check(
        "D15c",
        "a store refusal while reading the ledger floor is a ValueError carrying its code",
        entries_msg == "cost ledger refused: invalid_request",
    )
    check(
        "D15b",
        "a store refusal while reading the binding is a ValueError carrying its code",
        raised_msg == "cost ledger refused: invalid_request",
    )
    saved_load = binding.load_cost_inputs
    try:
        stored_ok = binding.StoredCostInputs(
            life(1),
            rate(),
            False,
            cost_profile_id=PROFILE,
            gpu_count=2,
            bound=True,
            recorded_accrual=D("50.0000"),
            recorded_currency="USD",
        )
        seen: list[Any] = []

        def load_ok(factory: Any, organization_id: Any, **kw: Any) -> Any:
            seen.append((organization_id, kw))
            return stored_ok

        binding.load_cost_inputs = load_ok
        reader = binding.SqlCostReader(
            lambda org, **kw: binding.load_cost_inputs("f", org, **kw), ORG1
        )
        query = ac.CostQuery(
            lease_id=str(LEASE),
            project_id=str(PROJECT),
            job_id="job-1",
            cost_profile_id=str(PROFILE),
            gpu_count=2,
            cancelled=True,
            meter=meter,
        )
        got = reader.read("local_nvidia", query)
        check(
            "D17",
            "the reader reconciles the stored lifetime at the bound GPU count with the declared facts",
            isinstance(got, ac.ActualCost)
            and got.gpu_count == 2
            and got.cancelled is True
            and got.components["meter"] == "1"
            and got.accrued_cost == D("50.0000")
            and seen[0][0] == ORG1
            and seen[0][1]["lease_id"] == LEASE
            and seen[0][1]["project_id"] == PROJECT
            and seen[0][1]["cost_profile_id"] == PROFILE
            and seen[0][1]["gpu_count"] == 2
            and seen[0][1]["job_id"] == "job-1"
            and seen[0][1]["provider"] == "local_nvidia",
        )
        byoc_got = reader.read("byoc_kubernetes", query)
        check(
            "D18",
            "a BYOC lease needs an invoice (PENDING invoice_missing), a local one does not",
            "invoice_missing" in byoc_got.pending_reasons and got.status == "SETTLED",
        )
        check(
            "D19",
            "a malformed id is BLOCKED invalid_request and reads nothing",
            blocked(
                reader.read("local_nvidia", ac.CostQuery("x", str(PROJECT), "job-1")),
                "invalid_request",
            )
            and blocked(
                reader.read("local_nvidia", ac.CostQuery(str(LEASE), "x", "job-1")),
                "invalid_request",
            )
            and blocked(
                reader.read(
                    "local_nvidia",
                    ac.CostQuery(str(LEASE), str(PROJECT), "job-1", cost_profile_id="x"),
                ),
                "invalid_request",
            )
            and len(seen) == 2,
        )
        try:
            reader.read("aws", query)
            unknown = ""
        except ac.CostReaderRefused as exc:
            unknown = exc.code
        check("D20", "an unknown provider is refused", unknown == "cost_store_unavailable")

        def load_refused(factory: Any, organization_id: Any, **kw: Any) -> Any:
            raise ValueError("lease refused: lease_not_found")

        binding.load_cost_inputs = load_refused
        try:
            reader.read("local_nvidia", query)
            refused = ""
        except ac.CostReaderRefused as exc:
            refused = exc.code
        check("D21", "a missing lease is a refusal with its code", refused == "lease_not_found")
    finally:
        binding.load_cost_inputs = saved_load


# --- E: the compute-cost entry ------------------------------------------------------------------
ENV = {"SOVRA_DATABASE_URL": "postgresql+psycopg://unused:unused@localhost:1/unused"}


def part_e2_live_wiring() -> None:
    """Law 7: `get_cost` is reachable on the live path. Both providers are built by the real
    entry points WITH the cost reader, and `compute-cost` calls the provider's `get_cost`."""
    built: dict[str, dict[str, Any]] = {}

    class LocalSpy(lp.LocalNvidiaProvider):
        def __init__(self, **kw: Any) -> None:
            built.setdefault("local", kw)
            raise ValueError("captured: the operation is not run")

    class ByocSpy(bk.BYOCKubernetesProvider):
        def __init__(self, **kw: Any) -> None:
            built.setdefault("byoc", kw)
            raise ValueError("captured: the operation is not run")

    saved = (entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider, entry.COST_READER)
    seen_orgs: list[Any] = []
    sentinel = SimpleNamespace(read=lambda provider, query: None)

    def reader_for(environ: Any, organization_id: Any) -> Any:
        seen_orgs.append(organization_id)
        return sentinel

    entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider = LocalSpy, ByocSpy
    entry.COST_READER = reader_for
    try:
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            entry.main(
                [
                    "device-lease",
                    "status",
                    "--organization-id",
                    str(ORG1),
                    "--lease-id",
                    str(LEASE),
                ],
                env=ENV,
                host=None,
                lease_store=SimpleNamespace(),
            )
            entry.main(
                [
                    "byoc-kubernetes",
                    "status",
                    "--context",
                    "ctx",
                    "--namespace",
                    "sovra-jobs",
                    "--organization-id",
                    str(ORG1),
                    "--project-id",
                    str(PROJECT),
                    "--lease-id",
                    str(LEASE),
                ],
                env=ENV,
                host=None,
            )
        check(
            "W1",
            "device-lease (the provision/status/terminate entry) builds the local provider with the cost reader",
            built.get("local", {}).get("cost_reader") is sentinel,
        )
        check(
            "W2",
            "byoc-kubernetes (submit/status/terminate entry) builds the BYOC provider with the cost reader",
            built.get("byoc", {}).get("cost_reader") is sentinel,
        )
        check(
            "W3",
            "the reader is the one of the organization the command names",
            seen_orgs == [ORG1, ORG1],
        )
    finally:
        entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider, entry.COST_READER = saved
    # the reader the entry builds by default: a SqlCostReader on the lease store's configuration
    check(
        "W4",
        "with no database configured there is no cost store: get_cost is BLOCKED, not guessed",
        entry._sql_cost_reader({}, ORG1) is None,
    )
    reader = entry._sql_cost_reader(ENV, ORG1)
    check(
        "W5",
        "with SOVRA_DATABASE_URL set the default reader is the SqlCostReader (built lazily, no connection)",
        isinstance(reader, binding.SqlCostReader),
    )
    # compute-cost: the provider's own get_cost answers, from the reader
    gets: list[str] = []

    class LocalCount(lp.LocalNvidiaProvider):
        async def get_cost(self, query: Any) -> Any:
            gets.append("local_nvidia")
            return await super().get_cost(query)

    class ByocCount(bk.BYOCKubernetesProvider):
        async def get_cost(self, query: Any) -> Any:
            gets.append("byoc_kubernetes")
            return await super().get_cost(query)

    entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider = LocalCount, ByocCount
    saved_loader = entry._cost_inputs_loader
    asked: list[Any] = []
    entry._cost_inputs_loader = lambda environ: (
        lambda org, **ids: asked.append(ids) or binding.StoredCostInputs(life(1), rate(), False)
    )
    try:
        for provider, extra in (
            ("local_nvidia", []),
            ("byoc_kubernetes", ["--context", "ctx", "--namespace", "sovra-jobs"]),
        ):
            for with_reader in (True, False):
                out = io.StringIO()
                calls_before = len(gets)
                entry.COST_READER = entry._sql_cost_reader if with_reader else (lambda e, o: None)
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = entry.main(
                        [
                            "compute-cost",
                            "--provider",
                            provider,
                            "--organization-id",
                            str(ORG1),
                            "--project-id",
                            str(PROJECT),
                            "--job-id",
                            "job-1",
                            "--lease-id",
                            str(LEASE),
                            "--cost-profile-id",
                            str(PROFILE),
                            *extra,
                        ],
                        env=ENV,
                        host=None,
                    )
                body = json.loads(out.getvalue())
                check(
                    f"W6b-{provider}",
                    f"{provider}: compute-cost read mode CALLS the provider's get_cost (Law 7)",
                    gets[calls_before:] == [provider],
                )
                if with_reader:
                    check(
                        f"W6-{provider}",
                        f"{provider}: compute-cost answers from the provider's get_cost over the stored facts",
                        code in (0,)
                        and body["kind"] == "actual"
                        and body["status"] in ("SETTLED", "PENDING"),
                    )
                else:
                    check(
                        f"W7-{provider}",
                        f"{provider}: a provider built WITHOUT the reader is BLOCKED cost_store_not_configured",
                        code == 3 and body["code"] == "cost_store_not_configured",
                    )
    finally:
        entry._cost_inputs_loader = saved_loader
        entry.COST_READER = saved[2]
    check("W8", "the stored facts were asked for once per answered read", len(asked) == 2)


def part_e3_provider_construction() -> None:
    """How `compute-cost` builds each provider: no machine probe, the host and events passed
    through, the namespace and context required for a BYOC cost, no reader means BLOCKED."""
    built: list[tuple[str, dict[str, Any]]] = []

    class LocalSpy(lp.LocalNvidiaProvider):
        def __init__(self, **kw: Any) -> None:
            built.append(("local", kw))
            super().__init__(**kw)

    class ByocSpy(bk.BYOCKubernetesProvider):
        def __init__(self, **kw: Any) -> None:
            built.append(("byoc", kw))
            super().__init__(**kw)

    saved = (entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider, entry.COST_READER)
    saved_loader, saved_recorder = entry._cost_inputs_loader, entry._cost_recorder
    entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider = LocalSpy, ByocSpy
    entry._cost_inputs_loader = lambda environ: (
        lambda org, **ids: binding.StoredCostInputs(life(1), rate(), False)
    )
    host = object()
    recorded: list[Any] = []
    entry._cost_recorder = lambda environ: lambda org, **kw: recorded.append(kw)

    def run(provider: str, *extra: str, record: bool = False) -> tuple[int, Any, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "compute-cost",
            "--provider",
            provider,
            "--organization-id",
            str(ORG1),
            "--project-id",
            str(PROJECT),
            "--job-id",
            "job-1",
            "--lease-id",
            str(LEASE),
            "--cost-profile-id",
            str(PROFILE),
            *extra,
            *(["--record"] if record else []),
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entry.main(argv, env=ENV, host=host)
        text_out = out.getvalue()
        return code, json.loads(text_out) if text_out.strip() else None, err.getvalue()

    try:
        code, body, _ = run("local_nvidia")
        kw = built[-1][1]
        check(
            "P1",
            "the local provider is built like the heartbeat command's: no object store, no "
            "development host, the host passed through, the cost reader",
            built[-1][0] == "local"
            and kw["host"] is host
            and kw["allow_development_host"] is False
            and kw["object_store"] is None
            and kw["min_free_storage_bytes"] == 1
            and isinstance(kw["cost_reader"], binding.SqlCostReader),
        )
        code, body, _ = run("byoc_kubernetes", "--context", "ctx", "--namespace", "ns-1")
        kw = built[-1][1]
        check(
            "P2",
            "the BYOC provider is bound to the organization, project, namespace and the cost "
            "reader, with the telemetry events",
            built[-1][0] == "byoc"
            and kw["organization_id"] == str(ORG1)
            and kw["project_id"] == str(PROJECT)
            and kw["namespace"] == "ns-1"
            and kw["events"] is entry._event_to_stderr
            and isinstance(kw["cost_reader"], binding.SqlCostReader),
        )
        before = len(built)
        for tag, extra in (
            ("no namespace", ["--context", "ctx"]),
            ("no context", ["--namespace", "ns-1"]),
            ("neither", []),
        ):
            code, body, err = run("byoc_kubernetes", *extra)
            check(
                "P3",
                f"a BYOC cost with {tag} is a usage error and builds no provider",
                code == 2
                and body is None
                and "--namespace and --context" in err
                and len(built) == before,
            )

        class Faulty:
            def prepare(self, provider: str, query: Any) -> Any:
                raise RuntimeError("password=hunter2")

        entry.COST_READER = lambda environ, org: Faulty()
        code, body, _ = run("local_nvidia", record=True)
        check(
            "P5",
            "--record with a failing store is BLOCKED cost_store_unavailable (content-free), not a "
            "traceback, and records nothing",
            code == 3
            and body["code"] == "cost_store_unavailable"
            and "hunter2" not in json.dumps(body)
            and "RuntimeError" in body["detail"]
            and recorded == [],
        )
        entry.COST_READER = lambda environ, org: None
        code, body, _ = run("local_nvidia", record=True)
        check(
            "P4",
            "--record with no cost store is BLOCKED cost_store_not_configured and records nothing",
            code == 3 and body["code"] == "cost_store_not_configured" and recorded == [],
        )
    finally:
        entry.LocalNvidiaProvider, entry.BYOCKubernetesProvider, entry.COST_READER = saved
        entry._cost_inputs_loader, entry._cost_recorder = saved_loader, saved_recorder


def part_e_entry() -> None:
    saved = (entry._cost_inputs_loader, entry._cost_recorder)
    recorded: list[Any] = []
    loads: list[Any] = []
    state = {"stored": binding.StoredCostInputs(life(1), rate(), False, PROFILE, 1, False)}

    def loader(environ: Any) -> Any:
        def load(organization_id: Any, **ids: Any) -> Any:
            loads.append(ids)
            return state["stored"]

        return load

    def make_recorder(raises: BaseException | None = None) -> Any:
        def recorder(environ: Any) -> Any:
            def record(organization_id: Any, **kw: Any) -> Any:
                recorded.append((organization_id, kw))
                if raises is not None:
                    raise raises
                return SimpleNamespace(seq=11, appended=True)

            return record

        return recorder

    entry._cost_inputs_loader = loader

    def run(
        *extra: str, recorder: Any = None, provider: str = "local_nvidia"
    ) -> tuple[int, Any, str]:
        entry._cost_recorder = recorder or make_recorder()
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "compute-cost",
            "--provider",
            provider,
            "--organization-id",
            str(ORG1),
            "--project-id",
            str(PROJECT),
            "--job-id",
            "job-1",
            "--lease-id",
            str(LEASE),
            "--context",
            "ctx",
            "--namespace",
            "sovra-jobs",
            *extra,
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entry.main(argv, env=ENV, host=None)
        text_out = out.getvalue()
        return code, json.loads(text_out) if text_out.strip() else None, err.getvalue()

    try:
        code, body, _ = run()
        check(
            "E1",
            "without --record the cost is read and nothing is recorded",
            code == 0 and body["status"] == "SETTLED" and "recorded" not in body and recorded == [],
        )
        check(
            "E2",
            "the profile and GPU count the caller leaves out reach the loader as None (the lease's own)",
            loads[-1]["cost_profile_id"] is None
            and loads[-1]["gpu_count"] is None
            and loads[-1]["project_id"] == PROJECT,
        )
        code, body, _ = run("--cost-profile-id", str(PROFILE), "--gpu-count", "3")
        check(
            "E3",
            "named ids reach the loader canonical",
            loads[-1]["cost_profile_id"] == PROFILE and loads[-1]["gpu_count"] == 3,
        )
        code, body, err = run("--record")
        check(
            "E4",
            f"--record appends the reconciled cost and shows what was written ({body} {err})",
            code == 0
            and body["recorded"] == {"seq": 11, "appended": True}
            and len(recorded) == 1
            and recorded[0][0] == ORG1
            and recorded[0][1]["lease_id"] == LEASE
            and recorded[0][1]["project_id"] == PROJECT
            and recorded[0][1]["stored"] is state["stored"]
            and recorded[0][1]["request"].job_id == "job-1"
            and recorded[0][1]["result"].status == "SETTLED",
        )
        state["stored"] = binding.StoredCostInputs(life(1), None, False, PROFILE, 1, False)
        recorded.clear()
        code, body, _ = run("--record")
        check(
            "E5",
            "a BLOCKED cost is printed with its code, exits 3 and writes nothing",
            code == 3
            and body["status"] == "BLOCKED"
            and body["code"] == "rate_profile_unavailable"
            and recorded == [],
        )
        state["stored"] = binding.StoredCostInputs(life(1), rate(), False, PROFILE, 1, False)
        code, body, err = run(
            "--record",
            recorder=make_recorder(ValueError("cost ledger refused: cost_binding_mismatch")),
        )
        check(
            "E6",
            "a store refusal is a usage error (exit 2) naming its code, not a cost",
            code == 2 and body is None and "cost_binding_mismatch" in err,
        )
        code, body, err = run("--cost-profile-id", "not-a-uuid")
        check("E7", "a malformed profile id is a usage error", code == 2 and body is None)
        code, body, _ = run("--record", provider="byoc_kubernetes")
        check(
            "E8",
            "a BYOC cost without an invoice is PENDING and still recorded (never as settled)",
            code == 0 and body["status"] == "PENDING" and body["recorded"]["appended"] is True,
        )
    finally:
        entry._cost_inputs_loader, entry._cost_recorder = saved
    parsed = entry._parser().parse_args(
        [
            "compute-cost",
            "--provider",
            "local_nvidia",
            "--organization-id",
            "o",
            "--project-id",
            "p",
            "--job-id",
            "j",
            "--lease-id",
            "l",
        ]
    )
    check(
        "E9",
        "the profile and GPU count are optional (the lease's binding supplies them) and recording is opt-in",
        parsed.cost_profile_id is None and parsed.gpu_count is None and parsed.record is False,
    )
    # the real recorder forwards to record_actual_cost
    saved_record = binding.record_actual_cost
    calls: list[Any] = []
    binding.record_actual_cost = lambda factory, org, **kw: calls.append((factory, org, kw)) or "ok"
    try:
        recorder = entry._cost_recorder({"SOVRA_DATABASE_URL": "sqlite://"})
        out = recorder(ORG1, lease_id=LEASE)
        check(
            "E10",
            "the real recorder forwards the organization and arguments to record_actual_cost",
            out == "ok" and calls[0][1] == ORG1 and calls[0][2] == {"lease_id": LEASE},
        )
    finally:
        binding.record_actual_cost = saved_record


# --- F: migration 0059, as alembic renders it offline --------------------------------------------
def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={
            **__import__("os").environ,
            "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z",
        },
    )
    check("F0", f"alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


def part_f_migration() -> None:
    up = alembic_sql("upgrade", "0058_lease_fencing_and_trainers:0059_compute_cost_ledger")
    down = alembic_sql("downgrade", "0059_compute_cost_ledger:0058_lease_fencing_and_trainers")
    for table in ("compute_cost_bindings", "compute_cost_ledger"):
        check(
            "F1",
            f"{table}: ENABLE and FORCE row-level security",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in up
            and f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in up,
        )
        policy = re.search(
            rf"CREATE POLICY tenant_isolation ON {table} FOR ALL USING \(([^;]*)\)", up
        )
        check(
            "F2",
            f"{table}: a tenant policy on USING and WITH CHECK, never allow-all",
            policy is not None
            and "app.current_organization_id" in policy.group(1)
            and "WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid)"
            in up
            and "USING (true)" not in up.lower(),
        )
        check(
            "F3",
            f"{table}: the application role is granted SELECT and INSERT only",
            f'GRANT SELECT, INSERT ON {table} TO "sovra_app"' in up
            and not re.search(rf"GRANT[^;]*(UPDATE|DELETE|TRUNCATE|ALL)[^;]*ON {table}", up),
        )
        guard = f"{table}_guard"
        check(
            "F4",
            f"{table}: a BEFORE INSERT OR UPDATE OR DELETE guard trigger",
            f"CREATE TRIGGER {guard} BEFORE INSERT OR UPDATE OR DELETE ON {table}" in up,
        )
        check(
            "F5",
            f"{table}: the downgrade drops policy, grant, trigger, function and table",
            f"DROP POLICY IF EXISTS tenant_isolation ON {table}" in down
            and f'REVOKE ALL ON {table} FROM "sovra_app"' in down
            and f"DROP TRIGGER IF EXISTS {guard} ON {table}" in down
            and f"DROP FUNCTION IF EXISTS {guard}()" in down
            and f"DROP TABLE {table}" in down,
        )
    for code in (
        "cost_binding_immutable",
        "cost_binding_lease_not_found",
        "cost_ledger_immutable",
        "cost_ledger_lease_not_found",
        "cost_ledger_binding_mismatch",
        "cost_ledger_lease_settled",
        "cost_ledger_accrual_lowered",
    ):
        check("F6", f"the guard raises {code}", f"RAISE EXCEPTION '{code}'" in up)
    check(
        "F7",
        "the ledger is unique per lease and reconciliation and has the money/shape CHECKs",
        "uq_compute_cost_ledger_record UNIQUE (organization_id, lease_id, record_key)" in up
        and "ck_compute_cost_ledger_shape" in up
        and "ck_compute_cost_ledger_money" in up
        and "status = 'SETTLED' AND settled_cost = accrued_cost AND outstanding = 0" in up
        and "status = 'PENDING' AND settled_cost IS NULL" in up,
    )
    check(
        "F7b",
        "concurrent writers of one lease are serialised (advisory lock) and one SETTLED row per lease is "
        "a partial unique index",
        "pg_advisory_xact_lock(hashtextextended(NEW.lease_id::text, 0))" in up
        and re.search(
            r"CREATE UNIQUE INDEX uq_compute_cost_ledger_settled ON compute_cost_ledger "
            r"\(organization_id, lease_id\) WHERE status = 'SETTLED'",
            up,
        )
        is not None,
    )
    check(
        "F8",
        "a lease of another organization cannot be written to (composite foreign key)",
        up.count("REFERENCES compute_device_leases (organization_id, id) ON DELETE RESTRICT") == 2,
    )
    check(
        "F9",
        "the binding has no foreign key to cost_profiles (it would answer whether a foreign profile exists)",
        "REFERENCES cost_profiles" not in up,
    )
    check(
        "F10",
        "0059 chains on 0058",
        'down_revision = "0058_lease_fencing_and_trainers"' in MIGRATION.read_text(),
    )
    heads = subprocess.run(
        [sys.executable, "-m", "alembic", "heads"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={
            **__import__("os").environ,
            "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z",
        },
    ).stdout.split()
    check("F11", f"exactly one head ({heads})", len(heads) == 2 and heads[1] == "(head)")
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(ROOT / "apps" / "api" / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "apps" / "api" / "alembic"))
    script = ScriptDirectory.from_config(config)
    on_chain = (
        {r.revision for r in script.iterate_revisions(script.get_heads()[0], "base")}
        if len(script.get_heads()) == 1
        else set()
    )
    check(
        "F11b",
        "0058 and 0059 are on the single head's chain (a later migration may follow)",
        {"0058_lease_fencing_and_trainers", "0059_compute_cost_ledger"} <= on_chain,
    )
    gate = subprocess.run(
        [
            sys.executable,
            "scripts/data_exposure_check.py",
            "--backends",
            "postgres_rls,s3_identity",
            "--fail-on-exposure",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    check("F12", f"data_exposure_check is clean ({gate.stdout[-200:]})", gate.returncode == 0)


# --- G: the 08 contract ---------------------------------------------------------------------------
def part_g_contract() -> None:
    schema = json.loads(SCHEMA.read_text())
    defs = schema["$defs"]
    api = yaml.safe_load(OPENAPI.read_text())
    check(
        "G1",
        "ActualCost enums are byte-equal to the module constants",
        defs["ActualCost"]["properties"]["status"]["enum"] == [ac.SETTLED, ac.PENDING]
        and defs["ActualCost"]["properties"]["pending_reasons"]["items"]["enum"]
        == list(ac.PENDING_REASONS)
        and defs["ActualCost"]["properties"]["kind"]["const"] == ac.ACTUAL_KIND
        and defs["ActualCost"]["properties"]["basis"]["enum"] == sorted(set(ac._BASIS.values()))
        and defs["ActualCost"]["properties"]["gpu_count"]["maximum"] == ac.MAX_GPU_COUNT,
    )
    check(
        "G2",
        "BlockedCost codes are the module's reconciliation codes plus the store's",
        defs["BlockedCostCode"]["enum"] == list(ac.BLOCKED_CODES) + list(ac.STORE_BLOCKED_CODES),
    )
    cost = {"$ref": "#/$defs/CostResult", "$defs": defs}
    validator = jsonschema.Draft202012Validator(cost)

    def valid(value: Any) -> bool:
        return validator.is_valid(value)

    samples = [
        ac.reconcile_actual_cost(req()),
        ac.reconcile_actual_cost(req(lifetime=life(None), invoice_required=True)),
        ac.reconcile_actual_cost(req(lifetime=life(never=True), rate_profile=None)),
        ac.reconcile_actual_cost(
            req(
                invoice_required=True,
                invoice=ac.ProviderInvoice("inv-1", D("0.1"), "USD", True),
                estimate=ac.EstimatedMoney(D("1"), "USD"),
            )
        ),
        ac.reconcile_actual_cost(req(rate_profile=None)),
        ac.BlockedCost("cost_store_not_configured", "no cost store is configured"),
    ]
    for sample in samples:
        check(
            "G3",
            f"real {type(sample).__name__} output validates ({sample.to_dict()['status']})",
            valid(sample.to_dict()),
        )
    good = samples[1].to_dict()
    for tag, mutate in (
        ("kind estimate", lambda d: d.update(kind="estimate")),
        ("unknown status", lambda d: d.update(status="PAID")),
        ("float amount", lambda d: d.update(accrued_cost=1.5)),
        ("unscaled amount", lambda d: d.update(outstanding="0")),
        ("extra field", lambda d: d.update(extra=1)),
        ("missing unbounded_pending", lambda d: d.pop("unbounded_pending")),
        ("unknown reason", lambda d: d.update(pending_reasons=["paid"])),
        ("string GPU count", lambda d: d.update(gpu_count="1")),
        ("lowercase currency", lambda d: d.update(currency="usd")),
    ):
        tampered = json.loads(json.dumps(good))
        mutate(tampered)
        check("G4", f"a tampered ActualCost ({tag}) is refused", not valid(tampered))
    blocked_doc = samples[-1].to_dict()
    for tag, mutate in (
        ("unknown code", lambda d: d.update(code="free_compute")),
        ("status SETTLED", lambda d: d.update(status="SETTLED")),
        ("extra field", lambda d: d.update(amount="0.0000")),
    ):
        tampered = dict(blocked_doc)
        mutate(tampered)
        check("G5", f"a tampered BlockedCost ({tag}) is refused", not valid(tampered))
    ops = api["x-compute-provider"]["operations"]
    check(
        "G6",
        "get_cost is declared with its request and result and FTF-0807 as its owner",
        ops["get_cost"]["owner"] == "FTF-0807"
        and ops["get_cost"]["result"] == "#/components/schemas/CostResult"
        and ops["get_cost"]["request"] == "#/components/schemas/CostQuery"
        and "CostQuery" in ops["get_cost"]["signature"],
    )
    check(
        "G7",
        "no HTTP path was added (internal worker contract only)",
        api["paths"] == {},
    )
    local_cfg = api["x-compute-provider"]["providers"]["local_nvidia"]
    check(
        "G8",
        "the local provider block names the cost entry, module and tables",
        local_cfg["cost_worker_entry"] == "python -m workers.training compute-cost"
        and local_cfg["cost_ledger_table"] == "compute_cost_ledger"
        and local_cfg["cost_binding_table"] == "compute_cost_bindings"
        and (ROOT / local_cfg["cost_module"]).is_file()
        and (ROOT / local_cfg["cost_ledger"]).is_file(),
    )
    check(
        "G9",
        "both providers really have get_cost, sync and async",
        all(
            callable(getattr(cls, name, None))
            for cls in (lp.LocalNvidiaProvider, bk.BYOCKubernetesProvider)
            for name in ("get_cost", "get_cost_now")
        ),
    )
    query_props = defs["CostQuery"]["properties"]
    check(
        "G10",
        "the CostQuery contract names exactly the declared fields",
        set(query_props)
        == {
            "lease_id",
            "project_id",
            "job_id",
            "cost_profile_id",
            "gpu_count",
            "cancelled",
            "meter",
            "invoice",
            "committed_minimum",
            "estimate",
        }
        and set(defs["CostQuery"]["required"]) == {"lease_id", "project_id", "job_id"},
    )
    check(
        "G11",
        "the contract defs this file added are additive (the earlier defs are untouched)",
        all(
            name in defs
            for name in ("ComputeEstimate", "EstimateResult", "StatusResult", "LeaseRefused")
        ),
    )


def main() -> None:
    part_a2_recorded_floor()
    part_a_nits()
    part_b_get_cost()
    part_c_store()
    part_d_binding()
    part_e_entry()
    part_e2_live_wiring()
    part_e3_provider_construction()
    part_f_migration()
    part_g_contract()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
