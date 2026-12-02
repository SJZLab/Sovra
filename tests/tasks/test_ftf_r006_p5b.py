#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload,override"
"""FTF-R006-P5b -- Section 78.4 poison/PII revalidation at export: the checks that need no server.

The real-stack proof (argilla-server 2.8.0, PostgreSQL 16 as `sovra_app`, SeaweedFS, OpenBao,
real uvicorn) is `tests/integration/test_argilla_review_export_routes.py` (Y10). This script pins,
over FTF-R006-P3's SQLite + real-socket fake Argilla world (`P3T.XEnv`):

  A  contract: `quality_not_clear` is a store code, a terminal verdict (never `pending`), 409 in
     the route map and in `x-review-export-error-status`
  B  pre-claim refusal: the source's current resolved quality report must pass
     `assert_clear_for_split`, and `assert_clear_for_training` for a training target; a missing
     report is not clear. A refusal writes nothing (no export row, approval, dataset, upload
     session or object) and calls Argilla never. The grant checks come first.
  C  in-run re-check: a report that turns blocking after the claim ends the export `failed` with
     `quality_not_clear` in the transaction that would write the version: no dataset, session,
     approval or stored object remains; a replay returns that failed row and calls nothing
  D  the happy path asks exactly the expected asserts, twice (pre-claim, in-run), per target
Run: python3 tests/tasks/test_ftf_r006_p5b.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_r006_p2 as P2T  # noqa: E402
import test_ftf_r006_p3 as P3T  # noqa: E402

import app.reviews.review_export_routes as xroutes  # noqa: E402
import app.reviews.review_export_store as xstore  # noqa: E402

CID = "FTF-R006-P5b"
FAILURES: list[str] = []
CHECKS = 0
CONTRACT = ROOT / "packages" / "contracts" / "openapi" / "05-interface.yaml"
CODE = "quality_not_clear"


def check(section: str, description: str, condition: bool) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {section}: {description}")


def test_a_contract() -> None:
    check("A", "quality_not_clear is a store code", CODE in xstore.CODES)
    check("A", "it is a terminal verdict", CODE in xstore._TERMINAL)
    check("A", "it is never an outage", CODE not in xstore._TRANSIENT)
    check("A", "the route answers it 409", xroutes.ERROR_STATUS.get(CODE) == 409)
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    check(
        "A",
        "the contract states it 409",
        contract["x-review-export-error-status"].get(CODE) == 409,
    )


def test_b_pre_claim() -> None:
    cases = [
        ("blocked for a split, training target", "training", ["split"], CODE),
        ("blocked for a split, validation target", "validation", ["split"], CODE),
        ("blocked for training, training target", "training", ["training"], CODE),
        ("no report, training target", "training", ["missing"], CODE),
        ("no report, validation target", "validation", ["missing"], CODE),
    ]
    with P3T.xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        for label, purpose, plan, code in cases:
            env.x_quality_plan = list(plan)
            before, calls = env.counts(), len(env.server.review_calls)
            got = P3T.xcode(
                lambda label=label, purpose=purpose: env.export(
                    queue, f"k-{label}", target_purpose=purpose
                )
            )
            check("B", f"{label}: {code} ({got})", got == code)
            check(
                "B",
                f"{label}: wrote nothing, called Argilla never",
                env.counts() == before and len(env.server.review_calls) == calls,
            )
            check("B", f"{label}: the report was read once", env.x_quality_plan == [])
        env.x_quality_plan = ["split"]
        env.allowed = {"training"}
        got = P3T.xcode(lambda: env.export(queue, "k-order", target_purpose="validation"))
        check(
            "B",
            f"an ungranted target is refused before the quality gate ({got})",
            got == "purpose_not_granted",
        )
        check("B", "and the report was never read", env.x_quality_plan == ["split"])
        env.allowed = {"training", "validation", "candidate_development"}
        env.x_quality_plan = []
        env.x_quality_calls.clear()
        env.x_quality_plan = ["training", "training"]
        got = P3T.xcode(lambda: env.export(queue, "k-validation", target_purpose="validation"))
        check(
            "B",
            f"a training-only block does not refuse a validation export ({got})",
            got is None and env.row("k-validation")["status"] == "completed",
        )
        check(
            "B",
            "a validation export asks only the split assert, pre-claim and in-run",
            env.x_quality_calls == ["load", "split", "load", "split"],
        )


def test_c_in_run() -> None:
    for label, plan in (
        ("blocked for a split", ["clear", "split"]),
        ("blocked for training", ["clear", "training"]),
        ("report withdrawn", ["clear", "missing"]),
    ):
        with P3T.xenv(records=2) as env:
            bob = env.reviewer("bob")
            queue = P3T.reviewed(env, {0: [(bob, "accept")]})
            env.x_quality_plan = list(plan)
            before = env.counts()
            got = P3T.xcode(lambda env=env, queue=queue: env.export(queue, "k-run"))
            check("C", f"{label} after the claim: {CODE} ({got})", got == CODE)
            row = env.row("k-run")
            check(
                "C",
                f"{label}: the export row is failed with that code and no dataset ({row})",
                row["status"] == "failed"
                and row["failure_code"] == CODE
                and row["dataset_id"] is None,
            )
            check(
                "C",
                f"{label}: only the failed row remains (no approval, dataset, session, object)",
                env.counts() == (before[0] + 1, before[1], before[2], before[3], before[4]),
            )
            check(
                "C",
                f"{label}: the in-run check ran after the bytes were written and read back",
                env.x_quality_calls[:2] == ["load", "split"]
                and env.x_quality_calls.count("load") == 2,
            )
            calls, counts = len(env.server.review_calls), env.counts()
            again = env.export(queue, "k-run")
            check(
                "C",
                f"{label}: a replay returns the failed row and calls nothing",
                again.status == "failed"
                and again.failure_code == CODE
                and len(env.server.review_calls) == calls
                and env.counts() == counts,
            )


def test_d_happy_path() -> None:
    with P3T.xenv(records=2) as env:
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        done = env.export(queue, "k-ok")
        check("D", f"a clear report exports ({done.status})", done.status == "completed")
        check(
            "D",
            "a training export asks split then training, pre-claim and in-run",
            env.x_quality_calls == ["load", "split", "training", "load", "split", "training"],
        )


def main() -> None:
    for fn in (test_a_contract, test_b_pre_claim, test_c_in_run, test_d_happy_path):
        fn()
    FAILURES.extend(P3T.FAILURES)
    FAILURES.extend(P2T.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s) of {CHECKS} checks")
        sys.exit(1)
    print(f"All {CID} task checks passed ({CHECKS} checks).")


if __name__ == "__main__":
    main()
