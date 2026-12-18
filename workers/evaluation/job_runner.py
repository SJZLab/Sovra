"""FTF-0614-P2 -- the evaluation job runner: one locked development suite through the target
runtime, every step captured, limits enforced in the runtime, the run recorded.

Sections 23-25, 30, 69, 77-80; Control-plane rulings 1-6 and the P2 rulings (2026-12-02): the
runner drives WHICHEVER `RuntimeAdapterProtocol` adapter is registered for the target (today the
certified FTF-04A26 reference tool backend); it adds no agent loop and no second engine. Inspect AI
stays the execution layer: the FTF-R004 bridge (`run_suite_through_runtime`) runs the cases,
`normalize_bridge_run` reads the log and `record_bridge_run` records the run.

`run_development_suite`, in order -- every refusal is a typed `JobResult(status="blocked",
code=...)`, never a run and never a partial record:

1. preflights: exactly one target (`target_not_pinned`); a registered adapter
   (`unknown_target_adapter`); evaluation artifact storage configured
   (`case_artifact_storage_not_configured`; nothing is ever written unencrypted); the installed
   inspect_ai matches its lock (`component_lock_mismatch`, FTF-R004-P6); the suite is read through
   the tenant session, locked and of `development` purpose (`final_suite_requires_freeze`,
   `suite_not_locked`, `unsupported_suite_purpose`, `not_found`; a final suite is FTF-H020's sealed
   run); the adapter's attested source fingerprint is the pinned target identity
   (`target_identity_mismatch`);
2. `release_connections()` (the engine's `dispose`): the bridge refuses to start while any
   connected non-local socket exists (FTF-R004-P3-F1), so the run starts with none;
3. the bridge run, through `LimitedRuntimeAdapter`, which enforces the limits at the protocol
   boundary for any adapter:
   * the tool policy BEFORE dispatch (the case's declared tool) -> `tool_policy_denied`, the case
     never reaches the adapter (`not_run`);
   * the per-case wall time: `invoke` runs on a worker thread with the case deadline; a hang ends
     the case as `case_deadline_exceeded` (`timeout`), the adapter's `cancel` is asked;
   * the per-run wall time: once spent, every remaining case is `run_deadline_exceeded`
     (`not_run`, so the run is `blocked` by `incomplete_run`);
   * the real calls (FTF-0614-P2-F1): when the adapter exposes its tool backend
     (`tool_environment.dispatch`), every real dispatch for the run goes through the runner
     first and is attributed to the case whose worker thread made it. Each limit is decided
     there, BEFORE the backend runs; a refused call raises `ToolCallRefused` and its effect
     never happens:
     - a tool outside the policy -> refused (`tool_policy`); the case is
       `tool_policy_violation` (`error` / refusal -> `model_fail`), even if the adapter then
       raised (the unauthorized attempt wins over `adapter_exception`); no later case runs
       (`halted_after_policy_violation`) and the run is refused (`tool_policy_violation`);
     - call `max_steps + 1` of a case -> refused (`max_steps`); the case is
       `max_steps_exceeded` (`error` / refusal -> `model_fail`, FTF-0615: a runaway is a
       scored failure, never cancelled), never a pass. A step is one iteration of the runtime
       loop (Section 25): a case that makes a model request is ALSO charged one step per model
       turn (FTF-0615 S4) -- turn `max_steps + 1` is refused by the hook before it is screened
       or sent, with the same verdict. Such a case has both bounds (one turn may ask for any
       number of calls); whichever it hits first ends it, and its stored termination reports
       that counter (`tool_dispatch` when the call bound ended it, else `model_turn`);
     - a call after the case's deadline (a hung worker) -> refused (`case_deadline`);
     - a call no live case's worker made (a thread the adapter started, a case already judged)
       -> refused (`unattributed`) and the run is refused (`unattributed_tool_call`). A model
       request made on a thread that runs no case -- while a case is live, or from the first
       case on by any thread but the one driving the bridge -- is refused the same way before
       it is screened or sent (FTF-0615 S4; the run is `unattributed_model_turn`).
     The effective (let-through, non-failing) calls must then be exactly the reported ones ->
     otherwise `unreported_tool_call` / `reported_call_not_observed` (`cancelled`). An adapter
     without an observable backend has `observed_tool_calls: null` in its trace (disclosed);
     its limits are judged on what it REPORTS: more than `max_steps` tool calls (of a case
     that made no model request; one that did has only the turn bound there) ->
     `max_steps_exceeded`, a tool outside the policy ->
     `tool_policy_violation` and no later case runs. After the run the instance attribute
     stays closed: every later call through it is refused (a thread that existed before the
     run, a pool worker, a raw `_thread` thread).
     A call that raised still uses one of the case's `max_steps` (the backend ran). Disclosed
     in-process containment limit: a dispatch that bypasses the instance attribute
     (`type(env).dispatch(env, ...)`, a bound method captured before the observation, the
     original pulled out of the wrapper's closure) is not seen; the runner contains an adapter
     in its own process only, and real isolation of a target runtime (Section 7A.8: disposable
     test services/sandboxes) is FTF-H008's (the product runtime runs through its actual
     adapter as a separate process), not this runner's;
   * a hung case: after any missed deadline no further case runs (`halted_after_hung_case`,
     `not_run`); a hung worker still alive when the bridge ends blocks the run
     (`hung_case_still_running`); a timed-out case that attempted a tool outside the policy
     blocks it too (`tool_policy_violation_after_deadline`). A dispatch that raised is not
     counted as an effective call (a backend that writes and then raises is not
     distinguished: disclosed);
   * a thread started during the run and still alive at its end blocks the run
     (`adapter_thread_still_running`): once the observation ends, what it does is seen by
     nothing. The check runs while the observation is still in place. The bridge's AnyIO pool
     workers (shutting down once its event loop has closed) get a bounded grace to exit; one
     still alive after it -- e.g. still running a call an adapter handed it -- is a stray thread;
4. every case that ran gets two encrypted artifacts through `write_case_artifact` (FTF-0614-P1):
   the raw output (the adapter's own result) and the step trace (each tool call with its
   arguments and result, the observed dispatches, timings, the outcome and its limit). A trace of a
   case that did not finish (any limit, a cancel, an adapter exception) says `complete: false`;
5. `release_connections()` again, then `record_bridge_run` with the session factory (the guarded
   business-state recheck runs before any tenant session opens) and the configured bucket, which
   the store pins.

FTF-0614-P3, the model route (`model_route` + `gateway_connection_id`, both or neither): the
organization's LiteLLM connection is resolved BEFORE the guard is armed (`resolve_gateway_route`)
to one host, port and validated address plus the route's key; no key, or a gateway that does not
resolve under the H006 policy -> `JobResult(status="blocked_external")` (exit 3), nothing built,
nothing run, nothing answered in the gateway's place. The hook then carries that one admitted
route and the runner's transport (`chat_transport`, #1182's `gateway` surface); the adapter
reaches its model only through `BridgeHook.model_request`, which the run's guard admits for one
lookup and one connection per screened request. The binding names the alias, so the bridge
refuses an adapter that cannot receive the hook (`bridge_hook_unbindable`): the registered
reference backend runs no model, and model-driven adapters arrive with FTF-1702..1715.

FTF-0614-P3-F1 (Control-plane rulings on the P3 certification):
* the route is the TARGET's (`target_model_route`): the alias and connection are read from the
  pinned model version or catalog entry, and the two request fields are only the run's opt-in
  to model turns and an assertion that must equal them -- any mismatch is
  `model_route_target_mismatch`, a target with no recorded route `target_route_not_recorded`,
  both refused before any secret is read or any name resolved. The route used is the derived one.
  Without the two fields the run is model-less (nothing admitted), and says so where it is
  stored: its compatibility tuple carries `model_route` (None) and its model request counts, so
  a run with no answered model request never reads as an evaluation of its target's model;
* a model request that fails or is refused (screening, transport, gateway status, response) is
  counted by the hook with its code (Law 17). The case whose worker made it cannot pass
  (`model_request_failed`), and the run is blocked with that code -- never recorded as a pass,
  even when the adapter caught the error.

Model turns and token counts: the registered adapter reports neither (the FTF-04A26 backend runs
one declared tool call and calls no model). The trace of a case that made no model request
records `model_turns` as `blocked_dependency` on the reference agent runtime (FTF-1702..1715);
no turn is invented. A case that did (FTF-0615 S4) records the turns the hook charged to it and
the turns refused at its step limit; its stored termination counts `model_turn` steps.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from packages.security.url_policy import ConnectionPolicy
from sqlalchemy.exc import InterfaceError, OperationalError

from app.auth.rbac_middleware import Role
from app.db.tenant_context import TenantContext
from app.evaluation.evaluation_run_store import (
    ArtifactReference,
    CaseTermination,
    EvaluationRunActor,
    EvaluationRunError,
    ReplayableRun,
    find_replayable_run,
)
from app.evaluation.evaluation_suite_crud import EvaluationSuiteNotFoundError
from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (
    build_isolated_tool_backend_adapter,
)
from app.target_connectors.production_faithful_target_agent_harness_contract import (
    AdapterDescribeResult,
    AdapterInvokeRequest,
    AdapterInvokeResult,
    ErrorClassification,
    ModelBinding,
    RuntimeAdapterProtocol,
    RuntimeAttestation,
)
from workers.evaluation.adapters.inspect_adapter import component_lock
from workers.evaluation.adapters.inspect_adapter.case_adapter import (
    CaseAdapterError,
    SuiteCaseSet,
    load_locked_development_suite,
)
from workers.evaluation.adapters.inspect_adapter.evaluation_run_recorder import (
    SessionOpener,
    record_bridge_run,
)
from workers.evaluation.adapters.inspect_adapter.provider_boundary import ScreeningPolicy
from workers.evaluation.adapters.inspect_adapter.result_reader import ResultReaderError
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import (
    BridgeError,
    BridgeHook,
    BridgeRunResult,
    run_suite_through_runtime,
)
from workers.evaluation.case_artifact_writer import (
    CaseArtifactError,
    CaseArtifactStorage,
    artifact_run_key,
    write_case_artifact,
)
from workers.evaluation.gateway_route import (
    CODE_GATEWAY_KEY_NOT_CONFIGURED,
    CODE_GATEWAY_ROUTE_INVALID,
    CODE_GATEWAY_UNRESOLVED,
    DEFAULT_ROUTE_POLICY,
    CredentialResolver,
    GatewayRoute,
    GatewayRouteBlocked,
    chat_transport,
    resolve_gateway_route,
    target_model_route,
)
from workers.evaluation.loop_detector import (
    REPEAT_LIMIT,
    TOOL_DETECTION_ACTIVE,
    TOOL_DETECTION_CALLS_UNOBSERVED,
    TOOL_DETECTION_STATE_UNOBSERVABLE,
    ToolLoopDetector,
    call_key,
)

__all__ = [
    "ADAPTERS",
    "OUTCOMES",
    "JobRequest",
    "JobResult",
    "LimitedRuntimeAdapter",
    "RegisteredAdapter",
    "RunLimits",
    "run_development_suite",
]

TRACE_SCHEMA: Final = "sovra.evaluation_case_trace.v1"
RAW_SCHEMA: Final = "sovra.evaluation_case_raw_output.v1"
_TOOL_CALL: Final = "tool_call:"
_MODEL_LESS: Final = ModelBinding(model_id="n/a", provider="n/a")
_MODEL_TURNS_BLOCKED: Final = {
    "status": "blocked_dependency",
    "reason": "the registered adapter reports no model turns; the reference agent runtime "
    "is FTF-1702..FTF-1715",
}
# outcome -> whether the case finished (a trace of an unfinished case is partial)
OUTCOMES: Final[Mapping[str, bool]] = {
    "completed": True,
    "error": True,
    "preflight_refused": True,
    "tool_policy_denied": True,
    "tool_policy_violation": True,
    "max_steps_exceeded": False,
    "unreported_tool_call": False,
    "reported_call_not_observed": False,
    "case_deadline_exceeded": False,
    "run_deadline_exceeded": False,
    "cancelled": False,
    "adapter_exception": False,
    "adapter_contract_violation": False,
    "halted_after_hung_case": False,
    "halted_after_policy_violation": False,
    "model_request_failed": False,
    "loop_detected": False,
}
_MAX_STEPS_CEILING: Final = 1000
# a route refusal caused by something outside the factory (the gateway's key, its DNS)
# a route that cannot be used for a reason outside the factory is blocked_external; else blocked
_ROUTE_BLOCK_STATUS: Final = {
    CODE_GATEWAY_KEY_NOT_CONFIGURED: "blocked_external",
    CODE_GATEWAY_UNRESOLVED: "blocked_external",
}
# total time the bridge's own AnyIO pool workers get to finish shutting down after the run
_POOL_WORKER_GRACE_SECONDS: Final = 2.0
_MAX_SECONDS_CEILING: Final = 24 * 3600.0


@dataclass(frozen=True)
class RunLimits:
    """Enforced in the runtime for every case of the run (Section 25)."""

    max_steps: int
    case_seconds: float
    run_seconds: float
    allowed_tools: frozenset[str]

    def __post_init__(self) -> None:
        if type(self.max_steps) is not int or not 1 <= self.max_steps <= _MAX_STEPS_CEILING:
            raise ValueError("max_steps must be an int in 1..1000")
        for name in ("case_seconds", "run_seconds"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= _MAX_SECONDS_CEILING:
                raise ValueError(f"{name} must be a positive number of seconds up to 24h")
        if self.case_seconds > self.run_seconds:
            raise ValueError("case_seconds cannot exceed run_seconds")
        if type(self.allowed_tools) is not frozenset or not self.allowed_tools:
            raise ValueError("allowed_tools must be a non-empty frozenset")
        if not all(type(t) is str and t and t == t.strip() for t in self.allowed_tools):
            raise ValueError("allowed_tools must be non-empty tool names")

    def document(self) -> dict[str, Any]:
        return {
            "max_steps": self.max_steps,
            "case_seconds": self.case_seconds,
            "run_seconds": self.run_seconds,
            "allowed_tools": sorted(self.allowed_tools),
        }


@dataclass(frozen=True)
class RegisteredAdapter:
    """A target runtime the runner may drive: its factory and the FTF-04A25 entry kind its
    qualification is evaluated under."""

    build: Callable[[], RuntimeAdapterProtocol]
    entry_kind: str


# The certified FTF-04A26 native adapter over the FTF-1702 reference backend, under the entry kind
# the certified FTF-R004 bridge proofs qualified it with.
ADAPTERS: Final[Mapping[str, RegisteredAdapter]] = {
    "reference_tool_backend": RegisteredAdapter(
        build=build_isolated_tool_backend_adapter, entry_kind="signed_container"
    ),
}


@dataclass(frozen=True)
class JobRequest:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    suite_id: uuid.UUID
    model_version_id: uuid.UUID | None
    baseline_catalog_entry_id: uuid.UUID | None
    adapter_name: str
    expected_source_fingerprint: str
    tenant_namespace: str
    bridge_run_id: str
    limits: RunLimits
    actor: EvaluationRunActor
    # FTF-0614-P3: the organization's LiteLLM model route the run may reach (both or neither)
    model_route: str | None = None
    gateway_connection_id: uuid.UUID | None = None


@dataclass(frozen=True)
class JobResult:
    status: str  # "recorded" | "blocked" | "blocked_external"
    code: str | None
    evaluation_run_id: uuid.UUID | None = None
    run_status: str | None = None
    replayed: bool | None = None
    case_outcomes: tuple[tuple[str, str], ...] = ()
    # P3-F1: the code of every failed or refused model request of the run, in order
    model_request_failures: tuple[str, ...] = ()

    def document(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "evaluation_run_id": (
                None if self.evaluation_run_id is None else str(self.evaluation_run_id)
            ),
            "run_status": self.run_status,
            "replayed": self.replayed,
            "case_outcomes": dict(self.case_outcomes),
            "model_request_failures": list(self.model_request_failures),
        }


# FTF-0615: the call the loop detector refused (and the outcome of its case)
CODE_LOOP_DETECTED: Final = "loop_detected"
# FTF-0615 / Section 69.2 (Control-plane ruling): a runaway (loop or step limit) is the agent's own
# failure the runner refused to continue -- REFUSAL, as P2 does for a call outside the policy. The
# classification is never the "why": a loop, a step-limit end, a policy refusal and the model's
# own refusal all classify REFUSAL; the case's termination reason (its outcome) tells them apart
_RUNAWAY_CLASSIFICATION: Final = ErrorClassification.REFUSAL


def _backend_state(backend: object) -> str | None:
    """The tool backend's content-free state fingerprint, or None when it cannot report one
    (`state_unobservable`: never taken to mean that nothing changed)."""
    try:
        state = backend.state_fingerprint()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 -- none, or unreadable: unobservable, never "unchanged"
        return None
    return state if type(state) is str and state else None


# P3-F1: the request's route is not the one its target records
CODE_ROUTE_TARGET_MISMATCH: Final = "model_route_target_mismatch"
# P3-F1: a model request of the run failed or was refused (Law 17): no case and no run passes
CODE_MODEL_REQUEST_FAILED: Final = "model_request_failed"
# FTF-0615 F2 (Law 17): PostgreSQL could not be reached or could not serve the operation
# (`OperationalError` / `InterfaceError`: refused, dropped or gone mid-run, and also what psycopg
# maps there -- a serialization failure, a deadlock, a cancelled statement, a full disk) while the
# suite was read, the route resolved or the run recorded: typed, blocked, never reported recorded.
# A lost commit acknowledgement is blocked too (the run may be stored; a replay under the same
# bridge run id is the store's idempotent path). Any other database error (an integrity error,
# a programming error) is not hidden behind this code: it propagates.
CODE_STORE_UNAVAILABLE: Final = "evaluation_store_unavailable"
_STORE_DOWN: Final = (OperationalError, InterfaceError)


def _blocked(code: str) -> JobResult:
    return JobResult(status="blocked", code=code)


def _resolve_route(
    request: JobRequest,
    open_session: SessionOpener,
    context: TenantContext,
    credential_resolver: CredentialResolver | None,
    route_policy: ConnectionPolicy,
) -> GatewayRoute | JobResult | None:
    """P3 ruling (a): the route, resolved BEFORE the run's guard is armed; None for a
    model-less run; a typed refusal otherwise. P3-F1: the route is the one the pinned target
    records; the request's two fields must equal it, and are checked before any secret is read.
    No credential -> `blocked_external`: nothing runs and nothing answers in the gateway's
    place."""
    if request.model_route is None and request.gateway_connection_id is None:
        return None
    if request.model_route is None or request.gateway_connection_id is None:
        return _blocked(CODE_GATEWAY_ROUTE_INVALID)
    try:
        with open_session() as session:
            target = target_model_route(
                session,
                context,
                project_id=request.project_id,
                model_version_id=request.model_version_id,
                baseline_catalog_entry_id=request.baseline_catalog_entry_id,
            )
            if (target.alias, target.connection_id) != (
                request.model_route,
                request.gateway_connection_id,
            ):
                return _blocked(CODE_ROUTE_TARGET_MISMATCH)
            if credential_resolver is None:
                return JobResult(status="blocked_external", code=CODE_GATEWAY_KEY_NOT_CONFIGURED)
            return resolve_gateway_route(
                session,
                context,
                connection_id=target.connection_id,
                alias=target.alias,
                credential_resolver=credential_resolver,
                policy=route_policy,
            )
    except GatewayRouteBlocked as exc:
        return JobResult(status=_ROUTE_BLOCK_STATUS.get(exc.code, "blocked"), code=exc.code)


def _model_evidence(route: GatewayRoute | None, hook: BridgeHook) -> dict[str, str | None]:
    """What the run did with a model, stored with the run (its compatibility tuple, P3-F1): the
    route it used (None for a model-less run) and its model requests. A run with no succeeded
    model request is no evidence of any model's quality, whatever its target: every consumer of
    a run's results (FTF-0907 onward; today only the engine-evidence view reads them) must gate on
    `model_requests_succeeded`."""
    counts = hook.model_request_counts()
    return {
        "model_route": None if route is None else route.alias,
        "model_route_connection_id": None if route is None else str(route.connection_id),
        "model_requests_succeeded": str(counts["succeeded"]),
        "model_requests_failed": str(counts["failed"]),
        "model_requests_refused": str(counts["refused"]),
    }


def _case_terminations(
    case_set: SuiteCaseSet, limited: LimitedRuntimeAdapter
) -> dict[str, CaseTermination]:
    """FTF-0615 S3: each case's termination, by its case id (what the recorder stores)."""
    out: dict[str, CaseTermination] = {}
    for case in case_set.cases:
        termination = limited.case_termination(case.case_key)
        if termination is not None:
            out[case.case_id] = termination
    return out


def _jsonable(value: object) -> Any:
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(v) for v in value]
    return repr(value)


def _thaw(value: object) -> Any:
    """Declared case input back to JSON: `case_adapter.freeze_declared_inputs` stores an object as
    a tuple of (key, value) pairs and an array as a tuple."""
    if type(value) is tuple:
        if value and all(type(i) is tuple and len(i) == 2 and type(i[0]) is str for i in value):
            return {k: _thaw(v) for k, v in value}
        return [_thaw(v) for v in value]
    return _jsonable(value)


@dataclass
class _CaseTrace:
    case_key: str
    declared_tool: str | None
    declared_arguments: Any
    started: float | None = None
    elapsed_ms: int | None = None
    outcome: str = "pending"  # every path through preflight / invoke sets the real one
    reported_tools: tuple[str, ...] = ()
    observed: list[dict[str, Any]] | None = None
    result: AdapterInvokeResult | None = None
    deadline_passed: bool = False
    checked: bool = False  # its calls were compared and judged; nothing may join them afterwards
    dispatched: int = 0  # real calls let through to the backend (the max_steps budget)
    model_failures: list[str] = field(default_factory=list)  # P3-F1: its failed model requests
    loops: ToolLoopDetector = field(default_factory=ToolLoopDetector)  # FTF-0615
    # FTF-0615: how often each assistant answer (its identity) came back, and the loops it made
    responses: Counter[str] = field(default_factory=Counter)
    assistant_loops: int = 0
    # FTF-0615 S4: the model turns charged to the case (its steps once it made one), and the
    # turns refused because the step limit was spent
    model_turns: int = 0
    turns_refused: int = 0
    # ... and which of its two step bounds it hit first ("model_turn" or "tool_dispatch")
    step_bound: str | None = None


@dataclass
class _Observer:
    """Records every real dispatch of an observable tool backend, per case."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    # worker thread -> its case: a call is attributed to the case whose worker made it, even
    # after that case's deadline (a hung worker keeps running), never to whichever case is current
    by_thread: dict[int, _CaseTrace] = field(default_factory=dict)
    late_calls: int = 0
    policy_attempts: int = 0  # real calls attempted outside the policy (all refused)


class ToolCallRefused(Exception):
    """A real tool call the runner refused BEFORE it reached the backend. The text is the
    reason only: `tool_policy`, `max_steps`, `case_deadline` or `unattributed`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _call_mismatch(observed: list[dict[str, Any]], reported: tuple[str, ...]) -> str | None:
    effective = Counter(
        call["tool"] for call in observed if "error" not in call and "refused" not in call
    )
    claimed = Counter(reported)
    if effective - claimed:
        return "unreported_tool_call"
    if claimed - effective:
        return "reported_call_not_observed"
    return None


@dataclass(frozen=True)
class _Verdict:
    """What a case's refused real call makes of it: its outcome and its synthesized result."""

    outcome: str
    status: str
    why: tuple[str, ErrorClassification]


_POLICY_VERDICT: Final = _Verdict(
    "tool_policy_violation", "error", ("tool_policy", ErrorClassification.REFUSAL)
)
# FTF-0615 (Section 69.2: a runaway is a failed outcome, never cancelled): a loop and the step
# limit end the case as the agent's own failure -- the runner refused its next call
_LOOP_VERDICT: Final = _Verdict(
    CODE_LOOP_DETECTED, "error", (CODE_LOOP_DETECTED, _RUNAWAY_CLASSIFICATION)
)
_STEPS_VERDICT: Final = _Verdict(
    "max_steps_exceeded", "error", ("max_steps", _RUNAWAY_CLASSIFICATION)
)
# FTF-0615 S4: a model request no case's worker made while a case of the run was live
CODE_UNATTRIBUTED_MODEL_TURN: Final = "unattributed_model_turn"
# FTF-0615 S4: the two step bounds of a case (both at `max_steps`); compared by value
_BOUND_TURN: Final = "model_turn"
_BOUND_DISPATCH: Final = "tool_dispatch"


class LimitedRuntimeAdapter:
    """`RuntimeAdapterProtocol` around any registered adapter, enforcing `RunLimits` at the
    protocol boundary (see the module docstring). It has `bind_bridge_hook` only when the wrapped
    adapter has one (FTF-0614-P3): a binding naming a model is refused by the bridge for an
    adapter that cannot receive the hook (`bridge_hook_unbindable`)."""

    def __init__(
        self,
        inner: RuntimeAdapterProtocol,
        limits: RunLimits,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._limits = limits
        self._clock = clock
        self._run_started: float | None = None
        self._results: dict[str, AdapterInvokeResult] = {}
        self._traces: dict[str, _CaseTrace] = {}
        self._fingerprint: str | None = None
        self._observer: _Observer | None = None
        self._hung: list[threading.Thread] = []
        bind = getattr(inner, "bind_bridge_hook", None)
        if callable(bind):
            # P3: an adapter that talks to a model receives the hook (and through it the one
            # admitted route); one that cannot is refused a model binding by the bridge
            self.bind_bridge_hook = bind
        self._unobserved_violation = False
        # tools called through the backend's instance attribute after the run ended (all refused)
        self.after_run_calls: list[str] = []
        self._policy_attempts_after = 0
        self.unattributed_calls = (
            0  # real dispatches no case's worker made (see run_development_suite)
        )
        # P3-F1: each running case's worker thread, for model failures; and failures no case made
        self._case_lock = threading.Lock()
        self._case_by_thread: dict[int, _CaseTrace] = {}
        self.model_failures_outside_cases: list[str] = []
        # FTF-0615 S4: model requests refused because no case's worker made them once the run's
        # cases had begun; the thread that drives the bridge (it built this wrapper) is the one
        # thread that may still ask with no case live (describe, attest)
        self.unattributed_model_turns = 0
        self._driving_thread = threading.get_ident()
        self._cases_started = False
        # FTF-0615 S3: tool loop detection for the run's backend, set when the run observes it
        self._backend_observation = TOOL_DETECTION_CALLS_UNOBSERVED

    # -- delegated identity ------------------------------------------------------------------

    def describe(self) -> AdapterDescribeResult:
        return self._inner.describe()

    def attest(self) -> RuntimeAttestation:
        attestation = self._inner.attest()
        if self._fingerprint is None and type(attestation) is RuntimeAttestation:
            self._fingerprint = attestation.source_fingerprint
        return attestation

    def reset(self, tenant_namespace: str) -> None:
        self._inner.reset(tenant_namespace)

    def cancel(self, case_id: str) -> AdapterInvokeResult:
        return self._inner.cancel(case_id)

    # -- observation of the real tool backend ---------------------------------------------------

    @contextmanager
    def observing(self) -> Iterator[bool]:
        """Observes every real dispatch of the adapter's tool backend for the run, if it exposes
        one. Yields whether it does."""
        backend = getattr(self._inner, "tool_environment", None)
        original = getattr(backend, "dispatch", None)
        if backend is None or not callable(original):
            self._backend_observation = TOOL_DETECTION_CALLS_UNOBSERVED
            yield False
            return
        # FTF-0615 S3: what the runner can see of this backend, for the whole run
        self._backend_observation = (
            TOOL_DETECTION_ACTIVE
            if _backend_state(backend) is not None
            else TOOL_DETECTION_STATE_UNOBSERVABLE
        )
        observer = _Observer()
        clock = self._clock
        limits = self._limits

        def observed(tool_name: str, **kwargs: Any) -> Any:
            started = clock()
            entry: dict[str, Any] = {
                "tool": tool_name,
                "arguments": _jsonable(kwargs.get("arguments")),
            }
            # FTF-0615: the call's identity and the backend's state before it (loop detection)
            key = call_key(tool_name, _jsonable(kwargs))
            state_before = _backend_state(backend)
            # every limit is decided here, BEFORE the real backend runs: a refused call never
            # reaches it, so its effect never happens (it is recorded and judged afterwards)
            refused: str | None = None
            with observer.lock:
                if tool_name not in limits.allowed_tools:
                    observer.policy_attempts += 1
                trace = observer.by_thread.get(threading.get_ident())
                if trace is None or trace.observed is None or trace.checked:
                    observer.late_calls += 1
                    refused = "unattributed"
                else:
                    if trace.deadline_passed:
                        entry["after_deadline"] = True
                        refused = "case_deadline"
                    elif tool_name not in limits.allowed_tools:
                        refused = "tool_policy"
                    elif trace.dispatched >= limits.max_steps:
                        # the bound on real calls holds for every case, model-driven or not
                        # (FTF-0615 S4: one model turn may ask for any number of calls)
                        refused = "max_steps"
                        if trace.step_bound is None:
                            trace.step_bound = _BOUND_DISPATCH
                    elif trace.loops.is_loop(key, state_before):
                        refused = CODE_LOOP_DETECTED
                    else:
                        trace.dispatched += 1
                    if refused is not None:
                        entry["refused"] = refused
                    trace.observed.append(entry)
            if refused is not None:
                entry["elapsed_ms"] = 0
                raise ToolCallRefused(refused)
            raised = True
            try:
                result = original(tool_name, **kwargs)
                raised = False
            except Exception as exc:
                entry["error"] = type(exc).__name__
                raise
            finally:
                entry["elapsed_ms"] = int((clock() - started) * 1000)
                state_after = _backend_state(backend)
                with observer.lock:
                    # attributed: an unattributed call was refused above
                    cast(_CaseTrace, trace).loops.ran(key, state_after, raised=raised)
            entry["result"] = _jsonable(result)
            return result

        backend.dispatch = observed
        self._observer = observer
        after_run = self.after_run_calls

        def closed(tool_name: str, **_kwargs: Any) -> Any:
            # the run is over: no thread -- one started before the run, a pool worker, a raw
            # `_thread` thread -- reaches the backend through the instance attribute any more.
            # The adapter is built fresh for each job, so this only closes a discarded instance.
            after_run.append(tool_name)
            raise ToolCallRefused("unattributed")

        try:
            yield True
        finally:
            backend.dispatch = closed
            self._observer = None
            self._policy_attempts_after = observer.policy_attempts
            with observer.lock:
                self.unattributed_calls = observer.late_calls

    def record_model_failure(self, code: str) -> None:
        """The hook's report of a failed or refused model request, on the thread that made it:
        charged to the case whose worker that is (P3-F1), else to no case."""
        with self._case_lock:
            trace = self._case_by_thread.get(threading.get_ident())
            if trace is None:
                self.model_failures_outside_cases.append(code)
            else:
                trace.model_failures.append(code)

    def record_model_response(self, identity: str) -> bool:
        """FTF-0615: the hook's report of an answered model request, on the thread that made it.
        True when this case has now had the identical answer `REPEAT_LIMIT` times (the loop);
        an answer on a thread that runs no case is never a case's loop."""
        with self._case_lock:
            trace = self._case_by_thread.get(threading.get_ident())
            if trace is None:
                return False
            trace.responses[identity] += 1
            loop = trace.responses[identity] >= REPEAT_LIMIT
            if loop:
                trace.assistant_loops += 1
            return loop

    def charge_model_turn(self) -> bool | str:
        """FTF-0615 S4: the hook's question before every model request, on the thread that makes
        it. A step is one iteration of the runtime loop, so a case is charged one step per model
        turn; False once its `max_steps` turns are spent (the turn is never begun). A request on
        a thread that runs no case is no case's turn: while a case of the run is live, or once
        the first case has started (until the run returns) on any thread but the one that
        drives the bridge, it is refused (`unattributed_model_turn`) and the run is refused
        with that code, as for a real tool call no case made -- a case must not spend turns on
        a thread nothing charges, in a gap between cases or after the last one either. The
        driving thread's own requests with no case live (describe, attest) are let through,
        charged to none."""
        with self._case_lock:
            ident = threading.get_ident()
            trace = self._case_by_thread.get(ident)
            if trace is None:
                stray = self._cases_started and ident != self._driving_thread
                if self._case_by_thread or stray:
                    self.unattributed_model_turns += 1
                    return CODE_UNATTRIBUTED_MODEL_TURN
                return True
            if trace.model_turns >= self._limits.max_steps:
                trace.turns_refused += 1
                if trace.step_bound is None:
                    trace.step_bound = _BOUND_TURN
                return False
            trace.model_turns += 1
            return True

    # -- the protocol, limited ------------------------------------------------------------------

    def _trace(self, request: AdapterInvokeRequest) -> _CaseTrace:
        trace = self._traces.get(request.case_id)
        if trace is None:
            inputs = dict(request.declared_inputs)
            tool = inputs.get("tool_name")
            trace = _CaseTrace(
                case_key=request.case_id,
                declared_tool=tool if type(tool) is str else None,
                declared_arguments=_thaw(inputs.get("arguments")),
            )
            self._traces[request.case_id] = trace
        return trace

    def _run_remaining(self) -> float:
        now = self._clock()
        if self._run_started is None:
            self._run_started = now
        return self._limits.run_seconds - (now - self._run_started)

    def preflight(self, request: AdapterInvokeRequest) -> bool:
        trace = self._trace(request)
        if self._hung:
            # a case missed its deadline: its worker may still be running, or may have run past
            # the deadline and changed the shared tool backend before exiting. No later case runs
            # on that state (its outcome would not be independent), whether or not it is alive.
            trace.outcome = "halted_after_hung_case"
            return False
        if self.policy_attempted():
            # a case tried a tool outside the policy (refused before it ran): the run is not
            # clean, so no later case runs on it
            trace.outcome = "halted_after_policy_violation"
            return False
        if self._run_remaining() <= 0:
            trace.outcome = "run_deadline_exceeded"
            return False
        if trace.declared_tool not in self._limits.allowed_tools:
            trace.outcome = "tool_policy_denied"  # before dispatch: the adapter never sees it
            return False
        admitted = self._inner.preflight(request)
        if admitted is not True:
            trace.outcome = "preflight_refused"
        return admitted

    def _synthesized(
        self,
        request: AdapterInvokeRequest,
        status: str,
        effects: tuple[str, ...],
        why: str,
        classification: ErrorClassification = ErrorClassification.NONE,
    ) -> AdapterInvokeResult:
        return AdapterInvokeResult(
            case_id=request.case_id,
            status=status,
            business_outcome=None,
            side_effects=effects,
            trace_ref=f"runner:{why}:{request.idempotency_key}",
            runtime_fingerprint=self._fingerprint or "",
            route_fingerprint=hashlib.sha256(f"runner\0{why}".encode()).hexdigest(),
            error_classification=classification,
        )

    def invoke(self, request: AdapterInvokeRequest) -> AdapterInvokeResult:
        trace = self._trace(request)
        observer = self._observer
        trace.observed = [] if observer is not None else None
        budget = min(self._limits.case_seconds, max(self._run_remaining(), 0.0))
        box: dict[str, Any] = {}

        def work() -> None:
            ident = threading.get_ident()
            if observer is not None:
                with observer.lock:
                    observer.by_thread[ident] = trace
            with self._case_lock:
                self._case_by_thread[ident] = trace
            try:
                box["result"] = self._inner.invoke(request)
            except BaseException as exc:  # noqa: BLE001 -- re-raised on the caller's thread
                box["error"] = exc
            finally:
                # the ident is free for reuse once this thread ends: a later thread with the same
                # ident must never be attributed to this (already checked) case
                if observer is not None:
                    with observer.lock:
                        observer.by_thread.pop(ident, None)
                with self._case_lock:
                    self._case_by_thread.pop(ident, None)

        trace.started = self._clock()
        self._cases_started = True  # FTF-0615 S4: from here on only cases and the driver ask
        worker = threading.Thread(target=work, name=f"sovra-case-{request.case_id}", daemon=True)
        worker.start()
        worker.join(budget)
        trace.elapsed_ms = int((self._clock() - trace.started) * 1000)
        if worker.is_alive():
            trace.deadline_passed = True  # read under the observer lock; a bool store is atomic
            self._hung.append(worker)
            trace.outcome = "case_deadline_exceeded"
            try:
                self._inner.cancel(request.case_id)
            except Exception:  # noqa: BLE001,S110 -- a hung case may not be cancellable; recorded
                pass
            result = self._synthesized(request, "cancelled", (), "case_deadline_exceeded")
            self._results[request.case_id] = result
            return result
        verdict = self._observed_verdict(trace)
        if "error" in box:
            if verdict is None and trace.assistant_loops:
                # FTF-0615: the adapter let the assistant-loop refusal propagate -- still the
                # agent's own loop (a scored failure), never an infrastructure error (Section 69.2)
                verdict = _LOOP_VERDICT
            elif verdict is None and trace.turns_refused:
                # FTF-0615 S4: the adapter let the step-limit refusal of a model turn propagate
                verdict = _STEPS_VERDICT
            if verdict is not None:
                # the refused call is what ended the case: its limit wins over the exception
                trace.outcome = verdict.outcome
                result = self._synthesized(request, verdict.status, (), *verdict.why)
                trace.checked = True
                self._results[request.case_id] = result
                return result
            trace.outcome = "adapter_exception"
            raise box["error"]
        result = box["result"]
        if type(result) is not AdapterInvokeResult:
            trace.outcome = "adapter_contract_violation"
            return result  # the bridge never scores it (the adapter has no state for the case)
        trace.result = result
        trace.reported_tools = tuple(
            effect[len(_TOOL_CALL) :]
            for effect in result.side_effects
            if effect.startswith(_TOOL_CALL)
        )
        trace.outcome = result.status
        if verdict is not None:
            # a real call refused for the policy or the step limit (it never ran)
            trace.outcome = verdict.outcome
            result = self._synthesized(request, verdict.status, result.side_effects, *verdict.why)
        elif trace.assistant_loops:
            # FTF-0615: the agent gave the identical answer REPEAT_LIMIT times (Section 25)
            trace.outcome = CODE_LOOP_DETECTED
            result = self._synthesized(request, "error", result.side_effects, *_LOOP_VERDICT.why)
        elif trace.turns_refused:
            # FTF-0615 S4: the case asked for a model turn beyond its step limit (never begun)
            trace.outcome = _STEPS_VERDICT.outcome
            result = self._synthesized(
                request, _STEPS_VERDICT.status, result.side_effects, *_STEPS_VERDICT.why
            )
        elif trace.model_failures:
            # P3-F1: a model request of this case failed or was refused; whatever the adapter
            # made of it, the case cannot pass (Law 17)
            trace.outcome = CODE_MODEL_REQUEST_FAILED
            result = self._synthesized(
                request,
                "error",
                result.side_effects,
                CODE_MODEL_REQUEST_FAILED,
                ErrorClassification.FATAL,
            )
        elif len(trace.reported_tools) > self._limits.max_steps and not (
            trace.model_turns and trace.observed is None
        ):
            # FTF-0615 S4: a model-driven case whose calls the runner cannot see has only the
            # turn bound (its stored row says so: calls_unobserved, model_turn)
            trace.outcome = _STEPS_VERDICT.outcome
            result = self._synthesized(request, "error", result.side_effects, *_STEPS_VERDICT.why)
        elif any(tool not in self._limits.allowed_tools for tool in trace.reported_tools):
            if trace.observed is None:
                self._unobserved_violation = True  # its effect is unknown: no later case runs
            trace.outcome = "tool_policy_violation"
            result = self._synthesized(
                request,
                "error",
                result.side_effects,
                "tool_policy",
                ErrorClassification.REFUSAL,
            )
        elif trace.observed is not None and (
            mismatch := _call_mismatch(trace.observed, trace.reported_tools)
        ):
            # the effective real calls (a refused dispatch changed nothing) must be exactly the
            # reported ones: an extra one is unreported, a missing one was claimed but never made
            trace.outcome = mismatch
            result = self._synthesized(request, "cancelled", result.side_effects, mismatch)
        trace.checked = True
        self._results[request.case_id] = result
        return result

    def _observed_verdict(self, trace: _CaseTrace) -> _Verdict | None:
        """The limit the case's own real calls broke (each refused before it ran), if any."""
        if trace.observed is None:
            return None
        if any(call["tool"] not in self._limits.allowed_tools for call in trace.observed):
            return _POLICY_VERDICT
        if any(call.get("refused") == CODE_LOOP_DETECTED for call in trace.observed):
            return _LOOP_VERDICT
        if any(call.get("refused") == "max_steps" for call in trace.observed):
            return _STEPS_VERDICT
        return None

    def policy_attempted(self) -> bool:
        """Whether any real call outside the policy was attempted in this run (every one was
        refused before it ran), or an unobservable adapter reported one."""
        observer = self._observer
        attempts = observer.policy_attempts if observer is not None else self._policy_attempts_after
        return self._unobserved_violation or attempts > 0

    def hung_worker_alive(self) -> bool:
        return any(worker.is_alive() for worker in self._hung)

    def late_policy_violations(self) -> list[str]:
        """Cases that missed their deadline and then really called a tool outside the policy.
        Their result was fixed at the deadline (`timeout`), so the policy is checked again over
        everything their worker did."""
        observer = self._observer
        lock = observer.lock if observer is not None else threading.Lock()
        with lock:
            return sorted(
                key
                for key, trace in self._traces.items()
                if trace.deadline_passed
                and trace.observed is not None
                and any(call["tool"] not in self._limits.allowed_tools for call in trace.observed)
            )

    def collect_outcome(self, case_id: str) -> AdapterInvokeResult:
        if case_id in self._results:
            return self._results[case_id]
        return self._inner.collect_outcome(case_id)

    # -- what the run leaves for its artifacts --------------------------------------------------

    def refused_outside_cases(self) -> dict[str, Any]:
        """Real tool calls no case made, all refused before the backend ran (`unattributed`):
        during the run (any one blocks the run) and after it ended, up to now."""
        after_run = list(self.after_run_calls)
        return {
            "reason": "unattributed",
            "during_run": self.unattributed_calls,
            "after_run": len(after_run),
            "after_run_tools": after_run,
        }

    def case_documents(
        self, case_key: str, *, refused_outside_cases: Mapping[str, Any] | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(raw output, step trace) of a case that reached `invoke`; None for one that did not.
        The trace carries the run's refused calls outside any case (one snapshot per run)."""
        trace = self._traces.get(case_key)
        if trace is None or trace.started is None:
            return None
        result = self._results.get(case_key, trace.result)
        raw = {
            "schema": RAW_SCHEMA,
            "case_key": case_key,
            "adapter_result": None
            if trace.result is None
            else {
                "status": trace.result.status,
                "error_classification": trace.result.error_classification.value,
                "business_outcome": _jsonable(trace.result.business_outcome),
                "side_effects": list(trace.result.side_effects),
                "trace_ref": trace.result.trace_ref,
            },
            "recorded_status": None if result is None else result.status,
        }
        steps = [
            {
                "index": index,
                "type": "tool_call",
                "tool": tool,
                "arguments": trace.declared_arguments if tool == trace.declared_tool else None,
                "allowed": tool in self._limits.allowed_tools,
            }
            for index, tool in enumerate(trace.reported_tools)
        ]
        step_trace = {
            "schema": TRACE_SCHEMA,
            "case_key": case_key,
            "outcome": trace.outcome,
            "complete": OUTCOMES.get(trace.outcome, False),
            "limits": self._limits.document(),
            "declared": {"tool": trace.declared_tool, "arguments": trace.declared_arguments},
            "steps": steps,
            "observed_tool_calls": trace.observed,
            "refused_outside_cases": dict(
                self.refused_outside_cases()
                if refused_outside_cases is None
                else refused_outside_cases
            ),
            "elapsed_ms": trace.elapsed_ms,
            # FTF-0615: whether tool loop detection was active for this case, and its loops
            "loop_detection": {
                "tool_repetition": self._detection(trace),
                "repeat_limit": REPEAT_LIMIT,
                "tool_loops": trace.loops.loops,
                "assistant_loops": trace.assistant_loops,
            },
            # FTF-0615 S4: the turns the hook charged to the case (its steps); a case that made
            # no model request keeps the blocked-dependency note -- no turn is invented
            "model_turns": {
                "status": "counted",
                "charged": trace.model_turns,
                "refused_at_step_limit": trace.turns_refused,
            }
            if trace.model_turns
            else dict(_MODEL_TURNS_BLOCKED),
            "token_usage": None,
        }
        return raw, step_trace

    def ended_by_runaway_bound(self, case_key: str) -> bool:
        """FTF-0615 S4: whether the runner ended the case at a runaway bound (a loop, the step
        limit). The bridge asks before it relabels an overrun: the runaway verdict wins."""
        trace = self._traces.get(case_key)
        if trace is None:
            return False
        # the runner's own constants, compared by value (FTF-0615 F1: identity held only while
        # every runaway outcome was assigned from the same objects)
        return trace.outcome == _LOOP_VERDICT.outcome or trace.outcome == _STEPS_VERDICT.outcome

    def case_termination(self, case_key: str) -> CaseTermination | None:
        """FTF-0615 S3: why the case ended, as stored with its result; None for a case the
        runner never saw."""
        trace = self._traces.get(case_key)
        if trace is None:
            return None
        detection = self._detection(trace)
        # the runner's own constants, compared by value and exactly (never trimmed or re-cased)
        unobserved = detection == TOOL_DETECTION_CALLS_UNOBSERVED
        ended_by_dispatch_bound = (
            trace.outcome == _STEPS_VERDICT.outcome and trace.step_bound == _BOUND_DISPATCH
        )
        if trace.model_turns and not ended_by_dispatch_bound:
            # FTF-0615 S4: a case that made a model request has two step bounds, its model turns
            # and (where the runner sees them) its real tool calls. The row reports the counter
            # that ended it: its real calls when their bound did (below), its model turns in
            # every other case (the hook saw every turn, so the count exists). Retries count
            # real tool calls -- unknown where none is seen, and not bounded by the turns
            return CaseTermination(
                reason=trace.outcome,
                tool_loop_detection=detection,
                steps_used=trace.model_turns,
                step_unit="model_turn",
                retries=None if unobserved else trace.loops.retries,
            )
        if unobserved:
            # the runner sees no call: the adapter's own reported calls (what its step-limit verdict
            # was judged on), labelled as reported; retries are unknown, never a fabricated 0. A
            # case invoked that returned no AdapterInvokeResult (it raised, hung, broke the
            # contract) reported nothing: no count exists, so none is stored (NULL, never an
            # invented 0); a case refused before invoke reported nothing either -- a true 0
            invoked_without_result = trace.started is not None and trace.result is None
            return CaseTermination(
                reason=trace.outcome,
                tool_loop_detection=detection,
                steps_used=None if invoked_without_result else len(trace.reported_tools),
                step_unit="reported_tool_call",
                retries=None,
            )
        return CaseTermination(
            reason=trace.outcome,
            tool_loop_detection=detection,
            steps_used=trace.dispatched,
            # one step is one real tool call the runner saw: a model-less case, or a
            # model-driven one that its call bound ended
            step_unit="tool_dispatch",
            retries=trace.loops.retries,
        )

    def _detection(self, trace: _CaseTrace) -> str:
        """Tool loop detection for a case: the run's backend observation, never whether this case
        started; a state that became unreadable during the case makes it state_unobservable."""
        observation = self._backend_observation
        if observation == TOOL_DETECTION_ACTIVE and trace.loops.unobservable:
            return TOOL_DETECTION_STATE_UNOBSERVABLE
        return observation

    def outcomes(self) -> dict[str, str]:
        return {key: trace.outcome for key, trace in self._traces.items()}


def _is_pool_worker(thread: threading.Thread) -> bool:
    """An AnyIO pooled worker thread: its type IS anyio's own `WorkerThread` class (identity,
    never a name or a look-alike class). No anyio backend loaded -> no such worker exists."""
    backend = sys.modules.get("anyio._backends._asyncio")
    return backend is not None and type(thread) is getattr(backend, "WorkerThread", None)


def _stray_threads(
    before: set[threading.Thread], *, grace_seconds: float = _POOL_WORKER_GRACE_SECONDS
) -> list[threading.Thread]:
    """Threads started during the run that are still alive. The bridge's AnyIO pool workers are
    shutting down when its event loop has closed; each is given a bounded grace to exit. A class
    match never exempts a thread by itself: one still alive after the grace (a worker still
    running a call it was handed, whoever handed it) is a stray thread like any other."""
    deadline = time.monotonic() + grace_seconds
    stray: list[threading.Thread] = []
    for thread in threading.enumerate():
        if thread in before or not thread.is_alive():
            continue
        if _is_pool_worker(thread):
            thread.join(max(deadline - time.monotonic(), 0.0))
            if not thread.is_alive():
                continue
        stray.append(thread)
    return stray


# FTF-0615 F2-C: the limits the run ran under and its tenant namespace, stored with it (its
# compatibility tuple), so a retry under the same bridge run id is the same run only under the
# same limits in the same namespace
# (as the SHA-256 of their canonical document: bounded whatever the number of allowed tools)
RUN_LIMITS_KEY: Final = "run_settings_sha256"


def _limits_text(limits: RunLimits, tenant_namespace: str) -> str:
    document = {"limits": limits.document(), "tenant_namespace": tenant_namespace}
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _find_replay(
    request: JobRequest,
    open_session: SessionOpener,
    context: TenantContext,
    route: GatewayRoute | None,
) -> ReplayableRun | None:
    """FTF-0615 F2-C: the run already recorded under the request's bridge run id, if it is this
    same run (see `find_replayable_run`); None when there is none."""
    with open_session() as session:
        return find_replayable_run(
            session,
            context,
            actor=request.actor,
            project_id=request.project_id,
            bridge_run_id=request.bridge_run_id,
            suite_id=request.suite_id,
            purpose="development",
            model_version_id=request.model_version_id,
            baseline_catalog_entry_id=request.baseline_catalog_entry_id,
            identity={
                "source_fingerprint": request.expected_source_fingerprint,
                "model_route": None if route is None else route.alias,
                "model_route_connection_id": None if route is None else str(route.connection_id),
                RUN_LIMITS_KEY: _limits_text(request.limits, request.tenant_namespace),
            },
        )


def _replayed(replay: ReplayableRun, case_set: SuiteCaseSet) -> JobResult:
    """The stored run as this attempt's result: its stored status and each case's stored outcome
    (its termination reason, or its status for a run recorded without one), never recomputed. A
    stored run whose cases are not exactly the loaded suite's is `evaluation_run_conflict`."""
    keys = {case.case_id: case.case_key for case in case_set.cases}
    # FTF-0615-F2C-B: the stored run's cases are exactly the loaded suite's, or it is not this
    # run (never a silent fallback to an unknown case's id)
    if sorted(str(case.case_id) for case in replay.cases) != sorted(keys):
        return _blocked("evaluation_run_conflict")
    outcomes = tuple(
        sorted(
            (keys[str(case.case_id)], case.termination_reason or case.status)
            for case in replay.cases
        )
    )
    return JobResult(
        status="recorded",
        code=None,
        evaluation_run_id=replay.run.id,
        run_status=replay.run.status,
        replayed=True,
        case_outcomes=outcomes,
    )


def _load_suite(
    request: JobRequest, open_session: SessionOpener, context: TenantContext
) -> SuiteCaseSet:
    with open_session() as session:
        return load_locked_development_suite(
            session,
            context,
            project_id=request.project_id,
            suite_id=request.suite_id,
            role=Role(request.actor.role),
        )


def _write_artifacts(
    storage: CaseArtifactStorage,
    request: JobRequest,
    case_set: SuiteCaseSet,
    bridge: BridgeRunResult,
    limited: LimitedRuntimeAdapter,
) -> dict[str, dict[str, ArtifactReference]]:
    # bound to this run's own log: a re-run under the same bridge run id (refused by the store as
    # evaluation_run_conflict) writes new objects and never overwrites a recorded run's artifacts
    run_key = artifact_run_key(request.project_id, f"{bridge.run_id}\0{bridge.log_sha256}")
    case_ids = {case.case_key: case.case_id for case in case_set.cases}
    written: dict[str, dict[str, ArtifactReference]] = {}
    # one snapshot for the whole run, so every case's trace states the same counts (A5)
    outside = limited.refused_outside_cases()
    for record in bridge.cases:
        documents = limited.case_documents(record.case_key, refused_outside_cases=outside)
        if documents is None:
            continue  # never reached the runtime: no output, no trace (the store refuses one)
        case_id = uuid.UUID(case_ids[record.case_key])
        raw, trace = documents
        written[str(case_id)] = {
            kind: write_case_artifact(
                storage,
                organization_id=request.organization_id,
                case_id=case_id,
                run_key=run_key,
                kind=kind,
                document=document,
            )
            for kind, document in (("raw_output", raw), ("tool_trace", trace))
        }
    return written


def run_development_suite(
    request: JobRequest,
    *,
    open_session: SessionOpener,
    release_connections: Callable[[], None],
    storage: CaseArtifactStorage | None,
    adapters: Mapping[str, RegisteredAdapter] = ADAPTERS,
    workspace_parent: Path | None = None,
    credential_resolver: CredentialResolver | None = None,
    route_policy: ConnectionPolicy = DEFAULT_ROUTE_POLICY,
) -> JobResult:
    """Runs one locked development suite end to end, or returns the typed refusal."""
    targets = [t for t in (request.model_version_id, request.baseline_catalog_entry_id) if t]
    if len(targets) != 1:
        return _blocked("target_not_pinned")
    registered = adapters.get(request.adapter_name)
    if registered is None:
        return _blocked("unknown_target_adapter")
    if storage is None:
        return _blocked("case_artifact_storage_not_configured")
    try:
        component_lock.verify_installed_inspect_lock()
    except component_lock.ComponentLockError:
        return _blocked(component_lock.CODE_COMPONENT_LOCK_MISMATCH)
    context = TenantContext(request.organization_id)
    try:
        case_set = _load_suite(request, open_session, context)
    except CaseAdapterError as exc:
        return _blocked(exc.code)
    except EvaluationSuiteNotFoundError:
        return _blocked("not_found")
    except _STORE_DOWN:
        return _blocked(CODE_STORE_UNAVAILABLE)
    try:
        route = _resolve_route(request, open_session, context, credential_resolver, route_policy)
    except _STORE_DOWN:
        return _blocked(CODE_STORE_UNAVAILABLE)
    if isinstance(route, JobResult):
        return route
    adapter = registered.build()
    if adapter.attest().source_fingerprint != request.expected_source_fingerprint:
        return _blocked("target_identity_mismatch")
    # FTF-0615 F2-C: a retry of a run already recorded under this bridge run id (its record's
    # acknowledgement was lost: `evaluation_store_unavailable` after the commit) reports that run,
    # with its STORED status and outcomes, and runs nothing. Asked only now, after every check a
    # fresh run passes (target, adapter, storage, component lock, the suite read under the
    # caller's role, the route, the adapter's identity).
    try:
        replay = _find_replay(request, open_session, context, route)
    except EvaluationRunError as exc:
        return _blocked(exc.code)
    except _STORE_DOWN:
        return _blocked(CODE_STORE_UNAVAILABLE)
    if replay is not None:
        return _replayed(replay, case_set)

    limited = LimitedRuntimeAdapter(adapter, request.limits)
    hook = BridgeHook(
        policy=ScreeningPolicy(
            "standard", "standard", None, frozenset(request.limits.allowed_tools)
        ),
        approved_settings={},
        route=None if route is None else route.admitted(),
        transport=None if route is None else chat_transport(route),
        on_model_failure=limited.record_model_failure,
        on_model_response=limited.record_model_response,
        on_model_turn=limited.charge_model_turn,
    )
    # a run with a route names its model; the bridge refuses one an adapter cannot receive
    # (`bridge_hook_unbindable`: the registered reference backend runs no model)
    binding = _MODEL_LESS if route is None else ModelBinding(route.alias, "litellm")
    release_connections()
    # every thread alive before the run: one the run starts and leaves running is checked below
    threads_before = set(threading.enumerate())
    try:
        with limited.observing():
            bridge = run_suite_through_runtime(
                limited,
                case_set,
                hook=hook,
                entry_kind=registered.entry_kind,
                is_reconstructed_adapter=False,
                model_binding=binding,
                tenant_namespace=request.tenant_namespace,
                deadline_seconds=float(request.limits.case_seconds),
                run_id=request.bridge_run_id,
                workspace_parent=workspace_parent,
            )
            # still observing: a hung worker alive now could change state after the evidence is
            # taken, and its later calls would be seen by nothing
            still_running = limited.hung_worker_alive()
            late_violations = limited.late_policy_violations()
            policy_attempted = limited.policy_attempted()
            # a thread started during the run (by the adapter) and still alive: once the
            # observation ends, what it does is seen by nothing -> the run is refused. Checked
            # while the observation is still in place.
            stray_threads = _stray_threads(threads_before)
    except BridgeError as exc:
        return _blocked(exc.code)
    outcomes = tuple(sorted(limited.outcomes().items()))
    if still_running:
        return JobResult(status="blocked", code="hung_case_still_running", case_outcomes=outcomes)
    if late_violations:
        # a timed-out case made a real call outside the policy after its deadline: an unauthorized
        # side effect (Section 24) that its `timeout` would hide -> the run is not recorded
        return JobResult(
            status="blocked", code="tool_policy_violation_after_deadline", case_outcomes=outcomes
        )
    if policy_attempted:
        # a real call outside the policy was attempted (refused before it ran): the run is not
        # clean and is not recorded
        return JobResult(status="blocked", code="tool_policy_violation", case_outcomes=outcomes)
    if limited.unattributed_calls:
        # a real call on the backend that no case's worker made (a thread the adapter started,
        # anything else in the process): its effect cannot be bound to a case -> nothing recorded
        return JobResult(status="blocked", code="unattributed_tool_call", case_outcomes=outcomes)
    if limited.unattributed_model_turns:
        # FTF-0615 S4: a model request no case's worker made while a case ran (refused before it
        # was screened or sent): its turn cannot be charged to a case -> nothing recorded
        return JobResult(
            status="blocked", code=CODE_UNATTRIBUTED_MODEL_TURN, case_outcomes=outcomes
        )
    if stray_threads:
        return JobResult(
            status="blocked", code="adapter_thread_still_running", case_outcomes=outcomes
        )
    model_failures = hook.model_failures()
    if model_failures:
        # P3-F1 (Law 17): a model request failed or was refused -- by the gateway, the screen or
        # the route -- so the run is never recorded as a pass, even if the adapter caught it
        return JobResult(
            status="blocked",
            code=CODE_MODEL_REQUEST_FAILED,
            case_outcomes=outcomes,
            model_request_failures=model_failures,
        )
    try:
        artifacts = _write_artifacts(storage, request, case_set, bridge, limited)
    except CaseArtifactError as exc:
        return JobResult(status="blocked", code=exc.code, case_outcomes=outcomes)
    release_connections()
    try:
        recorded = record_bridge_run(
            open_session,
            context,
            bridge,
            case_set,
            limited,
            purpose="development",
            actor=request.actor,
            model_version_id=request.model_version_id,
            baseline_catalog_entry_id=request.baseline_catalog_entry_id,
            case_artifacts=artifacts,
            artifact_bucket=storage.bucket,
            model_evidence={
                **_model_evidence(route, hook),
                RUN_LIMITS_KEY: _limits_text(request.limits, request.tenant_namespace),
            },
            case_terminations=_case_terminations(case_set, limited),
        )
    except (ResultReaderError, BridgeError, EvaluationRunError) as exc:
        return JobResult(status="blocked", code=exc.code, case_outcomes=outcomes)
    except _STORE_DOWN:
        # the database went away after the run: nothing was recorded (the transaction never
        # committed), and the run is never reported as recorded
        return JobResult(status="blocked", code=CODE_STORE_UNAVAILABLE, case_outcomes=outcomes)
    return JobResult(
        status="recorded",
        code=None,
        evaluation_run_id=recorded.run.id,
        run_status=recorded.run.status,
        replayed=recorded.replayed,
        case_outcomes=outcomes,
    )
