"""A training run's metrics per attempt, and the attempt that completed (FTF-0711-P2; Sections 16,
17, 70, 77, 81; CAP-09).

`training-job run` now reports its numbers WHILE it runs (each published checkpoint's steps as the
trainer logged them), not only at the end. A run that then fails leaves those rows, and the next
attempt of the same job runs the same publication generation again; under 0065's key the retry's
points would collide with the failed attempt's and be refused. So:

1. `attempt_id` (uuid, one per `training-job run` invocation, chosen by the worker) joins the
   primary key: (organization, job, publication generation, attempt, kind, step, device). Rows
   written before this revision get one attempt per (organization, job, generation) -- each was
   one completed run's single write. The backfill runs here as the migration role, with FORCE
   row-level security lifted for that one statement only and forced again at once (the owner is
   otherwise subject to the tenant policy and would see no row).
2. kind 4 `end`: one row per attempt, written only when the run COMPLETED (inside the lease's
   beating window), `step` = the run's last global step, every metric column NULL. A reader takes
   an attempt as the generation's result only when it has this row; any other attempt is that
   attempt's partial progress, never the generation's result.
3. The guard: 0065's conditions unchanged, plus `training_metrics_attempt_complete` -- once an
   attempt has its `end` row nothing more is accepted for it. It reads the lease row FOR SHARE
   (a release or reap claim waits for the write to commit) and takes one advisory transaction
   lock per (organization, job) before its checks (the job's writers are serialised, so the
   later-generation check sees every committed generation); its search path is pinned
   (`pg_catalog, public`).

The FORCE row-level-security lift in (1) is deliberate and transaction-scoped: PostgreSQL DDL is
transactional and this revision runs in one transaction, so the NO FORCE and the FORCE that
follows it commit together or not at all; no committed state ever has FORCE lifted.

Row-level security (ENABLE + FORCE), the `tenant_isolation` policy and the grants (`sovra_app`
SELECT and INSERT only) are unchanged.

Downgrade: keeps, per (organization, job, generation), only the attempt recorded last, deletes the
`end` rows, restores 0065's key, CHECK and guard, and drops `attempt_id` (the deleted rows are
lost, as 0065's own downgrade loses every row).

Revision ID: 0067_training_metric_attempts
Revises: 0065_training_run_metrics
Create Date: 2026-12-09
"""

from __future__ import annotations

import importlib.machinery
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0067_training_metric_attempts"
down_revision = "0065_training_run_metrics"
branch_labels = None
depends_on = None


def _previous() -> ModuleType:
    path = Path(__file__).with_name("0065_training_run_metrics.py")
    loader = importlib.machinery.SourceFileLoader("_sovra_0065", str(path))
    module = ModuleType(loader.name)
    module.__file__ = loader.path
    loader.exec_module(module)
    return module


_0065 = _previous()
TABLE: str = _0065.TABLE
GUARD: str = _0065.GUARD
GUARD_0065: str = _0065.GUARD_SQL
VALUES_CHECK_0065: str = _0065.VALUES_CHECK
MAX_STEP: int = _0065.MAX_STEP
KIND_END = 4
VALUES_CHECK_NAME = "ck_training_run_metrics_values"
PK_NAME = "pk_training_run_metrics"
PK_0065 = ("organization_id", "job_id", "publication_generation", "kind", "step", "device_index")
PK_0067 = (
    "organization_id",
    "job_id",
    "publication_generation",
    "attempt_id",
    "kind",
    "step",
    "device_index",
)

_END = (
    f"kind = {KIND_END} AND step BETWEEN 0 AND {MAX_STEP} AND device_index = 0 "
    "AND epoch IS NULL AND loss IS NULL AND learning_rate IS NULL AND grad_norm IS NULL "
    "AND trainable_tokens IS NULL AND eval_loss IS NULL AND peak_memory_bytes IS NULL"
)
VALUES_CHECK = f"{VALUES_CHECK_0065} OR ({_END})"

_STAMP = "NEW.recorded_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
_COMPLETE = (
    # An attempt that already recorded its `end` row is complete: nothing more for it.
    f"IF EXISTS (SELECT 1 FROM {TABLE} m WHERE m.organization_id = NEW.organization_id "
    "AND m.job_id = NEW.job_id AND m.publication_generation = NEW.publication_generation "
    f"AND m.attempt_id = NEW.attempt_id AND m.kind = {KIND_END}) THEN "
    "RAISE EXCEPTION 'training_metrics_attempt_complete' USING ERRCODE = '23514'; END IF; "
)
# A7: the lease row is read FOR SHARE (a release or a reap claim waits for this write to commit,
# so the lease cannot end between the guard's check and the row landing), and one advisory
# transaction lock per (organization, job) serialises the job's writers, so the generation check
# sees every committed generation (two writers of different generations cannot both pass).
_LEASE_READ = "FROM compute_device_leases WHERE id = NEW.lease_id; "
_LEASE_READ_SHARED = "FROM compute_device_leases WHERE id = NEW.lease_id FOR SHARE; "
_BEGIN = "DECLARE l record; BEGIN "
_JOB_LOCK = (
    "PERFORM pg_advisory_xact_lock(hashtextextended("
    "NEW.organization_id::text || ':' || NEW.job_id::text, 0)); "
)
# A8: the guard resolves every name through a pinned search path, never the caller's.
_LANGUAGE = "$$ LANGUAGE plpgsql"
_PINNED = "$$ LANGUAGE plpgsql SET search_path = pg_catalog, public"
for _part in (_STAMP, _LEASE_READ, _BEGIN, _LANGUAGE):
    assert GUARD_0065.count(_part) == 1, _part
assert GUARD_0065.startswith(f"CREATE FUNCTION {GUARD}()")
GUARD_SQL = (
    GUARD_0065.replace(_STAMP, _COMPLETE + _STAMP)
    .replace(_LEASE_READ, _LEASE_READ_SHARED)
    .replace(_BEGIN, _BEGIN + _JOB_LOCK)
    .replace(_LANGUAGE, _PINNED)
    .replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
)
RESTORE_GUARD_0065 = GUARD_0065.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)

BACKFILL = (
    f"UPDATE {TABLE} m SET attempt_id = g.attempt_id FROM ("
    "SELECT organization_id, job_id, publication_generation, gen_random_uuid() AS attempt_id "
    f"FROM {TABLE} GROUP BY organization_id, job_id, publication_generation) g "
    "WHERE m.organization_id = g.organization_id AND m.job_id = g.job_id "
    "AND m.publication_generation = g.publication_generation"
)
KEEP_LAST_ATTEMPT = (
    f"DELETE FROM {TABLE} m USING ("
    "SELECT organization_id, job_id, publication_generation, attempt_id, row_number() OVER ("
    "PARTITION BY organization_id, job_id, publication_generation "
    "ORDER BY max(recorded_at) DESC, attempt_id) AS n "
    f"FROM {TABLE} GROUP BY organization_id, job_id, publication_generation, attempt_id) a "
    "WHERE m.organization_id = a.organization_id AND m.job_id = a.job_id "
    "AND m.publication_generation = a.publication_generation AND m.attempt_id = a.attempt_id "
    "AND a.n > 1"
)


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(BACKFILL)
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.alter_column(TABLE, "attempt_id", nullable=False)
    op.drop_constraint(PK_NAME, TABLE, type_="primary")
    op.create_primary_key(PK_NAME, TABLE, list(PK_0067))
    op.drop_constraint(VALUES_CHECK_NAME, TABLE, type_="check")
    op.create_check_constraint(VALUES_CHECK_NAME, TABLE, VALUES_CHECK)
    op.execute(GUARD_SQL)


def downgrade() -> None:
    op.execute(RESTORE_GUARD_0065)
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"DELETE FROM {TABLE} WHERE kind = {KIND_END}")
    op.execute(KEEP_LAST_ATTEMPT)
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.drop_constraint(VALUES_CHECK_NAME, TABLE, type_="check")
    op.create_check_constraint(VALUES_CHECK_NAME, TABLE, VALUES_CHECK_0065)
    op.drop_constraint(PK_NAME, TABLE, type_="primary")
    op.create_primary_key(PK_NAME, TABLE, list(PK_0065))
    op.drop_column(TABLE, "attempt_id")
