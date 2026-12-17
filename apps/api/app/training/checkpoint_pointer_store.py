"""The checkpoint pointer (FTF-0712-P2; migration 0072 `training_checkpoint_publications`).

`advance_pointer` appends one row saying "this job's checkpoint `step` of publication
`generation` has its signed manifest at `manifest_prefix` with sha256 `manifest_sha256`", written
under the lease the worker holds. `checkpoint_head` reads the pointer: the row with the largest
(generation, step) of the job in this organization. A resume goes through the head and compares
the manifest it reads with the head's sha -- never the manifest's own hash.

The database guard re-checks the lease with its own view and the compare-and-swap on
`previous_manifest_sha256`; each refusal is a typed `CheckpointPointerError`:

- `lease_not_found`, `lease_not_active`, `stale_epoch`, `not_this_job`, `stale_generation`,
  `stale_step`, `previous_mismatch` (the guard's codes);
- `invalid_request`: a malformed id, holder, number, prefix or digest -- refused here before
  anything is sent, and again by the table's CHECKs;
- `duplicate_point`: this (generation, step) of the job already has a row (insert-only).

Content-free: ids, integers, an object-store prefix and two sha256 digests.

Live caller: FTF-0712-P3 (the in-run publisher). Until it lands this store is UNWIRED, disclosed.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import BigInteger, DateTime, Integer, String, func, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.device_lease_store import DeviceLeaseActor
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "TABLE",
    "CheckpointHead",
    "CheckpointPointerError",
    "CheckpointPublicationRow",
    "advance_pointer",
    "checkpoint_head",
]

TABLE: Final = "training_checkpoint_publications"
MAX_STEP: Final = 10_000_000
MAX_GENERATION: Final = 1_000_000
MAX_PREFIX: Final = 1024
MAX_HOLDER: Final = 128
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_TRIGGER_CODE: Final = re.compile(
    r"checkpoint_pointer_(lease_not_found|lease_not_active|stale_epoch|not_this_job"
    r"|stale_generation|stale_step|previous_mismatch)"
)

ERROR_CODES: Final = {
    "invalid_request": "an id, holder, epoch, generation, step, prefix or digest is malformed",
    "lease_not_found": "no lease with that id exists for this organization",
    "lease_not_active": "the lease is not active, is being reaped or its heartbeat expired",
    "stale_epoch": "the lease is held by another holder or a newer worker replaced it",
    "not_this_job": "the lease's heartbeat does not bind it to this project and job",
    "stale_generation": "the job's pointer is already at a later publication generation",
    "stale_step": "the job's pointer is already at this step or a later one of this generation",
    "previous_mismatch": "the previous manifest digest is not the pointer's current manifest",
    "duplicate_point": "this generation and step of this job already has a pointer row",
}


class CheckpointPointerError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class CheckpointPublicationRow(Base):
    __tablename__ = TABLE

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    holder_ref: Mapped[str] = mapped_column(String(MAX_HOLDER), nullable=False)
    fencing_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    step: Mapped[int] = mapped_column(Integer, primary_key=True)
    manifest_prefix: Mapped[str] = mapped_column(String(MAX_PREFIX), nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    previous_manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


@dataclass(frozen=True)
class CheckpointHead:
    """The pointer: where a job's newest published checkpoint's manifest is, and its digest."""

    project_id: uuid.UUID
    job_id: uuid.UUID
    generation: int
    step: int
    fencing_epoch: int
    manifest_prefix: str
    manifest_sha256: str
    previous_manifest_sha256: str | None
    published_at: datetime


def _int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _check(
    project_id: object,
    job_id: object,
    lease_id: object,
    holder_ref: object,
    fencing_epoch: object,
    generation: object,
    step: object,
    manifest_prefix: object,
    manifest_sha256: object,
    previous_manifest_sha256: object,
) -> None:
    ok = (
        all(isinstance(v, uuid.UUID) for v in (project_id, job_id, lease_id))
        and isinstance(holder_ref, str)
        and 0 < len(holder_ref) <= MAX_HOLDER
        and _int(fencing_epoch, 1, 2**62)
        and _int(generation, 1, MAX_GENERATION)
        and _int(step, 1, MAX_STEP)
        and isinstance(manifest_prefix, str)
        and 0 < len(manifest_prefix) <= MAX_PREFIX
        and _sha(manifest_sha256)
        and (previous_manifest_sha256 is None or _sha(previous_manifest_sha256))
        and previous_manifest_sha256 != manifest_sha256
    )
    if not ok:
        raise CheckpointPointerError("invalid_request")


def advance_pointer(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    lease_id: uuid.UUID,
    holder_ref: str,
    fencing_epoch: int,
    generation: int,
    step: int,
    manifest_prefix: str,
    manifest_sha256: str,
    previous_manifest_sha256: str | None,
    actor: DeviceLeaseActor,
) -> CheckpointHead:
    """Appends the job's next pointer row and returns it as the new head. The database refuses a
    stale or replaced worker, an older generation or step, and a `previous_manifest_sha256` that
    is not the current head's (a compare-and-swap); a refusal is a typed error and writes
    nothing."""
    _check(
        project_id,
        job_id,
        lease_id,
        holder_ref,
        fencing_epoch,
        generation,
        step,
        manifest_prefix,
        manifest_sha256,
        previous_manifest_sha256,
    )
    row = CheckpointPublicationRow(
        organization_id=context.organization_id,
        project_id=project_id,
        job_id=job_id,
        lease_id=lease_id,
        holder_ref=holder_ref,
        fencing_epoch=fencing_epoch,
        generation=generation,
        step=step,
        manifest_prefix=manifest_prefix,
        manifest_sha256=manifest_sha256,
        previous_manifest_sha256=previous_manifest_sha256,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError as exc:
        found = _TRIGGER_CODE.search(str(exc.orig))
        if found is not None:
            raise CheckpointPointerError(found.group(1)) from None
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise CheckpointPointerError("duplicate_point") from None
        raise
    except DBAPIError as exc:
        found = _TRIGGER_CODE.search(str(exc.orig))
        if found is None:
            raise
        raise CheckpointPointerError(found.group(1)) from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="training_checkpoint_pointer.advance",
        resource_type="training_job",
        resource_id=str(job_id),
        request_id=actor.request_id,
        details={
            "generation": generation,
            "step": step,
            "fencing_epoch": fencing_epoch,
            "manifest_sha256": manifest_sha256,
        },
    )
    return _head(row)


def checkpoint_head(
    session: Session, context: TenantContext, job_id: uuid.UUID
) -> CheckpointHead | None:
    """The job's pointer in this organization -- the row with the largest (generation, step) --
    or None when nothing was published. Another organization's job reads as None (row-level
    security)."""
    if not isinstance(job_id, uuid.UUID):
        raise CheckpointPointerError("invalid_request")
    statement: Any = (
        select(CheckpointPublicationRow)
        .where(
            CheckpointPublicationRow.organization_id == context.organization_id,
            CheckpointPublicationRow.job_id == job_id,
        )
        .order_by(CheckpointPublicationRow.generation.desc(), CheckpointPublicationRow.step.desc())
        .limit(1)
    )
    row = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    return None if row is None else _head(row)


def _head(r: CheckpointPublicationRow) -> CheckpointHead:
    return CheckpointHead(
        project_id=r.project_id,
        job_id=r.job_id,
        generation=r.generation,
        step=r.step,
        fencing_epoch=r.fencing_epoch,
        manifest_prefix=r.manifest_prefix,
        manifest_sha256=r.manifest_sha256,
        previous_manifest_sha256=r.previous_manifest_sha256,
        published_at=r.published_at,
    )
