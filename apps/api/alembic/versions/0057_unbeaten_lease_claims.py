"""The reap claim of a lease that never beat (FTF-0809-P2; Sections 18-20, 65.1, 70.2-70.3).

FTF-0802 (0056) claims a lease that STOPPED beating with one UPDATE of its heartbeat row. A lease
that NEVER beat has no row, so nothing serializes the orphan sweep with a worker's late first
beat. This migration lets the sweep claim such a lease by INSERTING a claim row into the same
table: the primary key on `lease_id` makes the claim and an in-flight first beat collide, and the
first commit wins. A losing beat is refused (`lease_heartbeat_reaped` on the follow-up update, a
key conflict on the insert); a losing claim leaves the lease alone. The claim releases nothing:
the lease stays active until FTF-0808's verified termination releases it.

- A claim row carries no beat: `project_id`, `job_id`, `worker_id`, `seq`, `last_state`,
  `sent_at`, `valid_until` and `beat_sha256` become nullable, and the new CHECK
  `ck_compute_lease_heartbeats_kind` allows exactly two shapes: all eight set (a beat row, every
  0056 rule unchanged) or all eight NULL with `reaped_at` set (a claim row).
- The guard function is replaced. Its only new branch is the claim INSERT: the lease must be active
  and of the row's organization, provider, holder and fencing epoch (the checks every write
  already passes), and PAST its first-beat window (`acquired_at + expiry_seconds`, the database's
  clock); otherwise `lease_heartbeat_not_expired`. The trigger sets `received_at`, `expires_at`
  and `reaped_at` itself. Every identity comparison now uses IS DISTINCT FROM, so a NULL can
  never slip past an immutability check.
- A claim row is final: the existing rule "a reaped row accepts no further write" covers it.
- Grants, indexes and row-level security (ENABLE + FORCE, `tenant_isolation`) are unchanged.

Downgrade is refused while a claim row exists (it would drop the record that a lease is being
reaped); otherwise it restores 0056's function, the NOT NULLs and drops the CHECK, exactly.

Revision ID: 0057_unbeaten_lease_claims
Revises: 0056_compute_lease_heartbeats
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0057_unbeaten_lease_claims"
down_revision = "0056_compute_lease_heartbeats"
branch_labels = None
depends_on = None

TABLE = "compute_lease_heartbeats"
LEASES = "compute_device_leases"
GUARD = "compute_lease_heartbeats_guard"
KIND = "ck_compute_lease_heartbeats_kind"
BEAT_COLUMNS = (
    "project_id",
    "job_id",
    "worker_id",
    "seq",
    "last_state",
    "sent_at",
    "valid_until",
    "beat_sha256",
)


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION '{code}' USING ERRCODE = '23514';"


# 0056's function, byte for byte, as CREATE OR REPLACE (the downgrade restores it).
GUARD_0056 = (
    f"CREATE OR REPLACE FUNCTION {GUARD}() RETURNS trigger AS $$ "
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

_DIFFERS = " IS DISTINCT FROM "

GUARD_0057 = (
    f"CREATE OR REPLACE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; BEGIN "
    "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at INTO l "
    f"FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("lease_heartbeat_lease_not_found")
    + " END IF; "
    "IF TG_OP = 'UPDATE' THEN "
    "IF OLD.reaped_at IS NOT NULL THEN " + _raise("lease_heartbeat_reaped") + " END IF; "
    "IF "
    + " OR ".join(
        f"NEW.{c}{_DIFFERS}OLD.{c}"
        for c in (
            "lease_id",
            "organization_id",
            "project_id",
            "job_id",
            "provider",
            "holder_ref",
            "fencing_epoch",
            "worker_id",
        )
    )
    + " THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; END IF; "
    "IF l.state <> 'active' THEN " + _raise("lease_heartbeat_lease_not_active") + " END IF; "
    f"IF l.provider{_DIFFERS}NEW.provider OR l.holder_ref{_DIFFERS}NEW.holder_ref "
    f"OR l.fencing_epoch{_DIFFERS}NEW.fencing_epoch THEN "
    + _raise("lease_heartbeat_stale_epoch")
    + " END IF; "
    "IF TG_OP = 'INSERT' THEN "
    # FTF-0809-P2: the claim INSERT of a lease that never beat, only past its first-beat window.
    "IF NEW.reaped_at IS NOT NULL THEN "
    "IF NEW.reap_request_id IS NULL OR NEW.job_id IS NOT NULL THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; "
    "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN "
    + _raise("lease_heartbeat_not_expired")
    + " END IF; "
    "NEW.received_at := now(); NEW.expires_at := now(); NEW.reaped_at := now(); RETURN NEW; "
    "END IF; "
    "IF NEW.reap_request_id IS NOT NULL THEN " + _raise("lease_heartbeat_immutable") + " END IF; "
    "IF now() >= l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN "
    + _raise("lease_heartbeat_expired")
    + " END IF; "
    "ELSIF NEW.reaped_at IS NULL THEN "
    "IF NEW.reap_request_id IS NOT NULL THEN " + _raise("lease_heartbeat_immutable") + " END IF; "
    "IF now() >= OLD.expires_at THEN " + _raise("lease_heartbeat_expired") + " END IF; "
    "IF NEW.seq <= OLD.seq THEN " + _raise("lease_heartbeat_stale_seq") + " END IF; "
    "ELSE "
    "IF now() < OLD.expires_at THEN " + _raise("lease_heartbeat_not_expired") + " END IF; "
    "IF NEW.reap_request_id IS NULL OR "
    + " OR ".join(
        f"NEW.{c}{_DIFFERS}OLD.{c}"
        for c in (
            "seq",
            "last_state",
            "sent_at",
            "valid_until",
            "interval_seconds",
            "expiry_seconds",
            "beat_sha256",
        )
    )
    + " THEN "
    + _raise("lease_heartbeat_immutable")
    + " END IF; "
    "NEW.received_at := OLD.received_at; NEW.expires_at := OLD.expires_at; "
    "NEW.reaped_at := now(); RETURN NEW; "
    "END IF; "
    "NEW.received_at := now(); "
    "NEW.expires_at := now() + make_interval(secs => NEW.expiry_seconds); "
    "RETURN NEW; END; $$ LANGUAGE plpgsql"
)

_ALL_SET = " AND ".join(f"{c} IS NOT NULL" for c in BEAT_COLUMNS)
_ALL_NULL = " AND ".join(f"{c} IS NULL" for c in BEAT_COLUMNS)
KIND_SQL = f"({_ALL_SET}) OR ({_ALL_NULL} AND reaped_at IS NOT NULL)"

# The downgrade lifts FORCE only inside its own (transactional) run to see every tenant's rows.
_REFUSE_DOWNGRADE = (
    f"DO $$ BEGIN "
    f"IF EXISTS (SELECT 1 FROM {TABLE} WHERE job_id IS NULL) THEN "
    "RAISE EXCEPTION 'compute_lease_heartbeats_claim_rows_present' USING ERRCODE = '23514'; "
    "END IF; END $$"
)


def upgrade() -> None:
    for column in BEAT_COLUMNS:
        op.alter_column(TABLE, column, nullable=True)
    op.create_check_constraint(KIND, TABLE, KIND_SQL)
    op.execute(GUARD_0057)


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(GUARD_0056)
    op.drop_constraint(KIND, TABLE, type_="check")
    for column in BEAT_COLUMNS:
        op.alter_column(TABLE, column, nullable=False)
