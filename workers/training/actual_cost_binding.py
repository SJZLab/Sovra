"""Reads the stored facts of an actual compute cost (FTF-0807) for the worker entry.

One call opens one `tenant_scoped_session_for` unit of work for the organization, so row-level
security decides what the ids can see, and reads:

- the lease (FTF-0803 / FTF-0804-P3c): `acquired_at` is the instance start and `released_at` its
  end, `None` while it is still active. A missing lease and another organization's lease are the
  same `lease_not_found`;
- the FTF-0808 reconciliation record of the same `<organization>/<job>/<lease>` key: the
  termination counts as verified ONLY when that record is `CLEARED`; no record, or any other
  state, is not verified, and its `pending_charges_open` flag is carried unchanged;
- the dated cost profile (FTF-1301) as a `RateProfile`; none is `None` (BLOCKED, never free).

The provider's own meter, invoice and committed minimum are not stored by Factory: the caller
declares them (`parse_declared_facts`), strictly, as decimal strings. Importing this module needs
`apps/api` on `sys.path`; `workers.training.__main__` adds it for `compute-cost` only.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.compute.cost_ledger_store import (
    CostLedgerError,
    append_cost_entry,
    bind_cost_profile,
    get_cost_binding,
    read_cost_entries,
    record_key_for,
)
from app.compute.device_lease_store import DeviceLeaseError, get_device_lease, get_job_lease
from app.compute.reconciliation_store import read_record
from app.costs.cost_profile_crud import CostProfileNotFoundError, get_cost_profile
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.actual_compute_cost import (
    INVOICE_REQUIRED,
    ActualCost,
    BlockedCost,
    CommittedMinimum,
    CostQuery,
    CostReaderRefused,
    CostRequest,
    InstanceLifetime,
    ProviderInvoice,
    ProviderMeter,
    reconcile_actual_cost,
)
from workers.training.compute_estimation import EstimatedMoney, RateProfile

__all__ = [
    "DeclaredFacts",
    "PreparedCost",
    "RecordedCost",
    "SqlCostReader",
    "StoredCostInputs",
    "load_cost_inputs",
    "parse_declared_facts",
    "record_actual_cost",
]

_FACT_KEYS = frozenset({"meter", "invoice", "committed_minimum", "estimate"})


@dataclass(frozen=True)
class StoredCostInputs:
    """`cost_profile_id` and `gpu_count` are the lease's own binding when it has one (then the
    caller's values must equal them), else the caller's, to be bound by the first record."""

    lifetime: InstanceLifetime
    rate_profile: RateProfile | None
    pending_charges_open: bool
    cost_profile_id: uuid.UUID | None = None
    gpu_count: int = 1
    bound: bool = False
    # The latest ledger row's accrual for the lease: the floor no later reconciliation may undercut.
    recorded_accrual: Decimal | None = None
    recorded_currency: str | None = None


@dataclass(frozen=True)
class DeclaredFacts:
    meter: ProviderMeter | None = None
    invoice: ProviderInvoice | None = None
    committed_minimum: CommittedMinimum | None = None
    estimate: EstimatedMoney | None = None


def _decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a decimal string")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{name} is not a decimal") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{name} must be a finite, non-negative decimal")
    return amount


def _section(doc: Mapping[str, object], key: str, fields: frozenset[str]) -> Mapping[str, object]:
    item = doc[key]
    if not isinstance(item, dict) or set(item) != fields:
        raise ValueError(f"{key} must have exactly the fields {sorted(fields)}")
    return item


def parse_declared_facts(text: str | None) -> DeclaredFacts:
    """Strict reading of `--facts` JSON: unknown keys, floats and missing fields are refused."""
    if text is None:
        return DeclaredFacts()
    try:
        doc = json.loads(text)
    except ValueError:
        raise ValueError("facts is not JSON") from None
    if not isinstance(doc, dict) or not set(doc) <= _FACT_KEYS:
        raise ValueError(f"facts may only carry {sorted(_FACT_KEYS)}")
    meter = invoice = minimum = estimate = None
    if "meter" in doc:
        item = _section(doc, "meter", frozenset({"amount", "currency", "as_of"}))
        meter = ProviderMeter(
            _decimal(item["amount"], "meter.amount"),
            str(item["currency"]),
            datetime.fromisoformat(str(item["as_of"])),
        )
    if "invoice" in doc:
        item = _section(doc, "invoice", frozenset({"invoice_id", "amount", "currency", "final"}))
        if not isinstance(item["final"], bool):
            raise ValueError("invoice.final must be a boolean")
        invoice = ProviderInvoice(
            str(item["invoice_id"]),
            _decimal(item["amount"], "invoice.amount"),
            str(item["currency"]),
            item["final"],
        )
    if "committed_minimum" in doc:
        item = _section(doc, "committed_minimum", frozenset({"amount", "currency"}))
        minimum = CommittedMinimum(
            _decimal(item["amount"], "committed_minimum.amount"), str(item["currency"])
        )
    if "estimate" in doc:
        item = _section(doc, "estimate", frozenset({"amount", "currency"}))
        estimate = EstimatedMoney(
            _decimal(item["amount"], "estimate.amount"), str(item["currency"])
        )
    return DeclaredFacts(meter, invoice, minimum, estimate)


def load_cost_inputs(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    provider: str,
    job_id: str,
    lease_id: uuid.UUID,
    cost_profile_id: uuid.UUID | None,
    project_id: uuid.UUID | None = None,
    gpu_count: int | None = None,
) -> StoredCostInputs:
    context = TenantContext(organization_id=organization_id)
    getter = {"local_nvidia": get_device_lease, "byoc_kubernetes": get_job_lease}.get(provider)
    if getter is None:
        raise ValueError("provider is not a shipped compute provider")
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            lease = getter(session, context, lease_id)
        except DeviceLeaseError as refused:
            raise ValueError(f"lease refused: {refused}") from None
        try:
            binding = get_cost_binding(session, context, lease_id)
        except CostLedgerError as refused:
            raise ValueError(f"cost ledger refused: {refused}") from None
        if binding is not None:
            # The lease's cost profile and GPU count are its own, never the caller's per call.
            if (
                (cost_profile_id is not None and cost_profile_id != binding.cost_profile_id)
                or (gpu_count is not None and gpu_count != binding.gpu_count)
                or (project_id is not None and binding.project_id != project_id)
                or (binding.job_id, binding.provider) != (job_id, provider)
            ):
                raise ValueError("cost ledger refused: cost_binding_mismatch")
            cost_profile_id, gpu_count = binding.cost_profile_id, binding.gpu_count
        elif cost_profile_id is None:
            raise ValueError(
                "cost_profile_required: a cost profile id is needed until the lease is bound"
            )
        record = read_record(session, context, f"{organization_id}/{job_id}/{lease_id}")
        verified = record is not None and record.state == "CLEARED"
        pending = record.pending_charges_open if record is not None else False
        try:
            rate = RateProfile.from_record(get_cost_profile(session, context, cost_profile_id))
        except CostProfileNotFoundError:
            rate = None
        lifetime = InstanceLifetime(lease.acquired_at, lease.released_at, verified)
        try:
            entries = read_cost_entries(session, context, lease_id)
        except CostLedgerError as refused:
            raise ValueError(f"cost ledger refused: {refused}") from None
        recorded_accrual = entries[-1].accrued_cost if entries else None
        recorded_currency = entries[-1].currency if entries else None
    return StoredCostInputs(
        lifetime=lifetime,
        rate_profile=rate,
        pending_charges_open=pending,
        cost_profile_id=cost_profile_id,
        gpu_count=1 if gpu_count is None else gpu_count,
        bound=binding is not None,
        recorded_accrual=recorded_accrual,
        recorded_currency=recorded_currency,
    )


@dataclass(frozen=True)
class RecordedCost:
    """What `record_actual_cost` wrote: the ledger row's `seq` and whether this call appended it
    (False: the same reconciliation was already recorded, so nothing was added)."""

    seq: int
    appended: bool
    record_key: str


def _identity(request: CostRequest, result: ActualCost) -> dict[str, object]:
    return {
        # The meter reading's and the invoice's own identity (as_of, invoice id); everything else
        # a record says (amounts, minimum, pending charge) is already in the result.
        "meter": request.meter,
        "invoice": request.invoice,
        "result": result.to_dict(),
    }


def record_actual_cost(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    lease_id: uuid.UUID,
    project_id: uuid.UUID,
    stored: StoredCostInputs,
    request: CostRequest,
    result: ActualCost,
) -> RecordedCost:
    """Bind the lease's cost profile (first record only) and append the reconciliation, in one
    unit of work. A BLOCKED cost is never passed here: it writes nothing."""
    if stored.cost_profile_id is None:
        raise ValueError("a cost profile is required to record a cost")
    context = TenantContext(organization_id=organization_id)
    key = record_key_for(lease_id, _identity(request, result))
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            binding = bind_cost_profile(
                session,
                context,
                lease_id=lease_id,
                provider=request.provider,
                project_id=project_id,
                job_id=request.job_id,
                cost_profile_id=stored.cost_profile_id,
                gpu_count=stored.gpu_count,
            )
            row, appended = append_cost_entry(
                session,
                context,
                binding,
                record_key=key,
                status=result.status,
                currency=result.currency,
                accrued_cost=result.accrued_cost,
                settled_cost=result.settled_cost,
                outstanding=result.outstanding,
                pending_reasons=result.pending_reasons,
                basis=result.basis,
                instance_seconds=result.instance_seconds,
                cancelled=result.cancelled,
                rate_profile_id=(
                    None if result.rate_profile_id is None else uuid.UUID(result.rate_profile_id)
                ),
                components=result.components,
            )
        except CostLedgerError as refused:
            raise ValueError(f"cost ledger refused: {refused}") from None
        return RecordedCost(seq=row.seq, appended=appended, record_key=key)


_STORE_CODE = re.compile("lease_not_found|cost_binding_mismatch|cost_profile_required")


def _store_code(refusal: str) -> str:
    """The code of a `ValueError` this module raised for a stored-fact refusal."""
    found = _STORE_CODE.search(refusal)
    if found is not None:
        return found.group(0)
    return "lease_not_found" if "lease refused" in refusal else "cost_store_unavailable"


@dataclass(frozen=True)
class PreparedCost:
    """What one reconciliation read: the stored facts, the request built from them and the
    typed result. `record_actual_cost` writes exactly these, so a cost is recorded from the same
    read that produced it."""

    stored: StoredCostInputs
    request: CostRequest
    result: ActualCost | BlockedCost


class SqlCostReader:
    """The `CostReader` port of both providers' `get_cost`, for ONE organization: reads the
    lease, its reconciliation record, its cost binding and its latest ledger row under row-level
    security (through `load`, `load_cost_inputs` bound to a session factory) and reconciles them.
    It writes nothing; `record_actual_cost` is the only writer."""

    def __init__(self, load: Callable[..., StoredCostInputs], organization_id: uuid.UUID) -> None:
        self._load = load
        self._organization_id = organization_id

    def read(self, provider: str, query: CostQuery) -> ActualCost | BlockedCost:
        return self.prepare(provider, query).result

    def prepare(self, provider: str, query: CostQuery) -> PreparedCost:
        invoice_required = INVOICE_REQUIRED.get(provider)
        if invoice_required is None:
            raise CostReaderRefused("cost_store_unavailable")
        try:
            lease_id = uuid.UUID(query.lease_id)
            project_id = uuid.UUID(query.project_id)
            profile_id = None if query.cost_profile_id is None else uuid.UUID(query.cost_profile_id)
        except ValueError:
            return PreparedCost(
                StoredCostInputs(InstanceLifetime(None, None, False), None, False),
                CostRequest(
                    organization_id=str(self._organization_id),
                    project_id=query.project_id,
                    job_id=query.job_id,
                    lease_id=query.lease_id,
                    provider=provider,
                    invoice_required=invoice_required,
                    lifetime=InstanceLifetime(None, None, False),
                    as_of=datetime.now(UTC),
                ),
                BlockedCost("invalid_request", "an id is not a canonical uuid"),
            )
        try:
            stored = self._load(
                self._organization_id,
                provider=provider,
                job_id=query.job_id,
                lease_id=lease_id,
                project_id=project_id,
                cost_profile_id=profile_id,
                gpu_count=query.gpu_count,
            )
        except ValueError as refused:
            raise CostReaderRefused(_store_code(str(refused))) from None
        request = CostRequest(
            organization_id=str(self._organization_id),
            project_id=query.project_id,
            job_id=query.job_id,
            lease_id=query.lease_id,
            provider=provider,
            invoice_required=invoice_required,
            lifetime=stored.lifetime,
            as_of=datetime.now(UTC),
            gpu_count=stored.gpu_count,
            rate_profile=stored.rate_profile,
            meter=query.meter,
            invoice=query.invoice,
            committed_minimum=query.committed_minimum,
            pending_charges_open=stored.pending_charges_open,
            cancelled=query.cancelled,
            estimate=query.estimate,
            recorded_accrual=stored.recorded_accrual,
            recorded_currency=stored.recorded_currency,
        )
        return PreparedCost(stored, request, reconcile_actual_cost(request))
