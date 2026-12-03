"""Worker heartbeats on compute leases, and the reap claim of a lease that stopped beating
(FTF-0802; Sections 18-20, 65.2, 70.2; migration `compute_lease_heartbeats`).

The training worker reaches this module the way it reaches the lease store (FTF-0803-P2): one
tenant-scoped app-role session per call (`tenant_scoped_session_for`), no worker-to-API network
path (that path is FTF-0801's). Row-level security decides what a lease id can see; a lease of
another organization and a lease that does not exist are the same `lease_not_found`.

- `HeartbeatSettings`: the server's interval and expiry (defaults 30 s and 90 s, i.e. three missed
  beats), read from the deployment's environment and refused unless both are whole seconds inside
  fixed bounds and the expiry is at least twice the interval. Nothing the worker sends sets them.
- `record_heartbeat`: verifies the signed message (`packages.component_contracts.lease_heartbeat`)
  with the server key, then accepts it only for an active lease of this organization at exactly
  the message's provider, holder and fencing epoch, from the worker that started beating it, with
  a higher sequence number, while the lease is not yet expired and the message itself is still
  valid. The expiry is computed by the database (`now()` plus the server setting); the migration's
  trigger enforces every rule again, so a caller that skips this module gains nothing.
- `expired_leases` / `unbeaten_leases`: what has stopped beating (read-only).
- `claim_reap`: the one transition a reaper may make, on an EXPIRED, unclaimed heartbeat of an
  active lease. A beat and a claim of the same lease serialize on the row lock: exactly one takes
  effect. The claim terminates nothing itself; the caller hands the claimed lease to FTF-0808's
  verified termination (never a direct release, so an open charge is never dropped silently).

Every refusal is a `LeaseHeartbeatError` whose text is its stable code only. A database fault that
is not one of the trigger's refusals propagates as itself (Law 17). Audit rows are content-free.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from packages.component_contracts.lease_heartbeat import (
    HeartbeatError,
    LeaseHeartbeat,
    verify_heartbeat,
)
from sqlalchemy import BigInteger, DateTime, Integer, String, func, or_, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.device_lease_store import ACTIVE, ComputeDeviceLease, DeviceLeaseActor
from app.db.tenant_context import TenantContext

__all__ = [
    "DEFAULT_EXPIRY_SECONDS",
    "DEFAULT_INTERVAL_SECONDS",
    "ERROR_CODES",
    "EXPIRY_ENV",
    "INTERVAL_ENV",
    "AcceptedHeartbeat",
    "ExpiredLease",
    "HeartbeatSettings",
    "LeaseHeartbeatError",
    "LeaseHeartbeatRow",
    "LeaseFacts",
    "claim_reap",
    "expired_leases",
    "lease_binding",
    "lease_facts",
    "record_heartbeat",
    "unbeaten_leases",
]

INTERVAL_ENV: Final = "SOVRA_HEARTBEAT_INTERVAL_SECONDS"
EXPIRY_ENV: Final = "SOVRA_HEARTBEAT_EXPIRY_SECONDS"
DEFAULT_INTERVAL_SECONDS: Final = 30
DEFAULT_EXPIRY_SECONDS: Final = 90
INTERVAL_BOUNDS: Final = (5, 300)
EXPIRY_BOUNDS: Final = (10, 1800)
_RESOURCE: Final = "compute_lease_heartbeat"
_LIVE: Final = (ACTIVE,)
_REQUEST_ID: Final = re.compile(r"[\x21-\x7e]{1,128}")
_TRIGGER_CODE: Final = re.compile(r"lease_heartbeat_([a-z_]+)")
_TRIGGER_CODES: Final = frozenset(
    {
        "lease_not_found",
        "lease_not_active",
        "stale_epoch",
        "immutable",
        "expired",
        "stale_seq",
        "reaped",
        "not_expired",
    }
)

ERROR_CODES: Final[Mapping[str, str]] = {
    "invalid_heartbeat_settings": "the server's heartbeat interval or expiry is out of bounds",
    "malformed_heartbeat": "the heartbeat is not a well-formed, bounded, signed message",
    "bad_signature": "the heartbeat's signature does not verify for its lease and epoch",
    "key_not_configured": "no usable server identity key is configured",
    "beat_expired": "the heartbeat message itself is past its valid_until",
    "lease_not_found": "no lease with that id exists for this organization",
    "lease_not_active": "the lease is released; it cannot be renewed",
    "stale_epoch": "the lease is held at another fencing epoch, holder or provider",
    "worker_mismatch": "another worker beats this lease",
    "lease_expired": "the lease stopped beating; a late beat cannot revive it",
    "stale_seq": "a beat with this or a higher sequence number was already accepted",
    "lease_reaped": "the lease was claimed for reaping; no beat is accepted any more",
    "not_expired": "the lease is still beating; it cannot be reaped",
    "invalid_request": "the reap request is malformed",
}


class LeaseHeartbeatError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _fail(code: str) -> LeaseHeartbeatError:
    return LeaseHeartbeatError(code)


def _whole(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", text):
        raise _fail("invalid_heartbeat_settings")
    return int(text)


@dataclass(frozen=True)
class HeartbeatSettings:
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    expiry_seconds: int = DEFAULT_EXPIRY_SECONDS

    def __post_init__(self) -> None:
        interval, expiry = self.interval_seconds, self.expiry_seconds
        low_i, high_i = INTERVAL_BOUNDS
        low_e, high_e = EXPIRY_BOUNDS
        if (
            type(interval) is not int
            or type(expiry) is not int
            or not low_i <= interval <= high_i
            or not low_e <= expiry <= high_e
            or expiry < 2 * interval
        ):
            raise _fail("invalid_heartbeat_settings")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> HeartbeatSettings:
        interval = environ.get(INTERVAL_ENV)
        expiry = environ.get(EXPIRY_ENV)
        return cls(
            interval_seconds=DEFAULT_INTERVAL_SECONDS if interval is None else _whole(interval),
            expiry_seconds=DEFAULT_EXPIRY_SECONDS if expiry is None else _whole(expiry),
        )


class LeaseHeartbeatRow(Base):
    """One lease's last accepted heartbeat (migration `compute_lease_heartbeats`)."""

    __tablename__ = "compute_lease_heartbeats"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # FTF-0809-P2 (0057): the eight beat columns are NULL only on a claim row of a lease that never
    # beat. This module never builds one, and every path that reads a row here refuses a reaped
    # row before reading them, so their Python types stay those of a beat row.
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=True)
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    holder_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    fencing_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=True)
    last_state: Mapped[str] = mapped_column(String(16), nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    expiry_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    beat_sha256: Mapped[str] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reaped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reap_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


@dataclass(frozen=True)
class AcceptedHeartbeat:
    lease_id: str
    seq: int
    expires_at: datetime
    interval_seconds: int
    first: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "ACCEPTED",
            "lease_id": self.lease_id,
            "seq": self.seq,
            "expires_at": self.expires_at.isoformat(),
            "interval_seconds": self.interval_seconds,
            "first": self.first,
        }


@dataclass(frozen=True)
class ExpiredLease:
    """A lease that stopped beating, with what FTF-0808's termination request needs."""

    lease_id: str
    project_id: str
    job_id: str
    provider: str
    holder_ref: str
    fencing_epoch: int
    expires_at: datetime
    # The provider's own id of the leased resource (the BYOC Job's lease id); None for a device.
    resource_id: str | None
    # True when an earlier reap already claimed it and the lease is still active (its verified
    # termination did not finish): the termination is re-driven, the claim is not repeated.
    claimed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "lease_id": self.lease_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
            "provider": self.provider,
            "fencing_epoch": self.fencing_epoch,
            "expires_at": self.expires_at.isoformat(),
            "resource_id": self.resource_id,
            "claimed": self.claimed,
        }


@dataclass(frozen=True)
class LeaseFacts:
    """What a beat is built from: the lease's provider, holder, epoch and resource, as stored."""

    lease_id: str
    provider: str
    holder_ref: str
    fencing_epoch: int
    resource_id: str | None
    state: str


def _db_now(session: Session, context: TenantContext) -> datetime:
    now: datetime = execute_tenant_scoped(
        session, context.organization_id, select(func.now())
    ).scalar_one()
    return now


def _trigger_refusal(exc: DBAPIError) -> LeaseHeartbeatError | None:
    match = _TRIGGER_CODE.search(str(exc.orig))
    if match is None or match.group(1) not in _TRIGGER_CODES:
        return None
    code = match.group(1)
    renamed = {"expired": "lease_expired", "reaped": "lease_reaped", "immutable": "worker_mismatch"}
    return _fail(renamed.get(code, code))


def _write(session: Session, row: LeaseHeartbeatRow | None = None) -> None:
    """Flush inside a savepoint so a refusal leaves the transaction usable."""
    try:
        with session.begin_nested():
            if row is not None:
                session.add(row)
            session.flush()
    except DBAPIError as exc:
        refusal = _trigger_refusal(exc)
        if refusal is None:
            raise
        raise refusal from None


def _lease(session: Session, context: TenantContext, lease_id: uuid.UUID) -> ComputeDeviceLease:
    statement: Any = select(ComputeDeviceLease).where(
        ComputeDeviceLease.organization_id == context.organization_id,
        ComputeDeviceLease.id == lease_id,
    )
    lease = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    if lease is None:
        raise _fail("lease_not_found")
    return lease


def lease_facts(session: Session, context: TenantContext, lease_id: uuid.UUID) -> LeaseFacts:
    """The stored lease (any provider) of this organization, or `lease_not_found`."""
    if not isinstance(lease_id, uuid.UUID):
        raise _fail("lease_not_found")
    lease = _lease(session, context, lease_id)
    return LeaseFacts(
        lease_id=str(lease.id),
        provider=lease.provider,
        holder_ref=lease.holder_ref,
        fencing_epoch=lease.fencing_epoch,
        resource_id=lease.resource_id,
        state=lease.state,
    )


def lease_binding(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> tuple[str, str, str] | None:
    """The (project, job, worker) a lease's first accepted beat bound it to, read only; None for a
    lease of this organization that never beat (or whose only row is an unbeaten-lease claim).
    FTF-R003-P4 compares it before anything else about the lease is answered."""
    if not isinstance(lease_id, uuid.UUID):
        return None
    statement: Any = select(
        LeaseHeartbeatRow.project_id, LeaseHeartbeatRow.job_id, LeaseHeartbeatRow.worker_id
    ).where(
        LeaseHeartbeatRow.organization_id == context.organization_id,
        LeaseHeartbeatRow.lease_id == lease_id,
    )
    row = execute_tenant_scoped(session, context.organization_id, statement).first()
    if row is None or row[1] is None:
        return None
    return (str(row[0]), str(row[1]), str(row[2]))


def _locked_row(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> LeaseHeartbeatRow | None:
    statement: Any = (
        select(LeaseHeartbeatRow)
        .where(
            LeaseHeartbeatRow.organization_id == context.organization_id,
            LeaseHeartbeatRow.lease_id == lease_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row: LeaseHeartbeatRow | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return row


def _check_lease(lease: ComputeDeviceLease, beat: LeaseHeartbeat) -> None:
    if lease.state not in _LIVE:
        raise _fail("lease_not_active")
    if (lease.provider, lease.holder_ref, lease.fencing_epoch) != (
        beat.provider,
        beat.holder_ref,
        beat.fencing_epoch,
    ):
        raise _fail("stale_epoch")


def _apply(row: LeaseHeartbeatRow, beat: LeaseHeartbeat, digest: str, s: HeartbeatSettings) -> None:
    row.seq = beat.seq
    row.last_state = beat.last_state
    row.sent_at = beat.sent_at
    row.valid_until = beat.valid_until
    row.interval_seconds = s.interval_seconds
    row.expiry_seconds = s.expiry_seconds
    row.beat_sha256 = digest


def _check_update(row: LeaseHeartbeatRow, beat: LeaseHeartbeat, now: datetime) -> None:
    if row.reaped_at is not None:
        raise _fail("lease_reaped")
    if (row.worker_id, row.project_id, row.job_id) != (
        beat.worker_id,
        beat.project_id,
        beat.job_id,
    ):
        raise _fail("worker_mismatch")
    if now >= row.expires_at:
        raise _fail("lease_expired")
    if beat.seq <= row.seq:
        raise _fail("stale_seq")


def record_heartbeat(
    session: Session,
    context: TenantContext,
    token: str,
    *,
    server_key: bytes,
    settings: HeartbeatSettings,
    actor: DeviceLeaseActor,
) -> AcceptedHeartbeat:
    """Accept one signed beat for the caller's own lease, or refuse with a stable code."""
    if type(settings) is not HeartbeatSettings:
        raise _fail("invalid_heartbeat_settings")
    try:
        beat = verify_heartbeat(token, server_key)
    except HeartbeatError as refused:
        raise _fail(refused.code) from None
    if beat.organization_id != context.organization_id:
        # A validly signed beat of another tenant answers exactly like an unknown lease.
        raise _fail("lease_not_found")
    lease = _lease(session, context, beat.lease_id)
    now = _db_now(session, context)
    if now >= beat.valid_until:
        raise _fail("beat_expired")
    _check_lease(lease, beat)
    digest = hashlib.sha256(token.encode()).hexdigest()
    row = _locked_row(session, context, beat.lease_id)
    first = row is None
    if row is None:
        row = LeaseHeartbeatRow(
            lease_id=beat.lease_id,
            organization_id=context.organization_id,
            project_id=beat.project_id,
            job_id=beat.job_id,
            provider=beat.provider,
            holder_ref=beat.holder_ref,
            fencing_epoch=beat.fencing_epoch,
            worker_id=beat.worker_id,
        )
        _apply(row, beat, digest, settings)
        try:
            _write(session, row)
        except IntegrityError:
            # A concurrent first beat of the same lease won the insert: judge this one against it.
            if row in session:
                session.expunge(row)
            first = False
            row = _locked_row(session, context, beat.lease_id)
            if row is None:
                raise
    if not first:
        assert row is not None
        _check_update(row, beat, now)
        _apply(row, beat, digest, settings)
        _write(session)
    session.refresh(row)
    if first:
        write_audit_event(
            session,
            organization_id=context.organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action="compute_lease_heartbeat.start",
            resource_type=_RESOURCE,
            resource_id=str(beat.lease_id),
            request_id=actor.request_id,
            details={
                "provider": beat.provider,
                "job_id": str(beat.job_id),
                "fencing_epoch": beat.fencing_epoch,
                "interval_seconds": settings.interval_seconds,
                "expiry_seconds": settings.expiry_seconds,
            },
        )
    return AcceptedHeartbeat(
        lease_id=str(beat.lease_id),
        seq=row.seq,
        expires_at=row.expires_at,
        interval_seconds=row.interval_seconds,
        first=first,
    )


def _expired(row: LeaseHeartbeatRow, resource_id: str | None) -> ExpiredLease:
    return ExpiredLease(
        lease_id=str(row.lease_id),
        project_id=str(row.project_id),
        job_id=str(row.job_id),
        provider=row.provider,
        holder_ref=row.holder_ref,
        fencing_epoch=row.fencing_epoch,
        expires_at=row.expires_at,
        resource_id=resource_id,
        claimed=row.reaped_at is not None,
    )


def expired_leases(
    session: Session, context: TenantContext, *, provider: str
) -> list[ExpiredLease]:
    """Active leases of this organization and provider that stopped beating: expired for a further
    grace of one interval (FTF-0802-F1; the 0058 trigger enforces the same) and unclaimed, or
    claimed by an earlier reap whose termination has not released them yet."""
    statement: Any = (
        select(LeaseHeartbeatRow, ComputeDeviceLease.resource_id)
        .join(ComputeDeviceLease, ComputeDeviceLease.id == LeaseHeartbeatRow.lease_id)
        .where(
            LeaseHeartbeatRow.organization_id == context.organization_id,
            ComputeDeviceLease.organization_id == context.organization_id,
            ComputeDeviceLease.state.in_(_LIVE),
            LeaseHeartbeatRow.provider == provider,
            # FTF-0809-P2: a claim row of a lease that never beat is the orphan sweep's to drive.
            LeaseHeartbeatRow.job_id.is_not(None),
            or_(
                LeaseHeartbeatRow.reaped_at.is_not(None),
                LeaseHeartbeatRow.expires_at
                + func.make_interval(0, 0, 0, 0, 0, 0, LeaseHeartbeatRow.interval_seconds)
                <= func.now(),
            ),
        )
        .order_by(LeaseHeartbeatRow.expires_at, LeaseHeartbeatRow.lease_id)
    )
    rows = execute_tenant_scoped(session, context.organization_id, statement).all()
    return [_expired(row, resource_id) for row, resource_id in rows]


def unbeaten_leases(
    session: Session, context: TenantContext, *, provider: str, settings: HeartbeatSettings
) -> list[str]:
    """Active leases that never beat and are past their first-beat window plus the reap grace of
    one interval (reported only: with no beat there is no job identity to terminate under;
    FTF-0809's sweep owns them, and the 0058 trigger refuses its claim before the same point)."""
    statement: Any = (
        select(ComputeDeviceLease.id)
        .outerjoin(LeaseHeartbeatRow, LeaseHeartbeatRow.lease_id == ComputeDeviceLease.id)
        .where(
            ComputeDeviceLease.organization_id == context.organization_id,
            ComputeDeviceLease.provider == provider,
            ComputeDeviceLease.state.in_(_LIVE),
            LeaseHeartbeatRow.lease_id.is_(None),
            ComputeDeviceLease.acquired_at
            + func.make_interval(
                0, 0, 0, 0, 0, 0, settings.expiry_seconds + settings.interval_seconds
            )
            <= func.now(),
        )
        .order_by(ComputeDeviceLease.id)
    )
    ids = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    return [str(i) for i in ids]


def lease_reap_due(
    session: Session, context: TenantContext, lease_id: uuid.UUID, *, settings: HeartbeatSettings
) -> bool:
    """FTF-0802-F1: whether the lease is past its expiry plus the reap grace of one interval, by
    the database's clock: a beaten lease by its own row (`expires_at + interval_seconds`), a lease
    that never beat by its OWN first-beat window, fixed at acquire (`acquired_at +
    first_beat_seconds`, 0058), plus the server's interval. A lease that is not this
    organization's is `lease_not_found`."""
    if not isinstance(lease_id, uuid.UUID):
        raise _fail("invalid_request")
    window = func.make_interval(
        0, 0, 0, 0, 0, 0, ComputeDeviceLease.first_beat_seconds + settings.interval_seconds
    )
    beaten = LeaseHeartbeatRow.expires_at + func.make_interval(
        0, 0, 0, 0, 0, 0, LeaseHeartbeatRow.interval_seconds
    )
    statement: Any = (
        select(func.now() >= func.coalesce(beaten, ComputeDeviceLease.acquired_at + window))
        .select_from(ComputeDeviceLease)
        .outerjoin(LeaseHeartbeatRow, LeaseHeartbeatRow.lease_id == ComputeDeviceLease.id)
        .where(
            ComputeDeviceLease.organization_id == context.organization_id,
            ComputeDeviceLease.id == lease_id,
        )
    )
    due = execute_tenant_scoped(session, context.organization_id, statement).scalar_one_or_none()
    if due is None:
        raise _fail("lease_not_found")
    return bool(due)


def claim_reap(
    session: Session,
    context: TenantContext,
    lease_id: uuid.UUID,
    *,
    provider: str,
    actor: DeviceLeaseActor,
) -> ExpiredLease:
    """Claim one expired lease for verified termination; a still-beating lease is `not_expired`."""
    if not isinstance(lease_id, uuid.UUID) or not _REQUEST_ID.fullmatch(actor.request_id):
        raise _fail("invalid_request")
    row = _locked_row(session, context, lease_id)
    if row is None or row.provider != provider:
        # Unknown, another tenant's (row-level security) and another provider's read the same.
        raise _fail("lease_not_found")
    if row.reaped_at is not None:
        raise _fail("lease_reaped")
    row.reap_request_id = actor.request_id
    row.reaped_at = _db_now(session, context)  # the trigger sets the database's own time
    _write(session)
    session.refresh(row)
    lease = _lease(session, context, row.lease_id)
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="compute_lease_heartbeat.reap",
        resource_type=_RESOURCE,
        resource_id=str(row.lease_id),
        request_id=actor.request_id,
        details={
            "provider": row.provider,
            "job_id": str(row.job_id),
            "fencing_epoch": row.fencing_epoch,
        },
    )
    return _expired(row, lease.resource_id)
