#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type"
# ruff: noqa: E501
"""FTF-0615 S3 -- the durable, queryable termination reason of every evaluated case.

Why a case ended (`termination_reason`, the runner's closed outcome set), whether tool loop
detection was active (`tool_loop_detection`), the real tool calls it made (`steps_used`) and how
many of them retried a call that had raised (`retries`) are stored with the case's result
(migration 0060), so FTF-0618 reads loop rate, retry rate and steps per task from one table.

* RUNNER: a real `run_development_suite` run (the FTF-0614-P2 harness) hands the recorder each
  case's termination, from the loop detector and the step limit.
* STORE: `record_evaluation_run` on the R004-P5 SQLite world -- stored columns, the engine-evidence
  view, the hashed result document (a run without terminations keeps its document), and every
  refusal of a malformed termination (`invalid_evaluation_run`, nothing written).
* SETS: the store's closed sets are the runner's outcomes, the migration's and the 06 contract's.

The database's own checks, row-level security and the migration are proven against PostgreSQL in
tests/integration/test_ftf_0615_s3_termination.py.

Run: uv run python3 tests/tasks/test_ftf_0615_s3.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import text  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.evaluation import evaluation_run_store as store  # noqa: E402

CID = "FTF-0615-S3"
FAILURES: list[str] = []
CHECKS = [0]


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # set by scripts/mutation_gate.py only while a mutant is under test, never for the
            # baseline: the first failed check already kills it. The failure is recorded first.
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


r5 = _load("ftf_r004_p5_task", ROOT / "tests" / "tasks" / "test_ftf_r004_p5.py")
t15 = _load("ftf_0615_task", ROOT / "tests" / "tasks" / "test_ftf_0615.py")
p2 = t15.p2
Term = store.CaseTermination


# ------------------------------------------------------------------------------------------ SETS


def part_sets() -> None:
    migration = _load(
        "m0060", ROOT / "apps" / "api" / "alembic" / "versions" / "0060_case_termination.py"
    )
    check(
        "SETS",
        "the stored reasons are exactly the runner's outcomes",
        sorted(store.TERMINATION_REASONS) == sorted(jr.OUTCOMES)
        and len(set(store.TERMINATION_REASONS)) == len(store.TERMINATION_REASONS),
    )
    check(
        "SETS",
        "the migration checks the same reasons and detections",
        migration._REASONS == store.TERMINATION_REASONS
        and migration._DETECTION == store.TOOL_LOOP_DETECTION
        and migration._COLUMNS == store.TERMINATION_COLUMNS,
    )
    check(
        "SETS",
        "the migration sits on 0059 as 0060",
        (migration.revision, migration.down_revision)
        == ("0060_case_termination", "0059_compute_cost_ledger"),
    )
    spec = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "06-interface.yaml").read_text(
            encoding="utf-8"
        )
    )
    props = spec["components"]["schemas"]["EvaluationCaseResult"]["properties"]
    check(
        "SETS",
        "the 06 contract's enums are the store's (and null)",
        props["termination_reason"]["enum"] == [*store.TERMINATION_REASONS, None]
        and props["tool_loop_detection"]["enum"] == [*store.TOOL_LOOP_DETECTION, None],
    )
    check(
        "SETS",
        "the detections are the loop detector's",
        store.TOOL_LOOP_DETECTION == ("active", "state_unobservable"),
    )


# ---------------------------------------------------------------------------------------- RUNNER


def _terminations(h: Any) -> dict[str, Any]:
    by_id = {case.case_id: case.case_key for case in h.cs.cases}
    record = h.sink[-1][0]
    return {by_id[str(case.case_id)]: case.termination for case in record.cases}


def part_runner() -> None:
    result, h = t15._run(t15._build(t15.Loops))
    got = _terminations(h) if h.sink else {}
    check(
        "RUNNER",
        f"the recorder gets each case's termination: a loop and two completed cases ({got})",
        got.get("c-01") == Term("loop_detected", "active", 3, 0)
        and got.get("c-02") == Term("completed", "active", 1, 0)
        and got.get("c-03") == Term("completed", "active", 1, 0),
    )
    retries = t15._build(t15.RetriesFailingTool)
    result, h = t15._run(
        retries, max_steps=5, allowed_tools=frozenset({"search_records", "get_record"})
    )
    got = _terminations(h) if h.sink else {}
    check(
        "RUNNER",
        f"a failing tool retried until the step limit: 5 steps, 3 of them retries ({got.get('c-01')})",
        got.get("c-01") == Term("max_steps_exceeded", "active", 5, 3),
    )
    result, h = t15._run(t15._build(t15.Loops, stateless=True), max_steps=3)
    got = _terminations(h) if h.sink else {}
    check(
        "RUNNER",
        f"a backend that cannot report its state is stored as such ({got.get('c-01')})",
        got.get("c-01") == Term("max_steps_exceeded", "state_unobservable", 3, 0),
    )
    result, h = t15._run(t15.Unobserved(), max_steps=2)
    got = _terminations(h) if h.sink else {}
    check(
        "RUNNER",
        f"an adapter whose calls cannot be observed: no real call counted, detection not active ({got.get('c-01')})",
        got.get("c-01") == Term("max_steps_exceeded", "state_unobservable", 0, 0),
    )
    limited = jr.LimitedRuntimeAdapter(
        jr.build_isolated_tool_backend_adapter(), p2.limits(max_steps=1)
    )
    check(
        "RUNNER",
        "a case the runner never saw has no termination",
        limited.case_termination("never-ran") is None,
    )


# ----------------------------------------------------------------------------------------- STORE

_TERMS = (
    Term("completed", "active", 1, 0),
    Term("completed", "state_unobservable", 2, 1),
    Term("loop_detected", "active", 3, 0),
    Term("error", "active", 1, 0),
    Term("adapter_exception", "active", 0, 0),
    Term("case_deadline_exceeded", "active", 4, 4),
)


def _with_terms(w: Any, terms: tuple[Any, ...] = _TERMS, **over: Any) -> Any:
    base = r5.run_input(w, **over)
    cases = tuple(
        store.CaseResultInput(case_id=c.case_id, category=c.category, termination=t)
        for c, t in zip(base.cases, terms, strict=True)
    )
    return store.EvaluationRunInput(**{**base.__dict__, "cases": cases})


def refuses(w: Any, label: str, code: str, fn: Any) -> None:
    before = w.counts()
    got = r5.code_of(fn)
    check("STORE", f"{label} ({got})", got == code and w.counts() == before)


def part_store() -> None:
    with r5.sqlite_world() as w:
        got = r5.record(w, _with_terms(w))
        rows = sorted(w.raw_cases(got.run.id), key=lambda r: str(r["case_id"]))
        stored = {
            r5._uuid_text(r["case_id"]): (
                r["termination_reason"],
                r["tool_loop_detection"],
                r["steps_used"],
                r["retries"],
            )
            for r in rows
        }
        expected = {
            str(c): (t.reason, t.tool_loop_detection, t.steps_used, t.retries)
            for c, t in zip(w.cases, _TERMS, strict=True)
        }
        check("STORE", f"each case row stores its termination ({stored})", stored == expected)
        view = store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, got.run.id)
        served = {
            c["case_id"]: (
                c.get("termination_reason", "absent"),
                c.get("tool_loop_detection", "absent"),
                c.get("steps_used", "absent"),
                c.get("retries", "absent"),
            )
            for c in view["cases"]
        }
        check("STORE", "the engine-evidence view serves it", served == expected)
        cases = w.session.execute(
            store.select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == got.run.id
            )
        ).scalars()
        document = store.result_document(got.run, list(cases))
        in_doc = {
            c["case_id"]: (
                c.get("termination_reason"),
                c.get("tool_loop_detection"),
                c.get("steps_used"),
                c.get("retries"),
            )
            for c in document["cases"]
        }
        check(
            "STORE",
            "the hashed result document covers it, and result_sha256 is that document's",
            in_doc == expected and got.run.result_sha256 == store.canonical_sha256(document),
        )
        w.session.execute(
            text(
                "UPDATE evaluation_case_results SET termination_reason = 'completed' "
                "WHERE evaluation_run_id = :i AND termination_reason = 'loop_detected'"
            ),
            {"i": got.run.id.hex},
        )
        w.session.expire_all()
        check(
            "STORE",
            "a stored loop relabelled afterwards no longer reads (evaluation_run_integrity_failed)",
            r5.code_of(
                lambda: store.get_evaluation_engine_evidence(
                    w.session, w.ctx, w.project, got.run.id
                )
            )
            == "evaluation_run_integrity_failed",
        )

    with r5.sqlite_world() as w:
        got = r5.record(w, r5.run_input(w))
        cases = list(
            w.session.execute(
                store.select(store.EvaluationCaseResult).where(
                    store.EvaluationCaseResult.evaluation_run_id == got.run.id
                )
            ).scalars()
        )
        document = store.result_document(got.run, cases)
        check(
            "STORE",
            "a run without terminations keeps its document: no termination key in it",
            all(not set(store.TERMINATION_COLUMNS) & set(case) for case in document["cases"]),
        )
        view = store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, got.run.id)
        check(
            "STORE",
            "... and its view serves the four fields as null",
            all(
                [c.get(k, "absent") for k in store.TERMINATION_COLUMNS] == [None] * 4
                for c in view["cases"]
            ),
        )

    for label, terms in (
        ("an unknown reason", (Term("looped", "active", 1, 0),)),
        ("a reason with a trailing space", (Term("completed ", "active", 1, 0),)),
        ("an upper-case reason", (Term("COMPLETED", "active", 1, 0),)),
        ("an unknown detection", (Term("completed", "unknown", 1, 0),)),
        ("a negative step count", (Term("completed", "active", -1, 0),)),
        ("a negative retry count", (Term("completed", "active", 1, -1),)),
        ("more retries than steps", (Term("completed", "active", 1, 2),)),
        ("a step count over the bound", (Term("completed", "active", 1_000_001, 0),)),
        ("a float step count", (Term("completed", "active", 1.0, 0),)),
        ("a bool retry count", (Term("completed", "active", 1, False),)),
        ("a string step count", (Term("completed", "active", "1", 0),)),
        ("a termination that is a dict", ({"reason": "completed"},)),
    ):
        with r5.sqlite_world() as w:
            full = (*terms, *_TERMS[1:])
            refuses(
                w,
                f"{label} -> invalid_evaluation_run, nothing written",
                "invalid_evaluation_run",
                lambda w=w, full=full: r5.record(w, _with_terms(w, full)),
            )
    for reason, category in (
        ("loop_detected", "cancelled"),
        ("loop_detected", "infra_error"),
        ("max_steps_exceeded", "cancelled"),
        ("max_steps_exceeded", "timeout"),
        ("max_steps_exceeded", "pass"),
    ):
        with r5.sqlite_world() as w:
            cats = (category, *r5.CATEGORIES_HAPPY[1:])
            terms = (Term(reason, "active", 2, 0), *_TERMS[1:])
            refuses(
                w,
                f"a runaway ({reason}) stored as {category} -> invalid_evaluation_run",
                "invalid_evaluation_run",
                lambda w=w, cats=cats, terms=terms: r5.record(
                    w, _with_terms(w, terms, categories=cats)
                ),
            )
    with r5.sqlite_world() as w:
        terms = (
            Term("completed", "active", 0, 0),
            Term("completed", "active", 1_000_000, 1_000_000),
            Term("max_steps_exceeded", "active", 5, 5),
            *_TERMS[3:],
        )
        cats = ("pass", "pass", "model_fail", *r5.CATEGORIES_HAPPY[3:])
        check(
            "STORE",
            "the bounds are inclusive: 0 steps, a million steps all retries, a runaway model_fail",
            r5.code_of(lambda: r5.record(w, _with_terms(w, terms, categories=cats))) is None,
        )


def main() -> None:
    part_sets()
    part_runner()
    part_store()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} case termination: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
