"""The serving gate as `serving stage` re-runs it (FTF-1008-P2): `serving_gate` for a deployment's
recorded version, and `lock_gate_rows`, which locks FOR SHARE what that gate reads and a
revocation writes before the gate runs at commit. Neither touches the gateway alias binding table
(FTF-1006-P3a-F2 keeps that table's only row lock on the registration path)."""

from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.artifacts.artifact_schema import TrainableArtifact
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.model_versions.model_role_schema import ModelRoleAssignment
from app.model_versions.model_version_schema import ModelVersion
from app.serving.serving_deployment_store import (
    ServingDeploymentError,
    approve_adapter_for_serving,
    approve_for_serving,
)

__all__ = ["lock_gate_rows", "serving_gate"]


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
