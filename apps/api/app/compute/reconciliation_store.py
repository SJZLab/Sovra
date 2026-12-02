"""Durable termination reconciliation records (FTF-0808-P2; Sections 18-20, 65.1, 70.2-70.4).

The persistence behind FTF-0808's `terminate_and_verify` (`ReconciliationStore` port), reached by
the training worker through `workers/training/reconciliation_binding.py`; nothing in the web or API
process calls it. Every call runs in the caller's one tenant-scoped transaction, so another
organization's record is invisible by row-level security: an unknown key and another tenant's key
read the same (`None`).

- `read_record`: the record for one key, or `None`.
- `insert_record`: the first record of a key (generation 1). A concurrent first writer that lost
  the race on `uq_compute_reconciliation_records_key` is `record_conflict`, never a second row.
- `update_record`: ONE conditional UPDATE that matches only the key at exactly the generation the
  caller last saw, and sets the generation to that plus one. A stale writer matches nothing and is
  `record_conflict`; the trigger in migration 0052 refuses any other generation, any change to a
  CLEARED record and any change to an identity column.

Every refusal is a `ReconciliationRecordError` whose text is its stable code only. A database
error that is not the key race propagates as itself (Law 17). Audit rows are content-free (state,
attempts, code, generation) and share the write's transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, func, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "LAST_CODES",
    "PROVIDERS",
    "STATES",
    "ComputeReconciliationRecord",
    "RecordValues",
    "ReconciliationActor",
    "ReconciliationRecordError",
    "insert_record",
    "list_open_records",
    "read_record",
    "update_record",
]

STATES: Final = ("TERMINATING", "CLEARED", "RECONCILIATION_REQUIRED")
PROVIDERS: Final = ("local_nvidia", "byoc_kubernetes")
LAST_CODES: Final = (
    "intent",
    "verified_absent",
    "already_absent",
    "attempts_exhausted",
    "deadline_exceeded",
    "termination_refused",
    "termination_blocked",
    "reconciliation_record_unwritten",
)
_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_KEY_INDEX: Final = "uq_compute_reconciliation_records_key"
_RESOURCE: Final = "compute_reconciliation_record"
MAX_ATTEMPTS: Final = 5

ERROR_CODES: Final[Mapping[str, str]] = {
    "invalid_request": "the record's ids, key, state, code or numbers are malformed",
    "record_conflict": "another writer changed this record first (stale generation or key race)",
}


class ReconciliationRecordError(Exception):
    """A refusal with a stable `code`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown reconciliation record error code")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReconciliationActor:
    """The worker's own identity, never a request body."""

    actor_type: str
    actor_id: str
    request_id: str


@dataclass(frozen=True)
class RecordValues:
    """One record as plain values (the store's currency); the organization is the context's."""

    record_key: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    scope_digest: str
    state: str
    attempts: int
    last_code: str
    pending_charges_open: bool
    request_id: str


class ComputeReconciliationRecord(Base):
    """One reconciliation record (`0052_compute_reconciliations.py`)."""

    __tablename__ = "compute_reconciliation_records"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    record_key: Mapped[str] = mapped_column(String(300), nullable=False)
    project_id: Mapped[str] = mapped_column(String(128), nullable=False)
    job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    lease_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    last_code: Mapped[str] = mapped_column(String(64), nullable=False)
    pending_charges_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _check(context: TenantContext, values: object) -> RecordValues:
    """The same rules the table's CHECKs enforce, refused here first with a stable code."""
    if not isinstance(values, RecordValues):
        raise ReconciliationRecordError("invalid_request")
    ids = (values.project_id, values.job_id, values.lease_id, values.request_id)
    if not all(_is_id(v) for v in ids):
        raise ReconciliationRecordError("invalid_request")
    expected_key = f"{context.organization_id}/{values.job_id}/{values.lease_id}"
    if (
        values.record_key != expected_key
        or values.provider not in PROVIDERS
        or not isinstance(values.scope_digest, str)
        or _DIGEST.fullmatch(values.scope_digest) is None
        or values.state not in STATES
        or values.last_code not in LAST_CODES
        or type(values.attempts) is not int
        or not 0 <= values.attempts <= MAX_ATTEMPTS
        or type(values.pending_charges_open) is not bool
        or values.pending_charges_open != (values.state != "CLEARED")
    ):
        raise ReconciliationRecordError("invalid_request")
    return values


def read_record(
    session: Session, context: TenantContext, record_key: str
) -> ComputeReconciliationRecord | None:
    if not isinstance(record_key, str):
        raise ReconciliationRecordError("invalid_request")
    statement = select(ComputeReconciliationRecord).filter_by(
        organization_id=context.organization_id, record_key=record_key
    )
    found: ComputeReconciliationRecord | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


MAX_LISTED_RECORDS: Final = 500


def list_open_records(
    session: Session, context: TenantContext, provider: str, scope_digest: str
) -> list[ComputeReconciliationRecord]:
    """FTF-0809: this organization's records of one provider and scope that are not CLEARED
    (TERMINATING or RECONCILIATION_REQUIRED), oldest first, at most `MAX_LISTED_RECORDS` + 1 (the
    caller refuses a cut list). Read-only, under the same row-level security."""
    if provider not in PROVIDERS or not isinstance(scope_digest, str):
        raise ReconciliationRecordError("invalid_request")
    if _DIGEST.fullmatch(scope_digest) is None:
        raise ReconciliationRecordError("invalid_request")
    statement = (
        select(ComputeReconciliationRecord)
        .filter(
            ComputeReconciliationRecord.organization_id == context.organization_id,
            ComputeReconciliationRecord.provider == provider,
            ComputeReconciliationRecord.scope_digest == scope_digest,
            ComputeReconciliationRecord.state != "CLEARED",
        )
        .order_by(ComputeReconciliationRecord.created_at)
        .limit(MAX_LISTED_RECORDS + 1)
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


def insert_record(
    session: Session,
    context: TenantContext,
    actor: ReconciliationActor,
    values: RecordValues,
) -> ComputeReconciliationRecord:
    checked = _check(context, values)
    record = ComputeReconciliationRecord(
        organization_id=context.organization_id,
        record_key=checked.record_key,
        project_id=checked.project_id,
        job_id=checked.job_id,
        lease_id=checked.lease_id,
        provider=checked.provider,
        scope_digest=checked.scope_digest,
        state=checked.state,
        attempts=checked.attempts,
        last_code=checked.last_code,
        pending_charges_open=checked.pending_charges_open,
        request_id=checked.request_id,
        generation=1,
    )
    try:
        with session.begin_nested():
            session.add(record)
            session.flush()
    except IntegrityError as exc:
        if (_constraint(exc),) != (_KEY_INDEX,):
            raise
        raise ReconciliationRecordError("record_conflict") from None
    _audit(session, context, actor, record, "insert")
    return record


def update_record(
    session: Session,
    context: TenantContext,
    actor: ReconciliationActor,
    values: RecordValues,
    *,
    expected_generation: int,
) -> ComputeReconciliationRecord:
    checked = _check(context, values)
    if type(expected_generation) is not int or expected_generation < 1:
        raise ReconciliationRecordError("invalid_request")
    # One conditional UPDATE: only the key at exactly the generation this writer last saw.
    statement = (
        update(ComputeReconciliationRecord)
        .filter_by(
            organization_id=context.organization_id,
            record_key=checked.record_key,
            scope_digest=checked.scope_digest,
            generation=expected_generation,
        )
        .values(
            state=checked.state,
            attempts=checked.attempts,
            last_code=checked.last_code,
            pending_charges_open=checked.pending_charges_open,
            request_id=checked.request_id,
            generation=expected_generation + 1,
        )
        .execution_options(synchronize_session=False)
    )
    result = execute_tenant_scoped(session, context.organization_id, statement)
    if result.rowcount != 1:
        raise ReconciliationRecordError("record_conflict")
    # The UPDATE above matched exactly this row, so it is read back (`one`: never absent).
    lookup = select(ComputeReconciliationRecord).filter_by(
        organization_id=context.organization_id, record_key=checked.record_key
    )
    record: ComputeReconciliationRecord = (
        execute_tenant_scoped(session, context.organization_id, lookup).scalars().one()
    )
    session.refresh(record)
    _audit(session, context, actor, record, "update")
    return record


def _audit(
    session: Session,
    context: TenantContext,
    actor: ReconciliationActor,
    record: ComputeReconciliationRecord,
    verb: str,
) -> None:
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=f"{_RESOURCE}.{verb}",
        resource_type=_RESOURCE,
        resource_id=str(record.id),
        request_id=actor.request_id,
        details={
            "provider": record.provider,
            "state": record.state,
            "attempts": record.attempts,
            "last_code": record.last_code,
            "generation": record.generation,
        },
    )
