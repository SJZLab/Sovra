"""Restore effect holds (FTF-1603-P1, Sections 48-49, 77, 81).

A restore into a clean system brings back leases, serving records and workflow history that may
relaunch paid jobs or revoked dataset use. The restore operator therefore writes one HOLD per
organisation per restore id before any worker points at the restored database, and every effect
entry point refuses while its organisation holds one (`assert_effects_released`).

- `restore_effect_holds`: one row per organisation per restore id (`uq_..._org_restore`).
  - States `held -> released`. A hold is inserted `held` with no release fields; a release sets
    `released_at` and `released_by` exactly once. The trigger refuses any other update, any change
    to the identity (id, organization, restore id, created_by, created_at) and every DELETE, from
    any role.
  - `sovra_app` (every worker and API process) has SELECT only: it can read whether its own
    organisation is held and can never insert, release or delete one. The restore operator is the
    privileged connection that already runs `pg_restore` (a superuser or the schema owner); it is
    the only writer.
  - ENABLE + FORCE row-level security with the `tenant_isolation` policy on
    `app.current_organization_id`, so a process scoped to one organisation never reads another's
    hold.

Downgrade refuses while any hold is still `held`: dropping the table would lift the pause.

Revision ID: 0074_restore_effect_holds
Revises: 0072_checkpoint_publications
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0074_restore_effect_holds"
# The Control plane assigns the number and the order (0069 to 0072 are in open pull requests); it
# re-points this to the head it merges after.
down_revision = "0072_checkpoint_publications"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "restore_effect_holds"
GUARD = "restore_effect_holds_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
IDENTITY = ("id", "organization_id", "restore_id", "created_by", "created_at")
_CHANGED = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in IDENTITY)

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ BEGIN "
    "IF TG_OP = 'DELETE' THEN "
    "RAISE EXCEPTION 'restore_effect_hold_immutable' USING ERRCODE = '23514'; END IF; "
    "IF TG_OP = 'INSERT' THEN "
    "IF NEW.state <> 'held' OR NEW.released_at IS NOT NULL OR NEW.released_by IS NOT NULL THEN "
    "RAISE EXCEPTION 'restore_effect_hold_transition_refused' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END IF; "
    f"IF {_CHANGED} OR OLD.state <> 'held' OR NEW.state <> 'released' THEN "
    "RAISE EXCEPTION 'restore_effect_hold_transition_refused' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restore_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="held"),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_by", sa.String(200), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="RESTRICT",
            name="fk_restore_effect_holds_organization",
        ),
        sa.UniqueConstraint("organization_id", "restore_id", name=f"uq_{TABLE}_org_restore"),
        sa.CheckConstraint("state IN ('held', 'released')", name=f"ck_{TABLE}_state"),
        sa.CheckConstraint(
            "(state = 'released') = (released_at IS NOT NULL AND released_by IS NOT NULL) "
            "AND (state = 'released' OR (released_at IS NULL AND released_by IS NULL))",
            name=f"ck_{TABLE}_release",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT ON {TABLE} TO "{APP_ROLE_NAME}"')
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
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE} WHERE state = 'held') "
        "THEN RAISE EXCEPTION 'restore_effect_holds_held'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_table(TABLE)
