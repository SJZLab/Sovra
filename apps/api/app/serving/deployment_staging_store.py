"""Deployment stagings: the immutable candidate a served deployment offers for qualification
(FTF-1008-P1; migration 0073).

A staging binds one model version, its serving deployment and that deployment's gateway alias
binding, with the identity they were staged with: the alias and the gateway's model id, the serving
config SHA-256, the weights digest and the engine (provider, vLLM version, the per-deployment engine
key's reference). Its states are Section 37's staging prefix only -- `created -> staging ->
qualified | failed | blocked`, `qualified -> withdrawn` -- so a qualified staging is never a
production adoption: approval, canary and production belong to FTF-1101/1103/1104.

Every call runs in the caller's one tenant-scoped transaction, so another organization's staging,
deployment or binding is invisible by row-level security.

- `create_staging`: inserts a `created` staging for a deployment and one of its bindings, copying
  their identity (the database trigger checks the copy). A second live staging of the deployment
  is `staging_in_use`. It does not require the deployment `ready` or the binding `registered`:
  that gate, with the licence and the model version's role, is `serving stage`'s (FTF-1008-P2),
  re-read in the transaction that qualifies.
- `transition_staging`: one conditional UPDATE from the observed state; the database trigger
  refuses any other transition and any identity change (`transition_refused`); a lost race is
  `state_changed`. `failed` / `blocked` carry a typed code; `qualified` carries the smoke
  evidence's SHA-256.
- `staging_of` / `live_staging`: one staging by id, or the deployment's live one.
- `staging_still_valid`: whether a qualified staging still describes what is served: the
  deployment still `ready` with the same identity, the binding still `registered` with the same
  alias and gateway model id. It answers `(True, None)` or `(False, <reason>)`, never raises for
  drift.
- `qualify_staging` (FTF-1008-P2): the smoke's commit, in one transaction: the staging locked and
  still `staging`, the deployment locked and the binding re-read, both unchanged, the serving gate
  re-run now; then `qualified` with the evidence, or `failed` with the reason.

Live caller: `python -m workers.deploy serving stage` / `serving unstage` (FTF-1008-P2,
`workers/deploy/staging_deployment.py`).
Each refusal is a `DeploymentStagingError` carrying its stable code only. Audit rows are
content-free.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import DateTime, String, func, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.serving.deployment_staging_locks import locked_row
from app.serving.gateway_alias_binding_store import GatewayAliasBinding
from app.serving.serving_deployment_store import (
    ServingDeployment,
    ServingDeploymentActor,
    ServingDeploymentError,
)

__all__ = [
    "DeploymentStaging",
    "DeploymentStagingError",
    "STAGE_INTERRUPTED",
    "interrupt_staging",
    "LIVE_STATES",
    "STATES",
    "create_staging",
    "live_staging",
    "qualify_staging",
    "staging_of",
    "staging_still_valid",
    "transition_staging",
]

STATES: Final = ("created", "staging", "qualified", "failed", "blocked", "withdrawn")
LIVE_STATES: Final = ("created", "staging", "qualified")
# observed state -> {next state: (carries a failure code, carries the smoke evidence)}
_TRANSITIONS: Final = {
    "created": {"staging": (False, False)},
    "staging": {"qualified": (False, True), "failed": (True, False), "blocked": (True, False)},
    "qualified": {"withdrawn": (False, False)},
}
STAGE_INTERRUPTED: Final = "stage_interrupted"
# the guard's only edges from a state a stage leaves behind to `failed`
_INTERRUPT_STEPS: Final[dict[str, tuple[tuple[str, str, str | None], ...]]] = {
    "created": (("created", "staging", None), ("staging", "failed", STAGE_INTERRUPTED)),
    "staging": (("staging", "failed", STAGE_INTERRUPTED),),
}
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")


class DeploymentStagingError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DeploymentStaging(Base):
    __tablename__ = "deployment_stagings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    serving_deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    gateway_alias_binding_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    alias: Mapped[str] = mapped_column(String(128), nullable=False)
    gateway_model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    serving_config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    weights_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    serving_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    vllm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    engine_key_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    smoke_evidence_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def _audit(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    action: str,
    staging_id: uuid.UUID,
) -> None:
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=action,
        resource_type="deployment_staging",
        resource_id=str(staging_id),
        request_id=actor.request_id,
    )


def _deployment(
    session: Session, context: TenantContext, deployment_id: uuid.UUID, *, lock: bool = False
) -> ServingDeployment | None:
    if lock:
        locked: ServingDeployment | None = locked_row(
            session, context.organization_id, ServingDeployment, deployment_id, share=True
        )
        return locked
    statement = select(ServingDeployment).where(
        ServingDeployment.organization_id == context.organization_id,
        ServingDeployment.id == deployment_id,
    )
    found: ServingDeployment | None = execute_tenant_scoped(
        session, context.organization_id, statement
    ).scalar_one_or_none()
    return found


def _binding(
    session: Session, context: TenantContext, binding_id: uuid.UUID
) -> GatewayAliasBinding | None:
    # never a row lock: the binding row's only lock is the registration path's (FTF-1006-P3a-F2)
    statement = select(GatewayAliasBinding).where(
        GatewayAliasBinding.organization_id == context.organization_id,
        GatewayAliasBinding.id == binding_id,
    )
    found: GatewayAliasBinding | None = execute_tenant_scoped(
        session, context.organization_id, statement
    ).scalar_one_or_none()
    return found


def create_staging(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    deployment_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> DeploymentStaging:
    """A `created` staging of the deployment through one of its bindings, with their identity."""
    deployment = _deployment(session, context, deployment_id)
    binding = _binding(session, context, binding_id)
    if deployment is None or binding is None:
        raise DeploymentStagingError("not_found")
    if binding.deployment_id != deployment.id:
        raise DeploymentStagingError("binding_not_of_deployment")
    if binding.gateway_model_id is None:
        raise DeploymentStagingError("binding_not_registered")
    if deployment.engine_key_ref is None:
        raise DeploymentStagingError("engine_key_not_per_deployment")
    staging = DeploymentStaging(
        id=uuid.uuid4(),
        organization_id=context.organization_id,
        project_id=deployment.project_id,
        model_version_id=deployment.model_version_id,
        serving_deployment_id=deployment.id,
        gateway_alias_binding_id=binding.id,
        alias=binding.alias,
        gateway_model_id=binding.gateway_model_id,
        serving_config_sha256=deployment.serving_config_sha256,
        weights_digest=deployment.weights_digest,
        serving_provider=deployment.serving_provider,
        vllm_version=deployment.vllm_version,
        engine_key_ref=deployment.engine_key_ref,
        state="created",
        created_by=f"{actor.actor_type}:{actor.actor_id}",
    )
    try:
        with session.begin_nested():
            session.add(staging)
            session.flush()
    except IntegrityError as exc:
        # the live index and the guard's identity refusal (ERRCODE 23514, a check violation) both
        # reach the driver as integrity errors
        if "uq_deployment_stagings_live_deployment" in str(exc.orig):
            raise DeploymentStagingError("staging_in_use") from None
        if "deployment_staging_identity_mismatch" in str(exc.orig):
            raise DeploymentStagingError("identity_mismatch") from None
        raise
    _audit(session, context, actor, "deployment_staging.created", staging.id)
    return staging


def transition_staging(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    staging_id: uuid.UUID,
    observed: str,
    state: str,
    failure_code: str | None = None,
    smoke_evidence_sha256: str | None = None,
) -> None:
    """Move a staging from `observed` to `state` (conditional on the row still being `observed`)."""
    carries = _TRANSITIONS.get(observed, {}).get(state)
    if carries is None or carries != (failure_code is not None, smoke_evidence_sha256 is not None):
        raise DeploymentStagingError("invalid_request")
    if failure_code is not None and _CODE.fullmatch(failure_code) is None:
        raise DeploymentStagingError("invalid_request")
    if smoke_evidence_sha256 is not None and _SHA256.fullmatch(smoke_evidence_sha256) is None:
        raise DeploymentStagingError("invalid_request")
    values: dict[str, object] = {"state": state, "failure_code": failure_code}
    if smoke_evidence_sha256 is not None:
        values["smoke_evidence_sha256"] = smoke_evidence_sha256
    statement = (
        update(DeploymentStaging)
        .filter_by(organization_id=context.organization_id, id=staging_id, state=observed)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    try:
        with session.begin_nested():
            result = execute_tenant_scoped(session, context.organization_id, statement)
    except DBAPIError as exc:
        if "deployment_staging_transition_refused" in str(exc.orig):
            raise DeploymentStagingError("transition_refused") from None
        raise
    if result.rowcount != 1:
        # FTF-1008-P2: an id this organization does not hold is not_found, not a lost race
        if staging_of(session, context, staging_id) is None:
            raise DeploymentStagingError("not_found")
        raise DeploymentStagingError("state_changed")
    _audit(session, context, actor, f"deployment_staging.{state}", staging_id)


def staging_of(
    session: Session, context: TenantContext, staging_id: uuid.UUID
) -> DeploymentStaging | None:
    statement = select(DeploymentStaging).where(
        DeploymentStaging.organization_id == context.organization_id,
        DeploymentStaging.id == staging_id,
    )
    found: DeploymentStaging | None = execute_tenant_scoped(
        session, context.organization_id, statement
    ).scalar_one_or_none()
    return found


def live_staging(
    session: Session, context: TenantContext, deployment_id: uuid.UUID
) -> DeploymentStaging | None:
    statement = select(DeploymentStaging).where(
        DeploymentStaging.organization_id == context.organization_id,
        DeploymentStaging.serving_deployment_id == deployment_id,
        DeploymentStaging.state.in_(LIVE_STATES),
    )
    found: DeploymentStaging | None = execute_tenant_scoped(
        session, context.organization_id, statement
    ).scalar_one_or_none()
    return found


def _drift(
    session: Session, context: TenantContext, staging: DeploymentStaging, *, lock: bool = False
) -> str | None:
    """Whether the staging still describes what is served, whatever its own state: `None`, or
    `deployment_not_ready`, `deployment_identity_changed`, `binding_not_registered` or
    `binding_identity_changed`. With `lock`, the deployment row is read FOR SHARE, so it cannot
    change before the caller's transaction ends. The binding row is re-read but never locked: its
    only row lock is the registration path's (FTF-1006-P3a-F2, a certified invariant), so a binding
    unregistered after this read is caught later by `staging_still_valid`."""
    deployment = _deployment(session, context, staging.serving_deployment_id, lock=lock)
    if deployment is None or deployment.state != "ready":
        return "deployment_not_ready"
    deployment_identity = (
        deployment.model_version_id,
        deployment.serving_config_sha256,
        deployment.weights_digest,
        deployment.serving_provider,
        deployment.vllm_version,
        deployment.engine_key_ref,
    )
    staged_identity = (
        staging.model_version_id,
        staging.serving_config_sha256,
        staging.weights_digest,
        staging.serving_provider,
        staging.vllm_version,
        staging.engine_key_ref,
    )
    if deployment_identity != staged_identity:
        return "deployment_identity_changed"
    binding = _binding(session, context, staging.gateway_alias_binding_id)
    if binding is None or binding.state != "registered":
        return "binding_not_registered"
    if (binding.deployment_id, binding.alias, binding.gateway_model_id) != (
        staging.serving_deployment_id,
        staging.alias,
        staging.gateway_model_id,
    ):
        return "binding_identity_changed"
    return None


def staging_still_valid(
    session: Session, context: TenantContext, staging_id: uuid.UUID
) -> tuple[bool, str | None]:
    """`(True, None)` when the staging is qualified and still describes what is served; otherwise
    `(False, reason)`: `not_found`, `not_qualified`, `deployment_not_ready`,
    `deployment_identity_changed`, `binding_not_registered` or `binding_identity_changed`."""
    staging = staging_of(session, context, staging_id)
    if staging is None:
        return False, "not_found"
    if staging.state != "qualified":
        return False, "not_qualified"
    reason = _drift(session, context, staging)
    return (reason is None), reason


def qualify_staging(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    staging_id: uuid.UUID,
    smoke_evidence_sha256: str,
    gate: Callable[[Session], None],
) -> str | None:
    """FTF-1008-P2: commit a passed smoke, in the caller's ONE transaction. The staging row is
    locked (FOR UPDATE) and must still be `staging`; the deployment row is locked FOR SHARE and
    the binding re-read, and both must still describe the staging (`_drift`); `gate(session)`
    re-runs the serving gate now (the licence read now, the version's role still active) and raises
    `ServingDeploymentError` to refuse. Then the staging is `qualified` with the evidence
    (`None` is returned), or `failed` with the refusal's code (returned)."""
    staging: DeploymentStaging | None = locked_row(
        session, context.organization_id, DeploymentStaging, staging_id, share=False
    )
    if staging is None:
        raise DeploymentStagingError("not_found")
    if staging.state != "staging":
        raise DeploymentStagingError("state_changed")
    reason = _drift(session, context, staging, lock=True)
    if reason is None:
        try:
            gate(session)
        except ServingDeploymentError as exc:
            reason = exc.code
    if reason is not None:
        transition_staging(
            session, context, actor, staging_id=staging_id, observed="staging", state="failed",
            failure_code=reason,
        )  # fmt: skip
        return reason
    transition_staging(
        session, context, actor, staging_id=staging_id, observed="staging", state="qualified",
        smoke_evidence_sha256=smoke_evidence_sha256,
    )  # fmt: skip
    return None


def interrupt_staging(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    staging_id: uuid.UUID,
    older_than: timedelta,
) -> None:
    """FTF-1008-P2-F1: end a staging a `serving stage` left behind (its process ended after the
    row was written): a `created` or `staging` row unchanged for longer than `older_than`, by the
    database's own clock (`clock_timestamp()`, read after the row lock is granted), becomes
    `failed stage_interrupted` (a `created` row through `staging`, the only edges the guard
    admits). A younger one is refused
    `staging_in_progress` (a stage may still be running; one that later tries to finish meets
    `state_changed` and never qualifies); any other state is `state_changed`; an id this
    organization does not hold is `not_found`."""
    if not isinstance(older_than, timedelta) or older_than <= timedelta(0):
        raise DeploymentStagingError("invalid_request")
    staging: DeploymentStaging | None = locked_row(
        session, context.organization_id, DeploymentStaging, staging_id, share=False
    )
    if staging is None:
        raise DeploymentStagingError("not_found")
    steps = _INTERRUPT_STEPS.get(staging.state)
    if steps is None:
        raise DeploymentStagingError("state_changed")
    now: datetime = execute_tenant_scoped(
        session, context.organization_id, select(func.clock_timestamp())
    ).scalar_one()
    if now - staging.updated_at <= older_than:
        raise DeploymentStagingError("staging_in_progress")
    for observed, state, code in steps:
        transition_staging(
            session, context, actor, staging_id=staging_id, observed=observed, state=state,
            failure_code=code,
        )  # fmt: skip
