"""The actual-cost ledger and the lease's cost binding (FTF-0807-P2; Sections 18-20, 70.2, 70.3).

FTF-0807-P1 reconciles a lease's real cost (lifetime x dated rate, provider meter, provider
invoice, committed minimum) but keeps nothing. This migration makes the result durable, in two
tables of the same shape (organization-scoped, ENABLE + FORCE row-level security, the
`tenant_isolation` policy, default deny, insert-only for `sovra_app`).

`compute_cost_bindings` binds one lease to ONE dated cost profile and GPU count (P1's open defect
D4: the caller no longer chooses them per call). Nothing else recorded them durably (a lease holds
neither; an estimate is never stored), so the binding is this table's own. It has no foreign key to
`cost_profiles` (a key check would answer whether another organization's profile exists); the store
reads the profile under row-level security before it binds one. The first record of a
lease writes it; a later call that names a different profile or GPU count is refused by the store
(`cost_binding_mismatch`). A row is final (a trigger refuses UPDATE and DELETE) and only a lease
of the row's organization and provider can be bound (`cost_binding_lease_not_found`).

`compute_cost_ledger` is append-only: each row is one full reconciliation of a lease (status,
accrued, settled, outstanding, reasons, basis, components), never an increment, so a lease's
cost is its latest row and appending the same reconciliation twice can never add to it.

- Identity: `UNIQUE (organization_id, lease_id, record_key)`. `record_key` is the sha256 of what was
  reconciled (the lease, the meter and invoice records with their ids and amounts, the committed
  minimum, the lifetime and the result), so a replay is the same row and a changed bill is a
  new one.
- A SETTLED row is final: the trigger refuses UPDATE and DELETE of any row (the application role
  also has no UPDATE or DELETE grant), and refuses a new row for a lease that already has a
  SETTLED one (`cost_ledger_lease_settled`), after taking a per-lease advisory lock so two
  concurrent writers are serialised; a partial unique index on SETTLED rows is the backstop. The
  same guard refuses a row whose `accrued_cost` is below an earlier row's of the lease, or whose
  currency differs (`cost_ledger_accrual_lowered`): the recorded charge is a floor even for a
  writer that read a stale one. A PENDING row keeps its `outstanding` until a later row of the same
  lease settles it.
- A row's shape is CHECKed: SETTLED has `settled_cost = accrued_cost` and `outstanding = 0`, PENDING
  has no `settled_cost` and at least one reason, every amount is non-negative, a 3-letter currency.
- Only a lease of the row's organization and provider can be written to
  (`cost_ledger_lease_not_found`),
  and the row's job, project, provider and GPU count must equal the lease's binding.

The restricted role has SELECT and INSERT only. Downgrade drops both tables with their data.

Revision ID: 0059_compute_cost_ledger
Revises: 0058_lease_fencing_and_trainers
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0059_compute_cost_ledger"
down_revision = "0058_lease_fencing_and_trainers"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
LEASES = "compute_device_leases"
BINDINGS = "compute_cost_bindings"
LEDGER = "compute_cost_ledger"
BINDINGS_GUARD = "compute_cost_bindings_guard"
LEDGER_GUARD = "compute_cost_ledger_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
MONEY = sa.Numeric(24, 4)


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION '{code}' USING ERRCODE = '23514';"


BINDINGS_GUARD_SQL = (
    f"CREATE OR REPLACE FUNCTION {BINDINGS_GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; BEGIN "
    "IF TG_OP <> 'INSERT' THEN " + _raise("cost_binding_immutable") + " END IF; "
    f"SELECT organization_id, provider INTO l FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id "
    "OR l.provider IS DISTINCT FROM NEW.provider THEN "
    + _raise("cost_binding_lease_not_found")
    + " END IF; "
    "NEW.bound_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)

LEDGER_GUARD_SQL = (
    f"CREATE OR REPLACE FUNCTION {LEDGER_GUARD}() RETURNS trigger AS $$ "
    "DECLARE b record; BEGIN "
    "IF TG_OP <> 'INSERT' THEN " + _raise("cost_ledger_immutable") + " END IF; "
    # One writer per lease at a time: a concurrent transaction waits here until the first commits,
    # so the SETTLED check below sees its row (READ COMMITTED takes a new snapshot per statement).
    "PERFORM pg_advisory_xact_lock(hashtextextended(NEW.lease_id::text, 0)); "
    "SELECT organization_id, project_id, job_id, provider, gpu_count, cost_profile_id "
    f"INTO b FROM {BINDINGS} WHERE lease_id = NEW.lease_id; "
    "IF NOT FOUND OR b.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("cost_ledger_lease_not_found")
    + " END IF; "
    "IF b.project_id IS DISTINCT FROM NEW.project_id OR b.job_id IS DISTINCT FROM NEW.job_id "
    "OR b.provider IS DISTINCT FROM NEW.provider "
    "OR b.gpu_count IS DISTINCT FROM NEW.gpu_count THEN "
    + _raise("cost_ledger_binding_mismatch")
    + " END IF; "
    "IF NEW.rate_profile_id IS NOT NULL AND NEW.rate_profile_id IS DISTINCT FROM "
    "b.cost_profile_id THEN " + _raise("cost_ledger_binding_mismatch") + " END IF; "
    f"IF EXISTS (SELECT 1 FROM {LEDGER} WHERE lease_id = NEW.lease_id "
    "AND status = 'SETTLED' AND record_key <> NEW.record_key) THEN "
    + _raise("cost_ledger_lease_settled")
    + " END IF; "
    # The floor, enforced where writers are serialised (the application reads it in an earlier
    # transaction, so a concurrent writer may have read a stale one): a lease's recorded accrual
    # never goes down and never changes currency.
    f"IF EXISTS (SELECT 1 FROM {LEDGER} WHERE lease_id = NEW.lease_id "
    "AND record_key <> NEW.record_key AND (accrued_cost > NEW.accrued_cost "
    "OR (currency IS NOT NULL AND currency IS DISTINCT FROM NEW.currency))) THEN "
    + _raise("cost_ledger_accrual_lowered")
    + " END IF; "
    "NEW.recorded_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_table(
        BINDINGS,
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("cost_profile_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("gpu_count", sa.Integer(), nullable=False),
        sa.Column(
            "bound_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_compute_cost_bindings_lease",
        ),
        sa.CheckConstraint(
            "provider IN ('local_nvidia', 'byoc_kubernetes')",
            name="ck_compute_cost_bindings_provider",
        ),
        sa.CheckConstraint(
            "gpu_count BETWEEN 1 AND 4096 AND length(job_id) > 0",
            name="ck_compute_cost_bindings_values",
        ),
    )
    op.create_index(f"ix_{BINDINGS}_organization_id", BINDINGS, ["organization_id"])
    op.execute(BINDINGS_GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {BINDINGS_GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {BINDINGS} "
        f"FOR EACH ROW EXECUTE FUNCTION {BINDINGS_GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {BINDINGS} TO "{APP_ROLE_NAME}"')
    op.execute(f"ALTER TABLE {BINDINGS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {BINDINGS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {BINDINGS} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )

    op.create_table(
        LEDGER,
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("gpu_count", sa.Integer(), nullable=False),
        sa.Column("record_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("accrued_cost", MONEY, nullable=False),
        sa.Column("settled_cost", MONEY, nullable=True),
        sa.Column("outstanding", MONEY, nullable=False),
        sa.Column("pending_reasons", postgresql.ARRAY(sa.String(32)), nullable=False),
        sa.Column("basis", sa.String(64), nullable=False),
        sa.Column("instance_seconds", sa.BigInteger(), nullable=False),
        sa.Column("cancelled", sa.Boolean(), nullable=False),
        sa.Column("rate_profile_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("components", postgresql.JSONB(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_compute_cost_ledger_lease",
        ),
        sa.UniqueConstraint(
            "organization_id", "lease_id", "record_key", name="uq_compute_cost_ledger_record"
        ),
        sa.CheckConstraint(
            "provider IN ('local_nvidia', 'byoc_kubernetes')",
            name="ck_compute_cost_ledger_provider",
        ),
        sa.CheckConstraint(
            "status IN ('SETTLED', 'PENDING')", name="ck_compute_cost_ledger_status"
        ),
        sa.CheckConstraint(
            "record_key ~ '^[0-9a-f]{64}$' AND gpu_count BETWEEN 1 AND 4096 "
            "AND instance_seconds >= 0 AND length(job_id) > 0",
            name="ck_compute_cost_ledger_values",
        ),
        sa.CheckConstraint(
            "accrued_cost >= 0 AND outstanding >= 0 "
            "AND (settled_cost IS NULL OR settled_cost >= 0) "
            "AND (currency IS NULL OR currency ~ '^[A-Z]{3}$') "
            "AND (currency IS NOT NULL OR accrued_cost = 0)",
            name="ck_compute_cost_ledger_money",
        ),
        sa.CheckConstraint(
            "(status = 'SETTLED' AND settled_cost = accrued_cost AND outstanding = 0 "
            "AND cardinality(pending_reasons) = 0) "
            "OR (status = 'PENDING' AND settled_cost IS NULL AND cardinality(pending_reasons) > 0)",
            name="ck_compute_cost_ledger_shape",
        ),
    )
    op.create_index(f"ix_{LEDGER}_organization_id", LEDGER, ["organization_id"])
    op.create_index(f"ix_{LEDGER}_lease", LEDGER, ["organization_id", "lease_id", "seq"])
    # The backstop under the guard: a lease has at most one SETTLED row, whatever the timing.
    op.create_index(
        f"uq_{LEDGER}_settled",
        LEDGER,
        ["organization_id", "lease_id"],
        unique=True,
        postgresql_where=sa.text("status = 'SETTLED'"),
    )
    op.execute(LEDGER_GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {LEDGER_GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {LEDGER} "
        f"FOR EACH ROW EXECUTE FUNCTION {LEDGER_GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {LEDGER} TO "{APP_ROLE_NAME}"')
    op.execute(f"ALTER TABLE {LEDGER} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {LEDGER} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {LEDGER} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    for table, guard in ((LEDGER, LEDGER_GUARD), (BINDINGS, BINDINGS_GUARD)):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f'REVOKE ALL ON {table} FROM "{APP_ROLE_NAME}"')
        op.execute(f"DROP TRIGGER IF EXISTS {guard} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {guard}()")
    op.drop_index(f"ix_{LEDGER}_lease", table_name=LEDGER)
    op.drop_index(f"ix_{LEDGER}_organization_id", table_name=LEDGER)
    op.drop_table(LEDGER)
    op.drop_index(f"ix_{BINDINGS}_organization_id", table_name=BINDINGS)
    op.drop_table(BINDINGS)
