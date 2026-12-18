#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,call-arg,var-annotated,list-item"
# ruff: noqa: E501
"""FTF-0618 -- Result aggregation.

Runnable without any database or network: `aggregate_results` is a pure, synchronous,
no-I/O function (no independent schema change).

Acceptance ("Aggregate exactly one accepted result per case/seed with complete denominator and
actual costs"): test_denominator_is_scheduled_pairs, test_one_accepted_result_per_pair,
test_retries_are_costed_not_chosen, test_cost_is_exact_sum_of_every_attempt,
test_seven_categories_sum_to_denominator, test_groups_count_independent_units.

Negative acceptance ("Missing/cancelled/infra results cannot silently disappear or be relabeled
to inflate success"): test_missing_result_stays_in_denominator, test_cancelled_and_infra_stay_counted,
test_relabeled_model_effect_is_a_failure, test_critical_never_run_is_failure,
test_duplicate_accepted_result_chooses_neither, test_unknown_and_estimated_cost_not_zero,
test_reason_counts_come_from_stored_reason, test_best_of_retries_is_never_chosen.

Run directly: python3 tests/tasks/test_ftf_0618.py
"""

from __future__ import annotations

import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from workers.evaluation.result_aggregation import (  # noqa: E402
    CATEGORIES,
    AggregationError,
    AggregationSpec,
    AttemptResult,
    aggregate_results,
)

FAILURES: list[str] = []
CID = "FTF-0618"


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


def raises(fn: Any) -> bool:
    try:
        fn()
    except AggregationError:
        return True
    except Exception:  # noqa: BLE001 -- the wrong exception type is a failed check
        return False
    return False


def spec(**kw: Any) -> AggregationSpec:
    base: dict[str, Any] = {
        "purpose": "development",
        "currency": "USD",
        "case_ids": ("c1", "c2"),
        "seeds": (0, 1),
    }
    base.update(kw)
    return AggregationSpec(**base)


_COUNTER = [0]


def att(case: str, seed: int, category: str = "pass", **kw: Any) -> AttemptResult:
    _COUNTER[0] += 1
    base: dict[str, Any] = {
        "attempt_id": f"a{_COUNTER[0]}",
        "case_id": case,
        "seed": seed,
        "category": category,
        "accepted": True,
        "cost": "0.5",
        "currency": "USD",
    }
    base.update(kw)
    return AttemptResult(**base)


def full(**kw: Any) -> list[AttemptResult]:
    return [att(c, s, **kw) for c in ("c1", "c2") for s in (0, 1)]


def test_denominator_is_scheduled_pairs() -> None:
    r = aggregate_results(spec(), full())
    check(CID, "denominator is cases x seeds", r.denominator == 4)
    check(CID, "all pass completes", r.status == "complete" and r.issues == ())
    check(CID, "success rate is an exact fraction", r.success_rate == Fraction(1))
    r2 = aggregate_results(spec(), full()[:1])
    check(CID, "one result of four keeps the denominator at four", r2.denominator == 4)
    check(CID, "one of four passed is 1/4", r2.success_rate == Fraction(1, 4))


def test_one_accepted_result_per_pair() -> None:
    r = aggregate_results(spec(), full())
    check(CID, "four accepted results, no retries", r.total_attempts == 4 and r.retry_attempts == 0)
    check(CID, "no missing pair", r.missing_pairs == ())


def test_retries_are_costed_not_chosen() -> None:
    attempts = full()
    attempts[0] = att("c1", 0, "model_fail", cost="1")
    attempts.append(att("c1", 0, "pass", accepted=False, cost="2"))
    r = aggregate_results(spec(), attempts)
    check(CID, "the accepted failure stands; the better retry is not chosen", r.passed == 3)
    check(CID, "the retry is counted", r.retry_attempts == 1 and r.total_attempts == 5)
    check(CID, "the retry is costed", r.total_cost == Fraction(1) + Fraction(3, 2) + 2)


def test_best_of_retries_is_never_chosen() -> None:
    attempts = [att(c, s, "model_fail", cost="1") for c in ("c1", "c2") for s in (0, 1)]
    attempts += [att(c, s, "pass", accepted=False) for c in ("c1", "c2") for s in (0, 1)]
    r = aggregate_results(spec(), attempts)
    check(CID, "passing retries never raise the pass count", r.passed == 0)
    check(CID, "success rate stays 0", r.success_rate == 0)


def test_cost_is_exact_sum_of_every_attempt() -> None:
    attempts = [
        att("c1", 0, cost="0.1"),
        att("c1", 1, cost="0.2"),
        att("c2", 0, cost="0.3"),
        att("c2", 1, cost="0"),
    ]
    r = aggregate_results(spec(), attempts)
    check(CID, "0.1+0.2+0.3 is exactly 0.6", r.total_cost == Fraction(6, 10))
    check(CID, "a measured zero is a real cost", r.status == "complete")


def test_seven_categories_sum_to_denominator() -> None:
    attempts = [
        att("c1", 0, "pass"),
        att("c1", 1, "model_fail", termination_reason="error"),
        att("c2", 0, "timeout"),
        att("c2", 1, "tool_fail"),
    ]
    r = aggregate_results(spec(), attempts)
    check(
        CID,
        "every category key is present",
        tuple(r.category_counts) == CATEGORIES or set(r.category_counts) == set(CATEGORIES),
    )
    check(
        CID, "the counts sum to the denominator", sum(r.category_counts.values()) == r.denominator
    )
    check(CID, "timeout stays in the denominator", r.category_counts["timeout"] == 1)
    check(CID, "a zero category is present as 0", r.category_counts["cancelled"] == 0)


def test_groups_count_independent_units() -> None:
    r = aggregate_results(spec(groups={"c1": "g", "c2": "g"}), full())
    check(CID, "two cases of one group are one independent group", r.independent_group_count == 1)
    r2 = aggregate_results(spec(), full())
    check(CID, "seeds never add independent groups", r2.independent_group_count == 2)


def test_missing_result_stays_in_denominator() -> None:
    attempts = full()[:3]
    r = aggregate_results(spec(), attempts)
    check(
        CID,
        "a missing pair is reported",
        "missing_result" in r.issues and r.missing_pairs == (("c2", 1),),
    )
    check(CID, "a missing pair counts not_run", r.category_counts["not_run"] == 1)
    check(CID, "the run is incomplete", r.status == "incomplete" and not r.final_ready)
    check(CID, "the rate cannot ignore it", r.success_rate == Fraction(3, 4))


def test_cancelled_and_infra_stay_counted() -> None:
    attempts = [att("c1", 0), att("c1", 1, "cancelled"), att("c2", 0, "infra_error"), att("c2", 1)]
    r = aggregate_results(spec(purpose="final_qualification"), attempts)
    check(
        CID,
        "cancelled and infra errors keep their categories",
        r.category_counts["cancelled"] == 1 and r.category_counts["infra_error"] == 1,
    )
    check(CID, "both are reported", {"cancelled_result", "unresolved_infra_error"} <= set(r.issues))
    check(CID, "a final run with them is not final-ready", not r.final_ready)
    check(CID, "the pass rate is 2/4, not 2/2", r.success_rate == Fraction(1, 2))


def test_final_ready_requires_final_purpose() -> None:
    final = aggregate_results(spec(purpose="final_qualification"), full())
    dev = aggregate_results(spec(), full())
    check(CID, "a complete final run is final-ready", final.final_ready)
    check(CID, "a development run is never final-ready", not dev.final_ready)


def test_relabeled_model_effect_is_a_failure() -> None:
    attempts = full()
    attempts[1] = att("c1", 1, "infra_error", termination_reason="tool_policy_violation")
    attempts[2] = att("c2", 0, "timeout", termination_reason="loop_detected")
    r = aggregate_results(spec(), attempts)
    check(CID, "the relabel is reported", "relabeled_model_effect" in r.issues)
    check(CID, "both count as model failures", r.category_counts["model_fail"] == 2)
    check(
        CID,
        "neither stays an infra error or timeout",
        r.category_counts["infra_error"] == 0 and r.category_counts["timeout"] == 0,
    )
    check(
        CID,
        "never final-ready",
        not aggregate_results(spec(purpose="final_qualification"), attempts).final_ready,
    )
    # a real infra error with an infra reason is not relabeled
    ok = full()
    ok[0] = att("c1", 0, "infra_error", termination_reason="adapter_exception")
    r2 = aggregate_results(spec(), ok)
    check(
        CID,
        "a genuine infra error is not reclassified",
        r2.category_counts["infra_error"] == 1 and "relabeled_model_effect" not in r2.issues,
    )


def test_critical_never_run_is_failure() -> None:
    r = aggregate_results(spec(critical_case_ids=frozenset({"c1"})), [att("c2", 0), att("c2", 1)])
    check(
        CID,
        "a critical case with no result is a critical failure per seed",
        r.critical_failures == 2,
    )
    check(CID, "critical total is cases x seeds", r.critical_total == 2)
    r2 = aggregate_results(spec(critical_case_ids=frozenset({"c1"})), full())
    check(CID, "passing critical cases fail nothing", r2.critical_failures == 0)
    r3 = aggregate_results(
        spec(critical_case_ids=frozenset({"c1"})),
        [att("c1", 0, "cancelled"), att("c1", 1), att("c2", 0), att("c2", 1)],
    )
    check(CID, "a cancelled critical case is a critical failure", r3.critical_failures == 1)


def test_duplicate_accepted_result_chooses_neither() -> None:
    attempts = full()
    attempts.append(att("c1", 0, "model_fail"))
    r = aggregate_results(spec(), attempts)
    check(CID, "two accepted results are reported", "duplicate_accepted_result" in r.issues)
    check(
        CID,
        "neither is chosen: the pair counts not_run",
        r.category_counts["not_run"] == 1 and r.passed == 3,
    )
    check(CID, "it is a duplicate, not a missing result", "missing_result" not in r.issues)
    check(CID, "never complete", r.status == "incomplete")


def test_unexpected_and_duplicate_ids() -> None:
    attempts = full() + [att("zz", 0)]
    r = aggregate_results(spec(), attempts)
    check(
        CID,
        "an unscheduled case is reported and never counted",
        "unexpected_result" in r.issues and r.denominator == 4 and r.passed == 4,
    )
    r2 = aggregate_results(
        spec(),
        attempts[:3]
        + [AttemptResult(**{**attempts[3].__dict__, "attempt_id": attempts[0].attempt_id})],
    )
    check(CID, "a repeated attempt id is reported", "duplicate_attempt" in r2.issues)
    r3 = aggregate_results(spec(), full() + [att("c1", 9)])
    check(CID, "an unscheduled seed is reported", "unexpected_result" in r3.issues)


def test_unknown_and_estimated_cost_not_zero() -> None:
    attempts = full()
    attempts[0] = att("c1", 0, cost=None)
    r = aggregate_results(spec(), attempts)
    check(
        CID, "an unknown cost is reported", "unknown_cost" in r.issues and r.status == "incomplete"
    )
    check(
        CID,
        "unknown is not summed as zero but the known costs are kept",
        r.total_cost == Fraction(3, 2),
    )
    est = full()
    est[0] = att("c1", 0, cost_source="estimated")
    check(
        CID,
        "an estimated price is reported",
        "unmeasured_price" in aggregate_results(spec(), est).issues,
    )
    foreign = full()
    foreign[0] = att("c1", 0, currency="EUR", cost="100")
    rf = aggregate_results(spec(), foreign)
    check(
        CID,
        "a foreign currency is reported and never summed",
        "currency_mismatch" in rf.issues and rf.total_cost == Fraction(3, 2),
    )
    unexpected = full() + [att("zz", 0, cost="7")]
    check(
        CID,
        "an unscheduled attempt is still costed",
        aggregate_results(spec(), unexpected).total_cost == Fraction(2) + 7 + 0,
    )


def test_reason_counts_come_from_stored_reason() -> None:
    attempts = [
        att("c1", 0, "model_fail", termination_reason="loop_detected"),
        att("c1", 1, "model_fail"),
        att("c2", 0, "model_fail", termination_reason="max_steps_exceeded"),
        att("c2", 1, "pass", termination_reason="completed"),
    ]
    r = aggregate_results(spec(), attempts)
    check(
        CID,
        "a model_fail with no reason adds to no reason's count",
        sum(r.termination_reason_counts.values()) == 3,
    )
    check(
        CID,
        "loop_detected is counted from its reason",
        r.termination_reason_counts.get("loop_detected") == 1,
    )
    check(CID, "the category count is its own field", r.category_counts["model_fail"] == 3)
    retried = attempts + [
        att("c1", 1, "model_fail", accepted=False, termination_reason="loop_detected")
    ]
    check(
        CID,
        "a retry's reason is not counted",
        aggregate_results(spec(), retried).termination_reason_counts.get("loop_detected") == 1,
    )


def test_malformed_input_fails_closed() -> None:
    secret = "leak-me-4417"
    check(CID, "bad purpose raises", raises(lambda: spec(purpose="x")))
    check(CID, "empty cases raise", raises(lambda: spec(case_ids=())))
    check(CID, "duplicate cases raise", raises(lambda: spec(case_ids=("a", "a"))))
    check(CID, "list cases raise", raises(lambda: spec(case_ids=["a"])))
    check(CID, "empty seeds raise", raises(lambda: spec(seeds=())))
    check(CID, "duplicate seeds raise", raises(lambda: spec(seeds=(1, 1))))
    check(CID, "bool seed raises", raises(lambda: spec(seeds=(True,))))
    check(CID, "negative seed raises", raises(lambda: spec(seeds=(-1,))))
    check(
        CID,
        "critical outside the suite raises",
        raises(lambda: spec(critical_case_ids=frozenset({"nope"}))),
    )
    check(CID, "group of an unscheduled case raises", raises(lambda: spec(groups={"nope": "g"})))
    check(CID, "untrimmed case id raises", raises(lambda: spec(case_ids=(" a",))))
    check(CID, "blank currency raises", raises(lambda: spec(currency=" ")))
    check(CID, "non-spec raises", raises(lambda: aggregate_results(None, [])))
    check(
        CID,
        "an empty string is not an empty result list",
        raises(lambda: aggregate_results(spec(), "")),
    )
    check(CID, "a set of attempts raises", raises(lambda: aggregate_results(spec(), set(full()))))
    check(CID, "string attempts raise", raises(lambda: aggregate_results(spec(), "abc")))
    check(CID, "non-attempt raises", raises(lambda: aggregate_results(spec(), [object()])))
    check(
        CID,
        "unknown category raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, "PASS")])),
    )
    check(
        CID,
        "non-bool accepted raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, accepted=1)])),
    )
    check(
        CID,
        "bad cost source raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost_source="guess")])),
    )
    check(
        CID,
        "negative cost raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost="-1")])),
    )
    check(
        CID,
        "float cost raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost=0.5)])),
    )
    check(
        CID,
        "blank attempt currency raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, currency="")])),
    )
    check(
        CID,
        "blank reason raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, termination_reason=" ")])),
    )
    try:
        aggregate_results(spec(), [att("c1", 0, cost=secret)])
    except AggregationError as exc:
        check(CID, "a bad value is not echoed", secret not in str(exc))
    else:
        check(CID, "a bad cost value raises", False)


def test_exactness_and_boundaries() -> None:
    check(CID, "purpose is exact: no case folding", raises(lambda: spec(purpose="Development")))
    check(CID, "purpose is exact: no trimming", raises(lambda: spec(purpose="development ")))
    check(CID, "a non-string purpose raises", raises(lambda: spec(purpose=None)))
    check(CID, "trailing space in an id raises", raises(lambda: spec(case_ids=("a ",))))
    check(CID, "leading space in an id raises", raises(lambda: spec(case_ids=(" a",))))
    longest = "x" * 128
    check(CID, "a 128-character id is allowed", spec(case_ids=(longest,)).case_ids == (longest,))
    check(CID, "a 129-character id raises", raises(lambda: spec(case_ids=("x" * 129,))))
    cost64 = "1" * 64
    check(
        CID,
        "a 64-character cost is allowed",
        aggregate_results(spec(), [att("c1", 0, cost=cost64)]).total_cost >= int(cost64),
    )
    check(
        CID,
        "a 65-character cost raises",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost="1" * 65)])),
    )
    both = spec(critical_case_ids=frozenset({"c1", "c2"}))
    check(CID, "every case may be critical", both.critical_case_ids == frozenset({"c1", "c2"}))
    check(
        CID,
        "cost source is exact: no case folding",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost_source="Estimated")])),
    )
    check(
        CID,
        "cost source is exact: no trimming",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, cost_source="measured ")])),
    )
    check(
        CID,
        "category is exact: no trimming",
        raises(lambda: aggregate_results(spec(), [att("c1", 0, "pass ")])),
    )


def test_ids_are_case_sensitive() -> None:
    s = spec(case_ids=("c1", "C1"), critical_case_ids=frozenset({"C1"}), seeds=(0,))
    r = aggregate_results(s, [att("c1", 0), att("C1", 0, "model_fail")])
    check(CID, "c1 and C1 are two cases", r.denominator == 2 and r.passed == 1)
    check(CID, "only C1 is critical", r.critical_failures == 1 and r.independent_group_count == 2)
    r2 = aggregate_results(spec(case_ids=("c1",), seeds=(0,)), [att("C1", 0)])
    check(
        CID, "C1 is not c1", "unexpected_result" in r2.issues and r2.category_counts["not_run"] == 1
    )
    one = att("c1", 0)
    twin = AttemptResult(**{**one.__dict__, "attempt_id": one.attempt_id.upper()})
    r3 = aggregate_results(spec(case_ids=("c1",), seeds=(0, 1)), [one, twin, att("c1", 1)])
    check(
        CID, "attempt ids differing in case are two attempts", "duplicate_attempt" not in r3.issues
    )


def test_every_model_effect_reason_is_relabeled() -> None:
    for reason in (
        "tool_policy_violation",
        "tool_policy_denied",
        "loop_detected",
        "max_steps_exceeded",
        "unreported_tool_call",
        "reported_call_not_observed",
        "halted_after_policy_violation",
    ):
        for label in ("pass", "infra_error", "timeout", "cancelled", "not_run"):
            attempts = full()
            attempts[0] = att("c1", 0, label, termination_reason=reason)
            r = aggregate_results(spec(purpose="final_qualification"), attempts)
            check(
                CID,
                f"{label}+{reason} is a model_fail",
                "relabeled_model_effect" in r.issues
                and r.category_counts["model_fail"] == 1
                and not r.final_ready
                and r.passed == 3,
            )
    ok = full()
    ok[0] = att("c1", 0, "pass", termination_reason="completed")
    check(CID, "a pass that completed is untouched", aggregate_results(spec(), ok).complete)
    for bad in ("Loop_Detected", "loop_detected ", "made_up"):
        check(
            CID,
            f"unknown reason {bad!r} raises",
            raises(lambda b=bad: aggregate_results(spec(), [att("c1", 0, termination_reason=b)])),
        )


def test_every_producer_outcome_is_accepted() -> None:
    # every key of job_runner.OUTCOMES (not imported: it needs the API's dependencies)
    outcomes = (
        "completed error preflight_refused tool_policy_denied tool_policy_violation "
        "max_steps_exceeded unreported_tool_call reported_call_not_observed "
        "case_deadline_exceeded run_deadline_exceeded cancelled adapter_exception "
        "adapter_contract_violation halted_after_hung_case halted_after_policy_violation "
        "model_request_failed loop_detected"
    ).split()
    for reason in outcomes:
        r = aggregate_results(spec(), [att("c1", 0, "model_fail", termination_reason=reason)])
        check(CID, f"producer outcome {reason} is accepted", r.denominator == 4)


def test_result_is_frozen_and_deterministic() -> None:
    a = aggregate_results(spec(), full())
    b = aggregate_results(spec(), list(reversed(full())))
    check(
        CID,
        "order of attempts does not change the aggregate",
        (a.category_counts, a.total_cost, a.issues) == (b.category_counts, b.total_cost, b.issues),
    )
    try:
        a.status = "x"  # type: ignore[misc]
    except Exception:  # noqa: BLE001
        pass
    else:
        check(CID, "the result is frozen", False)


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 -- a crash is a failed test, reported by name
            FAILURES.append(f"FAIL [{CID}] {name} raised {type(exc).__name__}: {exc}")
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
