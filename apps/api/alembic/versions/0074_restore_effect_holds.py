"""Restore effect holds (FTF-1603-P1, Sections 48, 71, 77, 81).

A restored system starts PAUSED: restored workflow history, leases, jobs and deployments must not
relaunch paid work, and a dataset grant revoked after the backup must not come back into use. The
hold is the durable record of that pause, one row per organisation per restore.

- `restore_effect_holds`: PK (organization_id, restore_id). One row is written for every
  organisation before any worker is pointed at the restored database, and it stays until the
  restore operator releases it.
  - `released_at`, `released_by` and `release_evidence_sha256` are NULL while the hold is active
    and all three are set together when it is released (CHECK). A release is final: the guard
    trigger refuses any second release, any other column change, any insert that is already
    released, and every DELETE from any role.
  - ENABLE + FORCE row-level security with the `tenant_isolation` policy on
    `app.current_organization_id` (no allow-all policy).
- `sovra_app` (every worker and API process) may only SELECT: it can read a hold, never write or
  clear one. `sovra_restore_operator` (NOLOGIN; a deployment grants it to the restore operator's
  login) may SELECT, INSERT and UPDATE only the three release columns. Nothing may DELETE.

The live gate is `apps/api/app/operations/effect_hold_store.py` (`assert_effects_released`) and the
orchestrator is `scripts/restore_automation.py`.

Downgrade refuses while any hold is active: dropping the table would forget a restored system that
has not been released.

Revision ID: 0074_restore_effect_holds
Revises: 0073_deployment_stagings
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0074_restore_effect_holds"
# The Control plane assigns the number and the order (0069 to 0072 are in open pull requests); it
# re-points this to the head it merges after.
down_revision = "0073_deployment_stagings"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
OPERATOR_ROLE_NAME = "sovra_restore_operator"
TABLE = "restore_effect_holds"
GUARD = "restore_effect_holds_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_IDENTITY = ("organization_id", "restore_id", "backup_id", "created_by", "created_at")
_CHANGED = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in _IDENTITY)

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ BEGIN "
    "IF TG_OP = 'DELETE' THEN "
    "RAISE EXCEPTION 'restore_effect_hold_immutable' USING ERRCODE = '23514'; END IF; "
    "IF TG_OP = 'INSERT' THEN "
    "IF NEW.released_at IS NOT NULL OR NEW.released_by IS NOT NULL "
    "OR NEW.release_evidence_sha256 IS NOT NULL THEN "
    "RAISE EXCEPTION 'restore_effect_hold_release_refused' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END IF; "
    f"IF {_CHANGED} OR OLD.released_at IS NOT NULL OR NEW.released_at IS NULL THEN "
    "RAISE EXCEPTION 'restore_effect_hold_release_refused' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    # A role cannot be created twice in one cluster, and one cluster may host several databases.
    op.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles "
        f"WHERE rolname = '{OPERATOR_ROLE_NAME}') THEN "
        f'CREATE ROLE "{OPERATOR_ROLE_NAME}" NOLOGIN; END IF; END $$'
    )
    op.create_table(
        TABLE,
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restore_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("backup_id", sa.String(128), nullable=False),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_by", sa.String(200), nullable=True),
        sa.Column("release_evidence_sha256", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("organization_id", "restore_id", name=f"pk_{TABLE}"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="RESTRICT",
            name=f"fk_{TABLE}_organization",
        ),
        sa.CheckConstraint(
            "(released_at IS NULL) = (released_by IS NULL) "
            "AND (released_at IS NULL) = (release_evidence_sha256 IS NULL) "
            "AND (release_evidence_sha256 IS NULL OR release_evidence_sha256 ~ '^[0-9a-f]{64}$')",
            name=f"ck_{TABLE}_release",
        ),
        sa.CheckConstraint("length(backup_id) > 0", name=f"ck_{TABLE}_backup"),
    )
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{OPERATOR_ROLE_NAME}"')
    op.execute(
        f"GRANT UPDATE (released_at, released_by, release_evidence_sha256) ON {TABLE} "
        f'TO "{OPERATOR_ROLE_NAME}"'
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
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE} WHERE released_at IS NULL) "
        "THEN RAISE EXCEPTION 'restore_effect_holds_active'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{OPERATOR_ROLE_NAME}"')
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_table(TABLE)
