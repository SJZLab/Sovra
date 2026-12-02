"""Where a local lease's trainer runs (FTF-0802-F1; migration 0058 `compute_lease_trainers`).

`record_trainer` is called by the training worker's supervisor BEFORE the trainer may start: it
writes the trainer group's identity (host, boot, process group, leader pid and start ticks) for an
ACTIVE `local_nvidia` lease of this organization at the caller's holder and fencing epoch. The
0058 trigger checks the lease again with the database's own view and stamps `recorded_at`; any
refusal is a typed `LeaseTrainerError` and the supervisor then never starts the trainer.

`trainers_for` lists what was recorded for one lease, for verified termination to kill and verify
(`workers/training/process_identity.py`). Another organization's lease reads as having none (row-
level security), the same as a lease that never ran a trainer; the termination then still needs
the device's compute processes to be empty on this host before it releases anything.

Content-free: ids, a hash of the machine id, the boot id and numbers. Insert-only (no UPDATE or
DELETE grant).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import BigInteger, DateTime, Integer, String, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.device_lease_store import DeviceLeaseActor
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "TABLE",
    "LeaseTrainerError",
    "LeaseTrainerRow",
    "RecordedTrainer",
    "record_trainer",
    "trainers_for",
]

TABLE: Final = "compute_lease_trainers"
_HEX64: Final = re.compile(r"[0-9a-f]{64}")
_BOOT: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TRIGGER_CODE: Final = re.compile(r"lease_trainer_(lease_not_found|lease_not_active|stale_epoch)")
MAX_PID: Final = 2**22

ERROR_CODES: Final = {
    "invalid_request": "the lease id, holder, epoch or trainer identity is malformed",
    "lease_not_found": "no lease with that id exists for this organization",
    "lease_not_active": "the lease is not an active local lease",
    "stale_epoch": "the lease is held by another holder or at another fencing epoch",
}


class LeaseTrainerError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LeaseTrainerRow(Base):
    __tablename__ = TABLE

    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    holder_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    fencing_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    host_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    boot_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    pgid: Mapped[int] = mapped_column(Integer, nullable=False)
    leader_pid: Mapped[int] = mapped_column(Integer, primary_key=True)
    leader_start_ticks: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class RecordedTrainer:
    lease_id: str
    host_id: str
    boot_id: str
    pgid: int
    leader_pid: int
    leader_start_ticks: int


def _positive(value: object, high: int) -> bool:
    return type(value) is int and 1 < value <= high


def _check(lease_id: object, holder_ref: object, fencing_epoch: object, identity: object) -> None:
    host = getattr(identity, "host_id", None)
    boot = getattr(identity, "boot_id", None)
    pgid = getattr(identity, "pgid", None)
    pid = getattr(identity, "leader_pid", None)
    ticks = getattr(identity, "leader_start_ticks", None)
    if (
        not isinstance(lease_id, uuid.UUID)
        or type(holder_ref) is not str
        or not holder_ref
        or len(holder_ref) > 128
        or type(fencing_epoch) is not int
        or fencing_epoch < 1
        or not isinstance(host, str)
        or _HEX64.fullmatch(host) is None
        or not isinstance(boot, str)
        or _BOOT.fullmatch(boot) is None
        or not _positive(pgid, MAX_PID)
        or pid != pgid
        or type(ticks) is not int
        or ticks < 0
    ):
        raise LeaseTrainerError("invalid_request")


def record_trainer(
    session: Session,
    context: TenantContext,
    lease_id: uuid.UUID,
    *,
    holder_ref: str,
    fencing_epoch: int,
    identity: Any,
    actor: DeviceLeaseActor,
) -> RecordedTrainer:
    _check(lease_id, holder_ref, fencing_epoch, identity)
    row = LeaseTrainerRow(
        lease_id=lease_id,
        organization_id=context.organization_id,
        holder_ref=holder_ref,
        fencing_epoch=fencing_epoch,
        host_id=identity.host_id,
        boot_id=identity.boot_id,
        pgid=identity.pgid,
        leader_pid=identity.leader_pid,
        leader_start_ticks=identity.leader_start_ticks,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except DBAPIError as exc:
        found = _TRIGGER_CODE.search(str(exc.orig))
        if found is None:
            raise
        raise LeaseTrainerError(found.group(1)) from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="compute_lease_trainer.record",
        resource_type="compute_device_lease",
        resource_id=str(lease_id),
        request_id=actor.request_id,
        details={"fencing_epoch": fencing_epoch, "pgid": identity.pgid},
    )
    return _recorded(row)


def _recorded(row: LeaseTrainerRow) -> RecordedTrainer:
    return RecordedTrainer(
        lease_id=str(row.lease_id),
        host_id=row.host_id,
        boot_id=row.boot_id,
        pgid=row.pgid,
        leader_pid=row.leader_pid,
        leader_start_ticks=row.leader_start_ticks,
    )


def trainers_for(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> list[RecordedTrainer]:
    if not isinstance(lease_id, uuid.UUID):
        raise LeaseTrainerError("invalid_request")
    statement: Any = (
        select(LeaseTrainerRow)
        .where(
            LeaseTrainerRow.organization_id == context.organization_id,
            LeaseTrainerRow.lease_id == lease_id,
        )
        .order_by(LeaseTrainerRow.recorded_at, LeaseTrainerRow.leader_pid)
    )
    rows = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    return [_recorded(row) for row in rows]
