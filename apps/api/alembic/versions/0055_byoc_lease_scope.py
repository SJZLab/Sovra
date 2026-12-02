"""BYOC lease scope digest (FTF-0808-P2-F1; Sections 18, 65.1, 70.2-70.4).

A `byoc_kubernetes` lease now records WHERE its Job lives, so verified termination can refuse to
believe a "not found" read in another cluster or namespace (certifier return B1 on FTF-0808):

- `scope_digest`: nullable 64-char lowercase sha256 hex of `byoc_kubernetes`, the cluster's
  kube-system namespace UID (read live at provision) and the namespace. The provider writes it in
  the same INSERT as the lease. CHECK: a `local_nvidia` row never has one; a value is always
  exactly 64 lowercase hex characters. A BYOC row from before this migration keeps NULL and is
  treated as unverified (fail closed) by verified termination.
- the one-way trigger also refuses any change to `scope_digest` (IS DISTINCT FROM, so NULL can
  never be filled in later either);
- every other column, CHECK, index, grant, the epoch sequence and the `tenant_isolation` policy
  are unchanged; row-level security stays ENABLED + FORCED.

Downgrade is refused while any lease carries a digest (it would drop where that Job lives).
FORCE is lifted only inside the (transactional) downgrade to see every tenant's rows.

Revision ID: 0055_byoc_lease_scope
Revises: 0053_preflight_calibrations
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0055_byoc_lease_scope"
# Temporary parent: main's head 0053. 0054_serving_deployments (FTF-1003-P2) is ahead of this in
# the chain and is not on main yet; the control plane restacks or reorders before merge.
down_revision = "0053_preflight_calibrations"
branch_labels = None
depends_on = None

TABLE = "compute_device_leases"
CHECK = "ck_compute_device_leases_scope_digest"
_COLUMNS = (
    "id",
    "organization_id",
    "provider",
    "device_uuid",
    "device_index",
    "device_name",
    "device_memory_total_bytes",
    "holder_ref",
    "min_vram_bytes",
    "resource_id",
    "fencing_epoch",
    "acquired_at",
    "created_by",
)


def _one_way(columns: tuple[str, ...]) -> str:
    changed = " ".join(f"OR NEW.{c} IS DISTINCT FROM OLD.{c}" for c in columns)
    return (
        "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN "
        f"IF OLD.state <> 'active' OR NEW.state <> 'released' {changed} "
        "THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; $$ LANGUAGE plpgsql"
    )


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("scope_digest", sa.String(64), nullable=True))
    op.create_check_constraint(
        CHECK,
        TABLE,
        "scope_digest IS NULL OR (provider = 'byoc_kubernetes' "
        "AND scope_digest ~ '^[0-9a-f]{64}$')",
    )
    op.execute(_one_way((*_COLUMNS, "scope_digest")))


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {TABLE} WHERE scope_digest IS NOT NULL) THEN "
        "RAISE EXCEPTION 'compute_device_leases_scope_digest_present'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(_one_way(_COLUMNS))
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "scope_digest")
