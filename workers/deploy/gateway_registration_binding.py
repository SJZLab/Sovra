"""The registration store bound to the real database (FTF-1006-P3a).

Each call runs in its own `tenant_scoped_session_for` transaction as `sovra_app` under the
organization's tenant context (row-level security hides every other organization's deployments,
connections and bindings). Rows leave the session as plain values; a connection's value carries
its secret REFERENCES only, never a key.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.litellm.connection_crud import get_connection
from app.serving.gateway_alias_binding_store import (
    audit_binding,
    begin_binding,
    binding_of,
    finish_binding,
    live_bindings,
    lock_binding,
    residue_bindings,
)
from app.serving.serving_deployment_store import (
    ServingDeploymentActor,
    get_deployment,
    tool_calls_of,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import StoreUnavailable
from workers.deploy.serving_store_binding import DATABASE_URL_ENV, _row

__all__ = [
    "BindingValue",
    "ConnectionValue",
    "HeldBinding",
    "LiveBinding",
    "SqlRegistrationStore",
]


@dataclass(frozen=True)
class ConnectionValue:
    id: str
    base_url: str
    status: str
    management_secret_ref: str | None


@dataclass(frozen=True)
class BindingValue:
    """One binding for `serving reconcile` (FTF-1006-P3a-F1): `age_s` by the database clock."""

    id: uuid.UUID
    connection_id: uuid.UUID
    gateway_model_id: str | None
    state: str
    failure_code: str | None
    age_s: float


@dataclass(frozen=True)
class LiveBinding:
    id: uuid.UUID
    connection_id: uuid.UUID
    gateway_model_id: str | None
    state: str


_LOCK_BOUNDS = frozenset({"55P03", "57014", "25P03"})


@dataclass(frozen=True)
class HeldBinding:
    """A binding row held under its lock (FTF-1006-P3a-F2): audits written through it commit with
    the lock, in the same transaction."""

    audit: Callable[[str], None]


class SqlRegistrationStore:
    def __init__(
        self, session_factory: sessionmaker[Session], organization_id: uuid.UUID, *, request_id: str
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._actor = ServingDeploymentActor(
            actor_type="worker", actor_id="gateway-registration", request_id=request_id
        )

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str], organization_id: uuid.UUID, *, request_id: str
    ) -> SqlRegistrationStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(sessionmaker(bind=engine), organization_id, request_id=request_id)

    @contextlib.contextmanager
    def _session(self) -> Iterator[Session]:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                yield session
        except (OperationalError, InterfaceError):
            raise StoreUnavailable from None

    def deployment(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Any:
        with self._session() as session:
            return _row(get_deployment(session, self._context, project_id, deployment_id))

    def connection(self, connection_id: uuid.UUID) -> ConnectionValue:
        with self._session() as session:
            found = get_connection(session, self._context, connection_id)
            return ConnectionValue(
                id=str(found.id),
                base_url=found.base_url,
                status=found.status,
                management_secret_ref=found.management_secret_ref,
            )

    def begin(self, **fields: Any) -> uuid.UUID:
        with self._session() as session:
            return begin_binding(session, self._context, self._actor, **fields).id

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        with self._session() as session:
            finish_binding(session, self._context, self._actor, binding_id=binding_id, **fields)

    def tool_calls(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> str:
        """FTF-1006-P3b: `served` / `not_served` for the deployment, read in this organization only
        (FTF-1006-P2b-A1: from the parser it was compiled with, never its version's record)."""
        with self._session() as session:
            return tool_calls_of(session, self._context, project_id, deployment_id)

    def binding(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> BindingValue | None:
        with self._session() as session:
            found = binding_of(session, self._context, deployment_id, binding_id)
            if found is None:
                return None
            row, age = found
            return BindingValue(
                row.id, row.connection_id, row.gateway_model_id, row.state, row.failure_code, age
            )

    @contextlib.contextmanager
    def locked(
        self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float
    ) -> Iterator[HeldBinding]:
        """The binding row under `SELECT ... FOR UPDATE` until the block ends (see
        `lock_binding`). A lock not granted within `wait_s`, or a holder idle past `hold_s`, is
        StoreUnavailable and nothing in the block is committed."""
        try:
            with self._session() as session:
                lock_binding(
                    session,
                    self._context,
                    binding_id,
                    wait_ms=int(wait_s * 1000),
                    hold_ms=int(hold_s * 1000),
                )

                def audit(action: str) -> None:
                    audit_binding(
                        session, self._context, self._actor, binding_id=binding_id, action=action
                    )

                yield HeldBinding(audit)
        except DBAPIError as exc:
            # the lock's own bounds: not granted in time (55P03), the wait's statement cap
            # (57014), or the holder ended by the server for idling past its hold (25P03, an
            # InternalError). Nothing in the block committed.
            if getattr(exc.orig, "sqlstate", None) in _LOCK_BOUNDS:
                raise StoreUnavailable from None
            raise

    def residues(self, deployment_id: uuid.UUID) -> list[uuid.UUID]:
        with self._session() as session:
            return residue_bindings(session, self._context, deployment_id)

    def audit(self, binding_id: uuid.UUID, action: str) -> None:
        with self._session() as session:
            audit_binding(session, self._context, self._actor, binding_id=binding_id, action=action)

    def live(self, deployment_id: uuid.UUID) -> list[LiveBinding]:
        with self._session() as session:
            return [
                LiveBinding(b.id, b.connection_id, b.gateway_model_id, b.state)
                for b in live_bindings(session, self._context, deployment_id)
            ]
