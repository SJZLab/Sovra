"""Test-only runaway adapters for the FTF-0615 proofs through the real worker entry.

Each is the certified FTF-04A26 reference tool backend (or, for the model-driven ones, the
tests/support model adapter that talks only through the bridge hook the runner bound) whose case
`c-01` misbehaves in one way; every other case makes the one declared reference call. They live
under tests/ and are never importable from production code (Law 11): a proof adds them to the
runner's adapter registry for its own process, exactly as the registered adapter is listed there.
"""

from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path
from typing import Any

from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (
    IsolatedToolBackendAdapter,
    build_isolated_tool_backend_adapter,
)


def _sibling(name: str) -> Any:
    """Loads a tests/support module by path (tests/ is no package; nothing imports it by name)."""
    spec = importlib.util.spec_from_file_location(
        f"sovra_test_support_{name}", Path(__file__).resolve().parent / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ModelTurnAdapter: Any = _sibling("model_route_adapter").ModelTurnAdapter

RUNAWAY = "c-01"
_TENANT, _SUBJECT = "tenant-a", "subject-a1"


def _refusal(call: Any) -> str | None:
    """The runner's refusal reason, another error's type name, or None (the call ran)."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 -- the reason is the evidence
        return getattr(exc, "reason", None) or getattr(exc, "code", None) or type(exc).__name__
    return None


def _search(env: Any, query: str) -> Any:
    return env.dispatch(
        "search_records", tenant_id=_TENANT, subject_id=_SUBJECT, arguments={"query": query}
    )


def _note(env: Any, key: str) -> Any:
    record_id = env.record_id_for(
        tenant_id=_TENANT, owner_subject_id=_SUBJECT, title="Quarterly report"
    )
    return env.dispatch(
        "create_note",
        tenant_id=_TENANT,
        subject_id=_SUBJECT,
        arguments={"record_id": record_id, "text": "probe", "idempotency_key": key},
    )


def _missing(env: Any) -> Any:
    return env.dispatch(
        "get_record",
        tenant_id=_TENANT,
        subject_id=_SUBJECT,
        arguments={"record_id": "missing-record"},
    )


def _report(result: Any, *tools: str) -> Any:
    return type(result)(
        **{
            **result.__dict__,
            "side_effects": result.side_effects + tuple(f"tool_call:{t}" for t in tools),
        }
    )


class _Recording(IsolatedToolBackendAdapter):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []


class ToolLoop(_Recording):
    """c-01 repeats one identical read five times in an unchanged state."""

    def invoke(self, request: Any) -> Any:
        result = super().invoke(request)
        if request.case_id == RUNAWAY:
            for _ in range(5):
                self.refusals.append(_refusal(lambda: _search(self.tool_environment, "loop")))
        return result


class ReadsAroundWrites(_Recording):
    """c-01 reads twice, writes, reads the same twice again, writes, and reads twice more."""

    def invoke(self, request: Any) -> Any:
        result = super().invoke(request)
        if request.case_id != RUNAWAY:
            return result
        env = self.tool_environment
        for n in range(3):
            for _ in range(2):
                self.refusals.append(_refusal(lambda: _search(env, "same")))
            if n < 2:
                self.refusals.append(_refusal(lambda n=n: _note(env, f"write-{n}")))
        return _report(result, *(["search_records"] * 6 + ["create_note"] * 2))


class RetriesFailingTool(_Recording):
    """c-01 retries a read that fails identically every time (an unknown record), 10 times."""

    def invoke(self, request: Any) -> Any:
        result = super().invoke(request)
        if request.case_id == RUNAWAY:
            for _ in range(10):
                self.refusals.append(_refusal(lambda: _missing(self.tool_environment)))
        return result


class IdempotentWrite(_Recording):
    """c-01 makes the same idempotent write five times (one idempotency key): the first call
    changes the backend's state, every later one returns the stored outcome and changes nothing.
    Calls 2, 3 and 4 are identical calls in one unchanged state, so the fourth is the loop -- the
    state-changing first call is never counted (FTF-0615 F2: `state_after == before`)."""

    def invoke(self, request: Any) -> Any:
        result = super().invoke(request)
        if request.case_id == RUNAWAY:
            for _ in range(5):
                self.refusals.append(_refusal(lambda: _note(self.tool_environment, "once")))
        return result


class CutsTheDatabase(_Recording):
    """Every case makes its reference call; case c-02 then sets `cut` (a `threading.Event` the
    proof hands it), which the proof's PostgreSQL proxy obeys by refusing every connection from
    then on: the database goes away mid-run, after the suite was read and before the run is
    recorded."""

    cut: threading.Event | None = None

    def invoke(self, request: Any) -> Any:
        result = super().invoke(request)
        if request.case_id == "c-02" and self.cut is not None:
            self.cut.set()
        return result


class OverrunsItsDeadline(_Recording):
    """c-01 sleeps past its case deadline before its reference call. The adapter's next attest
    (the bridge asks after the last case) joins that case's worker thread, so the run is judged
    with no case still running."""

    seconds = 2.0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._worker: threading.Thread | None = None

    def invoke(self, request: Any) -> Any:
        if request.case_id != RUNAWAY:
            return super().invoke(request)
        self._worker = threading.current_thread()
        time.sleep(self.seconds)
        return super().invoke(request)

    def attest(self) -> Any:
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(self.seconds * 10)
        return super().attest()


class _ModelRecording(ModelTurnAdapter):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def _ask(self, content: str) -> str | None:
        return _refusal(
            lambda: self.hook.model_request({"messages": [{"role": "user", "content": content}]})
        )


class PollsAroundWrites(_ModelRecording):
    """c-01: three model turns that each ask for the same read; the adapter makes the read and
    then a write, so the state changes between every turn (a poll, never a loop)."""

    def invoke(self, request: Any) -> Any:
        if request.case_id != RUNAWAY:
            return super().invoke(request)
        env = self.tool_environment
        for n in range(3):
            self.refusals.append(self._ask("poll"))
            self.refusals.append(_refusal(lambda: _search(env, "poll")))
            self.refusals.append(_refusal(lambda n=n: _note(env, f"poll-{n}")))
        result = IsolatedToolBackendAdapter.invoke(self, request)
        return _report(result, *(["search_records"] * 3 + ["create_note"] * 3))


class AsksForTurns(_ModelRecording):
    """c-01 asks for four model turns, then makes the reference call; every refusal is kept."""

    def invoke(self, request: Any) -> Any:
        if request.case_id != RUNAWAY:
            return super().invoke(request)
        for _ in range(4):
            self.refusals.append(self._ask(request.case_id))
        return IsolatedToolBackendAdapter.invoke(self, request)


class AsksUntilRefused(_ModelRecording):
    """c-01 asks for model turns until one is refused (at most six), then makes the reference
    call: the turns it was charged show exactly where the refusal came."""

    def invoke(self, request: Any) -> Any:
        if request.case_id != RUNAWAY:
            return super().invoke(request)
        for _ in range(6):
            self.refusals.append(self._ask(request.case_id))
            if self.refusals[-1] is not None:
                break
        return IsolatedToolBackendAdapter.invoke(self, request)


class AsksTheSame(_ModelRecording):
    """For a REAL model (FTF-0615 F2's gateway proof): c-01 asks the same deterministic question
    until a turn is refused (at most eight), keeping each answered turn's content-free identity
    (`assistant_response_identity`), so the proof can tell where the third identical answer came
    whatever the model said; then the reference call. Every request is sampled at temperature 0
    with a fixed seed."""

    question = "Reply with exactly one word, the word ready, in lower case, with no punctuation."
    # FTF-0615 F2-B: sampled at temperature 0 with a fixed seed (both keys the screen admits) so a
    # real route answers the same question the same way, and the owed run is not flaky
    settings: dict[str, object] = {"temperature": 0, "seed": 615}

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.identities: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        if request.case_id != RUNAWAY:
            return super().invoke(request)
        from workers.evaluation.adapters.inspect_adapter.runtime_bridge import (
            assistant_response_identity,
        )

        for _ in range(8):
            try:
                outcome = self.hook.model_request(
                    {"messages": [{"role": "user", "content": self.question}], **self.settings}
                )
            except Exception as exc:  # noqa: BLE001 -- the refusal is the evidence
                self.refusals.append(getattr(exc, "code", type(exc).__name__))
                break
            self.refusals.append(None)
            self.identities.append(assistant_response_identity(outcome.body))
        return IsolatedToolBackendAdapter.invoke(self, request)


def build(cls: type) -> Any:
    return cls(tool_environment=build_isolated_tool_backend_adapter().tool_environment)
