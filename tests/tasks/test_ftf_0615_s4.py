#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 S4 -- max steps over model turns.

A step is one iteration of the runtime loop (Section 25). A case that makes a model request is
charged one step per model turn: the bridge hook asks the runner before every model request, on
the thread that makes it, and turn `max_steps + 1` is refused before it is screened or sent. The
case ends `max_steps_exceeded` (error / refusal -> `model_fail`, Section 69.2), the refused turn
is not a failed model request (the run is still recorded), and the stored termination counts
`model_turn` steps -- never mixed with `tool_dispatch` or `reported_tool_call` counts.

* HOOK: `BridgeHook.model_request` asks `on_model_turn` first; a refusal reaches no screen, no
  transport and no failure count.
* RUNNER: real `run_development_suite` runs (the FTF-0614-P2 harness, the FTF-0615 model answers):
  the limit and its boundary, a refusal the adapter swallows and one it lets out, each case's
  own budget, tool calls of a model-driven case not charged as steps, a backend whose calls the
  runner cannot see, a request on a thread that runs no case, the step trace.
* STORE: `record_evaluation_run` accepts what the runner now writes (more retries than turns; a
  turn count where no call is seen) and still refuses a turn row with no count.

No model, gateway or database is needed: the model answers are the FTF-0615 proof's scripted
transport behind the real hook; real model turns arrive with FTF-1702..1715.

Run: uv run python3 tests/tasks/test_ftf_0615_s4.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
from pathlib import Path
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


def _variant(**attrs: Any) -> type:
    return type("AsksVariant", (Asks,), attrs)


class TurnThenRetries(support.ModelTurnAdapter):
    """One model turn and the reference call per case; c-01 then makes the same failing read
    four times (a tool retried within one turn)."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            for _ in range(4):
                p2.refusal(
                    lambda: self.tool_environment.dispatch(
                        "get_record",
                        tenant_id="tenant-a",
                        subject_id="subject-a1",
                        arguments={"record_id": "missing-record"},
                    )
                )
        return r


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

    # a model-driven case's tool calls are not steps: three turns, seven real calls, max_steps 3
    result, h, adapter, sent = t15._assistant_run(
        False,
        t15.PollsAroundWrites,
        fixed=t15._CALL_ANSWER,
        max_steps=3,
        allowed_tools=frozenset({"search_records", "create_note"}),
    )
    got = _terms(h)
    calls = (
        [c for c in (h.trace("c-01").get("observed_tool_calls") or []) if "refused" not in c]
        if h.sink
        else []
    )
    check(
        "RUNNER",
        f"a model-driven case is charged per turn, not per tool call: 3 turns, {len(calls)} real calls, none refused ({adapter.refusals}, {got.get('c-01')})",
        adapter.refusals == [None] * 9
        and len(calls) == 7
        and h.categories().get("c-01") == "pass"
        and got.get("c-01") == Term("completed", "active", 3, "model_turn", 0),
    )
    # retries are real tool calls: within one turn they may outnumber the turns
    result, h, adapter, sent = t15._assistant_run(
        True,
        TurnThenRetries,
        max_steps=2,
        allowed_tools=frozenset({"search_records", "get_record"}),
    )
    got = _terms(h)
    check(
        "RUNNER",
        f"one turn, a failing read made four times: 1 model_turn step, 3 retries ({h.categories()}, {got.get('c-01')})",
        got.get("c-01") == Term("completed", "active", 1, "model_turn", 3)
        and got.get("c-02") == Term("completed", "active", 1, "model_turn", 0)
        and h.categories().get("c-01") == "pass"
        and result.status == "recorded",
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
        f"calls unobserved, two turns, three reported tool calls: charged per turn, retries unknown ({h.categories()}, {got})",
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

    # a model request on a thread that runs no case is no case's turn
    limited = jr.LimitedRuntimeAdapter(
        jr.build_isolated_tool_backend_adapter(), p2.limits(max_steps=1)
    )
    answers = [limited.charge_model_turn() for _ in range(3)]
    check(
        "RUNNER",
        f"a request on a thread that runs no case is never refused and charged to none ({answers})",
        answers == [True, True, True] and limited.case_termination("c-01") is None,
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
    check(
        "RUNNER",
        f"each case has its own budget of turns ({_TwoCases.seen}, {limited.case_termination('k1')}, {limited.case_termination('k2')})",
        _TwoCases.seen == {"k1": [True, True, False], "k2": [True, True, False]}
        and limited.case_termination("k1")
        == limited.case_termination("k2")
        == Term("max_steps_exceeded", "calls_unobserved", 2, "model_turn", None)
        and threading.active_count() >= 1,
    )


# ----------------------------------------------------------------------------------------- STORE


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
            s3.refuses(
                w,
                f"refused: {label}",
                "invalid_evaluation_run",
                lambda w=w, bad=bad: r5.record(w, s3._with_terms(w, (bad, *base[1:]))),
            )


def main() -> None:
    part_hook()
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
