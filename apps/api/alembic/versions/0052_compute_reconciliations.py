"""Durable termination reconciliation records (FTF-0808-P2; Sections 18-20, 65.1, 70.2-70.4).

`compute_reconciliation_records` is the durable truth behind FTF-0808's `terminate_and_verify`:
one row per (organization, job, lease) cleanup, written BEFORE any provider call (`TERMINATING`)
and ending `CLEARED` (verified gone) or `RECONCILIATION_REQUIRED` (pending charge stays open).

- Content-free: ids, the provider, the state, an attempt count, a code from a closed set, the
  open-charge flag and the request id. No job name, namespace, holder or provider text.
- `scope_digest`: sha256 hex of where the resource lives (the provider, plus the BYOC cluster
  context and namespace). A run in another scope reads the record as a mismatch and is refused,
  so a "not found" from the wrong cluster can never clear a pending charge. Never rewritten.
- `record_key` is exactly `<organization>/<job>/<lease>` (CHECK), unique per organization.
- `pending_charges_open` is exactly `state <> 'CLEARED'` (CHECK): a cleared resource has no open
  charge, an unresolved one always keeps it.
- Fenced writes: every UPDATE must set `generation` to exactly the stored generation plus one,
  so a writer holding a stale generation updates nothing (the store reads `WHERE generation = g`)
  and a forged jump is refused by the trigger.
- One-way: a `CLEARED` record is final; identity columns (organization, project, job, lease,
  provider, key, creation) are never rewritten. `sovra_app` has SELECT, INSERT and a column-level
  UPDATE on the mutable columns only; there is no DELETE grant.
- ENABLE + FORCE row-level security with the `tenant_isolation` policy every prior migration uses.

Revision ID: 0052_compute_reconciliations
Revises: 0051_byoc_job_leases
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0052_compute_reconciliations"
down_revision = "0051_byoc_job_leases"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "compute_reconciliation_records"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_ID = "'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'"
LAST_CODES = (
    "intent",
    "verified_absent",
    "already_absent",
    "attempts_exhausted",
    "deadline_exceeded",
    "termination_refused",
    "termination_blocked",
    "reconciliation_record_unwritten",
)
MUTABLE = ("state", "attempts", "last_code", "pending_charges_open", "request_id", "generation")


def upgrade() -> None:
    codes = ", ".join(f"'{code}'" for code in LAST_CODES)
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
                "organizations.id",
                ondelete="RESTRICT",
                name="fk_compute_reconciliation_records_org",
            ),
            nullable=False,
        ),
        sa.Column("record_key", sa.String(300), nullable=False),
        sa.Column("project_id", sa.String(128), nullable=False),
        sa.Column("job_id", sa.String(128), nullable=False),
        sa.Column("lease_id", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("scope_digest", sa.String(64), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_code", sa.String(64), nullable=False),
        sa.Column("pending_charges_open", sa.Boolean(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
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
        sa.UniqueConstraint(
            "organization_id", "record_key", name="uq_compute_reconciliation_records_key"
        ),
        sa.CheckConstraint(
            "provider IN ('local_nvidia', 'byoc_kubernetes')",
            name="ck_compute_reconciliation_records_provider",
        ),
        sa.CheckConstraint(
            "state IN ('TERMINATING', 'CLEARED', 'RECONCILIATION_REQUIRED')",
            name="ck_compute_reconciliation_records_state",
        ),
        sa.CheckConstraint(
            "pending_charges_open = (state <> 'CLEARED')",
            name="ck_compute_reconciliation_records_charge",
        ),
        sa.CheckConstraint(
            f"last_code IN ({codes})", name="ck_compute_reconciliation_records_code"
        ),
        sa.CheckConstraint(
            "attempts BETWEEN 0 AND 5 AND generation > 0",
            name="ck_compute_reconciliation_records_numbers",
        ),
        sa.CheckConstraint(
            f"project_id ~ {_ID} AND job_id ~ {_ID} AND lease_id ~ {_ID} AND request_id ~ {_ID}",
            name="ck_compute_reconciliation_records_ids",
        ),
        sa.CheckConstraint(
            "scope_digest ~ '^[0-9a-f]{64}$'", name="ck_compute_reconciliation_records_scope"
        ),
        sa.CheckConstraint(
            "record_key = organization_id::text || '/' || job_id || '/' || lease_id",
            name="ck_compute_reconciliation_records_key",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.execute(
        "CREATE FUNCTION compute_reconciliation_records_fenced() RETURNS trigger AS $$ BEGIN "
        "IF OLD.state = 'CLEARED' "
        "OR NEW.generation IS DISTINCT FROM OLD.generation + 1 "
        "OR NEW.id IS DISTINCT FROM OLD.id "
        "OR NEW.organization_id IS DISTINCT FROM OLD.organization_id "
        "OR NEW.record_key IS DISTINCT FROM OLD.record_key "
        "OR NEW.project_id IS DISTINCT FROM OLD.project_id "
        "OR NEW.job_id IS DISTINCT FROM OLD.job_id "
        "OR NEW.lease_id IS DISTINCT FROM OLD.lease_id "
        "OR NEW.provider IS DISTINCT FROM OLD.provider "
        "OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest "
        "OR NEW.created_at IS DISTINCT FROM OLD.created_at "
        "THEN RAISE EXCEPTION 'compute_reconciliation_record_fenced' USING ERRCODE = '23514'; "
        "END IF; NEW.updated_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
    )
    op.execute(
        f"CREATE TRIGGER compute_reconciliation_records_fenced BEFORE UPDATE ON {TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION compute_reconciliation_records_fenced()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f'GRANT UPDATE ({", ".join(MUTABLE)}) ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    # Refused while any record exists: a pending charge must never be dropped by a schema change.
    # FORCE applies row-level security to the owner too, so it is lifted first to see every
    # tenant's rows; a refusal rolls the whole (transactional) downgrade back, FORCE included.
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE}) THEN "
        "RAISE EXCEPTION 'compute_reconciliation_records_not_empty'; END IF; END $$"
    )
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS compute_reconciliation_records_fenced ON {TABLE}")
    op.execute("DROP FUNCTION IF EXISTS compute_reconciliation_records_fenced()")
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
