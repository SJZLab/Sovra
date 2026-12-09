#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 S4 -- max steps over model turns.

A step is one iteration of the runtime loop (Section 25). A case that makes a model request is
charged one step per model turn: the bridge hook asks the runner before every model request, on
the thread that makes it, and turn `max_steps + 1` is refused before it is screened or sent. The
case ends `max_steps_exceeded` (error / refusal -> `model_fail`, Section 69.2) and the refused turn
is not a failed model request (the run is still recorded). The bound on real tool calls stays for
a model-driven case (one turn may ask for any number of calls): it has two bounds, both at
`max_steps`, and whichever it hits first ends it. Its stored termination reports the counter that
ended it -- `tool_dispatch` and its real calls when the call bound did, `model_turn` and its turns
in every other case -- never a mix.

* HOOK: `BridgeHook.model_request` asks `on_model_turn` first; a refusal reaches no screen, no
  transport and no failure count.
* RUNNER: real `run_development_suite` runs (the FTF-0614-P2 harness, the FTF-0615 model answers):
  the limit and its boundary, a refusal the adapter swallows and one it lets out, each case's
  own budget, the call bound on a model-driven case (failing retries bounded by max steps), the
  unit stored for each ending, a backend whose calls the runner cannot see (the turn bound only),
  a request on a thread that runs no case, the step trace.
  A model request no case's worker makes while a case is live -- or, once the cases have begun,
  on any thread but the one driving the bridge (a gap between cases, after the last one) -- is
  refused before it is sent and the run is refused (`unattributed_model_turn`); a runaway that also overran the bridge's own
  deadline stays `model_fail` (the runner's verdict wins) and the run records.
* STORE: `record_evaluation_run` accepts what the runner now writes (more retries than turns; a
  turn count where no call is seen) and still refuses a turn row with no count.
  Each status admits a closed set of reasons (the FTF-0615 S3 certification's advisory A3): a
  `pass` stored with any reason but `completed` is refused (`invalid_evaluation_run`).

No model, gateway or database is needed: the model answers are the FTF-0615 proof's scripted
transport behind the real hook; real model turns arrive with FTF-1702..1715.

Run: uv run python3 tests/tasks/test_ftf_0615_s4.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.evaluation import job_runner as jr  # noqa: E402
from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb  # noqa: E402
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (  # noqa: E402
    ScreeningPolicy,
)

from app.evaluation import evaluation_run_store as store  # noqa: E402

CID = "FTF-0615-S4"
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


s3 = _load("ftf_0615_s3_task", ROOT / "tests" / "tasks" / "test_ftf_0615_s3.py")
t15, p2, r5 = s3.t15, s3.p2, s3.r5
support = t15.support
Term = store.CaseTermination
LIMIT = rb.CODE_MAX_STEPS_EXCEEDED
_BODY = {"messages": [{"role": "user", "content": "turn"}]}


# ------------------------------------------------------------------------------------------ HOOK


def _hook(charge: Any, sent: list[int], failures: list[str]) -> Any:
    def transport(_route: Any, _body: dict[str, object]) -> object:
        sent.append(1)
        return dict(t15._ANSWER, id=f"chatcmpl-{len(sent)}")

    return rb.BridgeHook(
        policy=ScreeningPolicy("standard", "standard", None, frozenset({"search_records"})),
        approved_settings={},
        route=rb.AdmittedRoute(host="gateway.example", port=443, address="203.0.113.7"),
        transport=transport,
        on_model_failure=failures.append,
        on_model_turn=charge,
    )


def _code(call: Any) -> str | None:
    try:
        call()
    except Exception as exc:  # noqa: BLE001 -- the code is the evidence
        return getattr(exc, "code", type(exc).__name__)
    return None


def part_hook() -> None:
    asked: list[int] = []
    sent: list[int] = []
    failures: list[str] = []

    def refuse() -> bool:
        asked.append(len(sent))
        return False

    hook = _hook(refuse, sent, failures)
    got = _code(lambda: hook.model_request(_BODY))
    check(
        "HOOK",
        f"a turn the runner refuses is refused with the step-limit code ({got})",
        got == LIMIT == "max_steps_exceeded",
    )
    check(
        "HOOK",
        f"... before it is screened or sent, and it is no failed model request (asked {asked}, sent {sent}, screened {hook.requests_screened}, failures {failures}, {hook.model_request_counts()})",
        asked == [0]
        and sent == []
        and hook.requests_screened == 0
        and failures == []
        and hook.model_failures() == ()
        and hook.model_request_counts() == {"succeeded": 0, "failed": 0, "refused": 0},
    )
    asked.clear()

    def allow() -> bool:
        asked.append(len(sent))
        return True

    hook = _hook(allow, sent, failures)
    hook.model_request(_BODY)
    hook.model_request(_BODY)
    check(
        "HOOK",
        f"every request asks once, before it is sent (asked {asked}, sent {len(sent)})",
        asked == [0, 1] and len(sent) == 2 and hook.model_request_counts()["succeeded"] == 2,
    )
    hook = _hook(None, sent, failures)
    hook.model_request(_BODY)
    check("HOOK", "a hook with no runner bound charges nothing and still answers", len(sent) == 3)
    # the runner may name why it refuses; any answer but True refuses (fail closed)
    got = {
        repr(answer): _code(
            lambda answer=answer: _hook(lambda: answer, sent, failures).model_request(_BODY)
        )
        for answer in ("unattributed_model_turn", False, None, "", 1)
    }
    check(
        "HOOK",
        f"a named refusal is raised with its code; any other answer but True is the step limit; nothing is sent ({got}, sent {len(sent)})",
        got
        == {
            "'unattributed_model_turn'": "unattributed_model_turn",
            "False": LIMIT,
            "None": LIMIT,
            "''": LIMIT,
            "1": LIMIT,
        }
        and len(sent) == 3
        and failures == [],
    )


# ---------------------------------------------------------------------------------------- RUNNER


class Asks(support.ModelTurnAdapter):
    """Every case asks for `asks` model turns, then makes the reference tool call. A refusal is
    recorded with its code; with `swallow` False the first one is let out of `invoke`."""

    asks = 4
    swallow = True

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.codes: list[tuple[str, str | None]] = []

    def invoke(self, request: Any) -> Any:
        for _ in range(self.asks):
            try:
                self.hook.model_request(
                    {"messages": [{"role": "user", "content": request.case_id}]}
                )
                self.codes.append((request.case_id, None))
            except Exception as exc:  # noqa: BLE001 -- the code is the evidence
                self.codes.append((request.case_id, getattr(exc, "code", type(exc).__name__)))
                if not self.swallow:
                    raise
        return support.IsolatedToolBackendAdapter.invoke(self, request)


class AsksOnAHelperThread(support.ModelTurnAdapter):
    """Every case makes ten model requests on a thread it starts and joins, then the reference
    tool call: no case's worker makes them, so no case could be charged for them."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.codes: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        def ask() -> None:
            for _ in range(10):
                self.codes.append(
                    _code(
                        lambda: self.hook.model_request(
                            {"messages": [{"role": "user", "content": request.case_id}]}
                        )
                    )
                )

        helper = threading.Thread(target=ask)
        helper.start()
        helper.join()
        return support.IsolatedToolBackendAdapter.invoke(self, request)


class AsksInAGap(support.IsolatedToolBackendAdapter):
    """A helper thread started inside the case `starts_in` makes one model request when no case
    is live: released on the driving thread by `preflight` of the next case (the gap between
    two cases) or, with `starts_in` the last case, by the `attest` the bridge makes after it."""

    starts_in = "c-01"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.hook: Any = None
        self.codes: list[str | None] = []
        self.helper: threading.Thread | None = None
        self.go = threading.Event()

    def bind_bridge_hook(self, hook: Any) -> None:
        self.hook = hook

    def _release(self) -> None:
        if self.helper is not None and not self.go.is_set():
            self.go.set()
            self.helper.join()

    def invoke(self, request: Any) -> Any:
        if request.case_id == self.starts_in:

            def ask() -> None:
                self.go.wait()
                self.codes.append(
                    _code(
                        lambda: self.hook.model_request(
                            {"messages": [{"role": "user", "content": "gap"}]}
                        )
                    )
                )

            self.helper = threading.Thread(target=ask)
            self.helper.start()
        return super().invoke(request)

    def preflight(self, request: Any) -> bool:
        if self.starts_in != "c-03":
            self._release()
        return super().preflight(request)

    def attest(self) -> Any:
        if self.starts_in == "c-03":
            self._release()
        return super().attest()


class DriverAsks(support.ModelTurnAdapter):
    """The thread that drives the bridge makes a model request in every `attest` once the hook
    is bound (no case is live then), besides each case's own turn."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.driver_codes: list[str | None] = []

    def attest(self) -> Any:
        if self.hook is not None:
            self.driver_codes.append(
                _code(
                    lambda: self.hook.model_request(
                        {"messages": [{"role": "user", "content": "attest"}]}
                    )
                )
            )
        return super().attest()


@contextlib.contextmanager
def _bridge_overrun(case_key: str) -> Any:
    """The bridge's own deadline forced to nothing for one case: it overran, whatever it did."""
    saved = rb._run_case

    def run_case(state: Any, case: Any) -> Any:
        state.deadline_seconds = 1e-9 if case.case_key == case_key else 60.0
        return saved(state, case)

    rb._run_case = run_case
    try:
        yield
    finally:
        rb._run_case = saved


def _variant(**attrs: Any) -> type:
    return type("AsksVariant", (Asks,), attrs)


class TurnThenRetries(support.ModelTurnAdapter):
    """One model turn and the reference call per case; c-01 then makes the same failing read
    `reads` times (a tool retried within one turn), as FTF-0615's RetriesFailingTool does."""

    reads = 10

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            for _ in range(self.reads):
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


class TurnsThenCalls(support.ModelTurnAdapter):
    """c-01 asks for three model turns, then makes three different reads: with max_steps 2 it
    hits the turn bound first and the call bound afterwards."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.seen: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        if request.case_id != "c-01":
            return super().invoke(request)
        for _ in range(3):
            try:
                self.hook.model_request({"messages": [{"role": "user", "content": "turn"}]})
                self.seen.append(None)
            except Exception as exc:  # noqa: BLE001 -- the code is the evidence
                self.seen.append(getattr(exc, "code", type(exc).__name__))
        for n in range(3):
            self.seen.append(p2.refusal(lambda n=n: t15._search(self.tool_environment, f"q{n}")))
        return support.IsolatedToolBackendAdapter.invoke(self, request)


class UnseenAsks(t15.Unobserved):
    """An adapter whose tool calls the runner cannot see, that asks for model turns."""

    asks = 2
    swallow = True

    def __init__(self, **_kwargs: Any) -> None:
        super().__init__()
        self.hook: Any = None

    def bind_bridge_hook(self, hook: Any) -> None:
        self.hook = hook

    def invoke(self, request: Any) -> Any:
        for _ in range(self.asks):
            try:
                self.hook.model_request(
                    {"messages": [{"role": "user", "content": request.case_id}]}
                )
            except Exception:  # noqa: BLE001 -- the runner's verdict is the evidence
                if not self.swallow:
                    raise
        return t15.Unobserved.invoke(self, request)


_ALL_COMPLETED = dict.fromkeys(("c-01", "c-02", "c-03"), "completed")


def _terms(h: Any) -> dict[str, Any]:
    return s3._terminations(h) if h.sink else {}


def _stored_counts(h: Any) -> dict[str, Any]:
    stored = dict(h.sink[-1][0].compatibility_tuple) if h.sink else {}
    return {k: v for k, v in stored.items() if k.startswith("model_requests_")}


def part_runner() -> None:
    # four turns asked for, two allowed: the third and the fourth are refused, nothing is sent
    result, h, adapter, sent = t15._assistant_run(True, Asks, max_steps=2)
    codes = [code for case, code in adapter.codes if case == "c-01"]
    check(
        "RUNNER",
        f"turn max_steps + 1 is refused, and every turn after it ({codes})",
        codes == [None, None, LIMIT, LIMIT],
    )
    check(
        "RUNNER",
        f"no refused turn reaches the transport: two requests per case were sent ({len(sent)})",
        len(sent) == 6,
    )
    check(
        "RUNNER",
        f"the case is a scored failure, max_steps_exceeded, though the adapter swallowed the refusal ({h.categories()}, {dict(result.case_outcomes)})",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail")
        and dict(result.case_outcomes)
        == dict.fromkeys(("c-01", "c-02", "c-03"), "max_steps_exceeded"),
    )
    check(
        "RUNNER",
        f"the run is recorded: a refused turn is no failed model request ({result.status}/{result.code}, {_stored_counts(h)})",
        result.status == "recorded"
        and result.code is None
        and _stored_counts(h)
        == {
            "model_requests_succeeded": "6",
            "model_requests_failed": "0",
            "model_requests_refused": "0",
        },
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"each case stores its own two model turns, in model_turn steps ({got})",
        got
        == dict.fromkeys(
            ("c-01", "c-02", "c-03"), Term("max_steps_exceeded", "active", 2, "model_turn", 0)
        ),
    )
    turns = h.trace("c-01").get("model_turns") if h.sink else None
    check(
        "RUNNER",
        f"the step trace counts the turns charged and the turns refused ({turns})",
        turns == {"status": "counted", "charged": 2, "refused_at_step_limit": 2},
    )

    # the boundary: exactly max_steps turns is not a runaway
    result, h, adapter, sent = t15._assistant_run(True, _variant(asks=2), max_steps=2)
    got = _terms(h)
    check(
        "RUNNER",
        f"exactly max_steps turns completes ({h.categories()}, {got.get('c-01')})",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass")
        and got.get("c-01") == Term("completed", "active", 2, "model_turn", 0)
        and len(sent) == 6
        and all(code is None for _, code in adapter.codes),
    )
    turns = h.trace("c-01").get("model_turns") if h.sink else None
    check(
        "RUNNER",
        f"... and its trace says no turn was refused ({turns})",
        turns == {"status": "counted", "charged": 2, "refused_at_step_limit": 0},
    )

    # the refusal let out of invoke: still the agent's runaway, never an adapter exception
    result, h, adapter, sent = t15._assistant_run(
        True, _variant(asks=3, swallow=False), max_steps=2
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"a step-limit refusal the adapter lets out is max_steps_exceeded / model_fail, not adapter_exception ({result.status}, {h.categories()}, {dict(result.case_outcomes)})",
        result.status == "recorded"
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail")
        and dict(result.case_outcomes)
        == dict.fromkeys(("c-01", "c-02", "c-03"), "max_steps_exceeded")
        and got.get("c-01") == Term("max_steps_exceeded", "active", 2, "model_turn", 0)
        and len(sent) == 6,
    )

    # the bound on real calls stays for a model-driven case: three turns, seven calls asked for
    polls = {
        "fixed": t15._CALL_ANSWER,
        "allowed_tools": frozenset({"search_records", "create_note"}),
    }
    result, h, adapter, sent = t15._assistant_run(
        False, t15.PollsAroundWrites, max_steps=7, **polls
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"a model-driven case inside both bounds (3 turns, 7 real calls, max_steps 7) completes and stores its turns ({adapter.refusals}, {got.get('c-01')})",
        adapter.refusals == [None] * 9
        and h.categories().get("c-01") == "pass"
        and got.get("c-01") == Term("completed", "active", 3, "model_turn", 0),
    )
    result, h, adapter, sent = t15._assistant_run(
        False, t15.PollsAroundWrites, max_steps=3, **polls
    )
    got = _terms(h)
    calls = (h.trace("c-01").get("observed_tool_calls") or []) if h.sink else []
    check(
        "RUNNER",
        f"real call max_steps + 1 of a model-driven case is refused though its turns are within the limit ({adapter.refusals}, {h.categories().get('c-01')}, {dict(result.case_outcomes).get('c-01')})",
        adapter.refusals
        == [None, None, None, None, None, "max_steps", None, "max_steps", "max_steps"]
        and len([c for c in calls if "refused" not in c]) == 3
        and h.categories().get("c-01") == "model_fail"
        and dict(result.case_outcomes).get("c-01") == "max_steps_exceeded"
        and result.status == "recorded",
    )
    check(
        "RUNNER",
        f"... and the row reports the counter that ended it: 3 real calls, in tool_dispatch ({got.get('c-01')})",
        got.get("c-01") == Term("max_steps_exceeded", "active", 3, "tool_dispatch", 0),
    )
    turns = h.trace("c-01").get("model_turns") if h.sink else None
    check(
        "RUNNER",
        f"... while its trace still counts its three turns, none refused ({turns})",
        turns == {"status": "counted", "charged": 3, "refused_at_step_limit": 0},
    )

    # FTF-0615's "failing retries bounded by max steps", on a model-driven case: same numbers
    retrying = {"allowed_tools": frozenset({"search_records", "get_record"})}
    result, h, adapter, sent = t15._assistant_run(True, TurnThenRetries, max_steps=5, **retrying)
    got = _terms(h)
    check(
        "RUNNER",
        f"a model-driven case's failing tool retried until the step limit: 5 real calls, 3 of them retries, then refused ({adapter.refusals}, {got.get('c-01')})",
        adapter.refusals == ["ReferenceAgentSpecificationError"] * 4 + ["max_steps"] * 6
        and h.categories().get("c-01") == "model_fail"
        and got.get("c-01") == Term("max_steps_exceeded", "active", 5, "tool_dispatch", 3)
        and got.get("c-02") == Term("completed", "active", 1, "model_turn", 0),
    )
    # ... and inside the bound, retries are real calls: they may outnumber the turns
    result, h, adapter, sent = t15._assistant_run(
        True, type("FewRetries", (TurnThenRetries,), {"reads": 4}), max_steps=5, **retrying
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"one turn, a failing read made four times inside the bound: 1 model_turn step, 3 retries ({h.categories()}, {got.get('c-01')})",
        got.get("c-01") == Term("completed", "active", 1, "model_turn", 3)
        and h.categories().get("c-01") == "pass"
        and result.status == "recorded",
    )

    # both bounds hit in one case: the row reports the one hit first
    result, h, adapter, sent = t15._assistant_run(True, TurnsThenCalls, max_steps=2)
    got = _terms(h)
    check(
        "RUNNER",
        f"the turn bound hit first, the call bound afterwards: the row reports its turns ({adapter.seen}, {got.get('c-01')})",
        adapter.seen == [None, None, LIMIT, None, None, "max_steps"]
        and got.get("c-01") == Term("max_steps_exceeded", "active", 2, "model_turn", 0),
    )
    result, h, adapter, sent = t15._assistant_run(
        False, t15.PollsAroundWrites, max_steps=2, **polls
    )
    got = _terms(h)
    turns = h.trace("c-01").get("model_turns") if h.sink else None
    check(
        "RUNNER",
        f"the call bound hit first, the turn bound afterwards: the row reports its real calls ({adapter.refusals}, {turns}, {got.get('c-01')})",
        adapter.refusals
        == [None, None, None, None, "max_steps", "max_steps", LIMIT, "max_steps", "max_steps"]
        and turns == {"status": "counted", "charged": 2, "refused_at_step_limit": 1}
        and got.get("c-01") == Term("max_steps_exceeded", "active", 2, "tool_dispatch", 0),
    )

    # the call bound hit, but the case ended for another reason (a call outside the policy wins):
    # the row reports its turns -- only a case the call bound ENDED reports its real calls
    class _BoundThenPolicy(support.IsolatedToolBackendAdapter):
        runtime: Any = None
        seen: list[Any] = []

        def invoke(self, request: Any) -> Any:
            env = self.tool_environment
            type(self).seen = [self.runtime.charge_model_turn()]
            for n in range(3):
                type(self).seen.append(p2.refusal(lambda n=n: t15._search(env, f"q{n}")))
            type(self).seen.append(p2.refusal(p2._note(env, "outside-the-policy")))
            raise RuntimeError("the adapter gives up")

    inner = _BoundThenPolicy(
        tool_environment=jr.build_isolated_tool_backend_adapter().tool_environment
    )
    limited = jr.LimitedRuntimeAdapter(inner, p2.limits(max_steps=2))
    inner.runtime = limited
    with limited.observing():
        limited.invoke(p2._req("c-01"))
    check(
        "RUNNER",
        f"the call bound hit, the case ended by the tool policy: the row reports its one turn ({_BoundThenPolicy.seen}, {limited.case_termination('c-01')})",
        _BoundThenPolicy.seen == [True, None, None, "max_steps", "tool_policy"]
        and limited.case_termination("c-01")
        == Term("tool_policy_violation", "active", 1, "model_turn", 0),
    )

    # a case that makes no model request is still charged per call, and no turn is invented
    limited = jr.LimitedRuntimeAdapter(t15.Unobserved(), p2.limits(max_steps=5))
    limited.invoke(p2._req("c-01"))
    documents = limited.case_documents("c-01")
    check(
        "RUNNER",
        f"a case that made no model request keeps its own unit, and its trace invents no turn ({limited.case_termination('c-01')})",
        limited.case_termination("c-01")
        == Term("completed", "calls_unobserved", 3, "reported_tool_call", None)
        and documents is not None
        and documents[1]["model_turns"] == jr._MODEL_TURNS_BLOCKED,
    )

    # a backend whose calls the runner cannot see: the hook still sees every turn
    result, h, adapter, sent = t15._assistant_run(True, UnseenAsks, max_steps=2)
    got = _terms(h)
    check(
        "RUNNER",
        f"calls unobserved, two turns, three reported tool calls: only the turn bound exists there, retries unknown ({h.categories()}, {got})",
        got.get("c-01") == Term("completed", "calls_unobserved", 2, "model_turn", None)
        and got.get("c-02") == Term("completed", "calls_unobserved", 2, "model_turn", None)
        and h.categories().get("c-01") == "pass",
    )
    result, h, adapter, sent = t15._assistant_run(
        True, type("UnseenRunaway", (UnseenAsks,), {"asks": 3, "swallow": False}), max_steps=2
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"calls unobserved, a refused turn let out (no result): the turn count still exists ({h.categories()}, {got.get('c-01')})",
        got.get("c-01") == Term("max_steps_exceeded", "calls_unobserved", 2, "model_turn", None)
        and h.categories().get("c-01") == "model_fail"
        and result.status == "recorded",
    )

    # a model request no case's worker makes, while a case is live: refused before it is sent,
    # and the run is refused with its own code (as for a real tool call no case made)
    result, h, adapter, sent = t15._assistant_run(True, AsksOnAHelperThread, max_steps=2)
    check(
        "RUNNER",
        f"thirty model requests on helper threads of live cases: none is sent, each is refused unattributed_model_turn ({len(sent)} sent, {sorted(set(adapter.codes), key=str)}, {len(adapter.codes)} asked)",
        sent == [] and adapter.codes == [jr.CODE_UNATTRIBUTED_MODEL_TURN] * 30,
    )
    check(
        "RUNNER",
        f"... and the run is refused with that code, nothing recorded ({result.status}/{result.code}, {len(h.sink)} recorded)",
        result.status == "blocked"
        and result.code == "unattributed_model_turn" == jr.CODE_UNATTRIBUTED_MODEL_TURN
        and h.sink == [],
    )
    check(
        "RUNNER",
        f"... and the refused run still says how each case ended, on the result and in the document the worker entry prints ({result.case_outcomes})",
        dict(result.case_outcomes) == _ALL_COMPLETED
        and result.document()["case_outcomes"] == _ALL_COMPLETED
        and result.document()["code"] == "unattributed_model_turn",
    )

    # ... and so is one made with no case live once the cases have begun, on any thread but the
    # driving one: in the gap between two cases, and just after the last case
    for label, starts_in in (
        ("in the gap between two cases", "c-01"),
        ("just after the last case", "c-03"),
    ):
        result, h, adapter, sent = t15._assistant_run(
            True, type("Gap", (AsksInAGap,), {"starts_in": starts_in}), max_steps=2
        )
        check(
            "RUNNER",
            f"a helper thread asking {label}: nothing is sent, the run is refused unattributed_model_turn, nothing recorded ({len(sent)} sent, {adapter.codes}, {result.status}/{result.code}, {len(h.sink)} recorded)",
            sent == []
            and adapter.codes == [jr.CODE_UNATTRIBUTED_MODEL_TURN]
            and result.status == "blocked"
            and result.code == jr.CODE_UNATTRIBUTED_MODEL_TURN
            and dict(result.case_outcomes) == _ALL_COMPLETED
            and h.sink == [],
        )
    result, h, adapter, sent = t15._assistant_run(True, DriverAsks, max_steps=2)
    check(
        "RUNNER",
        f"the driving thread's own requests with no case live (attest) still go through, before, between and after the cases, and the run records ({adapter.driver_codes}, {len(sent)} sent, {result.status}/{result.code}, {h.categories()})",
        len(adapter.driver_codes) >= 4
        and all(code is None for code in adapter.driver_codes)
        and len(sent) == len(adapter.driver_codes) + 3
        and result.status == "recorded"
        and h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass"),
    )

    # a runaway that also overran the bridge's own deadline stays the agent's failure
    with _bridge_overrun("c-01"):
        result, h = t15._run(t15._build(t15.Loops))
    got = _terms(h)
    check(
        "RUNNER",
        f"a loop that overran the bridge deadline is model_fail / loop_detected and the run records ({result.status}/{result.code}, {h.categories()}, {got.get('c-01')})",
        result.status == "recorded"
        and h.categories().get("c-01") == "model_fail"
        and got.get("c-01") == Term("loop_detected", "active", 3, "tool_dispatch", 0),
    )
    with _bridge_overrun("c-01"):
        result, h = t15._run(
            t15._build(t15.RetriesFailingTool),
            max_steps=5,
            allowed_tools=frozenset({"search_records", "get_record"}),
        )
    got = _terms(h)
    check(
        "RUNNER",
        f"a step-limit end that overran the bridge deadline is model_fail / max_steps_exceeded and the run records ({result.status}/{result.code}, {h.categories()}, {got.get('c-01')})",
        result.status == "recorded"
        and h.categories().get("c-01") == "model_fail"
        and got.get("c-01") == Term("max_steps_exceeded", "active", 5, "tool_dispatch", 3),
    )
    with _bridge_overrun("c-01"):
        result, h = t15._run(t15._build(t15.Declines))
    check(
        "RUNNER",
        f"... while a case that was no runaway and overran is still a timeout ({result.status}, {h.categories()})",
        result.status == "recorded" and h.categories().get("c-01") == "timeout",
    )
    limited = jr.LimitedRuntimeAdapter(jr.build_isolated_tool_backend_adapter(), p2.limits())
    check(
        "RUNNER",
        "a case the runner never saw was ended by no runaway bound; an adapter without the question neither",
        limited.ended_by_runaway_bound("never-ran") is False
        and rb._ended_by_runaway_bound(object(), "c-01") is False
        and rb._ended_by_runaway_bound(SimpleNamespace(ended_by_runaway_bound=lambda _k: 1), "c-01")
        is False,
    )

    # a model request on a thread that runs no case, while no case is live, is no case's turn
    limited = jr.LimitedRuntimeAdapter(
        jr.build_isolated_tool_backend_adapter(), p2.limits(max_steps=1)
    )
    answers = [limited.charge_model_turn() for _ in range(3)]
    # ... on any thread, while no case of the run has started yet
    early: list[Any] = []
    helper = threading.Thread(target=lambda: early.append(limited.charge_model_turn()))
    helper.start()
    helper.join()
    check(
        "RUNNER",
        f"a request on a thread that runs no case is never refused and charged to none ({answers})",
        answers == [True, True, True]
        and early == [True]
        and limited.unattributed_model_turns == 0
        and limited.case_termination("c-01") is None,
    )

    # the charge is made on the case's own worker thread: one case's turns never spend another's
    class _TwoCases(t15.Unobserved):
        runtime: Any = None
        seen: dict[str, list[bool]] = {}

        def invoke(self, request: Any) -> Any:
            type(self).seen[request.case_id] = [self.runtime.charge_model_turn() for _ in range(3)]
            return t15.Unobserved.invoke(self, request)

    inner = _TwoCases()
    limited = jr.LimitedRuntimeAdapter(inner, p2.limits(max_steps=2))
    inner.runtime = limited
    limited.invoke(p2._req("k1"))
    limited.invoke(p2._req("k2"))
    # ... and a request made afterwards on a thread that runs no case is charged to neither
    outside = [limited.charge_model_turn() for _ in range(3)]
    check(
        "RUNNER",
        f"each case has its own budget of turns ({_TwoCases.seen}, {limited.case_termination('k1')}, {limited.case_termination('k2')})",
        _TwoCases.seen == {"k1": [True, True, False], "k2": [True, True, False]}
        and outside == [True, True, True]
        and limited.case_termination("k1")
        == limited.case_termination("k2")
        == Term("max_steps_exceeded", "calls_unobserved", 2, "model_turn", None)
        and threading.active_count() >= 1,
    )


# ----------------------------------------------------------------------------------------- STORE


def refuses(w: Any, label: str, code: str, fn: Any) -> None:
    before = w.counts()
    got = r5.code_of(fn)
    check("STORE", f"{label} ({got})", got == code and w.counts() == before)


def part_store() -> None:
    base = s3._TERMS
    with r5.sqlite_world() as w:
        terms = (
            # more retries than turns: a turn may ask for several calls
            Term("completed", "active", 1, "model_turn", 3),
            # a turn count where no tool call is seen: the hook saw the turns
            Term("completed", "calls_unobserved", 2, "model_turn", None),
            *base[2:],
        )
        check(
            "STORE",
            "accepted: model_turn rows with more retries than turns, and on a backend whose calls are not seen",
            r5.code_of(lambda: r5.record(w, s3._with_terms(w, terms))) is None,
        )
    for label, bad in (
        (
            "a model_turn row with no count (the hook counted its turns)",
            Term("adapter_exception", "calls_unobserved", None, "model_turn", None),
        ),
        (
            "a model_turn row with a fabricated 0 retries where no call is seen",
            Term("completed", "calls_unobserved", 2, "model_turn", 0),
        ),
    ):
        with r5.sqlite_world() as w:
            refuses(
                w,
                f"refused: {label}",
                "invalid_evaluation_run",
                lambda w=w, bad=bad: r5.record(w, s3._with_terms(w, (bad, *base[1:]))),
            )


def part_store_status_reasons() -> None:
    """Each status admits a closed set of reasons: a `pass` only `completed`."""
    base = s3._TERMS
    with r5.sqlite_world() as w:
        categories = [c.category for c in r5.run_input(w).cases]
    passed, failed = categories.index("pass"), categories.index("model_fail")

    def swapped(index: int, term: Any) -> tuple[Any, ...]:
        return (*base[:index], term, *base[index + 1 :])

    check(
        "STORE",
        f"the world has a pass and a model_fail case, and the unchanged terminations are accepted ({categories})",
        base[passed].reason == "completed" and base[failed].reason in ("loop_detected", "error"),
    )
    for reason in (
        "tool_policy_violation",
        "model_request_failed",
        "case_deadline_exceeded",
        "error",
        "adapter_exception",
        "cancelled",
        "preflight_refused",
    ):
        with r5.sqlite_world() as w:
            refuses(
                w,
                f"refused: a pass stored with the reason {reason}",
                "invalid_evaluation_run",
                lambda w=w, reason=reason: r5.record(
                    w,
                    s3._with_terms(
                        w, swapped(passed, Term(reason, "active", 1, "tool_dispatch", 0))
                    ),
                ),
            )
    for reason in ("completed", "model_request_failed", "case_deadline_exceeded"):
        with r5.sqlite_world() as w:
            refuses(
                w,
                f"refused: a model_fail stored with the reason {reason}",
                "invalid_evaluation_run",
                lambda w=w, reason=reason: r5.record(
                    w,
                    s3._with_terms(
                        w, swapped(failed, Term(reason, "active", 1, "tool_dispatch", 0))
                    ),
                ),
            )
    for reason in ("error", "tool_policy_violation", "max_steps_exceeded", "loop_detected"):
        with r5.sqlite_world() as w:
            check(
                "STORE",
                f"accepted: a model_fail stored with the reason {reason}",
                r5.code_of(
                    lambda w=w, reason=reason: r5.record(
                        w,
                        s3._with_terms(
                            w, swapped(failed, Term(reason, "active", 1, "tool_dispatch", 0))
                        ),
                    )
                )
                is None,
            )
    # the reason is matched exactly: no trimmed or re-cased form of an admitted reason, no
    # value that is not text (refused typed, never an untyped error)
    for label, index, reason in (
        ("a pass with ' completed '", passed, " completed "),
        ("a pass with 'Completed'", passed, "Completed"),
        ("a pass with 'COMPLETED'", passed, "COMPLETED"),
        ("a pass with a trailing newline", passed, "completed\n"),
        ("a model_fail with ' Loop_Detected '", failed, " Loop_Detected "),
        ("a model_fail with 'ERROR'", failed, "ERROR"),
        ("a pass with no reason (None)", passed, None),
        ("a pass with a list for a reason", passed, ["completed"]),
        ("a pass with a number for a reason", passed, 1),
    ):
        with r5.sqlite_world() as w:
            refuses(
                w,
                f"refused: {label}",
                "invalid_evaluation_run",
                lambda w=w, index=index, reason=reason: r5.record(
                    w,
                    s3._with_terms(
                        w, swapped(index, Term(reason, "active", 1, "tool_dispatch", 0))
                    ),
                ),
            )
    # an invoked case that returned no result reported no count: on a backend whose calls are not
    # seen, a no-result reason (admitted by its status) with a reported count is refused -- every
    # earlier check admits the row; with no count it is accepted
    unscored = next(
        i for i, c in enumerate(categories) if c in ("infra_error", "tool_fail", "timeout")
    )
    for reason in ("adapter_exception", "case_deadline_exceeded", "adapter_contract_violation"):
        for count in (0, 3):
            with r5.sqlite_world() as w:
                refuses(
                    w,
                    f"refused: a {categories[unscored]} case with the no-result reason {reason} and a reported count of {count}",
                    "invalid_evaluation_run",
                    lambda w=w, reason=reason, count=count: r5.record(
                        w,
                        s3._with_terms(
                            w,
                            swapped(
                                unscored,
                                Term(reason, "calls_unobserved", count, "reported_tool_call", None),
                            ),
                        ),
                    ),
                )
        with r5.sqlite_world() as w:
            check(
                "STORE",
                f"accepted: the same {reason} row with no count",
                r5.code_of(
                    lambda w=w, reason=reason: r5.record(
                        w,
                        s3._with_terms(
                            w,
                            swapped(
                                unscored,
                                Term(reason, "calls_unobserved", None, "reported_tool_call", None),
                            ),
                        ),
                    )
                )
                is None,
            )
    check(
        "STORE",
        "the mapping names every status, pass admits only completed, and only model_fail admits a runaway",
        set(store._REASONS_BY_STATUS) == set(store.CATEGORIES)
        and store._REASONS_BY_STATUS["pass"] == {"completed"}
        and [
            status
            for status, reasons in store._REASONS_BY_STATUS.items()
            if reasons & {"loop_detected", "max_steps_exceeded"}
        ]
        == ["model_fail"]
        and all(
            reasons <= set(store.TERMINATION_REASONS)
            for reasons in store._REASONS_BY_STATUS.values()
        ),
    )


def main() -> None:
    part_hook()
    part_store_status_reasons()
    part_store()
    part_runner()
    if FAILURES or s3.FAILURES:
        for failure in (FAILURES + s3.FAILURES)[:80]:
            print(failure, file=sys.stderr)
        print(
            f"{CID}: {len(FAILURES) + len(s3.FAILURES)} failure(s) of {CHECKS[0]} checks",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"{CID} max steps over model turns: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
