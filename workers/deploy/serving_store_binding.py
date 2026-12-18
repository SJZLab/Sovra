"""The serving controller's durable record, bound to the real database (FTF-1003-P2).

`SqlServingStore` adapts `app.serving.serving_deployment_store` (migration 0055) to the
controller's `ServingStore` port. Every call runs in its own `tenant_scoped_session_for`
transaction as `sovra_app` under the organization's tenant context, so row-level security hides
every other organization's rows and the store's refusals arrive as `ServingDeploymentError` with
their stable codes. Rows leave the session as plain `DeploymentRow` values.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.serving.serving_deployment_store import (
    ServingDeployment,
    ServingDeploymentActor,
    approve_adapter_for_serving,
    approve_for_serving,
    create_deployment,
    get_deployment,
    tool_calls_of,
    transition_deployment,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    ApprovedAdapter,
    ApprovedVersion,
    DeploymentRow,
    StoreUnavailable,
)

__all__ = ["DATABASE_URL_ENV", "SqlServingStore"]

DATABASE_URL_ENV: Final = "SOVRA_DATABASE_URL"


def _row(deployment: ServingDeployment) -> DeploymentRow:
    return DeploymentRow(
        id=str(deployment.id),
        project_id=str(deployment.project_id),
        model_version_id=str(deployment.model_version_id),
        deployment_key=deployment.deployment_key,
        serving_provider=deployment.serving_provider,
        serving_config_sha256=deployment.serving_config_sha256,
        weights_digest=deployment.weights_digest,
        vllm_version=deployment.vllm_version,
        endpoint=deployment.endpoint,
        health_endpoint=deployment.health_endpoint,
        provider_ref=deployment.provider_ref,
        state=deployment.state,
        failure_code=deployment.failure_code,
        engine_key_ref=deployment.engine_key_ref,
    )


class SqlServingStore:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        organization_id: uuid.UUID,
        *,
        request_id: str,
        approved_roots: tuple[Path, ...] = (),
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        # FTF-0716: the serving roots a factory package's materialised copy must be under
        self._approved_roots = approved_roots
        self._actor = ServingDeploymentActor(
            actor_type="worker", actor_id="vllm-serving-controller", request_id=request_id
        )

    @staticmethod
    @contextlib.contextmanager
    def _reachable() -> Iterator[None]:
        """A database that cannot be reached is the controller's typed `StoreUnavailable` (never a
        driver traceback); every other error keeps its own meaning."""
        try:
            yield
        except (OperationalError, InterfaceError):
            raise StoreUnavailable from None

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        organization_id: uuid.UUID,
        *,
        request_id: str,
        approved_roots: tuple[Path, ...] = (),
    ) -> SqlServingStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_platform_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine),
            organization_id,
            request_id=request_id,
            approved_roots=approved_roots,
        )

    def approve(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> ApprovedVersion:
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            approved = approve_for_serving(session, self._context, project_id, model_version_id)
            return ApprovedVersion(
                organization_id=str(self._context.organization_id),
                project_id=str(approved.version.project_id),
                model_version_id=str(approved.version.id),
                weights_digest=str(approved.version.weights_digest),
                source_uri=approved.artifact.source_uri,
                tool_call_parser=approved.version.tool_call_parser,
            )

    def approve_adapter(
        self, project_id: uuid.UUID, adapter_version_id: uuid.UUID
    ) -> ApprovedAdapter:
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            approved = approve_adapter_for_serving(
                session,
                self._context,
                project_id,
                adapter_version_id,
                approved_roots=self._approved_roots,
            )
            return ApprovedAdapter(
                organization_id=str(self._context.organization_id),
                project_id=str(approved.version.project_id),
                model_version_id=str(approved.version.id),
                weights_digest=str(approved.version.weights_digest),
                source_uri=approved.local_source_uri,
                base_weights_digest=approved.base_weights_digest,
            )

    def create(self, **fields: Any) -> DeploymentRow:
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            return _row(create_deployment(session, self._context, self._actor, **fields))

    def get(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> DeploymentRow:
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            return _row(get_deployment(session, self._context, project_id, deployment_id))

    def tool_calls(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> str:
        """FTF-1006-P2: `served` | `not_served` | `unknown` for a deployment (FTF-1006-P2b-A1:
        from the parser it was compiled with, never its model version's record)."""
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            return tool_calls_of(session, self._context, project_id, deployment_id)

    def transition(
        self,
        project_id: uuid.UUID,
        deployment_id: uuid.UUID,
        *,
        observed: str,
        state: str,
        failure_code: str | None = None,
    ) -> DeploymentRow:
        with (
            self._reachable(),
            tenant_scoped_session_for(self._session_factory, self._context) as session,
        ):
            return _row(
                transition_deployment(
                    session,
                    self._context,
                    self._actor,
                    project_id=project_id,
                    deployment_id=deployment_id,
                    observed=observed,
                    state=state,
                    failure_code=failure_code,
                )
            )
