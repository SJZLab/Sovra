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

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.compute.device_lease_store import (
    ComputeDeviceLease,
    DeviceCandidate,
    DeviceLeaseActor,
    DeviceLeaseError,
    acquire_device_lease,
    get_device_lease,
    release_device_lease,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.local_nvidia_provider import (
    InventoryDevice,
    LeaseRow,
    LeaseStoreRefused,
)

__all__ = ["DATABASE_URL_ENV", "SqlLeaseStore", "WORKER_ACTOR_ID"]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ACTOR_ID = "training-worker"


def _iso(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    if not callable(isoformat):
        raise TypeError("lease timestamp is not a datetime")
    return str(isoformat())


def _row(lease: ComputeDeviceLease) -> LeaseRow:
    return LeaseRow(
        lease_id=str(lease.id),
        holder_ref=lease.holder_ref,
        state=lease.state,
        device_index=lease.device_index,
        device_uuid=lease.device_uuid,
        device_name=lease.device_name,
        device_memory_total_bytes=lease.device_memory_total_bytes,
        min_vram_bytes=lease.min_vram_bytes,
        fencing_epoch=lease.fencing_epoch,
        acquired_at=_iso(lease.acquired_at),
        released_at=None if lease.released_at is None else _iso(lease.released_at),
    )


class SqlLeaseStore:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        request_id: str,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str], organization_id: uuid.UUID, *, request_id: str
    ) -> SqlLeaseStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(sessionmaker(bind=engine), organization_id, request_id=request_id)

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

    def release(self, lease_id: uuid.UUID) -> tuple[LeaseRow, bool]:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                released = release_device_lease(session, self._context, self._actor, lease_id)
                return _row(released.lease), released.already_released
        except DeviceLeaseError as refused:
            raise LeaseStoreRefused(refused.code) from None
