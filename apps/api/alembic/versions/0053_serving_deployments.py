"""Serving deployments: the vLLM serving controller's durable record (FTF-1003-P2; Sections 6.22,
34-36, 65.1, 77.4).

The "separately claimed migration prerequisite" the FTF-1003 packet allows (Control-plane ruling,
2026-12-02; spec/addenda/FTF-1004A.json names the deployment record FTF-1003's). One row per
serving deployment the controller started: which approved model version it serves, on which
provider, under which compiled serving configuration (`serving_config_sha256`, the FTF-1003-P1
identity hash; it lives here because `model_versions` is INSERT-only), at which internal endpoint,
and its lifecycle state as observed from the real engine process and its real health probe.

- Lifecycle (`state`): `starting` -> `ready` | `failed` | `unknown` | `terminated`; `ready` ->
  `failed` | `unknown` | `terminated`; `unknown` -> `ready` | `failed` | `terminated`; `failed` ->
  `terminated`; `terminated` is final. A trigger refuses every other transition and any change to
  an identity column; `sovra_app` has SELECT, INSERT and a column-level UPDATE on `state`,
  `failure_code`, `updated_at` and `terminated_at` only, and no DELETE.
- Exclusive: one live (non-terminated) deployment per (organization, project, deployment key), and
  one live deployment per internal endpoint and per controller health endpoint whichever
  organization asks (a unique index is
  enforced across tenants even though row-level security hides the other tenant's row).
- Content-free: ids, digests, a printable key and endpoint, a typed failure code, timestamps.
- ENABLE + FORCE row-level security with the `tenant_isolation` policy every prior migration uses
  (Section 65.1).

Revision ID: 0053_serving_deployments
Revises: 0049_evaluation_case_artifacts (temporary; the Control plane sets the real parent)
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0053_serving_deployments"
down_revision = "0049_evaluation_case_artifacts"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "serving_deployments"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_STATES = "('starting', 'ready', 'failed', 'unknown', 'terminated')"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "organizations.id", ondelete="RESTRICT", name="fk_serving_deployments_org"
            ),
            nullable=False,
        ),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("deployment_key", sa.String(64), nullable=False),
        sa.Column("serving_provider", sa.String(32), nullable=False),
        sa.Column("serving_config_sha256", sa.String(64), nullable=False),
        sa.Column("weights_digest", sa.String(71), nullable=False),
        sa.Column("vllm_version", sa.String(32), nullable=False),
        sa.Column("endpoint", sa.String(128), nullable=False),
        sa.Column("health_endpoint", sa.String(128), nullable=False),
        sa.Column("provider_ref", sa.String(128), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("terminated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name="fk_serving_deployments_project",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "model_version_id"],
            ["model_versions.organization_id", "model_versions.id"],
            ondelete="RESTRICT",
            name="fk_serving_deployments_model_version",
        ),
        sa.UniqueConstraint("organization_id", "id", name="uq_serving_deployments_org_id"),
        sa.CheckConstraint(
            "serving_provider IN ('local_nvidia', 'byoc_kubernetes')",
            name="ck_serving_deployments_provider",
        ),
        sa.CheckConstraint(f"state IN {_STATES}", name="ck_serving_deployments_state"),
        sa.CheckConstraint(
            "(state = 'terminated') = (terminated_at IS NOT NULL)",
            name="ck_serving_deployments_terminated",
        ),
        sa.CheckConstraint(
            "(state = 'failed') <= (failure_code IS NOT NULL) "
            "AND (failure_code IS NULL OR state IN ('failed', 'terminated'))",
            name="ck_serving_deployments_failure_code",
        ),
        sa.CheckConstraint(
            "serving_config_sha256 ~ '^[0-9a-f]{64}$' AND weights_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_serving_deployments_digests",
        ),
        sa.CheckConstraint(
            "deployment_key ~ '^[a-z0-9][a-z0-9._-]{0,63}$' AND length(endpoint) > 0 "
            "AND length(health_endpoint) > 0 AND length(provider_ref) > 0 "
            "AND (failure_code IS NULL OR failure_code ~ '^[a-z][a-z0-9_]{0,63}$')",
            name="ck_serving_deployments_identity",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        "uq_serving_deployments_live_key",
        TABLE,
        ["organization_id", "project_id", "deployment_key"],
        unique=True,
        postgresql_where=sa.text("state <> 'terminated'"),
    )
    op.create_index(
        "uq_serving_deployments_live_endpoint",
        TABLE,
        ["endpoint"],
        unique=True,
        postgresql_where=sa.text("state <> 'terminated'"),
    )
    op.create_index(
        "uq_serving_deployments_live_health_endpoint",
        TABLE,
        ["health_endpoint"],
        unique=True,
        postgresql_where=sa.text("state <> 'terminated'"),
    )
    op.execute(
        "CREATE FUNCTION serving_deployments_lifecycle() RETURNS trigger AS $$ BEGIN "
        "IF NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id "
        "OR NEW.project_id <> OLD.project_id OR NEW.model_version_id <> OLD.model_version_id "
        "OR NEW.deployment_key <> OLD.deployment_key "
        "OR NEW.serving_provider <> OLD.serving_provider "
        "OR NEW.serving_config_sha256 <> OLD.serving_config_sha256 "
        "OR NEW.weights_digest <> OLD.weights_digest OR NEW.vllm_version <> OLD.vllm_version "
        "OR NEW.endpoint <> OLD.endpoint OR NEW.health_endpoint <> OLD.health_endpoint "
        "OR NEW.provider_ref <> OLD.provider_ref OR NEW.created_by <> OLD.created_by "
        "OR NEW.created_at <> OLD.created_at "
        "OR NOT ((OLD.state = NEW.state AND OLD.state IN ('ready', 'unknown', 'starting')) "
        "OR (OLD.state = 'starting' AND NEW.state IN ('ready', 'failed', 'unknown', 'terminated')) "
        "OR (OLD.state = 'ready' AND NEW.state IN ('failed', 'unknown', 'terminated')) "
        "OR (OLD.state = 'unknown' AND NEW.state IN ('ready', 'failed', 'terminated')) "
        "OR (OLD.state = 'failed' AND NEW.state = 'terminated')) "
        "OR (OLD.failure_code IS NOT NULL AND NEW.failure_code IS DISTINCT FROM OLD.failure_code) "
        "THEN RAISE EXCEPTION 'serving_deployment_transition_refused' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW; END; $$ LANGUAGE plpgsql"
    )
    op.execute(
        f"CREATE TRIGGER serving_deployments_lifecycle BEFORE UPDATE ON {TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION serving_deployments_lifecycle()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(
        f"GRANT UPDATE (state, failure_code, updated_at, terminated_at) ON {TABLE} "
        f'TO "{APP_ROLE_NAME}"'
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS serving_deployments_lifecycle ON {TABLE}")
    op.execute("DROP FUNCTION IF EXISTS serving_deployments_lifecycle()")
    op.drop_index("uq_serving_deployments_live_health_endpoint", table_name=TABLE)
    op.drop_index("uq_serving_deployments_live_endpoint", table_name=TABLE)
    op.drop_index("uq_serving_deployments_live_key", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
