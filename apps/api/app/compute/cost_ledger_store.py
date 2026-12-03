"""The durable actual-cost ledger and the lease's cost binding (FTF-0807-P2; migration 0059).

FTF-0807-P1's `reconcile_actual_cost` computes a lease's real cost and keeps nothing; this store
keeps it. Every call runs in the caller's one tenant-scoped unit of work
(`tenant_scoped_session_for`), so row-level security decides what an id can see: another
organization's lease, binding and ledger rows read as missing rows (`lease_not_found`), never as a
different refusal.

- `bind_cost_profile`: the lease's one dated cost profile and GPU count. The first record writes
  it (the profile must be visible to the organization); a later call that names a different
  profile or GPU count is `cost_binding_mismatch`, so the caller cannot choose the rate per call.
- `append_cost_entry`: one full reconciliation of a lease, never an increment. The same
  reconciliation twice (the same `record_key`) is the same row (`appended` is False), so it can
  never count twice; a changed bill or lifetime is a new row. A SETTLED row is final: the database
  refuses a later row for that lease (`cost_ledger_lease_settled`) and any UPDATE or DELETE.
- `read_cost_entries`: a lease's rows, oldest first; its cost is the last one.

Every refusal is a `CostLedgerError` whose text is its stable code only; a database error that is
not one of the migration's own codes propagates as itself (Law 17). Importing this module needs
`apps/api` on `sys.path`.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Identity,
    Integer,
    Numeric,
    String,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.costs.cost_profile_crud import CostProfileNotFoundError, get_cost_profile
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "PROVIDERS",
    "STATUSES",
    "ComputeCostBinding",
    "ComputeCostLedgerEntry",
    "CostLedgerError",
    "append_cost_entry",
    "bind_cost_profile",
    "get_cost_binding",
    "read_cost_entries",
    "record_key_for",
]

PROVIDERS: Final = ("local_nvidia", "byoc_kubernetes")
STATUSES: Final = ("SETTLED", "PENDING")
ERROR_CODES: Final = (
    "invalid_request",
    "lease_not_found",
    "cost_profile_not_found",
    "cost_binding_mismatch",
    "cost_ledger_lease_settled",
    "cost_ledger_accrual_lowered",
)
# The migration's own RAISE codes, mapped to the store's.
_DATABASE_CODES: Final = {
    "cost_binding_lease_not_found": "lease_not_found",
    "cost_ledger_lease_not_found": "lease_not_found",
    "cost_ledger_binding_mismatch": "cost_binding_mismatch",
    "cost_ledger_lease_settled": "cost_ledger_lease_settled",
    "cost_ledger_accrual_lowered": "cost_ledger_accrual_lowered",
}
_DATABASE_CODE = re.compile("|".join(_DATABASE_CODES))
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_KEY = re.compile(r"^[0-9a-f]{64}$")


class CostLedgerError(Exception):
    """A refusal with a stable `code`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown cost ledger error code")
        super().__init__(code)
        self.code = code


class ComputeCostBinding(Base):
    """A lease's cost profile and GPU count (`0059_compute_cost_ledger.py`); insert-only."""

    __tablename__ = "compute_cost_bindings"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    cost_profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    gpu_count: Mapped[int] = mapped_column(Integer, nullable=False)
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ComputeCostLedgerEntry(Base):
    """One full reconciliation of a lease (`0059_compute_cost_ledger.py`); append-only."""

    __tablename__ = "compute_cost_ledger"

    seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), Identity(always=True), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    gpu_count: Mapped[int] = mapped_column(Integer, nullable=False)
    record_key: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    accrued_cost: Mapped[Decimal] = mapped_column(Numeric(24, 4), nullable=False)
    settled_cost: Mapped[Decimal | None] = mapped_column(Numeric(24, 4), nullable=True)
    outstanding: Mapped[Decimal] = mapped_column(Numeric(24, 4), nullable=False)
    pending_reasons: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)).with_variant(JSON(), "sqlite"), nullable=False
    )
    basis: Mapped[str] = mapped_column(String(64), nullable=False)
    instance_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cancelled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    rate_profile_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    components: Mapped[dict[str, Any]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=False
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def record_key_for(lease_id: uuid.UUID, identity: dict[str, object]) -> str:
    """sha256 of the lease and of what was reconciled (records, lifetime, result)."""
    text = json.dumps({"lease_id": str(lease_id), **identity}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _database_code(exc: DBAPIError) -> str | None:
    found = _DATABASE_CODE.search(str(exc.orig))
    return None if found is None else _DATABASE_CODES.get(found.group(0))


def get_cost_binding(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> ComputeCostBinding | None:
    if not isinstance(lease_id, uuid.UUID):
        raise CostLedgerError("invalid_request")
    statement = select(ComputeCostBinding).filter_by(
        organization_id=context.organization_id, lease_id=lease_id
    )
    found: ComputeCostBinding | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


def bind_cost_profile(
    session: Session,
    context: TenantContext,
    *,
    lease_id: uuid.UUID,
    provider: str,
    project_id: uuid.UUID,
    job_id: str,
    cost_profile_id: uuid.UUID,
    gpu_count: int,
) -> ComputeCostBinding:
    """The lease's binding: written by the first call, returned unchanged by every later one that
    names the same profile and GPU count, refused (`cost_binding_mismatch`) for any other."""
    if (
        not isinstance(lease_id, uuid.UUID)
        or not isinstance(project_id, uuid.UUID)
        or not isinstance(cost_profile_id, uuid.UUID)
        or provider not in PROVIDERS
        or not isinstance(job_id, str)
        or _JOB_ID.fullmatch(job_id) is None
        or type(gpu_count) is not int
        or not 1 <= gpu_count <= 4096
    ):
        raise CostLedgerError("invalid_request")
    existing = get_cost_binding(session, context, lease_id)
    if existing is None:
        try:
            get_cost_profile(session, context, cost_profile_id)
        except CostProfileNotFoundError:
            raise CostLedgerError("cost_profile_not_found") from None
        row = ComputeCostBinding(
            lease_id=lease_id,
            organization_id=context.organization_id,
            project_id=project_id,
            job_id=job_id,
            provider=provider,
            cost_profile_id=cost_profile_id,
            gpu_count=gpu_count,
        )
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError as exc:
            # A concurrent first record won the primary key: compare with ITS binding below. Any
            # other violation is the migration's own code or a real fault.
            code = _database_code(exc)
            if code is not None:
                raise CostLedgerError(code) from None
            if get_cost_binding(session, context, lease_id) is None:
                raise
        except DBAPIError as exc:
            code = _database_code(exc)
            if code is None:
                raise
            raise CostLedgerError(code) from None
        existing = get_cost_binding(session, context, lease_id)
        if existing is None:  # not visible after the insert: another organization's lease id
            raise CostLedgerError("lease_not_found")
    if (
        existing.provider,
        existing.project_id,
        existing.job_id,
        existing.cost_profile_id,
        existing.gpu_count,
    ) != (provider, project_id, job_id, cost_profile_id, gpu_count):
        raise CostLedgerError("cost_binding_mismatch")
    return existing


def append_cost_entry(
    session: Session,
    context: TenantContext,
    binding: ComputeCostBinding,
    *,
    record_key: str,
    status: str,
    currency: str | None,
    accrued_cost: Decimal,
    settled_cost: Decimal | None,
    outstanding: Decimal,
    pending_reasons: tuple[str, ...],
    basis: str,
    instance_seconds: int,
    cancelled: bool,
    rate_profile_id: uuid.UUID | None,
    components: dict[str, str | None],
) -> tuple[ComputeCostLedgerEntry, bool]:
    """Append one reconciliation; `(row, True)` when new, `(existing row, False)` for a replay."""
    if status not in STATUSES or not isinstance(record_key, str) or not _KEY.fullmatch(record_key):
        raise CostLedgerError("invalid_request")
    existing = _entry_by_key(session, context, binding.lease_id, record_key)
    if existing is not None:
        return existing, False
    row = ComputeCostLedgerEntry(
        organization_id=context.organization_id,
        lease_id=binding.lease_id,
        project_id=binding.project_id,
        job_id=binding.job_id,
        provider=binding.provider,
        gpu_count=binding.gpu_count,
        record_key=record_key,
        status=status,
        currency=currency,
        accrued_cost=accrued_cost,
        settled_cost=settled_cost,
        outstanding=outstanding,
        pending_reasons=list(pending_reasons),
        basis=basis,
        instance_seconds=instance_seconds,
        cancelled=cancelled,
        rate_profile_id=rate_profile_id,
        components=components,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError as exc:
        code = _database_code(exc)
        if code is not None:
            raise CostLedgerError(code) from None
        # The same reconciliation committed concurrently: it is the same row, never a second one.
        raced = _entry_by_key(session, context, binding.lease_id, record_key)
        if raced is None:
            raise
        return raced, False
    except DBAPIError as exc:
        code = _database_code(exc)
        if code is None:
            raise
        raise CostLedgerError(code) from None
    return row, True


def _entry_by_key(
    session: Session, context: TenantContext, lease_id: uuid.UUID, record_key: str
) -> ComputeCostLedgerEntry | None:
    statement = select(ComputeCostLedgerEntry).filter_by(
        organization_id=context.organization_id, lease_id=lease_id, record_key=record_key
    )
    found: ComputeCostLedgerEntry | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


def read_cost_entries(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> list[ComputeCostLedgerEntry]:
    if not isinstance(lease_id, uuid.UUID):
        raise CostLedgerError("invalid_request")
    statement = (
        select(ComputeCostLedgerEntry)
        .filter_by(organization_id=context.organization_id, lease_id=lease_id)
        .order_by(ComputeCostLedgerEntry.seq)
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())
