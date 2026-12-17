"""Gateway alias bindings (FTF-1006-P3a, Sections 36, 77.3, 77.5, 81).

A served deployment is registered as a CANDIDATE alias in the organization's existing LiteLLM
gateway through that gateway's model-management API, using the connection's MANAGEMENT
binding, never its inference key.

- `serving_deployments.engine_key_ref`: the REFERENCE of the deployment's own engine key, minted
  at `serving start` (local placement) and stored in OpenBao under the host reference's path at
  `deployments/<deployment id>`. NULL for BYOC deployments and rows written before this
  revision. It is immutable after insert: 0055's lifecycle trigger function is replaced with the
  same body plus this column, and restored on downgrade.
- `litellm_connections.management_secret_ref`: a nullable secret REFERENCE (never a value) to
  the gateway management key. NULL means the connection has no management binding, and
  registration is refused (`management_binding_missing`). It is set through the same audited,
  role-checked update path as `secret_ref`. The existing `sovra_app` table-level UPDATE covers
  it; no grant changes.
- `uq_litellm_connections_org_id` (organization_id, id): the target of the composite foreign key
  below, so a binding can only point at a connection of its own organization.
- `gateway_alias_bindings`: one row per registration attempt of a deployment on a connection.
  It records the alias, the gateway's own model id, the state (`registering` -> `registered` |
  `failed` | `blocked`; `registered` -> `unregistered` | `unregister_failed`) and a typed failure
  code. It never holds a key: the engine key goes to the gateway and nowhere else.
  - Identity columns are immutable after insert, and only those transitions are allowed
    (trigger).
  - At most one live (`registering` / `registered`) binding per deployment and connection, and
    per alias and connection.
  - ENABLE + FORCE row-level security with the `tenant_isolation` policy on
    `app.current_organization_id`.
  - `sovra_app` may SELECT, INSERT and UPDATE only `state`, `failure_code`, `gateway_model_id`
    and `updated_at`; it can never DELETE.

Downgrade refuses while any binding is live (`registering` or `registered`): dropping the table
would forget a registration the gateway still holds.

Revision ID: 0068_gateway_alias_bindings
Revises: 0067_training_metric_attempts
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0068_gateway_alias_bindings"
down_revision = "0067_training_metric_attempts"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
CONNECTIONS = "litellm_connections"
DEPLOYMENTS = "serving_deployments"
TABLE = "gateway_alias_bindings"
GUARD = "gateway_alias_bindings_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_STATES = ("registering", "registered", "failed", "blocked", "unregistered", "unregister_failed")
_LIVE = "('registering', 'registered')"


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ BEGIN "
    "IF TG_OP = 'DELETE' THEN "
    "RAISE EXCEPTION 'gateway_alias_binding_immutable' USING ERRCODE = '23514'; END IF; "
    "IF NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id "
    "OR NEW.project_id <> OLD.project_id OR NEW.deployment_id <> OLD.deployment_id "
    "OR NEW.connection_id <> OLD.connection_id OR NEW.alias <> OLD.alias "
    "OR NEW.engine_endpoint <> OLD.engine_endpoint OR NEW.created_by <> OLD.created_by "
    "OR NEW.created_at <> OLD.created_at "
    "OR (OLD.gateway_model_id IS NOT NULL "
    "AND NEW.gateway_model_id IS DISTINCT FROM OLD.gateway_model_id) "
    "OR NOT ((OLD.state = 'registering' AND NEW.state IN ('registered', 'failed', 'blocked')) "
    "OR (OLD.state = 'registered' AND NEW.state IN ('unregistered', 'unregister_failed')) "
    "OR (OLD.state = 'unregister_failed' AND NEW.state IN ('unregistered', 'unregister_failed'))) "
    "OR (NEW.state = 'registered' AND NEW.gateway_model_id IS NULL) "
    "THEN RAISE EXCEPTION 'gateway_alias_binding_transition_refused' USING ERRCODE = '23514'; "
    "END IF; NEW.updated_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def _lifecycle(extra: str) -> str:
    """0055's `serving_deployments_lifecycle`, with `extra` added to its immutable columns."""
    return (
        "CREATE OR REPLACE FUNCTION serving_deployments_lifecycle() RETURNS trigger AS $$ BEGIN "
        "IF NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id "
        "OR NEW.project_id <> OLD.project_id OR NEW.model_version_id <> OLD.model_version_id "
        "OR NEW.deployment_key <> OLD.deployment_key "
        "OR NEW.serving_provider <> OLD.serving_provider "
        "OR NEW.serving_config_sha256 <> OLD.serving_config_sha256 "
        "OR NEW.weights_digest <> OLD.weights_digest OR NEW.vllm_version <> OLD.vllm_version "
        "OR NEW.endpoint <> OLD.endpoint OR NEW.health_endpoint <> OLD.health_endpoint "
        "OR NEW.provider_ref <> OLD.provider_ref OR NEW.created_by <> OLD.created_by "
        "OR NEW.created_at <> OLD.created_at "
        + extra
        + "OR NOT ((OLD.state = NEW.state AND OLD.state IN ('ready', 'unknown', 'starting')) "
        "OR (OLD.state = 'starting' AND NEW.state IN ('ready', 'failed', 'unknown', 'terminated')) "
        "OR (OLD.state = 'ready' AND NEW.state IN ('failed', 'unknown', 'terminated')) "
        "OR (OLD.state = 'unknown' AND NEW.state IN ('ready', 'failed', 'terminated')) "
        "OR (OLD.state = 'failed' AND NEW.state = 'terminated')) "
        "OR (OLD.failure_code IS NOT NULL AND NEW.failure_code IS DISTINCT FROM OLD.failure_code) "
        "THEN RAISE EXCEPTION 'serving_deployment_transition_refused' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW; END; $$ LANGUAGE plpgsql"
    )


def upgrade() -> None:
    # the per-deployment engine key's REFERENCE, immutable like every identity column
    op.add_column(DEPLOYMENTS, sa.Column("engine_key_ref", sa.String(512), nullable=True))
    op.execute(_lifecycle("OR NEW.engine_key_ref IS DISTINCT FROM OLD.engine_key_ref "))
    op.add_column(CONNECTIONS, sa.Column("management_secret_ref", sa.String(512), nullable=True))
    op.create_unique_constraint(
        "uq_litellm_connections_org_id", CONNECTIONS, ["organization_id", "id"]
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
        sa.Column("deployment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("connection_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alias", sa.String(128), nullable=False),
        sa.Column("engine_endpoint", sa.String(128), nullable=False),
        sa.Column("gateway_model_id", sa.String(128), nullable=True),
        sa.Column("state", sa.String(32), nullable=False, server_default="registering"),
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
        sa.ForeignKeyConstraint(
            ["organization_id", "deployment_id"],
            [f"{DEPLOYMENTS}.organization_id", f"{DEPLOYMENTS}.id"],
            ondelete="RESTRICT",
            name="fk_gateway_alias_bindings_deployment",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "connection_id"],
            [f"{CONNECTIONS}.organization_id", f"{CONNECTIONS}.id"],
            ondelete="RESTRICT",
            name="fk_gateway_alias_bindings_connection",
        ),
        sa.CheckConstraint(f"state IN {_in(_STATES)}", name="ck_gateway_alias_bindings_state"),
        sa.CheckConstraint(
            "alias ~ '^[a-z0-9][a-z0-9._/-]{0,127}$'", name="ck_gateway_alias_bindings_alias"
        ),
        sa.CheckConstraint(
            "(state IN ('failed', 'blocked', 'unregister_failed')) = (failure_code IS NOT NULL)",
            name="ck_gateway_alias_bindings_failure",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        f"uq_{TABLE}_live_deployment",
        TABLE,
        ["deployment_id", "connection_id"],
        unique=True,
        postgresql_where=sa.text(f"state IN {_LIVE}"),
    )
    op.create_index(
        f"uq_{TABLE}_live_alias",
        TABLE,
        ["connection_id", "alias"],
        unique=True,
        postgresql_where=sa.text(f"state IN {_LIVE}"),
    )
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(
        f"GRANT UPDATE (state, failure_code, gateway_model_id, updated_at) ON {TABLE} "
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
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE} WHERE state IN {_LIVE}) THEN "
        "RAISE EXCEPTION 'gateway_alias_bindings_live'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_table(TABLE)
    op.drop_constraint("uq_litellm_connections_org_id", CONNECTIONS, type_="unique")
    op.drop_column(CONNECTIONS, "management_secret_ref")
    op.execute(_lifecycle(""))
    op.drop_column(DEPLOYMENTS, "engine_key_ref")
