"""FTF-0618 -- result aggregation of an evaluation run (Sections 23-30, 69.2).

Acceptance ("Aggregate exactly one accepted result per case/seed with complete denominator and
actual costs"): `aggregate_results` takes the run's `AggregationSpec` (the scheduled cases, the
declared seeds, the critical cases, the independence groups) and every `AttemptResult` the run
produced, and returns an `AggregateResult`:

  * the denominator is the scheduled count, `len(case_ids) * len(seeds)`, never the number of
    results that happened to arrive: a (case, seed) with no accepted result is counted in
    `not_run`, never dropped;
  * each (case, seed) has exactly ONE accepted terminal result (`accepted=True`). Retries are
    other attempts of the same pair with `accepted=False`: they are costed and counted
    (`retry_attempts`) but never chosen as a better answer (Section 69.2 "never choose the best
    stochastic response"). Two accepted results for one pair choose neither: the pair is counted
    `not_run` and `duplicate_accepted_result` is reported;
  * the seven categories (`pass`, `model_fail`, `tool_fail`, `infra_error`, `timeout`,
    `cancelled`, `not_run`) always appear in `category_counts`, zero or not, and sum to the
    denominator exactly;
  * cost is the exact sum (`fractions.Fraction`) of EVERY attempt, accepted or retried, in the
    spec's one currency. An unknown cost (None is not zero), an estimated price, a foreign
    currency or a missing cost is reported, and the total is then a lower bound, not a total.

Negative acceptance ("Missing/cancelled/infra results cannot silently disappear or be relabeled
to inflate success"):

  * a missing, cancelled, unrun or infra result stays in its own category and in the
    denominator; `success_rate` is `passed / denominator`, so none of them can raise it;
  * a critical case that did not pass is a `critical_failures` entry whatever its category
    (a critical case that never ran is a critical failure, not an absent one);
  * a result that is labeled `infra_error`, `timeout`, `cancelled` or `not_run` but whose
    termination reason is a model or tool effect (a call outside the tool policy, a loop, a step
    limit) is reported as `relabeled_model_effect` and counted `model_fail` (Section 69.2:
    "Critical model/tool effects cannot be relabeled infra errors");
  * the model-effect rates come from the stored termination reason, never from the category
    alone (FTF-0614-F1 binding: `termination_reason_counts` counts the accepted results' stored
    reasons, and a result with a category but no reason adds to no reason's count).

Result `status` is `complete` (no issue) or `incomplete` (at least one issue, a sorted tuple).
`final_ready` is the Section 69.2 final rule: no missing/duplicate/unexpected result, no
cancelled or unrun case, no unresolved infra error, and complete evidence. The aggregate states
counts and fractions only: confidence bounds and non-inferiority gates over them are FTF-H021's;
this module reports `independent_group_count` (Section 69.2: repeated seeds and near duplicates
are not independent tasks) so that task can use it.

Pure, synchronous, no I/O, no database and no schema change. No live caller yet (Section 25's
runtime loop and the comparison UI, FTF-0619, are its first callers), so `proving_symbol` stays
blank, same precedent as the sibling graders. `workers/evaluation` is this repository's
evaluation-worker root (the packet's `services/evaluation-worker/` path does not exist here).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Final

__all__ = [
    "CATEGORIES",
    "AggregateResult",
    "AggregationError",
    "AggregationSpec",
    "AttemptResult",
    "aggregate_results",
]

CATEGORIES: Final = (
    "pass",
    "model_fail",
    "tool_fail",
    "infra_error",
    "timeout",
    "cancelled",
    "not_run",
)
# termination reasons that are a model or tool effect: never an infrastructure outcome
_MODEL_EFFECTS: Final = frozenset(
    {
        "tool_policy_violation",
        "tool_policy_denied",
        "loop_detected",
        "max_steps_exceeded",
        "unreported_tool_call",
        "reported_call_not_observed",
        "halted_after_policy_violation",
    }
)
# the closed termination vocabulary (job_runner.OUTCOMES, the store's TERMINATION_REASONS);
# any other reason is refused, never passed through unexamined
_REASONS: Final = _MODEL_EFFECTS | frozenset(
    {
        "completed",
        "error",
        "preflight_refused",
        "case_deadline_exceeded",
        "run_deadline_exceeded",
        "cancelled",
        "adapter_exception",
        "adapter_contract_violation",
        "halted_after_hung_case",
        "model_request_failed",
    }
)
# a model effect hides under these labels; a pass that carries one is the same relabel
_NOT_AN_ANSWER: Final = frozenset({"pass", "infra_error", "timeout", "cancelled", "not_run"})
# lookups, never re-compared strings: once validated against the closed set, a case- or
# whitespace-tolerant comparison could not differ
_IS_ESTIMATE: Final = {"measured": False, "estimated": True}
_IS_FINAL: Final = {"development": False, "final_qualification": True, "runtime_probe": False}
_IS_PASS: Final = {category: category == "pass" for category in CATEGORIES}
_IS_NOT_AN_ANSWER: Final = {category: category in _NOT_AN_ANSWER for category in CATEGORIES}
_DECIMAL: Final = re.compile(r"(0|[1-9][0-9]*)(\.[0-9]+)?")
_MAX_TEXT: Final = 128


class AggregationError(ValueError):
    """The aggregator was called with a malformed spec or record. Never raised for an
    incomplete run: that is a normal `incomplete` result. The text never echoes a value."""


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > _MAX_TEXT:
        raise AggregationError(f"{name} must be a non-empty trimmed string")
    return value


def _decimal(value: object, name: str) -> Fraction:
    if not isinstance(value, str) or len(value) > 64 or _DECIMAL.fullmatch(value) is None:
        raise AggregationError(f"{name} must be a non-negative plain decimal string")
    return Fraction(value)


def _seed(value: object) -> int:
    if type(value) is not int or value < 0:
        raise AggregationError("a seed must be a non-negative int")
    return value


@dataclass(frozen=True)
class AggregationSpec:
    """What the run scheduled. `groups` maps a case to its independence group (cases sharing a
    conversation or a template share one); a case with no entry is its own group."""

    purpose: str
    currency: str
    case_ids: tuple[str, ...]
    seeds: tuple[int, ...]
    critical_case_ids: frozenset[str] = frozenset()
    groups: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.purpose, str) or self.purpose not in _IS_FINAL:
            raise AggregationError(f"purpose must be one of {sorted(_IS_FINAL)}")
        _text(self.currency, "currency")
        if not isinstance(self.case_ids, tuple) or not self.case_ids:
            raise AggregationError("case_ids must be a non-empty tuple")
        for case_id in self.case_ids:
            _text(case_id, "case id")
        if len(set(self.case_ids)) != len(self.case_ids):
            raise AggregationError("case_ids must be unique")
        if not isinstance(self.seeds, tuple) or not self.seeds:
            raise AggregationError("seeds must be a non-empty tuple")
        for seed in self.seeds:
            _seed(seed)
        if len(set(self.seeds)) != len(self.seeds):
            raise AggregationError("seeds must be unique")
        if not isinstance(self.critical_case_ids, frozenset) or not (
            self.critical_case_ids <= set(self.case_ids)
        ):
            raise AggregationError("critical_case_ids must be a frozenset of scheduled cases")
        if not isinstance(self.groups, Mapping) or not set(self.groups) <= set(self.case_ids):
            raise AggregationError("groups must map scheduled cases only")
        for group in self.groups.values():
            _text(group, "group id")


@dataclass(frozen=True)
class AttemptResult:
    """One attempt of one (case, seed). Exactly one attempt of a pair is `accepted`; the others
    are retries. `cost` is a decimal string, or None when the price is unknown."""

    attempt_id: str
    case_id: str
    seed: int
    category: str
    accepted: bool
    termination_reason: str | None = None
    cost: object = None
    cost_source: str = "measured"
    currency: str = ""


@dataclass(frozen=True)
class AggregateResult:
    status: str
    issues: tuple[str, ...]
    purpose: str
    denominator: int
    category_counts: Mapping[str, int]
    passed: int
    success_rate: Fraction
    critical_total: int
    critical_failures: int
    termination_reason_counts: Mapping[str, int]
    total_attempts: int
    retry_attempts: int
    total_cost: Fraction
    independent_group_count: int
    missing_pairs: tuple[tuple[str, int], ...]

    @property
    def complete(self) -> bool:
        return not self.issues

    @property
    def final_ready(self) -> bool:
        """Section 69.2: a final run has no missing, cancelled or unrun case and no unresolved
        infra error, and its evidence is complete."""
        return self.complete and _IS_FINAL[self.purpose]


def _checked(spec: object, attempts: object) -> tuple[AggregationSpec, tuple[AttemptResult, ...]]:
    if not isinstance(spec, AggregationSpec):
        raise AggregationError("spec must be an AggregationSpec")
    if not isinstance(attempts, list | tuple):
        raise AggregationError("attempts must be a list or tuple")
    for item in attempts:
        if not isinstance(item, AttemptResult):
            raise AggregationError("attempts must contain AttemptResult values")
        _text(item.attempt_id, "attempt_id")
        _text(item.case_id, "case_id")
        _seed(item.seed)
        if not isinstance(item.category, str) or item.category not in _IS_PASS:
            raise AggregationError("category must be one of the seven outcome categories")
        if type(item.accepted) is not bool:
            raise AggregationError("category must be one of the seven outcome categories")
        reason = item.termination_reason
        if reason is not None and (not isinstance(reason, str) or reason not in _REASONS):
            raise AggregationError("termination_reason is not a known termination reason")
        if not isinstance(item.cost_source, str) or item.cost_source not in _IS_ESTIMATE:
            raise AggregationError(f"cost_source must be one of {sorted(_IS_ESTIMATE)}")
        _text(item.currency, "currency")
        if item.cost is not None:
            _decimal(item.cost, "cost")
    return spec, tuple(attempts)


def aggregate_results(spec: AggregationSpec, attempts: Sequence[AttemptResult]) -> AggregateResult:
    spec, records = _checked(spec, attempts)
    issues: set[str] = set()
    scheduled = {(case, seed) for case in spec.case_ids for seed in spec.seeds}
    accepted: dict[tuple[str, int], AttemptResult] = {}
    duplicated: set[tuple[str, int]] = set()
    seen_ids: set[str] = set()
    total = Fraction(0)
    retries = 0
    for record in records:
        if record.attempt_id in seen_ids:
            issues.add("duplicate_attempt")
        seen_ids.add(record.attempt_id)
        pair = (record.case_id, record.seed)
        if pair not in scheduled:
            issues.add("unexpected_result")
        # every attempt is costed, accepted or retried, whatever its pair
        if record.cost is None:
            issues.add("unknown_cost")
        elif record.currency != spec.currency:
            issues.add("currency_mismatch")
        else:
            total += _decimal(record.cost, "cost")
        if _IS_ESTIMATE[record.cost_source]:
            issues.add("unmeasured_price")
        if pair not in scheduled:
            continue
        if not record.accepted:
            retries += 1
        elif pair in accepted:
            duplicated.add(pair)
        else:
            accepted[pair] = record
    for pair in duplicated:
        del accepted[pair]  # neither of two accepted results is chosen
        issues.add("duplicate_accepted_result")
    missing = tuple(
        sorted((case, seed) for case, seed in scheduled if (case, seed) not in accepted)
    )
    if any(pair not in duplicated for pair in missing):
        issues.add("missing_result")
    counts: Counter[str] = Counter(dict.fromkeys(CATEGORIES, 0))
    reasons: Counter[str] = Counter()
    critical_failures = 0
    for case, seed in sorted(scheduled):
        result = accepted.get((case, seed))
        category = "not_run" if result is None else result.category
        reason = None if result is None else result.termination_reason
        if reason in _MODEL_EFFECTS and _IS_NOT_AN_ANSWER[category]:
            issues.add("relabeled_model_effect")
            category = "model_fail"
        counts[category] += 1
        if reason is not None:
            reasons[reason] += 1
        if case in spec.critical_case_ids and not _IS_PASS[category]:
            critical_failures += 1
    if counts["infra_error"]:
        issues.add("unresolved_infra_error")
    if counts["cancelled"]:
        issues.add("cancelled_result")
    if counts["not_run"]:
        issues.add("unrun_case")
    denominator = len(scheduled)
    groups = {spec.groups.get(case, case) for case in spec.case_ids}
    return AggregateResult(
        status="incomplete" if issues else "complete",
        issues=tuple(sorted(issues)),
        purpose=spec.purpose,
        denominator=denominator,
        category_counts=dict(counts),
        passed=counts["pass"],
        success_rate=Fraction(counts["pass"], denominator),
        critical_total=len(spec.critical_case_ids) * len(spec.seeds),
        critical_failures=critical_failures,
        termination_reason_counts=dict(reasons),
        total_attempts=len(records),
        retry_attempts=retries,
        total_cost=total,
        independent_group_count=len(groups),
        missing_pairs=missing,
    )
