"""A training run's numeric metrics, bound to the worker generation that measured them
(FTF-0711-P1; Sections 16 (17. "Emit numeric metrics"), 17, 70, 77, 81; CAP-09).

`training_run_metrics`: the numbers `training-job run` reports for one job (the job is the run
until a training-run table exists), one row per (organization, job, publication generation, kind,
step, device):

- kind 1 `train`: one optimizer step as the trainer logged it -- step, epoch, loss, learning rate,
  gradient norm and the supervised tokens trained on so far (FTF-0708-P1's strict series);
- kind 2 `eval`: one evaluation -- step and validation loss (step 0: the trainer's baseline
  evaluation before the first optimizer step);
- kind 3 `preflight_memory`: the preflight step's peak memory for one device (FTF-0710-P1) --
  `device_index` is the qualified GPU's index, or -1 for the CPU child's peak resident set.

Content-free by construction: every metric column is a numeric type (no text column can carry a
prompt, an example or a message), and a CHECK per kind requires exactly that kind's columns,
present (IS NOT NULL: a CHECK passes when its comparison with NULL is unknown), bounded and finite
(PostgreSQL orders NaN above every number and infinity above every bound, so both fail the upper
bounds). Identity columns are ids, the holder reference and integers.

The current worker generation: the BEFORE INSERT guard accepts a row only for a lease of the row's
organization that is ACTIVE, not claimed for reaping and whose heartbeat has not expired, at the
row's holder and fencing epoch, with no lease of a LARGER fencing epoch bound to the same job (a
replaced worker), whose heartbeat binds it to the row's project and job; and only when no row of a
LATER publication generation exists for the job. Else it raises (SQLSTATE 23514):
`training_metrics_lease_not_found`, `training_metrics_lease_not_active`,
`training_metrics_stale_epoch`, `training_metrics_not_this_job`,
`training_metrics_stale_generation`. It stamps `recorded_at` with the database clock.

Insert-only: `sovra_app` has SELECT and INSERT, no UPDATE, no DELETE; the primary key makes a
second write of the same point a conflict, never a replacement. ENABLE + FORCE row-level security
with the `tenant_isolation` policy.

Downgrade drops the table, its guard and its data.

Revision ID: 0065_training_run_metrics
Revises: 0063_case_status_reason_pair
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0065_training_run_metrics"
down_revision = "0063_case_status_reason_pair"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
LEASES = "compute_device_leases"
HEARTBEATS = "compute_lease_heartbeats"
TABLE = "training_run_metrics"
GUARD = "training_run_metrics_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"

KIND_TRAIN = 1
KIND_EVAL = 2
KIND_PREFLIGHT_MEMORY = 3
MAX_STEP = 10_000_000
MAX_VALUE = 1_000_000
MAX_TOKENS = 10**15
MAX_MEMORY_BYTES = 2**50
MAX_GENERATION = 1_000_000


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION '{code}' USING ERRCODE = '23514';"


def _bounded(column: str, high: int | float) -> str:
    # IS NOT NULL first: a comparison with NULL is unknown, and a CHECK passes on unknown.
    return f"{column} IS NOT NULL AND {column} >= 0 AND {column} < {high}"


_TRAIN = (
    f"kind = {KIND_TRAIN} AND step BETWEEN 1 AND {MAX_STEP} AND device_index = 0 "
    f"AND {_bounded('epoch', MAX_VALUE)} AND {_bounded('loss', MAX_VALUE)} "
    "AND learning_rate IS NOT NULL AND learning_rate >= 0 AND learning_rate <= 1 "
    f"AND {_bounded('grad_norm', MAX_VALUE)} "
    "AND trainable_tokens IS NOT NULL "
    f"AND trainable_tokens >= 0 AND trainable_tokens < {MAX_TOKENS} "
    "AND eval_loss IS NULL AND peak_memory_bytes IS NULL"
)
_EVAL = (
    f"kind = {KIND_EVAL} AND step BETWEEN 0 AND {MAX_STEP} AND device_index = 0 "
    f"AND {_bounded('eval_loss', MAX_VALUE)} "
    "AND epoch IS NULL AND loss IS NULL AND learning_rate IS NULL AND grad_norm IS NULL "
    "AND trainable_tokens IS NULL AND peak_memory_bytes IS NULL"
)
_MEMORY = (
    f"kind = {KIND_PREFLIGHT_MEMORY} AND step = 0 AND device_index BETWEEN -1 AND 63 "
    f"AND peak_memory_bytes IS NOT NULL AND peak_memory_bytes > 0 "
    f"AND peak_memory_bytes < {MAX_MEMORY_BYTES} "
    "AND epoch IS NULL AND loss IS NULL AND learning_rate IS NULL AND grad_norm IS NULL "
    "AND trainable_tokens IS NULL AND eval_loss IS NULL"
)
VALUES_CHECK = f"({_TRAIN}) OR ({_EVAL}) OR ({_MEMORY})"
IDENTITY_CHECK = (
    f"fencing_epoch > 0 AND length(holder_ref) > 0 "
    f"AND publication_generation BETWEEN 1 AND {MAX_GENERATION}"
)

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; BEGIN "
    "SELECT organization_id, holder_ref, fencing_epoch, state INTO l "
    f"FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("training_metrics_lease_not_found")
    + " END IF; "
    "IF l.state IS DISTINCT FROM 'active' THEN "
    + _raise("training_metrics_lease_not_active")
    + " END IF; "
    # A lease claimed for reaping is on its way to verified termination: nothing it measured
    # after that is the current generation's.
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.reaped_at IS NOT NULL) THEN "
    + _raise("training_metrics_lease_not_active")
    + " END IF; "
    # A lease whose heartbeat has expired is a worker that stopped beating: its numbers are not
    # the current generation's, even before the reaper claims it.
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.expires_at <= now()) THEN " + _raise("training_metrics_lease_not_active") + " END IF; "
    "IF l.holder_ref IS DISTINCT FROM NEW.holder_ref "
    "OR l.fencing_epoch IS DISTINCT FROM NEW.fencing_epoch THEN "
    + _raise("training_metrics_stale_epoch")
    + " END IF; "
    # A newer lease (a larger fencing epoch: epochs come from one sequence) is bound to the same
    # job by its own heartbeat: this worker was replaced, and its numbers are a stale worker's.
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.organization_id = NEW.organization_id "
    "AND hb.job_id = NEW.job_id AND hb.fencing_epoch > NEW.fencing_epoch) THEN "
    + _raise("training_metrics_stale_epoch")
    + " END IF; "
    # The lease's first beat bound it to one project and job: only that job's numbers.
    f"IF NOT EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.organization_id = NEW.organization_id AND hb.project_id = NEW.project_id "
    "AND hb.job_id = NEW.job_id) THEN " + _raise("training_metrics_not_this_job") + " END IF; "
    # A later publication of the job exists: this is an older generation's report.
    f"IF EXISTS (SELECT 1 FROM {TABLE} m WHERE m.organization_id = NEW.organization_id "
    "AND m.job_id = NEW.job_id AND m.publication_generation > NEW.publication_generation) THEN "
    + _raise("training_metrics_stale_generation")
    + " END IF; "
    "NEW.recorded_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("publication_generation", sa.Integer(), nullable=False),
        sa.Column("kind", sa.SmallInteger(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("device_index", sa.SmallInteger(), nullable=False),
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("holder_ref", sa.String(128), nullable=False),
        sa.Column("fencing_epoch", sa.BigInteger(), nullable=False),
        sa.Column("epoch", sa.Float(precision=53), nullable=True),
        sa.Column("loss", sa.Float(precision=53), nullable=True),
        sa.Column("learning_rate", sa.Float(precision=53), nullable=True),
        sa.Column("grad_norm", sa.Float(precision=53), nullable=True),
        sa.Column("trainable_tokens", sa.BigInteger(), nullable=True),
        sa.Column("eval_loss", sa.Float(precision=53), nullable=True),
        sa.Column("peak_memory_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint(
            "organization_id",
            "job_id",
            "publication_generation",
            "kind",
            "step",
            "device_index",
            name="pk_training_run_metrics",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_training_run_metrics_lease",
        ),
        sa.CheckConstraint(VALUES_CHECK, name="ck_training_run_metrics_values"),
        sa.CheckConstraint(IDENTITY_CHECK, name="ck_training_run_metrics_identity"),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(f"ix_{TABLE}_lease_id", TABLE, ["lease_id"])
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT ON {TABLE} FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON {TABLE} TO "{APP_ROLE_NAME}"')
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
    op.drop_index(f"ix_{TABLE}_lease_id", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
