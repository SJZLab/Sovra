"""Lease fencing from the sequence only, the local trainer's recorded identity, and the reap grace
(FTF-0802-F1; Sections 18-20, 65.1, 70.2).

Four changes, one revision (Control-plane ruling: one file, on 0057).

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
   Each is refused `lease_heartbeat_not_expired` before that.

4. One first-beat window per lease (Control-plane ruling on FTF-0809-P2's review). The window is
   fixed when the lease is acquired: `compute_device_leases.first_beat_seconds` (10..1800, the
   acquiring worker's heartbeat expiry; a row from before this revision gets 1800, the safest
   value). `sovra_app` may name it on INSERT but has no UPDATE on it, and the one-way trigger
   refuses any change. The guard judges BOTH the first beat and a never-beaten lease's claim by
   that stored value only, never by the beat's or the claim's own `expiry_seconds`:
   - first beat: refused `lease_heartbeat_expired` once `now() >= acquired_at + first_beat_seconds`;
   - claim row: refused `lease_heartbeat_not_expired` while
     `now() < acquired_at + first_beat_seconds + interval_seconds`.
   So a claimant configured with a shorter expiry cannot claim a lease whose worker is starting,
   and a first beat inside the lease's window always wins against any claim.

The guard function is 0057's with exactly these conditions changed and `first_beat_seconds` read
from the lease (derived from 0057's text, each replacement asserted); the beat rules are
otherwise untouched.

Downgrade restores 0057's guard function and 0054's one-way trigger byte for byte, drops the
trainer table, the epoch trigger and `first_beat_seconds`, and gives back the table-wide INSERT
grant.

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


def _sibling(filename: str, name: str) -> ModuleType:
    loader = importlib.machinery.SourceFileLoader(name, str(Path(__file__).with_name(filename)))
    module = ModuleType(loader.name)
    module.__file__ = loader.path
    loader.exec_module(module)
    return module


def _previous() -> ModuleType:
    return _sibling("0057_unbeaten_lease_claims.py", "_sovra_0057")


GUARD_0057: str = _previous().GUARD_0057
_ONE_WAY_0054 = _sibling("0054_byoc_lease_scope.py", "_sovra_0054")
ONE_WAY_0054: str = _ONE_WAY_0054._one_way((*_ONE_WAY_0054._COLUMNS, "scope_digest"))
ONE_WAY_0058: str = _ONE_WAY_0054._one_way(
    (*_ONE_WAY_0054._COLUMNS, "scope_digest", "first_beat_seconds")
)

WINDOW_COLUMN = "first_beat_seconds"
WINDOW_MAX = 1800
WINDOW_CHECK = "ck_compute_device_leases_first_beat_seconds"

# Each replacement: 0057's text -> 0058's (asserted to occur exactly once).
GUARD_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    # the lease's stored window is read with the lease
    (
        "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at INTO l ",
        "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at, "
        "first_beat_seconds INTO l ",
    ),
    # a beat row's claim: one interval of grace past its expiry
    (
        "IF now() < OLD.expires_at THEN ",
        "IF now() < OLD.expires_at + make_interval(secs => OLD.interval_seconds) THEN ",
    ),
    # a never-beaten lease's claim: the lease's own window plus one interval of grace
    (
        "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN ",
        "IF now() < l.acquired_at + make_interval(secs => l.first_beat_seconds) "
        "+ make_interval(secs => NEW.interval_seconds) THEN ",
    ),
    # the first beat: inside the lease's own window
    (
        "IF now() >= l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN ",
        "IF now() >= l.acquired_at + make_interval(secs => l.first_beat_seconds) THEN ",
    ),
)


def _guard_0058() -> str:
    guard = GUARD_0057
    for old, new in GUARD_REPLACEMENTS:
        assert guard.count(old) == 1, old
        guard = guard.replace(old, new)
    return guard


GUARD_0058 = _guard_0058()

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
    # 4 (first: the column grant below reads the catalog). The lease's own first-beat window.
    op.add_column(
        LEASES,
        sa.Column(
            WINDOW_COLUMN,
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(WINDOW_MAX)),
        ),
    )
    op.create_check_constraint(WINDOW_CHECK, LEASES, f"{WINDOW_COLUMN} BETWEEN 10 AND {WINDOW_MAX}")
    op.execute(ONE_WAY_0058)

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

    # 3 and 4. the reap grace and the lease's own window, for beat rows and claim rows alike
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
    op.execute(ONE_WAY_0054)
    op.drop_constraint(WINDOW_CHECK, LEASES, type_="check")
    op.drop_column(LEASES, WINDOW_COLUMN)
