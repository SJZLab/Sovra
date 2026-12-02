"""Worker heartbeats on compute leases (FTF-0802; Sections 18-20, 65.1, 70.2).

`compute_lease_heartbeats` holds, per lease, the last accepted heartbeat of the worker that holds
it: who beat (worker, job, project, holder), at which fencing epoch, its sequence number and last
known state, and until when the lease counts as alive. It never touches `compute_device_leases`
(its columns, its trigger and its grants are unchanged); it only reads it.

- One row per lease (`lease_id` is the key, a composite foreign key binds it to the lease of the
  SAME organization). Content-free: ids, the provider, the holder reference, numbers, a state from
  a closed set and the sha256 of the accepted message.
- The database's clock decides. The guard trigger sets `received_at` and `expires_at` itself
  (`now()` plus the row's `expiry_seconds`, a server setting the store writes and CHECK-bounds);
  whatever a caller puts there is overwritten. `interval_seconds` and `expiry_seconds` are kept on
  the row, so a later change of the setting can neither expire nor revive a lease retroactively.
- A write is accepted only for an ACTIVE lease of the row's organization whose provider, holder
  and fencing epoch equal the row's (a lease of another organization is invisible to the trigger
  by row-level security and reads as not found). A first beat after the lease's own expiry window
  (`acquired_at + expiry_seconds`) is refused: a lease that never beat cannot be revived late.
- A beat (an UPDATE that leaves `reaped_at` NULL) needs the same identity, a strictly higher
  `seq` and an unexpired row: a late beat cannot revive an expired lease, a replayed or older beat
  changes nothing.
- The reap claim (the one UPDATE that sets `reaped_at`) needs an EXPIRED row and changes nothing
  else; once claimed, every later write is refused. A beat and a reap of the same row serialize
  on its row lock, so exactly one of them takes effect.
- `sovra_app` has SELECT, INSERT and a column-level UPDATE on the mutable columns only; there is
  no DELETE grant. ENABLE + FORCE row-level security with the `tenant_isolation` policy every prior
  migration uses (Section 65.1).

The revision number is a placeholder until the Control plane assigns the real one.

Revision ID: 0057_compute_lease_heartbeats
Revises: 0053_preflight_calibrations
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0057_compute_lease_heartbeats"
down_revision = "0053_preflight_calibrations"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "compute_lease_heartbeats"
LEASES = "compute_device_leases"
GUARD = "compute_lease_heartbeats_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
MUTABLE = (
    "seq",
    "last_state",
    "sent_at",
    "valid_until",
    "interval_seconds",
    "expiry_seconds",
    "beat_sha256",
    "received_at",
    "expires_at",
    "reaped_at",
    "reap_request_id",
)


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION '{code}' USING ERRCODE = '23514';"


GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; BEGIN "
    "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at INTO l "
    f"FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("lease_heartbeat_lease_not_found")
    + " END IF; "
    "IF TG_OP = 'UPDATE' THEN "
    "IF OLD.reaped_at IS NOT NULL THEN " + _raise("lease_heartbeat_reaped") + " END IF; "
    "IF NEW.lease_id <> OLD.lease_id OR NEW.organization_id <> OLD.organization_id "
    "OR NEW.project_id <> OLD.project_id OR NEW.job_id <> OLD.job_id "
    "OR NEW.provider <> OLD.provider OR NEW.holder_ref <> OLD.holder_ref "
    "OR NEW.fencing_epoch <> OLD.fencing_epoch OR NEW.worker_id <> OLD.worker_id THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; END IF; "
    "IF l.state <> 'active' THEN " + _raise("lease_heartbeat_lease_not_active") + " END IF; "
    "IF l.provider <> NEW.provider OR l.holder_ref <> NEW.holder_ref "
    "OR l.fencing_epoch <> NEW.fencing_epoch THEN "
    + _raise("lease_heartbeat_stale_epoch")
    + " END IF; "
    "IF TG_OP = 'INSERT' THEN "
    "IF NEW.reaped_at IS NOT NULL OR NEW.reap_request_id IS NOT NULL THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; "
    "IF now() >= l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN "
    + _raise("lease_heartbeat_expired")
    + " END IF; "
    "ELSIF NEW.reaped_at IS NULL THEN "
    "IF NEW.reap_request_id IS NOT NULL THEN " + _raise("lease_heartbeat_immutable") + " END IF; "
    "IF now() >= OLD.expires_at THEN " + _raise("lease_heartbeat_expired") + " END IF; "
    "IF NEW.seq <= OLD.seq THEN " + _raise("lease_heartbeat_stale_seq") + " END IF; "
    "ELSE "
    "IF now() < OLD.expires_at THEN " + _raise("lease_heartbeat_not_expired") + " END IF; "
    "IF NEW.reap_request_id IS NULL OR NEW.seq <> OLD.seq OR NEW.last_state <> OLD.last_state "
    "OR NEW.sent_at <> OLD.sent_at OR NEW.valid_until <> OLD.valid_until "
    "OR NEW.interval_seconds <> OLD.interval_seconds "
    "OR NEW.expiry_seconds <> OLD.expiry_seconds OR NEW.beat_sha256 <> OLD.beat_sha256 THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; "
    "NEW.received_at := OLD.received_at; NEW.expires_at := OLD.expires_at; "
    "NEW.reaped_at := now(); RETURN NEW; "
    "END IF; "
    "NEW.received_at := now(); "
    "NEW.expires_at := now() + make_interval(secs => NEW.expiry_seconds); "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("holder_ref", sa.String(128), nullable=False),
        sa.Column("fencing_epoch", sa.BigInteger(), nullable=False),
        sa.Column("worker_id", sa.String(128), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("last_state", sa.String(16), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("expiry_seconds", sa.Integer(), nullable=False),
        sa.Column("beat_sha256", sa.String(64), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("reaped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reap_request_id", sa.String(128), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_compute_lease_heartbeats_lease",
        ),
        sa.CheckConstraint(
            "provider IN ('local_nvidia', 'byoc_kubernetes')",
            name="ck_compute_lease_heartbeats_provider",
        ),
        sa.CheckConstraint(
            "last_state IN ('starting', 'running', 'checkpointing', 'finishing', 'failed')",
            name="ck_compute_lease_heartbeats_state",
        ),
        sa.CheckConstraint(
            "interval_seconds BETWEEN 5 AND 300 AND expiry_seconds BETWEEN 10 AND 1800 "
            "AND expiry_seconds >= 2 * interval_seconds",
            name="ck_compute_lease_heartbeats_timing",
        ),
        sa.CheckConstraint(
            "seq > 0 AND fencing_epoch > 0 AND sent_at < valid_until "
            "AND beat_sha256 ~ '^[0-9a-f]{64}$' "
            "AND length(holder_ref) > 0 AND length(worker_id) > 0",
            name="ck_compute_lease_heartbeats_values",
        ),
        sa.CheckConstraint(
            "(reaped_at IS NULL) = (reap_request_id IS NULL)",
            name="ck_compute_lease_heartbeats_reap",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        f"ix_{TABLE}_unreaped_expiry",
        TABLE,
        ["organization_id", "expires_at"],
        postgresql_where=sa.text("reaped_at IS NULL"),
    )
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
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
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_index(f"ix_{TABLE}_unreaped_expiry", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
