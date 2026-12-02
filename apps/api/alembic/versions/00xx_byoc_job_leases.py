"""BYOC Kubernetes job leases in the compute lease table (FTF-0804-P3c; Sections 17, 18, 65, 70).

The FTF-0803-P2 table `compute_device_leases` widens additively (Control-plane ruling 2026-12-02,
option a: one table and one set of fencing rules for both providers, so the FTF-0802 work on expiry,
holder-bound release and the fencing epoch fixes both in one place):

- `provider` admits `byoc_kubernetes` beside `local_nvidia`;
- a new nullable `resource_id` (the BYOC Job's lease id) and a CHECK by provider: a `local_nvidia`
  row keeps every device column NOT NULL and has no resource id (exactly its old shape); a
  `byoc_kubernetes` row has every device column NULL and a non-empty resource id;
- the device columns' NOT NULL moves into that CHECK (same rule for local rows, enforced by the
  database as before);
- BYOC exclusivity: a partial unique index on `(organization_id, provider, resource_id)` among
  active leases; the existing device and holder indexes, the epoch sequence and its unique
  constraint, every other CHECK, the grants and the `tenant_isolation` policy are unchanged;
- the one-way trigger compares with IS DISTINCT FROM (a NULL device column of a BYOC row, or its
  resource id, can never be rewritten either); for local rows, whose columns are never NULL, the
  comparison is the same as before;
- row-level security stays ENABLED + FORCED with the same policy.

`fencing_epoch` is still drawn only from the sequence default: no code path sets it.

Downgrade restores the old shape. It fails (NOT NULL / CHECK violation) while any BYOC row exists,
so it can never silently drop a lease.

Revision ID: 00xx_byoc_job_leases
Revises: 0049_evaluation_case_artifacts
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "00xx_byoc_job_leases"
down_revision = "0049_evaluation_case_artifacts"
branch_labels = None
depends_on = None

TABLE = "compute_device_leases"
DEVICE_COLUMNS = (
    "device_uuid",
    "device_index",
    "device_name",
    "device_memory_total_bytes",
    "min_vram_bytes",
)
_ONE_WAY = (
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN "
    "IF OLD.state <> 'active' OR NEW.state <> 'released' "
    "OR NEW.id IS DISTINCT FROM OLD.id "
    "OR NEW.organization_id IS DISTINCT FROM OLD.organization_id "
    "OR NEW.provider IS DISTINCT FROM OLD.provider "
    "OR NEW.device_uuid IS DISTINCT FROM OLD.device_uuid "
    "OR NEW.device_index IS DISTINCT FROM OLD.device_index "
    "OR NEW.device_name IS DISTINCT FROM OLD.device_name "
    "OR NEW.device_memory_total_bytes IS DISTINCT FROM OLD.device_memory_total_bytes "
    "OR NEW.holder_ref IS DISTINCT FROM OLD.holder_ref "
    "OR NEW.min_vram_bytes IS DISTINCT FROM OLD.min_vram_bytes "
    "OR NEW.resource_id IS DISTINCT FROM OLD.resource_id "
    "OR NEW.fencing_epoch IS DISTINCT FROM OLD.fencing_epoch "
    "OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at "
    "OR NEW.created_by IS DISTINCT FROM OLD.created_by "
    "THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)
_ONE_WAY_0044 = (
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN "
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


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("resource_id", sa.String(128), nullable=True))
    op.drop_constraint("ck_compute_device_leases_provider", TABLE, type_="check")
    op.create_check_constraint(
        "ck_compute_device_leases_provider",
        TABLE,
        "provider IN ('local_nvidia', 'byoc_kubernetes')",
    )
    local_shape = " AND ".join(f"{c} IS NOT NULL" for c in DEVICE_COLUMNS)
    byoc_shape = " AND ".join(f"{c} IS NULL" for c in DEVICE_COLUMNS)
    op.create_check_constraint(
        "ck_compute_device_leases_shape",
        TABLE,
        f"(provider = 'local_nvidia' AND {local_shape} AND resource_id IS NULL) "
        f"OR (provider = 'byoc_kubernetes' AND {byoc_shape} "
        "AND resource_id IS NOT NULL AND length(resource_id) > 0)",
    )
    for column in DEVICE_COLUMNS:
        op.alter_column(TABLE, column, nullable=True)
    op.create_index(
        "uq_compute_device_leases_active_resource",
        TABLE,
        ["organization_id", "provider", "resource_id"],
        unique=True,
        postgresql_where=sa.text("state = 'active' AND resource_id IS NOT NULL"),
    )
    op.execute(_ONE_WAY)


def downgrade() -> None:
    op.execute(_ONE_WAY_0044)
    op.drop_index("uq_compute_device_leases_active_resource", table_name=TABLE)
    for column in DEVICE_COLUMNS:
        op.alter_column(TABLE, column, nullable=False)
    op.drop_constraint("ck_compute_device_leases_shape", TABLE, type_="check")
    op.drop_constraint("ck_compute_device_leases_provider", TABLE, type_="check")
    op.create_check_constraint(
        "ck_compute_device_leases_provider", TABLE, "provider = 'local_nvidia'"
    )
    op.drop_column(TABLE, "resource_id")
