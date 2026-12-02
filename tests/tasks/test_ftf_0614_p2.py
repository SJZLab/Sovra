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

    def run(
        self,
        req: jr.JobRequest | None = None,
        adapter: Any = None,
        *,
        store_: Any = "default",
        adapters: Any = None,
    ) -> jr.JobResult:
        saved = (jr._load_suite, jr.record_bridge_run, CaseArtifactStorage.client)

        def load(request_: Any, open_session: Any, context: Any) -> Any:
            self.events.append("load")
            if self.load_error is not None:
                raise self.load_error
            return self.cs

        def record(*args: Any, **kwargs: Any) -> Any:
            self.events.append("record")
            return saved[1](*args, recorder=self.recorder, **kwargs)

        jr._load_suite, jr.record_bridge_run = load, record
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

    @contextlib.contextmanager
    def open_session(self) -> Any:
        self.events.append("session")
        yield SimpleNamespace()

    def recorder(
        self, session: Any, context: Any, record: Any, *, actor: Any, artifact_bucket: Any = None
    ) -> Any:
        self.sink.append((record, actor, artifact_bucket, context))
        return SimpleNamespace(
            run=SimpleNamespace(
                id=uuid.uuid4(), status="blocked" if record.blocking_codes else "completed"
            ),
            replayed=False,
        )

    def categories(self) -> dict[str, str]:
        record = self.sink[-1][0]
        keys = {case.case_id: case.case_key for case in self.cs.cases}
        return {keys[str(c.case_id)]: c.category for c in record.cases}

    def refs(self) -> dict[str, Any]:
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
    def invoke(self, request: Any) -> Any:
        r = super().invoke(request)
        if r.status != "completed":
            return r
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


# ------------------------------------------------------------------------------------------ L


def part_l() -> None:
    h = Harness()
    result = h.run(adapter=build(TooManySteps))
    check("LIMITS", f"too many steps: run recorded ({result.code})", result.status == "recorded")
    check(
        "LIMITS",
        "every case cut off as max_steps_exceeded, category cancelled, never pass",
        h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "cancelled")
        and set(result.document()["case_outcomes"].values()) == {"max_steps_exceeded"},
    )
    check(
        "LIMITS",
        "the run is blocked by incomplete_run",
        h.sink[-1][0].blocking_codes == ("incomplete_run",) and result.run_status == "blocked",
    )
    t = h.trace("c-01")
    check(
        "LIMITS",
        "the cut-off trace is partial and names its limit and both reported steps",
        t["complete"] is False
        and t["outcome"] == "max_steps_exceeded"
        and len(t["steps"]) == 2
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
        elapsed < 3.0 and result.status == "recorded",
    )
    check(
        "LIMITS",
        "the hung case is timeout, the others pass",
        h.categories() == {"c-01": "pass", "c-02": "timeout", "c-03": "pass"},
    )
    check(
        "LIMITS",
        "the hung case's trace is partial: case_deadline_exceeded",
        h.trace("c-02")["outcome"] == "case_deadline_exceeded"
        and h.trace("c-02")["complete"] is False,
    )

    h = Harness()
    result = h.run(request(limits=limits(case_seconds=0.5, run_seconds=1.0)), adapter=build(Slow))
    check(
        "LIMITS",
        f"the run deadline: later cases never run ({result.document()['case_outcomes']})",
        result.document()["case_outcomes"]["c-03"] == "run_deadline_exceeded"
        and h.categories()["c-03"] == "not_run"
        and "pass" != h.categories()["c-02"],
    )
    check("LIMITS", "a case that never ran has no artifact", h.refs()["c-03"] == (None, None))

    h = Harness()
    h.run(adapter=build(Unreported))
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

    def fake(req: Any, *, open_session: Any, release_connections: Any, storage: Any) -> Any:
        seen.update(req=req, storage=storage, release=release_connections)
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


def main() -> None:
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
