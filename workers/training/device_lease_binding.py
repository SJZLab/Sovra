"""Binds the local_nvidia provider's `LeaseStore` port to the durable tenant-scoped store
(FTF-0803-P2; `app.compute.device_lease_store`, migration 0043).

One `SqlLeaseStore` serves one organization: every call opens its own `tenant_scoped_session_for`
unit of work (the tenant GUC is set before the first statement, committed or rolled back on exit),
so row-level security, not this module, decides what a lease id can see. A store refusal becomes
the port's `LeaseStoreRefused` with the same code; anything else (a database fault) propagates
untouched. The worker connects as the restricted `sovra_app` role, never the migration owner.

`from_environment` is the worker entry's constructor: `SOVRA_DATABASE_URL` is the app-role URL the
API process uses too. Importing this module needs `apps/api` on `sys.path` (the same way the
evaluation worker reaches `app.*`); `workers.training.__main__` adds it for the lease commands only,
so `compute-inventory` and `validate-environment` keep working without it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.compute.device_lease_store import (
    MAX_LISTED_JOB_LEASES,
    ComputeDeviceLease,
    DeviceCandidate,
    DeviceLeaseActor,
    DeviceLeaseError,
    acquire_device_lease,
    acquire_job_lease,
    find_job_lease,
    get_device_lease,
    get_job_lease,
    list_active_device_leases,
    list_active_job_leases,
    release_device_lease,
    release_job_lease,
)
from app.compute.lease_heartbeat_store import HeartbeatSettings, LeaseHeartbeatError
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.byoc_kubernetes_provider import JobLeaseRow
from workers.training.local_nvidia_provider import (
    InventoryDevice,
    LeaseRow,
    LeaseStoreRefused,
)

__all__ = [
    "DATABASE_URL_ENV",
    "ActiveJobLeaseRow",
    "SqlJobLeaseStore",
    "SqlLeaseStore",
    "WORKER_ACTOR_ID",
]

_T = TypeVar("_T")

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ACTOR_ID = "training-worker"


def _iso(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    if not callable(isoformat):
        raise TypeError("lease timestamp is not a datetime")
    return str(isoformat())


def _present(value: _T | None) -> _T:
    """A local_nvidia row's device column (NOT NULL by the table's CHECK for that provider)."""
    if value is None:
        raise TypeError("a local device lease row is missing a device column")
    return value


def _row(lease: ComputeDeviceLease) -> LeaseRow:
    return LeaseRow(
        lease_id=str(lease.id),
        holder_ref=lease.holder_ref,
        state=lease.state,
        device_index=_present(lease.device_index),
        device_uuid=_present(lease.device_uuid),
        device_name=_present(lease.device_name),
        device_memory_total_bytes=_present(lease.device_memory_total_bytes),
        min_vram_bytes=_present(lease.min_vram_bytes),
        fencing_epoch=lease.fencing_epoch,
        acquired_at=_iso(lease.acquired_at),
        released_at=None if lease.released_at is None else _iso(lease.released_at),
    )


def _first_beat_window(env: Mapping[str, str]) -> int:
    """The acquiring worker's own heartbeat expiry: the lease's first-beat window (0058). A
    worker configured with an out-of-bounds heartbeat refuses to start, never a default."""
    try:
        return HeartbeatSettings.from_environment(env).expiry_seconds
    except LeaseHeartbeatError as refused:
        raise ValueError(refused.code) from None


class SqlLeaseStore:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        request_id: str,
        first_beat_seconds: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )
        # FTF-0802-F1 (0058): the lease's own first-beat window, stored with every lease this
        # store acquires (None: the column default, 1800).
        self._first_beat_seconds = first_beat_seconds

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str], organization_id: uuid.UUID, *, request_id: str
    ) -> SqlLeaseStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine),
            organization_id,
            request_id=request_id,
            first_beat_seconds=_first_beat_window(env),
        )

    def acquire(
        self, holder_ref: str, min_vram_bytes: int, devices: Sequence[InventoryDevice]
    ) -> tuple[LeaseRow, bool]:
        candidates = tuple(
            DeviceCandidate(
                index=d.index,
                name=d.name,
                uuid=d.uuid,
                memory_total_bytes=d.memory_total_bytes,
                memory_free_bytes=d.memory_free_bytes,
            )
            for d in devices
        )
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                acquired = acquire_device_lease(
                    session,
                    self._context,
                    self._actor,
                    holder_ref=holder_ref,
                    min_vram_bytes=min_vram_bytes,
                    candidates=candidates,
                    first_beat_seconds=self._first_beat_seconds,
                )
                return _row(acquired.lease), acquired.replayed
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def get(self, lease_id: uuid.UUID) -> LeaseRow:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                return _row(get_device_lease(session, self._context, lease_id))
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def release(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> tuple[LeaseRow, bool]:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                released = release_device_lease(
                    session,
                    self._context,
                    self._actor,
                    lease_id,
                    holder_ref=holder_ref,
                    fencing_epoch=fencing_epoch,
                )
                return _row(released.lease), released.already_released
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def active_device_uuids(self) -> frozenset[str]:
        """FTF-0809-P3: the devices this organization's active local leases hold (read-only).
        A list cut at the store's bound is refused (`ValueError`), never read as complete."""
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            rows = list_active_device_leases(session, self._context)
            # Read inside the unit of work: its commit expires the rows.
            devices = [row.device_uuid for row in rows]
        if len(devices) > MAX_LISTED_JOB_LEASES:
            raise ValueError("too many active device leases to attribute")
        return frozenset(str(device) for device in devices if device)


def _job_row(lease: ComputeDeviceLease) -> JobLeaseRow:
    return JobLeaseRow(
        lease_record_id=str(lease.id),
        holder_ref=lease.holder_ref,
        resource_id=_present(lease.resource_id),
        state=lease.state,
        fencing_epoch=lease.fencing_epoch,
        scope_digest=lease.scope_digest,
    )


@dataclass(frozen=True)
class ActiveJobLeaseRow:
    """FTF-0809: one active `byoc_kubernetes` lease as the sweeper reads it (plain values, with
    the database's acquisition time for the grace period)."""

    lease_record_id: str
    resource_id: str
    state: str
    scope_digest: str | None
    acquired_at: datetime


def _active_row(lease: ComputeDeviceLease) -> ActiveJobLeaseRow:
    return ActiveJobLeaseRow(
        lease_record_id=str(lease.id),
        resource_id=_present(lease.resource_id),
        state=lease.state,
        scope_digest=lease.scope_digest,
        acquired_at=lease.acquired_at,
    )


class SqlJobLeaseStore:
    """The byoc_kubernetes provider's `JobLeaseStore` (FTF-0804-P3c): the same table, unit of work,
    row-level security and actor as `SqlLeaseStore`, on `byoc_kubernetes` rows only."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        request_id: str,
        first_beat_seconds: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )
        # FTF-0802-F1 (0058): the lease's own first-beat window, stored with every lease this
        # store acquires (None: the column default, 1800).
        self._first_beat_seconds = first_beat_seconds

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str], organization_id: uuid.UUID, *, request_id: str
    ) -> SqlJobLeaseStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine),
            organization_id,
            request_id=request_id,
            first_beat_seconds=_first_beat_window(env),
        )

    def acquire(
        self, holder_ref: str, resource_id: str, scope_digest: str | None = None
    ) -> tuple[JobLeaseRow, bool]:
        # The provider always passes the live scope (0054); without one the row is unverified
        # and verified termination refuses it (`reconciliation_scope_unverified`).
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                acquired = acquire_job_lease(
                    session,
                    self._context,
                    self._actor,
                    holder_ref=holder_ref,
                    resource_id=resource_id,
                    scope_digest=scope_digest,
                    first_beat_seconds=self._first_beat_seconds,
                )
                return _job_row(acquired.lease), acquired.replayed
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def list_active(self) -> list[ActiveJobLeaseRow]:
        """FTF-0809: this organization's active job leases (read-only)."""
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            return [_active_row(row) for row in list_active_job_leases(session, self._context)]

    def find(self, resource_id: str) -> JobLeaseRow | None:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                found = find_job_lease(session, self._context, resource_id)
                return None if found is None else _job_row(found)
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def get(self, lease_record_id: uuid.UUID) -> JobLeaseRow:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                return _job_row(get_job_lease(session, self._context, lease_record_id))
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None

    def release(
        self, lease_record_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> tuple[JobLeaseRow, bool]:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                released = release_job_lease(
                    session,
                    self._context,
                    self._actor,
                    lease_record_id,
                    holder_ref=holder_ref,
                    fencing_epoch=fencing_epoch,
                )
                return _job_row(released.lease), released.already_released
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None
