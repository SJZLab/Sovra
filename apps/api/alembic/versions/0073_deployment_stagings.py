"""Deployment stagings (FTF-1008-P1, Sections 34-38, 77, 81).

A staging record is the immutable candidate a served deployment offers for qualification: the
model version, the serving deployment and its gateway alias binding, and the identity they were
staged with (alias, gateway model id, serving config, weights digest, engine). It is a NEW record:
its states are Section 37's staging prefix, never `serving_deployments` states.

- `deployment_stagings`: one row per staging attempt.
  - States `created -> staging -> qualified | failed | blocked` and `qualified -> withdrawn`. The
    CHECK admits no approval, canary or production state (FTF-1101/1103/1104 own those), so a
    staging can never stand for production adoption.
  - Identity is trigger-immutable after insert: model_version_id, serving_deployment_id,
    gateway_alias_binding_id, alias, gateway_model_id, serving_config_sha256, weights_digest and
    the engine (serving_provider, vllm_version, engine_key_ref), plus id, organization, project,
    created_by and created_at. At insert the trigger requires that identity to be exactly the
    deployment's and the binding's (the binding belongs to the deployment), and the row to start
    `created` with no failure code and no smoke evidence.
  - A failure code exactly when `failed` or `blocked`; smoke evidence (a SHA-256) exactly when
    `qualified` or `withdrawn`, and immutable once set.
  - Composite foreign keys keep every reference inside the organisation: project, model version,
    serving deployment and gateway alias binding (`uq_gateway_alias_bindings_org_id` is added as
    the target of the last).
  - At most one live (`created` / `staging` / `qualified`) staging per deployment.
  - ENABLE + FORCE row-level security with the `tenant_isolation` policy on
    `app.current_organization_id`.
  - `sovra_app` may SELECT, INSERT and UPDATE only `state`, `failure_code`,
    `smoke_evidence_sha256` and `updated_at`; it can never DELETE, and the trigger refuses a
    DELETE from any role.

Downgrade refuses while any staging is `staging` or `qualified`: dropping the table would forget a
candidate that may be under qualification or review.

Revision ID: 0073_deployment_stagings
Revises: 0068_gateway_alias_bindings
Create Date: 2026-12-17
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0073_deployment_stagings"
# The Control plane assigns the number and the order (0069 to 0072 are in open pull requests); it
# re-points this to the head it merges after.
down_revision = "0068_gateway_alias_bindings"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "deployment_stagings"
BINDINGS = "gateway_alias_bindings"
DEPLOYMENTS = "serving_deployments"
GUARD = "deployment_stagings_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
STATES = ("created", "staging", "qualified", "failed", "blocked", "withdrawn")
LIVE = ("created", "staging", "qualified")
IDENTITY = (
    "id",
    "organization_id",
    "project_id",
    "model_version_id",
    "serving_deployment_id",
    "gateway_alias_binding_id",
    "alias",
    "gateway_model_id",
    "serving_config_sha256",
    "weights_digest",
    "serving_provider",
    "vllm_version",
    "engine_key_ref",
    "created_by",
    "created_at",
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


_CHANGED = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in IDENTITY)

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE d RECORD; b RECORD; BEGIN "
    "IF TG_OP = 'DELETE' THEN "
    "RAISE EXCEPTION 'deployment_staging_immutable' USING ERRCODE = '23514'; END IF; "
    "IF TG_OP = 'INSERT' THEN "
    "IF NEW.state <> 'created' OR NEW.failure_code IS NOT NULL "
    "OR NEW.smoke_evidence_sha256 IS NOT NULL THEN "
    "RAISE EXCEPTION 'deployment_staging_transition_refused' USING ERRCODE = '23514'; END IF; "
    f"SELECT * INTO d FROM {DEPLOYMENTS} WHERE organization_id = NEW.organization_id "
    "AND id = NEW.serving_deployment_id; "
    f"SELECT * INTO b FROM {BINDINGS} WHERE organization_id = NEW.organization_id "
    "AND id = NEW.gateway_alias_binding_id; "
    "IF d.id IS NULL OR b.id IS NULL "
    "OR d.project_id <> NEW.project_id OR d.model_version_id <> NEW.model_version_id "
    "OR d.serving_config_sha256 <> NEW.serving_config_sha256 "
    "OR d.weights_digest <> NEW.weights_digest OR d.serving_provider <> NEW.serving_provider "
    "OR d.vllm_version <> NEW.vllm_version "
    "OR d.engine_key_ref IS DISTINCT FROM NEW.engine_key_ref "
    "OR b.deployment_id <> NEW.serving_deployment_id OR b.project_id <> NEW.project_id "
    "OR b.alias <> NEW.alias OR b.gateway_model_id IS DISTINCT FROM NEW.gateway_model_id THEN "
    "RAISE EXCEPTION 'deployment_staging_identity_mismatch' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END IF; "
    f"IF {_CHANGED} "
    "OR NOT ((OLD.state = 'created' AND NEW.state = 'staging') "
    "OR (OLD.state = 'staging' AND NEW.state IN ('qualified', 'failed', 'blocked')) "
    "OR (OLD.state = 'qualified' AND NEW.state = 'withdrawn')) "
    "OR (OLD.smoke_evidence_sha256 IS NOT NULL "
    "AND NEW.smoke_evidence_sha256 IS DISTINCT FROM OLD.smoke_evidence_sha256) "
    "THEN RAISE EXCEPTION 'deployment_staging_transition_refused' USING ERRCODE = '23514'; "
    "END IF; NEW.updated_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_gateway_alias_bindings_org_id", BINDINGS, ["organization_id", "id"]
    )
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("serving_deployment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("gateway_alias_binding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alias", sa.String(128), nullable=False),
        sa.Column("gateway_model_id", sa.String(128), nullable=False),
        sa.Column("serving_config_sha256", sa.String(64), nullable=False),
        sa.Column("weights_digest", sa.String(71), nullable=False),
        sa.Column("serving_provider", sa.String(32), nullable=False),
        sa.Column("vllm_version", sa.String(32), nullable=False),
        sa.Column("engine_key_ref", sa.String(512), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="created"),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("smoke_evidence_sha256", sa.String(64), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name="fk_deployment_stagings_project",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "model_version_id"],
            ["model_versions.organization_id", "model_versions.id"],
            ondelete="RESTRICT",
            name="fk_deployment_stagings_model_version",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "serving_deployment_id"],
            [f"{DEPLOYMENTS}.organization_id", f"{DEPLOYMENTS}.id"],
            ondelete="RESTRICT",
            name="fk_deployment_stagings_deployment",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "gateway_alias_binding_id"],
            [f"{BINDINGS}.organization_id", f"{BINDINGS}.id"],
            ondelete="RESTRICT",
            name="fk_deployment_stagings_binding",
        ),
        sa.CheckConstraint(f"state IN {_in(STATES)}", name="ck_deployment_stagings_state"),
        sa.CheckConstraint(
            "(state IN ('failed', 'blocked')) = (failure_code IS NOT NULL) "
            "AND (failure_code IS NULL OR failure_code ~ '^[a-z][a-z0-9_]{0,63}$')",
            name="ck_deployment_stagings_failure",
        ),
        sa.CheckConstraint(
            "(state IN ('qualified', 'withdrawn')) = (smoke_evidence_sha256 IS NOT NULL) "
            "AND (smoke_evidence_sha256 IS NULL OR smoke_evidence_sha256 ~ '^[0-9a-f]{64}$')",
            name="ck_deployment_stagings_smoke",
        ),
        sa.CheckConstraint(
            "serving_config_sha256 ~ '^[0-9a-f]{64}$' AND weights_digest ~ '^sha256:[0-9a-f]{64}$' "
            "AND alias ~ '^[a-z0-9][a-z0-9._/-]{0,127}$' AND length(gateway_model_id) > 0 "
            "AND length(engine_key_ref) > 0",
            name="ck_deployment_stagings_identity",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        f"uq_{TABLE}_live_deployment",
        TABLE,
        ["serving_deployment_id"],
        unique=True,
        postgresql_where=sa.text(f"state IN {_in(LIVE)}"),
    )
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(
        f"GRANT UPDATE (state, failure_code, smoke_evidence_sha256, updated_at) ON {TABLE} "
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
    # The check must see every tenant's rows (0054's pattern): FORCE RLS is lifted for it only.
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE} WHERE state IN ('staging', 'qualified')) "
        "THEN RAISE EXCEPTION 'deployment_stagings_live'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_table(TABLE)
    op.drop_constraint("uq_gateway_alias_bindings_org_id", BINDINGS, type_="unique")
