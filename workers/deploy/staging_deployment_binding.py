"""The staging store bound to the real database (FTF-1008-P2).

Each call runs in its own `tenant_scoped_session_for` transaction as `sovra_app` under the
organization's tenant context (row-level security hides every other organization's deployments,
bindings, connections and stagings), except `qualify`, which locks, re-checks, re-runs the serving
gate and commits in ONE transaction (`qualify_staging`). Rows leave the session as plain values; a
connection's value carries its secret REFERENCES only, never a key.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any

from packages.litellm_client.gateway_model_registration import PROBE_TIMEOUT_S
from packages.litellm_client.gateway_transport import gateway_fetch
from packages.security.boundary_database import create_platform_engine
from packages.security.outbound_guard import OutboundGuardError, OutboundPolicyError
from packages.security.url_policy import ConnectionPolicy
from sqlalchemy import select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.artifacts.artifact_schema import TrainableArtifact
from app.auth.tenant_isolation_query_guards import (
    execute_tenant_scoped,
    install_tenant_pool_reset_guard,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.litellm.connection_crud import get_connection
from app.model_versions.model_role_schema import ModelRoleAssignment
from app.model_versions.model_version_schema import ModelVersion
from app.serving.deployment_staging_store import (
    DeploymentStagingError,
    create_staging,
    qualify_staging,
    staging_of,
    transition_staging,
)
from app.serving.gateway_alias_binding_store import binding_of
from app.serving.serving_deployment_store import (
    ServingDeploymentActor,
    ServingDeploymentError,
    approve_adapter_for_serving,
    approve_for_serving,
    get_deployment,
    tool_calls_of,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import StoreUnavailable
from workers.deploy.gateway_registration_binding import ConnectionValue
from workers.deploy.serving_store_binding import DATABASE_URL_ENV, _row

__all__ = [
    "BindingRow",
    "SqlStagingStore",
    "gateway_http_with_headers",
    "lock_gate_rows",
    "serving_gate",
]


def gateway_http_with_headers(
    policy: ConnectionPolicy,
) -> Callable[..., tuple[int, Mapping[str, str], bytes]]:
    """The smoke's `http(method, url, headers=, body=)` over `gateway_fetch` under `policy`,
    answering the response headers too (the gateway names the answering entry there). A call
    that cannot be made answers status 0."""

    def http(
        method: str, url: str, *, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, Mapping[str, str], bytes]:
        try:
            response = gateway_fetch(
                url, policy, method=method, headers=headers, body=body, timeout=PROBE_TIMEOUT_S
            )
        except (OutboundPolicyError, OutboundGuardError, HTTPException):
            return 0, {}, b""
        return response.status, response.headers, response.body

    return http


@dataclass(frozen=True)
class BindingRow:
    id: uuid.UUID
    deployment_id: uuid.UUID
    connection_id: uuid.UUID
    alias: str
    gateway_model_id: str | None
    state: str


def serving_gate(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    approved_roots: tuple[Path, ...] = (),
) -> None:
    """The serving gate for a deployment's recorded model version, read now: `approve_for_serving`
    for weights, `approve_adapter_for_serving` when the version is an adapter. Raises
    `ServingDeploymentError` with the gate's own code."""
    try:
        approve_for_serving(session, context, project_id, model_version_id)
    except ServingDeploymentError as exc:
        if exc.code != "not_weight_backed":
            raise
        approve_adapter_for_serving(
            session, context, project_id, model_version_id, approved_roots=approved_roots
        )


def lock_gate_rows(
    session: Session, context: TenantContext, project_id: uuid.UUID, model_version_id: uuid.UUID
) -> None:
    """Lock FOR SHARE what the serving gate reads and a revocation writes: the version's artifact
    (its licence and status; `revoke_license` locks it FOR UPDATE) and the version's active role
    assignments (`revoke_role` locks the assignment FOR UPDATE). Taken before the gate re-reads
    them at commit, so a revocation either committed before (and the gate sees it) or waits for
    this transaction to end -- never in between."""
    organization_id = context.organization_id
    artifact_id = execute_tenant_scoped(
        session,
        organization_id,
        select(ModelVersion.trainable_artifact_id).where(
            ModelVersion.organization_id == organization_id,
            ModelVersion.project_id == project_id,
            ModelVersion.id == model_version_id,
        ),
    ).scalar_one_or_none()
    if artifact_id is not None:
        execute_tenant_scoped(
            session,
            organization_id,
            select(TrainableArtifact.id)
            .where(
                TrainableArtifact.organization_id == organization_id,
                TrainableArtifact.id == artifact_id,
            )
            .with_for_update(read=True),
        ).all()
    execute_tenant_scoped(
        session,
        organization_id,
        select(ModelRoleAssignment.id)
        .where(
            ModelRoleAssignment.organization_id == organization_id,
            ModelRoleAssignment.project_id == project_id,
            ModelRoleAssignment.model_version_id == model_version_id,
            ModelRoleAssignment.revoked_at.is_(None),
        )
        .with_for_update(read=True),
    ).all()


class SqlStagingStore:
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
        self._actor = ServingDeploymentActor(
            actor_type="worker", actor_id="staging", request_id=request_id
        )
        self._approved_roots = approved_roots

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        organization_id: uuid.UUID,
        *,
        request_id: str,
        approved_roots: tuple[Path, ...] = (),
    ) -> SqlStagingStore:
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

    def binding(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> BindingRow | None:
        with self._session() as session:
            found = binding_of(session, self._context, deployment_id, binding_id)
            if found is None:
                return None
            row, _age = found
            return BindingRow(
                row.id, row.deployment_id, row.connection_id, row.alias, row.gateway_model_id,
                row.state,
            )  # fmt: skip

    def connection(self, connection_id: uuid.UUID) -> ConnectionValue:
        with self._session() as session:
            found = get_connection(session, self._context, connection_id)
            return ConnectionValue(
                id=str(found.id),
                base_url=found.base_url,
                status=found.status,
                management_secret_ref=found.management_secret_ref,
            )

    def gate(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> None:
        with self._session() as session:
            serving_gate(session, self._context, project_id, model_version_id, self._approved_roots)

    def tool_calls(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> str:
        with self._session() as session:
            return tool_calls_of(session, self._context, project_id, model_version_id)

    def create(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> uuid.UUID:
        with self._session() as session:
            staging = create_staging(
                session, self._context, self._actor, deployment_id=deployment_id,
                binding_id=binding_id,
            )  # fmt: skip
            return staging.id

    def transition(
        self, staging_id: uuid.UUID, *, observed: str, state: str, failure_code: str | None = None
    ) -> None:
        with self._session() as session:
            transition_staging(
                session, self._context, self._actor, staging_id=staging_id, observed=observed,
                state=state, failure_code=failure_code,
            )  # fmt: skip

    def qualify(
        self,
        staging_id: uuid.UUID,
        *,
        smoke_evidence_sha256: str,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
    ) -> str | None:
        with self._session() as session:

            def gate(locked: Session) -> None:
                lock_gate_rows(locked, self._context, project_id, model_version_id)
                serving_gate(
                    locked, self._context, project_id, model_version_id, self._approved_roots
                )

            return qualify_staging(
                session, self._context, self._actor, staging_id=staging_id,
                smoke_evidence_sha256=smoke_evidence_sha256, gate=gate,
            )  # fmt: skip

    def withdraw(self, project_id: uuid.UUID, staging_id: uuid.UUID) -> None:
        with self._session() as session:
            staging = staging_of(session, self._context, staging_id)
            if staging is None or staging.project_id != project_id:
                raise DeploymentStagingError("not_found")
            transition_staging(
                session, self._context, self._actor, staging_id=staging_id, observed="qualified",
                state="withdrawn",
            )  # fmt: skip
