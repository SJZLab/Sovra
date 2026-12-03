"""Evaluation case termination (FTF-0615 S3; Sections 25, 29, 69.2, 77.6).

Adds why each evaluated case ended to `evaluation_case_results`, so a run's loop rate, retry rate
and steps per task are read from one table, never from the encrypted step traces:

- `termination_reason` -- the evaluation runner's closed outcome set (`completed`, `error`,
  `loop_detected`, `max_steps_exceeded`, `tool_policy_violation`, `case_deadline_exceeded`, ...);
- `tool_loop_detection` -- `active`, or `state_unobservable` when the tool backend could not
  report its state (repetition was then not judged: "no loop found" is not "not looked for");
- `steps_used` -- the real tool calls the case made;
- `retries` -- how many of them repeated a call that had raised.

The reason is the only source of truth for why a case ended: a loop, a step-limit end, a policy
refusal and the model's own refusal all classify REFUSAL and score `model_fail`, so no rate of
"model refusals" may be computed from `status`/`failure_reason` alone.

The database checks:
- the four values are all set or all NULL (a run recorded before this migration has none);
- the reason and the detection are in their closed sets;
- 0 <= retries <= steps_used;
- a loop or a step-limit end is only ever `model_fail` (Section 69.2: a runaway is a failed
  outcome, never cancelled or an infrastructure error).

Purely additive (nullable columns, CHECK constraints): existing rows stay valid; row-level security
(ENABLE + FORCE, `tenant_isolation`) and the `sovra_app` grants (SELECT, INSERT, table-level) on
the table are unchanged.

Revision ID: 0060_case_termination
Revises: 0059_compute_cost_ledger
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0060_case_termination"
down_revision = "0059_compute_cost_ledger"
branch_labels = None
depends_on = None

_TABLE = "evaluation_case_results"
# the evaluation runner's closed outcome set (workers.evaluation.job_runner.OUTCOMES)
_REASONS = (
    "completed",
    "error",
    "preflight_refused",
    "tool_policy_denied",
    "tool_policy_violation",
    "max_steps_exceeded",
    "unreported_tool_call",
    "reported_call_not_observed",
    "case_deadline_exceeded",
    "run_deadline_exceeded",
    "cancelled",
    "adapter_exception",
    "adapter_contract_violation",
    "halted_after_hung_case",
    "halted_after_policy_violation",
    "model_request_failed",
    "loop_detected",
)
_DETECTION = ("active", "state_unobservable")
_COLUMNS = ("termination_reason", "tool_loop_detection", "steps_used", "retries")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


_CHECKS = {
    # num_nulls, not `a IS NULL AND ...`: a CHECK that evaluates to NULL passes
    "ck_evaluation_case_results_termination_complete": (
        f"num_nulls({', '.join(_COLUMNS)}) IN (0, {len(_COLUMNS)})"
    ),
    "ck_evaluation_case_results_termination_reason": (
        f"termination_reason IS NULL OR {_in('termination_reason', _REASONS)}"
    ),
    "ck_evaluation_case_results_tool_loop_detection": (
        f"tool_loop_detection IS NULL OR {_in('tool_loop_detection', _DETECTION)}"
    ),
    "ck_evaluation_case_results_termination_counts": (
        "steps_used IS NULL OR (retries >= 0 AND retries <= steps_used)"
    ),
    "ck_evaluation_case_results_runaway_is_failure": (
        "termination_reason IS NULL "
        "OR termination_reason NOT IN ('loop_detected', 'max_steps_exceeded') "
        "OR status = 'model_fail'"
    ),
}


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("termination_reason", sa.String(32), nullable=True))
    op.add_column(_TABLE, sa.Column("tool_loop_detection", sa.String(24), nullable=True))
    op.add_column(_TABLE, sa.Column("steps_used", sa.Integer(), nullable=True))
    op.add_column(_TABLE, sa.Column("retries", sa.Integer(), nullable=True))
    for name, condition in _CHECKS.items():
        op.create_check_constraint(name, _TABLE, condition)


def downgrade() -> None:
    for name in reversed(list(_CHECKS)):
        op.drop_constraint(name, _TABLE, type_="check")
    for column in reversed(_COLUMNS):
        op.drop_column(_TABLE, column)
