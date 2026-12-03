"""Durable, exclusive compute device leases (FTF-0803-P2; Sections 17, 18, 19, 65.1, 77.6).

The persistence behind the local_nvidia ComputeProvider's `provision`, `get_status` and
`terminate` (the training worker's local_nvidia provider calls it, through
`workers/training/device_lease_binding.py`; nothing in the web or API process does). Every call
runs in the caller's one tenant-scoped transaction (`tenant_scoped_session_for`), so a row of
another organization is invisible by row-level security and a missing lease and another
organization's lease are the same `lease_not_found`.

- `acquire_device_lease`: validates the request, then tries the eligible devices (real inventory
  supplied by the caller, free VRAM at least the request) in index order. Exclusivity is the
  database's, not this module's: the partial unique index `uq_compute_device_leases_active_device`
  refuses a second active lease on the same physical device whichever organization asks, so two
  concurrent callers can never both win. A device that loses the race is skipped; when none is
  left the refusal is `device_busy`. A holder that already holds an active lease replays it
  (same request) or is refused `holder_conflict` (different request): no second device is ever
  granted to the same holder.
- `get_device_lease`: the lease, or `lease_not_found`.
- `release_device_lease`: the one-way `active` -> `released` transition, by ONE conditional UPDATE
  that matches only an active lease of this organization AT the caller's holder and fencing epoch
  (FTF-0802-F1; the trigger in migration 0044 refuses every other change). A lease of another
  holder is `lease_holder_mismatch` and one at another epoch `stale_epoch`, whatever its state, so
  a stale or foreign caller can never release (or learn it could have released) someone else's
  lease. Otherwise whatever it does not match (already released, released concurrently) is a
  replay (`already_released`), never a second release time; an id that is not this organization's
  is `lease_not_found`.

FTF-0804-P3c (migration 0051_byoc_job_leases) adds the `byoc_kubernetes` provider's JOB leases to
the same table (one set of fencing rules): `acquire_job_lease`, `get_job_lease` and
`release_job_lease` record one active lease per Kubernetes Job (its resource id), replay-safe per
holder, with the epoch from the same sequence (never from the caller). The local functions above
read and release `local_nvidia` rows only and the BYOC ones `byoc_kubernetes` rows only: the other
provider's lease is `lease_not_found`, like another organization's.

Every refusal is a `DeviceLeaseError` whose text is its stable code only. A database error that is
not an exclusivity or idempotency race propagates as itself (Law 17). Audit rows are content-free
(ids, device index, epoch) and share the mutation's transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import BigInteger, DateTime, Integer, String, func, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, deferred, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext

__all__ = [
    "ACTIVE",
    "BYOC_PROVIDER",
    "ERROR_CODES",
    "PROVIDER",
    "RELEASED",
    "AcquiredLease",
    "ComputeDeviceLease",
    "DeviceCandidate",
    "DeviceLeaseActor",
    "DeviceLeaseError",
    "ReleasedLease",
    "acquire_device_lease",
    "acquire_job_lease",
    "find_job_lease",
    "list_active_job_leases",
    "get_device_lease",
    "get_job_lease",
    "release_device_lease",
    "release_job_lease",
]

PROVIDER: Final = "local_nvidia"
BYOC_PROVIDER: Final = "byoc_kubernetes"
_RESOURCE_ID: Final = re.compile(r"[\x21-\x7e]{1,128}")
_SCOPE_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_RESOURCE_INDEXES: Final = frozenset({"uq_compute_device_leases_active_resource"})
ACTIVE: Final = "active"
RELEASED: Final = "released"
_HOLDER_REF: Final = re.compile(r"[\x21-\x7e]{1,128}")
_DEVICE_UUID: Final = re.compile(r"[\x21-\x7e]{1,64}")
_MAX_CANDIDATES: Final = 64
_MAX_VRAM_BYTES: Final = 2**50
_DEVICE_INDEXES: Final = frozenset({"uq_compute_device_leases_active_device"})
_HOLDER_INDEXES: Final = frozenset({"uq_compute_device_leases_active_holder"})
_RESOURCE: Final = "compute_device_lease"

ERROR_CODES: Final[Mapping[str, str]] = {
    "invalid_request": "the holder reference, VRAM request or device list is malformed",
    "no_device_with_capacity": "no listed device is qualified with enough free VRAM",
    "device_busy": "every eligible device already carries an active lease",
    "holder_conflict": "the holder already holds an active lease for a different request",
    "lease_not_found": "no lease with that id exists for this organization",
    "lease_holder_mismatch": "the lease is held by another holder than the one releasing it",
    "stale_epoch": "the lease is at another fencing epoch than the one releasing it",
}


class DeviceLeaseError(Exception):
    """A refusal with a stable `code`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown device lease error code")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DeviceLeaseActor:
    """The worker's own identity, never a request body."""

    actor_type: str
    actor_id: str
    request_id: str


@dataclass(frozen=True)
class DeviceCandidate:
    """One device of the REAL inventory the provider just probed."""

    index: int
    name: str
    uuid: str
    memory_total_bytes: int
    memory_free_bytes: int


class ComputeDeviceLease(Base):
    """One device lease (`0044_compute_device_leases.py`)."""

    __tablename__ = "compute_device_leases"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    device_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    device_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    device_memory_total_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    holder_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 0054: where a BYOC Job lives (sha256: provider, kube-system UID, namespace); never rewritten.
    scope_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    min_vram_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fencing_epoch: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=func.nextval("compute_device_lease_epoch_seq")
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    # 0058 (FTF-0802-F1): the lease's own first-beat window, fixed at acquire (the acquiring
    # worker's heartbeat expiry; the database default 1800 when not given, so it is never written
    # as NULL). Deferred: no SELECT loads it unless asked for.
    first_beat_seconds: Mapped[int] = deferred(
        mapped_column(Integer, nullable=False, server_default="1800")
    )


@dataclass(frozen=True)
class AcquiredLease:
    lease: ComputeDeviceLease
    replayed: bool


@dataclass(frozen=True)
class ReleasedLease:
    lease: ComputeDeviceLease
    already_released: bool


def _is_int(value: object) -> bool:
    return type(value) is int


def _check_request(
    holder_ref: object, min_vram_bytes: object, candidates: object
) -> tuple[DeviceCandidate, ...]:
    if not isinstance(holder_ref, str) or _HOLDER_REF.fullmatch(holder_ref) is None:
        raise DeviceLeaseError("invalid_request")
    if not _is_int(min_vram_bytes) or not 0 < int(min_vram_bytes) <= _MAX_VRAM_BYTES:  # type: ignore[call-overload]
        raise DeviceLeaseError("invalid_request")
    if not isinstance(candidates, Sequence) or isinstance(candidates, str | bytes):
        raise DeviceLeaseError("invalid_request")
    if not 0 < len(candidates) <= _MAX_CANDIDATES:
        raise DeviceLeaseError("invalid_request")
    seen: set[str] = set()
    seen_index: set[int] = set()
    for candidate in candidates:
        if not isinstance(candidate, DeviceCandidate):
            raise DeviceLeaseError("invalid_request")
        if (
            not _is_int(candidate.index)
            or candidate.index < 0
            or not isinstance(candidate.name, str)
            or not 0 < len(candidate.name) <= 200
            or not isinstance(candidate.uuid, str)
            or _DEVICE_UUID.fullmatch(candidate.uuid) is None
            or not _is_int(candidate.memory_total_bytes)
            or not _is_int(candidate.memory_free_bytes)
            or not 0 <= candidate.memory_free_bytes <= candidate.memory_total_bytes
            or candidate.uuid in seen
            or candidate.index in seen_index
        ):
            raise DeviceLeaseError("invalid_request")
        seen.add(candidate.uuid)
        seen_index.add(candidate.index)
    return tuple(candidates)


def _find_active_for_holder(
    session: Session, context: TenantContext, holder_ref: str
) -> ComputeDeviceLease | None:
    statement = select(ComputeDeviceLease).filter_by(
        organization_id=context.organization_id, holder_ref=holder_ref, state=ACTIVE
    )
    found: ComputeDeviceLease | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


def _replay_or_conflict(existing: ComputeDeviceLease, min_vram_bytes: int) -> AcquiredLease:
    if existing.min_vram_bytes != min_vram_bytes:
        raise DeviceLeaseError("holder_conflict")
    return AcquiredLease(lease=existing, replayed=True)


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


FIRST_BEAT_BOUNDS: Final = (10, 1800)


def _window(first_beat_seconds: object) -> dict[str, int]:
    """The lease's first-beat window as INSERT values: none (the column default, 1800) or a
    whole number of seconds inside FIRST_BEAT_BOUNDS."""
    if first_beat_seconds is None:
        return {}
    low, high = FIRST_BEAT_BOUNDS
    if type(first_beat_seconds) is not int or not low <= first_beat_seconds <= high:
        raise DeviceLeaseError("invalid_request")
    return {"first_beat_seconds": first_beat_seconds}


def acquire_device_lease(
    session: Session,
    context: TenantContext,
    actor: DeviceLeaseActor,
    *,
    holder_ref: str,
    min_vram_bytes: int,
    candidates: Sequence[DeviceCandidate],
    first_beat_seconds: int | None = None,
) -> AcquiredLease:
    window = _window(first_beat_seconds)
    checked = _check_request(holder_ref, min_vram_bytes, candidates)
    existing = _find_active_for_holder(session, context, holder_ref)
    if existing is not None:
        return _replay_or_conflict(existing, min_vram_bytes)
    eligible = sorted(
        (
            c
            for c in checked
            if c.memory_total_bytes >= min_vram_bytes and c.memory_free_bytes >= min_vram_bytes
        ),
        key=lambda c: c.index,
    )
    if not eligible:
        raise DeviceLeaseError("no_device_with_capacity")
    for device in eligible:
        lease = ComputeDeviceLease(
            id=uuid.uuid4(),
            organization_id=context.organization_id,
            provider=PROVIDER,
            device_uuid=device.uuid,
            device_index=device.index,
            device_name=device.name,
            device_memory_total_bytes=device.memory_total_bytes,
            holder_ref=holder_ref,
            min_vram_bytes=min_vram_bytes,
            state=ACTIVE,
            created_by=actor.actor_id,
            **window,
        )
        try:
            with session.begin_nested():
                session.add(lease)
                session.flush()
        except IntegrityError as exc:
            name = _constraint(exc)
            if name in _DEVICE_INDEXES:
                device_lost = True
            elif name in _HOLDER_INDEXES:
                device_lost = False
            else:
                raise
            # Two concurrent calls for one holder collide on the device index first (the loser
            # waits for the winner's commit, then fails). Whatever index fired, the holder may
            # now hold a committed lease: that is a replay (or a conflict), not a busy device.
            raced = _find_active_for_holder(session, context, holder_ref)
            if raced is not None:
                return _replay_or_conflict(raced, min_vram_bytes)
            if not device_lost:
                raise
            continue
        write_audit_event(
            session,
            organization_id=context.organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action="compute_device_lease.acquire",
            resource_type=_RESOURCE,
            resource_id=str(lease.id),
            request_id=actor.request_id,
            details={
                "provider": PROVIDER,
                "device_index": lease.device_index,
                "fencing_epoch": lease.fencing_epoch,
            },
        )
        return AcquiredLease(lease=lease, replayed=False)
    raise DeviceLeaseError("device_busy")


def get_device_lease(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> ComputeDeviceLease:
    return _get_lease(session, context, lease_id, PROVIDER)


def _get_lease(
    session: Session, context: TenantContext, lease_id: uuid.UUID, provider: str
) -> ComputeDeviceLease:
    if not isinstance(lease_id, uuid.UUID):
        raise DeviceLeaseError("invalid_request")
    statement = select(ComputeDeviceLease).filter_by(
        organization_id=context.organization_id, provider=provider, id=lease_id
    )
    found: ComputeDeviceLease | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    if found is None:
        raise DeviceLeaseError("lease_not_found")
    return found


def release_device_lease(
    session: Session,
    context: TenantContext,
    actor: DeviceLeaseActor,
    lease_id: uuid.UUID,
    *,
    holder_ref: str,
    fencing_epoch: int,
) -> ReleasedLease:
    return _release_lease(
        session,
        context,
        actor,
        lease_id,
        PROVIDER,
        holder_ref=holder_ref,
        fencing_epoch=fencing_epoch,
    )


def _release_lease(
    session: Session,
    context: TenantContext,
    actor: DeviceLeaseActor,
    lease_id: uuid.UUID,
    provider: str,
    *,
    holder_ref: str,
    fencing_epoch: int,
) -> ReleasedLease:
    if (
        not isinstance(lease_id, uuid.UUID)
        or type(holder_ref) is not str
        or not holder_ref
        or not _is_int(fencing_epoch)
        or fencing_epoch < 1
    ):
        raise DeviceLeaseError("invalid_request")
    # One conditional UPDATE decides who released it: only an active lease of this organization at
    # the caller's holder and epoch matches, so a second (or concurrent) release matches nothing
    # and is a replay, and a foreign or stale caller matches nothing either (refused below).
    statement = (
        update(ComputeDeviceLease)
        .filter_by(
            organization_id=context.organization_id,
            provider=provider,
            id=lease_id,
            state=ACTIVE,
            holder_ref=holder_ref,
            fencing_epoch=fencing_epoch,
        )
        .values(state=RELEASED, released_at=func.now())
        .execution_options(synchronize_session=False)
    )
    result = execute_tenant_scoped(session, context.organization_id, statement)
    lease = _get_lease(session, context, lease_id, provider)
    session.refresh(lease)
    if lease.holder_ref != holder_ref:
        raise DeviceLeaseError("lease_holder_mismatch")
    if lease.fencing_epoch != fencing_epoch:
        raise DeviceLeaseError("stale_epoch")
    if result.rowcount != 1:
        return ReleasedLease(lease=lease, already_released=True)
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=_ACTIONS[provider] + ".release",
        resource_type=_RESOURCE,
        resource_id=str(lease.id),
        request_id=actor.request_id,
        details=_audit_details(lease),
    )
    return ReleasedLease(lease=lease, already_released=False)


_ACTIONS: Final[Mapping[str, str]] = {
    PROVIDER: "compute_device_lease",
    BYOC_PROVIDER: "compute_job_lease",
}


def _audit_details(lease: ComputeDeviceLease) -> dict[str, object]:
    """Content-free: the provider, the device index (local leases only) and the epoch."""
    if (lease.provider,) == (PROVIDER,):
        return {
            "provider": PROVIDER,
            "device_index": lease.device_index,
            "fencing_epoch": lease.fencing_epoch,
        }
    return {"provider": lease.provider, "fencing_epoch": lease.fencing_epoch}


def _check_job(holder_ref: object, resource_id: object, scope_digest: object) -> None:
    if not isinstance(holder_ref, str) or _HOLDER_REF.fullmatch(holder_ref) is None:
        raise DeviceLeaseError("invalid_request")
    if not isinstance(resource_id, str) or _RESOURCE_ID.fullmatch(resource_id) is None:
        raise DeviceLeaseError("invalid_request")
    if scope_digest is not None and (
        not isinstance(scope_digest, str) or _SCOPE_DIGEST.fullmatch(scope_digest) is None
    ):
        raise DeviceLeaseError("invalid_request")


def _job_replay(
    existing: ComputeDeviceLease, resource_id: str, scope_digest: str | None
) -> AcquiredLease:
    # A replay is the same Job in the same scope; the stored scope is never rewritten.
    if (existing.provider, existing.resource_id, existing.scope_digest) != (
        BYOC_PROVIDER,
        resource_id,
        scope_digest,
    ):
        raise DeviceLeaseError("holder_conflict")
    return AcquiredLease(lease=existing, replayed=True)


def acquire_job_lease(
    session: Session,
    context: TenantContext,
    actor: DeviceLeaseActor,
    *,
    holder_ref: str,
    resource_id: str,
    scope_digest: str | None = None,
    first_beat_seconds: int | None = None,
) -> AcquiredLease:
    """One active `byoc_kubernetes` lease for one Kubernetes Job (its resource id). The same holder
    asking again for the same Job replays it; for another Job, or holding a local device lease, it
    is `holder_conflict`, and so is a Job already leased to another holder. The fencing
    epoch comes from the sequence default only: nothing here can set it.

    `scope_digest` (0054) is where the Job lives, written in the same INSERT. The worker binding
    always passes it; a row without one is unverified and verified termination fails closed on
    it. A replay in another scope is `holder_conflict`."""
    window = _window(first_beat_seconds)
    _check_job(holder_ref, resource_id, scope_digest)
    existing = _find_active_for_holder(session, context, holder_ref)
    if existing is not None:
        return _job_replay(existing, resource_id, scope_digest)
    lease = ComputeDeviceLease(
        id=uuid.uuid4(),
        organization_id=context.organization_id,
        provider=BYOC_PROVIDER,
        holder_ref=holder_ref,
        resource_id=resource_id,
        scope_digest=scope_digest,
        state=ACTIVE,
        created_by=actor.actor_id,
        **window,
    )
    try:
        with session.begin_nested():
            session.add(lease)
            session.flush()
    except IntegrityError as exc:
        name = _constraint(exc)
        if not {name} & (_HOLDER_INDEXES | _RESOURCE_INDEXES):
            raise
        raced = _find_active_for_holder(session, context, holder_ref)
        if raced is not None:
            return _job_replay(raced, resource_id, scope_digest)
        raise DeviceLeaseError("holder_conflict") from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=_ACTIONS[BYOC_PROVIDER] + ".acquire",
        resource_type=_RESOURCE,
        resource_id=str(lease.id),
        request_id=actor.request_id,
        details=_audit_details(lease),
    )
    return AcquiredLease(lease=lease, replayed=False)


def get_job_lease(
    session: Session, context: TenantContext, lease_id: uuid.UUID
) -> ComputeDeviceLease:
    return _get_lease(session, context, lease_id, BYOC_PROVIDER)


def release_job_lease(
    session: Session,
    context: TenantContext,
    actor: DeviceLeaseActor,
    lease_id: uuid.UUID,
    *,
    holder_ref: str,
    fencing_epoch: int,
) -> ReleasedLease:
    return _release_lease(
        session,
        context,
        actor,
        lease_id,
        BYOC_PROVIDER,
        holder_ref=holder_ref,
        fencing_epoch=fencing_epoch,
    )


def find_job_lease(
    session: Session, context: TenantContext, resource_id: str
) -> ComputeDeviceLease | None:
    """The `byoc_kubernetes` lease of one Job (its resource id) in this organization, or None
    (FTF-0808-P2-F1: the shared, authoritative answer to "does this Job's lease still hold")."""
    if not isinstance(resource_id, str) or _RESOURCE_ID.fullmatch(resource_id) is None:
        raise DeviceLeaseError("invalid_request")
    statement = (
        select(ComputeDeviceLease)
        .filter_by(
            organization_id=context.organization_id,
            provider=BYOC_PROVIDER,
            resource_id=resource_id,
        )
        # The epoch sequence is strictly increasing; acquired_at ties inside one transaction.
        .order_by(ComputeDeviceLease.fencing_epoch.desc())
    )
    found: ComputeDeviceLease | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


MAX_LISTED_JOB_LEASES: Final = 500


def list_active_job_leases(session: Session, context: TenantContext) -> list[ComputeDeviceLease]:
    """FTF-0809: this organization's active `byoc_kubernetes` leases, oldest first, at most
    `MAX_LISTED_JOB_LEASES` + 1 (the caller refuses a cut list). Read-only; row-level security
    decides what is visible, exactly as for every other read here."""
    statement = (
        select(ComputeDeviceLease)
        .filter_by(organization_id=context.organization_id, provider=BYOC_PROVIDER, state=ACTIVE)
        .order_by(ComputeDeviceLease.fencing_epoch)
        .limit(MAX_LISTED_JOB_LEASES + 1)
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())


def list_active_device_leases(session: Session, context: TenantContext) -> list[ComputeDeviceLease]:
    """FTF-0809-P3: this organization's active `local_nvidia` leases, oldest first, at most
    `MAX_LISTED_JOB_LEASES` + 1 (the caller refuses a cut list). Read-only under the same
    row-level security as every other read here; no policy is added or widened."""
    statement = (
        select(ComputeDeviceLease)
        .filter_by(organization_id=context.organization_id, provider=PROVIDER, state=ACTIVE)
        .order_by(ComputeDeviceLease.fencing_epoch)
        .limit(MAX_LISTED_JOB_LEASES + 1)
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())
