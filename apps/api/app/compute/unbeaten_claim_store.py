"""The reap claim of a lease that never beat (FTF-0809-P2; migration 0057; Sections 70.2-70.3).

FTF-0802's `unbeaten_leases` lists the active leases of one organization and provider that never
beat and are past their first-beat window. `claim_unbeaten` claims ONE of them for the orphan
sweep by INSERTING a claim row into `compute_lease_heartbeats` (no beat columns, `reaped_at` set by
the trigger). The table's primary key on `lease_id` serializes the claim with a worker's in-flight
first beat: whichever commits first wins.

- The claim won: the lease is the sweep's to terminate through FTF-0808 (it stays ACTIVE until
  that verified termination releases it; a late first beat now meets the claim row and is refused
  as `lease_reaped`).
- A beat (or an earlier claim) won: `lease_has_heartbeat`; the lease is left alone.
- The trigger refuses a lease that is released (`lease_not_active`), not yet past its first-beat
  window (`not_expired`), or whose provider, holder or epoch differ (`stale_epoch`).

The first-beat window has ONE definition here: the server's `HeartbeatSettings.expiry_seconds`.
`unbeaten_leases` lists with it, and `claim_unbeaten` writes that same value into the claim row,
where the 0057 trigger checks it against the database clock (`acquired_at + expiry_seconds`; the
0056 CHECK bounds it to 10-1800 s). The caller never chooses it.

`claimed_unbeaten` lists this organization's claim rows whose lease is still active: the sweep
re-drives them every pass (FTF-0802's reaper never takes a claim row: it has no beat to terminate
under). Every call runs in the caller's one tenant-scoped transaction; another organization's
lease reads as `lease_not_found` (row-level security). Every refusal is an `UnbeatenClaimError`
whose text is its stable code only; any other database error propagates (Law 17).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.auth.audit_event_writer import write_audit_event
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.device_lease_store import ComputeDeviceLease, DeviceLeaseActor
from app.compute.lease_heartbeat_store import HeartbeatSettings, LeaseHeartbeatRow
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "ClaimedLease",
    "UnbeatenClaimError",
    "claim_unbeaten",
    "claimed_unbeaten",
]

PROVIDERS: Final = ("local_nvidia", "byoc_kubernetes")
_REQUEST_ID: Final = re.compile(r"[\x21-\x7e]{1,128}")
_TRIGGER_CODE: Final = re.compile(r"lease_heartbeat_([a-z_]+)")
# The trigger's refusals a claim can meet, and the stable code each becomes.
_TRIGGER: Final[Mapping[str, str]] = {
    "lease_not_found": "lease_not_found",
    "lease_not_active": "lease_not_active",
    "stale_epoch": "stale_epoch",
    "not_expired": "not_expired",
}
_RESOURCE: Final = "compute_lease_heartbeat"
_PRIMARY_KEY: Final = "compute_lease_heartbeats_pkey"

ERROR_CODES: Final[Mapping[str, str]] = {
    "invalid_request": "the claim request is malformed",
    "lease_not_found": "no lease with that id exists for this organization and provider",
    "lease_not_active": "the lease is released; there is nothing to claim",
    "stale_epoch": "the lease is held at another holder, epoch or provider",
    "not_expired": "the lease is still inside its first-beat window",
    "lease_has_heartbeat": "the lease has a heartbeat (or claim) row: a beat won, it is not ours",
}


class UnbeatenClaimError(Exception):
    """A refusal with a stable `code`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if ERROR_CODES.get(code) is None:
            raise ValueError("unknown unbeaten claim error code")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ClaimedLease:
    """A claimed lease that never beat, with what FTF-0808's local termination needs."""

    lease_id: str
    provider: str
    holder_ref: str
    fencing_epoch: int

    def to_dict(self) -> dict[str, object]:
        return {
            "lease_id": self.lease_id,
            "provider": self.provider,
            "fencing_epoch": self.fencing_epoch,
        }


def _lease(session: Session, context: TenantContext, lease_id: uuid.UUID) -> ComputeDeviceLease:
    statement: Any = select(ComputeDeviceLease).where(
        ComputeDeviceLease.organization_id == context.organization_id,
        ComputeDeviceLease.id == lease_id,
    )
    lease = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    if lease is None:
        raise UnbeatenClaimError("lease_not_found")
    return lease


def claim_unbeaten(
    session: Session,
    context: TenantContext,
    lease_id: uuid.UUID,
    *,
    provider: str,
    settings: HeartbeatSettings,
    actor: DeviceLeaseActor,
) -> ClaimedLease:
    """Claim one never-beaten lease for the orphan sweep, or refuse with a stable code."""
    if (
        not isinstance(lease_id, uuid.UUID)
        or PROVIDERS.count(provider) != 1
        or type(settings) is not HeartbeatSettings
        or not isinstance(actor, DeviceLeaseActor)
        or _REQUEST_ID.fullmatch(actor.request_id) is None
    ):
        raise UnbeatenClaimError("invalid_request")
    lease = _lease(session, context, lease_id)
    if (lease.provider,) != (provider,):
        raise UnbeatenClaimError("lease_not_found")
    row = LeaseHeartbeatRow(
        lease_id=lease.id,
        organization_id=context.organization_id,
        provider=lease.provider,
        holder_ref=lease.holder_ref,
        fencing_epoch=lease.fencing_epoch,
        interval_seconds=settings.interval_seconds,
        expiry_seconds=settings.expiry_seconds,
        reap_request_id=actor.request_id,
        # A claim; the trigger replaces the value with the database's own time.
        reaped_at=_db_now(session),
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError as exc:
        if row in session:
            session.expunge(row)
        refusal = _refusal(exc)
        if refusal is not None:
            raise refusal from None
        if (_constraint(exc),) == (_PRIMARY_KEY,):
            # A first beat (or another claim) of this lease committed first.
            raise UnbeatenClaimError("lease_has_heartbeat") from None
        raise
    except DBAPIError as exc:
        if row in session:
            session.expunge(row)
        refusal = _refusal(exc)
        if refusal is None:
            raise
        raise refusal from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="compute_lease_heartbeat.claim_unbeaten",
        resource_type=_RESOURCE,
        resource_id=str(lease.id),
        request_id=actor.request_id,
        details={"provider": lease.provider, "fencing_epoch": lease.fencing_epoch},
    )
    return ClaimedLease(
        lease_id=str(lease.id),
        provider=lease.provider,
        holder_ref=lease.holder_ref,
        fencing_epoch=lease.fencing_epoch,
    )


def claimed_unbeaten(
    session: Session, context: TenantContext, *, provider: str
) -> list[ClaimedLease]:
    """This organization's claim rows (no beat) whose lease is still active, oldest first."""
    if PROVIDERS.count(provider) != 1:
        raise UnbeatenClaimError("invalid_request")
    statement: Any = (
        select(ComputeDeviceLease)
        .filter_by(provider=provider, state="active")
        .join(LeaseHeartbeatRow, LeaseHeartbeatRow.lease_id == ComputeDeviceLease.id)
        .where(
            ComputeDeviceLease.organization_id == context.organization_id,
            LeaseHeartbeatRow.organization_id == context.organization_id,
            LeaseHeartbeatRow.job_id.is_(None),
            LeaseHeartbeatRow.reaped_at.is_not(None),
        )
        .order_by(LeaseHeartbeatRow.reaped_at, LeaseHeartbeatRow.lease_id)
    )
    leases = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    return [
        ClaimedLease(
            lease_id=str(lease.id),
            provider=lease.provider,
            holder_ref=lease.holder_ref,
            fencing_epoch=lease.fencing_epoch,
        )
        for lease in leases
    ]


def _db_now(session: Session) -> Any:
    return session.execute(select(func.now())).scalar_one()


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


def _refusal(exc: DBAPIError) -> UnbeatenClaimError | None:
    match = _TRIGGER_CODE.search(str(exc.orig))
    if match is None:
        return None
    code = _TRIGGER.get(match.group(1))
    return None if code is None else UnbeatenClaimError(code)
