"""Serving deployment record and its approval gate (FTF-1003-P2; Sections 6.22, 34-36, 65.1, 68.1).

The persistence behind the vLLM serving controller (`workers/deploy/adapters/vllm_adapter/
vllm_serving_controller.py`, driven by `python -m workers.deploy serving ...`; nothing in the web
or API process writes it in P2). Every call runs in the caller's one tenant-scoped transaction
(`tenant_scoped_session_for`), so another organization's row is invisible by row-level security,
and another organization's or another project's deployment or model version is the same refusal as
a missing one.

- `approve_for_serving`: a model version may be served only when it is in an approved,
  content-verified state (Law 13: a finished training run or a registry tag is not permission to
  serve). Here that is, all read from the database and never from request text: the version is in
  this organization and project; it is VALIDATED (Factory-trained, or a succeeded import job names
  it, `model_role_crud.is_validated`); an authorized user has EXPLICITLY assigned it an active role
  (`model_role_assignments`, FTF-0403: the Factory's own approval record; no MLflow tag or alias
  counts); it is weight-backed (`full_weight`; an `endpoint` import is served by its own runtime and
  an `adapter` version is FTF-1003-P3); its artifact is `ready`, still carries the digest the
  version recorded, its license is accepted, and it lies on an approved local path
  (`local_filesystem`; the tenant object store through the private boundary is P3).
- `create_deployment`: re-runs the gate in the same transaction, then inserts the record in state
  `starting`. One live deployment per (project, key) and per endpoint (database partial unique
  indexes, migration 0055): a collision is `deployment_key_in_use` / `endpoint_in_use`.
- `get_deployment`: the record, or `deployment_not_found`.
- `transition_deployment`: one conditional UPDATE from the state the caller observed to the state
  it observed next. The database trigger refuses every transition the lifecycle does not allow
  (`transition_refused`); a lost race (the row moved meanwhile) is `state_changed`, never a
  silent overwrite.

Every refusal is a `ServingDeploymentError` whose text is its stable code only. A database error
that is not one of these races propagates as itself (Law 17). Audit rows are content-free.
"""

from __future__ import annotations

import hmac
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from sqlalchemy import DateTime, String, func, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.artifacts.adapter_package_identity import is_adapter_package, materialised_location
from app.artifacts.artifact_schema import TrainableArtifact
from app.artifacts.local_artifact_resolver import (
    LocalArtifactResolutionError,
    resolve_local_artifact,
)
from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.model_versions.model_role_crud import (
    _active_roles,
    _artifact_of,
    _license_accepted,
    _weights_artifact_usable,
    is_validated,
)
from app.model_versions.model_version_crud import ModelVersionNotFoundError, get_model_version
from app.model_versions.model_version_schema import ModelVersion
from app.model_versions.tool_call_parser import TOOL_CALL_PARSERS

__all__ = [
    "ERROR_CODES",
    "PROVIDERS",
    "STATES",
    "ApprovedServingVersion",
    "ServingDeployment",
    "ServingDeploymentActor",
    "ServingDeploymentError",
    "approve_for_serving",
    "create_deployment",
    "get_deployment",
    "tool_calls_of",
    "transition_deployment",
]

STARTING: Final = "starting"
READY: Final = "ready"
FAILED: Final = "failed"
UNKNOWN: Final = "unknown"
TERMINATED: Final = "terminated"
STATES: Final = (STARTING, READY, FAILED, UNKNOWN, TERMINATED)
PROVIDERS: Final = ("local_nvidia", "byoc_kubernetes")
_RESOURCE: Final = "serving_deployment"
_KEY: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
_PRINTABLE: Final = re.compile(r"[\x21-\x7e]{1,128}")
_INDEX_CODES: Final[Mapping[str, str]] = {
    "uq_serving_deployments_live_key": "deployment_key_in_use",
    "uq_serving_deployments_live_endpoint": "endpoint_in_use",
    "uq_serving_deployments_live_health_endpoint": "endpoint_in_use",
    # a controller-chosen id that already names a record (FTF-1003-P4)
    "serving_deployments_pkey": "deployment_id_in_use",
}
# per target state: (a failure code is required, a failure code is allowed, it closes the record)
_TARGETS: Final[Mapping[str, tuple[bool, bool, bool]]] = {
    STARTING: (False, False, False),
    READY: (False, False, False),
    UNKNOWN: (False, False, False),
    FAILED: (True, True, False),
    TERMINATED: (False, True, True),
}
ERROR_CODES: Final[Mapping[str, str]] = {
    "invalid_request": "a field of the request is malformed",
    "model_version_not_found": "no such model version in this organization and project",
    "model_version_not_approved": "the version is not validated or has no explicitly assigned role",
    "not_weight_backed": "the version has no Factory-held weights to serve",
    "adapter_not_approved": "no approved adapter version with this id in this project",
    "artifact_not_usable": "the artifact is not ready or no longer carries the version's digest",
    "license_not_accepted": "the artifact's license is not accepted",
    "artifact_source_not_supported": "only approved local paths are served in this slice",
    "deployment_key_in_use": "a live deployment already uses this key in this project",
    "endpoint_in_use": "a live deployment already uses this endpoint",
    "deployment_id_in_use": "a deployment already has this id",
    "deployment_not_found": "no such deployment in this organization and project",
    "transition_refused": "the lifecycle does not allow this state change",
    "state_changed": "the deployment changed state meanwhile",
}


# an OpenBao reference to a key under a `deployments/<deployment id>` path (FTF-1006-P3a)
_ENGINE_KEY_REF: Final = re.compile(
    r"openbao://[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-.]+)*/deployments/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/[A-Za-z0-9_\-]+"
)
TOOL_CALLS_SERVED: Final = "served"
TOOL_CALLS_NOT_SERVED: Final = "not_served"
TOOL_CALLS_UNKNOWN: Final = "unknown"


class ServingDeploymentError(Exception):
    """A refusal with a stable `code`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown serving deployment error code")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ServingDeploymentActor:
    """The controller's own identity, never a request body."""

    actor_type: str
    actor_id: str
    request_id: str


class ServingDeployment(Base):
    """One serving deployment (`0055_serving_deployments.py`)."""

    __tablename__ = "serving_deployments"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deployment_key: Mapped[str] = mapped_column(String(64), nullable=False)
    serving_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    serving_config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    weights_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    vllm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    health_endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # FTF-1006-P3a (0068): the REFERENCE of this deployment's own engine key, never a value
    engine_key_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # FTF-1006-P2b-A1 (0077): the tool-call parser the deployment was COMPILED with (None: no tool
    # calls, or a row written before 0077); immutable, and what its `tool_calls` status reads
    tool_call_parser: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    terminated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


@dataclass(frozen=True)
class ApprovedServingVersion:
    """A version that passed the gate, and the artifact facts the controller re-verifies."""

    version: ModelVersion
    artifact: TrainableArtifact


def approve_for_serving(
    session: Session, context: TenantContext, project_id: uuid.UUID, model_version_id: uuid.UUID
) -> ApprovedServingVersion:
    if not isinstance(project_id, uuid.UUID) or not isinstance(model_version_id, uuid.UUID):
        raise ServingDeploymentError("invalid_request")
    try:
        version = get_model_version(session, context, project_id, model_version_id)
    except ModelVersionNotFoundError:
        raise ServingDeploymentError("model_version_not_found") from None
    if not is_validated(session, context, version) or not _active_roles(session, context, version):
        raise ServingDeploymentError("model_version_not_approved")
    if (
        version.import_kind != "full_weight"
        or version.adapter_only
        or version.trainable_artifact_id is None
    ):
        # an adapter is never the served base: it is served on top of one (FTF-1004,
        # `approve_adapter_for_serving`)
        raise ServingDeploymentError("not_weight_backed")
    artifact = _artifact_of(session, context, version.trainable_artifact_id)
    if artifact is None or not _weights_artifact_usable(version, artifact):
        raise ServingDeploymentError("artifact_not_usable")
    if not _license_accepted(artifact):
        raise ServingDeploymentError("license_not_accepted")
    if artifact.source_type != "local_filesystem":
        raise ServingDeploymentError("artifact_source_not_supported")
    return ApprovedServingVersion(version=version, artifact=artifact)


@dataclass(frozen=True)
class ApprovedServingAdapter:
    """An adapter version that passed the gate, its artifact, and the recorded weights digest of
    the base version it was imported against (its `parent_model_version_id`)."""

    version: ModelVersion
    artifact: TrainableArtifact
    base_weights_digest: str
    # FTF-0716: where serving finds the adapter's files under an approved root, as a relative
    # `local_filesystem` path: the artifact's own `source_uri` for a local artifact, the verified
    # materialised copy's location for a factory package.
    local_source_uri: str


def _local_copy(
    version: ModelVersion, artifact: TrainableArtifact, approved_roots: Sequence[Path]
) -> str | None:
    """The relative location serving reads the adapter from, or None. A `local_filesystem`
    artifact is its own `source_uri`. A factory-trained package (`private_s3`, FTF-0715) is served
    only from its materialised copy (FTF-0716 `artifact_reload_inference`): found under exactly ONE
    approved root and resolving, now, to the version's `weights_digest`."""
    if artifact.source_type == "local_filesystem":
        return artifact.source_uri
    location = materialised_location(artifact.source_uri)
    if (
        # a `private_s3` source exactly (`is_adapter_package` refuses every other source type)
        not is_adapter_package(artifact.source_type, artifact.source_uri)
        or version.origin != "factory_trained"
        or location is None
    ):
        return None
    found = [root for root in approved_roots if (Path(root) / location).exists()]
    if len(found) != 1:
        return None
    try:
        resolved = resolve_local_artifact(found[0], location)
    except (LocalArtifactResolutionError, OSError, ValueError):
        return None
    digest = f"sha256:{resolved.manifest_sha256}"
    if not hmac.compare_digest(digest.encode(), str(version.weights_digest).encode()):
        return None
    return location


def approve_adapter_for_serving(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    adapter_version_id: uuid.UUID,
    *,
    approved_roots: Sequence[Path] = (),
) -> ApprovedServingAdapter:
    """FTF-1004: the gate for one adapter served on top of a base, by version id only. A missing
    version, another project's or organization's (row-level security), one that is not an adapter,
    not validated, with no active role (never assigned, or revoked), whose artifact is not ready,
    licensed and local, or whose base version cannot be read: ONE answer, `adapter_not_approved`,
    so the refusal tells a caller nothing about what exists elsewhere. "Local" (FTF-0716) is a
    `local_filesystem` artifact, or a factory-trained package whose verified materialised copy is
    under exactly one of `approved_roots` with the version's digest, re-checked here."""
    if not isinstance(project_id, uuid.UUID) or not isinstance(adapter_version_id, uuid.UUID):
        raise ServingDeploymentError("invalid_request")
    refused = ServingDeploymentError("adapter_not_approved")
    try:
        version = get_model_version(session, context, project_id, adapter_version_id)
    except ModelVersionNotFoundError:
        raise refused from None
    if (
        version.import_kind != "adapter"
        or not version.adapter_only
        or version.trainable_artifact_id is None
        or version.parent_model_version_id is None
        or not is_validated(session, context, version)
        or not _active_roles(session, context, version)
    ):
        raise refused
    artifact = _artifact_of(session, context, version.trainable_artifact_id)
    if (
        artifact is None
        or not _weights_artifact_usable(version, artifact)
        or not _license_accepted(artifact)
    ):
        raise refused
    local_source_uri = _local_copy(version, artifact, approved_roots)
    if local_source_uri is None:
        raise refused
    try:
        base = get_model_version(session, context, project_id, version.parent_model_version_id)
    except ModelVersionNotFoundError:
        raise refused from None
    if not base.weights_digest:
        raise refused
    return ApprovedServingAdapter(
        version=version,
        artifact=artifact,
        base_weights_digest=str(base.weights_digest),
        local_source_uri=local_source_uri,
    )


def _constraint(exc: DBAPIError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


def _check_fields(**fields: object) -> None:
    patterns = {
        "deployment_key": _KEY,
        "serving_config_sha256": _SHA256,
        "weights_digest": _DIGEST,
        "vllm_version": _PRINTABLE,
        "endpoint": _PRINTABLE,
        "health_endpoint": _PRINTABLE,
        "provider_ref": _PRINTABLE,
    }
    for name, pattern in patterns.items():
        value = fields[name]
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            raise ServingDeploymentError("invalid_request")
    if fields["serving_provider"] not in PROVIDERS:
        raise ServingDeploymentError("invalid_request")


def create_deployment(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    deployment_key: str,
    serving_provider: str,
    serving_config_sha256: str,
    weights_digest: str,
    vllm_version: str,
    endpoint: str,
    health_endpoint: str,
    provider_ref: str,
    deployment_id: uuid.UUID | None = None,
    engine_key_ref: str | None = None,
    tool_call_parser: str | None = None,
) -> ServingDeployment:
    """A new `starting` record. `deployment_id` lets a controller name the record before it
    exists (FTF-1003-P4: the BYOC pod is planned with its deployment's id); a duplicate id is
    refused by the primary key like any other collision."""
    if deployment_id is not None and type(deployment_id) is not uuid.UUID:
        raise ServingDeploymentError("invalid_request")
    if engine_key_ref is not None and (
        type(engine_key_ref) is not str or _ENGINE_KEY_REF.fullmatch(engine_key_ref) is None
    ):
        # a reference of this deployment's own key, never a value (FTF-1006-P3a)
        raise ServingDeploymentError("invalid_request")
    if engine_key_ref is not None and f"/deployments/{deployment_id}/" not in engine_key_ref:
        # the key is this record's own: its reference names this record's id
        raise ServingDeploymentError("invalid_request")
    if tool_call_parser is not None and tool_call_parser not in TOOL_CALL_PARSERS:
        # FTF-1006-P2b-A1: the compiled parser, one of the pinned names (0077's check, too)
        raise ServingDeploymentError("invalid_request")
    _check_fields(
        deployment_key=deployment_key,
        serving_provider=serving_provider,
        serving_config_sha256=serving_config_sha256,
        weights_digest=weights_digest,
        vllm_version=vllm_version,
        endpoint=endpoint,
        health_endpoint=health_endpoint,
        provider_ref=provider_ref,
    )
    approved = approve_for_serving(session, context, project_id, model_version_id)
    recorded = approved.version.weights_digest
    if not isinstance(recorded, str) or _DIGEST.fullmatch(recorded) is None:
        raise ServingDeploymentError("artifact_not_usable")
    if not hmac.compare_digest(recorded, weights_digest):
        raise ServingDeploymentError("artifact_not_usable")
    deployment = ServingDeployment(
        id=deployment_id or uuid.uuid4(),
        organization_id=context.organization_id,
        project_id=project_id,
        model_version_id=model_version_id,
        deployment_key=deployment_key,
        serving_provider=serving_provider,
        serving_config_sha256=serving_config_sha256,
        weights_digest=weights_digest,
        vllm_version=vllm_version,
        endpoint=endpoint,
        health_endpoint=health_endpoint,
        provider_ref=provider_ref,
        state=STARTING,
        created_by=actor.actor_id,
        engine_key_ref=engine_key_ref,
        tool_call_parser=tool_call_parser,
    )
    try:
        with session.begin_nested():
            session.add(deployment)
            session.flush()
    except IntegrityError as exc:
        code = _INDEX_CODES.get(_constraint(exc) or "")
        if code is None:
            raise
        raise ServingDeploymentError(code) from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="serving_deployment.create",
        resource_type=_RESOURCE,
        resource_id=str(deployment.id),
        request_id=actor.request_id,
        details={
            "model_version_id": str(model_version_id),
            "serving_provider": serving_provider,
            "serving_config_sha256": serving_config_sha256,
        },
    )
    return deployment


def tool_calls_of(
    session: Session, context: TenantContext, project_id: uuid.UUID, deployment_id: uuid.UUID
) -> str:
    """FTF-1006-P2: whether this deployment serves tool calls: `served`, `not_served` or `unknown`
    (the deployment is not readable in this tenant and project). FTF-1006-P2b-A1: read from the
    parser the deployment was COMPILED with (its own `tool_call_parser`, 0077), never from the
    model version's record, so a re-validation that rewrites the record cannot flip it without a
    recompile. A row written before 0077 has no parser and answers `not_served` (no backfill)."""
    try:
        deployment = get_deployment(session, context, project_id, deployment_id)
    except ServingDeploymentError:
        return TOOL_CALLS_UNKNOWN
    return TOOL_CALLS_NOT_SERVED if deployment.tool_call_parser is None else TOOL_CALLS_SERVED


def get_deployment(
    session: Session, context: TenantContext, project_id: uuid.UUID, deployment_id: uuid.UUID
) -> ServingDeployment:
    if not isinstance(project_id, uuid.UUID) or not isinstance(deployment_id, uuid.UUID):
        raise ServingDeploymentError("invalid_request")
    statement = select(ServingDeployment).where(
        ServingDeployment.organization_id == context.organization_id,
        ServingDeployment.project_id == project_id,
        ServingDeployment.id == deployment_id,
    )
    found: ServingDeployment | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    if found is None:
        raise ServingDeploymentError("deployment_not_found")
    return found


def transition_deployment(
    session: Session,
    context: TenantContext,
    actor: ServingDeploymentActor,
    *,
    project_id: uuid.UUID,
    deployment_id: uuid.UUID,
    observed: str,
    state: str,
    failure_code: str | None = None,
) -> ServingDeployment:
    target = _TARGETS.get(state) if observed in _TARGETS else None
    if target is None:
        raise ServingDeploymentError("invalid_request")
    code_required, code_allowed, closes = target
    if failure_code is None and code_required:
        raise ServingDeploymentError("invalid_request")
    if failure_code is not None and (not code_allowed or _CODE.fullmatch(failure_code) is None):
        raise ServingDeploymentError("invalid_request")
    current = get_deployment(session, context, project_id, deployment_id)
    values: dict[str, object] = {"state": state, "updated_at": func.now()}
    if failure_code is not None:
        values["failure_code"] = failure_code
    if closes:
        values["terminated_at"] = func.now()
    statement = (
        update(ServingDeployment)
        .filter_by(organization_id=context.organization_id, id=current.id, state=observed)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    try:
        with session.begin_nested():
            result = execute_tenant_scoped(session, context.organization_id, statement)
    except DBAPIError as exc:
        if "serving_deployment_transition_refused" in str(exc.orig):
            raise ServingDeploymentError("transition_refused") from None
        raise
    if result.rowcount != 1:
        raise ServingDeploymentError("state_changed")
    session.refresh(current)
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="serving_deployment.transition",
        resource_type=_RESOURCE,
        resource_id=str(current.id),
        request_id=actor.request_id,
        details={"from": observed, "to": state, "failure_code": failure_code},
    )
    return current
