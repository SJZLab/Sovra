"""Evaluation case termination (FTF-0615 S3; Sections 25, 29, 69.2, 77.6).

Adds why each evaluated case ended to `evaluation_case_results`, so a run's loop rate, retry rate
and steps per task are read from one table, never from the encrypted step traces:

- `termination_reason` -- the evaluation runner's closed outcome set (`completed`, `error`,
  `loop_detected`, `max_steps_exceeded`, `tool_policy_violation`, `case_deadline_exceeded`, ...);
- `tool_loop_detection` -- for the run's tool backend (never for whether this case started):
  `active`; `state_unobservable` when the runner sees the calls but the backend cannot report its
  state (repetition was not judged: "no loop found" is not "not looked for"); `calls_unobserved`
  when the runner sees no tool call at all (an adapter without an observable backend);
- `steps_used` -- the steps the case used, in `step_unit`; never aggregated or compared across
  units; NULL where no count exists (excluded from steps per task, denominator stated);
- `step_unit` -- what a step is (Section 25: one iteration of the runtime loop): `model_turn` for
  a case that made a model request (FTF-0615 S4), `tool_dispatch` for a model-less case (one real
  tool call the runner saw), `reported_tool_call` for a model-less case whose calls the runner
  cannot see (the adapter's own unverified claim, the count its step-limit verdict was judged on);
- `retries` -- how many real tool calls repeated a call that had raised; NULL (unknown, never a
  fabricated 0) when the runner sees no tool call (`calls_unobserved`).

The reason is the only source of truth for why a case ended: a loop, a step-limit end, a policy
refusal and the model's own refusal all classify REFUSAL and score `model_fail`, so no rate of
"model refusals" may be computed from `status`/`failure_reason` alone.

The database checks:
- the reason, the detection and the unit are all set or all NULL (a run recorded before this
  migration has none); the step count is set with them, except NULL where no count exists -- a
  `calls_unobserved` / `reported_tool_call` case that was invoked and returned no result (the
  store, which knows the reason, pins which cases; the database cannot see "invoked"); retries
  are NULL exactly when the detection is `calls_unobserved` (and on an older row);
- the reason, the detection and the step unit are in their closed sets;
- a `reported_tool_call` count only on a `calls_unobserved` row, and a `calls_unobserved` row
  counts `reported_tool_call` or (S4) `model_turn`;
- 0 <= steps_used and 0 <= retries, and retries <= steps_used when a step is a tool dispatch
  (retries count tool calls; a model turn may ask for several);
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
_DETECTION = ("active", "state_unobservable", "calls_unobserved")
_STEP_UNITS = ("tool_dispatch", "model_turn", "reported_tool_call")
_COLUMNS = ("termination_reason", "tool_loop_detection", "steps_used", "step_unit", "retries")
# set together or not at all; `retries` follows its own rule (unknown when calls are unobserved)
_TOGETHER = ("termination_reason", "tool_loop_detection", "step_unit")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


_CHECKS = {
    # num_nulls, not `a IS NULL AND ...`: a CHECK that evaluates to NULL passes
    "ck_evaluation_case_results_termination_complete": (
        f"num_nulls({', '.join(_TOGETHER)}) IN (0, {len(_TOGETHER)})"
    ),
    # steps are known with every termination, except where no count exists: an unobserved
    # backend's case that was invoked and returned no result (the store pins which reasons)
    "ck_evaluation_case_results_steps_known": (
        "(termination_reason IS NULL AND steps_used IS NULL) OR (termination_reason IS NOT NULL "
        "AND (steps_used IS NOT NULL OR (tool_loop_detection = 'calls_unobserved' "
        "AND step_unit = 'reported_tool_call')))"
    ),
    # retries are tool calls that repeated a call that had raised: unknown (NULL) exactly when the
    # runner saw no tool call (calls_unobserved), never a fabricated 0; NULL for an older row
    "ck_evaluation_case_results_retries_known": (
        "(tool_loop_detection IS NULL AND retries IS NULL) OR (tool_loop_detection IS NOT NULL "
        "AND (retries IS NULL) = (tool_loop_detection = 'calls_unobserved'))"
    ),
    # a reported count is only ever the unobserved backend's; an unobserved backend counts its
    # adapter's reported calls, or (FTF-0615 S4) the model turns the hook does see
    "ck_evaluation_case_results_step_unit_source": (
        "step_unit IS NULL OR ((step_unit <> 'reported_tool_call' "
        "OR tool_loop_detection = 'calls_unobserved') AND (tool_loop_detection <> "
        "'calls_unobserved' OR step_unit IN ('reported_tool_call', 'model_turn')))"
    ),
    "ck_evaluation_case_results_termination_reason": (
        f"termination_reason IS NULL OR {_in('termination_reason', _REASONS)}"
    ),
    "ck_evaluation_case_results_tool_loop_detection": (
        f"tool_loop_detection IS NULL OR {_in('tool_loop_detection', _DETECTION)}"
    ),
    "ck_evaluation_case_results_step_unit": (
        f"step_unit IS NULL OR {_in('step_unit', _STEP_UNITS)}"
    ),
    "ck_evaluation_case_results_termination_counts": (
        "steps_used IS NULL OR (steps_used >= 0 AND (retries IS NULL OR (retries >= 0 "
        "AND (step_unit <> 'tool_dispatch' OR retries <= steps_used))))"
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
    op.add_column(_TABLE, sa.Column("step_unit", sa.String(24), nullable=True))
    op.add_column(_TABLE, sa.Column("retries", sa.Integer(), nullable=True))
    for name, condition in _CHECKS.items():
        op.create_check_constraint(name, _TABLE, condition)


def downgrade() -> None:
    for name in reversed(list(_CHECKS)):
        op.drop_constraint(name, _TABLE, type_="check")
    for column in reversed(_COLUMNS):
        op.drop_column(_TABLE, column)
