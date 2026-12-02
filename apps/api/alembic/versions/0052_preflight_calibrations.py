"""Measured preflight calibrations for the training estimate (FTF-0703-P2; Sections 16 step 15, 18,
19, 65.1, 70.3).

`training_preflight_calibrations`: one row per real preflight measurement the training worker ran
on one GPU for one stored training experiment version. The worker loaded the verified base artifact
with that experiment's resolved configuration (method, precision, LoRA adapter, micro batch,
sequence length, gradient checkpointing) and timed real forward/backward/optimizer steps. The row
is bound to the experiment and to its `config_sha256`, and names the device (UUID, model name) and
the driver, CUDA and PyTorch versions it was measured with; the estimate uses it only while the
recorded hardware profile still shows that device with that driver.

An insert guard refuses a row whose experiment is not the caller's, is in another project, or whose
`config_sha256` is not the experiment's stored one. `sovra_app` has SELECT and INSERT only, and a
trigger refuses UPDATE and DELETE for every role, so a measurement is immutable. ENABLE + FORCE
row-level security with the `tenant_isolation` policy every prior migration uses (Section 65.1).

Revision ID: 0052_preflight_calibrations
Revises: 0049_evaluation_case_artifacts
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0052_preflight_calibrations"
down_revision = "0049_evaluation_case_artifacts"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLE = "training_preflight_calibrations"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_IMMUTABLE_FUNCTION = "training_preflight_calibrations_immutable"
_GUARD = "training_preflight_calibrations_insert_guard"
_HEX64 = "'^[0-9a-f]{64}$'"


def upgrade() -> None:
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
            sa.ForeignKey("organizations.id", ondelete="RESTRICT", name=f"fk_{TABLE}_org"),
            nullable=False,
        ),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("config_sha256", sa.String(64), nullable=False),
        sa.Column("device_uuid", sa.String(128), nullable=False),
        sa.Column("device_name", sa.String(200), nullable=False),
        sa.Column("driver_version", sa.String(64), nullable=False),
        sa.Column("cuda_version", sa.String(64), nullable=False),
        sa.Column("torch_version", sa.String(64), nullable=False),
        sa.Column("tokens_per_second", sa.BigInteger(), nullable=False),
        sa.Column("tokens_per_step", sa.Integer(), nullable=False),
        sa.Column("measured_steps", sa.Integer(), nullable=False),
        sa.Column("elapsed_ns", sa.BigInteger(), nullable=False),
        sa.Column("peak_memory_bytes", sa.BigInteger(), nullable=False),
        sa.Column("probe_sha256", sa.String(64), nullable=False),
        sa.Column("report_sha256", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(200), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_by", sa.String(200), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name=f"fk_{TABLE}_project",
        ),
        sa.CheckConstraint(
            "tokens_per_second > 0 AND tokens_per_step > 0 AND measured_steps > 0 "
            "AND elapsed_ns > 0 AND peak_memory_bytes > 0",
            name=f"ck_{TABLE}_numbers",
        ),
        sa.CheckConstraint(
            f"config_sha256 ~ {_HEX64} AND probe_sha256 ~ {_HEX64} AND report_sha256 ~ {_HEX64} "
            "AND length(device_uuid) > 0 AND length(device_name) > 0 "
            "AND length(driver_version) > 0 AND length(cuda_version) > 0 "
            "AND length(torch_version) > 0 AND length(worker_id) > 0 "
            "AND measured_at <= recorded_at",
            name=f"ck_{TABLE}_identity",
        ),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(
        f"ix_{TABLE}_experiment", TABLE, ["organization_id", "experiment_id", "config_sha256"]
    )
    op.execute(
        f"CREATE FUNCTION {_GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "DECLARE e_project uuid; e_sha text; BEGIN "
        "SELECT project_id, config_sha256 INTO e_project, e_sha FROM training_experiments "
        "WHERE id = NEW.experiment_id AND organization_id = NEW.organization_id; "
        "IF e_project IS DISTINCT FROM NEW.project_id "
        "OR e_sha IS DISTINCT FROM NEW.config_sha256 THEN "
        "RAISE EXCEPTION 'a calibration names an experiment of its project at its config hash' "
        "USING ERRCODE = 'check_violation', "
        "CONSTRAINT = 'tr_training_preflight_calibrations_experiment'; "
        "END IF; RETURN NEW; END $$"
    )
    op.execute(
        f"CREATE FUNCTION {_IMMUTABLE_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'training_preflight_calibration_immutable' USING ERRCODE = '23514'; END $$"
    )
    op.execute(
        f"CREATE TRIGGER {_GUARD} BEFORE INSERT ON {TABLE} FOR EACH ROW EXECUTE FUNCTION {_GUARD}()"
    )
    # Written out: the data-exposure gate reads the grants, ENABLE, FORCE and policy statically.
    op.execute(
        "CREATE TRIGGER training_preflight_calibrations_immutable BEFORE UPDATE OR DELETE "
        f"ON training_preflight_calibrations FOR EACH ROW EXECUTE FUNCTION {_IMMUTABLE_FUNCTION}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON training_preflight_calibrations TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE training_preflight_calibrations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE training_preflight_calibrations FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON training_preflight_calibrations FOR ALL "
        f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {TABLE}_immutable ON {TABLE}")
    op.execute(f"DROP TRIGGER IF EXISTS {_GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {_IMMUTABLE_FUNCTION}()")
    op.execute(f"DROP FUNCTION IF EXISTS {_GUARD}()")
    op.drop_index(f"ix_{TABLE}_experiment", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
