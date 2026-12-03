"""Binds the worker heartbeat's ports to the durable tenant-scoped heartbeat store (FTF-0802;
`app.compute.lease_heartbeat_store`, migration `compute_lease_heartbeats`).

One `SqlHeartbeatStore` serves one organization: every call opens its own
`tenant_scoped_session_for` unit of work as the restricted `sovra_app` role (the same path the
lease store uses, FTF-0803-P2), so row-level security decides what a lease id can see. A store
refusal becomes `HeartbeatRefused` with the same code; anything else (a database fault) propagates
untouched and is a missed beat to the caller, never an accepted one.

Importing this module needs `apps/api` on `sys.path`; `workers.training.__main__` adds it for the
heartbeat and reap commands only.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.compute.device_lease_store import DeviceLeaseActor
from app.compute.lease_heartbeat_store import (
    AcceptedHeartbeat,
    ExpiredLease,
    HeartbeatSettings,
    LeaseFacts,
    LeaseHeartbeatError,
    claim_reap,
    expired_leases,
    lease_binding,
    lease_facts,
    record_heartbeat,
    unbeaten_leases,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.worker_heartbeat import HeartbeatRefused

__all__ = ["DATABASE_URL_ENV", "WORKER_ACTOR_ID", "SqlHeartbeatStore"]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ACTOR_ID = "training-worker"


class SqlHeartbeatStore:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        settings: HeartbeatSettings,
        server_key: bytes | None,
        request_id: str,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self.settings = settings
        self._server_key = server_key
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        organization_id: uuid.UUID,
        *,
        server_key: bytes | None,
        request_id: str,
    ) -> SqlHeartbeatStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        try:
            settings = HeartbeatSettings.from_environment(env)
        except LeaseHeartbeatError as refused:
            raise ValueError(refused.code) from None
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine),
            organization_id,
            settings=settings,
            server_key=server_key,
            request_id=request_id,
        )

    def _run(self, work: Callable[[Session], object]) -> object:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                return work(session)
        except LeaseHeartbeatError as refused:
            raise HeartbeatRefused(refused.code) from None

    def beat(self, token: str) -> AcceptedHeartbeat:
        if self._server_key is None:
            raise HeartbeatRefused("key_not_configured")
        key = self._server_key
        accepted = self._run(
            lambda s: record_heartbeat(
                s, self._context, token, server_key=key, settings=self.settings, actor=self._actor
            )
        )
        assert isinstance(accepted, AcceptedHeartbeat)
        return accepted

    def lease(self, lease_id: uuid.UUID) -> LeaseFacts:
        facts = self._run(lambda s: lease_facts(s, self._context, lease_id))
        assert isinstance(facts, LeaseFacts)
        return facts

    def binding(self, lease_id: uuid.UUID) -> tuple[str, str, str] | None:
        """The project, job and worker the lease's first beat bound it to (read only), or None."""
        found = self._run(lambda s: lease_binding(s, self._context, lease_id))
        assert found is None or isinstance(found, tuple)
        return found

    def expired(self, provider: str) -> list[ExpiredLease]:
        found = self._run(lambda s: expired_leases(s, self._context, provider=provider))
        assert isinstance(found, list)
        return found

    def unbeaten(self, provider: str) -> list[str]:
        found = self._run(
            lambda s: unbeaten_leases(s, self._context, provider=provider, settings=self.settings)
        )
        assert isinstance(found, list)
        return found

    def claim(self, lease_id: uuid.UUID, provider: str) -> ExpiredLease:
        claimed = self._run(
            lambda s: claim_reap(s, self._context, lease_id, provider=provider, actor=self._actor)
        )
        assert isinstance(claimed, ExpiredLease)
        return claimed
