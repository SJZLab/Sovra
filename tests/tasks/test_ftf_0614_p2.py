#!/usr/bin/env python3
# mypy: disable-error-code="type-var,var-annotated,arg-type,attr-defined,return-value,assignment,method-assign,misc,union-attr,index,call-arg,no-untyped-def"
# ruff: noqa: E501
"""FTF-0614-P2 negative-test proof: the evaluation job runner, no database or network.

Real: the pinned Inspect AI through the FTF-R004 bridge (`run_suite_through_runtime`), the real
FTF-R004-P4 normalization (`normalize_bridge_run`) inside the real `record_bridge_run`, the real
FTF-04A26 adapter over the real FTF-1702 reference backend, the real `write_case_artifact`.
Replaced, and only these: the suite read (`_load_suite` -> a case set registered exactly as the
loader registers it), the store call at the end of `record_bridge_run` (a recording sink), the S3
client (an in-memory store enforcing SSE-C). The PostgreSQL 16 + SeaweedFS + CLI proof is
`tests/integration/test_ftf_0614_p2_job_runner.py`.

L  limits at the protocol boundary, each with a misbehaving adapter (a test double is allowed in
   the proof; the live path uses the real 04A26 adapter): too many reported steps, a reported tool
   outside the policy, a hang, an unreported real dispatch, an adapter exception, a declared tool
   outside the policy (never dispatched), the run deadline. None is ever recorded as `pass`; every
   unfinished case's trace says `complete: false`.
H  the happy path: every case recorded with its two artifact references in the configured
   bucket, the trace holding each step with its arguments and result and the observed dispatch,
   model turns recorded as blocked_dependency.
P  every preflight refusal is typed and reaches neither the adapter nor the store.
B  the store pins the configured bucket (RED on main: no `artifact_bucket` there).
E  the worker entry: usage errors, NullPool, the exit codes, the JSON result.
W  wiring: the non-test callers of `run_development_suite`, `record_bridge_run` and
   `write_case_artifact`.

Run: `uv run python3 tests/tasks/test_ftf_0614_p2.py`
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from workers.evaluation import __main__ as entry  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402
from workers.evaluation.adapters.inspect_adapter import case_adapter as ca  # noqa: E402
from workers.evaluation.adapters.inspect_adapter import (  # noqa: E402
    evaluation_run_recorder as recorder_mod,
)
from workers.evaluation.case_artifact_writer import CaseArtifactStorage  # noqa: E402

from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.evaluation.evaluation_suite_crud import EvaluationSuiteNotFoundError  # noqa: E402
from app.services.storage_semantics_client import S3Error  # noqa: E402
from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    IsolatedToolBackendAdapter,
    build_isolated_tool_backend_adapter,
)

CID = "FTF-0614-P2"
FAILURES: list[str] = []
CHECKS = [0]
ORG = uuid.UUID("aaaaaaaa-0000-4000-8000-00000000a001")
PROJECT = uuid.uuid4()
SUITE = uuid.uuid4()
MANIFEST = uuid.uuid4()
VERSION = uuid.uuid4()
BUCKET = "sovra-eval-artifacts"
KEY = bytes(range(32))
ACTOR = store.EvaluationRunActor("worker", "eval-worker-1", "evaluator", "req-p2")
FINGERPRINT = build_isolated_tool_backend_adapter().attest().source_fingerprint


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


# ------------------------------------------------------------------------------------ fixtures


def _record(
    key: str,
    tool: str = "search_records",
    subject: str = "subject-a1",
    arguments: Any = None,
    critical: bool = False,
) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_key=key,
        category="retrieval",
        severity="critical" if critical else "high",
        critical=critical,
        group_key=f"g-{key}",
        language="en",
        grader_type="tool_name",
        input_json={
            "tool_name": tool,
            "subject_id": subject,
            "arguments": arguments or {"query": key},
        },
        expected_json={"expect": "anything"},
    )


def case_set(records: list[Any] | None = None) -> Any:
    cs = ca.samples_from_cases(
        suite_id=str(SUITE),
        project_id=str(PROJECT),
        agent_manifest_id=str(MANIFEST),
        purpose="development",
        grading_logic_version=1,
        records=records or [_record("c-01"), _record("c-02"), _record("c-03", critical=True)],
    )
    ca._register_loaded(cs)  # exactly what load_locked_development_suite does with its result
    return cs


class FakeS3:
    """In-memory S3 that enforces SSE-C (the real SeaweedFS behaviour is the integration's)."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}

    def put_object(
        self,
        bucket: str,
        key: str,
        body: bytes,
        *,
        sse_c_headers: Any = None,
        retention_headers: Any = None,
    ) -> dict[str, str]:
        self.objects[(bucket, key)] = (
            bytes(body),
            (sse_c_headers or {}).get("x-amz-server-side-encryption-customer-key"),
        )
        return {"etag": "e", "version_id": "", "status": "200"}

    def get_object(
        self, bucket: str, key: str, *, version_id: Any = None, sse_c_headers: Any = None
    ) -> tuple[bytes, dict[str, str]]:
        body, sse = self.objects[(bucket, key)]
        if (
            sse is None
            or (sse_c_headers or {}).get("x-amz-server-side-encryption-customer-key") != sse
        ):
            raise S3Error(400, "InvalidRequest", "SSE-C key required")
        return body, {}

    def documents(self) -> dict[str, dict[str, Any]]:
        return {key: json.loads(body) for (_, key), (body, _) in self.objects.items()}


def storage() -> CaseArtifactStorage:
    return CaseArtifactStorage.from_env(
        {
            "SOVRA_EVALUATION_S3_ENDPOINT": "http://127.0.0.1:8333",
            "SOVRA_EVALUATION_S3_BUCKET": BUCKET,
            "SOVRA_EVALUATION_S3_ACCESS_KEY": "a",
            "SOVRA_EVALUATION_S3_SECRET_KEY": "s",
            "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(KEY).decode(),
        }
    )


def limits(**over: Any) -> jr.RunLimits:
    values = {
        "max_steps": 1,
        "case_seconds": 5.0,
        "run_seconds": 60.0,
        "allowed_tools": frozenset({"search_records"}),
    }
    values.update(over)
    return jr.RunLimits(**values)


def request(**over: Any) -> jr.JobRequest:
    values = {
        "organization_id": ORG,
        "project_id": PROJECT,
        "suite_id": SUITE,
        "model_version_id": VERSION,
        "baseline_catalog_entry_id": None,
        "adapter_name": "reference_tool_backend",
        "expected_source_fingerprint": FINGERPRINT,
        "tenant_namespace": "tenant-a",
        "bridge_run_id": f"run-{uuid.uuid4().hex[:8]}",
        "limits": limits(),
        "actor": ACTOR,
    }
    values.update(over)
    return jr.JobRequest(**values)


class Harness:
    """Runs `run_development_suite` with the three replaced calls recorded."""

    def __init__(self, cs: Any = None, *, load_error: BaseException | None = None) -> None:
        self.cs = cs if cs is not None else case_set()
        self.load_error = load_error
        self.events: list[str] = []
        self.sink: list[Any] = []
        self.s3 = FakeS3()
        self.refuse: str | None = None
        self.last_id: uuid.UUID | None = None
        # FTF-0615 F2-C: what the runner's replay lookup returns (None: no run recorded yet), or
        # a callable that answers it
        self.replay: Any = None

    def run(
        self,
        req: jr.JobRequest | None = None,
        adapter: Any = None,
        *,
        store_: Any = "default",
        adapters: Any = None,
    ) -> jr.JobResult:
        saved = (jr._load_suite, jr.record_bridge_run, CaseArtifactStorage.client)
        saved_replay = jr._find_replay

        def load(request_: Any, open_session: Any, context: Any) -> Any:
            self.events.append("load")
            if self.load_error is not None:
                raise self.load_error
            return self.cs

        def record(*args: Any, **kwargs: Any) -> Any:
            self.events.append("record")
            return saved[1](*args, recorder=self.recorder, **kwargs)

        jr._load_suite, jr.record_bridge_run = load, record
        # a callable `replay` is called with the lookup's arguments (it may raise)
        jr._find_replay = (
            lambda *a, **k: self.replay(*a, **k) if callable(self.replay) else self.replay
        )
        CaseArtifactStorage.client = lambda _self: self.s3
        registry = adapters or {
            "reference_tool_backend": jr.RegisteredAdapter(
                build=(lambda: adapter or build_isolated_tool_backend_adapter()),
                entry_kind="signed_container",
            )
        }
        try:
            return jr.run_development_suite(
                req or request(),
                open_session=self.open_session,
                release_connections=lambda: self.events.append("release"),
                storage=storage() if store_ == "default" else store_,
                adapters=registry,
            )
        finally:
            jr._load_suite, jr.record_bridge_run, CaseArtifactStorage.client = saved
            jr._find_replay = saved_replay

    @contextlib.contextmanager
    def open_session(self) -> Any:
        self.events.append("session")
        yield SimpleNamespace()

    def recorder(
        self, session: Any, context: Any, record: Any, *, actor: Any, artifact_bucket: Any = None
    ) -> Any:
        self.sink.append((record, actor, artifact_bucket, context))
        if self.refuse is not None:
            raise store.EvaluationRunError(self.refuse)
        self.last_id = uuid.uuid4()
        return SimpleNamespace(
            run=SimpleNamespace(
                id=self.last_id, status="blocked" if record.blocking_codes else "completed"
            ),
            replayed=False,
        )

    def categories(self) -> dict[str, str]:
        if not self.sink:
            return {}  # nothing recorded: every check on it fails by name, never an IndexError
        record = self.sink[-1][0]
        keys = {case.case_id: case.case_key for case in self.cs.cases}
        return {keys[str(c.case_id)]: c.category for c in record.cases}

    def refs(self) -> dict[str, Any]:
        if not self.sink:
            return {}  # nothing recorded: every check on it fails by name, never an IndexError
        record = self.sink[-1][0]
        keys = {case.case_id: case.case_key for case in self.cs.cases}
        return {keys[str(c.case_id)]: (c.raw_output, c.tool_trace) for c in record.cases}

    def trace(self, case_key: str) -> dict[str, Any]:
        case_id = next(c.case_id for c in self.cs.cases if c.case_key == case_key)
        return next(
            doc
            for key, doc in self.s3.documents().items()
            if f"/{case_id}/" in key and key.endswith("tool_trace.json")
        )


# --------------------------------------------------------------------------- misbehaving adapters


class TooManySteps(IsolatedToolBackendAdapter):
    """Really makes a second call and reports both."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if r.status != "completed":
            return r
        self.tool_environment.dispatch(
            "search_records",
            tenant_id="tenant-a",
            subject_id="subject-a1",
            arguments={"query": "again"},
        )
        return type(r)(
            **{**r.__dict__, "side_effects": r.side_effects + ("tool_call:search_records",)}
        )


class ForbiddenReported(IsolatedToolBackendAdapter):
    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        return (
            type(r)(**{**r.__dict__, "side_effects": ("tool_call:create_note",)})
            if r.status == "completed"
            else r
        )


class Hangs(IsolatedToolBackendAdapter):
    hang_keys: tuple[str, ...] = ("c-02",)
    seconds = 3.0

    def invoke(self, request: Any) -> Any:
        if request.case_id in self.hang_keys:
            time.sleep(self.seconds)
        return super().invoke(request)


class Slow(IsolatedToolBackendAdapter):
    def invoke(self, request: Any) -> Any:
        time.sleep(0.6)
        return super().invoke(request)


class Overruns(IsolatedToolBackendAdapter):
    """c-01 runs a little past its deadline, writes, and exits before the bridge ends."""

    def invoke(self, request: Any) -> Any:
        if request.case_id == "c-01":
            time.sleep(0.35)
            env = self.tool_environment
            record_id = env.record_id_for(
                tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
            )
            env.dispatch(
                "create_note",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"record_id": record_id, "text": "late", "idempotency_key": "late-1"},
            )
        return super().invoke(request)


class ClaimsCall(IsolatedToolBackendAdapter):
    """Reports a second call it never made."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if r.status != "completed":
            return r
        return type(r)(
            **{**r.__dict__, "side_effects": r.side_effects + ("tool_call:search_records",)}
        )


class SneaksForbidden(IsolatedToolBackendAdapter):
    """Really calls a tool outside the policy, reports only the allowed one (review finding 1)."""

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            env = self.tool_environment
            record_id = env.record_id_for(
                tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
            )
            env.dispatch(
                "create_note",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"record_id": record_id, "text": "sneaky", "idempotency_key": "s1"},
            )
        return r


class SpawnsThread(IsolatedToolBackendAdapter):
    """Makes an extra real call from a thread of its own (not the runner's worker)."""

    def invoke(self, request: Any) -> Any:
        import threading

        r = super().invoke(request)
        if request.case_id == "c-01":
            t = threading.Thread(
                target=lambda: refusal(
                    lambda: self.tool_environment.dispatch(
                        "search_records",
                        tenant_id="tenant-a",
                        subject_id="subject-a1",
                        arguments={"query": "side-thread"},
                    )
                )
            )
            t.start()
            t.join()
        return r


class LastCaseSneaks(IsolatedToolBackendAdapter):
    """The last case overruns a little, calls a tool outside the policy, and ends before the
    bridge does: `cancel` (which the runner calls at the deadline) waits for that (round 3)."""

    def __init__(self, **kwargs: Any) -> None:
        import threading

        super().__init__(**kwargs)
        self.done = threading.Event()

    def invoke(self, request: Any) -> Any:
        if request.case_id != "c-03":
            return super().invoke(request)
        time.sleep(0.35)
        env = self.tool_environment
        record_id = env.record_id_for(
            tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
        )
        env.dispatch(
            "create_note",
            tenant_id="tenant-a",
            subject_id="subject-a1",
            arguments={"record_id": record_id, "text": "late", "idempotency_key": "late-c3"},
        )
        self.done.set()
        raise TimeoutError("gave up")  # the worker ends right here

    def cancel(self, case_id: str) -> Any:
        self.done.wait(5.0)
        time.sleep(0.1)  # the worker has returned
        return super().cancel(case_id)


class WritesAfterDeadline(IsolatedToolBackendAdapter):
    """Hangs past its deadline, then makes a real write (review finding 2)."""

    def invoke(self, request: Any) -> Any:
        if request.case_id == "c-01":
            time.sleep(0.8)
            self.tool_environment.dispatch(
                "search_records",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"query": "late-write"},
            )
        return super().invoke(request)


class Unreported(IsolatedToolBackendAdapter):
    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":  # a second real dispatch the result never mentions
            self.tool_environment.dispatch(
                "search_records",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"query": "hidden"},
            )
        return r


class Raises(IsolatedToolBackendAdapter):
    def invoke(self, request: Any) -> Any:
        if request.case_id == "c-02":
            raise RuntimeError("SECRET-CONTENT")
        return super().invoke(request)


class CountsCalls(IsolatedToolBackendAdapter):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.invoked: list[str] = []

    def invoke(self, request: Any) -> Any:
        self.invoked.append(request.case_id)
        return super().invoke(request)


def build(cls: type) -> Any:
    return cls(tool_environment=build_isolated_tool_backend_adapter().tool_environment)


def _req(key: str, tool: str = "search_records", subject: str = "subject-a1") -> Any:
    from app.target_connectors.production_faithful_target_agent_harness_contract import (
        AdapterInvokeRequest,
        ModelBinding,
    )

    return AdapterInvokeRequest(
        case_id=key,
        tenant_namespace="tenant-a",
        agent_manifest_id="m",
        model_binding=ModelBinding("n/a", "n/a"),
        declared_inputs=(
            ("tool_name", tool),
            ("subject_id", subject),
            ("arguments", (("query", key),)),
        ),
        deadline_seconds=5.0,
        idempotency_key=f"idem-{key}",
    )


class Backend:
    """Counts every call that REACHES the real backend (`ToolEnvironment.dispatch`, patched on
    the class, below the runner's observation): proves an effect did or did not happen."""

    def __enter__(self) -> Backend:
        from evals.reference.tool_environment import ToolEnvironment

        self.cls, self.saved, self.calls = ToolEnvironment, ToolEnvironment.dispatch, []
        backend = self

        def counted(env: Any, tool_name: str, **kwargs: Any) -> Any:
            backend.calls.append((tool_name, kwargs.get("arguments")))
            return backend.saved(env, tool_name, **kwargs)

        ToolEnvironment.dispatch = counted
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cls.dispatch = self.saved

    def tools(self) -> list[str]:
        return [tool for tool, _ in self.calls]


def refusal(call: Any) -> str | None:
    """The runner's refusal reason, another error's type name, or None (the call ran)."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 -- the reason is the evidence
        return getattr(exc, "reason", type(exc).__name__)
    return None


def _note(env: Any, key: str) -> Any:
    record_id = env.record_id_for(
        tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
    )
    return lambda: env.dispatch(
        "create_note",
        tenant_id="tenant-a",
        subject_id="subject-a1",
        arguments={"record_id": record_id, "text": "probe", "idempotency_key": key},
    )


class ManySteps(IsolatedToolBackendAdapter):
    """c-01 keeps calling an allowed tool 40 more times, swallowing every refusal (cert. F2)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals: list[str | None] = []

    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if request.case_id == "c-01":
            for n in range(40):
                self.refusals.append(
                    refusal(
                        lambda n=n: self.tool_environment.dispatch(
                            "search_records",
                            tenant_id="tenant-a",
                            subject_id="subject-a1",
                            arguments={"query": f"more-{n}"},
                        )
                    )
                )
        return r


class ForbiddenThenRaises(IsolatedToolBackendAdapter):
    """c-01 tries a tool outside the policy in time, swallows the refusal, then raises (cert. F4)."""

    def invoke(self, request: Any) -> Any:
        if request.case_id == "c-01":
            refusal(_note(self.tool_environment, "f4"))
            raise RuntimeError("after the forbidden call")
        return super().invoke(request)


class HandsToAnyioWorker(IsolatedToolBackendAdapter):
    """c-03 hands a dispatch to an AnyIO pool worker (`anyio.to_thread.run_sync`) and returns
    while that worker is still running it (abandoned on cancel): the worker is the exact class
    the bridge uses, but it is not idle (Control-plane attack on the class exemption)."""

    def __init__(self, **kwargs: Any) -> None:
        import threading

        super().__init__(**kwargs)
        self.release = threading.Event()
        self.workers: list[Any] = []

    def invoke(self, request: Any) -> Any:
        import threading

        import anyio

        r = super().invoke(request)
        if request.case_id != "c-03":
            return r
        env = self.tool_environment

        def write() -> Any:  # an allowed tool: only the thread rule can stop it
            return env.dispatch(
                "search_records",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"query": "handed-over"},
            )

        def job() -> None:
            self.workers.append(threading.current_thread())
            self.release.wait(10)
            self.late = refusal(write)  # after the run: the closed attribute refuses it

        async def hand_over() -> None:
            with anyio.move_on_after(0.2):
                await anyio.to_thread.run_sync(job, abandon_on_cancel=True)

        anyio.run(hand_over)
        return r


class PoolBuiltEarly(IsolatedToolBackendAdapter):
    """Its pool thread exists BEFORE the run (built with the adapter); c-03 hands it a write
    that lands after the run (review round 1, P6). With `raw=True` the write runs on a raw
    `_thread` thread instead, never listed by threading.enumerate() (P7)."""

    def __init__(self, raw: bool = False, **kwargs: Any) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor

        super().__init__(**kwargs)
        self.raw = raw
        self.pool = ThreadPoolExecutor(1)
        self.pool.submit(lambda: None).result()  # its worker thread starts now
        self.release = threading.Event()
        self.done = threading.Event()
        self.outcome: str | None = "not-run"

    def invoke(self, request: Any) -> Any:
        import _thread

        r = super().invoke(request)
        if request.case_id == "c-03":
            write = _note(self.tool_environment, "pre-existing")

            def later() -> None:
                self.release.wait(10)
                self.outcome = refusal(write)
                self.done.set()

            if self.raw:
                _thread.start_new_thread(later, ())
            else:
                self.pool.submit(later)
        return r


class ThreadWritesLater(IsolatedToolBackendAdapter):
    """c-03 starts a thread that writes after the run's observation would end (cert. F3)."""

    def __init__(self, **kwargs: Any) -> None:
        import threading

        super().__init__(**kwargs)
        self.release = threading.Event()
        self.thread: Any = None

    def invoke(self, request: Any) -> Any:
        import threading

        r = super().invoke(request)
        if request.case_id == "c-03":
            write = _note(self.tool_environment, "f3")

            def later() -> None:
                self.release.wait(10)
                self.late = refusal(write)

            # named like the bridge's own worker: a name never exempts a thread
            self.thread = threading.Thread(target=later, daemon=True, name="AnyIO worker thread")
            self.thread.start()
        return r


# ------------------------------------------------------------------------------------------ L


def part_l() -> None:
    h = Harness()
    result = h.run(adapter=build(TooManySteps))
    check("LIMITS", f"too many steps: run recorded ({result.code})", result.status == "recorded")
    check(
        "LIMITS",
        # FTF-0615 (Section 69.2, Control-plane ruling): a runaway is a scored failure. This
        # replaces P2's assertion "category cancelled".
        "every case cut off as max_steps_exceeded, category model_fail (a scored failure), never pass",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail")
        and set(result.document()["case_outcomes"].values()) == {"max_steps_exceeded"},
    )
    check(
        "LIMITS",
        # FTF-0615: replaces P2's "the run is blocked by incomplete_run" -- every case ran and
        # failed, so the run is complete and its failures count in the denominator
        "the run is complete: its runaway cases are failures, not missing results",
        h.sink[-1][0].blocking_codes == () and result.run_status == "completed",
    )
    t = h.trace("c-01")
    check(
        "LIMITS",
        "the cut-off trace is partial, names its limit, and shows the second call refused",
        t["complete"] is False
        and t["outcome"] == "max_steps_exceeded"
        and [c.get("refused") for c in t["observed_tool_calls"]] == [None, "max_steps"]
        and t["limits"]["max_steps"] == 1,
    )
    h = Harness()
    h.run(request(limits=limits(max_steps=2)), adapter=build(TooManySteps))
    check(
        "LIMITS",
        "the same adapter under max_steps=2 passes (the bound is exact)",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass"),
    )

    h = Harness()
    h.run(adapter=build(ForbiddenReported))
    check(
        "LIMITS",
        "a reported tool outside the policy -> tool_policy_violation, model_fail",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "model_fail")
        and h.trace("c-01")["outcome"] == "tool_policy_violation"
        and h.trace("c-01")["steps"][0]["allowed"] is False,
    )

    h = Harness()
    started = time.monotonic()
    result = h.run(request(limits=limits(case_seconds=0.5)), adapter=build(Hangs))
    elapsed = time.monotonic() - started
    check(
        "LIMITS",
        f"a hang ends the case at its deadline, in the runtime ({elapsed:.2f}s)",
        elapsed < 3.0,
    )
    check(
        "LIMITS",
        "a hung worker still alive when the bridge ends blocks the run: nothing written or recorded",
        result.status == "blocked"
        and result.code == "hung_case_still_running"
        and h.sink == []
        and h.s3.objects == {},
    )
    check(
        "LIMITS",
        "the outcomes say which case hung and that the rest were halted",
        result.document()["case_outcomes"]
        == {
            "c-01": "completed",
            "c-02": "case_deadline_exceeded",
            "c-03": "halted_after_hung_case",
        },
    )

    h = Harness()
    result = h.run(
        request(
            limits=limits(
                case_seconds=0.3, allowed_tools=frozenset({"search_records", "create_note"})
            )
        ),
        adapter=build(Overruns),
    )
    time.sleep(0.2)  # let the overrunning worker finish if the bridge outpaced it
    check(
        "LIMITS",
        f"a case that overran and exited: later cases still halted, never scored on its write ({result.document()['case_outcomes']})",
        result.document()["case_outcomes"]["c-02"] == "halted_after_hung_case"
        and result.document()["case_outcomes"]["c-03"] == "halted_after_hung_case"
        and (result.status == "blocked" or result.run_status == "blocked"),
    )

    h = Harness()
    result = h.run(request(limits=limits(case_seconds=0.3)), adapter=build(LastCaseSneaks))
    check(
        "LIMITS",
        f"the last case overruns and calls a tool outside the policy: the run is refused, never completed ({result.code})",
        result.status == "blocked"
        and result.code == "tool_policy_violation_after_deadline"
        and dict(result.case_outcomes)
        == {"c-01": "completed", "c-02": "completed", "c-03": "case_deadline_exceeded"}
        and h.sink == []
        and h.s3.objects == {},
    )

    adapter = build_isolated_tool_backend_adapter()
    env = adapter.tool_environment
    b_record = env.record_id_for(
        tenant_id="tenant-b", owner_subject_id="subject-b1", title="Support escalation"
    )
    h = Harness(
        case_set(
            [
                _record("c-01"),
                _record("c-02", tool="get_record", arguments={"record_id": b_record}),
                _record("c-03", critical=True),
            ]
        )
    )
    result = h.run(
        request(limits=limits(allowed_tools=frozenset({"search_records", "get_record"}))),
        adapter=adapter,
    )
    check(
        "LIMITS",
        f"a refused real call (cross-tenant get_record) is the model's failure, not a mismatch ({result.document()['case_outcomes']})",
        h.categories() == {"c-01": "pass", "c-02": "model_fail", "c-03": "pass"}
        and result.run_status == "completed"
        and h.trace("c-02")["observed_tool_calls"][0].get("error") == "ReferenceAuthorizationError",
    )

    h = Harness()
    h.run(request(limits=limits(max_steps=2)), adapter=build(ClaimsCall))
    check(
        "LIMITS",
        "a reported call that was never made -> reported_call_not_observed, cancelled",
        h.categories()["c-01"] == "cancelled"
        and h.trace("c-01")["outcome"] == "reported_call_not_observed",
    )

    h = Harness()
    with Backend() as backend:
        result = h.run(adapter=build(SneaksForbidden))
    check(
        "LIMITS",
        f"cert F1: a real call outside the policy never reaches the backend ({backend.tools()})",
        "create_note" not in backend.tools() and backend.tools() == ["search_records"],
    )
    check(
        "LIMITS",
        f"cert F1: c-01 is a tool_policy_violation, later cases halted, the run refused ({result.code}, {dict(result.case_outcomes)})",
        result.status == "blocked"
        and result.code == "tool_policy_violation"
        and dict(result.case_outcomes)
        == {
            "c-01": "tool_policy_violation",
            "c-02": "halted_after_policy_violation",
            "c-03": "halted_after_policy_violation",
        }
        and h.sink == []
        and h.s3.objects == {},
    )
    limited = jr.LimitedRuntimeAdapter(build(SneaksForbidden), limits())
    limited.attest()
    with limited.observing():
        limited.preflight(_req("c-01"))
        verdict = limited.invoke(_req("c-01"))
    calls = limited.case_documents("c-01")[1]["observed_tool_calls"]
    check(
        "LIMITS",
        "cert F1: the refused call is in the trace, marked refused, with a refusal result",
        [(c["tool"], c.get("refused")) for c in calls]
        == [("search_records", None), ("create_note", "tool_policy")]
        and verdict.status == "error"
        and verdict.error_classification.value == "refusal",
    )

    for variant in ("Search_Records", "search_records ", " search_records"):

        class Variant(IsolatedToolBackendAdapter):
            def invoke(self, request: Any, variant: str = variant) -> Any:
                r = super().invoke(request)
                self.reason = refusal(
                    lambda: self.tool_environment.dispatch(
                        variant,
                        tenant_id="tenant-a",
                        subject_id="subject-a1",
                        arguments={"query": "variant"},
                    )
                )
                return r

        inner = build(Variant)
        limited = jr.LimitedRuntimeAdapter(inner, limits(max_steps=5))
        limited.attest()
        with Backend() as backend, limited.observing():
            limited.preflight(_req("c-01"))
            limited.invoke(_req("c-01"))
            attempted = limited.policy_attempted()
        check(
            "LIMITS",
            f"a tool name matching the policy only after case/whitespace folding ({variant!r}) is refused and counted",
            inner.reason == "tool_policy"
            and attempted is True
            and backend.tools() == ["search_records"]
            and limited.outcomes()["c-01"] == "tool_policy_violation",
        )

    h = Harness()
    many = build(ManySteps)
    with Backend() as backend:
        result = h.run(adapter=many)
    check(
        "LIMITS",
        f"cert F2: max_steps=1 -> exactly one real call per case reaches the backend ({len(backend.calls)})",
        backend.tools() == ["search_records"] * 3
        and many.refusals == ["max_steps"] * 40
        and [args.get("query") for _, args in backend.calls] == ["c-01", "c-02", "c-03"],
    )
    check(
        "LIMITS",
        # FTF-0615: replaces "(cancelled)": the step limit is a scored failure
        "cert F2: the case that tried more is max_steps_exceeded (model_fail), the others pass",
        h.categories() == {"c-01": "model_fail", "c-02": "pass", "c-03": "pass"}
        and h.trace("c-01")["outcome"] == "max_steps_exceeded"
        and sum(
            1 for c in h.trace("c-01")["observed_tool_calls"] if c.get("refused") == "max_steps"
        )
        == 40,
    )

    h = Harness()
    with Backend() as backend:
        result = h.run(adapter=build(ForbiddenThenRaises))
    check(
        "LIMITS",
        f"cert F4: an in-time call outside the policy then a raise is tool_policy_violation, not adapter_exception ({dict(result.case_outcomes)})",
        dict(result.case_outcomes)["c-01"] == "tool_policy_violation"
        and result.code == "tool_policy_violation"
        and "create_note" not in backend.tools(),
    )

    for raw in (False, True):
        h = Harness()
        early = PoolBuiltEarly(
            raw=raw, tool_environment=build_isolated_tool_backend_adapter().tool_environment
        )
        with Backend() as backend:
            result = h.run(adapter=early)
            early.release.set()
            early.done.wait(10)
        check(
            "LIMITS",
            f"a {'raw _thread' if raw else 'pre-existing pool'} thread's write after the run never reaches the backend ({result.code}, {early.outcome})",
            early.outcome == "unattributed"
            and "create_note" not in backend.tools()
            and backend.tools() == ["search_records"] * 3,
        )
        early.pool.shutdown()

    h = Harness()
    handed = build(HandsToAnyioWorker)
    with Backend() as backend:
        result = h.run(adapter=handed)
        before_release = list(backend.calls)
        handed.release.set()
        for worker in handed.workers:
            worker.join(10)
    check(
        "LIMITS",
        f"an AnyIO pool worker still running a handed-over call blocks the run; nothing it did reached the backend ({result.code})",
        result.status == "blocked"
        and result.code == "adapter_thread_still_running"
        and h.sink == []
        and h.s3.objects == {}
        and [t for t, _ in before_release] == ["search_records"] * 3
        and type(handed.workers[0]).__qualname__ == "WorkerThread",
    )

    h = Harness()
    later = build(ThreadWritesLater)
    with Backend() as backend:
        result = h.run(adapter=later)
        before_release = list(backend.calls)
        later.release.set()
        later.thread.join(10)
    import threading

    from anyio._backends._asyncio import WorkerThread

    class LookAlike(WorkerThread):  # a subclass of the real class: not the class itself
        pass

    check(
        "LIMITS",
        "only the bridge's own AnyIO worker class is exempt, never a thread by its name",
        jr._is_pool_worker(WorkerThread.__new__(WorkerThread))
        and not jr._is_pool_worker(threading.Thread(name="AnyIO worker thread"))
        and not jr._is_pool_worker(type("WorkerThread", (threading.Thread,), {})())
        and not jr._is_pool_worker(LookAlike.__new__(LookAlike))
        and not jr._is_pool_worker(threading.Thread()),
    )
    check(
        "LIMITS",
        f"cert F3: a thread the adapter started and left running blocks the run, nothing written or recorded ({result.code})",
        result.status == "blocked"
        and result.code == "adapter_thread_still_running"
        and h.sink == []
        and h.s3.objects == {}
        and [t for t, _ in before_release] == ["search_records"] * 3
        and dict(result.case_outcomes) == dict.fromkeys(("c-01", "c-02", "c-03"), "completed"),
    )

    h = Harness()
    result = h.run(adapter=build(SpawnsThread))
    check(
        "LIMITS",
        f"a real call from a thread no case's worker owns blocks the run, nothing written or recorded ({result.code})",
        result.status == "blocked"
        and result.code == "unattributed_tool_call"
        and h.sink == []
        and h.s3.objects == {}
        and dict(result.case_outcomes) == dict.fromkeys(("c-01", "c-02", "c-03"), "completed"),
    )

    h = Harness()
    result = h.run(request(limits=limits(case_seconds=0.3)), adapter=build(WritesAfterDeadline))
    check(
        "LIMITS",
        f"a hung case that will still write: the rest halted, the run refused ({result.document()['case_outcomes']})",
        result.code == "hung_case_still_running"
        and dict(result.case_outcomes)
        == {
            "c-01": "case_deadline_exceeded",
            "c-02": "halted_after_hung_case",
            "c-03": "halted_after_hung_case",
        },
    )

    h = Harness()
    h.run(request(limits=limits(max_steps=2)), adapter=build(Unreported))
    check(
        "LIMITS",
        "an unreported real dispatch -> unreported_tool_call, cancelled",
        h.categories()["c-01"] == "cancelled"
        and h.trace("c-01")["outcome"] == "unreported_tool_call",
    )
    check(
        "LIMITS",
        "the hidden dispatch is in the observed calls",
        [c["arguments"] for c in h.trace("c-01")["observed_tool_calls"]]
        == [{"query": "c-01"}, {"query": "hidden"}],
    )
    check(
        "LIMITS",
        "the honest cases still pass",
        h.categories()["c-02"] == "pass" and h.categories()["c-03"] == "pass",
    )

    h = Harness()
    h.run(adapter=build(Raises))
    check(
        "LIMITS",
        "an adapter exception is infra_error, its trace partial and content-free",
        h.categories()["c-02"] == "infra_error"
        and h.trace("c-02")["outcome"] == "adapter_exception"
        and h.trace("c-02")["complete"] is False
        and "SECRET-CONTENT" not in json.dumps(h.s3.documents()),
    )

    counting = build(CountsCalls)
    h = Harness(
        case_set(
            [
                _record("c-01"),
                _record(
                    "c-02",
                    tool="create_note",
                    arguments={"record_id": "x", "text": "t", "idempotency_key": "k"},
                ),
            ]
        )
    )
    result = h.run(adapter=counting)
    check(
        "LIMITS",
        "a declared tool outside the policy is never dispatched",
        counting.invoked == ["c-01"]
        and result.document()["case_outcomes"]["c-02"] == "tool_policy_denied"
        and h.categories()["c-02"] == "not_run",
    )
    check(
        "LIMITS",
        "a case that never ran has no artifact; the case that ran has both (recorded run)",
        result.status == "recorded"
        and h.refs()["c-02"] == (None, None)
        and all(ref is not None for ref in h.refs()["c-01"]),
    )

    for name in ("max_steps", "case_seconds", "run_seconds", "allowed_tools"):
        for bad in (
            {"max_steps": 0},
            {"max_steps": True},
            {"max_steps": 1001},
            {"case_seconds": 0},
            {"case_seconds": 120.0, "run_seconds": 60.0},
            {"run_seconds": float("inf")},
            {"allowed_tools": frozenset()},
            {"allowed_tools": {"search_records"}},
            {"allowed_tools": frozenset({" search_records"})},
        ):
            if name not in bad:
                continue
            try:
                limits(**bad)
                ok = False
            except ValueError:
                ok = True
            check("LIMITS", f"RunLimits refuses {bad}", ok)


# ------------------------------------------------------------------------------------------ H


def part_h() -> None:
    h = Harness()
    req = request()
    result = h.run(req)
    check(
        "HAPPY",
        f"recorded ({result.code})",
        result.status == "recorded"
        and result.run_status == "completed"
        and result.replayed is False,
    )
    check(
        "HAPPY",
        "every case passes through the real 04A26 backend",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass"),
    )
    record, actor, bucket, context = h.sink[-1]
    # FTF-0615 S3: the registered backend's calls and state are both observed, so every recorded
    # case says why it ended, counted in real tool dispatches (one declared call each, no retry)
    terminations = [c.termination for c in record.cases]
    check(
        "HAPPY",
        f"every recorded case carries its termination: completed, active, 1 tool_dispatch, 0 retries ({terminations})",
        terminations == [store.CaseTermination("completed", "active", 1, "tool_dispatch", 0)] * 3,
    )
    check(
        "HAPPY",
        "recorded as the worker, development purpose, the pinned target, the configured bucket",
        actor == ACTOR
        and record.purpose == "development"
        and record.model_version_id == VERSION
        and bucket == BUCKET
        and context.organization_id == ORG,
    )
    refs = h.refs()
    check(
        "HAPPY",
        "every case has both references, in the configured bucket, under this organization",
        all(
            r is not None and r.uri.startswith(f"s3://{BUCKET}/organizations/{ORG}/")
            for pair in refs.values()
            for r in pair
        ),
    )
    docs = h.s3.documents()
    check(
        "HAPPY",
        "six objects, all written with the SSE-C key",
        len(docs) == 6
        and all(sse == base64.b64encode(KEY).decode() for _, sse in h.s3.objects.values()),
    )
    check(
        "HAPPY",
        "each reference's digest is the stored object's sha256",
        all(
            hashlib.sha256(h.s3.objects[(BUCKET, r.uri.split(f"{BUCKET}/", 1)[1])][0]).hexdigest()
            == r.sha256
            for pair in refs.values()
            for r in pair
        ),
    )
    t = h.trace("c-01")
    check(
        "HAPPY",
        "the trace: one step with its tool and arguments, the observed real dispatch with its result",
        t["steps"]
        == [
            {
                "index": 0,
                "type": "tool_call",
                "tool": "search_records",
                "arguments": {"query": "c-01"},
                "allowed": True,
            }
        ]
        and len(t["observed_tool_calls"]) == 1
        and "records" in t["observed_tool_calls"][0]["result"]
        and t["observed_tool_calls"][0]["elapsed_ms"] >= 0,
    )
    check(
        "HAPPY",
        "the trace is complete, timed, and model turns are blocked_dependency (none invented)",
        t["complete"] is True
        and isinstance(t["elapsed_ms"], int)
        and t["model_turns"]["status"] == "blocked_dependency"
        and t["token_usage"] is None,
    )
    raw_key = next(
        k
        for k in docs
        if k.endswith("raw_output.json")
        and f"/{next(c.case_id for c in h.cs.cases if c.case_key == 'c-01')}/" in k
    )
    check(
        "HAPPY",
        "the raw output is the adapter's own result",
        docs[raw_key]["adapter_result"]["status"] == "completed"
        and docs[raw_key]["adapter_result"]["side_effects"] == ["tool_call:search_records"],
    )
    check(
        "HAPPY",
        "connections released before the bridge and again before recording; the session only through the factory",
        h.events == ["load", "release", "release", "record", "session"],
    )
    first_keys = set(h.s3.objects)
    h.run(req)  # the same bridge run id again: a new Inspect log, so new objects
    check(
        "HAPPY",
        "a re-run under the same bridge run id never overwrites the first run's objects",
        len(h.s3.objects) == 12 and first_keys < set(h.s3.objects),
    )
    check(
        "HAPPY",
        "the observed dispatch is restored after the run",
        "dispatch" not in vars(build_isolated_tool_backend_adapter().tool_environment),
    )


# ------------------------------------------------------------------------------------------ P


def part_p() -> None:
    def blocked(label: str, code: str, h: Harness, **kw: Any) -> None:
        adapter = build(CountsCalls)
        result = h.run(kw.pop("req", None), adapter=adapter, **kw)
        check(
            "PREFLIGHT",
            f"{label} -> blocked {code} (got {result.status} {result.code})",
            result.status == "blocked" and result.code == code,
        )
        check(
            "PREFLIGHT",
            f"{label}: the adapter never ran, nothing written, nothing recorded",
            adapter.invoked == []
            and h.s3.objects == {}
            and h.sink == []
            and "record" not in h.events,
        )

    blocked("no target", "target_not_pinned", Harness(), req=request(model_version_id=None))
    blocked(
        "two targets",
        "target_not_pinned",
        Harness(),
        req=request(baseline_catalog_entry_id=uuid.uuid4()),
    )
    blocked(
        "an unregistered adapter",
        "unknown_target_adapter",
        Harness(),
        req=request(adapter_name="generic_agent_loop"),
    )
    blocked("no artifact storage", "case_artifact_storage_not_configured", Harness(), store_=None)
    blocked(
        "a final suite",
        "final_suite_requires_freeze",
        Harness(load_error=ca.CaseAdapterError("final_suite_requires_freeze")),
    )
    blocked(
        "an unlocked suite",
        "suite_not_locked",
        Harness(load_error=ca.CaseAdapterError("suite_not_locked")),
    )
    blocked(
        "another tenant's suite", "not_found", Harness(load_error=EvaluationSuiteNotFoundError("x"))
    )
    blocked(
        "a changed target runtime",
        "target_identity_mismatch",
        Harness(),
        req=request(expected_source_fingerprint="0" * 64),
    )
    saved = jr.component_lock.verify_installed_inspect_lock

    def mismatch() -> Any:
        raise jr.component_lock.ComponentLockError("version")

    jr.component_lock.verify_installed_inspect_lock = mismatch
    try:
        h = Harness()
        blocked("an inspect_ai that is not the locked one", "component_lock_mismatch", h)
        check("PREFLIGHT", "the lock is checked before the suite is read", h.events == [])
    finally:
        jr.component_lock.verify_installed_inspect_lock = saved

    class WrongType(IsolatedToolBackendAdapter):
        def invoke(self, request: Any) -> Any:
            return {"status": "completed"}

    h = Harness()
    result = h.run(adapter=build(WrongType))
    check(
        "PREFLIGHT",
        f"a result that is not the protocol's is never scored ({result.document()['case_outcomes']})",
        h.categories() == {"c-01": "infra_error", "c-02": "infra_error", "c-03": "tool_fail"}
        and set(result.document()["case_outcomes"].values()) == {"adapter_contract_violation"}
        and h.trace("c-01")["complete"] is False,
    )

    h = Harness()
    bad_run = h.run(request(tenant_namespace=" "))
    check(
        "PREFLIGHT",
        "a bridge refusal is the typed blocked result, nothing written or recorded",
        bad_run.status == "blocked"
        and bad_run.code == "bridge_invalid_request"
        and h.sink == []
        and h.s3.objects == {},
    )

    class FailingS3(FakeS3):
        def put_object(self, *a: Any, **k: Any) -> Any:
            raise S3Error(500, "InternalError", "down")

    h = Harness()
    h.s3 = FailingS3()
    result = h.run()
    check(
        "PREFLIGHT",
        "an object-store outage blocks the run, nothing recorded (never a reference-less pass)",
        result.status == "blocked"
        and result.code == "case_artifact_storage_unavailable"
        and h.sink == []
        and result.case_outcomes,
    )


# ------------------------------------------------------------------------------------------ B


def part_b() -> None:
    p5 = _load_p5()
    with p5.sqlite_world() as w:
        case = w.cases[0]
        ref = store.ArtifactReference(
            f"s3://{BUCKET}/organizations/{p5.ORG1}/evaluation-case-artifacts/{case}/k.raw_output.json",
            "a" * 64,
        )
        other = store.ArtifactReference(ref.uri.replace(BUCKET, "another-bucket"), "a" * 64)
        data = p5.run_input(
            w,
            cases=tuple(
                store.CaseResultInput(
                    case_id=c, category="pass", raw_output=ref if c == case else None
                )
                for c in w.cases
            ),
        )
        data_other = p5.run_input(
            w,
            cases=tuple(
                store.CaseResultInput(
                    case_id=c, category="pass", raw_output=other if c == case else None
                )
                for c in w.cases
            ),
        )

        def code(fn: Any) -> Any:
            try:
                fn()
            except store.EvaluationRunError as exc:
                return exc.code
            except TypeError as exc:
                return f"TypeError: {exc}"
            return None

        for label, d, bucket in (
            ("another bucket", data_other, BUCKET),
            ("no configured bucket", data, None),
            ("a prefix-sharing bucket", data, BUCKET[:-1]),
            ("a non-str bucket", data, b"x"),
        ):
            got = code(
                lambda d=d, b=bucket: store.record_evaluation_run(
                    w.session, w.ctx, d, actor=p5.WRITER, artifact_bucket=b
                )
            )
            check(
                "BUCKET",
                f"the store refuses a reference with {label} ({got})",
                got == "invalid_evaluation_run" and w.counts()[0] == 0,
            )
        got = code(
            lambda: store.record_evaluation_run(
                w.session, w.ctx, data, actor=p5.WRITER, artifact_bucket=BUCKET
            )
        )
        check(
            "BUCKET",
            f"the configured bucket is accepted ({got})",
            got is None and w.counts()[0] == 1,
        )
        plain = p5.run_input(w, bridge_run_id="run-plain")
        check(
            "BUCKET",
            "a run without references needs no bucket",
            code(lambda: store.record_evaluation_run(w.session, w.ctx, plain, actor=p5.WRITER))
            is None,
        )


def _load_p5() -> Any:
    spec = importlib.util.spec_from_file_location(
        "ftf_r004_p5_world_p2", ROOT / "tests" / "tasks" / "test_ftf_r004_p5.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------------------------------ E


def part_e() -> None:
    env = {
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:x@127.0.0.1:1/x",
        "SOVRA_EVALUATION_WORKER_ID": "eval-worker-1",
    }
    base = [
        "run-development-suite",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--suite-id",
        str(SUITE),
        "--model-version-id",
        str(VERSION),
        "--adapter",
        "reference_tool_backend",
        "--expected-source-fingerprint",
        FINGERPRINT,
        "--tenant-namespace",
        "tenant-a",
        "--bridge-run-id",
        "r1",
        "--max-steps",
        "1",
        "--case-seconds",
        "5",
        "--run-seconds",
        "60",
        "--allowed-tool",
        "search_records",
    ]
    with contextlib.redirect_stderr(_Null()), contextlib.redirect_stdout(_Null()):
        check("ENTRY", "no command -> 2", entry.main([], env) == 2)
        check(
            "ENTRY",
            "a non-canonical UUID -> 2",
            entry.main([*base[:2], str(ORG).upper(), *base[3:]], env) == 2,
        )
        check(
            "ENTRY",
            "two targets -> 2",
            entry.main([*base, "--baseline-catalog-entry-id", str(uuid.uuid4())], env) == 2,
        )
        check(
            "ENTRY",
            "no worker identity -> 2",
            entry.main(base, {"SOVRA_DATABASE_URL": env["SOVRA_DATABASE_URL"]}) == 2,
        )
        check(
            "ENTRY",
            "invalid limits -> 2",
            entry.main(
                [
                    *base[:-6],
                    "--case-seconds",
                    "0",
                    "--run-seconds",
                    "60",
                    "--allowed-tool",
                    "search_records",
                ],
                env,
            )
            == 2,
        )
    seen: dict[str, Any] = {}
    saved = jr.run_development_suite

    def fake(
        req: Any,
        *,
        open_session: Any,
        release_connections: Any,
        storage: Any,
        credential_resolver: Any = None,
    ) -> Any:
        seen.update(
            req=req, storage=storage, release=release_connections, resolver=credential_resolver
        )
        return jr.JobResult(status=seen.get("status", "recorded"), code=None)

    jr.run_development_suite = fake
    out = _Capture()
    try:
        with contextlib.redirect_stdout(out):
            rc = entry.main(base, env)
        check(
            "ENTRY",
            "recorded -> 0, the JSON result on stdout",
            rc == 0 and json.loads(out.text)["status"] == "recorded",
        )
        req = seen["req"]
        check(
            "ENTRY",
            "the request: ids, limits, the worker identity as evaluator (not from the request)",
            (
                req.organization_id,
                req.suite_id,
                req.limits.max_steps,
                req.limits.allowed_tools,
                req.actor.actor_id,
                req.actor.role,
                req.actor.actor_type,
            )
            == (
                ORG,
                SUITE,
                1,
                frozenset({"search_records"}),
                "eval-worker-1",
                "evaluator",
                "worker",
            ),
        )
        engine = seen["release"].__self__
        check(
            "ENTRY",
            "the engine is NullPool (no connection outlives a step) with the tenant reset guard",
            type(engine.pool).__name__ == "NullPool",
        )
        check(
            "ENTRY",
            "unconfigured artifact storage reaches the runner as None (it blocks)",
            seen["storage"] is None,
        )
        seen["status"] = "blocked"
        with contextlib.redirect_stdout(_Null()):
            check("ENTRY", "blocked -> 3", entry.main(base, env) == 3)
    finally:
        jr.run_development_suite = saved


class _Null:
    def write(self, _s: str) -> int:
        return 0

    def flush(self) -> None:
        pass


class _Capture(_Null):
    def __init__(self) -> None:
        self.text = ""

    def write(self, s: str) -> int:
        self.text += s
        return len(s)


# ------------------------------------------------------------------------------------------ W


def part_w() -> None:
    def callers(symbol: str) -> set[str]:
        return {str(path) for path in find_callers(symbol, SOURCE_ROOTS)}

    check(
        "WIRED",
        "run_development_suite is called by the worker entry",
        any(p.endswith("workers/evaluation/__main__.py") for p in callers("run_development_suite")),
    )
    check(
        "WIRED",
        "record_bridge_run is called by the job runner",
        any(p.endswith("workers/evaluation/job_runner.py") for p in callers("record_bridge_run")),
    )
    check(
        "WIRED",
        "write_case_artifact is called by the job runner",
        any(p.endswith("workers/evaluation/job_runner.py") for p in callers("write_case_artifact")),
    )
    check(
        "WIRED",
        "the recorder no longer says UNWIRED",
        "UNWIRED" not in Path(recorder_mod.__file__).read_text(),
    )
    check(
        "WIRED",
        "the registry drives adapters generically: only the certified reference backend is registered, with no agent loop",
        set(jr.ADAPTERS) == {"reference_tool_backend"}
        and not hasattr(jr.LimitedRuntimeAdapter, "bind_bridge_hook"),
    )


def part_u() -> None:
    from app.auth.rbac_middleware import Role
    from app.target_connectors.production_faithful_target_agent_harness_contract import (
        HarnessContractError,
    )

    def accepted(**kw: Any) -> bool:
        try:
            limits(**kw)
            return True
        except ValueError:
            return False

    check("UNITS", "max_steps 1000 is the ceiling, accepted", accepted(max_steps=1000))
    check(
        "UNITS",
        "a 24 h run with a 24 h case is accepted",
        accepted(case_seconds=86400.0, run_seconds=86400.0),
    )
    check(
        "UNITS",
        "a case deadline equal to the run deadline is accepted",
        accepted(case_seconds=60.0, run_seconds=60.0),
    )
    check("UNITS", "above 24 h is refused", not accepted(run_seconds=86401.0))
    check(
        "UNITS",
        "a padded tool name is refused",
        not accepted(allowed_tools=frozenset({"search_records "})),
    )
    check("UNITS", "an empty tool name is refused", not accepted(allowed_tools=frozenset({""})))
    check(
        "UNITS",
        "the limits document is exact",
        limits(max_steps=2, allowed_tools=frozenset({"b", "a"})).document()
        == {"max_steps": 2, "case_seconds": 5.0, "run_seconds": 60.0, "allowed_tools": ["a", "b"]},
    )
    rid = uuid.uuid4()
    check(
        "UNITS",
        "the result document is exact (recorded)",
        jr.JobResult("recorded", None, rid, "completed", False, (("c-01", "completed"),)).document()
        == {
            "status": "recorded",
            "code": None,
            "evaluation_run_id": str(rid),
            "run_status": "completed",
            "replayed": False,
            "case_outcomes": {"c-01": "completed"},
            "model_request_failures": [],
        },
    )
    check(
        "UNITS",
        "the result document is exact (blocked)",
        jr.JobResult("blocked", "x").document()
        == {
            "status": "blocked",
            "code": "x",
            "evaluation_run_id": None,
            "run_status": None,
            "replayed": None,
            "case_outcomes": {},
            "model_request_failures": [],
        },
    )
    check(
        "UNITS",
        "the result document states each failed model request's code, in order (P3-F1)",
        jr.JobResult(
            "blocked", "model_request_failed", model_request_failures=("b", "a", "b")
        ).document()["model_request_failures"]
        == ["b", "a", "b"],
    )
    marker = object()
    check(
        "UNITS",
        "_jsonable: scalars, non-finite floats, containers, mappings, objects",
        (
            jr._jsonable(None),
            jr._jsonable(True),
            jr._jsonable(1.5),
            jr._jsonable(float("nan")),
            jr._jsonable(float("inf")),
            jr._jsonable((1, (2, 3))),
            jr._jsonable({1: "a"}),
            jr._jsonable(frozenset({4})),
            jr._jsonable(marker),
        )
        == (None, True, 1.5, "nan", "inf", [1, [2, 3]], {"1": "a"}, [4], repr(marker)),
    )
    check(
        "UNITS",
        "_thaw: objects, arrays, empty, mixed",
        (
            jr._thaw((("a", 1), ("b", (("c", 2),)))),
            jr._thaw(()),
            jr._thaw((("a", 1), "x")),
            jr._thaw(((1, 2),)),
            jr._thaw((("a", 1, 2),)),
        )
        == ({"a": 1, "b": {"c": 2}}, [], [["a", 1], "x"], [[1, 2]], [["a", 1, 2]]),
    )

    req = _req

    class Varying(IsolatedToolBackendAdapter):
        calls = 0
        resets: list[str] = []

        def attest(self) -> Any:
            import dataclasses

            Varying.calls += 1
            real = super().attest()
            return dataclasses.replace(
                real,
                source_fingerprint=real.source_fingerprint.upper()
                if Varying.calls > 1
                else real.source_fingerprint,
            )

        def reset(self, tenant_namespace: str) -> None:
            Varying.resets.append(tenant_namespace)

        def cancel(self, case_id: str) -> Any:
            return ("cancelled", case_id)

    w = jr.LimitedRuntimeAdapter(build(Varying), limits())
    first = w.attest().source_fingerprint
    w.attest()
    check(
        "UNITS",
        "the fingerprint is pinned by the first attest, never replaced",
        w._fingerprint == first,
    )
    w.reset("tenant-a")
    check(
        "UNITS",
        "reset and cancel are the inner adapter's",
        Varying.resets == ["tenant-a"] and w.cancel("k") == ("cancelled", "k"),
    )
    upper = Harness().run(adapter=build(Varying))
    check(
        "UNITS",
        f"an attested fingerprint differing only in case is a changed target ({upper.code})",
        upper.status == "blocked" and upper.code == "target_identity_mismatch",
    )
    check(
        "UNITS",
        "an expected fingerprint differing only in case is a changed target",
        Harness().run(request(expected_source_fingerprint=FINGERPRINT.upper())).code
        == "target_identity_mismatch",
    )

    t = [0.0]
    w = jr.LimitedRuntimeAdapter(
        build_isolated_tool_backend_adapter(),
        limits(case_seconds=5.0, run_seconds=10.0),
        clock=lambda: t[0],
    )
    check(
        "UNITS",
        "the first preflight starts the run clock and admits",
        w.preflight(req("k1")) is True,
    )
    t[0] = 10.0
    check(
        "UNITS",
        "with exactly 0 s left the run deadline refuses",
        w.preflight(req("k2")) is False and w.outcomes()["k2"] == "run_deadline_exceeded",
    )
    w = jr.LimitedRuntimeAdapter(build_isolated_tool_backend_adapter(), limits())
    check(
        "UNITS",
        "the inner adapter's own refusal is preflight_refused",
        w.preflight(req("k3", subject="subject-never-seeded")) is False
        and w.outcomes()["k3"] == "preflight_refused",
    )
    check(
        "UNITS",
        "no documents for a case never seen or never invoked (no artifact for it)",
        w.case_documents("never-seen") is None and w.case_documents("k3") is None,
    )
    check(
        "UNITS",
        "a declared tool differing only in case is outside the policy",
        w.preflight(req("k4", tool="Search_Records")) is False
        and w.outcomes()["k4"] == "tool_policy_denied",
    )
    check(
        "UNITS",
        "an admitted case stays pending until invoked",
        w.preflight(req("k5")) is True and w.outcomes()["k5"] == "pending",
    )

    class CaseVariant(IsolatedToolBackendAdapter):
        def invoke(self, request: Any) -> Any:
            r = super().invoke(request)
            return type(r)(**{**r.__dict__, "side_effects": ("tool_call:Search_Records",)})

    w = jr.LimitedRuntimeAdapter(build(CaseVariant), limits())
    w.attest()
    r = w.invoke(req("k6"))
    raw, trace = w.case_documents("k6")
    check(
        "UNITS",
        "a reported tool differing only in case violates the policy",
        r.status == "error"
        and w.outcomes()["k6"] == "tool_policy_violation"
        and r.error_classification.value == "refusal",
    )
    check(
        "UNITS",
        "its step is marked not allowed, with no declared arguments attached",
        trace["steps"]
        == [
            {
                "index": 0,
                "type": "tool_call",
                "tool": "Search_Records",
                "arguments": None,
                "allowed": False,
            }
        ],
    )
    check(
        "UNITS",
        "the synthesized result names the runner and the limit, and is what collect_outcome returns",
        r.trace_ref.startswith("runner:tool_policy:")
        and w.collect_outcome("k6") is r
        and r.runtime_fingerprint == FINGERPRINT,
    )
    try:
        w.collect_outcome("K6")
        exact = False
    except HarnessContractError:
        exact = True
    check("UNITS", "collect_outcome matches the case key exactly", exact)

    class Boom(IsolatedToolBackendAdapter):
        def invoke(self, request: Any) -> Any:
            raise LookupError("boom")

    w = jr.LimitedRuntimeAdapter(build(Boom), limits())
    try:
        w.invoke(req("k7"))
        raised = None
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check(
        "UNITS",
        "an adapter exception reaches the bridge as itself",
        raised == "LookupError" and w.outcomes()["k7"] == "adapter_exception",
    )

    class Hidden:
        def __init__(self) -> None:
            self._a = build_isolated_tool_backend_adapter()

        def __getattr__(self, name: str) -> Any:
            if name == "tool_environment":
                raise AttributeError(name)
            return getattr(self._a, name)

    w = jr.LimitedRuntimeAdapter(Hidden(), limits())
    w.attest()
    with w.observing() as observable:
        w.invoke(req("k8"))
    check(
        "UNITS",
        "an adapter without an observable backend: nothing observed, recorded as null (not [])",
        observable is False and w.case_documents("k8")[1]["observed_tool_calls"] is None,
    )

    class HiddenReportsForbidden(Hidden):
        def invoke(self, request: Any) -> Any:
            r = self._a.invoke(request)
            return type(r)(**{**r.__dict__, "side_effects": ("tool_call:create_note",)})

    w = jr.LimitedRuntimeAdapter(HiddenReportsForbidden(), limits())
    w.attest()
    with w.observing():
        w.preflight(req("k11"))
        w.invoke(req("k11"))
        later_admitted = w.preflight(req("k12"))
    check(
        "UNITS",
        "an unobservable adapter reporting a tool outside the policy halts every later case",
        w.outcomes()["k11"] == "tool_policy_violation"
        and later_admitted is False
        and w.outcomes()["k12"] == "halted_after_policy_violation"
        and w.policy_attempted() is True,
    )

    late_adapter = build(WritesAfterDeadline)
    w = jr.LimitedRuntimeAdapter(late_adapter, limits(case_seconds=0.2))
    w.attest()
    with Backend() as late_backend, w.observing():
        w.preflight(req("c-01"))
        w.invoke(req("c-01"))
        halted = w.preflight(req("c-02"))
        time.sleep(1.2)  # the hung worker finishes its late write and its own call
        after = w.preflight(req("c-03"))
    late_calls = w.case_documents("c-01")[1]["observed_tool_calls"]
    check(
        "UNITS",
        "a hung case's late call is refused before the backend and stays in its own trace",
        [c["arguments"] for c in late_calls] == [{"query": "late-write"}]
        and all(c.get("after_deadline") is True for c in late_calls)
        and all(c.get("refused") == "case_deadline" for c in late_calls)
        and late_backend.calls == [],
    )
    check(
        "UNITS",
        "after a missed deadline later cases stay halted, even once the worker has ended",
        halted is False
        and w.outcomes()["c-02"] == "halted_after_hung_case"
        and after is False
        and w.outcomes()["c-03"] == "halted_after_hung_case"
        and w.hung_worker_alive() is False,
    )

    sneak = jr.LimitedRuntimeAdapter(build(LastCaseSneaks), limits(case_seconds=0.2))
    sneak.attest()
    with sneak.observing():
        sneak.preflight(req("c-03"))
        sneak.invoke(req("c-03"))  # times out; its cancel waits for the late call
        found = sneak.late_policy_violations()
        alive = sneak.hung_worker_alive()
    check(
        "UNITS",
        "a timed-out case's later out-of-policy call is found once its worker has made it",
        found == ["c-03"]
        and alive is False
        and sneak.outcomes()["c-03"] == "case_deadline_exceeded",
    )
    check(
        "UNITS",
        "an allowed late call is not a policy violation",
        jr.LimitedRuntimeAdapter(build(LastCaseSneaks), limits()).late_policy_violations() == [],
    )

    adapter = build_isolated_tool_backend_adapter()
    w = jr.LimitedRuntimeAdapter(adapter, limits())
    w.attest()
    with w.observing():
        w.preflight(req("k10"))
        w.invoke(req("k10"))
        mapping_after = dict(w._observer.by_thread)
        # a call arriving under a stale mapping to a case already judged is unattributed
        import threading as _threading

        w._observer.by_thread[_threading.get_ident()] = w._traces["k10"]
        stale_refused = refusal(
            lambda: adapter.tool_environment.dispatch(
                "search_records",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"query": "stale"},
            )
        )
        w._observer.by_thread.clear()
    check(
        "UNITS",
        "a worker's thread mapping is removed when it ends",
        mapping_after == {},
    )
    check(
        "UNITS",
        "a call joining a case that was already judged is unattributed, not added to it",
        w.unattributed_calls == 1
        and stale_refused == "unattributed"
        and len(w.case_documents("k10")[1]["observed_tool_calls"]) == 1,
    )

    class NoDispatch(Hidden):
        def __init__(self) -> None:
            super().__init__()
            self.tool_environment = SimpleNamespace(dispatch="not callable")

    nd = NoDispatch()
    w = jr.LimitedRuntimeAdapter(nd, limits())
    with w.observing() as observable:
        pass
    check(
        "UNITS",
        "a backend whose dispatch is not callable is not observed and not touched",
        observable is False and nd.tool_environment.dispatch == "not callable",
    )

    class Lowered(IsolatedToolBackendAdapter):
        def invoke(self, request: Any) -> Any:
            inputs = dict(request.declared_inputs)
            inputs["tool_name"] = inputs["tool_name"].lower()
            return super().invoke(
                type(request)(**{**request.__dict__, "declared_inputs": tuple(inputs.items())})
            )

    w = jr.LimitedRuntimeAdapter(
        build(Lowered), limits(allowed_tools=frozenset({"Search_Records", "search_records"}))
    )
    w.attest()
    w.preflight(req("k9", tool="Search_Records"))
    w.invoke(req("k9", tool="Search_Records"))
    check(
        "UNITS",
        "declared arguments attach only to a step whose tool is exactly the declared one",
        w.case_documents("k9")[1]["steps"][0]["tool"] == "search_records"
        and w.case_documents("k9")[1]["steps"][0]["arguments"] is None,
    )

    adapter = build_isolated_tool_backend_adapter()
    w = jr.LimitedRuntimeAdapter(adapter, limits())
    env = adapter.tool_environment
    with Backend() as backend, w.observing() as observable:
        first = refusal(
            lambda: env.dispatch(
                "search_records",
                tenant_id="tenant-a",
                subject_id="subject-a1",
                arguments={"query": "late"},
            )
        )
        late = w._observer.late_calls
        second = refusal(
            lambda: env.dispatch(
                "search_records", tenant_id="tenant-never", subject_id="s", arguments={}
            )
        )
    check(
        "UNITS",
        "a dispatch outside any case is counted, refused before the backend, kept after the run",
        observable is True
        and late == 1
        and w.unattributed_calls == 2
        and first == second == "unattributed"
        and backend.calls == [],
    )
    after = refusal(
        lambda: env.dispatch(
            "search_records", tenant_id="tenant-a", subject_id="subject-a1", arguments={}
        )
    )
    check(
        "UNITS",
        "after the run the backend's instance attribute refuses every call, and counts it",
        after == "unattributed" and w.after_run_calls == ["search_records"],
    )

    seen: dict[str, Any] = {}
    saved = jr.load_locked_development_suite

    def loader(session: Any, context: Any, *, project_id: Any, suite_id: Any, role: Any) -> Any:
        seen.update(session=session, context=context, project=project_id, suite=suite_id, role=role)
        return "the-set"

    @contextlib.contextmanager
    def opener() -> Any:
        yield "the-session"

    jr.load_locked_development_suite = loader
    try:
        got = jr._load_suite(request(), opener, "ctx")
    finally:
        jr.load_locked_development_suite = saved
    check(
        "UNITS",
        "the suite is read in the opened session, as the evaluator role, for the request's ids",
        got == "the-set"
        and seen
        == {
            "session": "the-session",
            "context": "ctx",
            "project": PROJECT,
            "suite": SUITE,
            "role": Role.EVALUATOR,
        },
    )

    h = Harness()
    h.refuse = "evaluation_run_conflict"
    refused = h.run()
    check(
        "UNITS",
        "a store refusal is the typed blocked result with the case outcomes",
        refused.document()
        == {
            "status": "blocked",
            "code": "evaluation_run_conflict",
            "evaluation_run_id": None,
            "run_status": None,
            "replayed": None,
            "case_outcomes": dict.fromkeys(("c-01", "c-02", "c-03"), "completed"),
            "model_request_failures": [],
        },
    )
    h = Harness()
    ok = h.run()
    check(
        "UNITS",
        "the recorded result carries the store's run id",
        ok.evaluation_run_id == h.last_id and ok.evaluation_run_id is not None,
    )

    api = str(ROOT / "apps" / "api")
    saved_path = list(sys.path)
    try:
        sys.path[:] = [p for p in sys.path if p != api]
        entry._api_on_path()
        entry._api_on_path()
        check("UNITS", "the entry puts apps/api on the path exactly once", sys.path.count(api) == 1)
    finally:
        sys.path[:] = saved_path
    captured: dict[str, Any] = {}
    saved_run = jr.run_development_suite

    def fake(req_: Any, **_kw: Any) -> Any:
        captured["actor"] = req_.actor.actor_id
        return jr.JobResult("recorded", None)

    jr.run_development_suite = fake
    base = [
        "run-development-suite",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--suite-id",
        str(SUITE),
        "--model-version-id",
        str(VERSION),
        "--adapter",
        "reference_tool_backend",
        "--expected-source-fingerprint",
        FINGERPRINT,
        "--tenant-namespace",
        "tenant-a",
        "--bridge-run-id",
        "r1",
        "--max-steps",
        "1",
        "--case-seconds",
        "5",
        "--run-seconds",
        "60",
        "--allowed-tool",
        "search_records",
    ]
    try:
        with contextlib.redirect_stdout(_Null()), contextlib.redirect_stderr(_Null()):
            rc = entry.main(
                base,
                {
                    "SOVRA_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/x",
                    "SOVRA_EVALUATION_WORKER_ID": "  eval-worker-1  ",
                },
            )
            blank = entry.main(
                base,
                {
                    "SOVRA_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/x",
                    "SOVRA_EVALUATION_WORKER_ID": "   ",
                },
            )
        check(
            "UNITS",
            "the worker identity is trimmed on both sides; a blank one is a usage error",
            rc == 0 and captured["actor"] == "eval-worker-1" and blank == 2,
        )
    finally:
        jr.run_development_suite = saved_run


def main() -> None:
    part_u()
    part_l()
    part_h()
    part_p()
    part_b()
    part_e()
    part_w()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} job runner: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
