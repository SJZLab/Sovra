"""Evaluation case status/reason pair (FTF-0615 F1; Sections 25, 69.2, 77.6).

The store (`app/evaluation/evaluation_run_store.py`, `_REASONS_BY_STATUS`) refuses a case whose
`termination_reason` its `status` does not admit, on write and (this fix) on read. The database
did not: an owner-level UPDATE of a stored `model_fail` row to `pass` + `tool_policy_violation`
was accepted. `ck_evaluation_case_results_status_reason` admits exactly the store's pairs:

- `pass` only `completed` (a case the runner ended for any other reason never passed);
- `model_fail` the agent's own scored failures: `error`, `tool_policy_violation`, and the two
  runaways `loop_detected` and `max_steps_exceeded` (Section 69.2);
- every other status (`tool_fail`, `infra_error`, `timeout`, `cancelled`, `not_run`) any reason
  but a runaway;
- a row with no termination (a run recorded before 0060) any status, as before.

A status outside these, or a NULL status, admits no reason: the check is wrapped in
`COALESCE(..., false)` because a CHECK that evaluates to NULL passes.

The pairs are frozen here as revisions are (FTF-0615 F1's task proof reads them back and compares
them with the store's mapping). Purely a CHECK constraint: upgrade fails, changing nothing, if a
stored row already holds a pair outside the table (it is never rewritten). Row-level security
(ENABLE + FORCE, `tenant_isolation`) and the `sovra_app` grants (SELECT, INSERT) are unchanged.

Downgrade drops the constraint only (0060's pattern for its checks): no column or row is touched,
so no recorded fact can be lost and nothing needs to be refused.

Revision ID: 0063_case_status_reason_pair
Revises: 0062_tool_call_parser
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0063_case_status_reason_pair"
down_revision = "0062_tool_call_parser"
branch_labels = None
depends_on = None

_TABLE = "evaluation_case_results"
_CHECK = "ck_evaluation_case_results_status_reason"
# 0060's closed reason set, in its order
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
_RUNAWAYS = ("loop_detected", "max_steps_exceeded")
_NOT_A_RUNAWAY = tuple(reason for reason in _REASONS if reason not in _RUNAWAYS)
# status -> the reasons it admits (the store's `_REASONS_BY_STATUS`, frozen)
REASONS_BY_STATUS: dict[str, tuple[str, ...]] = {
    "pass": ("completed",),
    "model_fail": ("error", "tool_policy_violation", *_RUNAWAYS),
    "tool_fail": _NOT_A_RUNAWAY,
    "infra_error": _NOT_A_RUNAWAY,
    "timeout": _NOT_A_RUNAWAY,
    "cancelled": _NOT_A_RUNAWAY,
    "not_run": _NOT_A_RUNAWAY,
}


def _in(values: tuple[str, ...]) -> str:
    return f"({', '.join(repr(v) for v in values)})"


def condition() -> str:
    """The CHECK condition: no termination, or a pair the status admits (never NULL)."""
    pairs = " OR ".join(
        f"(status = '{status}' AND termination_reason IN {_in(reasons)})"
        for status, reasons in REASONS_BY_STATUS.items()
    )
    return f"termination_reason IS NULL OR COALESCE({pairs}, false)"


def upgrade() -> None:
    op.create_check_constraint(_CHECK, _TABLE, condition())


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
