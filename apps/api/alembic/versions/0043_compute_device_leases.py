"""Durable, exclusive compute device leases (FTF-0803-P2; Sections 17, 18, 19, 65.1, 77.6).

`compute_device_leases` is the local_nvidia ComputeProvider's lease table: one row per GPU the
training worker has handed to a holder (a job reference). It is the durable truth behind
`provision` / `get_status` / `terminate`.

- Exclusive: a partial unique index on `(provider, device_uuid) WHERE state = 'active'` lets a
  physical device carry at most one active lease whichever organization asks (a unique index is
  enforced across tenants even though row-level security hides the other tenant's row), and a
  second partial unique index on `(organization_id, holder_ref) WHERE state = 'active'` makes a
  holder's `provision` replay-safe.
- Fencing: `fencing_epoch` is drawn from one sequence, so it is unique and strictly increasing
  across every lease ever granted. A replacement lease on the same device always carries a
  larger epoch than the lease it replaces (Section 17 "Training outputs and state commits carry
  fencing epoch").
- Content-free: ids, a printable holder reference, device identity and timestamps only.
- One-way lifecycle: `active` -> `released`. `sovra_app` has SELECT, INSERT and a column-level
  UPDATE on `state` and `released_at` only; a trigger refuses any other change (a released lease
  is final, a released lease is never reactivated, and no identity column is ever rewritten).
  There is no DELETE grant.
- ENABLE + FORCE row-level security with the `tenant_isolation` policy every prior migration
  uses (Section 65.1).

Revision ID: 0043_compute_device_leases
Revises: 0041_evaluation_runs
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0043_compute_device_leases"
down_revision = "0041_evaluation_runs"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "compute_device_leases"
EPOCH_SEQUENCE = "compute_device_lease_epoch_seq"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"


def _uuid(name: str) -> sa.Column[Any]:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=False)


def upgrade() -> None:
    op.execute(f"CREATE SEQUENCE {EPOCH_SEQUENCE} AS bigint START 1 INCREMENT 1 NO CYCLE")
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
                "organizations.id", ondelete="RESTRICT", name="fk_compute_device_leases_org"
            ),
            nullable=False,
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("device_uuid", sa.String(64), nullable=False),
        sa.Column("device_index", sa.Integer(), nullable=False),
        sa.Column("device_name", sa.String(200), nullable=False),
        sa.Column("device_memory_total_bytes", sa.BigInteger(), nullable=False),
        sa.Column("holder_ref", sa.String(128), nullable=False),
        sa.Column("min_vram_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "fencing_epoch",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text(f"nextval('{EPOCH_SEQUENCE}')"),
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column(
            "acquired_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.UniqueConstraint("organization_id", "id", name="uq_compute_device_leases_org_id"),
        sa.UniqueConstraint("fencing_epoch", name="uq_compute_device_leases_epoch"),
        sa.CheckConstraint("provider = 'local_nvidia'", name="ck_compute_device_leases_provider"),
        sa.CheckConstraint(
            "state IN ('active', 'released')", name="ck_compute_device_leases_state"
        ),
        sa.CheckConstraint(
            "(state = 'active' AND released_at IS NULL) "
            "OR (state = 'released' AND released_at IS NOT NULL)",
            name="ck_compute_device_leases_release",
        ),
        sa.CheckConstraint(
            "device_index >= 0 AND min_vram_bytes > 0 "
            "AND device_memory_total_bytes >= min_vram_bytes AND fencing_epoch > 0",
            name="ck_compute_device_leases_numbers",
        ),
        sa.CheckConstraint(
            "length(device_uuid) > 0 AND length(holder_ref) > 0",
            name="ck_compute_device_leases_identity",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        "uq_compute_device_leases_active_device",
        TABLE,
        ["provider", "device_uuid"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )
    op.create_index(
        "uq_compute_device_leases_active_holder",
        TABLE,
        ["organization_id", "holder_ref"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )
    op.execute(
        "CREATE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN "
        "IF OLD.state <> 'active' OR NEW.state <> 'released' "
        "OR NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id "
        "OR NEW.provider <> OLD.provider OR NEW.device_uuid <> OLD.device_uuid "
        "OR NEW.device_index <> OLD.device_index OR NEW.device_name <> OLD.device_name "
        "OR NEW.device_memory_total_bytes <> OLD.device_memory_total_bytes "
        "OR NEW.holder_ref <> OLD.holder_ref OR NEW.min_vram_bytes <> OLD.min_vram_bytes "
        "OR NEW.fencing_epoch <> OLD.fencing_epoch OR NEW.acquired_at <> OLD.acquired_at "
        "OR NEW.created_by <> OLD.created_by "
        "THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; $$ LANGUAGE plpgsql"
    )
    op.execute(
        f"CREATE TRIGGER compute_device_leases_one_way BEFORE UPDATE ON {TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION compute_device_leases_one_way()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f'GRANT UPDATE (state, released_at) ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f'GRANT USAGE ON SEQUENCE {EPOCH_SEQUENCE} TO "{APP_ROLE_NAME}"')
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
    op.execute(f'REVOKE ALL ON SEQUENCE {EPOCH_SEQUENCE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS compute_device_leases_one_way ON {TABLE}")
    op.execute("DROP FUNCTION IF EXISTS compute_device_leases_one_way()")
    op.drop_index("uq_compute_device_leases_active_holder", table_name=TABLE)
    op.drop_index("uq_compute_device_leases_active_device", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
    op.execute(f"DROP SEQUENCE IF EXISTS {EPOCH_SEQUENCE}")
