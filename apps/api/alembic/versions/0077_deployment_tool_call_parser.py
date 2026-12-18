"""The compiled tool-call parser of a serving deployment (FTF-1006-P2b-A1; Sections 34-36).

`serving_deployments` gains `tool_call_parser`: the engine tool-call parser the deployment's
serving configuration was COMPILED with (the plan's `tool_call_parser`), written once at create.
A deployment's `tool_calls` status reads this column, never the model version's record: a later
re-validation that rewrites the version's parser cannot change what a running deployment serves
without a new deployment (a recompile). NULL means the deployment was compiled without tool calls,
or was written before this revision (there is no backfill from the version record: such a row
answers as served without tool calls, the fail-closed answer it gave before).

`ck_serving_deployments_tool_call_parser`: NULL or one of the pinned parser names (0062's table,
frozen here as revisions are). The column is immutable after insert: 0055's lifecycle trigger
function is replaced with the same body (0068's, `engine_key_ref` included) plus this column, and
restored on downgrade.

Row-level security, the `tenant_isolation` policy and the `sovra_app` grants are unchanged: the
table keeps ENABLE + FORCE RLS, and the existing table-level INSERT covers the new column.

Downgrade refuses while any row records a parser (the column cannot be dropped without losing a
recorded fact).

Revision ID: 0077_deployment_tool_call_parser
Revises: 0072_checkpoint_publications
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0077_deployment_tool_call_parser"
# Chains on main's head (0072, which follows 0073; the number is the Control plane's)
down_revision = "0072_checkpoint_publications"
branch_labels = None
depends_on = None

_TABLE = "serving_deployments"
_COLUMN = "tool_call_parser"
_CHECK = "ck_serving_deployments_tool_call_parser"
_PARSERS = ("hermes", "llama3_json", "mistral")
_ENGINE_KEY = "OR NEW.engine_key_ref IS DISTINCT FROM OLD.engine_key_ref "


def _lifecycle(extra: str) -> str:
    """0055's `serving_deployments_lifecycle` (as 0068 left it), with `extra` added to its
    immutable columns."""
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
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(32), nullable=True))
    names = ", ".join(f"'{parser}'" for parser in _PARSERS)
    op.create_check_constraint(_CHECK, _TABLE, f"{_COLUMN} IS NULL OR {_COLUMN} IN ({names})")
    op.execute(
        _lifecycle(_ENGINE_KEY + "OR NEW.tool_call_parser IS DISTINCT FROM OLD.tool_call_parser ")
    )


def downgrade() -> None:
    # The check must see every tenant's rows (0054's pattern): FORCE RLS is lifted for it only.
    op.execute(f"ALTER TABLE {_TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {_TABLE} WHERE {_COLUMN} IS NOT NULL) THEN "
        "RAISE EXCEPTION 'serving_deployments_tool_call_parser_present'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(_lifecycle(_ENGINE_KEY))
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
