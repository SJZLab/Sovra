#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 F1 -- the status/reason pair enforced by the database and on read.

The store refused a case whose status does not admit its termination reason on write only. A
certifier showed the database accepting an owner UPDATE of a stored `model_fail` row to `pass` +
`tool_policy_violation`, and -- once `result_sha256` was rewritten from `result_document` -- the
engine-evidence view serving it. This proof:

* MIGRATION: 0063 freezes exactly the store's `_REASONS_BY_STATUS` (and 0060's reason set); its
  revision id fits `alembic_version.version_num` (varchar(32)) and follows 0062; its CHECK
  condition, evaluated by a real SQL engine (SQLite) over every status x reason (plus an unknown
  and a NULL status, and no termination), admits exactly the mapping's pairs;
* PREFLIGHT (FTF-0615-F1-B): the pre-upgrade query in docs/operations/upgrade_preflight.md lists
  exactly the rows 0063's CHECK refuses, run by SQLite over every status x reason in a table
  without the check, and its filter is the negation of the migration's own condition;
* READ: a self-consistent row (hash rewritten with it) holding a pair outside the table is refused
  `evaluation_run_integrity_failed` on read, never served (Law 17); a self-consistent rewrite to a
  pair the status admits, and a run without terminations, still read;
* RUNNER: the runner's outcome, detection and step-bound constants are compared by value (an
  equal string that is not the same object is still recognized);
* ORDER: a case whose model request failed AND whose next turn was refused at the step limit ends
  `max_steps_exceeded` (`model_fail`): the runaway verdict wins over the failed request, whether
  the adapter swallows the refusal or lets it out; the run is still blocked by the failed request
  (`model_request_failed`), never recorded as a pass.

No database or model is needed (SQLite and the FTF-0615 scripted transport); the PostgreSQL 16
proof is tests/integration/test_ftf_0615_s3_termination.py (its F1 part).

Run: uv run python3 tests/tasks/test_ftf_0615_f1.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, text  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.evaluation import evaluation_run_store as store  # noqa: E402

CID = "FTF-0615-F1"
FAILURES: list[str] = []
CHECKS = [0]
VERSIONS = ROOT / "apps" / "api" / "alembic" / "versions"
PREFLIGHT_DOC = ROOT / "docs" / "operations" / "upgrade_preflight.md"
PREFLIGHT_MARKER = "<!-- preflight: 0063_case_status_reason_pair -->"
# FTF-0615-F1B-A1: the block's first statement, checking the ROLE (so it holds on any connection,
# even from a client that sends each statement separately and so drops `SET row_security`)
ROLE_GUARD = """DO $$
BEGIN
  IF NOT COALESCE((SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user), false) THEN
    RAISE EXCEPTION 'upgrade preflight: run as a superuser or a BYPASSRLS role';
  END IF;
END
$$;"""


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


s4 = _load("ftf_0615_s4_task", ROOT / "tests" / "tasks" / "test_ftf_0615_s4.py")
s3, t15, p2, r5 = s4.s3, s4.t15, s4.p2, s4.r5
Term = store.CaseTermination
m63 = _load("m0063", VERSIONS / "0063_case_status_reason_pair.py")
m60 = _load("m0060", VERSIONS / "0060_case_termination.py")


def _fresh(value: str) -> str:
    """An equal string that is NOT the same object (never interned)."""
    out = "".join(list(value))
    assert out == value and out is not value  # noqa: S101 -- the premise of the check
    return out


# ------------------------------------------------------------------------------------- MIGRATION


def part_migration() -> None:
    check(
        "MIGRATION",
        f"0063's revision id fits varchar(32) and follows 0062 ({m63.revision!r} <- {m63.down_revision!r})",
        len(m63.revision) <= 32
        and m63.revision.startswith("0063_")
        and m63.down_revision == "0062_tool_call_parser",
    )
    frozen = {status: frozenset(reasons) for status, reasons in m63.REASONS_BY_STATUS.items()}
    check(
        "MIGRATION",
        "0063 freezes exactly the store's status -> reasons mapping",
        frozen == dict(store._REASONS_BY_STATUS),
    )
    check(
        "MIGRATION",
        "... over 0060's reason set and the store's, in full",
        tuple(m63._REASONS) == tuple(m60._REASONS) == tuple(store.TERMINATION_REASONS),
    )
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE evaluation_case_results (id INTEGER PRIMARY KEY, status VARCHAR(32), "
                f"termination_reason VARCHAR(32), CHECK ({m63.condition()}))"
            )
        )
    statuses = (*store.CATEGORIES, "unknown", None)
    admitted: set[tuple[Any, Any]] = set()
    for status in statuses:
        for reason in (*store.TERMINATION_REASONS, None):
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO evaluation_case_results (status, termination_reason) "
                            "VALUES (:s, :r)"
                        ),
                        {"s": status, "r": reason},
                    )
                admitted.add((status, reason))
            except Exception:  # noqa: BLE001,S112 -- a refused insert is the evidence
                continue
    expected = {(s, r) for s, reasons in store._REASONS_BY_STATUS.items() for r in reasons} | {
        (s, None) for s in statuses
    }
    check(
        "MIGRATION",
        f"the CHECK admits exactly the mapping's pairs and rows with no termination ({sorted(map(str, admitted ^ expected))[:6]})",
        admitted == expected,
    )
    for pair in (
        ("pass", "tool_policy_violation"),
        ("pass", "error"),
        ("model_fail", "completed"),
        ("timeout", "loop_detected"),
        ("cancelled", "max_steps_exceeded"),
        (None, "completed"),
        ("unknown", "completed"),
    ):
        check("MIGRATION", f"... so {pair} is refused", pair not in admitted)
    engine.dispose()

    # the operations alembic runs (the real ones are proven on PostgreSQL 16 by the integration
    # proof): upgrade creates exactly this check, downgrade drops exactly it, nothing else
    calls: list[tuple[Any, ...]] = []

    class Ops:
        def create_check_constraint(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("create", args, kwargs))

        def drop_constraint(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("drop", args, kwargs))

        def __getattr__(self, name: str) -> Any:
            def other(*args: Any, **kwargs: Any) -> None:
                calls.append((name, args, kwargs))

            return other

    saved = m63.op
    m63.op = Ops()
    try:
        m63.upgrade()
        up = list(calls)
        calls.clear()
        m63.downgrade()
        down = list(calls)
    finally:
        m63.op = saved
    check(
        "MIGRATION",
        f"upgrade creates exactly the status/reason check on evaluation_case_results ({up})",
        up
        == [
            (
                "create",
                (
                    "ck_evaluation_case_results_status_reason",
                    "evaluation_case_results",
                    m63.condition(),
                ),
                {},
            )
        ],
    )
    check(
        "MIGRATION",
        f"downgrade drops exactly that check, nothing else ({down})",
        down
        == [
            (
                "drop",
                ("ck_evaluation_case_results_status_reason", "evaluation_case_results"),
                {"type_": "check"},
            )
        ],
    )


# ------------------------------------------------------------------------------------- PREFLIGHT


def preflight_query(doc: str) -> str | None:
    """The 0063 query in the upgrade preflight runbook: the sql block right after its marker."""
    at = doc.find(PREFLIGHT_MARKER)
    if at < 0:
        return None
    rest = doc[at + len(PREFLIGHT_MARKER) :].lstrip("\n")
    if not rest.startswith("```sql\n"):
        return None
    body, fence, _ = rest[len("```sql\n") :].partition("\n```")
    return body if fence else None


def _normal(sql: str) -> str:
    return " ".join(sql.split()).replace("( ", "(").replace(" )", ")")


def preflight_problems(doc: str) -> list[str]:
    """FTF-0615-F1-B: the runbook's pre-upgrade query lists exactly the rows 0063's CHECK
    refuses. Run by a real SQL engine (SQLite) over every status x reason (plus an unknown and a
    NULL status, and no termination) in a table without the check; and its filter is the
    negation of the migration's own condition, text for text (whitespace aside)."""
    query = preflight_query(doc)
    if query is None:
        return ["the runbook has no sql block after the 0063 marker"]
    found: list[str] = []
    role_guard, _, query = query.partition("$$;\n")
    if f"{role_guard}$$;" != ROLE_GUARD:
        # without it a client that runs each statement on its own connection loses the session
        # guard below, and a non-bypass role lists nothing again (F1B-A1)
        found.append(
            "the block does not start with the role guard (a DO block raising unless superuser/BYPASSRLS)"
        )
    guard, _, query = query.partition("\n")
    if guard != "SET row_security = off;":
        # without it a role that cannot bypass forced row-level security lists nothing (a
        # false all-clear) instead of failing
        found.append(f"the block does not start with `SET row_security = off;` ({guard!r})")
    where = _normal(query).partition(" WHERE ")[2].partition(" ORDER BY ")[0]
    if where != f"NOT ({m63.condition()})":
        found.append("its filter is not NOT (<0063's condition>)")
    engine = create_engine("sqlite://")
    statuses = (*store.CATEGORIES, "unknown", None)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE evaluation_case_results (id INTEGER PRIMARY KEY, "
                "organization_id INTEGER, project_id INTEGER, evaluation_run_id INTEGER, "
                "case_id INTEGER, status VARCHAR(32), termination_reason VARCHAR(32))"
            )
        )
        for status in statuses:
            for reason in (*store.TERMINATION_REASONS, None):
                conn.execute(
                    text(
                        "INSERT INTO evaluation_case_results (organization_id, project_id, "
                        "evaluation_run_id, case_id, status, termination_reason) "
                        "VALUES (1, 1, 1, 1, :s, :r)"
                    ),
                    {"s": status, "r": reason},
                )
        try:
            listed: set[tuple[Any, Any]] | None = {
                (row.status, row.termination_reason) for row in conn.execute(text(query))
            }
        except Exception:  # noqa: BLE001 -- a query that does not run is the finding
            listed = None
    engine.dispose()
    if listed is None:
        return [*found, "the query does not run"]
    admitted = {(s, r) for s, reasons in store._REASONS_BY_STATUS.items() for r in reasons} | {
        (s, None) for s in statuses
    }
    refused = {(s, r) for s in statuses for r in (*store.TERMINATION_REASONS, None)} - admitted
    if listed != refused:
        found.append(
            f"it lists {len(listed)} pair(s), the check refuses {len(refused)} "
            f"({sorted(map(str, listed ^ refused))[:4]})"
        )
    return found


PREFLIGHT_FAULTS: list[tuple[str, str, str]] = [
    ("a pair dropped from the query", "OR (status = 'timeout'", "OR (status = 'timeoutx'"),
    ("the negation dropped", "WHERE NOT (", "WHERE ("),
    ("the COALESCE dropped (a NULL status missed)", "OR COALESCE(", "OR ("),
    (
        "a runaway admitted for tool_fail",
        "IN ('completed', 'error'",
        "IN ('loop_detected', 'completed', 'error'",
    ),
    ("the marker renamed", PREFLIGHT_MARKER, "<!-- preflight: 0063 -->"),
    ("the row-security guard dropped", "SET row_security = off;\n", ""),
    ("the role guard dropped", ROLE_GUARD + "\n", ""),
    (
        "the role guard admits a BYPASSRLS-less owner",
        "rolsuper OR rolbypassrls",
        "rolsuper OR true",
    ),
    ("the role guard only warns", "RAISE EXCEPTION 'upgrade", "RAISE NOTICE 'upgrade"),
]


def part_preflight() -> None:
    doc = PREFLIGHT_DOC.read_text(encoding="utf-8")
    found = preflight_problems(doc)
    check(
        "PREFLIGHT",
        f"the runbook's pre-upgrade query lists exactly the rows 0063's check refuses ({found})",
        not found,
    )
    for label, old, new in PREFLIGHT_FAULTS:
        count = doc.count(old)
        reported = preflight_problems(doc.replace(old, new, 1)) if count else []
        check(
            "PREFLIGHT",
            f"fault -> RED: {label} ({count} match; {reported[:1]})",
            count >= 1 and bool(reported),
        )


# ------------------------------------------------------------------------------------------ READ


def _rewrite(w: Any, run: Any, status: str, reason: str, where_reason: str) -> None:
    """The certifier's probe at owner level: change one stored case's status and reason, then
    rewrite `result_sha256` from `result_document`, so the row is self-consistent."""
    w.session.execute(
        text(
            "UPDATE evaluation_case_results SET status = :s, termination_reason = :r "
            "WHERE evaluation_run_id = :i AND termination_reason = :w"
        ),
        {"s": status, "r": reason, "i": run.id.hex, "w": where_reason},
    )
    w.session.expire_all()
    fresh = w.session.get(store.EvaluationRun, run.id)
    cases = list(
        w.session.execute(
            store.select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == run.id
            )
        ).scalars()
    )
    digest = store.canonical_sha256(store.result_document(fresh, cases))
    w.session.execute(
        text("UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i"),
        {"h": digest, "i": run.id.hex},
    )
    w.session.expire_all()


def _view(w: Any, run: Any) -> Any:
    return lambda: store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, run.id)


def _served(w: Any, run: Any) -> list[tuple[Any, Any]]:
    view = _view(w, run)()
    return sorted((c["status"], c.get("termination_reason")) for c in view["cases"])


def part_read() -> None:
    with r5.sqlite_world() as w:
        categories = [c.category for c in r5.run_input(w).cases]
    failed = categories.index("model_fail")
    terms = list(s3._TERMS)
    terms[failed] = Term("tool_policy_violation", "active", 1, "tool_dispatch", 0)
    with r5.sqlite_world() as w:
        got = r5.record(w, s3._with_terms(w, tuple(terms)))
        check(
            "READ",
            "the stored run reads before any change",
            r5.code_of(_view(w, got.run)) is None,
        )
        _rewrite(w, got.run, "pass", "tool_policy_violation", "tool_policy_violation")
        stored = w.session.execute(
            text(
                "SELECT status, termination_reason FROM evaluation_case_results "
                "WHERE evaluation_run_id = :i AND termination_reason = 'tool_policy_violation'"
            ),
            {"i": got.run.id.hex},
        ).all()
        check(
            "READ",
            f"the probe: a model_fail row now stores pass + tool_policy_violation ({stored})",
            [tuple(r) for r in stored] == [("pass", "tool_policy_violation")],
        )
        fresh = w.session.get(store.EvaluationRun, got.run.id)
        cases = list(
            w.session.execute(
                store.select(store.EvaluationCaseResult).where(
                    store.EvaluationCaseResult.evaluation_run_id == got.run.id
                )
            ).scalars()
        )
        check(
            "READ",
            "... and is self-consistent: its result_sha256 is its document's",
            fresh.result_sha256 == store.canonical_sha256(store.result_document(fresh, cases)),
        )
        check(
            "READ",
            "the engine-evidence view refuses it, typed (evaluation_run_integrity_failed), never serving it",
            r5.code_of(_view(w, got.run)) == "evaluation_run_integrity_failed",
        )

    for status, reason, label in (
        ("pass", "error", "a pass that did not complete"),
        ("timeout", "loop_detected", "a loop stored as a timeout"),
        ("model_fail", "completed", "a model_fail that completed"),
        ("unknown", "error", "a status outside the table"),
        ("pass", "COMPLETED", "an upper-case completed"),
        ("pass", " completed", "a completed with a leading space"),
        ("model_fail", "Error", "a re-cased error"),
    ):
        with r5.sqlite_world() as w:
            got = r5.record(w, s3._with_terms(w, tuple(terms)))
            _rewrite(w, got.run, status, reason, "tool_policy_violation")
            check(
                "READ",
                f"... and {label} ({status} + {reason}), its hash rewritten",
                r5.code_of(_view(w, got.run)) == "evaluation_run_integrity_failed",
            )

    with r5.sqlite_world() as w:
        got = r5.record(w, s3._with_terms(w, tuple(terms)))
        _rewrite(w, got.run, "model_fail", "error", "tool_policy_violation")
        served = r5.code_of(_view(w, got.run)) is None and ("model_fail", "error") in _served(
            w, got.run
        )
        check(
            "READ",
            "a self-consistent rewrite to a pair the status admits still reads (the check is the table, not any change)",
            served,
        )
    with r5.sqlite_world() as w:
        got = r5.record(w, r5.run_input(w))
        check(
            "READ",
            "a run recorded without terminations still reads (no reason, no pair to check)",
            r5.code_of(_view(w, got.run)) is None,
        )


# ---------------------------------------------------------------------------------------- RUNNER


def _limited(inner: Any = None) -> Any:
    return jr.LimitedRuntimeAdapter(
        inner or jr.build_isolated_tool_backend_adapter(), p2.limits(max_steps=2)
    )


def part_runner() -> None:
    limited = _limited()
    for outcome in ("loop_detected", "max_steps_exceeded"):
        trace = jr._CaseTrace("c-x", None, None, outcome=_fresh(outcome))
        limited._traces["c-x"] = trace
        check(
            "RUNNER",
            f"an equal, non-identical {outcome} outcome is still the runaway bound",
            limited.ended_by_runaway_bound("c-x") is True,
        )
    limited._traces["c-x"] = jr._CaseTrace("c-x", None, None, outcome="completed")
    check(
        "RUNNER",
        "... and completed is not",
        limited.ended_by_runaway_bound("c-x") is False,
    )

    # case_termination: an unobserved backend, its detection an equal non-identical string
    limited._backend_observation = _fresh(jr.TOOL_DETECTION_CALLS_UNOBSERVED)
    limited._traces["c-y"] = jr._CaseTrace(
        "c-y", None, None, outcome="completed", reported_tools=("search_records",)
    )
    got = limited.case_termination("c-y")
    check(
        "RUNNER",
        f"an equal, non-identical calls_unobserved detection stores the reported count ({got})",
        got == Term("completed", "calls_unobserved", 1, "reported_tool_call", None),
    )
    # the dispatch bound: an equal non-identical outcome and bound report the real calls
    limited._backend_observation = jr.TOOL_DETECTION_ACTIVE
    trace = jr._CaseTrace(
        "c-z",
        None,
        None,
        outcome=_fresh("max_steps_exceeded"),
        model_turns=1,
        dispatched=2,
        step_bound=_fresh("tool_dispatch"),
    )
    limited._traces["c-z"] = trace
    got = limited.case_termination("c-z")
    check(
        "RUNNER",
        f"an equal, non-identical dispatch bound reports the real calls, not the turns ({got})",
        got == Term("max_steps_exceeded", "active", 2, "tool_dispatch", 0),
    )
    # the detection of a backend whose state became unreadable during the case
    limited._backend_observation = _fresh(jr.TOOL_DETECTION_ACTIVE)
    trace = jr._CaseTrace("c-w", None, None, outcome="completed")
    trace.loops.unobservable = True
    check(
        "RUNNER",
        "an equal, non-identical active observation still turns state_unobservable",
        limited._detection(trace) == jr.TOOL_DETECTION_STATE_UNOBSERVABLE,
    )
    part_runner_exact()


_LOOSE = (" max_steps_exceeded", "MAX_STEPS_EXCEEDED", "Loop_Detected", "loop_detected\n")


def part_runner_exact() -> None:
    """By value, and exactly: no trimmed or re-cased form on either side of a comparison. The
    trace side gets a loose value that must NOT match; the constant side is set to a mixed-case
    value (restored afterwards) that must still match itself exactly."""
    limited = _limited()
    for outcome in _LOOSE:
        limited._traces["c-x"] = jr._CaseTrace("c-x", None, None, outcome=outcome)
        check(
            "EXACT",
            f"a loose outcome {outcome!r} is not a runaway bound",
            limited.ended_by_runaway_bound("c-x") is False,
        )
    saved = (
        jr._LOOP_VERDICT,
        jr._STEPS_VERDICT,
        jr.TOOL_DETECTION_ACTIVE,
        jr.TOOL_DETECTION_CALLS_UNOBSERVED,
        jr._BOUND_DISPATCH,
    )
    try:
        for name, value in (("_LOOP_VERDICT", " Loop "), ("_STEPS_VERDICT", " Steps ")):
            original = getattr(jr, name)
            setattr(jr, name, jr._Verdict(value, original.status, original.why))
            limited._traces["c-x"] = jr._CaseTrace("c-x", None, None, outcome=value)
            check(
                "EXACT",
                f"{name}'s own outcome, whatever its form ({value!r}), is matched exactly",
                limited.ended_by_runaway_bound("c-x") is True,
            )
            setattr(jr, name, original)

        # case_termination: a loose detection is not calls_unobserved; a mixed-case constant is
        limited._backend_observation = " CALLS_UNOBSERVED"
        limited._traces["c-y"] = jr._CaseTrace("c-y", None, None, outcome="completed", dispatched=1)
        got = limited.case_termination("c-y")
        check(
            "EXACT",
            f"a loose calls_unobserved detection is not the unobserved backend ({got})",
            got is not None and got.step_unit == "tool_dispatch",
        )
        jr.TOOL_DETECTION_CALLS_UNOBSERVED = " Unseen "
        limited._backend_observation = " Unseen "
        got = limited.case_termination("c-y")
        check(
            "EXACT",
            f"the calls_unobserved constant, whatever its form, is matched exactly ({got})",
            got is not None and got.step_unit == "reported_tool_call",
        )
        jr.TOOL_DETECTION_CALLS_UNOBSERVED = saved[3]

        # the dispatch bound: a loose outcome does not end by the dispatch bound
        limited._backend_observation = jr.TOOL_DETECTION_ACTIVE
        for outcome in (" max_steps_exceeded", "MAX_STEPS_EXCEEDED"):
            limited._traces["c-z"] = jr._CaseTrace(
                "c-z",
                None,
                None,
                outcome=outcome,
                model_turns=1,
                dispatched=2,
                step_bound="tool_dispatch",
            )
            got = limited.case_termination("c-z")
            check(
                "EXACT",
                f"a loose step-limit outcome {outcome!r} reports the turns, not the calls ({got})",
                got is not None and got.step_unit == "model_turn",
            )
        jr._STEPS_VERDICT = jr._Verdict(" Steps ", saved[1].status, saved[1].why)
        jr._BOUND_DISPATCH = " Dispatch "
        limited._traces["c-z"] = jr._CaseTrace(
            "c-z",
            None,
            None,
            outcome=" Steps ",
            model_turns=1,
            dispatched=2,
            step_bound=" Dispatch ",
        )
        got = limited.case_termination("c-z")
        check(
            "EXACT",
            f"the step-limit constant, whatever its form, is matched exactly ({got})",
            got is not None and got.step_unit == "tool_dispatch",
        )
        jr._STEPS_VERDICT, jr._BOUND_DISPATCH = saved[1], saved[4]

        # _detection: a loose active observation is not turned state_unobservable; a mixed-case
        # constant still is
        trace = jr._CaseTrace("c-w", None, None, outcome="completed")
        trace.loops.unobservable = True
        limited._backend_observation = " ACTIVE"
        check(
            "EXACT",
            "a loose active observation is never turned state_unobservable",
            limited._detection(trace) == " ACTIVE",
        )
        jr.TOOL_DETECTION_ACTIVE = " Active "
        limited._backend_observation = " Active "
        check(
            "EXACT",
            "the active constant, whatever its form, is matched exactly",
            limited._detection(trace) == jr.TOOL_DETECTION_STATE_UNOBSERVABLE,
        )
    finally:
        (
            jr._LOOP_VERDICT,
            jr._STEPS_VERDICT,
            jr.TOOL_DETECTION_ACTIVE,
            jr.TOOL_DETECTION_CALLS_UNOBSERVED,
            jr._BOUND_DISPATCH,
        ) = saved


# ----------------------------------------------------------------------------------------- ORDER


class FailsThenRunsAway(s4.Asks):
    """Every case asks for four model turns with max_steps 2: the first is sent and FAILS, the
    second is answered, the third and fourth are refused at the step limit. Failures are always
    swallowed; with `swallow` False the first step-limit refusal is let out of `invoke`."""

    def invoke(self, request: Any) -> Any:
        for _ in range(self.asks):
            try:
                self.hook.model_request(
                    {"messages": [{"role": "user", "content": request.case_id}]}
                )
                self.codes.append((request.case_id, None))
            except Exception as exc:  # noqa: BLE001 -- the code is the evidence
                code = getattr(exc, "code", type(exc).__name__)
                self.codes.append((request.case_id, code))
                if not self.swallow and code == s4.LIMIT:
                    raise
        return s4.support.IsolatedToolBackendAdapter.invoke(self, request)


def _failing_run(cls: Any) -> tuple[Any, Any, Any]:
    sent: list[int] = []

    def transport(_route: Any, _body: dict[str, object]) -> object:
        sent.append(1)
        if len(sent) % 2 == 1:  # the first request of every case
            raise OSError("gateway down")
        return dict(t15._ANSWER, id=f"chatcmpl-{len(sent)}")

    saved = t15._answers
    t15._answers = lambda *_a, **_k: (transport, sent)
    try:
        result, h, adapter, _ = t15._assistant_run(True, cls, max_steps=2)
    finally:
        t15._answers = saved
    return result, h, adapter


def part_order() -> None:
    for swallow in (True, False):
        how = "swallowed" if swallow else "let out of invoke"
        result, h, adapter = _failing_run(type("Order", (FailsThenRunsAway,), {"swallow": swallow}))
        codes = [code for case, code in adapter.codes if case == "c-01"]
        check(
            "ORDER",
            f"[{how}] the premise: one request failed and a later turn was refused at the step limit ({codes})",
            len(codes) >= 3
            and codes[0] not in (None, s4.LIMIT)
            and codes[1] is None
            and codes[2] == s4.LIMIT,
        )
        check(
            "ORDER",
            f"[{how}] the runaway verdict wins: every case ends max_steps_exceeded, never model_request_failed ({dict(result.case_outcomes)})",
            dict(result.case_outcomes)
            == dict.fromkeys(("c-01", "c-02", "c-03"), "max_steps_exceeded"),
        )
        check(
            "ORDER",
            f"[{how}] the run is still blocked by the failed request, never recorded ({result.status}, {result.code})",
            (result.status, result.code) == ("blocked", "model_request_failed")
            and len(result.model_request_failures) == 3
            and h.sink == [],
        )


def main() -> None:
    part_migration()
    part_preflight()
    part_read()
    part_runner()
    part_order()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} status/reason pair: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
