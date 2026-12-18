#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 F2-C -- a retry reports the run its lost acknowledgement already recorded.

After `evaluation_store_unavailable` at record time the run may be stored (the commit landed, its
acknowledgement was lost). A retry under the same bridge run id reports that run instead of
running the suite again, and only if it is the same run:

* STORE (`find_replayable_run`, on SQLite): no run -> None; the same run -> the verified row and
  its case rows; a different suite, a changed suite hash (the suite locked again), another
  purpose, another model version or a baseline instead, another adapter source fingerprint,
  another model route or connection -> `evaluation_run_conflict`; a caller that may not record
  -> `actor_not_permitted`; a malformed bridge run id -> `invalid_evaluation_run`; another
  organization's or project's run is not found (None); a tampered row ->
  `evaluation_run_integrity_failed`.
* RUNNER (`run_development_suite`, the FTF-0614-P2 harness): a replay returns `recorded`,
  `replayed`, the STORED run id, run status and case outcomes (never recomputed), and runs no
  case, writes no artifact, records nothing; a conflict or a database that is down is blocked,
  typed, and runs nothing; the lookup is asked only after every check a fresh run passes (a
  refused suite read or adapter identity never reaches it), with the request's own identity;
  no run recorded -> the run goes ahead as before.

No database or object store is needed; the PostgreSQL + SeaweedFS lost-acknowledgement proof is
tests/integration/test_ftf_0615_f2c_replay.py.

Run: uv run python3 tests/tasks/test_ftf_0615_f2c.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.evaluation.evaluation_suite_crud import EvaluationSuiteNotFoundError  # noqa: E402

CID = "FTF-0615-F2-C"
FAILURES: list[str] = []
CHECKS = [0]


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


r5 = _load("ftf_r004_p5_task", ROOT / "tests" / "tasks" / "test_ftf_r004_p5.py")
p2 = _load("ftf_0614_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0614_p2.py")
IDENTITY = {
    "source_fingerprint": "sha256:abc",
    "model_route": None,
    "model_route_connection_id": None,
    "run_settings_sha256": "settings-1",
}


def full_compat(**over: str | None) -> tuple[tuple[str, str | None], ...]:
    """A recorded run's compatibility tuple holding every replay identity key (as the runner
    records them: the attestation, the model evidence and the run settings' digest)."""
    values = {**dict(r5.compat()), **IDENTITY, **over}
    return tuple(sorted((k, v) for k, v in values.items() if v != "<absent>"))


def run_input(w: Any, **over: Any) -> Any:
    return r5.run_input(w, **{"compatibility_tuple": full_compat(), **over})


READER = store.EvaluationRunActor("user", "u-1", "viewer", "req-r")
NS = "tenant-a"  # the P2 harness request's tenant namespace


# ------------------------------------------------------------------------------------------ STORE


def _find(w: Any, ctx: Any = None, **over: Any) -> Any:
    values: dict[str, Any] = {
        "actor": r5.WRITER,
        "project_id": w.project,
        "bridge_run_id": "run-1",
        "suite_id": w.suite,
        "purpose": "development",
        "model_version_id": w.model_version,
        "baseline_catalog_entry_id": None,
        "identity": IDENTITY,
    }
    values.update(over)
    return store.find_replayable_run(w.session, ctx or w.ctx, **values)


def part_store() -> None:
    with r5.sqlite_world() as w:
        check("STORE", "no run recorded under the bridge run id -> None", _find(w) is None)
        got = r5.record(w, run_input(w))
        found = _find(w)
        check(
            "STORE",
            f"the same run -> its row and its case rows ({getattr(found, 'run', None) and found.run.id} == {got.run.id})",
            found is not None
            and found.run.id == got.run.id
            and found.run.status == got.run.status
            and len(found.cases) == len(w.cases),
        )
        other_suite = w.make_suite(w.project)
        for label, over in (
            ("another suite", {"suite_id": other_suite}),
            ("another purpose", {"purpose": "runtime_probe"}),
            ("another model version", {"model_version_id": w.other_project_version}),
            (
                "a baseline instead of the model version",
                {"model_version_id": None, "baseline_catalog_entry_id": w.catalog},
            ),
            (
                "another adapter source fingerprint",
                {"identity": {**IDENTITY, "source_fingerprint": "sha256:other"}},
            ),
            (
                "a model route the run did not use",
                {"identity": {**IDENTITY, "model_route": "eval-route"}},
            ),
            (
                "a route connection the run did not use",
                {"identity": {**IDENTITY, "model_route_connection_id": str(uuid.uuid4())}},
            ),
        ):
            check(
                "STORE",
                f"{label} -> evaluation_run_conflict ({r5.code_of(lambda over=over: _find(w, **over))})",
                r5.code_of(lambda over=over: _find(w, **over)) == "evaluation_run_conflict",
            )
        for label, over in (
            (
                "an identity without the run settings' digest",
                {"identity": {k: v for k, v in IDENTITY.items() if k != "run_settings_sha256"}},
            ),
            ("an identity with a key of its own", {"identity": {**IDENTITY, "extra": "x"}}),
            ("an identity naming nothing", {"identity": {}}),
            ("no identity at all (None)", {"identity": None}),
            ("the four keys as a list, not a mapping", {"identity": sorted(IDENTITY)}),
        ):
            check(
                "STORE",
                f"F2C-A: {label} -> invalid_evaluation_run, before any read ({r5.code_of(lambda over=over: _find(w, **over))})",
                r5.code_of(lambda over=over: _find(w, **over)) == "invalid_evaluation_run",
            )
        check(
            "STORE",
            f"a caller that may not record -> actor_not_permitted ({r5.code_of(lambda: _find(w, actor=READER))})",
            r5.code_of(lambda: _find(w, actor=READER)) == "actor_not_permitted",
        )
        for bad in ("", "a b", "x" * 129):
            check(
                "STORE",
                f"a malformed bridge run id {bad[:8]!r} -> invalid_evaluation_run",
                r5.code_of(lambda bad=bad: _find(w, bridge_run_id=bad)) == "invalid_evaluation_run",
            )
        check(
            "STORE",
            "another organization's caller finds nothing (None, never the run)",
            r5.code_of(lambda: _find(w, ctx=w.ctx2)) is None and _find(w, ctx=w.ctx2) is None,
        )
        check(
            "STORE",
            "under another project nothing is found",
            _find(w, project_id=w.other_project) is None,
        )
        check("STORE", "the same run is still found after all of that", _find(w) is not None)
        # the suite locked again at another hash: the stored run is no longer this suite's
        w.session.execute(
            text("UPDATE evaluation_suite_sample_plans SET suite_sha256 = :h WHERE suite_id = :s"),
            {"h": "b" * 64, "s": w.suite.hex},
        )
        check(
            "STORE",
            f"the suite locked again at another hash -> evaluation_run_conflict ({r5.code_of(lambda: _find(w))})",
            r5.code_of(lambda: _find(w)) == "evaluation_run_conflict",
        )
    with r5.sqlite_world() as w:
        got = r5.record(w, run_input(w))
        w.session.execute(
            text("UPDATE evaluation_runs SET status = 'blocked' WHERE id = :i"),
            {"i": got.run.id.hex},
        )
        w.session.expire_all()
        check(
            "STORE",
            f"a tampered row -> evaluation_run_integrity_failed, never replayed ({r5.code_of(lambda: _find(w))})",
            r5.code_of(lambda: _find(w)) == "evaluation_run_integrity_failed",
        )


def _self_consistent(w: Any, run_id: uuid.UUID, column: str, value: str) -> None:
    """Owner-level change of one stored run column, with result_sha256 rewritten from
    result_document so the row still verifies: only the replay comparison can refuse it."""
    w.session.execute(
        text(f"UPDATE evaluation_runs SET {column} = :v WHERE id = :i"),
        {"v": value, "i": run_id.hex},
    )
    w.session.expire_all()
    run = w.session.get(store.EvaluationRun, run_id)
    cases = list(
        w.session.execute(
            store.select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == run_id
            )
        ).scalars()
    )
    w.session.execute(
        text("UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i"),
        {"h": store.canonical_sha256(store.result_document(run, cases)), "i": run_id.hex},
    )
    w.session.expire_all()


def part_store_missing() -> None:
    """FTF-0615-F2C-A: a stored run that lacks a replay identity key is never this run, even
    where the retry's value for it is None (a missing key is not a stored None)."""
    for key in sorted(store.REPLAY_IDENTITY_KEYS):
        with r5.sqlite_world() as w:
            r5.record(w, run_input(w, compatibility_tuple=full_compat(**{key: "<absent>"})))
            wanted = {**IDENTITY, key: None}
            got = r5.code_of(lambda wanted=wanted: _find(w, identity=wanted))
            check(
                "MISSING",
                f"a stored run without {key}, the retry asking {key}=None -> evaluation_run_conflict ({got})",
                got == "evaluation_run_conflict",
            )
    with r5.sqlite_world() as w:
        r5.record(w, run_input(w, compatibility_tuple=full_compat(model_route=None)))
        check(
            "MISSING",
            "...while a stored None asked as None is the same run (replayed)",
            _find(w) is not None,
        )
    # a stored value asked as None (a model-less retry of a routed run, say) is never the same run
    for key in sorted(store.REPLAY_IDENTITY_KEYS):
        with r5.sqlite_world() as w:
            r5.record(w, run_input(w, compatibility_tuple=full_compat(**{key: "stored-value"})))
            asked = {**IDENTITY, key: None}
            got = r5.code_of(lambda asked=asked: _find(w, identity=asked))
            check(
                "MISSING",
                f"a stored run with {key}='stored-value', the retry asking {key}=None -> evaluation_run_conflict ({got})",
                got == "evaluation_run_conflict",
            )
    with r5.sqlite_world() as w:
        bad = {**IDENTITY, "extra": "x"}
        check(
            "MISSING",
            "a malformed identity is refused before any read: invalid_evaluation_run even with no run recorded",
            r5.code_of(lambda: _find(w, identity=bad)) == "invalid_evaluation_run",
        )
    with r5.sqlite_world() as w:
        r5.record(w, run_input(w, compatibility_tuple=tuple(sorted(IDENTITY.items()))))
        check(
            "MISSING",
            "a stored tuple holding exactly the four identity keys and nothing else is the same run (replayed)",
            _find(w) is not None,
        )
    check(
        "MISSING",
        "the replay identity is exactly the four keys the runner asks with",
        store.REPLAY_IDENTITY_KEYS
        == {"source_fingerprint", "model_route", "model_route_connection_id", jr.RUN_LIMITS_KEY},
    )


def part_store_exact() -> None:
    """Every comparison is exact (round 1 of the pre-review: the baseline target, and values in
    another case or with spaces)."""
    with r5.sqlite_world() as w:
        baseline_a, baseline_b = w.catalog, w.make_catalog(r5.ORG1)
        r5.record(w, run_input(w, model_version_id=None, baseline_catalog_entry_id=baseline_a))
        on_a = {"model_version_id": None, "baseline_catalog_entry_id": baseline_a}
        check(
            "EXACT",
            "a run against baseline A is replayed for baseline A",
            _find(w, **on_a) is not None,
        )
        check(
            "EXACT",
            "... and a retry for baseline B under the same bridge run id is evaluation_run_conflict",
            r5.code_of(
                lambda: _find(w, model_version_id=None, baseline_catalog_entry_id=baseline_b)
            )
            == "evaluation_run_conflict",
        )
        for label, over in (
            (
                "a model version instead of the baseline",
                {"model_version_id": w.model_version, "baseline_catalog_entry_id": None},
            ),
            (
                "both targets",
                {"model_version_id": w.model_version, "baseline_catalog_entry_id": baseline_a},
            ),
        ):
            check(
                "EXACT",
                f"... and {label} is evaluation_run_conflict",
                r5.code_of(lambda over=over: _find(w, **over)) == "evaluation_run_conflict",
            )
    with r5.sqlite_world() as w:
        got = r5.record(w, run_input(w))
        for role in ("Evaluator", " evaluator", "EVALUATOR"):
            actor = store.EvaluationRunActor("worker", "evaluation-worker", role, "req-x")
            check(
                "EXACT",
                f"a writer role in another form ({role!r}) is actor_not_permitted",
                r5.code_of(lambda actor=actor: _find(w, actor=actor)) == "actor_not_permitted",
            )
        for purpose in (" development", "Development", "development "):
            check(
                "EXACT",
                f"the purpose in another form ({purpose!r}) is evaluation_run_conflict",
                r5.code_of(lambda purpose=purpose: _find(w, purpose=purpose))
                == "evaluation_run_conflict",
            )
        check("EXACT", "the untouched run is still replayed", _find(w) is not None)
        _self_consistent(w, got.run.id, "purpose", "Development")
        check(
            "EXACT",
            f"a stored purpose in another form, its hash rewritten, is evaluation_run_conflict ({r5.code_of(lambda: _find(w))})",
            r5.code_of(lambda: _find(w)) == "evaluation_run_conflict",
        )
    with r5.sqlite_world() as w:
        got = r5.record(w, run_input(w))
        _self_consistent(w, got.run.id, "suite_sha256", " " + r5.SUITE_SHA)
        check(
            "EXACT",
            f"a stored suite hash with a leading space, its hash rewritten, is evaluation_run_conflict ({r5.code_of(lambda: _find(w))})",
            r5.code_of(lambda: _find(w)) == "evaluation_run_conflict",
        )


# ----------------------------------------------------------------------------------------- RUNNER


class Counting(p2.build_isolated_tool_backend_adapter().__class__):
    invoked = 0

    def invoke(self, request: Any) -> Any:
        Counting.invoked += 1
        return super().invoke(request)


def _adapter() -> Any:
    Counting.invoked = 0
    return Counting(tool_environment=p2.build_isolated_tool_backend_adapter().tool_environment)


def _stored(h: Any, status: str) -> Any:
    run_id = uuid.uuid4()
    cases = tuple(
        SimpleNamespace(case_id=uuid.UUID(c.case_id), termination_reason=reason, status=cat)
        for c, (reason, cat) in zip(
            h.cs.cases,
            (("loop_detected", "model_fail"), (None, "pass"), ("completed", "pass")),
            strict=False,
        )
    )
    return store.ReplayableRun(run=SimpleNamespace(id=run_id, status=status), cases=cases)


def part_runner() -> None:
    h = p2.Harness()
    h.replay = _stored(h, "blocked")
    result = h.run(adapter=_adapter())
    keys = [c.case_key for c in h.cs.cases]
    check(
        "RUNNER",
        f"a replay: recorded, replayed, the STORED run id and status (blocked, never a recomputed completed) ({result.status}, {result.replayed}, {result.run_status})",
        result.status == "recorded"
        and result.code is None
        and result.replayed is True
        and result.evaluation_run_id == h.replay.run.id
        and result.run_status == "blocked",
    )
    check(
        "RUNNER",
        f"... with each case's STORED outcome: its termination reason, or its status where none ({dict(result.case_outcomes)})",
        dict(result.case_outcomes)
        == {keys[0]: "loop_detected", keys[1]: "pass", keys[2]: "completed"},
    )
    check(
        "RUNNER",
        f"... and nothing ran, was written or was recorded ({Counting.invoked} invoked, {len(h.s3.objects)} objects, {h.events})",
        Counting.invoked == 0 and h.s3.objects == {} and h.sink == [] and "record" not in h.events,
    )
    check(
        "RUNNER",
        "the document says replayed (what the worker prints)",
        result.document()["replayed"] is True
        and result.document()["evaluation_run_id"] == str(h.replay.run.id),
    )

    for label, error, code in (
        (
            "a conflict",
            store.EvaluationRunError("evaluation_run_conflict"),
            "evaluation_run_conflict",
        ),
        (
            "a tampered stored run",
            store.EvaluationRunError("evaluation_run_integrity_failed"),
            "evaluation_run_integrity_failed",
        ),
        (
            "a caller that may not record",
            store.EvaluationRunError("actor_not_permitted"),
            "actor_not_permitted",
        ),
        (
            "the database down",
            OperationalError("SELECT", {}, Exception("refused")),
            jr.CODE_STORE_UNAVAILABLE,
        ),
    ):
        h = p2.Harness()

        def raising(*_a: Any, error: BaseException = error, **_k: Any) -> Any:
            raise error

        h.replay = raising
        try:
            result = h.run(adapter=_adapter())
        except Exception as exc:  # noqa: BLE001 -- an escaped exception fails the check by name
            result = SimpleNamespace(
                status=f"raised {type(exc).__name__}", code=None, replayed=None
            )
        check(
            "RUNNER",
            f"{label} at the lookup -> blocked {code}, nothing runs ({result.status}, {result.code}, {Counting.invoked} invoked)",
            (result.status, result.code) == ("blocked", code)
            and Counting.invoked == 0
            and h.sink == [],
        )

    # FTF-0615-F2C-B: a stored run whose cases are not exactly the loaded suite's is not this run
    for label, reshape in (
        ("a suite case the stored run lacks", lambda cases: cases[:-1]),
        (
            "a stored case the suite does not hold",
            lambda cases: (
                *cases,
                SimpleNamespace(case_id=uuid.uuid4(), termination_reason=None, status="pass"),
            ),
        ),
        (
            "a stored case replaced by an unknown one",
            lambda cases: (
                *cases[:-1],
                SimpleNamespace(case_id=uuid.uuid4(), termination_reason=None, status="pass"),
            ),
        ),
        ("a stored case twice", lambda cases: (*cases, cases[0])),
    ):
        h = p2.Harness()
        stored = _stored(h, "completed")
        h.replay = store.ReplayableRun(run=stored.run, cases=tuple(reshape(stored.cases)))
        result = h.run(adapter=_adapter())
        check(
            "CASES",
            f"F2C-B: {label} -> blocked evaluation_run_conflict, nothing runs or is reported as a replay ({result.status}, {result.code}, {result.replayed}, {Counting.invoked} invoked)",
            (result.status, result.code) == ("blocked", "evaluation_run_conflict")
            and not result.replayed
            and Counting.invoked == 0
            and h.sink == [],
        )
    h = p2.Harness()
    stored = _stored(h, "completed")
    h.replay = store.ReplayableRun(run=stored.run, cases=tuple(reversed(stored.cases)))
    result = h.run(adapter=_adapter())
    check(
        "CASES",
        f"...while the suite's own cases, stored in another order, are replayed ({result.status}, {result.replayed}, {len(stored.cases)} of {len(h.cs.cases)})",
        len(stored.cases) == len(h.cs.cases)
        and result.status == "recorded"
        and result.replayed is True,
    )

    # the lookup is asked only after every check a fresh run passes
    for label, harness, kwargs in (
        (
            "a suite that cannot be read",
            p2.Harness(load_error=EvaluationSuiteNotFoundError()),
            {},
        ),
        (
            "an adapter whose identity differs",
            p2.Harness(),
            {"req": p2.request(expected_source_fingerprint="sha256:other")},
        ),
    ):
        asked: list[int] = []
        harness.replay = lambda *_a, asked=asked, **_k: asked.append(1)
        try:
            result = harness.run(kwargs.get("req"), adapter=_adapter())
        except Exception as exc:  # noqa: BLE001
            result = SimpleNamespace(status=f"raised {type(exc).__name__}", code=None)
        check(
            "RUNNER",
            f"{label}: refused before the replay lookup is asked ({result.status}, {result.code}, asked {len(asked)})",
            result.status == "blocked" and asked == [],
        )

    # no run recorded under the bridge run id: the run goes ahead as before
    h = p2.Harness()
    result = h.run(adapter=_adapter())
    check(
        "RUNNER",
        f"no run recorded yet -> the suite runs and is recorded, not a replay ({result.status}, {result.replayed}, {Counting.invoked} invoked)",
        result.status == "recorded"
        and result.replayed is False
        and Counting.invoked == 3
        and len(h.sink) == 1,
    )

    # the lookup asks with the request's own identity
    calls: list[dict[str, Any]] = []
    saved_find = jr.find_replayable_run

    def capture(session: Any, context: Any, **kwargs: Any) -> Any:
        calls.append({"context": context, **kwargs})
        return None

    route = gr.GatewayRoute(
        alias="eval-route",
        scheme="https",
        host="gateway.example",
        port=443,
        address="203.0.113.7",
        base_path="",
        connection_id=uuid.uuid4(),
        credential="x",
    )
    req = p2.request(model_route="eval-route", gateway_connection_id=route.connection_id)

    @contextlib.contextmanager
    def opener() -> Any:
        yield SimpleNamespace()

    jr.find_replayable_run = capture
    try:
        got = jr._find_replay(req, opener, "ctx", route)
        jr._find_replay(p2.request(), opener, "ctx", None)
    finally:
        jr.find_replayable_run = saved_find
    first = calls[0] if calls else {}
    check(
        "RUNNER",
        f"the lookup carries the request's project, bridge run id, suite, target, actor and identity ({ {k: v for k, v in first.items() if k != 'actor'} })",
        got is None
        and first.get("context") == "ctx"
        and first.get("actor") == req.actor
        and first.get("project_id") == req.project_id
        and first.get("bridge_run_id") == req.bridge_run_id
        and first.get("suite_id") == req.suite_id
        and first.get("purpose") == "development"
        and first.get("model_version_id") == req.model_version_id
        and first.get("baseline_catalog_entry_id") == req.baseline_catalog_entry_id
        and first.get("identity")
        == {
            "source_fingerprint": req.expected_source_fingerprint,
            "model_route": "eval-route",
            "model_route_connection_id": str(route.connection_id),
            jr.RUN_LIMITS_KEY: jr._limits_text(req.limits, req.tenant_namespace),
        },
    )
    check(
        "RUNNER",
        "... and a model-less run asks with no route",
        len(calls) == 2
        and calls[1]["identity"]
        == {
            "source_fingerprint": p2.request().expected_source_fingerprint,
            "model_route": None,
            "model_route_connection_id": None,
            jr.RUN_LIMITS_KEY: jr._limits_text(p2.request().limits, p2.request().tenant_namespace),
        },
    )


def part_limits() -> None:
    """The limits a run ran under are part of its identity: stored with it, asked for on retry."""
    base = p2.limits(max_steps=6)
    check(
        "LIMITS",
        "the same limits give the same identity; each limit that differs gives another",
        jr._limits_text(base, NS) == jr._limits_text(p2.limits(max_steps=6), NS)
        and len(
            {
                jr._limits_text(x, NS)
                for x in (
                    base,
                    p2.limits(max_steps=7),
                    p2.limits(max_steps=6, case_seconds=6.0),
                    p2.limits(max_steps=6, run_seconds=61.0),
                    p2.limits(
                        max_steps=6, allowed_tools=frozenset({"search_records", "get_record"})
                    ),
                )
            }
        )
        == 5,
    )
    check(
        "LIMITS",
        "the tenant namespace is part of it: the same limits in another namespace differ",
        jr._limits_text(base, NS) != jr._limits_text(base, "tenant-b")
        and jr._limits_text(base, NS) != jr._limits_text(base, NS + " "),
    )
    check(
        "LIMITS",
        "the identity is a bounded sha256, whatever the number of allowed tools",
        len(
            jr._limits_text(p2.limits(allowed_tools=frozenset(f"tool_{n}" for n in range(500))), NS)
        )
        == 64,
    )
    h = p2.Harness()
    h.run(p2.request(limits=base))
    stored = dict(h.sink[-1][0].compatibility_tuple) if h.sink else {}
    check(
        "LIMITS",
        f"a recorded run stores its limits' identity ({stored.get(jr.RUN_LIMITS_KEY)})",
        stored.get(jr.RUN_LIMITS_KEY) == jr._limits_text(base, NS),
    )
    ident = {**IDENTITY, jr.RUN_LIMITS_KEY: jr._limits_text(base, NS)}
    with r5.sqlite_world() as w:
        r5.record(w, run_input(w, compatibility_tuple=full_compat(run_settings_sha256="<absent>")))
        check(
            "LIMITS",
            "a run recorded without a limits identity (before F2-C) is never replayed: conflict",
            r5.code_of(lambda: _find(w, identity=ident)) == "evaluation_run_conflict",
        )
    with r5.sqlite_world() as w:
        compat = full_compat(run_settings_sha256=jr._limits_text(base, NS))
        r5.record(w, run_input(w, compatibility_tuple=compat))
        check("LIMITS", "the same limits -> replayed", _find(w, identity=ident) is not None)
        other = {**IDENTITY, jr.RUN_LIMITS_KEY: jr._limits_text(p2.limits(max_steps=7), NS)}
        check(
            "LIMITS",
            "other limits under the same bridge run id -> evaluation_run_conflict",
            r5.code_of(lambda: _find(w, identity=other)) == "evaluation_run_conflict",
        )


def main() -> None:
    part_store()
    part_store_missing()
    part_store_exact()
    part_runner()
    part_limits()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} replay of a recorded run: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
