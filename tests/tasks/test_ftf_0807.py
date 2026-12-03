#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,call-arg,return-value,type-var,func-returns-value"
# ruff: noqa: E501
"""FTF-0807 negative-test proof (no network, no cluster, no GPU): actual compute cost.

A  request validation: every malformed id / provider / flag / amount / time is a typed BLOCKED
   (`invalid_request`, `amount_invalid`, `invoice_invalid`), never a number;
B  rate: a missing, wrong-unit, non-finite, zero, not-yet-effective or expired-at-start rate is
   BLOCKED for a started instance, never free;
C  lifetime: cost is the lifetime priced at the rate, rounded UP, times the GPU count; an open
   lifetime runs to `as_of`; an end before a start is BLOCKED;
D  cancellation never erases a started instance's cost;
E  late / partial bills: no invoice, a partial invoice and a not-yet-final invoice are PENDING with
   the accrued amount visible and the uncovered part `outstanding`, never SETTLED, never zero;
F  committed minimum is a floor under every basis; a final invoice settles and is lifted to it;
G  settlement needs a verified termination, a known end of life and no open pending charge;
H  never-started: zero only with the provider's own statement, otherwise BLOCKED;
I  currency: a disagreeing currency is BLOCKED, an estimate in another currency gives no variance;
J  variance: `None` (never zero) without a comparable estimate, exact with one.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from workers.training import actual_compute_cost as ac  # noqa: E402
from workers.training.compute_estimation import EstimatedMoney, RateProfile  # noqa: E402

CID = "FTF-0807"
FAILURES: list[str] = []
CHECKS = [0]
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
D = Decimal


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def rate(**kw: Any) -> RateProfile:
    base: dict[str, Any] = {
        "profile_id": "rate-1",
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


def life(
    hours: float | None = 1, *, verified: bool = True, never: bool = False
) -> ac.InstanceLifetime:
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


def part_a_validation() -> None:
    check("A", "not a request", blocked(ac.reconcile_actual_cost("x"), "invalid_request"))
    for field, value in (
        ("organization_id", ""),
        ("job_id", "a b"),
        ("lease_id", None),
        ("provider", "aws"),
        ("invoice_required", "yes"),
        ("gpu_count", 0),
        ("gpu_count", True),
        ("gpu_count", 5000),
        ("as_of", datetime(2026, 12, 1)),
        ("cancelled", 1),
        ("pending_charges_open", "no"),
    ):
        check(
            "A",
            f"{field}={value!r} refused",
            blocked(ac.reconcile_actual_cost(req(**{field: value})), "invalid_request"),
        )
    check(
        "A",
        "naive start refused",
        blocked(
            ac.reconcile_actual_cost(
                req(lifetime=ac.InstanceLifetime(datetime(2026, 12, 1), None, True))
            ),
            "invalid_request",
        ),
    )
    check(
        "A",
        "flag type refused",
        blocked(
            ac.reconcile_actual_cost(req(lifetime=ac.InstanceLifetime(T0, None, "yes"))),
            "invalid_request",
        ),
    )
    for bad in (D("-1"), D("NaN"), D("Infinity"), 1.5, 3):
        check(
            "A",
            f"meter {bad!r} refused",
            blocked(
                ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(bad, "USD", T0))),
                "amount_invalid",
            ),
        )
        check(
            "A",
            f"minimum {bad!r} refused",
            blocked(
                ac.reconcile_actual_cost(req(committed_minimum=ac.CommittedMinimum(bad, "USD"))),
                "amount_invalid",
            ),
        )
        check(
            "A",
            f"invoice {bad!r} refused",
            blocked(
                ac.reconcile_actual_cost(
                    req(invoice=ac.ProviderInvoice("inv-1", bad, "USD", True))
                ),
                "amount_invalid",
            ),
        )
    check(
        "A",
        "bad invoice id",
        blocked(
            ac.reconcile_actual_cost(req(invoice=ac.ProviderInvoice("", D("1"), "USD", True))),
            "invoice_invalid",
        ),
    )
    check(
        "A",
        "non-bool final",
        blocked(
            ac.reconcile_actual_cost(req(invoice=ac.ProviderInvoice("inv-1", D("1"), "USD", "y"))),
            "invoice_invalid",
        ),
    )
    check(
        "A",
        "final zero invoice for a started instance",
        blocked(
            ac.reconcile_actual_cost(req(invoice=ac.ProviderInvoice("inv-1", D("0"), "USD", True))),
            "invoice_invalid",
        ),
    )
    check(
        "A",
        "estimate must be estimated money",
        blocked(ac.reconcile_actual_cost(req(estimate=D("1"))), "amount_invalid"),
    )
    check(
        "A",
        "naive meter time",
        blocked(
            ac.reconcile_actual_cost(
                req(meter=ac.ProviderMeter(D("1"), "USD", datetime(2026, 12, 1)))
            ),
            "amount_invalid",
        ),
    )


def part_b_rate() -> None:
    for tag, kw, code in (
        ("none", {"rate_profile": None}, "rate_profile_unavailable"),
        ("unit", {"rate_profile": rate(rate_unit="per_hour")}, "rate_profile_wrong_unit"),
        ("nan", {"rate_profile": rate(rate_amount=D("NaN"))}, "rate_profile_invalid"),
        ("float", {"rate_profile": rate(rate_amount=2.0)}, "rate_profile_invalid"),
        ("zero", {"rate_profile": rate(rate_amount=D("0"))}, "rate_profile_zero"),
        ("negative", {"rate_profile": rate(rate_amount=D("-1"))}, "rate_profile_zero"),
        (
            "future",
            {"rate_profile": rate(effective_at=T0 + timedelta(minutes=1))},
            "rate_profile_not_yet_effective",
        ),
        ("expired", {"rate_profile": rate(expires_at=T0)}, "rate_profile_expired"),
    ):
        check("B", f"{tag} rate is BLOCKED", blocked(ac.reconcile_actual_cost(req(**kw)), code))
    ok = ac.reconcile_actual_cost(req(rate_profile=rate(expires_at=T0 + timedelta(seconds=1))))
    check(
        "B",
        "a rate that expired AFTER the start still prices the past",
        isinstance(ok, ac.ActualCost) and ok.accrued_cost == D("2.0000"),
    )


def part_c_lifetime() -> None:
    one = ac.reconcile_actual_cost(req())
    check(
        "C",
        "one GPU-hour at 2.00",
        isinstance(one, ac.ActualCost)
        and one.accrued_cost == D("2.0000")
        and one.instance_seconds == 3600
        and one.kind == "actual",
    )
    check("C", "rate id is carried", one.rate_profile_id == "rate-1")
    two = ac.reconcile_actual_cost(req(gpu_count=2))
    check("C", "GPU count multiplies", two.accrued_cost == D("4.0000") and two.gpu_count == 2)
    third = ac.reconcile_actual_cost(
        req(
            lifetime=ac.InstanceLifetime(T0, T0 + timedelta(seconds=1), True),
            rate_profile=rate(rate_amount=D("1.00")),
        )
    )
    check("C", "one second rounds UP, never down", third.accrued_cost == D("0.0003"))
    open_ = ac.reconcile_actual_cost(req(lifetime=life(None)))
    check(
        "C",
        "an open lifetime runs to as_of and is PENDING",
        open_.instance_seconds == 5 * 3600
        and open_.accrued_cost == D("10.0000")
        and open_.status == "PENDING"
        and "lifetime_open" in open_.pending_reasons
        and open_.settled_cost is None,
    )
    check(
        "C",
        "end before start",
        blocked(
            ac.reconcile_actual_cost(
                req(lifetime=ac.InstanceLifetime(T0, T0 - timedelta(seconds=1), True))
            ),
            "lifetime_invalid",
        ),
    )
    check(
        "C",
        "start in the future",
        blocked(ac.reconcile_actual_cost(req(as_of=T0 - timedelta(seconds=1))), "lifetime_invalid"),
    )
    check(
        "C",
        "a meter above the lifetime wins",
        ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(D("3.5"), "USD", T0))).accrued_cost
        == D("3.5000"),
    )
    check(
        "C",
        "a meter below the lifetime cannot lower it",
        ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(D("0.1"), "USD", T0))).accrued_cost
        == D("2.0000"),
    )


def part_d_cancellation() -> None:
    cancelled = ac.reconcile_actual_cost(req(cancelled=True, lifetime=life(0.5)))
    check(
        "D",
        "a cancelled, started instance still costs",
        cancelled.accrued_cost == D("1.0000")
        and cancelled.cancelled is True
        and cancelled.settled_cost == D("1.0000"),
    )
    same = ac.reconcile_actual_cost(req(cancelled=False, lifetime=life(0.5)))
    check(
        "D",
        "cancellation changes nothing about the amount",
        same.accrued_cost == cancelled.accrued_cost,
    )
    check(
        "D",
        "cancelling cannot make a started instance never-started",
        blocked(
            ac.reconcile_actual_cost(
                req(cancelled=True, lifetime=ac.InstanceLifetime(T0, T0, True, never_started=True))
            ),
            "lifetime_invalid",
        ),
    )


def part_e_late_bills() -> None:
    base = {"invoice_required": True, "provider": "byoc_kubernetes"}
    none = ac.reconcile_actual_cost(req(**base))
    check(
        "E",
        "no invoice yet is PENDING with the accrual visible",
        none.status == "PENDING"
        and none.pending_reasons == ("invoice_missing",)
        and none.accrued_cost == D("2.0000")
        and none.outstanding == D("2.0000")
        and none.settled_cost is None,
    )
    partial = ac.reconcile_actual_cost(
        req(**base, invoice=ac.ProviderInvoice("inv-1", D("0.5"), "USD", False))
    )
    check(
        "E",
        "a partial invoice keeps the rest outstanding",
        partial.status == "PENDING"
        and partial.pending_reasons == ("invoice_not_final",)
        and partial.outstanding == D("1.5000")
        and partial.accrued_cost == D("2.0000"),
    )
    big = ac.reconcile_actual_cost(
        req(**base, invoice=ac.ProviderInvoice("inv-1", D("9"), "USD", False))
    )
    check(
        "E",
        "a partial invoice above the accrual is the amount, nothing outstanding to add",
        big.accrued_cost == D("9.0000")
        and big.outstanding == D("0.0000")
        and big.status == "PENDING",
    )
    final = ac.reconcile_actual_cost(
        req(**base, invoice=ac.ProviderInvoice("inv-1", D("2.2"), "USD", True))
    )
    check(
        "E",
        "a final invoice settles at its own amount",
        final.status == "SETTLED"
        and final.settled_cost == D("2.2000")
        and final.outstanding == D("0")
        and final.basis == "final_invoice",
    )
    low = ac.reconcile_actual_cost(
        req(**base, invoice=ac.ProviderInvoice("inv-1", D("1.1"), "USD", True))
    )
    check(
        "E",
        "a final invoice below the accrual is NOT accepted silently (review D2)",
        low.status == "PENDING"
        and low.pending_reasons == ("invoice_below_accrual",)
        and low.settled_cost is None
        and low.accrued_cost == D("2.0000")
        and low.outstanding == D("0.9000"),
    )
    local = ac.reconcile_actual_cost(req())
    check(
        "E",
        "a rate-profile provider settles without an invoice",
        local.status == "SETTLED" and local.settled_cost == D("2.0000"),
    )


def part_f_minimum() -> None:
    floor = ac.reconcile_actual_cost(req(committed_minimum=ac.CommittedMinimum(D("5"), "USD")))
    check(
        "F",
        "the minimum lifts a small lifetime",
        floor.accrued_cost == D("5.0000") and floor.basis.endswith("committed_minimum"),
    )
    below = ac.reconcile_actual_cost(req(committed_minimum=ac.CommittedMinimum(D("1"), "USD")))
    check("F", "a minimum below the cost changes nothing", below.accrued_cost == D("2.0000"))
    inv = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            invoice=ac.ProviderInvoice("inv-1", D("3"), "USD", True),
            committed_minimum=ac.CommittedMinimum(D("5"), "USD"),
        )
    )
    check("F", "a final invoice is lifted to the minimum", inv.settled_cost == D("5.0000"))
    short = ac.reconcile_actual_cost(
        req(
            lifetime=life(0.001),
            committed_minimum=ac.CommittedMinimum(D("5"), "USD"),
            cancelled=True,
        )
    )
    check("F", "a cancelled instance still owes the minimum", short.accrued_cost == D("5.0000"))


def part_g_settlement() -> None:
    unverified = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False)))
    check(
        "G",
        "an unverified termination is PENDING, the cost still shown",
        unverified.status == "PENDING"
        and unverified.pending_reasons == ("termination_unverified",)
        and unverified.settled_cost is None
        and unverified.accrued_cost == D("2.0000")
        and unverified.outstanding == D("2.0000"),
    )
    pending = ac.reconcile_actual_cost(req(pending_charges_open=True))
    check(
        "G",
        "an open pending charge is PENDING",
        pending.status == "PENDING" and pending.pending_reasons == ("pending_charges_open",),
    )
    many = ac.reconcile_actual_cost(
        req(lifetime=life(None, verified=False), pending_charges_open=True)
    )
    check(
        "G",
        "every reason is listed",
        many.pending_reasons == ("termination_unverified", "lifetime_open", "pending_charges_open"),
    )
    check(
        "G",
        "settled only when nothing is pending",
        ac.reconcile_actual_cost(req()).pending_reasons == (),
    )


def part_h_never_started() -> None:
    zero = ac.reconcile_actual_cost(req(lifetime=life(never=True), rate_profile=None))
    check(
        "H",
        "a provider-stated never-started instance costs nothing and needs no rate",
        isinstance(zero, ac.ActualCost)
        and zero.accrued_cost == D("0.0000")
        and zero.status == "SETTLED"
        and zero.basis == "never_started"
        and zero.currency is None,
    )
    check(
        "H",
        "an unknown start is BLOCKED, never zero",
        blocked(
            ac.reconcile_actual_cost(req(lifetime=ac.InstanceLifetime(None, None, True))),
            "lifetime_invalid",
        ),
    )
    check(
        "H",
        "never-started contradicts a recorded start",
        blocked(
            ac.reconcile_actual_cost(
                req(lifetime=ac.InstanceLifetime(T0, None, True, never_started=True))
            ),
            "lifetime_invalid",
        ),
    )
    floor = ac.reconcile_actual_cost(
        req(lifetime=life(never=True), committed_minimum=ac.CommittedMinimum(D("4"), "USD"))
    )
    check(
        "H",
        "a never-started instance still owes a committed minimum",
        floor.accrued_cost == D("4.0000") and floor.basis == "committed_minimum",
    )
    unverified = ac.reconcile_actual_cost(req(lifetime=life(never=True, verified=False)))
    check(
        "H",
        "never-started with an unverified termination is PENDING",
        unverified.status == "PENDING",
    )
    inv = ac.reconcile_actual_cost(req(invoice_required=True, lifetime=life(never=True)))
    check("H", "a never-started instance needs no invoice", inv.status == "SETTLED")


def part_i_currency() -> None:
    check(
        "I",
        "meter currency",
        blocked(
            ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(D("1"), "EUR", T0))),
            "currency_mismatch",
        ),
    )
    check(
        "I",
        "invoice currency",
        blocked(
            ac.reconcile_actual_cost(req(invoice=ac.ProviderInvoice("inv-1", D("1"), "EUR", True))),
            "currency_mismatch",
        ),
    )
    check(
        "I",
        "minimum currency",
        blocked(
            ac.reconcile_actual_cost(req(committed_minimum=ac.CommittedMinimum(D("1"), "EUR"))),
            "currency_mismatch",
        ),
    )
    other = ac.reconcile_actual_cost(req(estimate=EstimatedMoney(D("1"), "EUR")))
    check(
        "I", "an estimate in another currency gives no variance", other.variance_to_estimate is None
    )
    two = ac.reconcile_actual_cost(
        req(
            lifetime=life(never=True),
            meter=ac.ProviderMeter(D("1"), "EUR", T0),
            committed_minimum=ac.CommittedMinimum(D("1"), "USD"),
        )
    )
    check("I", "two non-rate currencies disagree", blocked(two, "currency_mismatch"))


def part_j_variance() -> None:
    none = ac.reconcile_actual_cost(req())
    check("J", "no estimate: variance is None, not zero", none.variance_to_estimate is None)
    over = ac.reconcile_actual_cost(req(estimate=EstimatedMoney(D("1.5"), "USD")))
    check("J", "actual above the estimate", over.variance_to_estimate == D("0.5000"))
    under = ac.reconcile_actual_cost(req(estimate=EstimatedMoney(D("3"), "USD")))
    check("J", "actual below the estimate", under.variance_to_estimate == D("-1.0000"))
    check(
        "J",
        "to_dict is plain and typed",
        over.to_dict()["kind"] == "actual" and over.to_dict()["variance_to_estimate"] == "0.5000",
    )
    check(
        "J",
        "a blocked result serialises",
        ac.reconcile_actual_cost("x").to_dict()["status"] == "BLOCKED",
    )
    check(
        "J",
        "codes are the declared ones",
        all(
            c in ac.BLOCKED_CODES
            for c in ("invalid_request", "rate_profile_unavailable", "currency_mismatch")
        ),
    )


def part_k_binding_and_facts() -> None:
    import contextlib
    import uuid
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "apps" / "api"))
    from workers.training import actual_cost_binding as binding

    from app.compute.device_lease_store import DeviceLeaseError
    from app.costs.cost_profile_crud import CostProfileNotFoundError

    org, lease, prof = (uuid.uuid4() for _ in range(3))
    state: dict[str, Any] = {
        "lease": SimpleNamespace(acquired_at=T0, released_at=T0 + timedelta(hours=1)),
        "record": SimpleNamespace(state="CLEARED", pending_charges_open=False),
        "profile": SimpleNamespace(
            id=uuid.uuid4(),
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
    seen: list[Any] = []

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        yield "session"

    def make_getter(name: str) -> Any:
        def get(session: Any, context: Any, lease_id: Any) -> Any:
            seen.append((name, lease_id))
            if state["lease"] is None:
                raise DeviceLeaseError("lease_not_found")
            return state["lease"]

        return get

    def read(session: Any, context: Any, key: str) -> Any:
        seen.append(("key", key))
        return state["record"]

    def get_profile(session: Any, context: Any, profile_id: Any) -> Any:
        if state["profile"] is None:
            raise CostProfileNotFoundError(str(profile_id))
        return state["profile"]

    state["binding"] = None
    saved = (
        binding.tenant_scoped_session_for,
        binding.get_device_lease,
        binding.get_job_lease,
        binding.read_record,
        binding.get_cost_profile,
        binding.get_cost_binding,
        binding.read_cost_entries,
    )
    binding.read_cost_entries = lambda session, context, lease_id: []
    binding.get_cost_binding = lambda session, context, lease_id: state["binding"]
    binding.tenant_scoped_session_for = scoped
    binding.get_device_lease, binding.get_job_lease = make_getter("local"), make_getter("byoc")
    binding.read_record, binding.get_cost_profile = read, get_profile
    try:
        out = binding.load_cost_inputs(
            "f", org, provider="local_nvidia", job_id="job-1", lease_id=lease, cost_profile_id=prof
        )
        check(
            "K",
            "lifetime is the lease's own acquisition and release",
            out.lifetime.started_at == T0 and out.lifetime.ended_at == T0 + timedelta(hours=1),
        )
        check(
            "K",
            "a CLEARED record verifies the termination",
            out.lifetime.termination_verified is True and out.pending_charges_open is False,
        )
        check("K", "the record key is org/job/lease", ("key", f"{org}/job-1/{lease}") in seen)
        check("K", "the local lease getter is used for local_nvidia", ("local", lease) in seen)
        check(
            "K",
            "the rate is the stored profile",
            out.rate_profile is not None and out.rate_profile.rate_amount == D("2.00"),
        )
        binding.load_cost_inputs(
            "f",
            org,
            provider="byoc_kubernetes",
            job_id="job-1",
            lease_id=lease,
            cost_profile_id=prof,
        )
        check("K", "the BYOC job-lease getter is used for byoc_kubernetes", ("byoc", lease) in seen)
        state["record"] = None
        none = binding.load_cost_inputs(
            "f", org, provider="local_nvidia", job_id="job-1", lease_id=lease, cost_profile_id=prof
        )
        check(
            "K",
            "no reconciliation record is NOT a verified termination",
            none.lifetime.termination_verified is False and none.pending_charges_open is False,
        )
        state["record"] = SimpleNamespace(
            state="RECONCILIATION_REQUIRED", pending_charges_open=True
        )
        open_ = binding.load_cost_inputs(
            "f", org, provider="local_nvidia", job_id="job-1", lease_id=lease, cost_profile_id=prof
        )
        check(
            "K",
            "an unresolved record is unverified with its pending charge carried",
            open_.lifetime.termination_verified is False and open_.pending_charges_open is True,
        )
        state["lease"] = SimpleNamespace(acquired_at=T0, released_at=None)
        check(
            "K",
            "an active lease has an open end",
            binding.load_cost_inputs(
                "f",
                org,
                provider="local_nvidia",
                job_id="job-1",
                lease_id=lease,
                cost_profile_id=prof,
            ).lifetime.ended_at
            is None,
        )
        state["profile"] = None
        check(
            "K",
            "no profile is None (BLOCKED later, never free)",
            binding.load_cost_inputs(
                "f",
                org,
                provider="local_nvidia",
                job_id="job-1",
                lease_id=lease,
                cost_profile_id=prof,
            ).rate_profile
            is None,
        )
        state["lease"] = None
        try:
            binding.load_cost_inputs(
                "f",
                org,
                provider="local_nvidia",
                job_id="job-1",
                lease_id=lease,
                cost_profile_id=prof,
            )
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(
            "K",
            "a missing lease is refused with its code",
            refused == "lease refused: lease_not_found",
        )
        try:
            binding.load_cost_inputs(
                "f", org, provider="aws", job_id="job-1", lease_id=lease, cost_profile_id=prof
            )
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check("K", "an unknown provider is refused", "not a shipped compute provider" in refused)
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

    facts = binding.parse_declared_facts(
        '{"meter":{"amount":"1.5","currency":"USD","as_of":"2026-12-01T10:00:00+00:00"},'
        '"invoice":{"invoice_id":"inv-1","amount":"2","currency":"USD","final":false},'
        '"committed_minimum":{"amount":"3","currency":"USD"},"estimate":{"amount":"4","currency":"USD"}}'
    )
    check(
        "K",
        "declared facts parse to typed values",
        facts.meter.amount == D("1.5")
        and facts.invoice.final is False
        and facts.committed_minimum.amount == D("3")
        and facts.estimate.amount == D("4"),
    )
    check(
        "K", "no facts is all None", binding.parse_declared_facts(None) == binding.DeclaredFacts()
    )
    for bad in (
        "not json",
        "[]",
        '{"surprise":1}',
        '{"meter":{"amount":1.5,"currency":"USD","as_of":"2026-12-01T10:00:00+00:00"}}',
        '{"meter":{"amount":"-1","currency":"USD","as_of":"2026-12-01T10:00:00+00:00"}}',
        '{"meter":{"amount":"NaN","currency":"USD","as_of":"2026-12-01T10:00:00+00:00"}}',
        '{"meter":{"amount":"1","currency":"USD"}}',
        '{"invoice":{"invoice_id":"i","amount":"1","currency":"USD","final":"yes"}}',
        '{"committed_minimum":{"amount":"x","currency":"USD"}}',
    ):
        try:
            binding.parse_declared_facts(bad)
            ok = False
        except ValueError:
            ok = True
        check("K", f"bad facts refused: {bad[:40]}", ok)


def part_l_entry() -> None:
    import contextlib
    import io
    import json
    import tempfile
    import uuid

    sys.path.insert(0, str(ROOT / "apps" / "api"))
    from workers.training import __main__ as entry
    from workers.training.actual_cost_binding import StoredCostInputs

    org, lease, prof = (str(uuid.uuid4()) for _ in range(3))
    stored = {"value": StoredCostInputs(life(1), rate(), False)}
    seen: list[Any] = []

    def loader(environ: Any) -> Any:
        def load(organization_id: Any, **ids: Any) -> Any:
            seen.append((str(organization_id), ids))
            import dataclasses

            value = stored["value"]
            if ids.get("gpu_count") is not None and not value.bound:
                value = dataclasses.replace(value, gpu_count=ids["gpu_count"])
            return value

        return load

    saved = entry._cost_inputs_loader
    entry._cost_inputs_loader = loader

    def run(*extra: str, provider: str = "local_nvidia") -> tuple[int, Any, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "compute-cost",
            "--provider",
            provider,
            "--organization-id",
            org,
            "--project-id",
            str(uuid.uuid4()),
            "--job-id",
            "job-1",
            "--lease-id",
            lease,
            "--cost-profile-id",
            prof,
            "--context",
            "ctx",
            "--namespace",
            "sovra-jobs",
            *extra,
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entry.main(
                argv,
                {"SOVRA_DATABASE_URL": "postgresql+psycopg://unused:unused@localhost:1/unused"},
            )
        text = out.getvalue().strip()
        return code, (json.loads(text) if text else None), err.getvalue()

    try:
        code, body, _ = run()
        check(
            "L",
            "a settled local cost exits 0 with kind actual",
            code == 0
            and body["kind"] == "actual"
            and body["status"] == "SETTLED"
            and body["settled_cost"] == "2.0000",
        )
        check(
            "L",
            "the loader got the org, provider, job, lease and profile",
            seen[-1][0] == org
            and seen[-1][1]["provider"] == "local_nvidia"
            and seen[-1][1]["job_id"] == "job-1"
            and seen[-1][1]["lease_id"] == uuid.UUID(lease),
        )
        code, body, _ = run(provider="byoc_kubernetes")
        check(
            "L",
            "BYOC without an invoice is PENDING (exit 0), the cost visible",
            code == 0
            and body["status"] == "PENDING"
            and body["pending_reasons"] == ["invoice_missing"]
            and body["accrued_cost"] == "2.0000"
            and body["settled_cost"] is None,
        )
        code, body, _ = run("--cancelled", "--gpu-count", "2")
        check(
            "L",
            "cancelled and GPU count flow through",
            body["cancelled"] is True
            and body["gpu_count"] == 2
            and body["accrued_cost"] == "4.0000",
        )
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write(
                '{"invoice":{"invoice_id":"inv-9","amount":"2.5","currency":"USD","final":true},"estimate":{"amount":"2","currency":"USD"}}'
            )
        code, body, _ = run("--facts", handle.name, provider="byoc_kubernetes")
        check(
            "L",
            "a final invoice from --facts settles BYOC, with variance",
            body["status"] == "SETTLED"
            and body["settled_cost"] == "2.5000"
            and body["variance_to_estimate"] == "0.5000",
        )
        stored["value"] = StoredCostInputs(life(1), None, False)
        code, body, _ = run()
        check(
            "L",
            "no rate is BLOCKED with exit 3",
            code == 3
            and body["status"] == "BLOCKED"
            and body["code"] == "rate_profile_unavailable",
        )
        stored["value"] = StoredCostInputs(life(1), rate(), False)
        code, body, err = run("--facts", "/nonexistent/facts.json")
        check(
            "L",
            "an unreadable facts file is a usage error (2)",
            code == 2 and body is None and "USAGE_ERROR" in err,
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            usage = entry.main(["compute-cost", "--provider", "aws"], {})
        check("L", "an unknown provider is a usage error (2)", usage == 2)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            bad_id = entry.main(
                [
                    "compute-cost",
                    "--provider",
                    "local_nvidia",
                    "--organization-id",
                    "nope",
                    "--project-id",
                    org,
                    "--job-id",
                    "j",
                    "--lease-id",
                    lease,
                    "--cost-profile-id",
                    prof,
                ],
                {},
            )
        check("L", "a malformed organization id is a usage error (2)", bad_id == 2)
    finally:
        entry._cost_inputs_loader = saved


def part_m_survivors() -> None:
    import argparse
    import contextlib
    import io
    import uuid

    sys.path.insert(0, str(ROOT / "apps" / "api"))
    from workers.training import __main__ as entry
    from workers.training import actual_cost_binding as binding

    # exact serialisation
    done = ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(D("1"), "USD", T0)))
    check(
        "M",
        "ActualCost.to_dict is exactly its documented shape",
        done.to_dict()
        == {
            "kind": "actual",
            "status": "SETTLED",
            "currency": "USD",
            "accrued_cost": "2.0000",
            "settled_cost": "2.0000",
            "outstanding": "0.0000",
            "unbounded_pending": False,
            "pending_reasons": [],
            "components": {
                "lifetime": "2.0000",
                "meter": "1",
                "invoice": None,
                "invoice_final": None,
                "committed_minimum": None,
            },
            "basis": "lifetime_and_meter",
            "instance_seconds": 3600,
            "gpu_count": 1,
            "cancelled": False,
            "rate_profile_id": "rate-1",
            "variance_to_estimate": None,
        },
    )
    pend = ac.reconcile_actual_cost(req(lifetime=life(1, verified=False)))
    check("M", "a pending outstanding is serialised", pend.to_dict()["outstanding"] == "2.0000")
    bad = ac.reconcile_actual_cost(req(rate_profile=None))
    check(
        "M",
        "BlockedCost.to_dict is exact",
        bad.to_dict()
        == {
            "kind": "actual",
            "status": "BLOCKED",
            "code": "rate_profile_unavailable",
            "detail": "no dated rate profile was found",
        },
    )
    check(
        "M",
        "another block carries its own detail",
        ac.reconcile_actual_cost(req(rate_profile=rate(rate_amount=D("0")))).detail
        == "rate rate-1 is zero; compute is not free",
    )
    # exact ids and text are not normalised
    for field, value in (("provider", " local_nvidia"), ("provider", "Local_Nvidia")):
        check(
            "M",
            f"{field}={value!r} is not normalised",
            blocked(ac.reconcile_actual_cost(req(**{field: value})), "invalid_request"),
        )
    check(
        "M",
        "rate unit is not normalised",
        blocked(
            ac.reconcile_actual_cost(req(rate_profile=rate(rate_unit="PER_GPU_HOUR"))),
            "rate_profile_wrong_unit",
        ),
    )
    # boundaries
    top = ac.reconcile_actual_cost(req(gpu_count=ac.MAX_GPU_COUNT))
    check(
        "M",
        "the largest GPU count is accepted",
        isinstance(top, ac.ActualCost) and top.gpu_count == ac.MAX_GPU_COUNT,
    )
    check(
        "M",
        "a rate effective exactly at the start applies",
        isinstance(
            ac.reconcile_actual_cost(req(rate_profile=rate(effective_at=T0))), ac.ActualCost
        ),
    )
    now = ac.reconcile_actual_cost(req(lifetime=ac.InstanceLifetime(T0, None, True), as_of=T0))
    check(
        "M",
        "an instance that starts exactly now is billed one second, never free (review D3)",
        isinstance(now, ac.ActualCost) and now.instance_seconds == 1 and now.accrued_cost > 0,
    )
    equal = ac.reconcile_actual_cost(req(committed_minimum=ac.CommittedMinimum(D("2"), "USD")))
    check("M", "a minimum equal to the cost is not a lift", equal.basis == "lifetime_and_meter")
    check("M", "every basis is distinct", len(set(ac._BASIS.values())) >= 8)
    # the entry
    check(
        "M",
        "a zero decimal fact parses",
        binding.parse_declared_facts(
            '{"committed_minimum":{"amount":"0","currency":"USD"}}'
        ).committed_minimum.amount
        == D("0"),
    )
    saved = binding.load_cost_inputs
    calls: list[Any] = []
    binding.load_cost_inputs = (
        lambda factory, org, **ids: calls.append((factory, org, ids)) or "stored"
    )
    try:
        loader = entry._cost_inputs_loader({"SOVRA_DATABASE_URL": "sqlite://"})
        got = loader(uuid.UUID(int=1), provider="local_nvidia")
        check(
            "M",
            "the real loader forwards to load_cost_inputs",
            got == "stored"
            and calls
            and calls[0][1] == uuid.UUID(int=1)
            and calls[0][2] == {"provider": "local_nvidia"},
        )
    finally:
        binding.load_cost_inputs = saved

    def direct(provider: str) -> int:
        org, lease, prof = (str(uuid.uuid4()) for _ in range(3))
        args = argparse.Namespace(
            provider=provider,
            organization_id=org,
            project_id=org,
            job_id="job-1",
            lease_id=lease,
            cost_profile_id=prof,
            gpu_count=1,
            cancelled=False,
            facts=None,
            record=False,
            context="ctx",
            namespace="sovra-jobs",
        )
        saved_loader = entry._cost_inputs_loader
        entry._cost_inputs_loader = lambda environ: (
            lambda organization_id, **ids: binding.StoredCostInputs(life(1), rate(), False)
        )
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                return entry._compute_cost(
                    args,
                    {"SOVRA_DATABASE_URL": "postgresql+psycopg://unused:unused@localhost:1/unused"},
                    None,
                )
        finally:
            entry._cost_inputs_loader = saved_loader

    check("M", "a shipped provider is accepted", direct("local_nvidia") == 0)
    check(
        "M",
        "a provider with other case or spaces is a usage error",
        direct(" local_nvidia") == 2
        and direct("Local_Nvidia") == 2
        and direct("BYOC_KUBERNETES") == 2,
    )
    parser = entry._parser()
    ns = parser.parse_args(
        [
            "byoc-kubernetes",
            "logs",
            "--context",
            "c",
            "--namespace",
            "n",
            "--organization-id",
            "o",
            "--project-id",
            "p",
            "--lease-id",
            "l",
        ]
    )
    check("M", "byoc logs still has its byte limit", ns.limit_bytes == 65536)
    status = parser.parse_args(
        [
            "byoc-kubernetes",
            "status",
            "--context",
            "c",
            "--namespace",
            "n",
            "--organization-id",
            "o",
            "--project-id",
            "p",
            "--lease-id",
            "l",
        ]
    )
    check("M", "byoc status has none", not hasattr(status, "limit_bytes"))


def part_n_review() -> None:
    # D1: a provider meter charge contradicts never_started
    meter = ac.ProviderMeter(D("50"), "USD", T0)
    check(
        "N",
        "never_started with a meter charge is BLOCKED, not SETTLED at zero",
        blocked(
            ac.reconcile_actual_cost(req(lifetime=life(never=True), meter=meter)),
            "lifetime_invalid",
        ),
    )
    zero = ac.ProviderMeter(D("0"), "USD", T0)
    check(
        "N",
        "never_started with a zero meter is fine",
        isinstance(
            ac.reconcile_actual_cost(req(lifetime=life(never=True), meter=zero)), ac.ActualCost
        ),
    )
    # D2: final invoice below the accrual / open lifetime / unverified termination
    inv = ac.ProviderInvoice("inv-1", D("0.0001"), "USD", True)
    tiny = ac.reconcile_actual_cost(
        req(invoice_required=True, provider="byoc_kubernetes", invoice=inv)
    )
    check(
        "N",
        "a tiny final invoice cannot erase a started instance",
        tiny.status == "PENDING"
        and "invoice_below_accrual" in tiny.pending_reasons
        and tiny.accrued_cost == D("2.0000")
        and tiny.outstanding == D("1.9999")
        and tiny.basis == "partial_invoice_and_accrual",
    )
    open_ = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            provider="byoc_kubernetes",
            lifetime=life(None),
            invoice=ac.ProviderInvoice("inv-1", D("1"), "USD", True),
        )
    )
    check(
        "N",
        "a final invoice with an open lifetime is a floor; the accrual stays outstanding",
        open_.status == "PENDING"
        and open_.accrued_cost == D("10.0000")
        and open_.outstanding == D("9.0000")
        and "lifetime_open" in open_.pending_reasons,
    )
    unver = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            provider="byoc_kubernetes",
            lifetime=life(1, verified=False),
            invoice=ac.ProviderInvoice("inv-1", D("2"), "USD", True),
        )
    )
    check(
        "N",
        "a final invoice with an unverified termination is not settled and not outstanding-free",
        unver.status == "PENDING"
        and unver.settled_cost is None
        and unver.outstanding == D("0.0000")
        and unver.pending_reasons == ("termination_unverified",),
    )
    unver2 = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            provider="byoc_kubernetes",
            lifetime=life(1, verified=False),
            invoice=ac.ProviderInvoice("inv-1", D("1"), "USD", True),
        )
    )
    check(
        "N",
        "an unverified termination keeps the uncovered accrual outstanding",
        unver2.outstanding == D("1.0000"),
    )
    equalinv = ac.reconcile_actual_cost(
        req(
            invoice_required=True,
            provider="byoc_kubernetes",
            invoice=ac.ProviderInvoice("inv-1", D("2"), "USD", True),
        )
    )
    check(
        "N",
        "a final invoice equal to the accrual settles",
        equalinv.status == "SETTLED" and equalinv.basis == "final_invoice",
    )
    # D3: truncation and a future end
    sub = ac.reconcile_actual_cost(
        req(lifetime=ac.InstanceLifetime(T0, T0 + timedelta(milliseconds=900), True))
    )
    check(
        "N",
        "a sub-second lifetime rounds up to one second",
        sub.instance_seconds == 1 and sub.accrued_cost > 0,
    )
    zero_len = ac.reconcile_actual_cost(req(lifetime=ac.InstanceLifetime(T0, T0, True)))
    check("N", "an instance ended at its start is still billed", zero_len.accrued_cost > 0)
    future = req(
        lifetime=ac.InstanceLifetime(T0, T0 + timedelta(hours=10), True),
        as_of=T0 + timedelta(hours=2),
    )
    check(
        "N",
        "a release after as_of is BLOCKED, not billed",
        blocked(ac.reconcile_actual_cost(future), "lifetime_invalid"),
    )
    edge = ac.reconcile_actual_cost(
        req(
            lifetime=ac.InstanceLifetime(T0, T0 + timedelta(hours=2), True),
            as_of=T0 + timedelta(hours=2),
        )
    )
    check("N", "a release exactly at as_of is accepted", isinstance(edge, ac.ActualCost))


def part_o_round2() -> None:
    huge = D("1e40")
    for what, kw in (
        ("meter", {"meter": ac.ProviderMeter(huge, "USD", T0)}),
        ("invoice", {"invoice": ac.ProviderInvoice("inv-1", huge, "USD", True)}),
        ("rate", {"rate_profile": rate(rate_amount=huge)}),
        ("minimum", {"committed_minimum": ac.CommittedMinimum(huge, "USD")}),
    ):
        out = ac.reconcile_actual_cost(req(**kw))
        check(
            "O",
            f"a huge {what} is a typed BLOCKED, not a traceback",
            isinstance(out, ac.BlockedCost) and out.code in ("amount_invalid",),
        )
    for cur in ("", "usd", "US", "USDX", None, 5):
        check(
            "O",
            f"currency {cur!r} refused",
            blocked(
                ac.reconcile_actual_cost(req(meter=ac.ProviderMeter(D("1"), cur, T0))),
                "amount_invalid",
            ),
        )
        check(
            "O",
            f"estimate currency {cur!r} refused",
            blocked(
                ac.reconcile_actual_cost(req(estimate=EstimatedMoney(D("1"), cur))),
                "amount_invalid",
            ),
        )
    check(
        "O",
        "a rate profile without a currency is BLOCKED",
        blocked(
            ac.reconcile_actual_cost(req(rate_profile=rate(currency=None))), "rate_profile_invalid"
        ),
    )
    check(
        "O",
        "a lowercase rate currency is BLOCKED",
        blocked(
            ac.reconcile_actual_cost(req(rate_profile=rate(currency="usd"))), "rate_profile_invalid"
        ),
    )


def main() -> None:
    part_a_validation()
    part_b_rate()
    part_c_lifetime()
    part_d_cancellation()
    part_e_late_bills()
    part_f_minimum()
    part_g_settlement()
    part_h_never_started()
    part_i_currency()
    part_j_variance()
    part_k_binding_and_facts()
    part_l_entry()
    part_m_survivors()
    part_n_review()
    part_o_round2()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
