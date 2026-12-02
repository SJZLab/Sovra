"""Evaluation case artifact references (FTF-0614-P1; Sections 6.19, 30, 65.1-65.2, 77.6).

Adds the two Section 6.19 columns FTF-R004-P5 left to FTF-0614, each with the sha256 of the
object it names, to `evaluation_case_results`:

- `raw_output_uri` / `raw_output_sha256` -- the case's raw model output;
- `tool_trace_uri` / `tool_trace_sha256` -- the case's step and tool trace.

The objects themselves are written by the evaluation worker
(`workers.evaluation.case_artifact_writer`) to the object store through the certified FTF-R017
S3 client, encrypted with SSE-C (Section 6.19 "raw_output_uri encrypted"). A row holds only the
reference and the digest, never the content:

- a reference and its digest are both NULL or both set;
- a digest is lower-case hex sha256;
- a reference is an `s3://<bucket>/organizations/<organization_id>/evaluation-case-artifacts/
  <case_id>/<file>` key (the FTF-H003 tenant key policy) whose organization and case segments
  are this row's own `organization_id` and `case_id` -- checked by the database, so a row cannot
  point at another tenant's or another case's object, and a column cannot hold free text.

Purely additive (nullable columns, CHECK constraints): existing rows stay valid, row-level
security (ENABLE + FORCE, `tenant_isolation`) and the `sovra_app` grants (SELECT, INSERT) on the
table are unchanged.

Revision ID: 0049_evaluation_case_artifacts
Revises: 0048_review_export_binding
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0049_evaluation_case_artifacts"
down_revision = "0048_review_export_binding"
branch_labels = None
depends_on = None

_TABLE = "evaluation_case_results"
_HEX64 = "'^[0-9a-f]{64}$'"
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_KEY_SHAPE = (
    "'^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/organizations/"
    + _UUID
    + "/evaluation-case-artifacts/"
    + _UUID
    + "/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'"
)
_KINDS = ("raw_output", "tool_trace")


def _reference_check(kind: str) -> str:
    uri, digest = f"{kind}_uri", f"{kind}_sha256"
    # split_part(uri, '/', n): 1 's3:', 2 '', 3 bucket, 4 'organizations', 5 organization id,
    # 6 'evaluation-case-artifacts', 7 case id, 8 file
    # num_nulls, not `x IS NULL AND y IS NULL OR (...)`: with one side NULL the regex test is
    # NULL, and a CHECK that evaluates to NULL passes
    return (
        f"num_nulls({uri}, {digest}) <> 1 AND ({uri} IS NULL OR ("
        f"{digest} ~ {_HEX64} AND {uri} ~ {_KEY_SHAPE} "
        f"AND split_part({uri}, '/', 5) = organization_id::text "
        f"AND split_part({uri}, '/', 7) = case_id::text))"
    )


def upgrade() -> None:
    for kind in _KINDS:
        op.add_column(_TABLE, sa.Column(f"{kind}_uri", sa.String(512), nullable=True))
        op.add_column(_TABLE, sa.Column(f"{kind}_sha256", sa.String(64), nullable=True))
        op.create_check_constraint(
            f"ck_evaluation_case_results_{kind}_reference", _TABLE, _reference_check(kind)
        )
    # a case that never ran (`not_run`) has no output and no trace
    op.create_check_constraint(
        "ck_evaluation_case_results_not_run_artifacts",
        _TABLE,
        "status <> 'not_run' OR (raw_output_uri IS NULL AND tool_trace_uri IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_evaluation_case_results_not_run_artifacts", _TABLE, type_="check")
    for kind in reversed(_KINDS):
        op.drop_constraint(f"ck_evaluation_case_results_{kind}_reference", _TABLE, type_="check")
        op.drop_column(_TABLE, f"{kind}_sha256")
        op.drop_column(_TABLE, f"{kind}_uri")
