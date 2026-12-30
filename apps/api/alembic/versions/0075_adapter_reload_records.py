"""Adapter reload records (FTF-0716-P4, Sections 13-17, 68, 77; CAP-09).

One row per reload probe of a factory adapter (FTF-0716-P2, `training-job reload-probe`): what the
adapter answered on one serving profile and everything that answer is bound to. It is the
reference FTF-1004-F1 compares a served route's answer with (exact equality, same profile only).

- `adapter_reload_records`, APPEND-ONLY: a trigger refuses every UPDATE and DELETE from any role,
  and `sovra_app` holds SELECT and INSERT only. A later probe is a new row; the newest row of a
  binding decides (`seq`, an identity column, orders rows even within one transaction).
  - Status is `smoke_passed` or `smoke_failed` only. The CHECK admits no qualification value: a
    reload probe is a smoke check, and full qualification is FTF-0611's sealed evaluation run,
    never a row here, so a smoke record can never be read as qualification.
  - `max_logit_delta`, the largest change the adapter made to any logit of the probe sequence, is
    recorded with the status (finite and above zero for `smoke_passed`), so a vanishing but
    positive change stays visible.
  - `smoke_passed` carries both answers' sha256 and the adapted answer's token ids; a failure code
    exactly when `smoke_failed`, which carries no answer; the writer is never blank.
  - `simulated` is recorded for every row; a reader never treats a simulated row as evidence.
  - At insert the trigger requires the binding to be the registry's: the version an adapter
    (`adapter_only`) whose parent is `base_model_version_id`, the adapter digest that version's
    `weights_digest`, and the base digest the base version's.
  - Composite foreign keys keep every reference inside the organisation (project, adapter version,
    base version).
  - ENABLE + FORCE row-level security with the `tenant_isolation` policy on
    `app.current_organization_id`.

Downgrade refuses while any row exists: dropping the table would forget recorded references.

Revision ID: 0075_adapter_reload_records
Revises: 0073_deployment_stagings
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0075_adapter_reload_records"
# The Control plane assigns the number (0075) and the order; it points at main's single head when
# the pull request opens (ready-order rule) and is re-pointed to the head it merges after.
down_revision = "0073_deployment_stagings"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "adapter_reload_records"
GUARD = "adapter_reload_records_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
STATUSES = ("smoke_passed", "smoke_failed")
_SHA = "'^[0-9a-f]{64}$'"
_DIGEST = "'^sha256:[0-9a-f]{64}$'"

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE a RECORD; b RECORD; BEGIN "
    "IF TG_OP <> 'INSERT' THEN "
    "RAISE EXCEPTION 'adapter_reload_record_append_only' USING ERRCODE = '23514'; END IF; "
    "SELECT * INTO a FROM model_versions WHERE organization_id = NEW.organization_id "
    "AND id = NEW.model_version_id; "
    "SELECT * INTO b FROM model_versions WHERE organization_id = NEW.organization_id "
    "AND id = NEW.base_model_version_id; "
    "IF a.id IS NULL OR b.id IS NULL OR NOT a.adapter_only "
    "OR a.project_id <> NEW.project_id OR b.project_id <> NEW.project_id "
    "OR a.parent_model_version_id IS DISTINCT FROM NEW.base_model_version_id "
    "OR a.weights_digest IS DISTINCT FROM NEW.adapter_weights_digest "
    "OR b.weights_digest IS DISTINCT FROM NEW.base_weights_digest THEN "
    "RAISE EXCEPTION 'adapter_reload_record_binding_mismatch' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False, unique=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("base_model_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("adapter_weights_digest", sa.String(71), nullable=False),
        sa.Column("base_weights_digest", sa.String(71), nullable=False),
        sa.Column("probe_prompt_sha256", sa.String(64), nullable=False),
        sa.Column("decoding_sha256", sa.String(64), nullable=False),
        sa.Column("serving_profile", sa.String(64), nullable=False),
        sa.Column("simulated", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("max_logit_delta", sa.Float(precision=53), nullable=True),
        sa.Column("answer_sha256", sa.String(64), nullable=True),
        sa.Column("base_answer_sha256", sa.String(64), nullable=True),
        sa.Column("answer_token_ids", postgresql.JSONB(), nullable=True),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name="fk_adapter_reload_records_project",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "model_version_id"],
            ["model_versions.organization_id", "model_versions.id"],
            ondelete="RESTRICT",
            name="fk_adapter_reload_records_adapter_version",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "base_model_version_id"],
            ["model_versions.organization_id", "model_versions.id"],
            ondelete="RESTRICT",
            name="fk_adapter_reload_records_base_version",
        ),
        sa.CheckConstraint(f"status IN {_in(STATUSES)}", name="ck_adapter_reload_records_status"),
        sa.CheckConstraint(
            "(status = 'smoke_failed') = (failure_code IS NOT NULL) "
            "AND (failure_code IS NULL OR failure_code ~ '^[a-z][a-z0-9_]{0,63}$')",
            name="ck_adapter_reload_records_failure",
        ),
        sa.CheckConstraint(
            "status <> 'smoke_passed' OR (max_logit_delta IS NOT NULL AND max_logit_delta > 0 "
            "AND max_logit_delta < 'Infinity'::float8 AND answer_sha256 IS NOT NULL "
            "AND base_answer_sha256 IS NOT NULL AND answer_token_ids IS NOT NULL "
            "AND jsonb_typeof(answer_token_ids) = 'array')",
            name="ck_adapter_reload_records_passed",
        ),
        sa.CheckConstraint(
            "status <> 'smoke_failed' OR (answer_sha256 IS NULL AND base_answer_sha256 IS NULL "
            "AND answer_token_ids IS NULL)",
            name="ck_adapter_reload_records_failed",
        ),
        sa.CheckConstraint("length(created_by) > 0", name="ck_adapter_reload_records_actor"),
        sa.CheckConstraint(
            f"adapter_weights_digest ~ {_DIGEST} AND base_weights_digest ~ {_DIGEST} "
            f"AND probe_prompt_sha256 ~ {_SHA} AND decoding_sha256 ~ {_SHA} "
            f"AND (answer_sha256 IS NULL OR answer_sha256 ~ {_SHA}) "
            f"AND (base_answer_sha256 IS NULL OR base_answer_sha256 ~ {_SHA}) "
            # `:` never directly before a name character: SQLAlchemy would read `:_` as a bind
            "AND serving_profile ~ '^[a-z0-9][a-z0-9._:-]{0,63}$'",
            name="ck_adapter_reload_records_identity",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(f"ix_{TABLE}_binding", TABLE, ["model_version_id", "serving_profile", "seq"])
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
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
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE}) "
        "THEN RAISE EXCEPTION 'adapter_reload_records_present'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_table(TABLE)
