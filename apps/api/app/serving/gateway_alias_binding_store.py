"""Gateway alias bindings: the record of each registration of a served deployment in the
organization's LiteLLM gateway (FTF-1006-P3a; migration 0068).

Every call runs in the caller's one tenant-scoped transaction, so another organization's binding,
deployment or connection is invisible by row-level security. A binding never holds a key.

- `begin_binding`: inserts a `registering` row for (deployment, connection, alias, the
  deployment's RECORDED engine endpoint). A second live binding of the same deployment on the
  connection, or of the same alias, is `binding_in_use` (the partial unique indexes).
- `finish_binding`: one conditional UPDATE from the observed state (`registering` ->
  `registered` with the gateway's model id, or `failed` / `blocked` with a typed code;
  `registered` -> `unregistered` or `unregister_failed`). The database trigger refuses any other
  transition (`transition_refused`); a lost race is `state_changed`.
- `live_bindings`: the deployment's `registered` / `unregister_failed` bindings, for unregister.
- `binding_of` (FTF-1006-P3a-F1): one binding of the deployment, with its age measured on the
  DATABASE clock (`now() - created_at`), for `serving reconcile`; `None` when the deployment has no
  such binding.
- `residue_bindings` (FTF-1006-P3a-F1, F2): the deployment's pending residues (by their audit rows),
  for unregister, stop and reconcile.
- `audit_binding` (FTF-1006-P3a-F1): a content-free audit row about a binding without a state
  change (a residue removal retried by `serving reconcile`: `failed` is final).

Each refusal is a `GatewayAliasBindingError` carrying its stable code only. Audit rows are
content-free.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import DateTime, String, func, select, text, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import AuditEvent, write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.serving.serving_deployment_store import ServingDeploymentActor

__all__ = [
    "ALIAS",
    "GatewayAliasBinding",
    "GatewayAliasBindingError",
    "begin_binding",
    "audit_binding",
    "binding_of",
    "finish_binding",
    "live_bindings",
    "residue_bindings",
]
# audit actions a reconcile may record without a state change
AUDIT_ONLY: Final = frozenset(
    {"gateway_alias_binding.residue_cleared", "gateway_alias_binding.residue_remains"}
)

ALIAS: Final = re.compile(r"[a-z0-9][a-z0-9._/-]{0,127}")
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_FINISH: Final = {
    "registering": {"registered": False, "failed": True, "blocked": True},
    "registered": {"unregistered": False, "unregister_failed": True},
    "unregister_failed": {"unregistered": False, "unregister_failed": True},
}


class GatewayAliasBindingError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GatewayAliasBinding(Base):
    __tablename__ = "gateway_alias_bindings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    connection_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    alias: Mapped[str] = mapped_column(String(128), nullable=False)
    engine_endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    gateway_model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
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
    binding: uuid.UUID,
) -> AuditEvent:
    return write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=action,
        resource_type="gateway_alias_binding",
        resource_id=str(binding),
        request_id=actor.request_id,
    )


def begin_binding(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    project_id: uuid.UUID,
    deployment_id: uuid.UUID,
    connection_id: uuid.UUID,
    alias: str,
    engine_endpoint: str,
) -> GatewayAliasBinding:
    if type(alias) is not str or ALIAS.fullmatch(alias) is None:
        raise GatewayAliasBindingError("invalid_alias")
    binding = GatewayAliasBinding(
        id=uuid.uuid4(),
        organization_id=context.organization_id,
        project_id=project_id,
        deployment_id=deployment_id,
        connection_id=connection_id,
        alias=alias,
        engine_endpoint=engine_endpoint,
        state="registering",
        created_by=f"{actor.actor_type}:{actor.actor_id}",
    )
    try:
        with session.begin_nested():
            session.add(binding)
            session.flush()
    except IntegrityError as exc:
        if "uq_gateway_alias_bindings_live" in str(exc.orig):
            raise GatewayAliasBindingError("binding_in_use") from None
        raise
    _audit(session, context, actor, "gateway_alias_binding.begin", binding.id)
    return binding


def finish_binding(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    binding_id: uuid.UUID,
    observed: str,
    state: str,
    failure_code: str | None = None,
    gateway_model_id: str | None = None,
) -> None:
    needs_code = _FINISH.get(observed, {}).get(state)
    if needs_code is None or needs_code != (failure_code is not None):
        raise GatewayAliasBindingError("invalid_request")
    if failure_code is not None and _CODE.fullmatch(failure_code) is None:
        raise GatewayAliasBindingError("invalid_request")
    values: dict[str, object] = {"state": state, "failure_code": failure_code}
    if gateway_model_id is not None:
        values["gateway_model_id"] = gateway_model_id
    statement = (
        update(GatewayAliasBinding)
        .filter_by(organization_id=context.organization_id, id=binding_id, state=observed)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    try:
        with session.begin_nested():
            result = execute_tenant_scoped(session, context.organization_id, statement)
    except DBAPIError as exc:
        if "gateway_alias_binding_transition_refused" in str(exc.orig):
            raise GatewayAliasBindingError("transition_refused") from None
        raise
    if result.rowcount != 1:
        raise GatewayAliasBindingError("state_changed")
    _audit(session, context, actor, f"gateway_alias_binding.{state}", binding_id)


def lock_binding(
    session: Session,
    context: TenantContext,
    binding_id: uuid.UUID,
    *,
    wait_ms: int,
    hold_ms: int,
) -> None:
    """FTF-1006-P3a-F2: take the binding row's lock (`SELECT ... FOR UPDATE`) for the rest of this
    transaction, so a reconcile's gateway check and its residue audit, and a registration's
    `residue_remains`, serialize: the later writer's audit always follows the earlier one's.

    Both waits are bounded on whichever engine runs this, by transaction-local settings that
    override the engine's own: `lock_timeout` (and `statement_timeout` just above it) bound the
    wait for the lock, and `idle_in_transaction_session_timeout` bounds how long the holder may sit
    between statements (its gateway calls). A holder that exceeds it is ended by the server, so its
    audit is never written and the row stays pending (retried), never cleared."""
    for name, value in (
        ("lock_timeout", wait_ms),
        ("statement_timeout", wait_ms + 5000),
        ("idle_in_transaction_session_timeout", hold_ms),
    ):
        execute_tenant_scoped(
            session,
            context.organization_id,
            text("SELECT set_config(:name, :value, true)"),
            {"name": name, "value": str(int(value))},
        )
    statement = (
        select(GatewayAliasBinding.id)
        .where(
            GatewayAliasBinding.organization_id == context.organization_id,
            GatewayAliasBinding.id == binding_id,
        )
        .with_for_update()
    )
    if execute_tenant_scoped(session, context.organization_id, statement).scalar() is None:
        raise GatewayAliasBindingError("not_found")


def live_bindings(
    session: Session, context: TenantContext, deployment_id: uuid.UUID
) -> list[GatewayAliasBinding]:
    statement = select(GatewayAliasBinding).where(
        GatewayAliasBinding.organization_id == context.organization_id,
        GatewayAliasBinding.deployment_id == deployment_id,
        GatewayAliasBinding.state.in_(("registered", "unregister_failed")),
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())


def residue_bindings(
    session: Session, context: TenantContext, deployment_id: uuid.UUID
) -> list[uuid.UUID]:
    """The ids of the deployment's pending residues (a gateway model that could not be shown gone),
    retried by unregister, stop and reconcile.

    FTF-1006-P3a-F2 (ADV-3): `failed` is final, so a residue's progress is in its audit rows. A
    `gateway_model_residue` or interrupted binding is pending until its latest residue audit is
    `residue_cleared`: a model is only ever taken as gone once a removal or a parsed gateway list
    showed it, so a reconcile that claimed a row and then failed (a crash, a store or gateway
    error) before showing it gone leaves the row pending, never silently finished (Law 17). Read
    as the tenant-scoped app role: another organization's bindings and audit rows are invisible by
    row-level security."""
    statement = select(GatewayAliasBinding.id, GatewayAliasBinding.failure_code).where(
        GatewayAliasBinding.organization_id == context.organization_id,
        GatewayAliasBinding.deployment_id == deployment_id,
        GatewayAliasBinding.state == "failed",
        GatewayAliasBinding.failure_code.in_(
            ("gateway_model_residue", "gateway_registration_interrupted")
        ),
    )
    rows = list(execute_tenant_scoped(session, context.organization_id, statement))
    pending: list[uuid.UUID] = []
    for binding_id, _failure_code in rows:
        latest = execute_tenant_scoped(
            session,
            context.organization_id,
            select(AuditEvent.action)
            .where(
                AuditEvent.organization_id == context.organization_id,
                AuditEvent.resource_type == "gateway_alias_binding",
                AuditEvent.resource_id == str(binding_id),
                AuditEvent.action.in_(AUDIT_ONLY),
            )
            .order_by(AuditEvent.created_at.desc())
            .limit(1),
        ).scalar()
        if latest != "gateway_alias_binding.residue_cleared":
            pending.append(binding_id)
    return pending


def binding_of(
    session: Session, context: TenantContext, deployment_id: uuid.UUID, binding_id: uuid.UUID
) -> tuple[GatewayAliasBinding, float] | None:
    """The binding and its age in seconds by the database clock, or None."""
    age = func.extract("epoch", func.now() - GatewayAliasBinding.created_at)
    statement = select(GatewayAliasBinding, age).where(
        GatewayAliasBinding.organization_id == context.organization_id,
        GatewayAliasBinding.deployment_id == deployment_id,
        GatewayAliasBinding.id == binding_id,
    )
    row = execute_tenant_scoped(session, context.organization_id, statement).first()
    return None if row is None else (row[0], float(row[1]))


def audit_binding(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    binding_id: uuid.UUID,
    action: str,
) -> None:
    if action not in AUDIT_ONLY:
        raise GatewayAliasBindingError("invalid_request")
    event = _audit(session, context, actor, action, binding_id)
    # FTF-1006-P3a-F3: a residue audit is ordered by the clock when it is written, never by its
    # transaction's start (`now()`). It is written under the binding row's lock (`lock_binding`),
    # so a writer that waited for the lock always stamps a later time than the holder it waited
    # for, even when its own transaction began first; `residue_bindings` reads the latest stamp.
    event.created_at = func.clock_timestamp()
