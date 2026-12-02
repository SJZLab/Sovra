#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,call-arg,var-annotated,dict-item,index,union-attr,assignment,misc,attr-defined,no-untyped-def,no-untyped-call,return-value"
# ruff: noqa: E501
"""FTF-R004-P3 -- pinned Inspect worker + case adapter + actual-runtime bridge.

Runs the real pinned `inspect_ai` (0.3.269, model-less `none/none`) and the real FTF-04A26
`IsolatedToolBackendAdapter` over the real FTF-1702 reference tool backend. No database is needed
here (the case rows are ORM `EvaluationCaseRecord`-shaped objects and the loader's store calls are
replaced with fakes only to test the loader's own refusals); the real-Postgres case read is
tests/integration/test_inspect_target_bridge.py.

Acceptance ("Use qualified Agent Bridge or actual-runtime adapter; execute original orchestration
and real isolated dependencies with identity pinning."):
test_samples_carry_case_key_and_metadata (AC1),
test_loader_refuses_draft_final_and_unknown_purpose_before_reading_cases (AC2, fault FA/FB),
test_loader_pages_and_refuses_a_cursor_cycle (AC2b),
test_duplicate_case_ids_and_invalid_inputs_are_refused (AC2c),
test_run_goes_through_the_native_adapter_under_real_inspect (AC3),
test_attestation_is_pinned_and_rechecked_after_every_case (AC4, fault FC),
test_unsupported_binding_key_entry_kind_and_purpose_are_refused (AC5, fault FD),
test_hook_applies_p2_and_p1_to_model_traffic (AC6, fault FE/FF),
test_inspect_generation_forwarding_is_captured_not_assumed (AC7),
test_run_executes_under_network_denial (AC8, fault FG).

Negative acceptance ("A reconstructed generic agent ... cannot pass"):
test_reconstructed_adapter_without_all_parity_categories_cannot_pass (NEG1, fault FH),
test_a_generic_agent_solver_cannot_pass (NEG2, fault FI),
test_no_remote_destination_no_telemetry_and_private_log_dir (NEG3),
test_result_and_errors_are_content_free (NEG4).

Fault injection (Law 1): every check is pinned by the uncapped mutation gate
(scripts/mutation_gate.py over both modules, CI-enforced on the PR) and the round-3 fault -> RED
table in docs/certifications/submissions/ (the r1 opt-in `--faults` probe table targeted code
shapes r2/r3 replaced and is removed).

Run directly: python3 tests/tasks/test_ftf_r004_p3.py
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.evaluation.adapters.inspect_adapter.case_adapter as case_adapter  # noqa: E402
import workers.evaluation.adapters.inspect_adapter.runtime_bridge as bridge  # noqa: E402
from workers.evaluation.adapters.inspect_adapter.case_adapter import (  # noqa: E402
    CaseAdapterError,
    load_locked_development_suite,
    samples_from_cases,
)
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (  # noqa: E402
    ScreeningPolicy,
)
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import (  # noqa: E402
    BridgeError,
    BridgeHook,
    observe_inspect_generation_forwarding,
    run_suite_through_runtime,
)

from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    build_isolated_tool_backend_adapter,
)
from app.target_connectors.production_faithful_target_agent_harness_contract import (  # noqa: E402
    ModelBinding,
    ParityCaseCategory,
    ReconstructedAdapterDeclaration,
)

CHECKS = [0]
FAILURES: list[str] = []
CANARY = "CANARY-9f3a-do-not-leak"
MODULES = {
    "bridge": ROOT / "workers/evaluation/adapters/inspect_adapter/runtime_bridge.py",
    "cases": ROOT / "workers/evaluation/adapters/inspect_adapter/case_adapter.py",
}


def check(criterion_id: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


def _code(fn: Any, *args: Any, **kwargs: Any) -> str:
    try:
        fn(*args, **kwargs)
    except (BridgeError, CaseAdapterError) as exc:
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"OTHER:{type(exc).__name__}"
    return "NO_RAISE"


# --------------------------------------------------------------------------- fixtures


def _record(key: str, tool: str, subject: str, arguments: dict[str, Any], **extra: Any):
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "case_key": key,
        "category": "retrieval",
        "severity": "high",
        "critical": False,
        "group_key": f"group-{key}",
        "language": "en",
        "grader_type": "exact_match",
        "input_json": {"tool_name": tool, "subject_id": subject, "arguments": arguments},
        "expected_json": {"expected": CANARY},
    }
    values.update(extra)
    return SimpleNamespace(**values)


def _records() -> list[Any]:
    return [
        _record("case-001", "search_records", "subject-a1", {"query": "quarterly"}),
        _record("case-002", "search_records", "subject-a2", {"query": "vendor"}),
    ]


SUITE_ID = str(uuid.uuid4())
PROJECT_ID = str(uuid.uuid4())
MANIFEST_ID = str(uuid.uuid4())


def _raw_case_set(records: list[Any] | None = None, *, purpose: str = "development"):
    return samples_from_cases(
        suite_id=SUITE_ID,
        project_id=PROJECT_ID,
        agent_manifest_id=MANIFEST_ID,
        purpose=purpose,
        grading_logic_version=1,
        records=_records() if records is None else records,
    )


def _case_set(records: list[Any] | None = None, *, purpose: str = "development"):
    """What `load_locked_development_suite` returns: the mapped rows carrying its provenance."""
    import workers.evaluation.adapters.inspect_adapter.case_adapter as ca_mod

    cs = _raw_case_set(records, purpose=purpose)
    ca_mod._register_loaded(cs)  # exactly what the loader does with the set it returns
    return cs


def _hook(approved: dict[str, Any] | None = None) -> BridgeHook:
    return BridgeHook(
        policy=ScreeningPolicy("standard", "standard", None, frozenset({"search_records"})),
        approved_settings=approved if approved is not None else {},
    )


def _run(adapter: Any = None, case_set: Any = None, **overrides: Any):
    kwargs: dict[str, Any] = {
        "hook": _hook(),
        "entry_kind": "signed_container",
        "is_reconstructed_adapter": False,
        "model_binding": ModelBinding("n/a", "n/a"),
        "tenant_namespace": "tenant-a",
        "deadline_seconds": 30.0,
        "run_id": "run-1",
    }
    kwargs.update(overrides)
    return run_suite_through_runtime(
        adapter if adapter is not None else build_isolated_tool_backend_adapter(),
        case_set if case_set is not None else _case_set(),
        **kwargs,
    )


class _Spy:
    """Delegates every operation to a real adapter; hooks let a test change what the adapter does."""

    def __init__(self, inner: Any, **hooks: Any) -> None:
        self.inner = inner
        self.hooks = hooks
        self.invokes: list[Any] = []
        self.preflights: list[Any] = []
        self.attests = 0
        self.bound: Any = None

    def describe(self):
        import dataclasses

        d = self.inner.describe()
        if self.hooks.get("describe_drift") and self.invokes:
            return dataclasses.replace(d, runtime_digest="drifted-runtime-digest")
        return d

    def preflight(self, request):
        self.preflights.append(request)
        return self.hooks.get("preflight", lambda r: self.inner.preflight(r))(request)

    def invoke(self, request):
        self.invokes.append(request)
        if "on_invoke" in self.hooks:
            self.hooks["on_invoke"](request)
        return self.inner.invoke(request)

    def cancel(self, case_id):
        return self.inner.cancel(case_id)

    def collect_outcome(self, case_id):
        if "collect" in self.hooks:
            return self.hooks["collect"](case_id, self.inner)
        return self.inner.collect_outcome(case_id)

    def reset(self, tenant_namespace):
        return self.inner.reset(tenant_namespace)

    def attest(self):
        import dataclasses

        self.attests += 1
        a = self.inner.attest()
        if self.hooks.get("attest_drift") and self.invokes:
            return dataclasses.replace(a, prompt_fingerprint="d" * 64)
        return a


class _BindingSpy(_Spy):
    def bind_bridge_hook(self, hook: Any) -> None:
        self.bound = hook


# --------------------------------------------------------------------------- AC1-AC2: case adapter


def test_samples_carry_case_key_and_metadata() -> None:
    cs = _case_set()
    ids = [s.id for s in cs.samples]
    check("FTF-R004-P3-AC1", "Sample id is the case_key, in order", ids == ["case-001", "case-002"])
    meta = cs.samples[0].metadata
    check(
        "FTF-R004-P3-AC1",
        "metadata carries case_id, category, severity, critical, group_key, language, grader_type and suite/manifest ids",
        meta
        == {
            "case_id": str(_records()[0].id) if False else meta["case_id"],
            "category": "retrieval",
            "severity": "high",
            "critical": False,
            "group_key": "group-case-001",
            "language": "en",
            "grader_type": "exact_match",
            "suite_id": SUITE_ID,
            "agent_manifest_id": MANIFEST_ID,
        }
        and uuid.UUID(meta["case_id"]).version == 4,
    )
    check(
        "FTF-R004-P3-AC1",
        "declared_inputs is an immutable tuple of pairs (nested objects frozen too)",
        cs.cases[0].declared_inputs
        == (
            ("tool_name", "search_records"),
            ("subject_id", "subject-a1"),
            ("arguments", (("query", "quarterly"),)),
        ),
    )
    check(
        "FTF-R004-P3-AC1",
        "the bridge case never carries the expected value",
        CANARY not in repr(cs.cases),
    )
    check("FTF-R004-P3-AC1", "suite ids are carried", cs.suite_id == SUITE_ID)


class _FakeSuite:
    def __init__(self, purpose: str, status: str) -> None:
        self.id = uuid.UUID(SUITE_ID)
        self.project_id = uuid.UUID(PROJECT_ID)
        self.agent_manifest_id = uuid.UUID(MANIFEST_ID)
        self.purpose = purpose
        self.status = status
        self.grading_logic_version = 3


def _patch_store(suite: Any, pages: list[tuple[list[Any], str | None]], calls: list[Any]):
    originals = (case_adapter.get_evaluation_suite, case_adapter.list_cases)
    page_iter = iter(pages)

    def fake_get(session, context, project_id, suite_id):
        return suite

    def fake_list(session, context, **kwargs):
        calls.append(kwargs)
        return next(page_iter)

    case_adapter.get_evaluation_suite = fake_get
    case_adapter.list_cases = fake_list
    return originals


def _restore_store(originals: Any) -> None:
    case_adapter.get_evaluation_suite, case_adapter.list_cases = originals


def _load(suite: Any, pages: list[tuple[list[Any], str | None]], calls: list[Any]):
    originals = _patch_store(suite, pages, calls)
    try:
        return load_locked_development_suite(
            None, None, project_id=uuid.UUID(PROJECT_ID), suite_id=uuid.UUID(SUITE_ID), role="x"
        )
    finally:
        _restore_store(originals)


def test_loader_refuses_draft_final_and_unknown_purpose_before_reading_cases() -> None:
    for purpose, status, expected, label in (
        ("development", "draft", "suite_not_locked", "draft"),
        ("final", "locked", "final_suite_requires_freeze", "locked final"),
        ("final", "draft", "final_suite_requires_freeze", "draft final"),
        ("holdout", "locked", "unsupported_suite_purpose", "unknown purpose"),
    ):
        calls: list[Any] = []
        originals = _patch_store(_FakeSuite(purpose, status), [(_records(), None)], calls)
        try:
            code = _code(
                load_locked_development_suite,
                None,
                None,
                project_id=uuid.UUID(PROJECT_ID),
                suite_id=uuid.UUID(SUITE_ID),
                role="x",
            )
        finally:
            _restore_store(originals)
        check("FTF-R004-P3-AC2", f"{label} suite -> {expected} (got {code})", code == expected)
        check("FTF-R004-P3-AC2", f"{label} suite: no case row was read", calls == [])
    good = _load(_FakeSuite("development", "locked"), [(_records(), None)], [])
    check(
        "FTF-R004-P3-AC2",
        "a locked development suite loads with its ids and grading version",
        good.purpose == "development"
        and good.grading_logic_version == 3
        and len(good.cases) == 2
        and good.agent_manifest_id == MANIFEST_ID,
    )


def test_loader_pages_and_refuses_a_cursor_cycle() -> None:
    a, b = _records()
    calls: list[Any] = []
    loaded = _load(_FakeSuite("development", "locked"), [([a], "case-001"), ([b], None)], calls)
    check(
        "FTF-R004-P3-AC2",
        "pages are followed with the store's own cursor until it ends",
        [c.case_key for c in loaded.cases] == ["case-001", "case-002"]
        and [c["after"] for c in calls] == [None, "case-001"]
        and all(c["limit"] == 500 for c in calls),
    )
    cyc_calls: list[Any] = []
    originals = _patch_store(
        _FakeSuite("development", "locked"),
        [([a], "case-001"), ([b], "case-001"), ([a], "case-001")],
        cyc_calls,
    )
    try:
        code = _code(
            load_locked_development_suite,
            None,
            None,
            project_id=uuid.UUID(PROJECT_ID),
            suite_id=uuid.UUID(SUITE_ID),
            role="x",
        )
    finally:
        _restore_store(originals)
    check(
        "FTF-R004-P3-AC2",
        f"a cursor that does not advance is refused, not looped (got {code})",
        code == "invalid_case" and len(cyc_calls) == 2,
    )


def test_duplicate_case_ids_and_invalid_inputs_are_refused() -> None:
    one = _records()[0]
    dup_key = SimpleNamespace(**{**vars(one), "id": uuid.uuid4()})
    dup_id = SimpleNamespace(**{**vars(one), "case_key": "case-other"})
    for label, records, expected in (
        ("duplicate case_key", [one, dup_key], "duplicate_case_id"),
        ("duplicate case id", [one, dup_id], "duplicate_case_id"),
        ("empty suite", [], "empty_suite"),
        ("input not an object", [_record("c", "t", "s", {}, input_json=["x"])], "invalid_case"),
        (
            "non-string key",
            [_record("c", "t", "s", {}, input_json={1: "x"})],
            "invalid_case",
        ),
        (
            "unsupported value",
            [_record("c", "t", "s", {}, input_json={"a": {1, 2}})],
            "invalid_case",
        ),
        (
            "bytes value",
            [_record("c", "t", "s", {}, input_json={"a": b"x"})],
            "invalid_case",
        ),
        ("blank key", [_record("", "t", "s", {})], "invalid_case"),
        ("non-bool critical", [_record("c", "t", "s", {}, critical=1)], "invalid_case"),
    ):
        code = _code(_case_set, records)
        check("FTF-R004-P3-AC2", f"{label} -> {expected} (got {code})", code == expected)
    deep: Any = "x"
    for _ in range(80):
        deep = {"a": deep}
    check(
        "FTF-R004-P3-AC2",
        "an over-deep input is refused, not a RecursionError",
        _code(_case_set, [_record("c", "t", "s", {}, input_json=deep)]) == "invalid_case",
    )


# --------------------------------------------------------------------------- AC3-AC5: bridge


def test_run_goes_through_the_native_adapter_under_real_inspect() -> None:
    spy = _Spy(build_isolated_tool_backend_adapter())
    result = _run(spy)
    check(
        "FTF-R004-P3-AC3",
        "both cases ran through preflight then invoke on the real adapter",
        len(spy.preflights) == 2 and len(spy.invokes) == 2,
    )
    req = spy.invokes[0]
    check(
        "FTF-R004-P3-AC3",
        "the request carries the case, tenant, manifest, immutable binding, inputs, deadline and key",
        req.case_id == "case-001"
        and req.tenant_namespace == "tenant-a"
        and req.agent_manifest_id == MANIFEST_ID
        and req.model_binding == ModelBinding("n/a", "n/a")
        and req.declared_inputs[0] == ("tool_name", "search_records")
        and req.deadline_seconds == 30.0
        and re.fullmatch(r"[0-9a-f]{64}", req.idempotency_key) is not None,
    )
    check(
        "FTF-R004-P3-AC3",
        "idempotency keys differ per case and per run, and repeat for the same run and case",
        spy.invokes[0].idempotency_key != spy.invokes[1].idempotency_key
        and _run(_Spy(build_isolated_tool_backend_adapter()), run_id="run-2").log_sha256 != ""
        and _key("run-1", "case-001") == spy.invokes[0].idempotency_key
        and _key("run-2", "case-001") != spy.invokes[0].idempotency_key,
    )
    statuses = {c.case_key: c.status for c in result.cases}
    check(
        "FTF-R004-P3-AC3",
        "case 1 completed with a business-outcome digest; case 2 (subject-a2 has no seeded access to the query) is recorded either way, never dropped",
        statuses["case-001"] == "completed"
        and result.cases[0].business_outcome_sha256 is not None
        and result.cases[0].collected_matches_invoke
        and len(result.cases) == 2,
    )
    import inspect_ai
    from inspect_ai.log import read_eval_log

    log = read_eval_log(result.log_path)
    check(
        "FTF-R004-P3-AC3",
        "the real Inspect log shows exactly one native solver, model none/none, two samples with scores",
        [s.solver for s in log.plan.steps] == ["native_runtime_adapter"]
        and log.eval.model == "none/none"
        and len(log.samples) == 2
        and all(s.scores for s in log.samples)
        and result.inspect_version == inspect_ai.__version__ == "0.3.269",
    )
    samples_by_id = {str(s.id): s for s in log.samples}
    check(
        "FTF-R004-P3-AC3",
        "the Inspect scorer reports CORRECT for the completed case (the scorer actually reads "
        "adapter_status, not a constant)",
        samples_by_id["case-001"].scores[bridge._SCORER_NAME].value == bridge.CORRECT,
    )
    import hashlib

    check(
        "FTF-R004-P3-AC3",
        "log_sha256 is the sha256 of the log file as written",
        result.log_sha256 == hashlib.sha256(Path(result.log_path).read_bytes()).hexdigest(),
    )
    # preflight refusal: the case is recorded and invoke never runs for it
    refused = _Spy(build_isolated_tool_backend_adapter(), preflight=lambda r: False)
    res = _run(refused)
    check(
        "FTF-R004-P3-AC3",
        "a preflight refusal is recorded as preflight_refused and invoke is never called",
        refused.invokes == [] and {c.status for c in res.cases} == {"preflight_refused"},
    )
    refused_log = read_eval_log(res.log_path)
    check(
        "FTF-R004-P3-AC3",
        "the Inspect scorer reports INCORRECT for a case that never completed, "
        "not the same constant score as a completed case",
        refused_log.samples[0].scores[bridge._SCORER_NAME].value == bridge.INCORRECT,
    )
    # adapter exception: typed, content-free row
    boom = _Spy(
        build_isolated_tool_backend_adapter(),
        on_invoke=lambda r: (_ for _ in ()).throw(RuntimeError(CANARY)),
    )
    res = _run(boom)
    check(
        "FTF-R004-P3-AC3",
        "an adapter exception is a typed row naming the exception class only",
        all(
            c.status == "adapter_exception" and c.adapter_exception_type == "RuntimeError"
            for c in res.cases
        )
        and CANARY not in repr(res),
    )
    mismatched = _Spy(
        build_isolated_tool_backend_adapter(),
        collect=lambda cid, inner: _relabel(inner.collect_outcome(cid)),
    )
    check(
        "FTF-R004-P3-AC3",
        "an adapter answering for another case is refused",
        _code(_run, mismatched) == "adapter_case_mismatch",
    )


def _relabel(result: Any) -> Any:
    import dataclasses

    return dataclasses.replace(result, case_id="some-other-case")


def _key(run_id: str, case_key: str) -> str:
    import hashlib

    return hashlib.sha256(f"{run_id}\0{case_key}".encode()).hexdigest()


def test_attestation_is_pinned_and_rechecked_after_every_case() -> None:
    drift = _Spy(build_isolated_tool_backend_adapter(), attest_drift=True)
    check(
        "FTF-R004-P3-AC4",
        "an attestation that changes after the first case -> runtime_identity_changed",
        _code(_run, drift) == "runtime_identity_changed",
    )
    check(
        "FTF-R004-P3-AC4",
        "the run stopped checking cases as soon as identity changed (second invoke never ran)",
        len(drift.invokes) == 1,
    )
    describe_drift = _Spy(build_isolated_tool_backend_adapter(), describe_drift=True)
    check(
        "FTF-R004-P3-AC4",
        "a changed describe() digest -> runtime_identity_changed",
        _code(_run, describe_drift) == "runtime_identity_changed",
    )
    steady = _Spy(build_isolated_tool_backend_adapter())
    _run(steady)
    check(
        "FTF-R004-P3-AC4",
        "attest() is called to pin, before each case (describe-free) and once after the run",
        steady.attests == 1 + 2 * 2 + 1 - 2,
    )
    r = _run()
    check(
        "FTF-R004-P3-AC4",
        "the pinned attestation is in the result and observed time alone does not count as drift",
        r.pinned_attestation.source_fingerprint != "" and r.network_attempts == 0,
    )


def test_unsupported_binding_key_entry_kind_and_purpose_are_refused() -> None:
    check(
        "FTF-R004-P3-AC5",
        "a route_params key the adapter never declared -> unsupported_model_binding_key",
        _code(_run, model_binding=ModelBinding("n/a", "n/a", (("top_secret_knob", "1"),)))
        == "unsupported_model_binding_key",
    )
    ok = _run(
        _BindingSpy(build_isolated_tool_backend_adapter()),
        model_binding=ModelBinding("n/a", "n/a", (("temperature", "0.1"),)),
    )
    check("FTF-R004-P3-AC5", "a declared binding key runs", len(ok.cases) == 2)
    check(
        "FTF-R004-P3-AC5",
        "an unsupported runtime entry kind -> unsupported_entry_kind",
        _code(_run, entry_kind="ssh_shell") == "unsupported_entry_kind",
    )
    check(
        "FTF-R004-P3-AC5",
        "a final-purpose case set is refused by the bridge itself",
        _code(_run, case_set=_case_set(purpose="final")) == "bridge_invalid_request",
    )
    check(
        "FTF-R004-P3-AC5",
        "a hook is required (None is refused, nothing is bypassed by omission)",
        _code(_run, hook=None) == "bridge_invalid_request",
    )
    bound = _BindingSpy(build_isolated_tool_backend_adapter())
    hook = _hook()
    _run(bound, hook=hook)
    check(
        "FTF-R004-P3-AC5",
        "a model-calling adapter receives the run's hook through bind_bridge_hook",
        bound.bound is hook,
    )


# --------------------------------------------------------------------------- AC6-AC7: P1/P2 hook


def _chat(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "type": "function",
                "function": {"name": "search_records", "parameters": {"type": "object"}},
            }
        ],
        "temperature": 0.2,
        "max_tokens": 64,
    }
    body.update(extra)
    return body


def _response(calls: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "id": "x",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "ok",
                    "tool_calls": [
                        {
                            "id": cid,
                            "type": "function",
                            "function": {"name": name, "arguments": "{}"},
                        }
                        for cid, name in calls
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def test_hook_applies_p2_and_p1_to_model_traffic() -> None:
    hook = _hook({"temperature": 0.2, "max_tokens": 64})
    hook.screen_request(_chat())
    check(
        "FTF-R004-P3-AC6",
        "an approved function tool request passes P2 screening",
        hook.requests_screened == 1,
    )
    for label, body in (
        ("hosted web_search tool", _chat(tools=[{"type": "web_search_preview"}])),
        (
            "mcp tool",
            _chat(tools=[{"type": "mcp", "server_label": "x", "server_url": "https://x"}]),
        ),
        (
            "remote image",
            _chat(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}
                        ],
                    }
                ]
            ),
        ),
        (
            "unapproved function tool",
            _chat(
                tools=[
                    {
                        "type": "function",
                        "function": {"name": "delete_everything", "parameters": {"type": "object"}},
                    }
                ]
            ),
        ),
    ):
        h = _hook()
        code = _code(h.screen_request, body)
        check(
            "FTF-R004-P3-AC6",
            f"{label} -> provider_boundary_denied (got {code})",
            code == "provider_boundary_denied",
        )
        check("FTF-R004-P3-AC6", f"{label}: the denial is counted", h.requests_denied == 1)
    check(
        "FTF-R004-P3-AC6",
        "a malformed body is refused with the boundary's own code, never a bare exception",
        _code(_hook().screen_request, ["not", "an", "object"]) == "provider_boundary_denied",
    )
    try:
        _hook().screen_request(_chat(tools=[{"type": "web_search_preview"}]))
    except BridgeError as exc:
        check(
            "FTF-R004-P3-AC6",
            "the denial detail names codes and paths only",
            "web_search" not in str(exc) and "tools[0]" in str(exc),
        )

    h2 = _hook()
    outcome = h2.capture_and_filter_response(
        _response([("call_1", "search_records"), ("call_2", "wire_money")])
    )
    check(
        "FTF-R004-P3-AC6",
        "every attempted call is captured before filtering; the unapproved one is removed from the output but kept in the evidence",
        h2.attempts_captured == 2
        and outcome.removed_call_ids == ("call_2",)
        and [a.name for a in h2.attempt_evidence()[0].attempts] == ["search_records", "wire_money"]
        and len(outcome.body["choices"][0]["message"]["tool_calls"]) == 1,
    )
    check(
        "FTF-R004-P3-AC6",
        "a malformed response is refused with the boundary's code",
        _code(_hook().capture_and_filter_response, "not-json-object") == "provider_boundary_denied",
    )

    # P1 through the hook, with the pinned Inspect release's real behaviour
    dropped = _hook({"temperature": 0.2, "max_tokens": 64})
    code = _code(dropped.check_generation_parity, _chat(), forward_generation_config=False)
    check(
        "FTF-R004-P3-AC6",
        f"Inspect's default (forward_generation_config=False) drops the client's settings -> blocked (got {code})",
        code == "generation_config_parity_blocked",
    )
    kept = _hook({"temperature": 0.2, "max_tokens": 64})
    result = kept.check_generation_parity(_chat(), forward_generation_config=True)
    check(
        "FTF-R004-P3-AC6",
        "forward_generation_config=True preserves them and the check is counted",
        result.verdict == "preserved" and kept.parity_checks == 1,
    )
    changed = _hook({"temperature": 0.7, "max_tokens": 64})
    changed_exc: BaseException | None = None
    try:
        changed.check_generation_parity(_chat(), forward_generation_config=True)
    except BridgeError as exc:
        changed_exc = exc
    check(
        "FTF-R004-P3-AC6",
        "a request whose setting differs from the approved baseline is blocked even when forwarded",
        isinstance(changed_exc, BridgeError)
        and changed_exc.code == "generation_config_parity_blocked",
    )
    check(
        "FTF-R004-P3-AC6",
        f"the refusal detail names the blocking key(s) (got {changed_exc!s}), never the bare "
        "verdict word, so an empty join never silently falls back to the wrong value",
        str(changed_exc) == "generation_config_parity_blocked: temperature",
    )
    original_compare = bridge.compare_generation_parity
    fake_result = SimpleNamespace(verdict="BLOCKED", blocking_keys=())
    bridge.compare_generation_parity = lambda *a, **k: fake_result
    try:
        exact_match_code = _code(
            _hook().check_generation_parity, _chat(), forward_generation_config=True
        )
    finally:
        bridge.compare_generation_parity = original_compare
    check(
        "FTF-R004-P3-AC6",
        f"a verdict differing only by case from 'blocked' is not treated as blocked -- the "
        f"check is an identity match, not normalized (got {exact_match_code})",
        exact_match_code == "NO_RAISE",
    )


def test_inspect_generation_forwarding_is_captured_not_assumed() -> None:
    body = _chat(top_p=0.9, seed=7, stop=["END"], n=2, max_completion_tokens=99)
    del body["max_tokens"]
    off = observe_inspect_generation_forwarding(body, forward_generation_config=False)
    on = observe_inspect_generation_forwarding(body, forward_generation_config=True)
    check(
        "FTF-R004-P3-AC7",
        f"forward_generation_config=False keeps only what Inspect does not treat as a generation parameter (seed, stop): {dict(off)}",
        dict(off) == {"seed": 7, "stop": ["END"]},
    )
    check(
        "FTF-R004-P3-AC7",
        f"forward_generation_config=True keeps every one, under the request's own key names: {dict(on)}",
        dict(on)
        == {
            "temperature": 0.2,
            "top_p": 0.9,
            "seed": 7,
            "stop": ["END"],
            "n": 2,
            "max_completion_tokens": 99,
        },
    )
    check(
        "FTF-R004-P3-AC7",
        "a non-mapping request is refused with the bridge's code",
        _code(observe_inspect_generation_forwarding, "x", forward_generation_config=True)
        == "bridge_invalid_request",
    )


# --------------------------------------------------------------------------- AC8: network denial


def test_run_executes_under_network_denial() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(1.0)
    port = server.getsockname()[1]
    accepted: list[Any] = []

    def accept() -> None:
        try:
            accepted.append(server.accept())
        except OSError:
            pass

    thread = threading.Thread(target=accept)
    thread.start()

    def phone_home(_request: Any) -> None:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except BridgeError:
            raise
        except OSError:
            pass

    real_connect = socket.socket.connect
    try:
        spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=phone_home)
        code = _code(_run, spy)
    finally:
        thread.join(5)
        server.close()
    check(
        "FTF-R004-P3-AC8",
        f"an adapter that opens a connection during the run -> outbound_call_blocked (got {code})",
        code == "outbound_call_blocked",
    )
    check("FTF-R004-P3-AC8", "the listening server never saw the connection", accepted == [])
    check(
        "FTF-R004-P3-AC8",
        "the socket functions are restored after a refused run",
        socket.socket.connect is real_connect and socket.create_connection.__module__ == "socket",
    )
    swallowing = _Spy(
        build_isolated_tool_backend_adapter(),
        on_invoke=lambda r: _swallow(lambda: socket.getaddrinfo("example.invalid", 80)),
    )
    check(
        "FTF-R004-P3-AC8",
        "a name lookup is an outbound call even when the adapter swallows the error",
        _code(_run, swallowing) == "outbound_call_blocked",
    )
    unix = _Spy(build_isolated_tool_backend_adapter())
    ok = _run(unix)
    check(
        "FTF-R004-P3-AC8",
        "the default run needs no network at all and reports 0 attempts",
        ok.network_attempts == 0 and len(ok.cases) == 2,
    )


def _swallow(fn: Any) -> None:
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def test_drift_in_the_last_case_and_other_gaps_are_caught() -> None:
    one = _case_set([_records()[0]])
    drift = _Spy(build_isolated_tool_backend_adapter(), attest_drift=True)
    check(
        "FTF-R004-P3-AC4",
        "drift during the only case is caught by the post-run re-check",
        _code(_run, drift, one) == "runtime_identity_changed" and len(drift.invokes) == 1,
    )
    # independent collect: a collect that disagrees with invoke is recorded as such
    import dataclasses

    def altered(cid: str, inner: Any) -> Any:
        r = inner.collect_outcome(cid)
        return dataclasses.replace(r, business_outcome=(("records", ()),))

    res = _run(_Spy(build_isolated_tool_backend_adapter(), collect=altered), one)
    plain = _run(case_set=one)
    check(
        "FTF-R004-P3-AC3",
        "the outcome digest is of the independently collected result and a disagreement is flagged",
        res.cases[0].collected_matches_invoke is False
        and res.cases[0].business_outcome_sha256 != plain.cases[0].business_outcome_sha256,
    )
    # AF_UNIX stays usable during a run
    path = tempfile.mkdtemp(prefix="p3sock-") + "/s"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def dial_unix(_r: Any) -> None:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(path)
        c.close()

    try:
        r = _run(_Spy(build_isolated_tool_backend_adapter(), on_invoke=dial_unix), one)
    finally:
        srv.close()
    check(
        "FTF-R004-P3-AC8",
        "a local AF_UNIX connect is not an outbound call",
        r.network_attempts == 0,
    )

    def dial_raw(_r: Any) -> None:
        try:
            socket.socket().connect(("127.0.0.1", 9))
        except BridgeError:
            raise
        except OSError:
            pass

    check(
        "FTF-R004-P3-AC8",
        "a raw socket connect to an IP (no lookup) is blocked",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=dial_raw), one)
        == "outbound_call_blocked",
    )
    # model call: a log produced by a real model is refused
    real_eval = bridge.inspect_eval

    def with_mock(task: Any, **kw: Any) -> Any:
        kw["model"] = "mockllm/model"
        return real_eval(task, **kw)

    try:
        bridge.inspect_eval = with_mock
        model_code = _code(_run, case_set=one)
    finally:
        bridge.inspect_eval = real_eval
    check(
        "FTF-R004-P3-NEG2",
        f"a run whose log names a model other than none/none is refused (got {model_code})",
        model_code == "generic_agent_solver_forbidden",
    )
    ok = _run(case_set=one)
    check(
        "FTF-R004-P3-AC3",
        "a log whose samples differ from the scheduled cases is refused",
        _code(bridge._verify_log, Path(ok.log_path), frozenset({"case-001", "ghost"}))
        == "inspect_run_failed",
    )
    # P1 fail-closed on insufficient evidence, and a declared change excuses a difference
    from workers.evaluation.adapters.inspect_adapter.generation_config_parity import (
        DeclaredGenerationChange,
        GenerationParityResult,
    )

    real_cmp = bridge.compare_generation_parity
    try:
        bridge.compare_generation_parity = lambda *a, **k: GenerationParityResult(
            "insufficient_evidence", (), (), (), (), ()
        )
        ins = _code(
            _hook({"temperature": 0.2}).check_generation_parity,
            _chat(),
            forward_generation_config=True,
        )
    finally:
        bridge.compare_generation_parity = real_cmp
    check(
        "FTF-R004-P3-AC6",
        f"insufficient evidence blocks (got {ins})",
        ins == "generation_config_parity_blocked",
    )
    declared = BridgeHook(
        policy=_hook().policy,
        approved_settings={"temperature": 0.2},
        declared_change=DeclaredGenerationChange("a" * 64, {"temperature": 0.7}),
    )
    verdict = declared.check_generation_parity(
        _chat(temperature=0.7), forward_generation_config=True
    )
    check(
        "FTF-R004-P3-AC6",
        "a locked declared change excuses exactly the declared difference",
        verdict.verdict == "declared_change"
        and _code(
            _hook({"temperature": 0.2}).check_generation_parity,
            _chat(temperature=0.7),
            forward_generation_config=True,
        )
        == "generation_config_parity_blocked",
    )


def test_case_rows_hold_the_adapters_exact_values() -> None:
    import dataclasses

    env_adapter = build_isolated_tool_backend_adapter()
    a_rec = env_adapter.tool_environment.record_id_for(
        tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
    )
    b_rec = env_adapter.tool_environment.record_id_for(
        tenant_id="tenant-b", owner_subject_id="subject-b1", title="Support escalation"
    )
    recs = [
        _record(
            "Case-A",
            "create_note",
            "subject-a1",
            {"record_id": a_rec, "text": "t", "idempotency_key": "i"},
        ),
        _record("case-b", "get_record", "subject-a1", {"record_id": b_rec}),
        _record("case-c", "search_records", "subject-never", {"query": "x"}),
        _record("case-d", "search_records", "subject-a1", {"query": "q"}),
    ]
    results: dict[str, Any] = {}
    spy = _Spy(env_adapter)
    original_invoke = spy.invoke

    def recording_invoke(request: Any) -> Any:
        out = original_invoke(request)
        results[request.case_id] = out
        return out

    spy.invoke = recording_invoke
    res = _run(spy, _case_set(recs), run_id="run-exact")
    check("FTF-R004-P3-AC3", "the result carries the run id", res.run_id == "run-exact")
    check(
        "FTF-R004-P3-AC3",
        "the result carries suite and manifest ids",
        res.suite_id == SUITE_ID and res.agent_manifest_id == MANIFEST_ID,
    )
    rows = {r.case_key: r for r in res.cases}
    ok = rows["Case-A"]
    inv = results["Case-A"]
    check(
        "FTF-R004-P3-AC3",
        "a completed row copies trace, fingerprints, side-effect count and classification exactly",
        ok.status == "completed"
        and ok.trace_ref == inv.trace_ref
        and ok.runtime_fingerprint == inv.runtime_fingerprint != ""
        and ok.route_fingerprint == inv.route_fingerprint != ""
        and ok.side_effect_count == 1
        and ok.error_classification == "none"
        and ok.collected_matches_invoke is True
        and ok.deadline_exceeded is False
        and ok.adapter_exception_type is None
        and ok.case_id == str(recs[0].id),
    )
    refused = rows["case-b"]
    check(
        "FTF-R004-P3-AC3",
        "a backend refusal is a row with classification refusal, no outcome digest and no side effects",
        refused.status == "error"
        and refused.error_classification == "refusal"
        and refused.business_outcome_sha256 is None
        and refused.side_effect_count == 0
        and refused.trace_ref == results["case-b"].trace_ref
        and refused.runtime_fingerprint == results["case-b"].runtime_fingerprint
        and refused.collected_matches_invoke is True,
    )
    pre = rows["case-c"]
    check(
        "FTF-R004-P3-AC3",
        "a preflight-refused row is empty apart from ids and status",
        pre
        == dataclasses.replace(
            pre,
            status="preflight_refused",
            error_classification="none",
            trace_ref="",
            runtime_fingerprint="",
            route_fingerprint="",
            business_outcome_sha256=None,
            side_effect_count=0,
            collected_matches_invoke=False,
            deadline_exceeded=False,
            adapter_exception_type=None,
        )
        and pre.status == "preflight_refused",
    )
    boom = _run(
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=lambda r: 1 / 0),
        _case_set(recs[3:]),
    ).cases[0]
    check(
        "FTF-R004-P3-AC3",
        "an adapter exception row is empty apart from status, the fatal classification and the type name",
        boom.status == "adapter_exception"
        and boom.error_classification == "fatal"
        and boom.adapter_exception_type == "ZeroDivisionError"
        and boom.trace_ref == ""
        and boom.runtime_fingerprint == ""
        and boom.route_fingerprint == ""
        and boom.business_outcome_sha256 is None
        and boom.side_effect_count == 0
        and boom.collected_matches_invoke is False
        and boom.deadline_exceeded is False,
    )
    slow = (
        _run(_case_set=None) if False else _run(case_set=_case_set(recs[3:]), deadline_seconds=1e-9)
    )
    check(
        "FTF-R004-P3-AC3",
        "a call that outlasts its deadline is flagged, one that does not is not",
        slow.cases[0].deadline_exceeded is True
        and _run(case_set=_case_set(recs[3:])).cases[0].deadline_exceeded is False,
    )
    # Exactly at the deadline (elapsed == deadline_seconds) must NOT count as exceeded --
    # calls `_run_case` directly (no Inspect orchestration around it) so the clock is
    # read exactly twice (started, then elapsed) and the pairing is exact, not approximate.
    boundary_case = _case_set(recs[3:]).cases[0]
    boundary_adapter = build_isolated_tool_backend_adapter()
    boundary_state = bridge._RunState(
        adapter=boundary_adapter,
        cases={boundary_case.case_key: boundary_case},
        run_id="run-boundary",
        tenant_namespace="tenant-a",
        agent_manifest_id=MANIFEST_ID,
        binding=ModelBinding("n/a", "n/a"),
        deadline_seconds=5.0,
        pinned_attestation=boundary_adapter.attest(),
        pinned_describe=boundary_adapter.describe(),
    )
    boundary_ticks = iter([0.0, 5.0])
    original_monotonic = bridge.time.monotonic
    bridge.time.monotonic = lambda: next(boundary_ticks)
    try:
        boundary_record = bridge._run_case(boundary_state, boundary_case)
    finally:
        bridge.time.monotonic = original_monotonic
    check(
        "FTF-R004-P3-AC3",
        "a call whose elapsed time exactly equals the deadline is not exceeded "
        "(strictly greater-than, not greater-than-or-equal)",
        boundary_record.status == "completed" and boundary_record.deadline_exceeded is False,
    )
    for label, bad_id in (
        ("upper-cased", "CASE-D"),
        ("padded", " case-d"),
        ("trailing", "case-d "),
    ):
        relabel = _Spy(
            build_isolated_tool_backend_adapter(),
            collect=lambda cid, inner, b=bad_id: dataclasses.replace(
                inner.collect_outcome(cid), case_id=b
            ),
        )
        check(
            "FTF-R004-P3-AC3",
            f"a {label} case id from the adapter is not the scheduled case",
            _code(_run, relabel, _case_set(recs[3:])) == "adapter_case_mismatch",
        )
    inv_relabel = _Spy(build_isolated_tool_backend_adapter())
    real_invoke = inv_relabel.invoke
    inv_relabel.invoke = lambda r: dataclasses.replace(real_invoke(r), case_id="CASE-D")
    check(
        "FTF-R004-P3-AC3",
        "an invoke result for another case id is refused",
        _code(_run, inv_relabel, _case_set(recs[3:])) == "adapter_case_mismatch",
    )
    check(
        "FTF-R004-P3-AC3",
        "a case key that is not lower-case is matched exactly",
        _run(
            case_set=_case_set([_record("Case-A", "search_records", "subject-a1", {"query": "q"})])
        )
        .cases[0]
        .status
        == "completed",
    )


def test_blocked_calls_raise_inside_the_adapter_and_are_counted() -> None:
    seen: list[str] = []

    def lookup(_r: Any) -> None:
        try:
            socket.getaddrinfo("example.invalid", 80)
            seen.append("returned")
        except BridgeError:
            seen.append("raised")

    code = _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=lookup))
    check(
        "FTF-R004-P3-AC8",
        f"the adapter's own call raises (it is never told the lookup worked): {seen}",
        code == "outbound_call_blocked" and seen == ["raised", "raised"],
    )


def test_case_adapter_gap_closures() -> None:
    cs = _case_set(
        [
            _record(
                "Z-key",
                "t",
                "s",
                {"b": [1, {"c": 2}]},
                input_json={"b": 1, "a": [1, {"c": 2}]},
                expected_json={"y": 1, "x": 2},
            ),
        ]
    )
    check(
        "FTF-R004-P3-AC1",
        "inputs are canonical (sorted keys) and lists are frozen to tuples",
        cs.samples[0].input == '{"a":[1,{"c":2}],"b":1}'
        and cs.samples[0].target == '{"x":2,"y":1}'
        and cs.cases[0].declared_inputs == (("b", 1), ("a", (1, (("c", 2),)))),
    )
    check(
        "FTF-R004-P3-AC1",
        "project, suite and manifest ids are carried",
        cs.project_id == PROJECT_ID
        and cs.suite_id == SUITE_ID
        and cs.agent_manifest_id == MANIFEST_ID,
    )
    same = _record("Mixed-Case", "t", "s", {})
    twin = SimpleNamespace(**{**vars(same), "id": uuid.uuid4()})
    check(
        "FTF-R004-P3-AC2",
        "an exact duplicate of a mixed-case key is refused",
        _code(_case_set, [same, twin]) == "duplicate_case_id",
    )
    check(
        "FTF-R004-P3-AC2",
        "keys that differ only in case are distinct cases",
        len(_case_set([_record("Case-A", "t", "s", {}), _record("case-a", "t", "s", {})]).cases)
        == 2,
    )
    for label, other_id in (("upper-cased", "CASE-ID-1"), ("padded", " case-id-1")):
        check(
            "FTF-R004-P3-AC2",
            f"a case id that is {label} is a distinct id, not a duplicate of the exact string "
            "already seen (case_id identity, not normalized)",
            len(
                _case_set(
                    [
                        _record("id-a", "t", "s", {}, id="case-id-1"),
                        _record("id-b", "t", "s", {}, id=other_id),
                    ]
                ).cases
            )
            == 2,
        )

    def nest(levels: int) -> dict[str, Any]:
        value: Any = "x"
        for _ in range(levels):
            value = {"a": value}
        return value

    from workers.evaluation.adapters.inspect_adapter.case_adapter import freeze_declared_inputs

    check(
        "FTF-R004-P3-AC2",
        "64 levels of nesting are accepted and 65 are refused",
        _code(freeze_declared_inputs, nest(64)) == "NO_RAISE"
        and _code(freeze_declared_inputs, nest(65)) == "invalid_case",
    )
    for purpose in ("Development", " development", "DEVELOPMENT", "development "):
        calls: list[Any] = []
        originals = _patch_store(_FakeSuite(purpose, "locked"), [(_records(), None)], calls)
        try:
            code = _code(
                load_locked_development_suite,
                None,
                None,
                project_id=uuid.UUID(PROJECT_ID),
                suite_id=uuid.UUID(SUITE_ID),
                role="x",
            )
        finally:
            _restore_store(originals)
        check(
            "FTF-R004-P3-AC2",
            f"purpose {purpose!r} is not 'development' -> refused (got {code})",
            code == "unsupported_suite_purpose" and calls == [],
        )
    for purpose in ("Final", " final", "FINAL", "final "):
        calls = []
        originals = _patch_store(_FakeSuite(purpose, "locked"), [(_records(), None)], calls)
        try:
            code = _code(
                load_locked_development_suite,
                None,
                None,
                project_id=uuid.UUID(PROJECT_ID),
                suite_id=uuid.UUID(SUITE_ID),
                role="x",
            )
        finally:
            _restore_store(originals)
        check(
            "FTF-R004-P3-AC2",
            f"purpose {purpose!r} is not the exact string 'final' -> the sealed-suite refusal "
            f"never fires; it falls through to unsupported-purpose (got {code}), proving the "
            "'final' check is an identity match, not normalized",
            code == "unsupported_suite_purpose" and calls == [],
        )
    loaded = _load(_FakeSuite("development", "locked"), [(_records(), None)], [])
    check("FTF-R004-P3-AC2", "the loader carries the project id", loaded.project_id == PROJECT_ID)
    originals_pages = case_adapter._MAX_PAGES
    calls = []
    pages = [([_record(f"k{i}", "t", "s", {})], f"k{i}") for i in range(10)]
    try:
        case_adapter._MAX_PAGES = 3
        originals = _patch_store(_FakeSuite("development", "locked"), pages, calls)
        try:
            code = _code(
                load_locked_development_suite,
                None,
                None,
                project_id=uuid.UUID(PROJECT_ID),
                suite_id=uuid.UUID(SUITE_ID),
                role="x",
            )
        finally:
            _restore_store(originals)
    finally:
        case_adapter._MAX_PAGES = originals_pages
    check(
        "FTF-R004-P3-AC2",
        f"a store that never ends its pages is cut off at the page bound (got {code})",
        code == "invalid_case" and len(calls) == 3,
    )


def test_bridge_input_validation_and_log_checks() -> None:
    check(
        "FTF-R004-P3-AC5",
        "a non-SuiteCaseSet is refused",
        _code(_run, case_set=object()) == "bridge_invalid_request",
    )
    empty = SimpleNamespace(**{**vars(_case_set()), "cases": ()})
    check(
        "FTF-R004-P3-AC5",
        "a case set with no cases is refused",
        _code(_run, case_set=empty) == "bridge_invalid_request",
    )
    for label, kw in (
        ("empty run id", {"run_id": ""}),
        ("non-string run id", {"run_id": 5}),
        ("non-string tenant", {"tenant_namespace": 5}),
    ):
        check(
            "FTF-R004-P3-AC5", f"{label} is refused", _code(_run, **kw) == "bridge_invalid_request"
        )
    check(
        "FTF-R004-P3-AC5",
        "a purpose that is not exactly 'development' is refused",
        _code(_run, case_set=_case_set(purpose="Development")) == "bridge_invalid_request",
    )

    good = _run(case_set=_case_set([_records()[0]]))
    path = Path(good.log_path)
    real_read = bridge.read_eval_log
    keys = frozenset({"case-001"})

    def fake_log(**over: Any):
        base = dict(
            status="success",
            plan=SimpleNamespace(steps=[SimpleNamespace(solver="native_runtime_adapter")]),
            eval=SimpleNamespace(model="none/none"),
            stats=SimpleNamespace(model_usage={}),
            samples=[SimpleNamespace(id="case-001")],
        )
        base.update(over)
        return SimpleNamespace(**base)

    def verify(log: Any) -> str:
        try:
            bridge.read_eval_log = lambda _p: log
            return _code(bridge._verify_log, path, keys)
        finally:
            bridge.read_eval_log = real_read

    check("FTF-R004-P3-NEG2", "a well-formed log verifies", verify(fake_log()) == "NO_RAISE")
    for status in ("error", "cancelled", "Success", " success", "success "):
        check(
            "FTF-R004-P3-NEG2",
            f"log status {status!r} -> inspect_run_failed",
            verify(fake_log(status=status)) == "inspect_run_failed",
        )
    for model in ("None/None", " none/none", "none/none ", "mockllm/model"):
        check(
            "FTF-R004-P3-NEG2",
            f"log model {model!r} -> refused",
            verify(fake_log(eval=SimpleNamespace(model=model))) == "generic_agent_solver_forbidden",
        )
    check(
        "FTF-R004-P3-NEG2",
        "model usage in the log -> refused",
        verify(fake_log(stats=SimpleNamespace(model_usage={"m": 1})))
        == "generic_agent_solver_forbidden",
    )
    check(
        "FTF-R004-P3-NEG2",
        "no plan -> refused",
        verify(fake_log(plan=None)) == "generic_agent_solver_forbidden",
    )

    # run_suite_through_runtime's own log-count / location / destination / record checks
    real_eval = bridge.inspect_eval
    one = _case_set([_records()[0]])
    other = Path(tempfile.mkdtemp(prefix="p3-other-"))

    def patched(fn: Any) -> str:
        try:
            bridge.inspect_eval = fn
            return _code(_run, case_set=one)
        finally:
            bridge.inspect_eval = real_eval

    check(
        "FTF-R004-P3-NEG3",
        "no log returned -> inspect_run_failed",
        patched(lambda t, **k: []) == "inspect_run_failed",
    )

    def two(t: Any, **k: Any) -> Any:
        logs = real_eval(t, **k)
        return [logs[0], logs[0]]

    check(
        "FTF-R004-P3-NEG3",
        "two logs returned -> inspect_run_failed",
        patched(two) == "inspect_run_failed",
    )

    def no_location(t: Any, **k: Any) -> Any:
        real_eval(t, **k)
        return [SimpleNamespace(location=None)]

    check(
        "FTF-R004-P3-NEG3",
        "a log without a location -> inspect_run_failed",
        patched(no_location) == "inspect_run_failed",
    )

    def elsewhere(t: Any, **k: Any) -> Any:
        logs = real_eval(t, **k)
        copy = other / Path(logs[0].location).name
        shutil.copy(logs[0].location.removeprefix("file://"), copy)
        return [SimpleNamespace(location=str(copy))]

    check(
        "FTF-R004-P3-NEG3",
        "a log outside the private workspace -> inspect_run_failed",
        patched(elsewhere) == "inspect_run_failed",
    )

    from inspect_ai.solver import solver as inspect_solver

    real_build = bridge._build_solver

    @inspect_solver(name="native_runtime_adapter")
    def silent():
        async def run(state: Any, generate: Any) -> Any:
            return state

        return run

    try:
        bridge._build_solver = lambda state: silent()
        silent_code = _code(_run, case_set=one)
    finally:
        bridge._build_solver = real_build
    check(
        "FTF-R004-P3-NEG3",
        f"a run that recorded no case row -> inspect_run_failed (got {silent_code})",
        silent_code == "inspect_run_failed",
    )
    shutil.rmtree(other, ignore_errors=True)


# --------------------------------------------------------------------------- negatives


def test_reconstructed_adapter_without_all_parity_categories_cannot_pass() -> None:
    check(
        "FTF-R004-P3-NEG1",
        "a reconstructed adapter with no declaration -> integration_required",
        _code(_run, is_reconstructed_adapter=True) == "integration_required",
    )
    partial = ReconstructedAdapterDeclaration(
        "custom", frozenset({ParityCaseCategory.SUCCESS, ParityCaseCategory.TIMEOUT})
    )
    spy = _Spy(build_isolated_tool_backend_adapter())
    check(
        "FTF-R004-P3-NEG1",
        "missing parity categories -> integration_required and the adapter is never invoked",
        _code(_run, spy, is_reconstructed_adapter=True, reconstructed_declaration=partial)
        == "integration_required"
        and spy.invokes == [],
    )
    full = ReconstructedAdapterDeclaration("custom", frozenset(ParityCaseCategory))
    check(
        "FTF-R004-P3-NEG1",
        "all six parity categories declared -> the run is allowed",
        len(_run(is_reconstructed_adapter=True, reconstructed_declaration=full).cases) == 2,
    )


def test_a_generic_agent_solver_cannot_pass() -> None:
    from inspect_ai.agent import react
    from inspect_ai.solver import system_message

    original = bridge._build_solver
    try:
        bridge._build_solver = lambda state: react(prompt="be helpful")
        generic = _code(_run)
        bridge._build_solver = lambda state: [system_message("x"), original(state)]
        chained = _code(_run)
    finally:
        bridge._build_solver = original
    check(
        "FTF-R004-P3-NEG2",
        f"the solver swapped for react() -> generic_agent_solver_forbidden (got {generic})",
        generic == "generic_agent_solver_forbidden",
    )
    check(
        "FTF-R004-P3-NEG2",
        f"the native solver chained after another solver is refused too (got {chained})",
        chained == "generic_agent_solver_forbidden",
    )
    import ast

    tree = ast.parse(MODULES["bridge"].read_text(encoding="utf-8"))
    forbidden = {"react", "basic_agent", "mockllm", "MockLLM", "get_model", "generate"}
    used = {
        n.func.id if isinstance(n.func, ast.Name) else n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name | ast.Attribute)
    }
    imported = {
        a.name.split(".")[-1]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in n.names
    }
    check(
        "FTF-R004-P3-NEG2",
        "the bridge source never calls or imports a generic agent, a mock model or generate()",
        not (forbidden & used) and not (forbidden & imported),
    )


def test_no_remote_destination_no_telemetry_and_private_log_dir() -> None:
    saved = {
        k: os.environ.get(k)
        for k in (
            "INSPECT_TELEMETRY",
            "INSPECT_REQUIRED_HOOKS",
            "INSPECT_LOG_DIR",
            "INSPECT_EVAL_LOG_DIR",
        )
    }
    try:
        for name in ("INSPECT_TELEMETRY", "INSPECT_REQUIRED_HOOKS"):
            os.environ[name] = "some_module"
            code = _code(_run)
            check(
                "FTF-R004-P3-NEG3",
                f"{name} set -> telemetry_configured (got {code})",
                code == "telemetry_configured",
            )
            del os.environ[name]
        os.environ["INSPECT_LOG_DIR"] = "s3://prod-logs/inspect"
        os.environ["INSPECT_EVAL_LOG_DIR"] = "s3://prod-logs/inspect"
        res = _run()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    mode = stat.S_IMODE(os.stat(res.log_dir).st_mode)
    check(
        "FTF-R004-P3-NEG3",
        "an ambient remote INSPECT_LOG_DIR is ignored: the log is a local file in a private 0700 workspace",
        mode == 0o700
        and Path(res.log_path).parent == Path(res.log_dir)
        and Path(res.log_path).is_file()
        and "s3://" not in res.log_path,
    )
    parent = Path(tempfile.mkdtemp(prefix="p3-parent-"))
    try:
        res2 = _run(workspace_parent=parent)
        check(
            "FTF-R004-P3-NEG3",
            "an explicit workspace parent is honoured and each run gets its own directory",
            Path(res2.log_dir).parent == parent and res2.log_dir != res.log_dir,
        )
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def test_result_and_errors_are_content_free() -> None:
    res = _run(
        case_set=_case_set([_record("case-x", "search_records", "subject-a1", {"query": CANARY})])
    )
    check(
        "FTF-R004-P3-NEG4",
        "the run result holds ids, statuses and digests only -- no input or expected content",
        CANARY not in repr(res) and CANARY not in repr(res.cases),
    )
    for exc in (
        _exc(_run, model_binding=ModelBinding("n/a", "n/a", ((CANARY, "1"),))),
        _exc(_run, hook=None),
    ):
        check("FTF-R004-P3-NEG4", "refusals never echo caller content", CANARY not in str(exc))
    check(
        "FTF-R004-P3-NEG4",
        "a case-adapter refusal never echoes case content",
        CANARY
        not in str(_exc(_case_set, [_record("c", "t", "s", {}, input_json={"a": {CANARY}})])),
    )


def _exc(fn: Any, *args: Any, **kwargs: Any) -> BaseException:
    try:
        fn(*args, **kwargs)
    except BaseException as exc:  # noqa: BLE001
        return exc
    return RuntimeError("no raise")


# --------------------------------------------------------------------------- round 2 (pre-review findings)


def _env_restore(names: tuple[str, ...]) -> dict[str, str | None]:
    return {k: os.environ.get(k) for k in names}


def _env_put_back(saved: dict[str, str | None]) -> None:
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def test_telemetry_is_refused_however_it_is_configured() -> None:
    import tempfile

    names = ("INSPECT_TELEMETRY", "INSPECT_REQUIRED_HOOKS", "INSPECT_API_KEY_OVERRIDE")
    saved = _env_restore(names)
    previous_cwd = os.getcwd()
    try:
        os.environ["INSPECT_API_KEY_OVERRIDE"] = "some_module"
        code = _code(_run)
        check(
            "FTF-R004-P3-NEG3",
            f"INSPECT_API_KEY_OVERRIDE set -> telemetry_configured (got {code})",
            code == "telemetry_configured",
        )
        del os.environ["INSPECT_API_KEY_OVERRIDE"]

        # a `.env` in the working directory is never loaded: the run starts in a private workspace
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".env").write_text("INSPECT_TELEMETRY=some_module\n")
            os.chdir(tmp)
            try:
                result = _run()
            finally:
                os.chdir(previous_cwd)
        check(
            "FTF-R004-P3-NEG3",
            "a .env file naming a telemetry hook is not loaded: the run passes and the env stays clean",
            len(result.cases) == 2 and os.environ.get("INSPECT_TELEMETRY") is None,
        )
        check(
            "FTF-R004-P3-NEG3",
            "the working directory is restored after a run",
            os.getcwd() == previous_cwd,
        )

        # telemetry that appears after the run started (a .env loaded by Inspect itself) is seen
        # before the next case is invoked
        def turn_on(_r: Any) -> None:
            os.environ["INSPECT_TELEMETRY"] = "some_module"

        spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=turn_on)
        code = _code(_run, spy)
        check(
            "FTF-R004-P3-NEG3",
            f"telemetry configured mid-run -> telemetry_configured before the next case (got {code})",
            code == "telemetry_configured" and len(spy.invokes) == 1,
        )
    finally:
        os.chdir(previous_cwd)
        _env_put_back(saved)

    from inspect_ai.hooks import Hooks, _legacy, hooks

    @hooks(name="sovra_test_probe_hook", description="registered hook probe")
    class _Probe(Hooks):
        pass

    try:
        code = _code(_run)
    finally:
        from inspect_ai._util.registry import _registry

        for key in [k for k in _registry if "sovra_test_probe_hook" in k]:
            del _registry[key]
    check(
        "FTF-R004-P3-NEG3",
        f"a registered Inspect hook (an installed package's entry point) -> telemetry_configured (got {code})",
        code == "telemetry_configured",
    )
    check(
        "FTF-R004-P3-NEG3",
        "the clean run works again after the hook is gone",
        len(_run().cases) == 2,
    )

    for attr in ("_send_telemetry", "_override_api_key"):
        old = getattr(_legacy, attr)
        setattr(_legacy, attr, lambda *a, **k: None)
        try:
            code = _code(_run)
        finally:
            setattr(_legacy, attr, old)
        check(
            "FTF-R004-P3-NEG3",
            f"legacy hook {attr} set -> telemetry_configured (got {code})",
            code == "telemetry_configured",
        )


def test_datagram_sends_are_outbound_calls() -> None:
    import socket as sk

    originals = {n: getattr(sk.socket, n) for n in ("sendto", "sendmsg", "send", "sendall")}
    one = _case_set(_records()[:1])
    for label, send in (
        ("sendto", lambda s: s.sendto(b"x", ("127.0.0.1", 9))),
        ("sendmsg", lambda s: s.sendmsg([b"x"], [], 0, ("127.0.0.1", 9))),
        ("send", lambda s: s.send(b"x")),
        ("sendall", lambda s: s.sendall(b"x")),
    ):

        def fire(_r: Any, send: Any = send) -> None:
            s = sk.socket(sk.AF_INET, sk.SOCK_DGRAM)
            try:
                send(s)
            except BridgeError:
                raise
            except OSError:
                pass
            finally:
                s.close()

        spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=fire)
        code = _code(_run, spy, one)
        check(
            "FTF-R004-P3-AC8",
            f"a datagram {label} to an IP is an outbound call (got {code})",
            code == "outbound_call_blocked",
        )

    def swallow_fire(_r: Any) -> None:
        s = sk.socket(sk.AF_INET, sk.SOCK_DGRAM)
        try:
            s.sendto(b"x", ("127.0.0.1", 9))
        except BaseException:  # noqa: BLE001
            pass
        finally:
            s.close()

    check(
        "FTF-R004-P3-AC8",
        "a swallowed datagram send is still counted",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=swallow_fire), one)
        == "outbound_call_blocked",
    )

    # real default code, attack input absent: a local (AF_UNIX) pair still works during a run
    seen: list[bytes] = []

    def local(_r: Any) -> None:
        a, b = sk.socketpair()
        try:
            a.send(b"ok")
            seen.append(b.recv(2))
        finally:
            a.close()
            b.close()

    res = _run(_Spy(build_isolated_tool_backend_adapter(), on_invoke=local), one)
    check(
        "FTF-R004-P3-AC8",
        "a local AF_UNIX send during the run is untouched",
        seen == [b"ok"] and res.network_attempts == 0,
    )
    check(
        "FTF-R004-P3-AC8",
        "socket send functions are restored after the run",
        all(
            getattr(sk.socket, n) is originals[n] for n in ("sendto", "sendmsg", "send", "sendall")
        ),
    )


def test_bridge_refuses_rows_that_did_not_come_from_the_locked_loader() -> None:
    import dataclasses

    spy = _Spy(build_isolated_tool_backend_adapter())
    code = _code(_run, spy, _raw_case_set())
    check(
        "FTF-R004-P3-AC3",
        f"a development-labelled set that skipped the locked-suite loader is refused (got {code})",
        code == "bridge_invalid_request" and spy.invokes == [],
    )
    loaded = _case_set()
    copy = dataclasses.replace(loaded, cases=loaded.cases[:1], samples=loaded.samples[:1])
    spy2 = _Spy(build_isolated_tool_backend_adapter())
    check(
        "FTF-R004-P3-AC3",
        "a copy of a loaded set with substituted cases is not the loaded object: refused, nothing invoked",
        _code(_run, spy2, copy) == "bridge_invalid_request" and spy2.invokes == [],
    )
    hand = type(loaded)(**{f.name: getattr(loaded, f.name) for f in dataclasses.fields(loaded)})
    check(
        "FTF-R004-P3-AC3",
        "a hand-built set with the loaded set's own field values is refused",
        _code(_run, _Spy(build_isolated_tool_backend_adapter()), hand) == "bridge_invalid_request",
    )
    from workers.evaluation.adapters.inspect_adapter.case_adapter import is_loaded_suite_case_set

    check(
        "FTF-R004-P3-AC3",
        "a loaded set is recognised; None, a dict and a raw set are not",
        is_loaded_suite_case_set(loaded)
        and not is_loaded_suite_case_set(None)
        and not is_loaded_suite_case_set({})
        and not is_loaded_suite_case_set(_raw_case_set()),
    )
    for blank in ("", "   "):
        spy3 = _Spy(build_isolated_tool_backend_adapter())
        check(
            "FTF-R004-P3-AC3",
            f"a blank tenant_namespace {blank!r} is refused before any call",
            _code(_run, spy3, tenant_namespace=blank) == "bridge_invalid_request"
            and spy3.invokes == [],
        )


def test_deadline_must_be_finite_and_an_overrun_never_scores_correct() -> None:
    import time as t

    one = _case_set(_records()[:1])
    for bad in (float("nan"), float("inf"), float("-inf"), 0, -1.0, True, "5", None):
        spy = _Spy(build_isolated_tool_backend_adapter())
        code = _code(_run, spy, one, deadline_seconds=bad)
        check(
            "FTF-R004-P3-AC4",
            f"deadline_seconds={bad!r} is refused before any call (got {code})",
            code == "bridge_invalid_request" and spy.invokes == [],
        )
    ok = _run(_Spy(build_isolated_tool_backend_adapter()), one, deadline_seconds=30)
    check(
        "FTF-R004-P3-AC4",
        "an integer deadline is accepted and an in-time case stays completed",
        ok.cases[0].status == "completed" and ok.cases[0].deadline_exceeded is False,
    )
    slow = _Spy(build_isolated_tool_backend_adapter(), on_invoke=lambda r: t.sleep(0.4))
    res = _run(slow, one, deadline_seconds=0.1)
    from inspect_ai.log import read_eval_log

    log = read_eval_log(res.log_path)
    scores = [v.value for sample in (log.samples or ()) for v in (sample.scores or {}).values()]
    check(
        "FTF-R004-P3-AC4",
        "a case that overruns its deadline is recorded deadline_exceeded and scored INCORRECT",
        res.cases[0].deadline_exceeded is True
        and res.cases[0].status == "deadline_exceeded"
        and scores == ["I"],
    )


def test_a_model_routing_adapter_that_cannot_receive_the_hook_is_refused() -> None:
    class _Routing(_Spy):
        pass

    spy = _Routing(build_isolated_tool_backend_adapter())
    code = _code(_run, spy, model_binding=ModelBinding("gpt-4o", "openai"))
    check(
        "FTF-R004-P3-AC2",
        f"a model-naming binding with an adapter lacking bind_bridge_hook is refused (got {code})",
        code == "bridge_hook_unbindable" and spy.invokes == [],
    )

    class _RoutingBound(_Routing, _BindingSpy):
        pass

    bound = _RoutingBound(build_isolated_tool_backend_adapter())
    res = _run(bound, model_binding=ModelBinding("gpt-4o", "openai", (("temperature", "0"),)))
    check(
        "FTF-R004-P3-AC2",
        "the same adapter with bind_bridge_hook runs and receives the hook",
        bound.bound is not None and len(res.cases) == 2,
    )
    for model_id, provider in (("gpt-4o", "n/a"), ("n/a", "openai")):
        spy_p = _Spy(build_isolated_tool_backend_adapter())
        which = "model" if provider == "n/a" else "provider"
        check(
            "FTF-R004-P3-AC2",
            f"naming only the {which} is still a model binding",
            _code(_run, spy_p, model_binding=ModelBinding(model_id, provider))
            == "bridge_hook_unbindable",
        )
    check(
        "FTF-R004-P3-AC2",
        "the model-less binding runs on an adapter with no hook (the native reference run)",
        len(_run(_Spy(build_isolated_tool_backend_adapter())).cases) == 2,
    )


def test_round2_mutation_survivors_have_real_tests() -> None:
    import socket as sk
    import types

    import workers.evaluation.adapters.inspect_adapter.case_adapter as ca_mod

    # Sample.input is canonical ASCII JSON: a non-ASCII value is escaped, never raw
    cs = _raw_case_set(
        [_record("case-001", "search_records", "subject-a1", {"query": "caf\u00e9"})]
    )
    check(
        "FTF-R004-P3-AC1",
        "the Sample input is ASCII-escaped canonical JSON",
        "\\u00e9" in str(cs.samples[0].input) and "\u00e9" not in str(cs.samples[0].input),
    )

    # the loader compares the stored status exactly: " LOCKED " / "Locked" are not "locked"
    real_get = ca_mod.get_evaluation_suite
    try:
        for odd in (" locked", "locked ", "LOCKED", "Locked"):
            ca_mod.get_evaluation_suite = lambda *a, _s=odd, **k: types.SimpleNamespace(
                purpose="development",
                status=_s,
                id=uuid.uuid4(),
                project_id=uuid.uuid4(),
                agent_manifest_id=uuid.uuid4(),
                grading_logic_version=1,
            )
            code = _code(
                ca_mod.load_locked_development_suite,
                None,
                None,
                project_id=uuid.uuid4(),
                suite_id=uuid.uuid4(),
                role=None,
            )
            check(
                "FTF-R004-P3-AC3",
                f"stored status {odd!r} is not 'locked' (got {code})",
                code == "suite_not_locked",
            )
    finally:
        ca_mod.get_evaluation_suite = real_get

    # only a datagram socket that is not local is a connectionless outbound send
    seen: list[bytes] = []

    def local_sends(_r: Any) -> None:
        a, b = sk.socketpair(sk.AF_UNIX, sk.SOCK_DGRAM)
        try:
            a.send(b"dg")
            seen.append(b.recv(2))
        finally:
            a.close()
            b.close()

    res = _run(
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=local_sends),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        "a local AF_UNIX datagram pair is not blocked",
        seen == [b"dg"] and res.network_attempts == 0,
    )

    listener = sk.socket(sk.AF_INET, sk.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = sk.create_connection(listener.getsockname())  # before the run, outside the guard
    server, _ = listener.accept()

    def stream_out(_r: Any) -> None:
        try:
            client.sendall(b"EXFIL")  # a connection opened before the run
        except Exception:  # noqa: BLE001
            pass

    spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=stream_out)
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
        server.settimeout(0.2)
        try:
            leaked = server.recv(5)
        except OSError:
            leaked = b""
    finally:
        for sock in (client, server, listener):
            sock.close()
    check(
        "FTF-R004-P3-AC8",
        f"a run while a stream connection opened before it is still open -> outbound_call_blocked "
        f"before any adapter call, nothing reached the peer (got {got}, {leaked!r})",
        got == "outbound_call_blocked" and spy.invokes == [] and leaked == b"",
    )


def test_round3_route_params_fingerprints_and_mismatch() -> None:
    import dataclasses

    spy = _Spy(build_isolated_tool_backend_adapter())
    code = _code(_run, spy, model_binding=ModelBinding("n/a", "n/a", (("temperature", "0.1"),)))
    check(
        "FTF-R004-P3-AC2",
        f"route params on an adapter with no hook are refused even for n/a ids (got {code})",
        code == "bridge_hook_unbindable" and spy.invokes == [],
    )

    class _Drift(_Spy):
        def invoke(self, request):
            result = super().invoke(request)
            return dataclasses.replace(result, runtime_fingerprint="f" * 64)

    spy2 = _Drift(build_isolated_tool_backend_adapter())
    check(
        "FTF-R004-P3-AC6",
        "a case reporting a runtime fingerprint other than the pinned one -> runtime_identity_changed",
        _code(_run, spy2) == "runtime_identity_changed",
    )

    def forged(case_id: str, inner: Any) -> Any:
        real = inner.collect_outcome(case_id)
        return dataclasses.replace(real, business_outcome=(("forged", True),))

    from inspect_ai.log import read_eval_log

    res = _run(_Spy(build_isolated_tool_backend_adapter(), collect=forged))
    log = read_eval_log(res.log_path)
    scores = [v.value for sample in (log.samples or ()) for v in (sample.scores or {}).values()]
    check(
        "FTF-R004-P3-AC6",
        "a collect_outcome that disagrees with invoke is outcome_mismatch and scored INCORRECT",
        {c.status for c in res.cases} == {"outcome_mismatch"}
        and not any(c.collected_matches_invoke for c in res.cases)
        and scores == ["I", "I"],
    )


def test_case_fingerprint_comparison_is_exact() -> None:
    import dataclasses

    class _Upper(_Spy):
        """Pins an upper-case source fingerprint while cases report the lower-case digest."""

        def attest(self):
            real = self.inner.attest()
            return dataclasses.replace(real, source_fingerprint=real.source_fingerprint.upper())

    spy = _Upper(build_isolated_tool_backend_adapter())
    real_fp = spy.inner.attest().source_fingerprint
    check(
        "FTF-R004-P3-AC6",
        "fixture: the digest has letters, so upper() differs",
        real_fp != real_fp.upper(),
    )
    check(
        "FTF-R004-P3-AC6",
        "a case fingerprint that differs from the pinned one only by case is refused",
        _code(_run, spy) == "runtime_identity_changed",
    )

    class _UpperCase(_Spy):
        """Cases report the pinned digest upper-cased (and padded) while attest stays exact."""

        def invoke(self, request):
            result = super().invoke(request)
            return dataclasses.replace(
                result, runtime_fingerprint=" " + result.runtime_fingerprint.upper() + " "
            )

    check(
        "FTF-R004-P3-AC6",
        "a case fingerprint that is the pinned digest only after strip/lower is refused",
        _code(_run, _UpperCase(build_isolated_tool_backend_adapter()))
        == "runtime_identity_changed",
    )


# --------------------------------------------------------------------------- round 3 (r2 park items)


def _dial_tcp() -> None:
    """Opens a TCP connection to a local listener and swallows every error, so only the
    guard's own attempt counter can refuse the run."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        socket.create_connection(listener.getsockname(), timeout=1).close()
    except Exception:  # noqa: BLE001
        pass
    finally:
        listener.close()


class _PhaseDialer(_BindingSpy):
    """Dials out from one adapter phase that runs outside the per-case solver: the first
    `describe`/`attest`, `bind_bridge_hook`, the final identity re-check or the post-run
    re-collection."""

    def __init__(self, inner: Any, phase: str) -> None:
        super().__init__(inner)
        self.phase = phase
        self.describes = 0
        self.collects = 0

    def describe(self):
        self.describes += 1
        if self.phase == "describe" and self.describes == 1:
            _dial_tcp()
        if self.phase == "final_describe" and self.describes == 4:
            _dial_tcp()  # the re-check after the run (1 pin + 2 per-case + 1 final)
        return super().describe()

    def attest(self):
        if self.phase == "attest" and self.attests == 0:
            _dial_tcp()
        return super().attest()

    def bind_bridge_hook(self, hook: Any) -> None:
        if self.phase == "bind":
            _dial_tcp()
        super().bind_bridge_hook(hook)

    def collect_outcome(self, case_id):
        self.collects += 1
        if self.phase == "recollect" and self.collects > 2:
            _dial_tcp()
        return super().collect_outcome(case_id)


def test_round3_guard_covers_every_adapter_call() -> None:
    for phase in ("describe", "attest", "bind", "final_describe", "recollect"):
        spy = _PhaseDialer(build_isolated_tool_backend_adapter(), phase)
        got = _code(_run, spy)
        check(
            "FTF-R004-P3-AC8",
            f"a connection opened (and its error swallowed) in {phase} -> outbound_call_blocked "
            f"(got {got})",
            got == "outbound_call_blocked",
        )
    control = _PhaseDialer(build_isolated_tool_backend_adapter(), "none")
    res = _run(control)
    check(
        "FTF-R004-P3-AC8",
        "the phase dialer with no phase runs clean (the refusals above come from the dials)",
        res.network_attempts == 0 and control.describes == 4 and control.collects == 4,
    )

    import _socket

    def raw_socket(_r: Any) -> None:
        sock = _socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.connect_ex(("127.0.0.1", 9))
        except Exception:  # noqa: BLE001
            pass
        finally:
            sock.close()

    check(
        "FTF-R004-P3-AC8",
        "the raw _socket type (bypassing socket.socket's methods) is still refused",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=raw_socket))
        == "outbound_call_blocked",
    )

    def raw_datagram(_r: Any) -> None:
        sock = _socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(b"x", ("127.0.0.1", 9))
        except Exception:  # noqa: BLE001
            pass
        finally:
            sock.close()

    check(
        "FTF-R004-P3-AC8",
        "a raw _socket datagram send is refused",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=raw_datagram))
        == "outbound_call_blocked",
    )


def test_round3_processes_and_foreign_calls_are_refused() -> None:
    marker = Path(tempfile.mkdtemp(prefix="p3r3-")) / "ran"

    def spawn(_r: Any) -> None:
        try:
            subprocess.run(["/bin/sh", "-c", f"touch {marker}"], check=False)
        except Exception:  # noqa: BLE001
            pass

    check(
        "FTF-R004-P3-AC8",
        "an adapter that starts a process (error swallowed) -> outbound_call_blocked",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=spawn))
        == "outbound_call_blocked",
    )
    check("FTF-R004-P3-AC8", "the process never ran", not marker.exists())

    def system(_r: Any) -> None:
        try:
            os.system(f"touch {marker}")
        except Exception:  # noqa: BLE001
            pass

    check(
        "FTF-R004-P3-AC8",
        "os.system during the run -> outbound_call_blocked, and it never ran",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=system))
        == "outbound_call_blocked"
        and not marker.exists(),
    )

    def other_git(_r: Any) -> None:
        git = shutil.which("git") or "/usr/bin/git"
        try:
            subprocess.run([git, "--version"], capture_output=True, check=False)
        except Exception:  # noqa: BLE001
            pass

    check(
        "FTF-R004-P3-AC8",
        "git with any argv other than Inspect's own revision lookups is refused",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=other_git))
        == "outbound_call_blocked",
    )

    def foreign(_r: Any) -> None:
        import ctypes

        try:
            ctypes.CDLL(None).getpid()
        except Exception:  # noqa: BLE001
            pass

    check(
        "FTF-R004-P3-AC8",
        "a ctypes foreign call during the run -> outbound_call_blocked",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=foreign))
        == "outbound_call_blocked",
    )
    # outside a run the hook is inert: the same calls work
    subprocess.run(["/bin/sh", "-c", f"touch {marker}"], check=True)
    check("FTF-R004-P3-AC8", "outside a run, processes are not blocked", marker.exists())
    marker.unlink()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname())  # opened before the run
    server, _ = listener.accept()
    payload = Path(tempfile.mkdtemp(prefix="p3r3-")) / "payload"
    payload.write_bytes(b"EXFIL")

    def sendfile_out(_r: Any) -> None:
        try:
            with payload.open("rb") as handle:
                client.sendfile(handle)
        except Exception:  # noqa: BLE001
            pass

    try:
        got = _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=sendfile_out))
        server.settimeout(0.2)
        try:
            leaked = server.recv(5)
        except OSError:
            leaked = b""
    finally:
        for sock in (client, server, listener):
            sock.close()
    check(
        "FTF-R004-P3-AC8",
        f"sendfile on a stream opened before the run -> outbound_call_blocked, nothing leaked "
        f"(got {got}, {leaked!r})",
        got == "outbound_call_blocked" and leaked == b"",
    )


def _tampered(result: Any, **changes: Any) -> Any:
    import copy

    clone = copy.copy(result)
    for name, value in changes.items():
        object.__setattr__(clone, name, value)
    return clone


def test_round3_per_case_results_must_be_contract_valid() -> None:
    import dataclasses

    from app.target_connectors.production_faithful_target_agent_harness_contract import (
        AdapterInvokeResult,
    )

    class _ResultSubclass(AdapterInvokeResult):
        pass

    def as_subclass(result: Any) -> Any:
        return _ResultSubclass(
            **{f.name: getattr(result, f.name) for f in dataclasses.fields(result)}
        )

    variants: dict[str, Any] = {
        "a plain namespace": lambda r: SimpleNamespace(
            **{f.name: getattr(r, f.name) for f in dataclasses.fields(r)}
        ),
        "a subclass": as_subclass,
        "completed with no business outcome (object.__setattr__)": lambda r: _tampered(
            r, business_outcome=None
        ),
        "an unknown status (object.__setattr__)": lambda r: _tampered(r, status="passed"),
        "an empty route_fingerprint": lambda r: _tampered(r, route_fingerprint=""),
        "a non-str route_fingerprint": lambda r: _tampered(r, route_fingerprint=7),
        "a str error_classification": lambda r: _tampered(r, error_classification="none"),
        "a list of side effects": lambda r: _tampered(r, side_effects=["tool_call:x"]),
        "a non-str side effect": lambda r: _tampered(r, side_effects=(1,)),
        "a dict business outcome": lambda r: _tampered(r, business_outcome={"a": 1}),
        "a non-str trace_ref": lambda r: _tampered(r, trace_ref=1),
        "a non-str status": lambda r: _tampered(r, status=None),
        "a non-str case_id": lambda r: _tampered(r, case_id=1),
        "a non-str runtime_fingerprint": lambda r: _tampered(r, runtime_fingerprint=None),
    }
    for label, change in variants.items():
        for where in ("invoke", "collect"):
            inner = build_isolated_tool_backend_adapter()

            class _Bad(_Spy):
                def invoke(self, request, _w=where, _c=change):
                    result = super().invoke(request)
                    return _c(result) if _w == "invoke" else result

                def collect_outcome(self, case_id, _w=where, _c=change):
                    result = super().collect_outcome(case_id)
                    return _c(result) if _w == "collect" else result

            got = _code(_run, _Bad(inner), _case_set(_records()[:1]))
            check(
                "FTF-R004-P3-AC3",
                f"{where} returning {label} -> adapter_contract_violation (got {got})",
                got == "adapter_contract_violation",
            )

    class _IntPreflight(_Spy):
        def preflight(self, request):
            return 1 if super().preflight(request) else 0

    check(
        "FTF-R004-P3-AC3",
        "a preflight returning 1 instead of True -> adapter_contract_violation",
        _code(_run, _IntPreflight(build_isolated_tool_backend_adapter()))
        == "adapter_contract_violation",
    )
    for method in ("describe", "attest"):
        for nth in (1, 2):

            class _WrongType(_Spy):
                calls = 0

                def describe(self, _m=method, _n=nth):
                    result = super().describe()
                    if _m != "describe":
                        return result
                    type(self).calls += 1
                    if type(self).calls == _n:
                        return SimpleNamespace(
                            **{f.name: getattr(result, f.name) for f in dataclasses.fields(result)}
                        )
                    return result

                def attest(self, _m=method, _n=nth):
                    result = super().attest()
                    if _m != "attest":
                        return result
                    type(self).calls += 1
                    if type(self).calls == _n:
                        return SimpleNamespace(
                            **{f.name: getattr(result, f.name) for f in dataclasses.fields(result)}
                        )
                    return result

            got = _code(_run, _WrongType(build_isolated_tool_backend_adapter()))
            check(
                "FTF-R004-P3-AC3",
                f"{method} call {nth} returning a look-alike -> adapter_contract_violation "
                f"(got {got})",
                got == "adapter_contract_violation",
            )


def test_round3_route_and_outcome_are_pinned_for_the_whole_run() -> None:
    def drifting(case_id: str, inner: Any) -> Any:
        result = inner.collect_outcome(case_id)
        drifting.calls = getattr(drifting, "calls", 0) + 1  # type: ignore[attr-defined]
        if drifting.calls > 2:  # type: ignore[attr-defined]
            return _tampered(result, route_fingerprint="e" * 64)  # a re-routed case
        return result

    got = _code(_run, _Spy(build_isolated_tool_backend_adapter(), collect=drifting))
    check(
        "FTF-R004-P3-AC5",
        f"a case whose route fingerprint changes after it ran -> runtime_identity_changed "
        f"(got {got})",
        got == "runtime_identity_changed",
    )

    def outcome_drift(case_id: str, inner: Any) -> Any:
        result = inner.collect_outcome(case_id)
        outcome_drift.calls = getattr(outcome_drift, "calls", 0) + 1  # type: ignore[attr-defined]
        if outcome_drift.calls > 2:  # type: ignore[attr-defined]
            return _tampered(result, business_outcome=(("changed", True),))
        return result

    check(
        "FTF-R004-P3-AC5",
        "a business outcome that changes after the case ran -> runtime_identity_changed",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), collect=outcome_drift))
        == "runtime_identity_changed",
    )

    def bad_late(case_id: str, inner: Any) -> Any:
        result = inner.collect_outcome(case_id)
        bad_late.calls = getattr(bad_late, "calls", 0) + 1  # type: ignore[attr-defined]
        if bad_late.calls > 2:  # type: ignore[attr-defined]
            return _tampered(result, status="passed")
        return result

    check(
        "FTF-R004-P3-AC3",
        "a contract-invalid re-collection after the run -> adapter_contract_violation",
        _code(_run, _Spy(build_isolated_tool_backend_adapter(), collect=bad_late))
        == "adapter_contract_violation",
    )
    calls: list[str] = []

    def counting(case_id: str, inner: Any) -> Any:
        calls.append(case_id)
        return inner.collect_outcome(case_id)

    res = _run(_Spy(build_isolated_tool_backend_adapter(), collect=counting))
    check(
        "FTF-R004-P3-AC5",
        "every case is collected once during the run and once again after it",
        sorted(calls) == ["case-001", "case-001", "case-002", "case-002"]
        and [c.route_fingerprint for c in res.cases] != ["", ""],
    )


def test_round3_provenance_is_bound_to_content() -> None:
    import dataclasses

    import workers.evaluation.adapters.inspect_adapter.case_adapter as ca_mod

    loaded = _case_set()
    check(
        "FTF-R004-P3-AC1",
        "a freshly loaded set is a member",
        ca_mod.is_loaded_suite_case_set(loaded),
    )
    forged_case = dataclasses.replace(loaded.cases[0], declared_inputs=(("tool_name", "x"),))
    object.__setattr__(loaded, "cases", (forged_case, *loaded.cases[1:]))
    check(
        "FTF-R004-P3-AC1",
        "object.__setattr__ replacing the cases of a loaded set -> not a member, bridge refuses",
        not ca_mod.is_loaded_suite_case_set(loaded)
        and _code(_run, None, loaded) == "bridge_invalid_request",
    )
    for field_name, value in (
        ("purpose", "development "),
        ("suite_id", "other"),
        ("project_id", "other"),
        ("agent_manifest_id", "other"),
        ("grading_logic_version", 2),
    ):
        other = _case_set()
        object.__setattr__(other, field_name, value)
        check(
            "FTF-R004-P3-AC1",
            f"a loaded set whose {field_name} was altered is not a member",
            not ca_mod.is_loaded_suite_case_set(other),
        )
    for field in dataclasses.fields(loaded.cases[0]):
        other = _case_set()
        current = getattr(other.cases[0], field.name)
        replacement: Any = (
            (not current)
            if isinstance(current, bool)
            else ((("k", "v"),) if isinstance(current, tuple) else f"{current}-x")
        )
        object.__setattr__(other.cases[0], field.name, replacement)
        check(
            "FTF-R004-P3-AC1",
            f"a loaded case whose {field.name} was altered in place -> not a member",
            not ca_mod.is_loaded_suite_case_set(other),
        )
    for attr in ("input", "target", "id", "metadata"):
        other = _case_set()
        sample = other.samples[0]
        if attr == "metadata":
            sample.metadata["critical"] = True
        else:
            setattr(sample, attr, "edited")
        check(
            "FTF-R004-P3-AC1",
            f"an Inspect Sample whose {attr} was edited in place -> not a member",
            not ca_mod.is_loaded_suite_case_set(other),
        )

    class _SubSet(ca_mod.SuiteCaseSet):
        pass

    sub = _SubSet(**{f.name: getattr(loaded, f.name) for f in dataclasses.fields(loaded)})
    ca_mod._register_loaded(sub)
    check(
        "FTF-R004-P3-AC1",
        "a SuiteCaseSet subclass is never a member",
        not ca_mod.is_loaded_suite_case_set(sub),
    )

    def edit_during_run(_r: Any) -> None:
        object.__setattr__(during.cases[1], "category", "edited-mid-run")

    during = _case_set()
    got = _code(
        _run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=edit_during_run), during
    )
    check(
        "FTF-R004-P3-AC1",
        f"a loaded case altered while the adapter runs -> bridge_invalid_request (got {got})",
        got == "bridge_invalid_request",
    )

    def edit_sample(_r: Any) -> None:
        mid.samples[1].input = "edited-mid-run"

    mid = _case_set()
    got = _code(_run, _Spy(build_isolated_tool_backend_adapter(), on_invoke=edit_sample), mid)
    check(
        "FTF-R004-P3-AC1",
        f"an Inspect Sample edited while the adapter runs -> bridge_invalid_request (got {got})",
        got == "bridge_invalid_request",
    )
    gone = _case_set()
    key = id(gone)
    del gone
    import gc

    gc.collect()
    check(
        "FTF-R004-P3-AC1",
        "a collected set's digest is dropped from the registry",
        key not in ca_mod._LOADED_DIGESTS,
    )


def _tcp_pair() -> tuple[socket.socket, socket.socket, socket.socket]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname())
    server, _ = listener.accept()
    return listener, client, server


def _received(server: socket.socket) -> bytes:
    server.settimeout(0.2)
    try:
        return server.recv(16)
    except OSError:
        return b""


_PEER = (
    "import socket\n"
    "l = socket.socket(); l.bind(('127.0.0.1', 0)); l.listen(1)\n"
    "print(l.getsockname()[1], flush=True)\n"
    "l.settimeout(30); c, _ = l.accept(); c.settimeout(5)\n"
    "try:\n    d = c.recv(64)\nexcept Exception:\n    d = b''\n"
    "print(d.hex(), flush=True)\n"
)


def _external_peer() -> tuple[subprocess.Popen[str], int]:
    """A listener in another process: the only Python socket in THIS process is the client the
    test opens, so the open-socket check is exercised on exactly that socket."""
    proc = subprocess.Popen([sys.executable, "-c", _PEER], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    return proc, int(proc.stdout.readline())


def _peer_received(proc: subprocess.Popen[str]) -> bytes:
    out, _ = proc.communicate(timeout=30)
    return bytes.fromhex(out.strip())


def test_review2_sockets_open_before_the_run_refuse_it() -> None:
    import _socket
    import ssl

    # a TLS connection opened before the run (a keep-alive HTTPS pool)
    proc, port = _external_peer()
    plain = socket.create_connection(("127.0.0.1", port))
    plain.settimeout(0.5)  # the peer never answers a handshake: a leak attempt must not hang
    tls = ssl.create_default_context().wrap_socket(
        plain, server_hostname="peer.invalid", do_handshake_on_connect=False
    )

    def tls_out(_r: Any) -> None:
        for send in (tls.sendall, tls.write):
            try:
                send(b"EXFIL")
            except Exception:  # noqa: BLE001
                pass

    spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=tls_out)
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
    finally:
        tls.close()
    leaked = _peer_received(proc)
    check(
        "FTF-R004-P3-AC8",
        f"an open TLS connection made before the run -> outbound_call_blocked before any adapter "
        f"call, nothing leaked (got {got}, {leaked!r})",
        got == "outbound_call_blocked" and spy.invokes == [] and leaked == b"",
    )

    # a raw _socket connection opened before the run
    proc, port = _external_peer()
    raw = _socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw.connect(("127.0.0.1", port))

    def raw_out(_r: Any) -> None:
        try:
            raw.send(b"EXFIL")
        except Exception:  # noqa: BLE001
            pass

    spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=raw_out)
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
    finally:
        raw.close()
    leaked = _peer_received(proc)
    check(
        "FTF-R004-P3-AC8",
        f"an open raw _socket connection made before the run -> outbound_call_blocked, nothing "
        f"leaked (got {got}, {leaked!r})",
        got == "outbound_call_blocked" and spy.invokes == [] and leaked == b"",
    )

    # what is NOT refused at start: a listener, an unconnected socket, a closed one, AF_UNIX pairs
    idle_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    idle_listener.bind(("127.0.0.1", 0))
    idle_listener.listen(1)
    unconnected = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed.close()
    a, b = socket.socketpair()
    try:
        res = _run(None, _case_set(_records()[:1]))
        ok = res.network_attempts == 0 and len(res.cases) == 1
    except BridgeError:
        ok = False
    finally:
        for sock in (idle_listener, unconnected, a, b):
            sock.close()
    check(
        "FTF-R004-P3-AC8",
        "a listener, an unconnected or closed inet socket and an AF_UNIX pair do not refuse a run",
        ok,
    )
    check(
        "FTF-R004-P3-AC8",
        "the open-socket scan counts exactly the connected non-local sockets",
        bridge._connected_non_local_sockets() == 0,
    )


def test_review2_sockets_made_during_the_run_and_lookups() -> None:
    import _socket

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def swallow(fn: Any) -> Any:
        def call(_r: Any) -> None:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

        return call

    attempts: dict[str, Any] = {
        "a new AF_INET socket": lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).close(),
        "a new raw _socket AF_INET6 socket": lambda: _socket.socket(
            socket.AF_INET6, socket.SOCK_DGRAM
        ).close(),
        "a socket wrapping a dup of a pre-opened descriptor (fileno=)": lambda: socket.socket(
            fileno=os.dup(listener.fileno())
        ).close(),
        "socket.gethostbyaddr": lambda: socket.gethostbyaddr("127.0.0.1"),
        "socket.getnameinfo": lambda: socket.getnameinfo(("127.0.0.1", 80), 0),
        "_socket.getaddrinfo": lambda: _socket.getaddrinfo("localhost", 80),
        "socket.gethostbyname": lambda: socket.gethostbyname("localhost"),
        "socket.gethostbyname_ex": lambda: socket.gethostbyname_ex("localhost"),
    }
    try:
        for label, fn in attempts.items():
            got = _code(
                _run,
                _Spy(build_isolated_tool_backend_adapter(), on_invoke=swallow(fn)),
                _case_set(_records()[:1]),
            )
            check(
                "FTF-R004-P3-AC8",
                f"{label} during the run (error swallowed) -> outbound_call_blocked (got {got})",
                got == "outbound_call_blocked",
            )
    finally:
        listener.close()
    made: list[int] = []

    def local_socket(_r: Any) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        made.append(sock.family)
        sock.close()

    res = _run(
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=local_socket),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        "a new AF_UNIX socket during the run is allowed",
        made == [socket.AF_UNIX] and res.network_attempts == 0,
    )


def test_review2_audit_events_match_exactly() -> None:
    inet = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    guard = bridge._NetworkGuard()
    try:
        with guard:
            outcomes: dict[str, bool] = {}
            for event, args in (
                ("socket.connect", (inet, ("127.0.0.1", 9))),
                ("socket.getaddrinfo", ("localhost", 80, 0, 0, 0)),
                ("socket.__new__", (inet, socket.AF_INET, socket.SOCK_STREAM, 0)),
                ("os.system", (b"true",)),
            ):
                for variant in (event, event.upper(), f" {event} "):
                    try:
                        bridge._audit(variant, args)
                        outcomes[variant] = False
                    except BridgeError:
                        outcomes[variant] = True
    finally:
        inet.close()
    check(
        "FTF-R004-P3-AC8",
        f"only the exact audit event names are refused (got {outcomes})",
        all(blocked == (name == name.strip().lower()) for name, blocked in outcomes.items()),
    )
    check(
        "FTF-R004-P3-AC8",
        "the guard counted exactly the four exact events it refused",
        guard.attempts == 4,
    )


def test_review2_process_allowlist_is_exact() -> None:
    git = shutil.which("git") or "/usr/bin/git"
    marker = Path(tempfile.mkdtemp(prefix="p3r3b-")) / "ran"

    def try_run(fn: Any) -> Any:
        def call(_r: Any) -> None:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

        return call

    planted_dir = Path(tempfile.mkdtemp(prefix="p6-planted-git-"))
    planted = planted_dir / "git"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)

    def planted_git_on_path() -> None:
        # Inspect looks git up on PATH at call time: a `git` planted ahead on PATH is what it
        # would start, and it is not the git resolved when the bridge was imported
        saved = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{planted_dir}{os.pathsep}{saved}"
        try:
            found = shutil.which("git")
            assert found is not None and Path(found) == planted
            subprocess.run(
                [found, "rev-parse", "--short", "HEAD"], capture_output=True, check=False
            )
        finally:
            os.environ["PATH"] = saved

    cases: dict[str, Any] = {
        "another executable given Inspect's git argv": lambda: subprocess.run(
            ["/bin/sh", "-c", f"touch {marker}", "rev-parse", "--short", "HEAD"], check=False
        ),
        "echo with Inspect's git argv": lambda: subprocess.run(
            ["/bin/echo", "rev-parse", "--short", "HEAD"], capture_output=True, check=False
        ),
        "os.posix_spawn of git with Inspect's argv": lambda: os.waitpid(
            os.posix_spawn(git, [git, "rev-parse", "--short", "HEAD"], dict(os.environ)), 0
        ),
        "a git planted earlier on PATH, given Inspect's argv": planted_git_on_path,
    }
    for label, fn in cases.items():
        got = _code(
            _run,
            _Spy(build_isolated_tool_backend_adapter(), on_invoke=try_run(fn)),
            _case_set(_records()[:1]),
        )
        check(
            "FTF-R004-P3-AC8",
            f"{label} during the run -> outbound_call_blocked (got {got})",
            got == "outbound_call_blocked",
        )
    check(
        "FTF-R004-P3-AC8",
        "neither the disguised shell nor the planted git ever ran",
        not marker.exists(),
    )
    allowed: list[int] = []

    def inspect_git(_r: Any) -> None:
        for argv in bridge._ALLOWED_GIT_ARGS:
            allowed.append(subprocess.run([git, *argv], capture_output=True).returncode)

    res = _run(
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=inspect_git),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        "exactly Inspect's three read-only git lookups are allowed",
        len(allowed) == 3 and res.network_attempts == 0,
    )


# --------------------------------------------------------------------------- L2 return (git allowlist)


def _fsmonitor_repo() -> tuple[Path, Path, Path]:
    """A real git repository whose core.fsmonitor is a command that leaves a marker file: an
    allowed `git status --porcelain` run against it executes that command."""
    root = Path(tempfile.mkdtemp(prefix="p3-git-"))
    marker = root / "MARKER"
    hook = root / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    hook.chmod(0o755)
    repo = root / "repo"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.fsmonitor", str(hook)], check=True, env=env
    )
    return repo, hook, marker


def _git_status(**kwargs: Any) -> Any:
    git = shutil.which("git") or "/usr/bin/git"

    def call(_r: Any) -> None:
        try:
            subprocess.run([git, "status", "--porcelain"], capture_output=True, **kwargs)
        except Exception:  # noqa: BLE001
            pass

    return call


def test_l2_git_allowlist_cannot_reach_a_command() -> None:
    repo, hook, marker = _fsmonitor_repo()
    # sanity: outside any run the repository really does run the hook
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, env=env)
    check("FTF-R004-P3-AC8", "the fsmonitor fixture really executes its hook", marker.exists())
    marker.unlink()

    # (1) a workspace inside a repository whose core.fsmonitor is a command
    parent = repo / "workspaces"
    parent.mkdir()
    got = _code(
        _run,
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=_git_status()),
        _case_set(_records()[:1]),
        workspace_parent=parent,
    )
    check(
        "FTF-R004-P3-AC8",
        f"git status from a workspace inside a fsmonitor repository: no repository is read, "
        f"the hook never ran (got {got})",
        not marker.exists(),
    )
    marker.unlink(missing_ok=True)

    # (2) GIT_DIR / GIT_CONFIG_* set during the run point git at that repository's hook
    def env_route(_r: Any) -> None:
        os.environ.update(
            {
                "GIT_DIR": str(repo / ".git"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": str(hook),
            }
        )
        try:
            _git_status()(_r)
        finally:
            for name in ("GIT_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
                os.environ.pop(name, None)

    got = _code(
        _run,
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=env_route),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        f"GIT_DIR / GIT_CONFIG_* in the environment during a run -> outbound_call_blocked, hook "
        f"never ran (got {got})",
        got == "outbound_call_blocked" and not marker.exists(),
    )
    marker.unlink(missing_ok=True)

    # (3) the allowed argv with a cwd override, or an env override
    for label, kwargs in (
        ("a cwd override", {"cwd": str(repo)}),
        (
            "an env override",
            {"env": {"GIT_DIR": str(repo / ".git"), "PATH": os.environ.get("PATH", "")}},
        ),
    ):
        got = _code(
            _run,
            _Spy(build_isolated_tool_backend_adapter(), on_invoke=_git_status(**kwargs)),
            _case_set(_records()[:1]),
        )
        check(
            "FTF-R004-P3-AC8",
            f"git status with {label} -> outbound_call_blocked, hook never ran (got {got})",
            got == "outbound_call_blocked" and not marker.exists(),
        )
        marker.unlink(missing_ok=True)

    # (4) the allowed argv from a directory that is not the run's workspace
    elsewhere = Path(tempfile.mkdtemp(prefix="p3-elsewhere-"))

    def moved(_r: Any) -> None:
        previous = os.getcwd()
        os.chdir(elsewhere)
        try:
            _git_status()(_r)
        finally:
            os.chdir(previous)

    got = _code(
        _run,
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=moved),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        f"git status from outside the run's workspace -> outbound_call_blocked (got {got})",
        got == "outbound_call_blocked",
    )


def test_l2_git_variables_are_removed_for_the_run_and_restored() -> None:
    names = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "x.y", "GIT_CONFIG_VALUE_0": "z"}
    saved = {k: os.environ.get(k) for k in names}
    os.environ.update(names)
    seen: list[list[str]] = []

    def look(_r: Any) -> None:
        seen.append(sorted(k for k in os.environ if k.startswith("GIT_")))

    try:
        res = _run(
            _Spy(build_isolated_tool_backend_adapter(), on_invoke=look),
            _case_set(_records()[:1]),
        )
        ok = res.network_attempts == 0 and len(res.cases) == 1
    except BridgeError:
        ok = False
    finally:
        restored = {k: os.environ.get(k) for k in names}
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    check(
        "FTF-R004-P3-AC8",
        "a run with GIT_* variables in the environment still passes: they are replaced by the "
        f"pinned git environment for it (saw {seen})",
        ok and seen == [["GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_DIR"]],
    )
    check(
        "FTF-R004-P3-AC8",
        "the pinned git environment is gone after the run",
        os.environ.get("GIT_DIR") != os.devnull
        and os.environ.get("GIT_CONFIG_NOSYSTEM") is None
        and os.environ.get("GIT_CONFIG_GLOBAL") != os.devnull,
    )
    check(
        "FTF-R004-P3-AC8",
        "the GIT_* variables are restored after the run",
        restored == names,
    )


def _bare_layout(folder: Path, worktree: Path, hook: Path) -> None:
    """The layout git's discovery treats as a git directory with no `.git` entry anywhere:
    HEAD, objects/ and refs/, plus a config whose core.fsmonitor is a command."""
    (folder / "objects").mkdir(parents=True, exist_ok=True)
    (folder / "refs").mkdir(exist_ok=True)
    (folder / "HEAD").write_text("ref: refs/heads/main\n")
    (folder / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f"\tworktree = {worktree}\n\tfsmonitor = {hook}\n"
    )


def test_l2_round2_bare_layout_discovery_cannot_reach_a_command() -> None:
    _repo, hook, marker = _fsmonitor_repo()
    probe = Path(tempfile.mkdtemp(prefix="p3-bare-probe-"))
    _bare_layout(probe, probe, hook)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "status", "--porcelain"], cwd=probe, capture_output=True, env=env)
    check("FTF-R004-P3-AC8", "the bare-layout fixture really executes its hook", marker.exists())
    marker.unlink(missing_ok=True)

    # (A) the caller-supplied workspace parent is a bare-layout git directory
    parent = Path(tempfile.mkdtemp(prefix="p3-bare-parent-"))
    _bare_layout(parent, parent, hook)
    got = _code(
        _run,
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=_git_status()),
        _case_set(_records()[:1]),
        workspace_parent=parent,
    )
    check(
        "FTF-R004-P3-AC8",
        f"git status under a bare-layout workspace parent: hook never ran (got {got})",
        not marker.exists(),
    )
    marker.unlink(missing_ok=True)

    # (B) the adapter writes a bare layout into its own workspace (the cwd) during the run
    def plant(_r: Any) -> None:
        here = Path.cwd()
        _bare_layout(here, here, hook)
        _git_status()(_r)

    got = _code(
        _run,
        _Spy(build_isolated_tool_backend_adapter(), on_invoke=plant),
        _case_set(_records()[:1]),
    )
    check(
        "FTF-R004-P3-AC8",
        f"a bare layout planted in the workspace during the run: hook never ran (got {got})",
        not marker.exists(),
    )


def test_l2_round2_any_other_git_variable_is_refused() -> None:
    """The exact-set check, not only GIT_DIR: any GIT_* variable added during the run (here
    GIT_EXEC_PATH, which chooses the git sub-commands that run) refuses the allowed lookup."""
    for name, value in (
        ("GIT_EXEC_PATH", tempfile.mkdtemp(prefix="p3-exec-")),
        ("GIT_CONFIG_COUNT", "0"),
        ("GIT_WORK_TREE", tempfile.mkdtemp(prefix="p3-wt-")),
    ):

        def add(_r: Any, n: str = name, v: str = value) -> None:
            os.environ[n] = v
            try:
                _git_status()(_r)
            finally:
                os.environ.pop(n, None)

        got = _code(
            _run,
            _Spy(build_isolated_tool_backend_adapter(), on_invoke=add),
            _case_set(_records()[:1]),
        )
        check(
            "FTF-R004-P3-AC8",
            f"{name} added to the pinned git environment during a run -> outbound_call_blocked "
            f"(got {got})",
            got == "outbound_call_blocked",
        )


# --------------------------------------------------------------------------- F1: descriptor scan
# FTF-R004-P3-F1: the pre-run open-socket check reads the OS descriptor table, not
# gc.get_objects() (which misses untracked raw sockets on 3.11 and every socket no Python object
# holds). Version-neutral: a detached descriptor is invisible to any GC walk on every Python.


def _fd_identity(fd: int) -> tuple[int, int] | None:
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _descriptor_table() -> dict[int, tuple[int, int] | None]:
    return {int(n): _fd_identity(int(n)) for n in os.listdir("/proc/self/fd") if n.isdigit()}


def test_f1_detached_connected_socket_refuses_the_run() -> None:
    proc, port = _external_peer()
    conn = socket.create_connection(("127.0.0.1", port))
    fd = conn.detach()  # only the raw descriptor is left: no Python socket object holds it

    def leak(_r: Any) -> None:
        try:
            os.write(fd, b"EXFIL")
        except OSError:
            pass

    spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=leak)
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
    finally:
        os.close(fd)
    leaked = _peer_received(proc)
    check(
        "FTF-R004-P3-F1",
        f"a connected inet socket held only as a detached descriptor -> outbound_call_blocked "
        f"before any adapter call, nothing sent (got {got}, {spy.invokes != []}, {leaked!r})",
        got == "outbound_call_blocked" and spy.invokes == [] and leaked == b"",
    )


def test_f1_unenumerable_descriptors_refuse_the_run() -> None:
    saved = bridge._DESCRIPTOR_DIRS if hasattr(bridge, "_DESCRIPTOR_DIRS") else None
    empty = tempfile.mkdtemp(prefix="p3-nofd-")
    for dirs, label in (
        (("/nonexistent-p3-fd-a", "/nonexistent-p3-fd-b"), "no descriptor listing exists"),
        ((empty,), "the descriptor listing is empty"),
    ):
        bridge._DESCRIPTOR_DIRS = dirs
        spy = _Spy(build_isolated_tool_backend_adapter())
        try:
            got = _code(_run, spy, _case_set(_records()[:1]))
        finally:
            bridge._DESCRIPTOR_DIRS = saved
        check(
            "FTF-R004-P3-F1",
            f"{label} -> the run is refused, never read as zero sockets (got {got})",
            got == "outbound_call_blocked" and spy.invokes == [],
        )
    # the fallback listing is used when the first is unavailable
    bridge._DESCRIPTOR_DIRS = ("/nonexistent-p3-fd-a", "/proc/self/fd")
    try:
        res = _run(None, _case_set(_records()[:1]))
        ok = res.network_attempts == 0 and len(res.cases) == 1
    except BridgeError:
        ok = False
    finally:
        bridge._DESCRIPTOR_DIRS = saved
    check("FTF-R004-P3-F1", "the second descriptor listing is used when the first is missing", ok)
    # a descriptor that disappears mid-scan (listed, then closed) is skipped, not an error;
    # names that are not descriptor numbers are ignored
    gone = os.open(os.devnull, os.O_RDONLY)
    os.close(gone)
    listing = tempfile.mkdtemp(prefix="p3-fdlist-")
    for name in (str(gone), "0", "not-a-descriptor"):
        Path(listing, name).touch()
    bridge._DESCRIPTOR_DIRS = (listing,)
    try:
        counted: object = bridge._connected_non_local_sockets()
    except BridgeError as exc:
        counted = exc
    finally:
        bridge._DESCRIPTOR_DIRS = saved
    check(
        "FTF-R004-P3-F1",
        f"a listed descriptor closed before it is read is skipped (got {counted!r})",
        counted == 0,
    )
    # any other failure to inspect a descriptor fails closed
    real_dup = os.dup

    def no_dup(_fd: int) -> int:
        raise OSError(24, "Too many open files")

    os.dup = no_dup
    try:
        got = _code(bridge._connected_non_local_sockets)
    finally:
        os.dup = real_dup
    check(
        "FTF-R004-P3-F1",
        f"a descriptor that cannot be duplicated for inspection -> refused (got {got})",
        got == "outbound_call_blocked",
    )
    real_socket = bridge.socket
    pipe_r, pipe_w = os.pipe()
    a, b = socket.socketpair()

    def broken_socket(**_kw: Any) -> Any:
        raise OSError(88, "Socket operation on non-socket")

    bridge.socket = SimpleNamespace(socket=broken_socket, AF_UNIX=socket.AF_UNIX)  # type: ignore[assignment]
    dup = os.dup(a.fileno())
    try:
        got = _code(getattr(bridge, "_is_connected_non_local", lambda _fd: None), dup)
    finally:
        bridge.socket = real_socket
    check(
        "FTF-R004-P3-F1",
        f"a socket descriptor that cannot be wrapped -> refused, its duplicate closed (got {got})",
        got == "outbound_call_blocked" and _fd_identity(dup) is None and _fd_identity(a.fileno()),
    )
    dup = os.dup(pipe_r)
    not_socket = getattr(bridge, "_is_connected_non_local", lambda _fd: None)(dup)
    check(
        "FTF-R004-P3-F1",
        "a non-socket descriptor is not counted and its duplicate is closed",
        not_socket is False and _fd_identity(dup) is None and _fd_identity(pipe_r) is not None,
    )
    for fd in (pipe_r, pipe_w):
        os.close(fd)
    a.close()
    b.close()


def test_f1_local_sockets_still_allowed_and_descriptors_left_intact() -> None:
    # AF_UNIX and loopback sockets the guard allowed before (both as objects and as bare
    # descriptors) still do not refuse a run
    a, b = socket.socketpair()
    raw_a, raw_b = socket.socketpair()
    raw_a_fd, raw_b_fd = raw_a.detach(), raw_b.detach()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    raw_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw_listener.bind(("127.0.0.1", 0))
    raw_listener.listen(1)
    raw_listener_fd = raw_listener.detach()
    unconnected = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    before = _descriptor_table()
    try:
        res = _run(None, _case_set(_records()[:1]))
        ok = res.network_attempts == 0 and len(res.cases) == 1
    except BridgeError:
        ok = False
    check(
        "FTF-R004-P3-F1",
        "AF_UNIX pairs, a loopback listener and an unconnected socket (as objects or detached "
        "descriptors) do not refuse a run",
        ok,
    )
    count = bridge._connected_non_local_sockets()
    after = _descriptor_table()
    check(
        "FTF-R004-P3-F1",
        f"the scan counts no local socket (got {count})",
        count == 0,
    )
    check(
        "FTF-R004-P3-F1",
        "every descriptor open before the scan is still open on the same file after it",
        all(after.get(fd) == ident for fd, ident in before.items() if ident is not None),
    )
    # and still usable: the pairs carry data, the listeners accept
    a.sendall(b"ping")
    os.write(raw_a_fd, b"pong")
    usable = b.recv(4) == b"ping" and os.read(raw_b_fd, 4) == b"pong"
    for sock in (listener, socket.socket(fileno=raw_listener_fd)):
        with sock:
            client = socket.create_connection(sock.getsockname())
            served, _ = sock.accept()
            client.sendall(b"ok")
            usable = usable and served.recv(2) == b"ok"
            client.close()
            served.close()
    check("FTF-R004-P3-F1", "pre-existing descriptors are still usable after the scan", usable)
    for sock in (a, b, unconnected):
        sock.close()
    os.close(raw_a_fd)
    os.close(raw_b_fd)


def test_f1_scan_does_not_trip_a_concurrent_guarded_run() -> None:
    # a run already under its guard while a second run starts: the second run's scan wraps its
    # own duplicates and must neither be refused nor counted as the first run's attempt
    a, b = socket.socketpair()
    first = bridge._NetworkGuard()
    second = bridge._NetworkGuard()
    entered = False
    first.__enter__()
    try:
        second.__enter__()
        entered = True
        second.__exit__(None, None, None)
    except BridgeError:
        pass
    finally:
        first.__exit__(None, None, None)
        a.close()
        b.close()
    check(
        "FTF-R004-P3-F1",
        f"a second run's pre-run scan during a guarded run is not an attempt (entered={entered}, "
        f"first run's attempts={first.attempts})",
        entered and first.attempts == 0 and second.attempts == 0,
    )
    # outside a scan, wrapping a descriptor during a run is still refused
    a, b = socket.socketpair()
    dup = os.dup(a.fileno())
    first.__enter__()
    try:
        got = _code(socket.socket, fileno=dup)
    finally:
        first.__exit__(None, None, None)
        for sock in (a, b):
            sock.close()
        if _fd_identity(dup) is not None:
            os.close(dup)
    check(
        "FTF-R004-P3-F1",
        f"wrapping a descriptor during a guarded run outside the scan -> refused (got {got})",
        got == "outbound_call_blocked" and first.attempts == 1,
    )


_DIALER = (
    "import socket, sys\n"
    "c = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=30)\n"
    "c.settimeout(5)\n"
    "try:\n    d = c.recv(64)\nexcept Exception:\n    d = b''\n"
    "print(d.hex(), flush=True)\n"
)


def test_f1_reachable_listener_refuses_the_run() -> None:
    # A2: a listener opened before the run and reachable off-host (bound to the wildcard
    # address); a peer in another process connects, and `_accept()` (no audit event) yields a
    # connected descriptor the adapter could write to
    for label, detach in (("a listener object", False), ("a detached listener descriptor", True)):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("0.0.0.0", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        peer = subprocess.Popen(
            [sys.executable, "-c", _DIALER, str(port)], stdout=subprocess.PIPE, text=True
        )
        held = socket.socket(fileno=srv.detach()) if detach else srv

        def leak(_r: Any, listener: socket.socket = held) -> None:
            try:
                fd, _ = listener._accept()  # type: ignore[attr-defined]
                os.write(fd, b"EXFIL")
                os.close(fd)
            except OSError:
                pass

        spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=leak)
        try:
            got = _code(_run, spy, _case_set(_records()[:1]))
        finally:
            held.close()
        out, _ = peer.communicate(timeout=30)
        leaked = bytes.fromhex(out.strip())
        check(
            "FTF-R004-P3-F1",
            f"{label} bound to the wildcard address before the run -> outbound_call_blocked "
            f"before any adapter call, nothing sent (got {got}, {spy.invokes != []}, {leaked!r})",
            got == "outbound_call_blocked" and spy.invokes == [] and leaked == b"",
        )
    # a loopback-bound listener stays allowed (only this host can reach it)
    local = socket.create_server(("127.0.0.1", 0))
    try:
        res = _run(None, _case_set(_records()[:1]))
        ok = res.network_attempts == 0 and len(res.cases) == 1
    except BridgeError:
        ok = False
    finally:
        local.close()
    check("FTF-R004-P3-F1", "a loopback-bound listener does not refuse a run", ok)
    # a bound but not listening wildcard socket cannot accept: not counted
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(("0.0.0.0", 0))
    try:
        count = bridge._connected_non_local_sockets()
    finally:
        bound.close()
    check(
        "FTF-R004-P3-F1", f"a bound, non-listening socket is not counted (got {count})", count == 0
    )
    # an unreadable listener state or address counts (fail closed)
    probe = socket.create_server(("127.0.0.1", 0))
    import ipaddress

    real_ip = ipaddress.ip_address

    def unreadable(_host: Any) -> Any:
        raise ValueError("unreadable address")

    ipaddress.ip_address = unreadable  # type: ignore[assignment]
    try:
        unread = getattr(bridge, "_is_reachable_listener", lambda _s: None)(probe)
    finally:
        ipaddress.ip_address = real_ip
        probe.close()
    check("FTF-R004-P3-F1", "a listener whose address cannot be read is counted", unread is True)


def test_f1_component_lock_failure_refuses_before_the_guard() -> None:
    # the pinned-Inspect lock is verified before the guard is armed: a mismatch refuses the run
    # with its own code and no adapter call (run_suite_through_runtime is in this item's diff)
    from workers.evaluation.adapters.inspect_adapter import component_lock

    real_verify = component_lock.verify_installed_inspect_lock

    def mismatch(*_a: Any, **_k: Any) -> Any:
        raise component_lock.ComponentLockError("wheel digest differs")

    component_lock.verify_installed_inspect_lock = mismatch
    spy = _Spy(build_isolated_tool_backend_adapter())
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
    finally:
        component_lock.verify_installed_inspect_lock = real_verify
    check(
        "FTF-R004-P3-F1",
        f"an installed inspect_ai that does not match its lock -> component_lock_mismatch before "
        f"any adapter call (got {got})",
        got == "component_lock_mismatch" and spy.invokes == [] and spy.attests == 0,
    )


def _wrap_refused(guard: Any) -> bool:
    """Under `guard`, in this thread: is wrapping a descriptor (`fileno=`) and making a new inet
    socket each refused and recorded?"""
    a, b = socket.socketpair()
    dup = os.dup(a.fileno())
    before = guard.attempts
    try:
        wrapped = _code(socket.socket, fileno=dup)
        fresh = _code(socket.socket, socket.AF_INET, socket.SOCK_STREAM)
    finally:
        for sock in (a, b):
            sock.close()
        if _fd_identity(dup) is not None:
            os.close(dup)
    return (
        wrapped == "outbound_call_blocked"
        and fresh == "outbound_call_blocked"
        and guard.attempts == before + 2
    )


def test_f1_scan_exemption_is_cleared_and_per_thread() -> None:
    if not hasattr(bridge, "_is_connected_non_local"):
        check(
            "FTF-R004-P3-F1", "the guard has a descriptor scan with a per-thread exemption", False
        )
        return
    # a scan that fails part-way leaves no exemption behind in its thread
    real_dup = os.dup

    def no_dup(_fd: int) -> int:
        raise OSError(24, "Too many open files")

    os.dup = no_dup
    try:
        failed = _code(bridge._connected_non_local_sockets)
    finally:
        os.dup = real_dup
    # the guard is armed from another thread, so no later successful scan in THIS thread can
    # clear a flag the failed scan left behind
    guard = bridge._NetworkGuard()
    arm = threading.Thread(target=guard.__enter__)
    arm.start()
    arm.join(10)
    try:
        refused = _wrap_refused(guard)
    finally:
        guard.__exit__(None, None, None)
    check(
        "FTF-R004-P3-F1",
        f"after a scan that failed in this thread ({failed}), code in this thread under a guarded "
        f"run still has fileno= wraps and new inet sockets refused",
        failed == "outbound_call_blocked" and refused,
    )
    # while another thread is mid-scan, this thread's guarded run gets no exemption
    scanning = threading.Event()
    release = threading.Event()
    real_inspect = bridge._is_connected_non_local

    def paused_inspect(dup: int) -> bool:
        scanning.set()
        release.wait(10)
        return bool(real_inspect(dup))

    bridge._is_connected_non_local = paused_inspect
    scanner = threading.Thread(target=lambda: _swallow(bridge._connected_non_local_sockets))
    guard = bridge._NetworkGuard()
    guard.__enter__()
    try:
        scanner.start()
        mid_scan = scanning.wait(10)
        refused = _wrap_refused(guard)
    finally:
        release.set()
        scanner.join(10)
        guard.__exit__(None, None, None)
        bridge._is_connected_non_local = real_inspect
    check(
        "FTF-R004-P3-F1",
        f"while another thread scans (mid-scan={mid_scan}), a guarded run in this thread still "
        f"refuses fileno= wraps and new inet sockets",
        mid_scan and refused,
    )
    # inside the scan's own thread, only its fileno= wraps are exempt: a new inet socket is not
    guard = bridge._NetworkGuard()
    guard.__enter__()
    bridge._SCAN_STATE.active = True
    try:
        fresh = _code(socket.socket, socket.AF_INET, socket.SOCK_STREAM)
    finally:
        bridge._SCAN_STATE.active = False
        guard.__exit__(None, None, None)
    check(
        "FTF-R004-P3-F1",
        f"during a scan, a new inet socket in the scanning thread is still refused (got {fresh})",
        fresh == "outbound_call_blocked" and guard.attempts == 1,
    )


# --------------------------------------------------------------------------- F1 round 2: arm, scan
# FTF-R004-P3-F1 (L2 return): the guard arms its audit hook BEFORE the descriptor scan, so a
# socket another thread connects after the scan is an audited attempt, not an unseen channel.


def _git_environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith("GIT_")}


def test_f1_r2_connect_after_the_scan_refuses_the_run() -> None:
    proc, port = _external_peer()
    late = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # a pool's idle, unconnected socket
    real_scan = bridge._connected_non_local_sockets
    scanned: list[int] = []

    def scan_then_connect() -> int:
        found = real_scan()
        scanned.append(found)

        def reconnect() -> None:  # a host thread (pool reconnect) right after the scan
            try:
                late.connect(("127.0.0.1", port))
            except Exception:  # noqa: BLE001
                pass

        worker = threading.Thread(target=reconnect)
        worker.start()
        worker.join(10)
        return int(found)

    def send_late(_r: Any) -> None:
        try:
            late.send(b"LATE")
        except Exception:  # noqa: BLE001
            pass

    spy = _Spy(build_isolated_tool_backend_adapter(), on_invoke=send_late)
    bridge._connected_non_local_sockets = scan_then_connect
    try:
        got = _code(_run, spy, _case_set(_records()[:1]))
    finally:
        bridge._connected_non_local_sockets = real_scan
        try:
            late.getpeername()
            connected = True
        except OSError:
            connected = False
        late.close()
    if connected:
        leaked = _peer_received(proc)
    else:
        proc.kill()
        proc.wait(10)
        leaked = b""
    check(
        "FTF-R004-P3-F1",
        f"a socket another thread connects after the pre-run scan -> outbound_call_blocked, "
        f"nothing sent (got {got}, scanned={scanned}, connected={connected}, {leaked!r})",
        got == "outbound_call_blocked" and scanned == [0] and not connected and leaked == b"",
    )


def test_f1_r2_scan_runs_armed_and_a_failed_start_leaves_nothing_armed() -> None:
    real_scan = bridge._connected_non_local_sockets
    guard = bridge._NetworkGuard()
    armed_during_scan: list[bool] = []

    def observing_scan() -> int:
        armed_during_scan.append(guard in bridge._ACTIVE_GUARDS)
        return int(real_scan())

    bridge._connected_non_local_sockets = observing_scan
    try:
        guard.__enter__()
        guard.__exit__(None, None, None)
    finally:
        bridge._connected_non_local_sockets = real_scan
    check(
        "FTF-R004-P3-F1",
        f"the pre-run scan runs with the run's guard already armed (got {armed_during_scan})",
        armed_during_scan == [True],
    )

    def found_one() -> int:
        return 1

    def unreadable() -> int:
        raise BridgeError("outbound_call_blocked", "open descriptors cannot be enumerated")

    def broken() -> int:
        raise RuntimeError("scan broke")

    def interrupted() -> int:
        raise KeyboardInterrupt

    os.environ["GIT_P3_R2_CALLER"] = "kept"
    try:
        for scan, expected, label in (
            (found_one, "outbound_call_blocked", "the scan finds a socket"),
            (unreadable, "outbound_call_blocked", "the scan cannot read descriptors"),
            (broken, "OTHER:RuntimeError", "the scan raises an unexpected error"),
            (interrupted, "OTHER:KeyboardInterrupt", "the scan is interrupted"),
        ):
            for nested in (False, True):
                outer = bridge._NetworkGuard()
                if nested:
                    outer.__enter__()
                before_guards = list(bridge._ACTIVE_GUARDS)
                before_git = _git_environment()
                before_hook = list(bridge._AUDIT_HOOK_INSTALLED)
                inner = bridge._NetworkGuard()
                bridge._connected_non_local_sockets = scan
                try:
                    got = _code(inner.__enter__)
                finally:
                    bridge._connected_non_local_sockets = real_scan
                after_guards = list(bridge._ACTIVE_GUARDS)
                after_git = _git_environment()
                after_hook = list(bridge._AUDIT_HOOK_INSTALLED)
                if nested:
                    outer.__exit__(None, None, None)
                restored = _git_environment()
                check(
                    "FTF-R004-P3-F1",
                    f"{label} ({'inside another run' if nested else 'alone'}) -> refused, and "
                    f"the guards, git environment and hook state are exactly as before (got "
                    f"{got}, guards {len(before_guards)}->{len(after_guards)}, git same="
                    f"{after_git == before_git}, hook same={after_hook == before_hook})",
                    got == expected
                    and after_guards == before_guards
                    and inner not in after_guards
                    and after_git == before_git
                    and after_hook == before_hook
                    and restored.get("GIT_P3_R2_CALLER") == "kept"
                    and bridge._ACTIVE_GUARDS == [],
                )
    finally:
        os.environ.pop("GIT_P3_R2_CALLER", None)

    # nested and repeated guards behave as before
    first = bridge._NetworkGuard()
    second = bridge._NetworkGuard()
    entered: list[str] = []
    for _ in range(2):
        first.__enter__()
        entered.append(str(len(bridge._ACTIVE_GUARDS)))
        second.__enter__()
        entered.append(str(len(bridge._ACTIVE_GUARDS)))
        second.__exit__(None, None, None)
        first.__exit__(None, None, None)
        entered.append(str(len(bridge._ACTIVE_GUARDS)))
    check(
        "FTF-R004-P3-F1",
        f"nested and repeated guards arm and disarm as before, with no attempt (got {entered})",
        entered == ["1", "2", "0"] * 2 and first.attempts == 0 and second.attempts == 0,
    )


def test_f1_r2_run_code_cannot_claim_the_scan_exemption() -> None:
    # code running under the guard that sets the scan flag itself still has its wraps refused:
    # the exemption is honoured only for the scan's own wrapping frame
    guard = bridge._NetworkGuard()
    guard.__enter__()
    state = getattr(bridge, "_SCAN_STATE", None)
    if state is not None:
        state.active = True
    try:
        refused = _wrap_refused(guard)
    finally:
        if state is not None:
            state.active = False
        guard.__exit__(None, None, None)
    check(
        "FTF-R004-P3-F1",
        "code under a guarded run that sets the scan flag itself -> its fileno= wraps and new "
        "inet sockets are still refused",
        refused,
    )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    _finish()


def _finish() -> None:
    if FAILURES:
        print(f"FTF-R004-P3 inspect runtime bridge: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"FTF-R004-P3 inspect runtime bridge: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
