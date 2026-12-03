"""Actual compute cost (FTF-0807; FINE_TUNING_FACTORY_RELEASE_1.md Sections 18, 19, 20, 70.2, 70.3).

`reconcile_actual_cost` is the pure, deterministic body behind a Section 18 `get_cost` (the
provider methods and the 08 contract entry are the next slice). It reconciles the THREE things a
job's real cost is made of, and never one of them alone:

- the instance lifetime (the lease's own acquisition and release, FTF-0803 / FTF-0804) priced with
  the dated per-GPU-hour rate profile that applied when the instance started (FTF-1301);
- the provider meter and the provider invoice, when the provider has them;
- the committed minimum (an invoice minimum or a serving commitment), a floor under the amount.

The result is an `ActualCost` (always `kind: actual`) or a typed `BlockedCost`. Rules that keep it
honest (Section 70.3: "report estimated vs settled and variance, never promise an exact
unbreachable remote bill"):

- the amount is the LARGEST of the lifetime cost, the meter and the committed minimum, or the
  provider's FINAL invoice (authoritative) lifted to the committed minimum. Lifetime cost is rounded
  UP; a started instance is never free (at least one second is billed);
- cancellation does not erase a started instance: `cancelled` is recorded and changes nothing
  about the amount;
- `SETTLED` needs a verified termination (FTF-0808 `CLEARED`), a known end of life, no open pending
  charge, and, for a provider that invoices, a FINAL invoice. Anything less is `PENDING`: the
  accrued amount stays visible and `outstanding` keeps the part no final invoice covers yet (a
  late or partial bill never reads as paid or as zero);
- a final invoice below the lifetime/meter accrual is not accepted silently: it stays PENDING
  (`invoice_below_accrual`) with the difference outstanding; while the lifetime is open or the
  termination unverified a final invoice is only a floor, not the answer;
- a missing rate for a started instance, a currency that disagrees, a malformed or negative amount,
  an end before a start: BLOCKED with a stable code, never defaulted;
- the estimate (FTF-0806) is compared only when it is given in the same currency; the variance is
  `None`, never zero, when it is not.

`outstanding` is the part no FINAL invoice covers; it is not "what is left to pay" while the status
is PENDING: an open pending charge of unknown size, or a lifetime still running, can raise the
amount later, so read `pending_reasons` with it. `gpu_count` and the cost profile are the caller's
(the lease records neither); binding them to the lease and job is the next slice's.

Nothing here reads a store or a provider: the caller supplies the facts. Persisting the result to
the cost ledger is the durable store of the next slice, not this module.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Final, Protocol

from workers.training.compute_estimation import EstimatedMoney, RateProfile

__all__ = [
    "ACTUAL_KIND",
    "BLOCKED_CODES",
    "INVOICE_REQUIRED",
    "STORE_BLOCKED_CODES",
    "CostQuery",
    "CostReader",
    "CostReaderRefused",
    "read_cost",
    "PENDING",
    "PENDING_REASONS",
    "SETTLED",
    "ActualCost",
    "BlockedCost",
    "CommittedMinimum",
    "CostRequest",
    "InstanceLifetime",
    "ProviderInvoice",
    "ProviderMeter",
    "reconcile_actual_cost",
]

ACTUAL_KIND: Final = "actual"
SETTLED: Final = "SETTLED"
PENDING: Final = "PENDING"
MONEY_PLACES: Final = Decimal("0.0001")
MAX_GPU_COUNT: Final = 4096
BLOCKED_CODES: Final = (
    "invalid_request",
    "rate_profile_unavailable",
    "rate_profile_wrong_unit",
    "rate_profile_invalid",
    "rate_profile_zero",
    "rate_profile_not_yet_effective",
    "rate_profile_expired",
    "currency_mismatch",
    "lifetime_invalid",
    "amount_invalid",
    "invoice_invalid",
)
# Refusals of the store behind a provider's `get_cost` (FTF-0807-P2), typed BLOCKED like the above.
STORE_BLOCKED_CODES: Final = (
    "cost_store_not_configured",
    "cost_store_unavailable",
    "lease_not_found",
    "cost_binding_mismatch",
    "cost_profile_required",
)
# Only a provider that bills through an invoice settles on a final one.
INVOICE_REQUIRED: Final = {"local_nvidia": False, "byoc_kubernetes": True}
PENDING_REASONS: Final = (
    "invoice_below_accrual",
    "termination_unverified",
    "lifetime_open",
    "pending_charges_open",
    "invoice_missing",
    "invoice_not_final",
)
# (final invoice, partial invoice, started, minimum above the base) -> the amount's basis.
_BASIS: Final = {
    (True, False, True, False): "final_invoice",
    (True, False, True, True): "final_invoice+committed_minimum",
    (False, True, True, False): "partial_invoice_and_accrual",
    (False, True, True, True): "partial_invoice_and_accrual+committed_minimum",
    (False, False, True, False): "lifetime_and_meter",
    (False, False, True, True): "lifetime_and_meter+committed_minimum",
    (False, False, False, False): "never_started",
    (False, False, False, True): "committed_minimum",
    (True, False, False, False): "final_invoice",
    (True, False, False, True): "final_invoice+committed_minimum",
    (False, True, False, False): "partial_invoice_and_accrual",
    (False, True, False, True): "partial_invoice_and_accrual+committed_minimum",
}
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PROVIDERS: Final = ("local_nvidia", "byoc_kubernetes")


@dataclass(frozen=True)
class InstanceLifetime:
    """When the instance really existed. `started_at` is the lease acquisition (or the Job's
    start), `ended_at` its release (or end); `None` means not known yet. `never_started` is the
    provider's own statement that nothing was ever started: it is the only way to a zero amount."""

    started_at: datetime | None
    ended_at: datetime | None
    termination_verified: bool
    never_started: bool = False


@dataclass(frozen=True)
class ProviderMeter:
    amount: Decimal
    currency: str
    as_of: datetime


@dataclass(frozen=True)
class ProviderInvoice:
    invoice_id: str
    amount: Decimal
    currency: str
    final: bool


@dataclass(frozen=True)
class CommittedMinimum:
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class CostRequest:
    organization_id: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    invoice_required: bool
    lifetime: InstanceLifetime
    as_of: datetime
    gpu_count: int = 1
    rate_profile: RateProfile | None = None
    meter: ProviderMeter | None = None
    invoice: ProviderInvoice | None = None
    committed_minimum: CommittedMinimum | None = None
    pending_charges_open: bool = False
    cancelled: bool = False
    estimate: EstimatedMoney | None = None
    # The accrual the ledger already holds for this lease (its latest row, FTF-0807-P2): a floor, so
    # a later reconciliation can never lower a recorded charge (a stale meter, no facts at all) and
    # a final invoice below it stays PENDING. Same currency as the amount, or BLOCKED.
    recorded_accrual: Decimal | None = None
    recorded_currency: str | None = None


@dataclass(frozen=True)
class BlockedCost:
    code: str
    detail: str
    kind: str = ACTUAL_KIND
    status: str = "BLOCKED"

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "status": self.status, "code": self.code, "detail": self.detail}


@dataclass(frozen=True)
class ActualCost:
    status: str
    currency: str | None
    accrued_cost: Decimal
    settled_cost: Decimal | None
    outstanding: Decimal
    pending_reasons: tuple[str, ...]
    components: dict[str, str | None]
    basis: str
    instance_seconds: int
    gpu_count: int
    cancelled: bool
    rate_profile_id: str | None
    variance_to_estimate: Decimal | None
    # True while the accrual itself can still grow (a lifetime still running, a termination not
    # verified, an open pending charge of unknown size): `outstanding` is then a floor, not the
    # amount left to pay. It is NOT implied by `outstanding` being zero or positive.
    unbounded_pending: bool = False
    kind: str = ACTUAL_KIND

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "status": self.status,
            "currency": self.currency,
            "accrued_cost": str(self.accrued_cost),
            "settled_cost": None if self.settled_cost is None else str(self.settled_cost),
            # Always four places, like every other amount ("0.0000", never "0" or "0E-4").
            "outstanding": format(self.outstanding.quantize(MONEY_PLACES), "f"),
            "unbounded_pending": self.unbounded_pending,
            "pending_reasons": list(self.pending_reasons),
            "components": dict(self.components),
            "basis": self.basis,
            "instance_seconds": self.instance_seconds,
            "gpu_count": self.gpu_count,
            "cancelled": self.cancelled,
            "rate_profile_id": self.rate_profile_id,
            "variance_to_estimate": (
                None if self.variance_to_estimate is None else str(self.variance_to_estimate)
            ),
        }


@dataclass(frozen=True)
class CostQuery:
    """What a caller of a provider's `get_cost` declares. The lease's lifetime, reconciliation
    record, cost profile and GPU count are read from the stores, never taken from here when the
    lease is already bound (`cost_profile_id` and `gpu_count` must then equal the binding)."""

    lease_id: str
    project_id: str
    job_id: str
    cost_profile_id: str | None = None
    gpu_count: int | None = None
    cancelled: bool = False
    meter: ProviderMeter | None = None
    invoice: ProviderInvoice | None = None
    committed_minimum: CommittedMinimum | None = None
    estimate: EstimatedMoney | None = None


class CostReaderRefused(Exception):
    """The store behind `get_cost` refuses; `code` is one of STORE_BLOCKED_CODES."""

    def __init__(self, code: str) -> None:
        if code not in STORE_BLOCKED_CODES:
            raise ValueError("unknown cost reader refusal code")
        super().__init__(code)
        self.code = code


class CostReader(Protocol):
    """The port behind a provider's `get_cost`: reconciles one lease of one organization from the
    stored facts (`apps/api` binding in the worker). Read-only; refusals are `CostReaderRefused`."""

    def read(self, provider: str, query: CostQuery) -> ActualCost | BlockedCost: ...


def read_cost(
    reader: CostReader | None, provider: str, query: CostQuery
) -> ActualCost | BlockedCost:
    """Section 18 `get_cost` for either provider: the reader's reconciled cost, or a typed
    BLOCKED. No reader is `cost_store_not_configured`; a refusal keeps its code; a reader that
    fails is `cost_store_unavailable` (visible as blocked, never turned into a cost, Law 17)."""
    if not isinstance(query, CostQuery) or not isinstance(query.lease_id, str):
        return _blocked("invalid_request", "a CostQuery is required")
    if reader is None:
        return _blocked("cost_store_not_configured", "no cost store is configured")
    try:
        result = reader.read(provider, query)
    except CostReaderRefused as refused:
        return _blocked(refused.code, f"the cost store refused: {refused.code}")
    except Exception as exc:  # noqa: BLE001 - any store fault stays visible as blocked
        return _blocked("cost_store_unavailable", f"the cost store failed: {type(exc).__name__}")
    if not isinstance(result, ActualCost | BlockedCost):
        return _blocked("cost_store_unavailable", "the cost store returned no cost")
    return result


def _blocked(code: str, detail: str) -> BlockedCost:
    return BlockedCost(code=code, detail=detail)


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_PLACES, rounding=ROUND_CEILING)


def _amount_ok(value: object) -> bool:
    return type(value) is Decimal and value.is_finite() and value >= 0


def _currency_ok(value: object) -> bool:
    return isinstance(value, str) and _CURRENCY.fullmatch(value) is not None


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None


def _well_formed(request: object) -> str | None:
    if not isinstance(request, CostRequest):
        return "a CostRequest is required"
    for name in ("organization_id", "project_id", "job_id", "lease_id"):
        value = getattr(request, name)
        if not isinstance(value, str) or _ID.fullmatch(value) is None:
            return f"{name} is not a well-formed id"
    if request.provider not in _PROVIDERS:
        return "provider is not a shipped compute provider"
    if type(request.invoice_required) is not bool:
        return "invoice_required must be a boolean"
    life = request.lifetime
    if not isinstance(life, InstanceLifetime) or not _aware(request.as_of):
        return "lifetime and as_of are required (timezone-aware)"
    for moment in (life.started_at, life.ended_at):
        if moment is not None and not _aware(moment):
            return "lifetime times must be timezone-aware"
    for flag in (
        life.termination_verified,
        life.never_started,
        request.pending_charges_open,
        request.cancelled,
    ):
        if type(flag) is not bool:
            return "flags must be booleans"
    gpus = request.gpu_count
    if type(gpus) is not int or not 1 <= gpus <= MAX_GPU_COUNT:
        return f"gpu_count must be an integer from 1 to {MAX_GPU_COUNT}"
    return None


def _check_rate(rate: RateProfile | None, started_at: datetime) -> RateProfile | BlockedCost:
    if rate is None:
        return _blocked("rate_profile_unavailable", "no dated rate profile was found")
    if rate.rate_unit != "per_gpu_hour":
        return _blocked("rate_profile_wrong_unit", f"rate {rate.profile_id} is not per_gpu_hour")
    if not _currency_ok(rate.currency):
        return _blocked("rate_profile_invalid", f"rate {rate.profile_id} has no 3-letter currency")
    if type(rate.rate_amount) is not Decimal or not rate.rate_amount.is_finite():
        return _blocked("rate_profile_invalid", f"rate {rate.profile_id} is not a finite amount")
    if rate.rate_amount <= 0:
        return _blocked("rate_profile_zero", f"rate {rate.profile_id} is zero; compute is not free")
    if rate.effective_at > started_at:
        return _blocked(
            "rate_profile_not_yet_effective",
            f"rate {rate.profile_id} was not effective when the instance started",
        )
    if rate.expires_at is not None and rate.expires_at <= started_at:
        return _blocked(
            "rate_profile_expired", f"rate {rate.profile_id} had expired when the instance started"
        )
    return rate


def _check_amounts(request: CostRequest) -> BlockedCost | None:
    for name, item in (
        ("meter", request.meter),
        ("invoice", request.invoice),
        ("committed_minimum", request.committed_minimum),
    ):
        if item is None:
            continue
        if not _amount_ok(item.amount) or not _currency_ok(item.currency):
            return _blocked(
                "amount_invalid",
                f"{name} is not a finite, non-negative amount in a 3-letter currency",
            )
    if request.meter is not None and not _aware(request.meter.as_of):
        return _blocked("amount_invalid", "meter.as_of must be timezone-aware")
    if request.meter is not None and request.meter.as_of > request.as_of:
        return _blocked("amount_invalid", "meter.as_of is in the future")
    inv = request.invoice
    if inv is not None and (
        not isinstance(inv.invoice_id, str)
        or _ID.fullmatch(inv.invoice_id) is None
        or type(inv.final) is not bool
    ):
        return _blocked("invoice_invalid", "invoice id or final flag is malformed")
    if request.recorded_accrual is not None and (
        not _amount_ok(request.recorded_accrual) or not _currency_ok(request.recorded_currency)
    ):
        return _blocked("amount_invalid", "the recorded accrual is not a non-negative amount")
    if request.estimate is not None and (
        not isinstance(request.estimate, EstimatedMoney)
        or type(request.estimate.amount) is not Decimal
        or not request.estimate.amount.is_finite()
        or not _currency_ok(request.estimate.currency)
    ):
        return _blocked("amount_invalid", "estimate is not a finite estimated amount")
    return None


def reconcile_actual_cost(request: CostRequest) -> ActualCost | BlockedCost:
    try:
        return _reconcile(request)
    except ArithmeticError:
        # An amount too large to price (Decimal overflow) is a typed refusal, never a traceback.
        return _blocked("amount_invalid", "an amount is too large to reconcile")


def _reconcile(request: CostRequest) -> ActualCost | BlockedCost:
    problem = _well_formed(request)
    if problem is not None:
        return _blocked("invalid_request", problem)
    bad = _check_amounts(request)
    if bad is not None:
        return bad
    life, as_of, rate = request.lifetime, request.as_of, request.rate_profile
    started = life.started_at is not None
    if life.never_started and (started or life.ended_at is not None):
        return _blocked("lifetime_invalid", "never_started contradicts a recorded lifetime")
    if not started and not life.never_started:
        return _blocked(
            "lifetime_invalid", "the instance start is unknown; it is not never-started"
        )
    seconds = 0
    lifetime_cost = Decimal(0)
    rate_id: str | None = None
    currency: str | None = None
    if started:
        assert life.started_at is not None
        end = life.ended_at if life.ended_at is not None else as_of
        if end < life.started_at or end > as_of:
            return _blocked(
                "lifetime_invalid", "the instance ends before it starts or is in the future"
            )
        checked = _check_rate(rate, life.started_at)
        if isinstance(checked, BlockedCost):
            return checked
        # Rounded up, at least one second: a started instance is never free.
        seconds = max(math.ceil((end - life.started_at).total_seconds()), 1)
        lifetime_cost = _money(
            Decimal(seconds) * checked.rate_amount * request.gpu_count / Decimal(3600)
        )
        rate_id, currency = checked.profile_id, checked.currency
    recorded = request.recorded_accrual
    for item_currency in (
        *(i.currency for i in (request.meter, request.invoice, request.committed_minimum) if i),
        *(() if recorded is None else (request.recorded_currency,)),
    ):
        currency = item_currency if currency is None else currency
        if item_currency != currency:
            return _blocked("currency_mismatch", "an amount is not in the rate profile's currency")
    if (
        request.estimate is not None
        and currency is not None
        and request.estimate.currency != currency
    ):
        estimate = None
    else:
        estimate = request.estimate
    # No amount at all (a never-started instance, nothing invoiced) has no currency: say so.
    cur = currency
    invoice, meter, floor = request.invoice, request.meter, request.committed_minimum
    if started and invoice is not None and invoice.final and invoice.amount == 0:
        return _blocked("invoice_invalid", "a final invoice of zero for a started instance")
    meter_amount = Decimal(0) if meter is None else meter.amount
    floor_amount = Decimal(0) if floor is None else floor.amount
    accrued = max(lifetime_cost, meter_amount, Decimal(0) if recorded is None else recorded)
    if life.never_started and meter_amount > 0:
        return _blocked("lifetime_invalid", "a provider meter charge contradicts never_started")
    if life.never_started and invoice is not None and invoice.amount > 0:
        return _blocked("lifetime_invalid", "a provider invoice charge contradicts never_started")
    # A final invoice is authoritative only for an ended, verified instance; while the lifetime
    # is open or the termination unverified the accrual may still grow, so it is a floor like a
    # partial invoice. Even then an invoice below the accrual is not accepted silently.
    ended = life.never_started or (life.ended_at is not None and life.termination_verified)
    final = invoice is not None and invoice.final and ended
    partial = invoice is not None and not final
    below = final and invoice is not None and started and invoice.amount < accrued
    invoiced = Decimal(0) if invoice is None else invoice.amount
    if final and not below:
        base = invoiced
    elif partial or below:
        base = max(accrued, invoiced)
    elif started:
        base = accrued
    else:
        base = Decimal(0)
    amount = _money(max(base, floor_amount))
    basis = _BASIS[(final and not below, partial or below, started, floor_amount > base)]
    reasons: list[str] = []
    if below:
        reasons.append("invoice_below_accrual")
    if not life.termination_verified:
        reasons.append("termination_unverified")
    if started and life.ended_at is None:
        reasons.append("lifetime_open")
    if request.pending_charges_open:
        reasons.append("pending_charges_open")
    if request.invoice_required and not life.never_started:
        if invoice is None:
            reasons.append("invoice_missing")
        elif not invoice.final:
            reasons.append("invoice_not_final")
    covered = Decimal(0) if invoice is None else invoice.amount
    outstanding = Decimal(0) if not reasons else _money(max(amount - covered, Decimal(0)))
    if reasons and invoice is None:
        outstanding = amount
    variance = None if estimate is None else _money(amount) - estimate.amount
    return ActualCost(
        status=PENDING if reasons else SETTLED,
        currency=cur,
        accrued_cost=amount,
        settled_cost=None if reasons else amount,
        outstanding=outstanding,
        pending_reasons=tuple(reasons),
        components={
            "lifetime": str(lifetime_cost),
            "meter": None if meter is None else str(meter.amount),
            "invoice": None if invoice is None else str(invoice.amount),
            "invoice_final": None if invoice is None else str(invoice.final).lower(),
            "committed_minimum": None if floor is None else str(floor.amount),
        },
        basis=basis,
        instance_seconds=seconds,
        gpu_count=request.gpu_count,
        cancelled=request.cancelled,
        rate_profile_id=rate_id,
        variance_to_estimate=variance,
        unbounded_pending=bool(
            {"termination_unverified", "lifetime_open", "pending_charges_open"} & set(reasons)
        ),
    )
