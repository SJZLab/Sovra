"""Evaluation runs and their case results (FTF-R004-P5; Sections 6.18, 6.19, 65.1, 77.6).

`evaluation_runs` stores one row per normalized Inspect bridge run (FTF-R004-P3 + P4) of a
locked evaluation suite; `evaluation_case_results` one row per scheduled case of that run.
Both are append-only for the application: a run is never edited or deleted.

- Composite foreign keys, all ON DELETE RESTRICT, so a run can only name rows of its own
  organization and project: the project, the suite `(organization_id, project_id, id)`, the
  model version `(organization_id, project_id, id)` or the organization's baseline catalog
  entry `(organization_id, id)`; a case result names its run `(organization_id, project_id, id)`
  and its case `(organization_id, id)`.
- Exactly one target (`num_nonnulls(model_version_id, baseline_catalog_entry_id) = 1`).
- Content-free: digests, ids, categories and counts only. `raw_output_uri` / `tool_trace_uri`
  (Section 6.19) are deliberately absent: no raw-output object writer exists yet (FTF-0614 owns
  them), and an always-NULL column would be designed-not-wired. Raw model output is never a
  column.
- `score` and `failure_reason` are fixed by the category: 1 / NULL for `pass`, 0 / the category
  for a scored failure, NULL / the category for `cancelled` and `not_run`.
- `status` is `blocked` exactly when `blocking_codes` is non-empty.
- ENABLE + FORCE row-level security with the `tenant_isolation` policy every prior migration
  uses (Section 65.1). `sovra_app` is granted SELECT and INSERT only (no UPDATE, no DELETE).

Revision ID: 0041_evaluation_runs
Revises: 0040_training_experiments
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0041_evaluation_runs"
down_revision = "0040_training_experiments"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
_HEX64 = "'^[0-9a-f]{64}$'"
_CATEGORIES = "'pass', 'model_fail', 'tool_fail', 'infra_error', 'timeout', 'cancelled', 'not_run'"
_SCORED_FAILURES = "'model_fail', 'tool_fail', 'infra_error', 'timeout'"


def _uuid(name: str, *, nullable: bool = False) -> sa.Column[Any]:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable)


def _created_at() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        "evaluation_runs",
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
                "organizations.id", ondelete="RESTRICT", name="fk_evaluation_runs_organization_id"
            ),
            nullable=False,
        ),
        _uuid("project_id"),
        _uuid("suite_id"),
        _uuid("model_version_id", nullable=True),
        _uuid("baseline_catalog_entry_id", nullable=True),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_sha256", sa.String(64), nullable=False),
        sa.Column("log_sha256", sa.String(64), nullable=False),
        sa.Column("suite_sha256", sa.String(64), nullable=False),
        sa.Column("bridge_run_id", sa.String(128), nullable=False),
        sa.Column("total_cases", sa.Integer(), nullable=False),
        sa.Column("passed_cases", sa.Integer(), nullable=False),
        sa.Column("failed_cases", sa.Integer(), nullable=False),
        sa.Column("critical_failures", sa.Integer(), nullable=False),
        sa.Column("task_denominator", sa.Integer(), nullable=False),
        sa.Column("independent_group_count", sa.Integer(), nullable=False),
        sa.Column("uncertainty_method", sa.String(64), nullable=True),
        _uuid("candidate_freeze_id", nullable=True),
        sa.Column("cost", sa.Numeric(18, 6), nullable=True),
        sa.Column("latency_p50_ms", sa.Integer(), nullable=True),
        sa.Column("latency_p95_ms", sa.Integer(), nullable=True),
        sa.Column("latency_p99_ms", sa.Integer(), nullable=True),
        sa.Column("compatibility_tuple", postgresql.JSONB(), nullable=False),
        sa.Column("blocking_codes", postgresql.JSONB(), nullable=False),
        sa.Column("created_by", sa.String(200), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name="fk_evaluation_runs_project",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id", "suite_id"],
            [
                "evaluation_suites.organization_id",
                "evaluation_suites.project_id",
                "evaluation_suites.id",
            ],
            ondelete="RESTRICT",
            name="fk_evaluation_runs_suite",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id", "model_version_id"],
            ["model_versions.organization_id", "model_versions.project_id", "model_versions.id"],
            ondelete="RESTRICT",
            name="fk_evaluation_runs_model_version",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "baseline_catalog_entry_id"],
            ["model_catalog_entries.organization_id", "model_catalog_entries.id"],
            ondelete="RESTRICT",
            name="fk_evaluation_runs_baseline_catalog_entry",
        ),
        sa.UniqueConstraint(
            "organization_id", "project_id", "id", name="uq_evaluation_runs_org_project_id"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "project_id",
            "bridge_run_id",
            name="uq_evaluation_runs_bridge_run",
        ),
        sa.CheckConstraint(
            "num_nonnulls(model_version_id, baseline_catalog_entry_id) = 1",
            name="ck_evaluation_runs_one_target",
        ),
        sa.CheckConstraint(
            "purpose IN ('development', 'final_qualification', 'runtime_probe')",
            name="ck_evaluation_runs_purpose",
        ),
        sa.CheckConstraint("status IN ('completed', 'blocked')", name="ck_evaluation_runs_status"),
        sa.CheckConstraint(f"result_sha256 ~ {_HEX64}", name="ck_evaluation_runs_result_sha256"),
        sa.CheckConstraint(f"log_sha256 ~ {_HEX64}", name="ck_evaluation_runs_log_sha256"),
        sa.CheckConstraint(f"suite_sha256 ~ {_HEX64}", name="ck_evaluation_runs_suite_sha256"),
        sa.CheckConstraint(
            "bridge_run_id ~ '^[\\x21-\\x7E]{1,128}$'", name="ck_evaluation_runs_bridge_run_id"
        ),
        sa.CheckConstraint(
            "total_cases >= 1 AND passed_cases >= 0 AND failed_cases >= 0 "
            "AND passed_cases + failed_cases = total_cases "
            "AND critical_failures BETWEEN 0 AND failed_cases "
            "AND task_denominator = total_cases "
            "AND independent_group_count BETWEEN 1 AND total_cases",
            name="ck_evaluation_runs_counts",
        ),
        sa.CheckConstraint(
            "(cost IS NULL OR cost >= 0) "
            "AND (latency_p50_ms IS NULL OR latency_p50_ms >= 0) "
            "AND (latency_p95_ms IS NULL OR latency_p95_ms >= 0) "
            "AND (latency_p99_ms IS NULL OR latency_p99_ms >= 0)",
            name="ck_evaluation_runs_measurements",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(compatibility_tuple) = 'object'",
            name="ck_evaluation_runs_compatibility_tuple",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(blocking_codes) = 'array' "
            "AND (status = 'blocked') = (jsonb_array_length(blocking_codes) > 0)",
            name="ck_evaluation_runs_blocking_codes",
        ),
        sa.CheckConstraint(
            "created_by ~ '^\\S(.*\\S)?$' AND char_length(created_by) <= 200",
            name="ck_evaluation_runs_created_by",
        ),
    )
    op.create_index("ix_evaluation_runs_organization_id", "evaluation_runs", ["organization_id"])
    op.create_index("ix_evaluation_runs_project_id", "evaluation_runs", ["project_id"])

    op.create_table(
        "evaluation_case_results",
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
                "organizations.id",
                ondelete="RESTRICT",
                name="fk_evaluation_case_results_organization_id",
            ),
            nullable=False,
        ),
        _uuid("project_id"),
        _uuid("evaluation_run_id"),
        _uuid("case_id"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("failure_reason", sa.String(16), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("inference_cost", sa.Numeric(18, 6), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id", "evaluation_run_id"],
            [
                "evaluation_runs.organization_id",
                "evaluation_runs.project_id",
                "evaluation_runs.id",
            ],
            ondelete="RESTRICT",
            name="fk_evaluation_case_results_run",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "case_id"],
            ["evaluation_cases.organization_id", "evaluation_cases.id"],
            ondelete="RESTRICT",
            name="fk_evaluation_case_results_case",
        ),
        sa.UniqueConstraint(
            "evaluation_run_id", "case_id", name="uq_evaluation_case_results_run_case"
        ),
        sa.CheckConstraint(f"status IN ({_CATEGORIES})", name="ck_evaluation_case_results_status"),
        sa.CheckConstraint(
            "(status = 'pass' AND score = 1 AND failure_reason IS NULL) "
            f"OR (status IN ({_SCORED_FAILURES}) AND score = 0 AND failure_reason = status) "
            "OR (status IN ('cancelled', 'not_run') AND score IS NULL AND failure_reason = status)",
            name="ck_evaluation_case_results_score",
        ),
        sa.CheckConstraint(
            "(latency_ms IS NULL OR latency_ms >= 0) "
            "AND (input_tokens IS NULL OR input_tokens >= 0) "
            "AND (output_tokens IS NULL OR output_tokens >= 0) "
            "AND (inference_cost IS NULL OR inference_cost >= 0)",
            name="ck_evaluation_case_results_measurements",
        ),
    )
    op.create_index(
        "ix_evaluation_case_results_organization_id",
        "evaluation_case_results",
        ["organization_id"],
    )
    op.create_index(
        "ix_evaluation_case_results_run_id", "evaluation_case_results", ["evaluation_run_id"]
    )

    op.execute(f'GRANT SELECT, INSERT ON evaluation_runs TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE evaluation_runs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE evaluation_runs FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON evaluation_runs FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )
    op.execute(f'GRANT SELECT, INSERT ON evaluation_case_results TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE evaluation_case_results ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE evaluation_case_results FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON evaluation_case_results FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    for table in ("evaluation_case_results", "evaluation_runs"):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f'REVOKE ALL ON {table} FROM "{APP_ROLE_NAME}"')
    op.drop_index("ix_evaluation_case_results_run_id", table_name="evaluation_case_results")
    op.drop_index(
        "ix_evaluation_case_results_organization_id", table_name="evaluation_case_results"
    )
    op.drop_table("evaluation_case_results")
    op.drop_index("ix_evaluation_runs_project_id", table_name="evaluation_runs")
    op.drop_index("ix_evaluation_runs_organization_id", table_name="evaluation_runs")
    op.drop_table("evaluation_runs")
