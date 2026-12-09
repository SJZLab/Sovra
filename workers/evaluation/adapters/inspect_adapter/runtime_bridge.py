"""FTF-R004-P3 -- Inspect runtime bridge: run a locked suite through the target runtime adapter.

Section 66.3-66.4, 77.3, 77.5, 78.2 and Q16/Q35. Acceptance: "Use qualified Agent Bridge or
actual-runtime adapter; execute original orchestration and real isolated dependencies with
identity pinning." Negative: "A reconstructed generic agent ... cannot pass."

`run_suite_through_runtime` builds a pinned-Inspect `Task` whose only solver,
`native_runtime_adapter`, calls a registered native `RuntimeAdapterProtocol` adapter. Each case
goes through `preflight`, then `invoke` (immutable `ModelBinding`, deadline, idempotency key),
then `collect_outcome`. Nothing else decides a case: no `react()` / `basic_agent()` / generic
agent, no model call by Inspect (model-less mode, `none/none`).

Refusals (`BridgeError.code`, stable, content-free):

* `integration_required` -- `evaluate_target_runtime_qualification` did not return QUALIFIED
  (a reconstructed adapter without every FTF-04A25 parity category);
* `unsupported_entry_kind` / `unsupported_model_binding_key` -- the FTF-04A25 closed contracts;
* `runtime_identity_changed` -- `attest()` and `describe()` are pinned before the run and
  re-checked before every case and after the run; any changed fingerprint (observed time aside)
  is a refusal;
* `generic_agent_solver_forbidden` -- the Inspect log's plan is not exactly the one native
  solver, or a model was called;
* `telemetry_configured` -- `INSPECT_TELEMETRY` / `INSPECT_REQUIRED_HOOKS` is set;
* `outbound_call_blocked` -- the run opened (or tried to open) a network connection, sent to
  a non-local address, resolved a name or started a process / foreign call; the whole run, from
  the first adapter call (`describe`) to the final identity re-check, executes under an
  interpreter audit hook plus socket send guard (`_NetworkGuard`), so it passes only under
  network denial. The only process allowed is the pinned Inspect release's own read-only git
  revision lookup;
* `adapter_contract_violation` -- the adapter returned something other than the exact
  FTF-04A25 type (`AdapterDescribeResult`, `RuntimeAttestation`, `bool` from preflight,
  `AdapterInvokeResult` whose invariants still hold);
* `runtime_identity_changed` also covers a case outcome that, collected again after the run,
  is not exactly the one recorded (status, business outcome, trace, runtime and route
  fingerprints are pinned for the whole run);
* `component_lock_mismatch` -- FTF-R004-P6: at run start, before any adapter call, the installed
  `inspect-ai` is compared with its `uv.lock` pin (`component_lock.verify_installed_inspect_lock`:
  version, qualified locked wheel, installed files against RECORD and the qualified content
  digest); a mismatch or an unreadable lock / metadata is a refusal, never a run. The sha256 of
  the resulting inspect_ai lock entry is `BridgeRunResult.inspect_ai_lock_sha256`;
* `bridge_invalid_request` with `provenance` -- the case set did not come from
  `load_locked_development_suite`, or was altered after it was loaded (content digest);
* `provider_boundary_denied` / `generation_config_parity_blocked` -- the `BridgeHook`, which
  applies FTF-R004-P2 screening and attempt capture and the FTF-R004-P1 parity comparison to the
  model traffic of a bridged route.

The log directory is a private (mode 0700) temp workspace created per run; no remote log or eval
destination is ever passed. `BridgeRunResult.log_sha256` is the sha256 of the log file as written
(FTF-R004-P4 re-checks it).

`observe_inspect_generation_forwarding` runs the pinned release's own request->config conversion
(`generate_config_from_openai_completions`, then `clear_generation_params` unless
`forward_generation_config`) so the release's behaviour is captured and compared with P1 rather
than assumed.

`mockllm` is never imported here. Real model routes through the org LiteLLM gateway (FTF-H005
route pinning) are BLOCKED_EXTERNAL; a customer target beyond the reference backend is FTF-H008.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import ipaddress
import json
import math
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai.agent._bridge.completions import generate_config_from_openai_completions
from inspect_ai.agent._bridge.util import clear_generation_params
from inspect_ai.dataset import MemoryDataset
from inspect_ai.log import read_eval_log
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer
from inspect_ai.solver import Generate, TaskState, solver

from app.target_connectors.production_faithful_target_agent_harness_contract import (
    AdapterDescribeResult,
    AdapterInvokeRequest,
    AdapterInvokeResult,
    ErrorClassification,
    HarnessContractError,
    ModelBinding,
    QualificationStatus,
    ReconstructedAdapterDeclaration,
    RuntimeAdapterProtocol,
    RuntimeAttestation,
    evaluate_target_runtime_qualification,
    validate_model_binding_override,
    validate_runtime_entry_kind,
)
from workers.evaluation.adapters.inspect_adapter import component_lock
from workers.evaluation.adapters.inspect_adapter.case_adapter import (
    BridgeCase,
    SuiteCaseSet,
    is_loaded_suite_case_set,
)
from workers.evaluation.adapters.inspect_adapter.generation_config_parity import (
    DeclaredGenerationChange,
    GenerationParityResult,
    capture_effective_generation_settings,
    compare_generation_parity,
)
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (
    AttemptEvidence,
    FilterOutcome,
    ProviderBoundaryError,
    ScreeningPolicy,
    apply_approval_filter,
    capture_response_attempts,
    screen_outbound_model_request,
)

__all__ = [
    "NATIVE_SOLVER_NAME",
    "AdmittedRoute",
    "BridgeError",
    "BridgeHook",
    "BridgeRunResult",
    "CaseRunRecord",
    "observe_inspect_generation_forwarding",
    "run_suite_through_runtime",
]

NATIVE_SOLVER_NAME = "native_runtime_adapter"
_MODEL_LESS_BINDING = "n/a"  # a ModelBinding naming no model: the native, model-less reference run
_SCORER_NAME = "adapter_reported_status"

CODE_INTEGRATION_REQUIRED = "integration_required"
CODE_UNSUPPORTED_ENTRY_KIND = "unsupported_entry_kind"
CODE_UNSUPPORTED_BINDING_KEY = "unsupported_model_binding_key"
CODE_IDENTITY_CHANGED = "runtime_identity_changed"
CODE_GENERIC_AGENT = "generic_agent_solver_forbidden"
CODE_TELEMETRY = "telemetry_configured"
CODE_OUTBOUND = "outbound_call_blocked"
CODE_PROVIDER_DENIED = "provider_boundary_denied"
CODE_PARITY_BLOCKED = "generation_config_parity_blocked"
CODE_RUN_FAILED = "inspect_run_failed"
CODE_INVALID_REQUEST = "bridge_invalid_request"
CODE_ADAPTER_MISMATCH = "adapter_case_mismatch"
CODE_HOOK_UNBINDABLE = "bridge_hook_unbindable"
CODE_ADAPTER_CONTRACT = "adapter_contract_violation"
CODE_ROUTE_NOT_ADMITTED = "model_route_not_admitted"
# FTF-0614-P3-F1: a model request failed in the transport without a stable code of its own
CODE_MODEL_TRANSPORT_FAILED = "model_transport_failed"
# FTF-0615: the response that repeats an identical assistant answer the loop limit's time; the
# case ends as a loop (a scored failure), the run is not blocked (it is not a provider failure)
CODE_LOOP_DETECTED = "loop_detected"
# FTF-0615 S4: the case's step limit is spent -- a model turn beyond it is never begun
CODE_MAX_STEPS_EXCEEDED = "max_steps_exceeded"
# response fields that differ between two otherwise identical answers (never compared)
_VOLATILE_RESPONSE_KEYS = frozenset(
    {"id", "call_id", "created", "created_at", "system_fingerprint", "usage"}
)
# FTF-0614-P3-F1: request keys never sent on a gateway route (LiteLLM routes on them)
_GATEWAY_STEERING_KEYS = frozenset({"metadata"})
CODE_COMPONENT_LOCK_MISMATCH = component_lock.CODE_COMPONENT_LOCK_MISMATCH
STATUS_DEADLINE_EXCEEDED = "deadline_exceeded"
STATUS_OUTCOME_MISMATCH = "outcome_mismatch"

_TELEMETRY_ENV = ("INSPECT_TELEMETRY", "INSPECT_REQUIRED_HOOKS", "INSPECT_API_KEY_OVERRIDE")

# Inspect's `GenerateConfig` field -> the OpenAI request key the same setting arrives under.
_CONFIG_TO_REQUEST_KEY = {
    "max_tokens": "max_tokens",
    "top_p": "top_p",
    "temperature": "temperature",
    "stop_seqs": "stop",
    "frequency_penalty": "frequency_penalty",
    "presence_penalty": "presence_penalty",
    "seed": "seed",
    "num_choices": "n",
    "logprobs": "logprobs",
    "top_logprobs": "top_logprobs",
    "logit_bias": "logit_bias",
    "parallel_tool_calls": "parallel_tool_calls",
    "reasoning_effort": "reasoning_effort",
}


class BridgeError(Exception):
    """The bridge refused or failed a run. `code` is stable; the message holds no case,
    prompt, URL or tool content."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# --------------------------------------------------------------------------- model-traffic hook


def observe_inspect_generation_forwarding(
    request_body: Mapping[str, object], *, forward_generation_config: bool
) -> Mapping[str, object]:
    """The generation settings the pinned Inspect release keeps from one OpenAI-compatible
    request: its own request->config conversion, then its own parameter clearing unless
    `forward_generation_config` is set. Returned as FTF-R004-P1 captured settings."""
    if not isinstance(request_body, Mapping):
        raise BridgeError(CODE_INVALID_REQUEST, "request body must be a mapping")
    body = dict(request_body)
    config = generate_config_from_openai_completions(body)
    if not forward_generation_config:
        clear_generation_params(config)
    observed: dict[str, object] = {}
    for config_field, request_key in _CONFIG_TO_REQUEST_KEY.items():
        value = getattr(config, config_field, None)
        if value is None:
            continue
        observed[request_key] = value
    if "max_tokens" in observed and "max_completion_tokens" in body:
        observed["max_completion_tokens"] = observed.pop("max_tokens")
    return capture_effective_generation_settings(observed)


@dataclass(frozen=True)
class AdmittedRoute:
    """FTF-0614-P3: the one model route a run may reach -- the gateway host, its port and the
    address it resolved to BEFORE the guard was armed (`workers.evaluation.gateway_route`)."""

    host: str
    port: int
    address: str

    def __post_init__(self) -> None:
        if type(self.host) is not str or not self.host or self.host != self.host.strip():
            raise BridgeError(CODE_INVALID_REQUEST, "route host")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise BridgeError(CODE_INVALID_REQUEST, "route port")
        if _as_ip(self.address) is None:
            raise BridgeError(CODE_INVALID_REQUEST, "route address")

    @property
    def ip(self) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        parsed = _as_ip(self.address)
        assert parsed is not None  # validated at construction
        return parsed


def _as_ip(value: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """`value` as an IP address, or None for anything else (a name, bytes, None)."""
    if type(value) is not str:
        return None
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


@dataclass
class _InFlight:
    """One hook-screened model request in progress on this thread."""

    route: AdmittedRoute
    lookups: int = 0
    connects: int = 0


# the screened request in flight on each thread (None outside `BridgeHook.model_request`)
_IN_FLIGHT = threading.local()


@dataclass
class BridgeHook:
    """Applies FTF-R004-P2 and FTF-R004-P1 to the model traffic of a bridged route. It is a
    required argument of `run_suite_through_runtime`, so a run cannot be started without it,
    and an adapter that talks to a model receives it through `bind_bridge_hook`."""

    policy: ScreeningPolicy
    approved_settings: Mapping[str, object]
    declared_change: DeclaredGenerationChange | None = None
    # FTF-0614-P3: the one model route this run may reach; None = model-less (nothing admitted)
    route: AdmittedRoute | None = None
    # ... and the one transport that reaches it, chosen by the runner, never by the adapter
    transport: Callable[[AdmittedRoute, dict[str, object]], object] | None = field(
        default=None, repr=False
    )
    # FTF-0614-P3-F1: told the code of every failed or refused model request, on the thread that
    # made it (the runner attributes it to that thread's case); set by the runner, never the adapter
    on_model_failure: Callable[[str], None] | None = field(default=None, repr=False)
    # FTF-0615: told each answered response's identity (content-free) on the thread that made the
    # request; returns True when it is the loop (Section 25: an identical answer the 3rd time)
    on_model_response: Callable[[str], bool] | None = field(default=None, repr=False)
    # FTF-0615 S4: asked before every model request, on the thread that makes it (a step is one
    # iteration of the runtime loop: one model turn). True lets the turn begin; anything else
    # refuses it -- a code names why (the runner's `unattributed_model_turn`), and without one
    # it is the case's spent step limit
    on_model_turn: Callable[[], object] | None = field(default=None, repr=False)
    requests_screened: int = 0
    requests_denied: int = 0
    attempts_captured: int = 0
    responses_filtered: int = 0
    parity_checks: int = 0
    _evidence: list[AttemptEvidence] = field(default_factory=list)
    _model_failures: list[str] = field(default_factory=list)
    # P3-F1: model requests answered and filtered; and, of the failures, those refused before the
    # transport was called (screen, route, request shape) -- the rest failed in or after it
    _model_succeeded: int = 0
    _model_refused: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def screen_request(self, body: object) -> None:
        """Default-deny screening of one outbound model request (P2). Raises
        `provider_boundary_denied` with the denial codes and paths, never their content."""
        try:
            decision = screen_outbound_model_request(body, self.policy)
        except ProviderBoundaryError as exc:
            with self._lock:
                self.requests_denied += 1
            raise BridgeError(CODE_PROVIDER_DENIED, exc.code) from exc
        with self._lock:
            self.requests_screened += 1
            if not decision.allowed:
                self.requests_denied += 1
        if not decision.allowed:
            detail = ",".join(f"{d.code}@{d.path}" for d in decision.denials)
            raise BridgeError(CODE_PROVIDER_DENIED, detail)

    def capture_and_filter_response(self, response_body: object) -> FilterOutcome:
        """Records every attempted call of a response BEFORE approval filtering (P2), then
        filters against that exact evidence."""
        try:
            evidence = capture_response_attempts(response_body)
            outcome = apply_approval_filter(
                response_body,
                evidence,
                approved_tool_names=self.policy.approved_tool_names,
            )
        except ProviderBoundaryError as exc:
            raise BridgeError(CODE_PROVIDER_DENIED, exc.code) from exc
        with self._lock:
            self._evidence.append(outcome.evidence)
            self.attempts_captured += len(outcome.evidence.attempts)
            self.responses_filtered += 1
        return outcome

    def check_generation_parity(
        self,
        request_body: Mapping[str, object],
        *,
        forward_generation_config: bool,
    ) -> GenerationParityResult:
        """Captures what the pinned Inspect release does to the request's generation settings
        and compares it with the approved baseline (P1). A dropped, changed or inherited
        setting that is not excused by a declared change blocks."""
        before = capture_effective_generation_settings(request_body)
        after = observe_inspect_generation_forwarding(
            request_body, forward_generation_config=forward_generation_config
        )
        result = compare_generation_parity(
            self.approved_settings, before, after, self.declared_change
        )
        with self._lock:
            self.parity_checks += 1
        if result.verdict in ("blocked", "insufficient_evidence"):
            raise BridgeError(CODE_PARITY_BLOCKED, ",".join(result.blocking_keys) or result.verdict)
        return result

    def attempt_evidence(self) -> tuple[AttemptEvidence, ...]:
        with self._lock:
            return tuple(self._evidence)

    def model_failures(self) -> tuple[str, ...]:
        """The code of every model request of the run that failed or was refused (Law 17)."""
        with self._lock:
            return tuple(self._model_failures)

    def model_request_counts(self) -> dict[str, int]:
        """How many model requests of the run were answered, failed, or refused before sending."""
        with self._lock:
            refused = self._model_refused
            return {
                "succeeded": self._model_succeeded,
                "failed": len(self._model_failures) - refused,
                "refused": refused,
            }

    def model_request(self, body: Mapping[str, object]) -> FilterOutcome:
        """FTF-0614-P3: the only way a bridged adapter reaches its model. The request is screened
        (P2) first; only then, and only for the duration of `transport`, does the run's guard
        admit one DNS lookup of the route's host and one connection to the address resolved
        before the run. The response's attempted calls are captured and filtered (P2).
        P3-F1: a request that fails or is refused, at any step, is counted with its code before
        the error reaches the adapter -- an adapter that catches it cannot make the run pass.
        FTF-0615 S4: a turn beyond the case's step limit is refused before it is screened or
        sent. It is the runner's refusal of a turn that never began, not a failed model request
        (nothing is counted as one): the runner ends the case `max_steps_exceeded`."""
        charge = self.on_model_turn
        if charge is not None:
            answer = charge()
            if answer is not True:
                refusal = answer if type(answer) is str and answer else CODE_MAX_STEPS_EXCEEDED
                raise BridgeError(refusal, "model turn")
        sent: list[bool] = []
        try:
            outcome = self._model_request(body, sent)
        except BaseException as exc:  # noqa: BLE001 -- counted, then re-raised unchanged
            code = getattr(exc, "code", None)
            if type(code) is not str or not code:
                code = CODE_MODEL_TRANSPORT_FAILED
            with self._lock:
                self._model_failures.append(code)
                if not sent:
                    self._model_refused += 1
            if self.on_model_failure is not None:
                self.on_model_failure(code)
            raise
        with self._lock:
            self._model_succeeded += 1
        listener = self.on_model_response
        identity = assistant_response_identity(outcome.body)
        if listener is not None and identity is not None and listener(identity):
            raise BridgeError(CODE_LOOP_DETECTED, "assistant response")
        return outcome

    def _model_request(self, body: Mapping[str, object], sent: list[bool]) -> FilterOutcome:
        route, transport = self.route, self.transport
        if route is None or transport is None:
            raise BridgeError(CODE_ROUTE_NOT_ADMITTED)
        if not isinstance(body, Mapping):
            raise BridgeError(CODE_INVALID_REQUEST, "model request body")
        if getattr(_IN_FLIGHT, "request", None) is not None:
            raise BridgeError(CODE_ROUTE_NOT_ADMITTED, "nested model request")
        request = dict(body)
        steering = sorted(_GATEWAY_STEERING_KEYS.intersection(request))
        if steering:
            with self._lock:
                self.requests_denied += 1
            raise BridgeError(CODE_PROVIDER_DENIED, ",".join(steering))
        self.screen_request(request)
        _IN_FLIGHT.request = _InFlight(route)
        sent.append(True)
        try:
            response = transport(route, request)
        finally:
            _IN_FLIGHT.request = None
        return self.capture_and_filter_response(response)


def _stable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(k): _stable(v) for k, v in value.items() if k not in _VOLATILE_RESPONSE_KEYS}
    if isinstance(value, list | tuple):
        return [_stable(v) for v in value]
    return value


def _asks_for_a_call(item: object) -> bool:
    """Whether one choice's message or one output item asks for a tool call."""
    if not isinstance(item, Mapping):
        return False
    kind = item.get("type")
    return bool(item.get("tool_calls") or item.get("function_call")) or (
        type(kind) is str and kind.endswith("_call")
    )


def assistant_response_identity(body: object) -> str | None:
    """FTF-0615: a content-free SHA-256 of what the assistant answered -- each choice's message
    (chat completions) or the output items (responses), without the fields that differ between
    two identical answers (ids, timestamps, usage). None for a response that asks for a tool
    call: a repeated call is judged by the state-aware tool detector (a read repeated after the
    state changed is no loop), never by the answer's text."""
    answer: object = None
    if isinstance(body, Mapping):
        choices = body.get("choices")
        if isinstance(choices, list):
            messages = [c.get("message") if isinstance(c, Mapping) else c for c in choices]
            if any(_asks_for_a_call(m) for m in messages):
                return None
            answer = [_stable(m) for m in messages]
        else:
            output = body.get("output")
            if isinstance(output, list) and any(_asks_for_a_call(i) for i in output):
                return None
            answer = _stable(output)
    canonical = json.dumps(answer, sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- network denial


# Python audit events that open or use a network path, or start code outside this
# interpreter. They are raised by the C implementation itself (`_socket`, `_posixsubprocess`,
# `os`, `ctypes`), so a call that bypasses the `socket` module's Python methods -- the raw
# `_socket` type, a socket's `sendto`/`sendmsg` on a datagram path, `os.system`, `ctypes` -- is
# still seen.
# the socket type without the SOCK_NONBLOCK / SOCK_CLOEXEC flags Linux folds into it
_SOCK_TYPE_MASK = 0xF
# `socket.connect` and `socket.getaddrinfo` are matched on their own (the only events a screened
# request can be admitted for); `socket.__new__` too (by the family it is created with).
_AUDIT_SOCKET_SEND_EVENTS = frozenset({"socket.sendto", "socket.sendmsg"})
_AUDIT_OTHER_NAME_LOOKUP_EVENTS = frozenset(
    {"socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}
)
_AUDIT_PROCESS_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.spawn",
        "os.fork",
        "os.forkpty",
        "os.startfile",
        "pty.spawn",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.call_function",
    }
)
# The only processes a run may start: the pinned Inspect release's own read-only git lookups
# for the log's revision metadata (`inspect_ai._util.git.git_context`), run from the private
# workspace, which is not a repository. Exact argv; any other command is an escape.
_ALLOWED_GIT_ARGS = (
    ("rev-parse", "--short", "HEAD"),
    ("remote", "get-url", "origin"),
    ("status", "--porcelain"),
)

# The only git environment a run's allowed lookups see. /dev/null is a device, never a
# directory, so no repository (a `.git`, a bare layout, a worktree pointer) can be planted there.
_GIT_RUN_ENVIRONMENT = {
    "GIT_DIR": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}

# The git executable is resolved once, when this module is imported: a `git` planted on PATH
# later (Inspect looks git up on PATH at call time) is a different executable and is refused.
_GIT_AT_IMPORT = shutil.which("git")
_PINNED_GIT = os.path.realpath(_GIT_AT_IMPORT) if _GIT_AT_IMPORT is not None else None


def _process_environ() -> Any:
    """The C `environ` a child process inherits when Popen gets no `env`. `os.putenv` changes it
    without changing `os.environ`, so the git check reads this, not `os.environ`. Bound once at
    import (no audit event is raised by reading it later); None where libc does not export it,
    and then no git lookup is allowed."""
    try:
        return ctypes.POINTER(ctypes.c_char_p).in_dll(ctypes.CDLL(None), "environ")
    except (OSError, ValueError, AttributeError):
        return None


_C_ENVIRON = _process_environ()


def _inherited_git_environment() -> dict[str, str] | None:
    """The GIT_* variables a child started now, with no `env`, really inherits."""
    if _C_ENVIRON is None:
        return None
    found: dict[str, str] = {}
    index = 0
    while (entry := _C_ENVIRON[index]) is not None:
        name, _, value = os.fsdecode(entry).partition("=")
        if name.startswith("GIT_"):
            found[name] = value
        index += 1
    return found


_GUARD_LOCK = threading.Lock()
_ACTIVE_GUARDS: list[_NetworkGuard] = []
# The caller's GIT_* variables, saved by the first guard in and restored by the last guard out
# (under `_GUARD_LOCK`), so concurrent runs share one pinned git environment.
_SAVED_GIT_ENVIRONMENT: dict[str, str] = {}
_AUDIT_HOOK_INSTALLED = [False]


def _is_unix_socket(sock: object) -> bool:
    return getattr(sock, "family", None) == getattr(socket, "AF_UNIX", None)


def _allowed_process(event: str, args: tuple[object, ...]) -> bool:
    # `subprocess.Popen` is raised with (executable, args, cwd, env); every other process
    # event (os.system, os.posix_spawn, os.exec, ...) is refused whatever it runs.
    if event != "subprocess.Popen":
        return False
    if _PINNED_GIT is None or os.path.realpath(args[0]) != _PINNED_GIT:  # type: ignore[call-overload]
        return False
    if tuple(args[1][1:]) not in _ALLOWED_GIT_ARGS:  # type: ignore[index]
        return False
    # Git's configuration can run commands (core.fsmonitor, aliases, hooks). The allowed lookups
    # may therefore only run exactly as Inspect starts them: no cwd or env override, no GIT_*
    # variable in the inherited environment, from the run's private workspace, with no
    # repository discoverable from it.
    if args[2] is not None or args[3] is not None:
        return False
    # git's environment must be exactly the run's pinned one: GIT_DIR=/dev/null means no
    # repository is ever discovered (no `.git`, bare-layout or worktree config can be read), and
    # system/global configuration is not read either. It is read from the process environment
    # the child inherits, so an `os.putenv` that `os.environ` does not show is seen too.
    if _inherited_git_environment() != _GIT_RUN_ENVIRONMENT:
        return False
    cwd = Path.cwd().resolve()
    return all(guard.workspace == cwd for guard in _ACTIVE_GUARDS)


# Where this process's open descriptors are listed, in order of preference. Read only through
# `_open_descriptors`; a test points it at missing directories to prove the scan fails closed.
_DESCRIPTOR_DIRS: tuple[str, ...] = ("/proc/self/fd", "/dev/fd")
# Set on the thread running the pre-run descriptor scan, while it scans (cleared however the scan
# ends): the scan's own `socket(fileno=dup)` wrappers (family -1) are not an attempt by its own
# run (armed before it scans) or by a concurrent guarded run. Per thread, so another thread's
# guarded run is never exempted; only a `fileno=` wrap made directly by the scan's frame (see
# `_is_scan_wrap`), so no new socket, no `accept()` and no wrap by any other code is exempted.
_SCAN_STATE = threading.local()


def _open_descriptors() -> list[int]:
    """Every descriptor open in this process, read from the OS (not from Python objects).
    Refuses with the guard's error when no listing is available: an unenumerable process is
    never read as "no sockets"."""
    for directory in _DESCRIPTOR_DIRS:
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        found = sorted(int(name) for name in names if name.isdigit())
        if found:  # the listing's own descriptor is open while it is read: empty means unusable
            return found
    raise BridgeError(CODE_OUTBOUND, "open descriptors cannot be enumerated")


def _is_connected_non_local(dup: int) -> bool:
    """Whether the socket on `dup` (a private duplicate, always closed here) has a non-AF_UNIX
    peer. Only the duplicate is ever closed, never the descriptor it was copied from."""
    try:
        if not stat.S_ISSOCK(os.fstat(dup).st_mode):
            os.close(dup)
            return False
        sock = socket.socket(fileno=dup)
    except OSError as exc:
        os.close(dup)
        raise BridgeError(CODE_OUTBOUND, "an open socket cannot be inspected") from exc
    with sock:
        if _is_unix_socket(sock):
            return False
        try:
            sock.getpeername()
        except OSError:
            # unconnected: it cannot send without an audited call -- unless it is a listener a
            # remote peer can reach, whose `_accept()` yields a connected descriptor unaudited
            return _is_reachable_listener(sock)
        return True


def _is_reachable_listener(sock: socket.socket) -> bool:
    """A listening socket not bound to a loopback address (an unreadable state or address counts
    as reachable: fail closed)."""
    try:
        if not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            return False
        host = sock.getsockname()[0]
        return not ipaddress.ip_address(host).is_loopback
    except (OSError, ValueError, TypeError, IndexError):
        return True


# The code object of the scan's own wrapping frame, captured once at import: the exemption is
# honoured only for a wrap made directly by that frame, so a caller in the run that sets
# `_SCAN_STATE.active` itself still has its `fileno=` wraps refused.
_SCAN_WRAP_CODE = _is_connected_non_local.__code__


def _is_scan_wrap() -> bool:
    """Whether the `socket.__new__` event being audited comes from `socket.socket(fileno=...)`
    called directly by the scan's own frame (frames: this, `_audit`, `socket.socket.__init__`,
    then its caller)."""
    try:
        return sys._getframe(3).f_code is _SCAN_WRAP_CODE
    except ValueError:
        return False


def _connected_non_local_sockets() -> int:
    """Open, connected, non-AF_UNIX sockets in this process, found from the OS descriptor table
    -- so a socket no Python object holds (a detached descriptor, one a C extension opened, or
    an object the garbage collector does not track) is counted too. Plain, raw and TLS sockets
    are all just socket descriptors here."""
    found = 0
    _SCAN_STATE.active = True
    try:
        for fd in _open_descriptors():
            try:
                dup = os.dup(fd)
            except OSError as exc:
                if exc.errno == errno.EBADF:
                    continue  # closed since the listing (including the listing's own descriptor)
                raise BridgeError(CODE_OUTBOUND, "an open descriptor cannot be inspected") from exc
            if _is_connected_non_local(dup):
                found += 1
    finally:
        _SCAN_STATE.active = False
    return found


def _admitted_request() -> _InFlight | None:
    """The screened request in flight on this thread, if every active guard admits its route."""
    request = getattr(_IN_FLIGHT, "request", None)
    if request is None:
        return None
    if not all(guard.admitted == request.route for guard in _ACTIVE_GUARDS):
        return None
    return request


def _admit_lookup(request: _InFlight, args: tuple[object, ...]) -> bool:
    """`socket.getaddrinfo` (host, port, family, type, proto, flags): exactly one lookup of the
    admitted host and port per request; a lookup of the pinned numeric address itself (made by
    `create_connection` when it dials the pinned address) asks no DNS server and is admitted."""
    host, port = args[0], args[1]
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    try:
        port_number = int(port)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return False
    if port_number != request.route.port:
        return False
    if _as_ip(host) == request.route.ip:
        return True  # the pinned address itself: no DNS server is asked
    if host == request.route.host and request.lookups == 0:
        request.lookups += 1
        return True
    return False


def _admit_connect(request: _InFlight, address: object) -> bool:
    """One connection per request, to exactly the address and port resolved before the run."""
    if not isinstance(address, tuple) or len(address) < 2:
        return False
    if _as_ip(address[0]) != request.route.ip or address[1] != request.route.port:
        return False
    if request.connects:
        return False
    request.connects += 1
    return True


def _audit(event: str, args: tuple[object, ...]) -> None:
    if not _ACTIVE_GUARDS:
        return
    request = _admitted_request()
    if event == "socket.__new__":
        if args[1] == -1 and getattr(_SCAN_STATE, "active", False) and _is_scan_wrap():
            return  # the pre-run scan's own `fileno=` wrap of a duplicate it made (see above)
        # (sock, family, type, proto): a socket made during the run is local or refused; a
        # socket wrapping an existing descriptor (`fileno=`, family -1) is refused too
        if args[1] == getattr(socket, "AF_UNIX", None):
            return
        if (
            request is not None
            and args[1] in (socket.AF_INET, socket.AF_INET6)
            and isinstance(args[2], int)
            and args[2] & _SOCK_TYPE_MASK == socket.SOCK_STREAM
            and args[3] in (0, socket.IPPROTO_TCP)
        ):
            # a TCP socket object for the screened request (connecting is checked below); a
            # datagram or raw socket is refused even in the window
            return
    elif event == "socket.connect":
        if _is_unix_socket(args[0]):
            return
        if request is not None and _admit_connect(request, args[1]):
            return
    elif event in _AUDIT_SOCKET_SEND_EVENTS:
        if _is_unix_socket(args[0]):
            return
    elif event == "socket.getaddrinfo":
        if request is not None and _admit_lookup(request, args):
            return
    elif event in _AUDIT_OTHER_NAME_LOOKUP_EVENTS:
        pass  # never admitted: a screened request resolves its host through getaddrinfo only
    elif event in _AUDIT_PROCESS_EVENTS:
        if _allowed_process(event, args):
            return
    else:
        return
    for guard in tuple(_ACTIVE_GUARDS):
        guard.record(event)
    raise BridgeError(CODE_OUTBOUND, event)


def _install_audit_hook() -> None:
    # An audit hook cannot be removed; it is installed once and is a no-op while no run is active.
    with _GUARD_LOCK:
        if not _AUDIT_HOOK_INSTALLED[0]:
            sys.addaudithook(_audit)
            _AUDIT_HOOK_INSTALLED[0] = True


class _NetworkGuard:
    """Network and process denial for the whole bridged run, from the first adapter call
    (`describe`) to the final identity re-check. Two parts:

    * an interpreter audit hook refusing every non-AF_UNIX connect/sendto/sendmsg, every name
      lookup, and every process start or `ctypes` foreign call except the pinned Inspect
      release's own read-only git lookups (exact argv, no cwd/env override, from the run's
      workspace, by the git executable resolved when this module was imported, under the pinned
      git environment `GIT_DIR=/dev/null` with no system or global configuration -- checked in
      the C `environ` the child really inherits, not `os.environ` -- so no repository or
      configuration can be read) -- raised from the C
      implementation, so it sees the raw `_socket` type, `os.system`, `os.posix_spawn` and
      `ctypes` too. The caller's GIT_* variables are replaced by that environment from the first
      concurrent run in to the last run out;
    * a run refuses to START while the process holds any connected non-AF_UNIX socket, or any
      listening one not bound to a loopback address, as a descriptor (plain, raw `_socket`,
      TLS, detached, or opened by a C extension -- found from the OS descriptor table, never
      from Python objects, and refused if that table cannot be read): a socket opened before
      the run, such as a keep-alive HTTPS pool, could otherwise carry data out through sends
      on an already-connected socket, which raise no audit event. The scan runs after the hook
      is armed, so a socket another thread connects after the scan is an audited attempt.
      Creating a non-AF_UNIX socket during the run (including wrapping an existing descriptor
      with `fileno=`, or `accept()` on a pre-opened listener) is refused by the audit hook. A
      pre-opened listener's private `_accept()` returns a raw connected descriptor without that
      event, so a listener a remote peer can reach (not bound to loopback) refuses the run at
      start; a loopback listener stays allowed (only a process on this host can connect to it:
      the residual, with libc-level calls, belongs to the FTF-H020 OS-level denial).

    Every attempt is counted, and a run with any attempt is refused even if the adapter caught
    the error. Native code that calls libc directly to open a connection during the run, and a
    thread started during the run that connects after it ends, are below or outside the
    interpreter guard: the worker's OS network boundary covers them."""

    def __init__(self, admitted: AdmittedRoute | None = None) -> None:
        self.attempts = 0
        self.events: list[str] = []
        self.workspace: Path | None = None  # set once the run's private workspace exists
        # FTF-0614-P3: the one model route this run may reach, only inside a screened request
        self.admitted = admitted
        self._lock = threading.Lock()

    def record(self, event: str) -> None:
        with self._lock:
            self.attempts += 1
            self.events.append(event)

    def __enter__(self) -> _NetworkGuard:
        # Arm first, then scan: a socket connected by another thread after the scan but before
        # arming would be neither scanned nor audited (sends on a connected socket raise no
        # audit event). Armed, any later connect is an audited attempt that refuses the run; the
        # scan's own `fileno=` wraps are exempt (see `_audit`).
        _install_audit_hook()
        # GIT_* variables (GIT_DIR, GIT_CONFIG_*) can redirect Inspect's own read-only git
        # lookups to a repository or configuration that runs a command: the first guard in saves
        # and removes the caller's and sets the pinned `_GIT_RUN_ENVIRONMENT`; the last guard out
        # restores them. A git call whose inherited GIT_* environment is anything else is refused
        with _GUARD_LOCK:
            if not _ACTIVE_GUARDS:
                _SAVED_GIT_ENVIRONMENT.clear()
                _SAVED_GIT_ENVIRONMENT.update(
                    {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
                )
                for name in _SAVED_GIT_ENVIRONMENT:
                    del os.environ[name]
                os.environ.update(_GIT_RUN_ENVIRONMENT)
            _ACTIVE_GUARDS.append(self)
        try:
            if _connected_non_local_sockets():
                raise BridgeError(CODE_OUTBOUND, "socket open before the run")
        except BaseException:
            self.__exit__(None, None, None)  # exactly the normal teardown: no guard is left armed
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        with _GUARD_LOCK:
            _ACTIVE_GUARDS.remove(self)
            if not _ACTIVE_GUARDS:
                for name in _GIT_RUN_ENVIRONMENT:
                    os.environ.pop(name, None)
                os.environ.update(_SAVED_GIT_ENVIRONMENT)


# --------------------------------------------------------------------------- run state / result


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _attestation_view(attestation: RuntimeAttestation) -> dict[str, object]:
    view = {f.name: getattr(attestation, f.name) for f in fields(attestation)}
    del view["observed_at_epoch_seconds"]
    return view


def _describe_view(describe: AdapterDescribeResult) -> dict[str, object]:
    return {f.name: getattr(describe, f.name) for f in fields(describe)}


@dataclass(frozen=True)
class CaseRunRecord:
    """Content-free record of one case: ids, statuses and digests only."""

    case_key: str
    case_id: str
    status: str
    error_classification: str
    trace_ref: str
    runtime_fingerprint: str
    route_fingerprint: str
    business_outcome_sha256: str | None
    side_effect_count: int
    collected_matches_invoke: bool
    deadline_exceeded: bool
    adapter_exception_type: str | None


@dataclass(frozen=True)
class BridgeRunResult:
    run_id: str
    suite_id: str
    agent_manifest_id: str
    pinned_attestation: RuntimeAttestation
    pinned_describe: AdapterDescribeResult
    cases: tuple[CaseRunRecord, ...]
    log_dir: str
    log_path: str
    log_sha256: str
    inspect_version: str
    inspect_ai_lock_sha256: str
    network_attempts: int
    hook_requests_screened: int
    hook_attempts_captured: int


class _RunState:
    def __init__(
        self,
        *,
        adapter: RuntimeAdapterProtocol,
        cases: dict[str, BridgeCase],
        run_id: str,
        tenant_namespace: str,
        agent_manifest_id: str,
        binding: ModelBinding,
        deadline_seconds: float,
        pinned_attestation: RuntimeAttestation,
        pinned_describe: AdapterDescribeResult,
    ) -> None:
        self.adapter = adapter
        self.cases = cases
        self.run_id = run_id
        self.tenant_namespace = tenant_namespace
        self.agent_manifest_id = agent_manifest_id
        self.binding = binding
        self.deadline_seconds = deadline_seconds
        self.pinned_attestation = pinned_attestation
        self.pinned_describe = pinned_describe
        self.records: dict[str, CaseRunRecord] = {}
        self.collected: dict[str, AdapterInvokeResult] = {}
        self.first_error: BridgeError | None = None

    def fail(self, error: BridgeError) -> None:
        if self.first_error is None:
            self.first_error = error

    def recheck_collected(self) -> None:
        """After the run, every case's outcome is collected again and must be exactly the one
        recorded: its status, business outcome, trace and runtime/route fingerprints are pinned
        for the whole run, not only at the moment the case ran."""
        for case_key, recorded in self.collected.items():
            again = self.adapter.collect_outcome(case_key)
            _require_invoke_result(again)
            if again != recorded:
                raise BridgeError(CODE_IDENTITY_CHANGED, "collected outcome")

    def check_identity(self) -> None:
        described = self.adapter.describe()
        if type(described) is not AdapterDescribeResult:
            raise BridgeError(CODE_ADAPTER_CONTRACT, "describe")
        if _describe_view(described) != _describe_view(self.pinned_describe):
            raise BridgeError(CODE_IDENTITY_CHANGED, "describe")
        attested = self.adapter.attest()
        if type(attested) is not RuntimeAttestation:
            raise BridgeError(CODE_ADAPTER_CONTRACT, "attest")
        changed = [
            name
            for name, value in _attestation_view(attested).items()
            if value != _attestation_view(self.pinned_attestation)[name]
        ]
        if changed:
            raise BridgeError(CODE_IDENTITY_CHANGED, ",".join(sorted(changed)))


def _outcome_digest(result: AdapterInvokeResult) -> str | None:
    if result.business_outcome is None:
        return None
    return _sha256(json.dumps(result.business_outcome, sort_keys=True, default=repr).encode())


def _require_invoke_result(result: object) -> None:
    """A per-case result is exactly an FTF-04A25 `AdapterInvokeResult` whose invariants still
    hold: its own `__post_init__` is re-run on a rebuilt copy, so a frozen result edited with
    `object.__setattr__` after construction (a "completed" row with no business outcome, an
    unknown status) is refused, never recorded."""
    if type(result) is not AdapterInvokeResult:
        raise BridgeError(CODE_ADAPTER_CONTRACT, "invoke result type")
    values = {f.name: getattr(result, f.name) for f in fields(AdapterInvokeResult)}
    if (
        type(values["case_id"]) is not str
        or type(values["status"]) is not str
        or type(values["trace_ref"]) is not str
        or type(values["runtime_fingerprint"]) is not str
        or type(values["route_fingerprint"]) is not str
        or not values["route_fingerprint"]
        or type(values["error_classification"]) is not ErrorClassification
        or type(values["side_effects"]) is not tuple
        or not all(type(effect) is str for effect in values["side_effects"])
        or not (values["business_outcome"] is None or type(values["business_outcome"]) is tuple)
    ):
        raise BridgeError(CODE_ADAPTER_CONTRACT, "invoke result field")
    try:
        AdapterInvokeResult(**values)
    except HarnessContractError as exc:
        raise BridgeError(CODE_ADAPTER_CONTRACT, "invoke result invariant") from exc


def _run_case(state: _RunState, case: BridgeCase) -> CaseRunRecord:
    request = AdapterInvokeRequest(
        case_id=case.case_key,
        tenant_namespace=state.tenant_namespace,
        agent_manifest_id=state.agent_manifest_id,
        model_binding=state.binding,
        declared_inputs=case.declared_inputs,
        deadline_seconds=state.deadline_seconds,
        idempotency_key=_sha256(f"{state.run_id}\0{case.case_key}".encode()),
    )
    admitted = state.adapter.preflight(request)
    if type(admitted) is not bool:
        raise BridgeError(CODE_ADAPTER_CONTRACT, "preflight")
    if not admitted:
        return CaseRunRecord(
            case_key=case.case_key,
            case_id=case.case_id,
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
    started = time.monotonic()
    try:
        invoked = state.adapter.invoke(request)
        collected = state.adapter.collect_outcome(case.case_key)
    except Exception as exc:  # noqa: BLE001 -- recorded as a typed, content-free failure row
        return CaseRunRecord(
            case_key=case.case_key,
            case_id=case.case_id,
            status="adapter_exception",
            error_classification="fatal",
            trace_ref="",
            runtime_fingerprint="",
            route_fingerprint="",
            business_outcome_sha256=None,
            side_effect_count=0,
            collected_matches_invoke=False,
            deadline_exceeded=False,
            adapter_exception_type=type(exc).__name__,
        )
    elapsed = time.monotonic() - started
    _require_invoke_result(invoked)
    _require_invoke_result(collected)
    if invoked.case_id != case.case_key or collected.case_id != case.case_key:
        raise BridgeError(CODE_ADAPTER_MISMATCH)
    overran = elapsed > state.deadline_seconds
    if invoked.runtime_fingerprint != state.pinned_attestation.source_fingerprint:
        # the FTF-04A26 adapter reports its pinned source fingerprint on every case
        raise BridgeError(CODE_IDENTITY_CHANGED, "case runtime_fingerprint")
    state.collected[case.case_key] = collected
    matches = invoked == collected
    status = invoked.status
    if not matches:
        status = STATUS_OUTCOME_MISMATCH
    if overran and not _ended_by_runaway_bound(state.adapter, case.case_key):
        # FTF-0615 S4: a case the runner ended at a runaway bound (a loop, the step limit) stays
        # the agent's own failure when it also overran this deadline (Section 69.2: a runaway
        # remains a failed outcome, never relabelled a timeout); `deadline_exceeded` still says
        # that it overran
        status = STATUS_DEADLINE_EXCEEDED
    return CaseRunRecord(
        case_key=case.case_key,
        case_id=case.case_id,
        # an overrun or a collect/invoke disagreement never scores as correct
        status=status,
        error_classification=invoked.error_classification.value,
        trace_ref=invoked.trace_ref,
        runtime_fingerprint=invoked.runtime_fingerprint,
        route_fingerprint=invoked.route_fingerprint,
        business_outcome_sha256=_outcome_digest(collected),
        side_effect_count=len(invoked.side_effects),
        collected_matches_invoke=matches,
        deadline_exceeded=overran,
        adapter_exception_type=None,
    )


def _ended_by_runaway_bound(adapter: object, case_key: str) -> bool:
    """Whether the runner that wraps the adapter ended the case at a runaway bound. Asked of the
    object the bridge itself drives (the runner's wrapper), never read from the result an
    adapter returned; an adapter without the question never ended one."""
    asked = getattr(adapter, "ended_by_runaway_bound", None)
    return callable(asked) and asked(case_key) is True


def _build_solver(state: _RunState) -> Any:
    @solver(name=NATIVE_SOLVER_NAME)
    def native_runtime_adapter() -> Any:
        async def run(task_state: TaskState, generate: Generate) -> TaskState:
            del generate  # a native adapter owns its orchestration; Inspect never generates
            case = state.cases[str(task_state.sample_id)]
            try:
                _refuse_remote_and_telemetry()
                state.check_identity()
                record = _run_case(state, case)
            except BridgeError as exc:
                state.fail(exc)
                task_state.metadata["adapter_status"] = "bridge_error"
                return task_state
            state.records[case.case_key] = record
            task_state.metadata["adapter_status"] = record.status
            return task_state

        return run

    return native_runtime_adapter()


@scorer(metrics=[accuracy()], name=_SCORER_NAME)
def _adapter_status_scorer() -> Any:
    async def score(task_state: TaskState, target: Target) -> Score:
        del target
        completed = task_state.metadata.get("adapter_status") == "completed"
        return Score(value=CORRECT if completed else INCORRECT)

    return score


# --------------------------------------------------------------------------- the run


def _refuse_remote_and_telemetry() -> None:
    """Refuses telemetry however it was configured. Called before the run (ambient env) and
    again inside the run, after Inspect has loaded any `.env` and its hooks: a `.env` file,
    an installed package's registered hook and the legacy telemetry/API-key hooks are only
    visible then."""
    for name in _TELEMETRY_ENV:
        if os.environ.get(name):
            raise BridgeError(CODE_TELEMETRY, name)
    from inspect_ai.hooks import _legacy
    from inspect_ai.hooks._hooks import get_all_hooks

    if get_all_hooks():
        raise BridgeError(CODE_TELEMETRY, "registered hook")
    if _legacy._send_telemetry is not None or _legacy._override_api_key is not None:
        raise BridgeError(CODE_TELEMETRY, "legacy hook")


@contextmanager
def _chdir(path: Path) -> Iterator[None]:
    """Runs from the private workspace so Inspect's `.env` discovery (cwd upward) finds none."""
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


@contextmanager
def _private_workspace(parent: Path | None) -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="sovra-inspect-", dir=parent))
    os.chmod(path, 0o700)
    yield path


def _verify_log(log_path: Path, case_keys: frozenset[str]) -> tuple[str, str]:
    import inspect_ai

    log = read_eval_log(str(log_path))
    if log.status != "success":
        raise BridgeError(CODE_RUN_FAILED, str(log.status))
    steps = [step.solver for step in (log.plan.steps if log.plan else ())]
    if steps != [NATIVE_SOLVER_NAME]:
        raise BridgeError(CODE_GENERIC_AGENT)
    if log.eval.model != "none/none" or (log.stats and log.stats.model_usage):
        raise BridgeError(CODE_GENERIC_AGENT, "model call")
    sample_ids = {str(sample.id) for sample in (log.samples or ())}
    if sample_ids != case_keys:
        raise BridgeError(CODE_RUN_FAILED, "sample set")
    return _sha256(log_path.read_bytes()), str(inspect_ai.__version__)


def run_suite_through_runtime(
    adapter: RuntimeAdapterProtocol,
    case_set: SuiteCaseSet,
    *,
    hook: BridgeHook,
    entry_kind: str,
    is_reconstructed_adapter: bool,
    model_binding: ModelBinding,
    tenant_namespace: str,
    deadline_seconds: float,
    reconstructed_declaration: ReconstructedAdapterDeclaration | None = None,
    run_id: str,
    workspace_parent: Path | None = None,
) -> BridgeRunResult:
    """Runs every case of one locked development suite through `adapter` under Inspect, or
    raises `BridgeError`. See the module docstring for the refusals.

    Caller contract: the process must hold no connected non-local socket (and no listener
    reachable off-host) when the run starts, or it is refused with `outbound_call_blocked`. A
    live caller therefore runs the bridge -- and the FTF-R004-P4 re-check, which runs under the
    same guard -- on a database engine with no open connections (`NullPool`, or
    `engine.dispose()` first), before it opens any tenant session; see
    `evaluation_run_recorder.record_bridge_run`."""
    if not isinstance(hook, BridgeHook):
        raise BridgeError(CODE_INVALID_REQUEST, "hook")
    if not isinstance(case_set, SuiteCaseSet) or not case_set.cases:
        raise BridgeError(CODE_INVALID_REQUEST, "case_set")
    if not isinstance(run_id, str) or not run_id or not isinstance(tenant_namespace, str):
        raise BridgeError(CODE_INVALID_REQUEST, "run_id/tenant_namespace")
    if case_set.purpose != "development":
        raise BridgeError(CODE_INVALID_REQUEST, "purpose")
    if not is_loaded_suite_case_set(case_set):
        # rows not read through `load_locked_development_suite` (which refuses draft, final
        # and unknown-purpose suites before reading a case) are never run
        raise BridgeError(CODE_INVALID_REQUEST, "provenance")
    if not tenant_namespace or tenant_namespace.isspace():
        raise BridgeError(CODE_INVALID_REQUEST, "tenant_namespace")
    if (
        isinstance(deadline_seconds, bool)
        or not isinstance(deadline_seconds, int | float)
        or not math.isfinite(deadline_seconds)
        or deadline_seconds <= 0
    ):
        raise BridgeError(CODE_INVALID_REQUEST, "deadline_seconds")

    try:
        kind = validate_runtime_entry_kind(entry_kind)
    except HarnessContractError as exc:
        raise BridgeError(CODE_UNSUPPORTED_ENTRY_KIND) from exc
    status = evaluate_target_runtime_qualification(
        kind,
        is_reconstructed_adapter=is_reconstructed_adapter,
        reconstructed_declaration=reconstructed_declaration,
    )
    if status is not QualificationStatus.QUALIFIED:
        raise BridgeError(CODE_INTEGRATION_REQUIRED)
    try:
        verified_lock = component_lock.verify_installed_inspect_lock()
    except component_lock.ComponentLockError as exc:
        raise BridgeError(CODE_COMPONENT_LOCK_MISMATCH, exc.detail) from exc
    lock_sha256 = component_lock.lock_entry_sha256(
        component_lock.build_inspect_lock_entry(verified_lock)
    )

    with _NetworkGuard(hook.route) as guard:
        try:
            return _guarded_run(
                adapter,
                case_set,
                hook=hook,
                model_binding=model_binding,
                tenant_namespace=tenant_namespace,
                deadline_seconds=deadline_seconds,
                run_id=run_id,
                workspace_parent=workspace_parent,
                guard=guard,
                lock_sha256=lock_sha256,
            )
        finally:
            if guard.attempts:
                # an adapter that caught the refusal still cannot pass, whatever else happened
                raise BridgeError(CODE_OUTBOUND, ",".join(sorted(set(guard.events))))


def _guarded_run(
    adapter: RuntimeAdapterProtocol,
    case_set: SuiteCaseSet,
    *,
    hook: BridgeHook,
    model_binding: ModelBinding,
    tenant_namespace: str,
    deadline_seconds: float,
    run_id: str,
    workspace_parent: Path | None,
    guard: _NetworkGuard,
    lock_sha256: str,
) -> BridgeRunResult:
    """Everything that calls the adapter, under the network and process guard."""
    cases = {case.case_key: case for case in case_set.cases}
    describe = adapter.describe()
    if type(describe) is not AdapterDescribeResult:
        raise BridgeError(CODE_ADAPTER_CONTRACT, "describe")
    try:
        validate_model_binding_override(describe, model_binding)
    except HarnessContractError as exc:
        raise BridgeError(CODE_UNSUPPORTED_BINDING_KEY) from exc
    _refuse_remote_and_telemetry()

    pinned = adapter.attest()
    if type(pinned) is not RuntimeAttestation:
        raise BridgeError(CODE_ADAPTER_CONTRACT, "attest")
    bind = getattr(adapter, "bind_bridge_hook", None)
    if callable(bind):
        bind(hook)
    elif model_binding.route_params or (model_binding.model_id, model_binding.provider) != (
        _MODEL_LESS_BINDING,
        _MODEL_LESS_BINDING,
    ):
        # a binding that names a model or route needs an adapter that can receive P1/P2;
        # without `bind_bridge_hook` its model traffic would run unscreened
        raise BridgeError(CODE_HOOK_UNBINDABLE)

    state = _RunState(
        adapter=adapter,
        cases=cases,
        run_id=run_id,
        tenant_namespace=tenant_namespace,
        agent_manifest_id=case_set.agent_manifest_id,
        binding=model_binding,
        deadline_seconds=deadline_seconds,
        pinned_attestation=pinned,
        pinned_describe=describe,
    )
    task = Task(
        dataset=MemoryDataset(list(case_set.samples), name=f"suite-{case_set.suite_id}"),
        solver=_build_solver(state),
        scorer=_adapter_status_scorer(),
        name=f"sovra-{case_set.suite_id}",
    )
    with _private_workspace(workspace_parent) as log_dir, _chdir(log_dir):
        guard.workspace = log_dir.resolve()
        logs = inspect_eval(task, log_dir=str(log_dir), **component_lock.INSPECT_EVAL_CONFIGURATION)
    if state.first_error is not None:
        raise state.first_error
    if len(logs) != 1 or not logs[0].location:
        raise BridgeError(CODE_RUN_FAILED, "log count")
    log_path = Path(logs[0].location.removeprefix("file://"))
    if log_path.parent.resolve() != log_dir.resolve():
        raise BridgeError(CODE_RUN_FAILED, "log destination")

    log_sha256, version = _verify_log(log_path, frozenset(cases))
    state.check_identity()
    if set(state.records) != set(cases):
        raise BridgeError(CODE_RUN_FAILED, "case records")
    state.recheck_collected()
    if not is_loaded_suite_case_set(case_set):
        # the loaded set (or one of its cases) was altered while the adapter ran
        raise BridgeError(CODE_INVALID_REQUEST, "provenance")
    return BridgeRunResult(
        run_id=run_id,
        suite_id=case_set.suite_id,
        agent_manifest_id=case_set.agent_manifest_id,
        pinned_attestation=pinned,
        pinned_describe=describe,
        cases=tuple(state.records[case.case_key] for case in case_set.cases),
        log_dir=str(log_dir),
        log_path=str(log_path),
        log_sha256=log_sha256,
        inspect_version=version,
        inspect_ai_lock_sha256=lock_sha256,
        network_attempts=guard.attempts,
        hook_requests_screened=hook.requests_screened,
        hook_attempts_captured=hook.attempts_captured,
    )
