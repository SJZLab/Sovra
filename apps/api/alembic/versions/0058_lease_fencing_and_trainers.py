"""Lease fencing from the sequence only, the local trainer's recorded identity, and the reap grace
(FTF-0802-F1; Sections 18-20, 65.1, 70.2).

Three changes, one revision (Control-plane ruling: one file, on 0057).

1. `compute_device_leases.fencing_epoch` always comes from `compute_device_lease_epoch_seq`.
   The application role loses INSERT on that one column (it keeps INSERT on every other column,
   granted column by column from the catalog), so an INSERT that names an epoch is a permission
   error; and a BEFORE INSERT trigger sets `fencing_epoch := nextval(...)` for every inserter,
   so even a role that may name the column cannot choose it. A replacement lease therefore
   always carries a larger epoch than every lease before it. Row-level security, the one-way
   trigger and every other grant are unchanged.

2. `compute_lease_trainers`: where the trainer of a LOCAL lease runs, written by the supervisor
   BEFORE the trainer may start (`workers/training/adapters/axolotl_adapter/supervisor.py`): the
   host (sha256 of its machine id), its boot id, the process group id and the group leader's pid
   and start time in clock ticks. Verified termination reads it to kill the group and verify it
   gone before the lease is released (`workers/training/process_identity.py`). Content-free (ids
   and numbers only). Insert-only: `sovra_app` has SELECT and INSERT, no UPDATE, no DELETE. The
   guard trigger accepts a row only for an ACTIVE `local_nvidia` lease of the row's organization
   at the row's holder and fencing epoch, not yet claimed for reaping (no reaped heartbeat or
   claim row), and stamps `recorded_at` with the database clock. ENABLE
   + FORCE row-level security with the `tenant_isolation` policy.

3. The reap grace. A lease is claimed for reaping only a further `interval_seconds` past its
   expiry, so the reaper never races a worker whose own deadline is one interval BEFORE the
   expiry (two intervals of separation). It applies to both kinds of claim the 0057 guard knows:
   - a BEAT row (the UPDATE that sets `reaped_at`): `now() >= expires_at + interval_seconds`;
   - a CLAIM row of a lease that never beat (FTF-0809-P2's INSERT):
     `now() >= acquired_at + expiry_seconds + interval_seconds`.
   Each is refused `lease_heartbeat_not_expired` before that. The function is 0057's with exactly
   these two conditions changed (derived from 0057's text, asserted); the beat rules are
   untouched.

Downgrade restores 0057's guard function byte for byte, drops the trainer table and the epoch
trigger, and gives back the table-wide INSERT grant.

Revision ID: 0058_lease_fencing_and_trainers
Revises: 0057_unbeaten_lease_claims
Create Date: 2026-12-02
"""

from __future__ import annotations

import importlib.machinery
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0058_lease_fencing_and_trainers"
down_revision = "0057_unbeaten_lease_claims"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
LEASES = "compute_device_leases"
EPOCH_SEQUENCE = "compute_device_lease_epoch_seq"
EPOCH_GUARD = "compute_device_leases_epoch"
TABLE = "compute_lease_trainers"
TRAINER_GUARD = "compute_lease_trainers_guard"
HEARTBEATS = "compute_lease_heartbeats"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION '{code}' USING ERRCODE = '23514';"


def _previous() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader(
        "_sovra_0057", str(Path(__file__).with_name("0057_unbeaten_lease_claims.py"))
    )
    module = ModuleType(loader.name)
    module.__file__ = loader.path
    loader.exec_module(module)
    return module


GUARD_0057: str = _previous().GUARD_0057

# The two claim conditions, each moved one interval later.
_BEAT_CLAIM = "IF now() < OLD.expires_at THEN "
_BEAT_CLAIM_0058 = "IF now() < OLD.expires_at + make_interval(secs => OLD.interval_seconds) THEN "
_FIRST_CLAIM = "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN "
_FIRST_CLAIM_0058 = (
    "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) "
    "+ make_interval(secs => NEW.interval_seconds) THEN "
)
assert GUARD_0057.count(_BEAT_CLAIM) == 1 and GUARD_0057.count(_FIRST_CLAIM) == 1
GUARD_0058 = GUARD_0057.replace(_BEAT_CLAIM, _BEAT_CLAIM_0058).replace(
    _FIRST_CLAIM, _FIRST_CLAIM_0058
)

EPOCH_SQL = (
    f"CREATE FUNCTION {EPOCH_GUARD}() RETURNS trigger AS $$ BEGIN "
    f"NEW.fencing_epoch := nextval('{EPOCH_SEQUENCE}'); RETURN NEW; END; $$ LANGUAGE plpgsql"
)

# INSERT on every column of the lease table but the epoch, read from the catalog at upgrade time.
_COLUMN_GRANT = (
    "DO $$ DECLARE cols text; BEGIN "
    "SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position) INTO cols "
    "FROM information_schema.columns "
    f"WHERE table_schema = current_schema() AND table_name = '{LEASES}' "
    "AND column_name <> 'fencing_epoch'; "
    f"EXECUTE format('GRANT INSERT (%s) ON {LEASES} TO \"{APP_ROLE_NAME}\"', cols); "
    "END $$"
)

TRAINER_SQL = (
    f"CREATE FUNCTION {TRAINER_GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; BEGIN "
    "SELECT organization_id, provider, holder_ref, fencing_epoch, state INTO l "
    f"FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("lease_trainer_lease_not_found")
    + " END IF; "
    "IF l.provider IS DISTINCT FROM 'local_nvidia' OR l.state IS DISTINCT FROM 'active' THEN "
    + _raise("lease_trainer_lease_not_active")
    + " END IF; "
    # A lease already claimed for reaping (its heartbeat row, or its claim row, is reaped) is on
    # its way to verified termination: no trainer may start under it.
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.reaped_at IS NOT NULL) THEN " + _raise("lease_trainer_lease_not_active") + " END IF; "
    "IF l.holder_ref IS DISTINCT FROM NEW.holder_ref "
    "OR l.fencing_epoch IS DISTINCT FROM NEW.fencing_epoch THEN "
    + _raise("lease_trainer_stale_epoch")
    + " END IF; "
    "NEW.recorded_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    # 1. the epoch comes from the sequence only
    op.execute(EPOCH_SQL)
    op.execute(
        f"CREATE TRIGGER {EPOCH_GUARD} BEFORE INSERT ON {LEASES} "
        f"FOR EACH ROW EXECUTE FUNCTION {EPOCH_GUARD}()"
    )
    op.execute(f'REVOKE INSERT ON {LEASES} FROM "{APP_ROLE_NAME}"')
    op.execute(_COLUMN_GRANT)

    # 2. the local trainer's recorded identity
    op.create_table(
        TABLE,
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("holder_ref", sa.String(128), nullable=False),
        sa.Column("fencing_epoch", sa.BigInteger(), nullable=False),
        sa.Column("host_id", sa.String(64), nullable=False),
        sa.Column("boot_id", sa.String(36), nullable=False),
        sa.Column("pgid", sa.Integer(), nullable=False),
        sa.Column("leader_pid", sa.Integer(), nullable=False),
        sa.Column("leader_start_ticks", sa.BigInteger(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint(
            "lease_id",
            "host_id",
            "boot_id",
            "leader_pid",
            "leader_start_ticks",
            name="pk_compute_lease_trainers",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_compute_lease_trainers_lease",
        ),
        sa.CheckConstraint(
            "host_id ~ '^[0-9a-f]{64}$' "
            "AND boot_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' "
            "AND pgid > 1 AND leader_pid = pgid AND leader_start_ticks >= 0 "
            "AND fencing_epoch > 0 AND length(holder_ref) > 0",
            name="ck_compute_lease_trainers_values",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.execute(TRAINER_SQL)
    op.execute(
        f"CREATE TRIGGER {TRAINER_GUARD} BEFORE INSERT ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {TRAINER_GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )

    # 3. the reap grace, for beat rows and claim rows alike
    op.execute(GUARD_0058)


def downgrade() -> None:
    op.execute(GUARD_0057)
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {TRAINER_GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {TRAINER_GUARD}()")
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
    op.execute(f'REVOKE INSERT ON {LEASES} FROM "{APP_ROLE_NAME}"')
    op.execute(f'GRANT INSERT ON {LEASES} TO "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {EPOCH_GUARD} ON {LEASES}")
    op.execute(f"DROP FUNCTION IF EXISTS {EPOCH_GUARD}()")
