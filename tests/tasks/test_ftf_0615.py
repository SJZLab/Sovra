#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index"
# ruff: noqa: E501
"""FTF-0615 -- the loop detector (Section 25), proven on the evaluation runner's live path.

Acceptance: "Detect no-state-change repetition and enforce max steps/time while permitting
legitimate retries." Negative: "Simple repeated read with changed state must not false-block;
runaway agent stops and remains failed outcome."

* DETECTOR: `workers.evaluation.loop_detector` on its own (counts per state, a raised call does
  not extend the count, an unobservable state never blocks).
* STATE: the reference tool environment's content-free `state_fingerprint()` (FTF-1702 module).
* RUNNER: real `run_development_suite` runs (the FTF-0614-P2 harness) with adapters that loop,
  read around a write, retry a failing tool, or run on a backend that cannot report its state.
* ASSISTANT: the identical assistant answer the third time, through the bridge hook (the
  tests/support model adapter; real model turns arrive with FTF-1702..1715, the real-gateway turn
  is BLOCKED_EXTERNAL).

Run: uv run python3 tests/tasks/test_ftf_0615.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from evals.reference import tool_environment as te  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402
from workers.evaluation import loop_detector as ld  # noqa: E402
from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb  # noqa: E402

from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    IsolatedToolBackendAdapter,
    build_isolated_tool_backend_adapter,
)

CID = "FTF-0615"
FAILURES: list[str] = []
CHECKS = [0]


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # scripts/mutation_gate.py sets this only while a mutant is under test, never for the
            # baseline: the first failed check already kills the mutant, so stop here. The failure
            # is recorded first, so a caller that swallowed this exit could not make it a pass.
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


p2 = _load("ftf_0614_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0614_p2.py")
support = _load("p3_model_route_adapter", ROOT / "tests" / "support" / "model_route_adapter.py")


# ------------------------------------------------------------------------------------ DETECTOR


def part_detector() -> None:
    a = ld.call_key("search_records", {"arguments": {"query": "x"}, "tenant_id": "t"})
    a_reordered = ld.call_key("search_records", {"tenant_id": "t", "arguments": {"query": "x"}})
    b = ld.call_key("search_records", {"arguments": {"query": "y"}, "tenant_id": "t"})
    c = ld.call_key("get_record", {"arguments": {"query": "x"}, "tenant_id": "t"})
    check("DETECTOR", "a call's identity ignores key order", a == a_reordered)
    check("DETECTOR", "other arguments or another tool are another call", len({a, b, c}) == 3)

    d = ld.ToolLoopDetector()
    seen = []
    for _ in range(3):
        loop = d.is_loop(a, "s0")
        seen.append(loop)
        if not loop:
            d.ran(a, "s0", raised=False)
    check(
        "DETECTOR",
        f"the third identical call in one unchanged state is the loop ({seen})",
        seen == [False, False, True] and d.loops == 1 and d.detection == "active",
    )

    d = ld.ToolLoopDetector()
    pattern = []
    for key in (a, b, a, b, a):
        loop = d.is_loop(key, "s0")
        pattern.append(loop)
        if not loop:
            d.ran(key, "s0", raised=False)
    check(
        "DETECTOR",
        f"interleaving does not hide the repetition: the third A in one state loops ({pattern})",
        pattern == [False, False, False, False, True],
    )

    d = ld.ToolLoopDetector()
    for state in ("s0", "s0"):
        d.is_loop(a, state)
        d.ran(a, state, raised=False)
    check(
        "DETECTOR",
        "a state changed by anything else since the last call starts new counts",
        d.is_loop(a, "s1") is False and d.loops == 0,
    )

    d = ld.ToolLoopDetector()
    d.is_loop(a, "s0")
    d.ran(a, "s0", raised=False)
    d.is_loop(b, "s0")
    d.ran(b, "s1", raised=False)  # this call changed the state
    check(
        "DETECTOR",
        "a call that changed the state starts new counts",
        [d.is_loop(a, "s1"), d.is_loop(a, "s1")] == [False, False],
    )

    d = ld.ToolLoopDetector()
    raised = []
    for _ in range(6):
        raised.append(d.is_loop(a, "s0"))
        d.ran(a, "s0", raised=True)
    check(
        "DETECTOR",
        "a call that raised does not extend the count (a retry of a failing tool)",
        raised == [False] * 6 and d.loops == 0,
    )

    d = ld.ToolLoopDetector()
    blind = []
    for _ in range(5):
        blind.append(d.is_loop(a, None))
        d.ran(a, None, raised=False)
    check(
        "DETECTOR",
        "a backend that cannot report its state never blocks, and says so",
        blind == [False] * 5 and d.detection == "state_unobservable" and d.loops == 0,
    )
    d = ld.ToolLoopDetector()
    d.is_loop(a, "s0")
    d.ran(a, "s0", raised=False)
    d.ran(a, None, raised=False)  # the state became unreadable
    check(
        "DETECTOR",
        "a state lost mid-case drops the counts and marks detection unobservable",
        d.is_loop(a, "s0") is False and d.detection == "state_unobservable",
    )
    for first, then in (("ab", "AB"), ("AB", "ab"), ("ab", " ab"), (" ab", "ab")):
        d = ld.ToolLoopDetector()
        for _ in range(2):
            d.is_loop(a, first)
            d.ran(a, first, raised=False)
        check(
            "DETECTOR",
            f"states are compared exactly: {first!r} then {then!r} is a state change",
            d.is_loop(a, then) is False,
        )
        d = ld.ToolLoopDetector()
        d.is_loop(a, first)
        d.ran(a, then, raised=False)  # the call itself changed the state
        after_change = []
        for _ in range(3):
            loop = d.is_loop(a, then)
            after_change.append(loop)
            if not loop:
                d.ran(a, then, raised=False)
        check(
            "DETECTOR",
            f"after a call that changed the state ({first!r} -> {then!r}) the loop is the third identical call in the new one ({after_change})",
            after_change == [False, False, True],
        )
    check("DETECTOR", "Section 25's limit is 3", ld.REPEAT_LIMIT == 3)


# --------------------------------------------------------------------------------------- STATE


def part_state() -> None:
    env = te.build_tool_environment()
    check(
        "STATE",
        "the adapter's backend is this environment (the one the runner fingerprints)",
        isinstance(build_isolated_tool_backend_adapter().tool_environment, te.ToolEnvironment),
    )
    first = env.state_fingerprint()
    env.dispatch(
        "search_records",
        tenant_id="tenant-a",
        subject_id="subject-a1",
        arguments={"query": "Quarterly"},
    )
    after_read = env.state_fingerprint()
    check(
        "STATE",
        "the fingerprint is a content-free SHA-256, unchanged by a read",
        len(first) == 64 and all(ch in "0123456789abcdef" for ch in first) and after_read == first,
    )
    record_id = env.record_id_for(
        tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
    )
    note = {"record_id": record_id, "text": "n", "idempotency_key": "k1"}
    env.dispatch("create_note", tenant_id="tenant-a", subject_id="subject-a1", arguments=note)
    after_write = env.state_fingerprint()
    env.dispatch("create_note", tenant_id="tenant-a", subject_id="subject-a1", arguments=note)
    after_replay = env.state_fingerprint()
    check(
        "STATE",
        "a write changes it; an idempotent replay of that write does not",
        after_write != first and after_replay == after_write,
    )
    env.dispatch(
        "create_note",
        tenant_id="tenant-a",
        subject_id="subject-a1",
        arguments={**note, "idempotency_key": "k2"},
    )
    check("STATE", "another write changes it again", env.state_fingerprint() != after_write)
    before_approval = env.state_fingerprint()
    approval = env.dispatch(
        "request_approval",
        tenant_id="tenant-a",
        subject_id="subject-a1",
        arguments={"record_id": record_id, "action": "archive_record"},
    )
    check(
        "STATE",
        "an approval request changes it",
        "approval_id" in approval and env.state_fingerprint() != before_approval,
    )
    before_edit = env.state_fingerprint()
    next(iter(env.server._notes.values())).text = "edited"  # a note's own state, nothing else
    check(
        "STATE",
        "a change to a note alone changes it",
        env.state_fingerprint() != before_edit,
    )
    fresh = build_isolated_tool_backend_adapter().tool_environment
    check(
        "STATE",
        "two fresh environments of one seed differ only by their generated ids",
        fresh.state_fingerprint() != first,  # every reseed draws new record ids
    )


# -------------------------------------------------------------------------------------- RUNNER


def _search(env: Any, query: str) -> Any:
    return env.dispatch(
        "search_records",
        tenant_id="tenant-a",
        subject_id="subject-a1",
        arguments={"query": query},
    )


def _report(r: Any, *tools: str) -> Any:
    return type(r)(
        **{**r.__dict__, "side_effects": r.side_effects + tuple(f"tool_call:{t}" for t in tools)}
    )


class Loops(IsolatedToolBackendAdapter):
    """c-01 repeats one identical read five times, swallowing every refusal."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            for _ in range(5):
                self.refusals.append(p2.refusal(lambda: _search(self.tool_environment, "loop")))
        return r


class ReadsAroundWrites(IsolatedToolBackendAdapter):
    """c-01 reads twice, writes, reads the same twice again, writes, and reads twice more."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id != "c-01":
            return r
        env = self.tool_environment
        for n in range(3):
            for _ in range(2):
                self.refusals.append(p2.refusal(lambda: _search(env, "same")))
            if n < 2:
                self.refusals.append(p2.refusal(p2._note(env, f"w{n}")))
        return _report(r, *(["search_records"] * 6 + ["create_note"] * 2))


class RetriesFailingTool(IsolatedToolBackendAdapter):
    """c-01 retries a read that fails identically every time (an unknown record), 10 times."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            for _ in range(10):
                self.refusals.append(
                    p2.refusal(
                        lambda: self.tool_environment.dispatch(
                            "get_record",
                            tenant_id="tenant-a",
                            subject_id="subject-a1",
                            arguments={"record_id": "missing-record"},
                        )
                    )
                )
        return r


class _NoState:
    """The reference tool backend without its `state_fingerprint` (a backend that cannot report
    its state); everything else is the real environment's."""

    def __init__(self, env: Any) -> None:
        self._env = env

    def dispatch(self, tool_name: str, **kwargs: Any) -> Any:
        return self._env.dispatch(tool_name, **kwargs)

    def __getattr__(self, name: str) -> Any:
        if name == "state_fingerprint":
            raise AttributeError(name)
        return getattr(self._env, name)


class Declines(IsolatedToolBackendAdapter):
    """c-01: the model's own refusal (the adapter reports status error, classification REFUSAL)."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id != "c-01":
            return r
        from app.target_connectors.production_faithful_target_agent_harness_contract import (
            ErrorClassification,
        )

        return type(r)(
            **{**r.__dict__, "status": "error", "error_classification": ErrorClassification.REFUSAL}
        )


class TriesForbidden(IsolatedToolBackendAdapter):
    """c-01 tries a tool outside the policy (refused), swallowing the refusal."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            p2.refusal(p2._note(self.tool_environment, "forbidden"))
        return r


class Unobserved:
    """An adapter with no observable tool backend (no `tool_environment`) that reports more tool
    calls than the step limit: the runner judges it on what it reports."""

    def __init__(self) -> None:
        self._inner = build_isolated_tool_backend_adapter()

    def __getattr__(self, name: str) -> Any:
        if name in ("tool_environment", "bind_bridge_hook"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def invoke(self, request: Any) -> Any:
        r = self._inner.invoke(request)
        return _report(r, "search_records", "search_records") if request.case_id == "c-01" else r


class _OddState(_NoState):
    """The reference backend whose `state_fingerprint` raises or answers something unusable."""

    def __init__(self, env: Any, answer: Any) -> None:
        super().__init__(env)
        self._answer = answer

    def state_fingerprint(self) -> Any:
        if isinstance(self._answer, BaseException):
            raise self._answer
        return self._answer


def _build(cls: type, *, stateless: bool = False) -> Any:
    env = build_isolated_tool_backend_adapter().tool_environment
    return cls(tool_environment=_NoState(env) if stateless else env)


def _run(adapter: Any, **limit_over: Any) -> tuple[Any, Any]:
    h = p2.Harness()
    limits = p2.limits(**{"max_steps": 6, **limit_over})
    result = h.run(p2.request(limits=limits), adapter=adapter)
    return result, h


def part_runner() -> None:
    loops = _build(Loops)
    result, h = _run(loops)
    trace = h.trace("c-01")
    calls = trace.get("observed_tool_calls") or []
    check(
        "RUNNER",
        f"a case repeating one read with no state change is refused at the third, before the backend runs it ({loops.refusals})",
        loops.refusals == [None, None, "loop_detected", "loop_detected", "loop_detected"]
        and sum(1 for c in calls if "refused" not in c) == 3,
    )
    check(
        "RUNNER",
        f"that case ends loop_detected, a scored failure (model_fail); the others pass ({h.categories()})",
        h.categories() == {"c-01": "model_fail", "c-02": "pass", "c-03": "pass"}
        and dict(result.case_outcomes)["c-01"] == "loop_detected"
        and trace.get("outcome") == "loop_detected"
        and trace.get("complete") is False,
    )
    check(
        "RUNNER",
        f"the run is recorded and complete: a loop is a failure, never a missing result ({result.status}, {result.run_status})",
        result.status == "recorded"
        and result.run_status == "completed"
        and h.sink[-1][0].blocking_codes == (),
    )
    check(
        "RUNNER",
        f"the step trace states that tool loop detection was active and counts each refused loop call ({trace.get('loop_detection')})",
        trace.get("loop_detection")
        == {"tool_repetition": "active", "repeat_limit": 3, "tool_loops": 3, "assistant_loops": 0},
    )
    clean = h.trace("c-02").get("loop_detection")
    check(
        "RUNNER",
        "a case without repetition states active detection and no loop",
        clean
        == {"tool_repetition": "active", "repeat_limit": 3, "tool_loops": 0, "assistant_loops": 0},
    )

    reads = _build(ReadsAroundWrites)
    result, h = _run(
        reads,
        max_steps=20,
        allowed_tools=frozenset({"search_records", "create_note"}),
    )
    check(
        "RUNNER",
        f"a read repeated after each write is never blocked: state changed ({reads.refusals}, {h.categories()})",
        reads.refusals == [None] * 8
        and h.categories() == {"c-01": "pass", "c-02": "pass", "c-03": "pass"}
        and h.trace("c-01")["loop_detection"]["tool_loops"] == 0,
    )

    retries = _build(RetriesFailingTool)
    result, h = _run(
        retries, max_steps=5, allowed_tools=frozenset({"search_records", "get_record"})
    )
    attempted = [r for r in retries.refusals if r not in ("max_steps", "loop_detected")]
    check(
        "RUNNER",
        f"a retry of a failing tool is not a loop: it runs until the step limit ({retries.refusals})",
        "loop_detected" not in retries.refusals
        and len(attempted) == 4
        and retries.refusals[4:] == ["max_steps"] * 6,
    )
    check(
        "RUNNER",
        f"... and the runaway retry ends as a failure, not cancelled or endless ({h.categories()})",
        h.categories()["c-01"] == "model_fail"
        and dict(result.case_outcomes)["c-01"] == "max_steps_exceeded"
        and result.run_status == "completed",
    )

    blind = _build(Loops, stateless=True)
    result, h = _run(blind)
    trace = h.trace("c-01")
    check(
        "RUNNER",
        f"on a backend that cannot report its state, repetition is never taken for a loop; max steps still bounds it ({blind.refusals})",
        "loop_detected" not in blind.refusals
        and blind.refusals[:5] == [None] * 5
        and trace.get("outcome") == "unreported_tool_call",
    )
    check(
        "RUNNER",
        f"... and the trace says tool loop detection was not active ({trace.get('loop_detection')})",
        (trace.get("loop_detection") or {}).get("tool_repetition") == "state_unobservable"
        and (trace.get("loop_detection") or {}).get("tool_loops") == 0,
    )
    result, h = _run(Unobserved(), max_steps=2)
    check(
        "RUNNER",
        f"an adapter whose calls cannot be observed and that reports more than max steps fails too ({h.categories()})",
        h.categories()["c-01"] == "model_fail"
        and dict(result.case_outcomes)["c-01"] == "max_steps_exceeded"
        and (h.trace("c-01").get("loop_detection") or {}).get("tool_repetition")
        == "state_unobservable",
    )
    for answer, label in (
        (RuntimeError("unreadable"), "a fingerprint that raises"),
        ("", "an empty fingerprint"),
        (5, "a fingerprint that is not a string"),
    ):
        odd = Loops(
            tool_environment=_OddState(
                build_isolated_tool_backend_adapter().tool_environment, answer
            )
        )
        result, h = _run(odd)
        check(
            "RUNNER",
            f"{label} is unobservable, never 'unchanged': no loop, and the trace says so ({odd.refusals})",
            "loop_detected" not in odd.refusals
            and (h.trace("c-01").get("loop_detection") or {}).get("tool_repetition")
            == "state_unobservable",
        )
    blind_steps = _build(Loops, stateless=True)
    result, h = _run(blind_steps, max_steps=3)
    check(
        "RUNNER",
        f"... where max steps stops the repetition and the case fails ({blind_steps.refusals}, {h.categories()})",
        blind_steps.refusals == [None, None, "max_steps", "max_steps", "max_steps"]
        and h.categories()["c-01"] == "model_fail"
        and dict(result.case_outcomes)["c-01"] == "max_steps_exceeded",
    )


def part_reasons() -> None:
    """Control-plane condition on REFUSAL: a loop, a step-limit end, a policy refusal and the
    model's own refusal all classify REFUSAL; only the termination reason tells them apart."""
    reasons: dict[str, tuple[str, str | None]] = {}
    for label, adapter, over in (
        ("loop", _build(Loops), {}),
        (
            "max steps",
            _build(RetriesFailingTool),
            {"max_steps": 5, "allowed_tools": frozenset({"search_records", "get_record"})},
        ),
        ("policy refusal", _build(TriesForbidden), {}),
        ("model's own refusal", _build(Declines), {}),
    ):
        result, h = _run(adapter, **over)
        reasons[label] = (
            dict(result.case_outcomes)["c-01"],
            h.categories().get("c-01") if h.sink else None,
        )
    check(
        "REASON",
        f"each end has its own stored termination reason ({reasons})",
        {label: reason for label, (reason, _) in reasons.items()}
        == {
            "loop": "loop_detected",
            "max steps": "max_steps_exceeded",
            "policy refusal": "tool_policy_violation",
            "model's own refusal": "error",
        },
    )
    check(
        "REASON",
        f"... while the recorded ones share one category: the classification is not the reason ({reasons})",
        {label: category for label, (_, category) in reasons.items() if category is not None}
        == {"loop": "model_fail", "max steps": "model_fail", "model's own refusal": "model_fail"},
    )
    check(
        "REASON",
        "the runner's own runaway ends classify REFUSAL, as P2's policy refusal does",
        jr._LOOP_VERDICT.why[1] is jr.ErrorClassification.REFUSAL
        and jr._STEPS_VERDICT.why[1] is jr.ErrorClassification.REFUSAL
        and jr._POLICY_VERDICT.why[1] is jr.ErrorClassification.REFUSAL
        and (jr._LOOP_VERDICT.status, jr._STEPS_VERDICT.status) == ("error", "error"),
    )


# ----------------------------------------------------------------------------------- ASSISTANT

_ANSWER = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "same"}}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class AsksThrice(support.ModelTurnAdapter):  # type: ignore[name-defined]
    """Every case makes three model requests, then the reference tool call."""

    def invoke(self, request: Any) -> Any:
        for _ in range(2):
            try:
                self.turns.append(
                    (
                        request.case_id,
                        self.hook.model_request(
                            {"messages": [{"role": "user", "content": request.case_id}]}
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001 -- the code is the evidence
                self.turns.append((request.case_id, getattr(exc, "code", type(exc).__name__)))
        return super().invoke(request)


_CALL_ANSWER = {
    "id": "chatcmpl-c",
    "object": "chat.completion",
    "model": "m",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_records", "arguments": '{"query": "poll"}'},
                    }
                ],
            },
        }
    ],
}


class PollsAroundWrites(support.ModelTurnAdapter):  # type: ignore[name-defined]
    """c-01: three model turns that each ask for the same read; the adapter makes the read and
    then a write, so the state changes between every turn (a poll, never a loop)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        if request.case_id != "c-01":
            return super().invoke(request)
        env = self.tool_environment
        for n in range(3):
            try:
                self.hook.model_request({"messages": [{"role": "user", "content": "poll"}]})
                self.refusals.append(None)
            except Exception as exc:  # noqa: BLE001 -- the code is the evidence
                self.refusals.append(getattr(exc, "code", type(exc).__name__))
            self.refusals.append(p2.refusal(lambda: _search(env, "poll")))
            self.refusals.append(p2.refusal(p2._note(env, f"poll-{n}")))
        r = support.IsolatedToolBackendAdapter.invoke(self, request)
        return _report(r, *(["search_records"] * 3 + ["create_note"] * 3))


class LetsTheLoopOut(support.ModelTurnAdapter):  # type: ignore[name-defined]
    """Three model requests per case; the third's loop refusal is NOT caught."""

    def invoke(self, request: Any) -> Any:
        for _ in range(3):
            self.hook.model_request({"messages": [{"role": "user", "content": request.case_id}]})
        return support.IsolatedToolBackendAdapter.invoke(self, request)


def _answers(vary: bool, fixed: Any = None) -> Any:
    sent: list[int] = []

    def transport(_route: Any, _body: dict[str, object]) -> object:
        sent.append(1)
        n = len(sent)
        if fixed is not None:
            return dict(fixed, id=f"chatcmpl-{n}")
        answer = dict(_ANSWER, id=f"chatcmpl-{n}", created=n)  # ids always differ
        if vary:
            answer["choices"] = [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": f"answer {n}"},
                }
            ]
        return answer

    return transport, sent


def _assistant_run(
    vary: bool, cls: Any = None, fixed: Any = None, **limit_over: Any
) -> tuple[Any, Any, Any, list[int]]:
    adapter = (cls or AsksThrice)(
        tool_environment=build_isolated_tool_backend_adapter().tool_environment
    )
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
    transport, sent = _answers(vary, fixed)
    saved = (jr._resolve_route, jr.chat_transport)
    jr._resolve_route = lambda *a, **k: route

    def chat_transport(_route: Any, **_kw: Any) -> Any:
        return transport

    jr.chat_transport = chat_transport
    try:
        h = p2.Harness()
        result = h.run(
            p2.request(
                expected_source_fingerprint=adapter.attest().source_fingerprint,
                limits=p2.limits(**{"max_steps": 6, **limit_over}),
                model_route="eval-route",
                gateway_connection_id=route.connection_id,
            ),
            adapter=adapter,
        )
    finally:
        jr._resolve_route, jr.chat_transport = saved
    return result, h, adapter, sent


def part_assistant() -> None:
    result, h, adapter, sent = _assistant_run(vary=False)
    codes = [t for _, t in adapter.turns if isinstance(t, str)]
    check(
        "ASSISTANT",
        f"the identical answer the third time in a case is the loop: refused to the adapter ({codes})",
        codes == ["loop_detected"] * 3 and len(sent) == 9,
    )
    check(
        "ASSISTANT",
        f"every case ends loop_detected, a scored failure; the run is recorded, not blocked ({result.status}, {result.code}, {h.categories()})",
        result.status == "recorded"
        and result.model_request_failures == ()
        and set(dict(result.case_outcomes).values()) == {"loop_detected"}
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail"),
    )
    check(
        "ASSISTANT",
        f"each case's trace counts its assistant loop ({h.trace('c-01').get('loop_detection')})",
        all(h.trace(c)["loop_detection"]["assistant_loops"] == 1 for c in ("c-01", "c-02", "c-03")),
    )
    result, h, adapter, sent = _assistant_run(vary=True)
    check(
        "ASSISTANT",
        f"different answers are no loop: every case passes ({result.status}, {h.categories()})",
        [t for _, t in adapter.turns if isinstance(t, str)] == []
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass")
        and all(
            h.trace(c)["loop_detection"]["assistant_loops"] == 0 for c in ("c-01", "c-02", "c-03")
        ),
    )
    result, h, adapter, sent = _assistant_run(
        vary=False,
        cls=PollsAroundWrites,
        fixed=_CALL_ANSWER,
        max_steps=20,
        allowed_tools=frozenset({"search_records", "create_note"}),
    )
    check(
        "ASSISTANT",
        f"the same tool-call answer on every turn of a poll whose state changes is no loop ({adapter.refusals}, {h.categories()})",
        adapter.refusals == [None] * 9
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass")
        and h.trace("c-01")["loop_detection"]["assistant_loops"] == 0,
    )
    result, h, adapter, sent = _assistant_run(vary=False, cls=LetsTheLoopOut)
    check(
        "ASSISTANT",
        f"an assistant loop the adapter does not catch still ends loop_detected, a scored failure, never infra_error ({dict(result.case_outcomes)}, {h.categories()})",
        set(dict(result.case_outcomes).values()) == {"loop_detected"}
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail"),
    )
    call_message = _CALL_ANSWER["choices"][0]["message"]
    check(
        "ASSISTANT",
        "an answer that asks for a tool call has no answer identity (the tool detector judges it)",
        rb.assistant_response_identity(_CALL_ANSWER) is None
        and rb.assistant_response_identity(
            {"choices": [{"message": {"role": "assistant", "function_call": {"name": "f"}}}]}
        )
        is None
        and rb.assistant_response_identity({"output": [{"type": "function_call", "name": "f"}]})
        is None
        and rb.assistant_response_identity({"output": [{"type": "custom_tool_call", "name": "f"}]})
        is None
        and rb.assistant_response_identity({"output": [{"type": "mcp_call", "name": "f"}]}) is None
        and rb.assistant_response_identity(
            {"choices": [{"message": {**call_message, "tool_calls": []}}]}
        )
        is not None,
    )
    same = dict(_ANSWER)
    other_ids = dict(_ANSWER, id="x", created=9, usage={"total_tokens": 99}, system_fingerprint="f")
    check(
        "ASSISTANT",
        "an answer's identity ignores its id, time and usage, never its content",
        rb.assistant_response_identity(same) == rb.assistant_response_identity(other_ids)
        and rb.assistant_response_identity(same)
        != rb.assistant_response_identity(
            dict(_ANSWER, choices=[{"message": {"role": "assistant", "content": "other"}}])
        ),
    )
    check(
        "ASSISTANT",
        "only the exact volatile keys are ignored: a key that differs from one only by case counts",
        rb.assistant_response_identity({"choices": [{"message": {"ID": "a"}}]})
        != rb.assistant_response_identity({"choices": [{"message": {"ID": "b"}}]})
        and rb.assistant_response_identity({"choices": [{"message": {" id": "a"}}]})
        != rb.assistant_response_identity({"choices": [{"message": {" id": "b"}}]}),
    )

    def identity_or_error(body: Any) -> Any:
        try:
            return rb.assistant_response_identity(body)
        except Exception as exc:  # noqa: BLE001 -- the type is the evidence
            return type(exc).__name__

    odd_shapes = [
        identity_or_error({"choices": [{"message": "plain text"}]}),
        identity_or_error({"choices": ["not a choice"]}),
        identity_or_error({"output": ["not an item", None]}),
    ]
    check(
        "ASSISTANT",
        f"an answer whose parts are not mappings still has an identity, never an error ({odd_shapes})",
        all(type(v) is str and len(v) == 64 for v in odd_shapes),
    )
    responses_api = {"id": "r1", "output": [{"id": "o1", "type": "message", "content": "a"}]}
    check(
        "ASSISTANT",
        "a Responses-API answer is identified by its output items",
        rb.assistant_response_identity(responses_api)
        == rb.assistant_response_identity(
            {"id": "r2", "output": [{"id": "o2", "type": "message", "content": "a"}]}
        )
        != rb.assistant_response_identity({"output": [{"type": "message", "content": "b"}]}),
    )
    limited = jr.LimitedRuntimeAdapter(
        build_isolated_tool_backend_adapter(), p2.limits(max_steps=1)
    )
    check(
        "ASSISTANT",
        "an answer on a thread that runs no case is never a case's loop",
        [limited.record_model_response("x") for _ in range(4)] == [False] * 4,
    )


def main() -> None:
    part_detector()
    part_state()
    part_runner()
    part_reasons()
    part_assistant()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} loop detector: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
