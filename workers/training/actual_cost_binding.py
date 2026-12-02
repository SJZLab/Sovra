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
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.compute.device_lease_store import DeviceLeaseError, get_device_lease, get_job_lease
from app.compute.reconciliation_store import read_record
from app.costs.cost_profile_crud import CostProfileNotFoundError, get_cost_profile
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.actual_compute_cost import (
    CommittedMinimum,
    InstanceLifetime,
    ProviderInvoice,
    ProviderMeter,
)
from workers.training.compute_estimation import EstimatedMoney, RateProfile

__all__ = ["DeclaredFacts", "StoredCostInputs", "load_cost_inputs", "parse_declared_facts"]

_FACT_KEYS = frozenset({"meter", "invoice", "committed_minimum", "estimate"})


@dataclass(frozen=True)
class StoredCostInputs:
    lifetime: InstanceLifetime
    rate_profile: RateProfile | None
    pending_charges_open: bool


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
    cost_profile_id: uuid.UUID,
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
        record = read_record(session, context, f"{organization_id}/{job_id}/{lease_id}")
        verified = record is not None and record.state == "CLEARED"
        pending = record.pending_charges_open if record is not None else False
        try:
            rate = RateProfile.from_record(get_cost_profile(session, context, cost_profile_id))
        except CostProfileNotFoundError:
            rate = None
        lifetime = InstanceLifetime(lease.acquired_at, lease.released_at, verified)
    return StoredCostInputs(lifetime=lifetime, rate_profile=rate, pending_charges_open=pending)
