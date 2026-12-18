"""vLLM serving controller on the local NVIDIA provider (FTF-1003-P2; FINE_TUNING_FACTORY_RELEASE_1
.md Sections 6.22, 34-36, 65.1, 77.3-77.6).

Refined from the packet path `services/serving-controller/vllm/vllm_serving_controller.py` (see the
P1 compiler). The Factory owns this controller around the pinned vLLM engine; the engine runs as a
separate process from its own environment (workers/deploy/vllm_engine) and this module never
imports it.

`ServingController.start` runs ONE deployment in the foreground (the operator runs
`python -m workers.deploy serving start` under their process manager), in this order, and every
step before the launch refuses with a typed result and starts no process:

  1. approval: the record store's gate (an approved, content-verified, weight-backed version of
     this organization and project; `app.serving.serving_deployment_store.approve_for_serving`);
  2. compile: the P1 compiler re-resolves the artifact under a declared approved root and
     re-computes its digest against the version's registry digest (`artifact_digest_mismatch`);
  3. the pinned release's own parser on the compiled inputs and the installed engine's identity
     (`validate_with_pinned_vllm`; no engine environment is `blocked`);
  4. the endpoint key from its secret reference (`secret_unavailable`, blocked);
  5. a GPU lease from the local provider (`LocalNvidiaProvider.provision`): no GPU, no qualified
     device or a busy device is the provider's typed BLOCKED / REFUSED answer;
  6. the record in state `starting` (`provider_ref` = the lease);
  7. the engine process: `<engine python> -I -m vllm.entrypoints.cli.main serve <compiled argv>`,
     from an EMPTY environment plus the compiled allow-list and the launch variables only
     (`LAUNCH_VARIABLES`: the key, the leased device, private HOME/TMP/cache directories, a fixed
     PATH). Nothing is inherited from the controller's environment.

Then it supervises. State comes from the real process and a real probe, never a timer:
`starting` -> `ready` only when the engine's own `/health` answers 200, an unauthenticated
`/v1/models` is refused 401, the authenticated `/v1/models` lists exactly the served name and a
bounded, uncached chat completion (unique nonce, prefix caching disabled, one token) answers 200
with a choice. A running engine that stops answering is `unknown`, never `failed` or `ready`; an
exited engine is `failed` (`engine_exited`); an engine that serves WITHOUT authentication is
stopped and `failed` (`authentication_not_enforced`); no readiness within the startup bound is
`failed` (`startup_timeout`). Every failure terminates the engine, verifies its exit and releases
the lease before the record goes `terminated`. SIGTERM/SIGINT is a stop: terminate the process
group (TERM, bounded grace, KILL), verify that NO member of the group still runs (the engine's
own children included: `group_members`), release the lease, `terminated`. An exit that
cannot be verified is `failed` (`termination_unverified`) and the lease is KEPT: the device may
still be in use.

The controller's own `/health/live` and `/health/ready` (Section 36) are served on the declared
bind address and health port while it supervises: live = the engine process is running, ready = the
latest full probe succeeded and no more than one full probe round has passed since
(`readiness_window_s`: the probe interval plus the probe's own bound, 5 x 10 s): a slow but healthy
probe never lapses readiness, a failing probe ends it at once, a hung one within that bound.
Content-free JSON bodies.

`status` is read-only: the record plus what the controller's health endpoint answers now; a live
record whose controller does not answer is reported `unknown` (`controller_unreachable`), never
its last recorded state. `stop` signals the controller recorded in the run file (pid and process
start time must match, so a reused pid is never signalled); if the controller is gone it stops the
recorded engine group itself, verifies, releases the lease and closes the record; with no run file
the engine's state cannot be known and the answer is `engine_state_unknown` (blocked), lease kept.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, Protocol, cast

from packages.security.content_free_telemetry import TelemetryEvent, emit_event

from workers.deploy.adapters.vllm_adapter.serving_config_compiler import (
    ENGINE_PYTHON,
    VLLM_PINNED_VERSION,
    ApprovedAdapterRef,
    CompiledServingInputs,
    ServingDeclaration,
    VerifiedArtifactRef,
    VllmServingConfigError,
    check_vllm_arguments,
    compile_serving_inputs,
    validate_with_pinned_vllm,
)

# ENGINE_HOST: the one loopback literal the engine is launched on and the front connects to
from workers.deploy.adapters.vllm_adapter.serving_front import (
    ENGINE_HOST,
    FrontLimits,
    ServingFront,
)
from workers.training.local_nvidia_provider import (
    ComputeLease,
    ComputeRequest,
    ComputeStatus,
    LeaseRefused,
    ProviderBlocked,
    TerminationResult,
)
from workers.training.process_identity import (
    TrainerIdentity,
    current_boot_id,
    current_host_id,
)

__all__ = [
    "ENGINE_MODULE",
    "LAUNCH_VARIABLES",
    "ApprovedAdapter",
    "ApprovedVersion",
    "DeploymentRow",
    "EngineProbe",
    "HttpEngineProbe",
    "ProbeResult",
    "ADAPTER_VERSIONS_KEY",
    "ServingController",
    "ServingHealth",
    "ServingOutcome",
    "ServingSettings",
    "ServingStatus",
    "engine_environment",
    "readiness_probe",
    "startup_failure_code",
    "resolve_adapter_versions",
]

PROVIDER: Final = "local_nvidia"
ENGINE_MODULE: Final = ("-I", "-m", "vllm.entrypoints.cli.main", "serve")
# The only variables the launcher adds to the compiled allow-list (P1 `ENGINE_ENVIRONMENT`).
LAUNCH_VARIABLES: Final = frozenset(
    {"VLLM_API_KEY", "CUDA_VISIBLE_DEVICES", "HOME", "TMPDIR", "XDG_CACHE_HOME", "PATH"}
)
FIXED_PATH: Final = "/usr/bin:/bin"
_KEY: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_CONTROLLER_KEYS: Final = frozenset(
    {"organization_id", "project_id", "model_version_id", "deployment_id", "host", "port"}
)
# FTF-1004: the one serving key the controller itself reads -- the approved adapter version id of
# each requested adapter route name. It never reaches the compiler or the engine.
ADAPTER_VERSIONS_KEY: Final = "adapter_versions"
_MAX_ADAPTERS: Final = 8
_PROBE_TIMEOUT_S: Final = 10.0
_HEALTH_POLL_S: Final = 0.05


def readiness_window_s(probe_interval_s: float) -> float:
    """How long one successful probe keeps the controller ready: a full probe round -- the wait
    between probes plus the probe's own bound: every request of the default probe (FTF-1005's
    `serving_health_checks.PROBE_STEPS`, counted from there, never restated here), each at most
    `_PROBE_TIMEOUT_S`. A healthy engine whose probe is slower than the interval therefore stays
    ready; a probe that fails ends readiness at once, and one that hangs ends it within this bound
    (interval + 5 x 10 s; 55 s at the default 5 s interval)."""
    # imported here: serving_health_checks imports this module
    from workers.deploy.adapters.vllm_adapter.serving_health_checks import PROBE_STEPS

    return probe_interval_s + len(PROBE_STEPS) * _PROBE_TIMEOUT_S


_MAX_PROBE_BODY: Final = 1 << 20
_RUN_FILE_MODE: Final = 0o600


# -- ports ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovedVersion:
    organization_id: str
    project_id: str
    model_version_id: str
    weights_digest: str
    source_uri: str
    # FTF-1006-P2: the tool-call parser recorded on the version (None: no tool calls served)
    tool_call_parser: str | None = None


@dataclass(frozen=True)
class ApprovedAdapter:
    """An approved adapter version (FTF-1004) and the recorded digest of the base it was imported
    against."""

    organization_id: str
    project_id: str
    model_version_id: str
    weights_digest: str
    source_uri: str
    base_weights_digest: str


@dataclass(frozen=True)
class DeploymentRow:
    id: str
    project_id: str
    model_version_id: str
    deployment_key: str
    serving_provider: str
    serving_config_sha256: str
    weights_digest: str
    vllm_version: str
    endpoint: str
    health_endpoint: str
    provider_ref: str
    state: str
    failure_code: str | None
    # FTF-1006-P3a: the per-deployment engine key's REFERENCE (None for BYOC and older rows);
    # never part of any answer document
    engine_key_ref: str | None = None


class ServingStore(Protocol):
    def approve(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> ApprovedVersion: ...

    def approve_adapter(
        self, project_id: uuid.UUID, adapter_version_id: uuid.UUID
    ) -> ApprovedAdapter: ...

    def create(self, **fields: object) -> DeploymentRow: ...

    def get(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> DeploymentRow: ...

    def transition(
        self,
        project_id: uuid.UUID,
        deployment_id: uuid.UUID,
        *,
        observed: str,
        state: str,
        failure_code: str | None = None,
    ) -> DeploymentRow: ...


class SecretSource(Protocol):
    def resolve(self, reference: str) -> str: ...

    # FTF-1006-P3a: mint a fresh engine key for ONE deployment, store it under the host
    # reference's path (`.../deployments/<deployment id>`) and return (its reference, the key).
    # The key is never stored by the Factory anywhere else.
    def deployment_key(self, reference: str, deployment_id: str) -> tuple[str, str]: ...

    # remove a stored per-deployment key (every version of it)
    def delete(self, reference: str) -> None: ...


class LeaseProvider(Protocol):
    def provision_now(
        self, request: ComputeRequest
    ) -> ComputeLease | ProviderBlocked | LeaseRefused: ...

    def terminate_now(
        self,
        lease_id: str,
        *,
        holder_ref: str,
        fencing_epoch: int,
        started: Sequence[TrainerIdentity] | None = None,
    ) -> object: ...

    def get_status_now(self, lease_id: str) -> object: ...


@dataclass(frozen=True)
class ProbeResult:
    ready: bool
    code: str
    unsafe: bool = False  # the engine answers without authentication: stop it


class EngineProbe(Protocol):
    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> ProbeResult: ...


def startup_failure_code(probe: EngineProbe) -> str:
    """FTF-1006-P2b-A2: why a deployment that never got ready ended. The tool-call round trip's
    own latest code when that probe (`ToolCallReadinessProbe.last_code`, from its closed
    `READINESS_CODES`) refused one; `startup_timeout` otherwise."""
    # imported here: that module imports this one
    from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
        READINESS_CODES,
    )

    code = getattr(probe, "last_code", None)
    if type(code) is not str:
        return "startup_timeout"
    # the closed set's own member, or none: never the probe's object echoed back (a set
    # difference keeps the left operand's own elements, so this is the member equal to `code`)
    return next(iter(READINESS_CODES - (READINESS_CODES - {code})), "startup_timeout")


def readiness_probe(
    served: str,
    compiled: CompiledServingInputs,
    base_probe: EngineProbe,
    adapter_probe: Callable[[str, Sequence[str]], EngineProbe] | None = None,
) -> EngineProbe:
    """The one readiness probe of a compiled deployment, in every placement: the base probe, or
    with adapters the probe that also needs every adapter route listed and answering as itself
    (FTF-1004); and, when a tool-call parser is compiled in, a tool-call round trip on top
    (FTF-1006-P2)."""
    # imported here: both modules import this one
    from workers.deploy.adapters.vllm_adapter.lora_loading import (
        LoraEngineProbe,
        LoraLoadingPlan,
    )
    from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
        ToolCallReadinessProbe,
    )

    names = tuple(compiled.adapter_digests)
    probe = base_probe
    if names:
        probe = (
            adapter_probe(served, names)
            if adapter_probe is not None
            else LoraEngineProbe(LoraLoadingPlan(served, names))
        )
    if compiled.tool_call_parser is not None:
        probe = ToolCallReadinessProbe(probe, compiled.front_limits["max_output_tokens"])
    return probe


# -- settings ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServingSettings:
    """What the operator declares for this host (environment `SOVRA_SERVING_*`)."""

    bind_host: str
    port: int
    health_port: int
    engine_port: int
    api_key_secret_ref: str
    approved_roots: tuple[Path, ...]
    run_dir: Path
    min_vram_bytes: int
    startup_timeout_s: float = 900.0
    probe_interval_s: float = 5.0
    stop_grace_s: float = 30.0

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> ServingSettings:
        def required(name: str) -> str:
            value = env.get(name, "")
            if not value:
                raise ValueError(f"{name} is not set")
            return value

        roots = tuple(Path(p) for p in required("SOVRA_SERVING_APPROVED_ROOTS").split(os.pathsep))
        if not all(root.is_absolute() for root in roots):
            raise ValueError("SOVRA_SERVING_APPROVED_ROOTS must hold absolute paths")
        run_dir = Path(required("SOVRA_SERVING_RUN_DIR"))
        if not run_dir.is_absolute():
            raise ValueError("SOVRA_SERVING_RUN_DIR must be an absolute path")
        return cls(
            bind_host=required("SOVRA_SERVING_BIND_HOST"),
            port=_port(required("SOVRA_SERVING_PORT")),
            health_port=_port(required("SOVRA_SERVING_HEALTH_PORT")),
            engine_port=_port(required("SOVRA_SERVING_ENGINE_PORT")),
            api_key_secret_ref=required("SOVRA_SERVING_API_KEY_REF"),
            approved_roots=roots,
            run_dir=run_dir,
            min_vram_bytes=int(float(required("SOVRA_SERVING_MIN_VRAM_GB")) * (1 << 30)),
            startup_timeout_s=_bounded(env, "SOVRA_SERVING_STARTUP_TIMEOUT_S", 900.0, 1.0, 7200.0),
            probe_interval_s=_bounded(env, "SOVRA_SERVING_PROBE_INTERVAL_S", 5.0, 0.1, 60.0),
            stop_grace_s=_bounded(env, "SOVRA_SERVING_STOP_GRACE_S", 30.0, 0.1, 600.0),
        )

    def __post_init__(self) -> None:
        if len({self.port, self.health_port, self.engine_port}) != 3:
            raise ValueError("the serving, health and engine ports must differ")

    def declaration(self) -> ServingDeclaration:
        """The engine's declaration: loopback only, on the engine port. The declared serving
        address is held by the controller's bounded front (serving_front.py)."""
        return ServingDeclaration(
            bind_host=ENGINE_HOST,
            ports=(self.engine_port,),
            api_key_secret_ref=self.api_key_secret_ref,
            approved_roots=self.approved_roots,
        )


def _bounded(env: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = env.get(name)
    value = default if raw is None else float(raw)
    if not low <= value <= high:
        raise ValueError(f"{name} must lie in [{low}, {high}]")
    return value


def _port(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= 65535:
        raise ValueError("a serving port must lie in [1, 65535]")
    return value


def _is_v6(host: str) -> bool:
    return ipaddress.ip_address(host).version == 6


def _address(host: str, port: int) -> str:
    return f"[{host}]:{port}" if _is_v6(host) else f"{host}:{port}"


# -- results -------------------------------------------------------------------------------------

_OK_STATUS: Final[Mapping[str, bool]] = {"STARTED": True, "TERMINATED": True}
_CLOSED: Final[Mapping[str, bool]] = {"terminated": True}
# recorded states a status answer reports as recorded (the controller is gone by design)
_RECORDED_FINAL: Final[Mapping[str, bool]] = {"terminated": True, "failed": True}
# a refusal state of the compiler -> (outcome status, blocked_external)
_REFUSAL: Final[Mapping[str, tuple[str, bool]]] = {"blocked": ("BLOCKED", True)}


class StoreUnavailable(Exception):
    """The deployment record's database cannot be reached (raised by the store binding)."""


@dataclass(frozen=True)
class ServingOutcome:
    """A start/stop answer. `status` is STARTED | TERMINATED | FAILED | BLOCKED | REFUSED."""

    status: str
    code: str | None = None
    deployment: DeploymentRow | None = None
    blocked_external: bool = False
    provider: str = PROVIDER

    def to_dict(self) -> dict[str, object]:
        body: dict[str, object] = {"provider": self.provider, "status": self.status}
        if self.code is not None:
            body["code"] = self.code
        if self.blocked_external:
            body["blocked_external"] = True
        if self.deployment is not None:
            body["deployment"] = _row_dict(self.deployment)
        return body

    @property
    def ok(self) -> bool:
        return _OK_STATUS.get(self.status, False)


@dataclass(frozen=True)
class ServingStatus:
    deployment: DeploymentRow
    observed_state: str
    observation: str
    provider: str = PROVIDER

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": "STATUS",
            "deployment": _row_dict(self.deployment),
            "observed_state": self.observed_state,
            "observation": self.observation,
        }


@dataclass(frozen=True)
class ServingHealth:
    """HTTP status codes the controller's health endpoint answered (0 = no answer)."""

    deployment_id: str
    live_status: int
    ready_status: int

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": PROVIDER,
            "status": "HEALTH",
            "deployment_id": self.deployment_id,
            "live": self.live_status == 200,
            "ready": self.ready_status == 200,
            "live_status": self.live_status,
            "ready_status": self.ready_status,
        }


_OUTCOME_LEVEL: Final[Mapping[str, str]] = {"refused": "warning", "blocked": "error"}
_TRANSITION_LEVEL: Final[Mapping[str, str]] = {"failed": "error"}


def _answered(status: int) -> str:
    # an HTTP status, or why there is none: -1 another controller answered, 0 nothing answered
    return {_FOREIGN: "foreign", 0: "none"}.get(status, str(status))


def _answer(
    result: ServingOutcome | ServingStatus | ServingHealth,
) -> tuple[str | None, str, str | None]:
    """(typed code or None, the answer's own code, deployment id) for the evidence events."""
    if isinstance(result, ServingStatus):
        return None, result.observation, result.deployment.id
    if isinstance(result, ServingHealth):
        return (
            None,
            f"health_live_{_answered(result.live_status)}_ready_{_answered(result.ready_status)}",
            result.deployment_id,
        )
    deployment = result.deployment.id if result.deployment is not None else None
    return result.code, result.status.lower(), deployment


def _row_dict(row: DeploymentRow) -> dict[str, object]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "model_version_id": row.model_version_id,
        "deployment_key": row.deployment_key,
        "serving_provider": row.serving_provider,
        "serving_config_sha256": row.serving_config_sha256,
        "weights_digest": row.weights_digest,
        "vllm_version": row.vllm_version,
        "endpoint": row.endpoint,
        "health_endpoint": row.health_endpoint,
        "provider_ref": row.provider_ref,
        "state": row.state,
        "failure_code": row.failure_code,
    }


# -- the engine probe ----------------------------------------------------------------------------


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    # The engine and the controller are on the declared private address; no proxy is ever used.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(
    method: str, url: str, *, headers: Mapping[str, str] | None = None, body: bytes | None = None
) -> tuple[int, bytes]:
    try:
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        with _no_proxy_opener().open(request, timeout=_PROBE_TIMEOUT_S) as response:
            return response.status, response.read(_MAX_PROBE_BODY)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(_MAX_PROBE_BODY)
        except OSError:
            return exc.code, b""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, b""


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


class HttpEngineProbe:
    """The readiness probe against the engine's own OpenAI-compatible API (Section 36)."""

    def __init__(self, http: Callable[..., tuple[int, bytes]] = _http) -> None:
        self._http = http

    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> ProbeResult:
        """The engine's own `/health` on its loopback address (`engine`), then the API, the key
        check and an uncached inference through the serving address (the bounded front)."""
        base = f"http://{endpoint}"
        status, _ = self._http("GET", f"http://{engine or endpoint}/health")
        if status != 200:
            return ProbeResult(False, "engine_health_unavailable")
        status, _ = self._http("GET", f"{base}/v1/models")
        if status != 401:
            if status == 200:
                return ProbeResult(False, "authentication_not_enforced", unsafe=True)
            return ProbeResult(False, "engine_api_unavailable")  # fmt: skip
        auth = {"Authorization": f"Bearer {api_key}"}
        status, body = self._http("GET", f"{base}/v1/models", headers=auth)
        models = _json(body) if status == 200 else None
        ids = [m.get("id") for m in models.get("data", [])] if isinstance(models, dict) else None
        if ids != [served_model_name]:
            return ProbeResult(False, "served_model_missing")
        nonce = secrets.token_hex(16)
        request = {
            "model": served_model_name,
            "messages": [{"role": "user", "content": f"readiness probe {nonce}"}],
            "max_tokens": 1,
            "temperature": 0,
        }
        status, body = self._http(
            "POST",
            f"{base}/v1/chat/completions",
            headers={**auth, "Content-Type": "application/json"},
            body=json.dumps(request).encode(),
        )
        answer = _json(body) if status == 200 else None
        choices = answer.get("choices") if isinstance(answer, dict) else None
        if not isinstance(choices, list) or not choices:
            return ProbeResult(False, "inference_probe_failed")
        return ProbeResult(True, "ready")


# -- process identity ----------------------------------------------------------------------------


def process_start_time(pid: int) -> int | None:
    """The kernel's start time of `pid` (clock ticks since boot), or None when it is not running.
    A pid is only ever signalled when its start time matches the recorded one."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except (OSError, ValueError):
        return None
    return stat_start_time(stat)


def stat_start_time(stat: str) -> int | None:
    """Field 22 (`starttime`) of a `/proc/<pid>/stat` line; None for a zombie or dead process or
    a line too short to hold it. Fields count after `(comm)`, which may hold spaces."""
    fields = stat.rsplit(")", 1)[-1].split()
    if len(fields) < 20 or fields[0] in {"Z", "X"}:
        return None  # an exited (zombie / dead) process is not running
    return int(fields[19])


def _alive(pid: int, start_time: int) -> bool:
    return process_start_time(pid) == start_time


def _engine_identity(pid: int, start_time: int) -> TrainerIdentity | None:
    """The engine's process-group identity (it runs in its own session), or None when this host's
    identity cannot be read (the release then needs the lease's expiry, never a guess)."""
    host, boot = current_host_id(), current_boot_id()
    if host is None or boot is None:
        return None
    return TrainerIdentity(
        host_id=host, boot_id=boot, pgid=pid, leader_pid=pid, leader_start_ticks=start_time
    )


def group_members(pgid: int, leader_start: int | None) -> list[int]:
    """The running members of the engine's process group: every process whose group id is the
    engine's pid and any of whose threads still runs (a leader whose main thread exited reads as a
    zombie in its own stat while its other threads keep the device). The kernel frees a pid only
    once no process uses it as a group id, so a live process holding the engine's pid with another
    start time means the engine's group is already empty: then no member is ours. With no recorded
    start (`None`) the caller still holds the unreaped leader, so the pid cannot have been reused.

    Known limit: a member that leaves the group itself (setsid / setpgid) is no longer in it; the
    pinned engine's EngineCore does not, and full containment would take a cgroup or a subreaper."""
    if leader_start is not None:
        leader = process_start_time(pgid)
        if leader is not None and leader != leader_start:
            return []
    members = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="ascii")
            group = int(stat.rsplit(")", 1)[-1].split()[2])
        except (OSError, ValueError, IndexError):
            continue  # gone while scanning, or not a whole stat line
        if group == pgid and _has_running_thread(entry):
            members.append(int(entry.name))
    return members


def _has_running_thread(process: Path) -> bool:
    """True while any thread of the process is neither a zombie nor dead."""
    try:
        threads = list((process / "task").iterdir())
    except OSError:
        return False
    for thread in threads:
        try:
            state = (thread / "stat").read_text(encoding="ascii").rsplit(")", 1)[-1].split()[0]
        except (OSError, IndexError):
            continue
        if state not in {"Z", "X"}:
            return True
    return False


def stop_process_group(
    pid: int,
    start_time: int,
    *,
    grace_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    """TERM the engine's process group, then KILL it after the grace; True only once the GROUP
    is verifiably empty (`group_members`) -- not just its leader: vLLM's EngineCore is a child in
    the group and holds the device, and it can outlive (or ignore the TERM of) the leader. Shared
    by the controller and the serving pod."""
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 10.0)):
        if not group_members(pid, start_time):
            return True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, sig)
        deadline = clock() + wait
        while clock() < deadline:
            # an exited child is a zombie until reaped, and a zombie is not running
            if not group_members(pid, start_time):
                return True
            sleep(0.2)
    return not group_members(pid, start_time)


def engine_environment(
    compiled: CompiledServingInputs, *, api_key: str, device_uuid: str | None, run_dir: Path
) -> dict[str, str]:
    """The engine's complete environment: the compiled allow-list plus `LAUNCH_VARIABLES`. In a
    Kubernetes pod the device plugin assigns the device, so `device_uuid` is None there."""
    launch = {
        "VLLM_API_KEY": api_key,
        "HOME": str(run_dir / "home"),
        "TMPDIR": str(run_dir / "tmp"),
        "XDG_CACHE_HOME": str(run_dir / "cache"),
        "PATH": FIXED_PATH,
    }
    if device_uuid is not None:
        launch["CUDA_VISIBLE_DEVICES"] = device_uuid
    return {**compiled.environment, **launch}


_FOREIGN: Final = -1
# what a live-but-not-ready controller means for each recorded state
_NOT_READY: Final[Mapping[str, str]] = {"starting": "starting"}


def _own_health(row: DeploymentRow, which: str) -> int:
    """The controller's `/health/<which>` status for THIS deployment: the HTTP status when the
    answer names this deployment, `_FOREIGN` (-1) when another controller answers on that address,
    0 when nothing answers."""
    status, body = _http("GET", f"http://{row.health_endpoint}/health/{which}")
    if status == 0:
        return 0
    answer = _json(body)
    named = answer.get("deployment_id") if isinstance(answer, dict) else None
    return status if named == row.id else _FOREIGN


_silent: Final = lambda *_args: None  # noqa: E731 -- http.server's log hook, silenced


class _V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


# -- the controller ------------------------------------------------------------------------------


@dataclass
class _Supervision:
    row: DeploymentRow
    process: subprocess.Popen[bytes]
    start_time: int
    lease: ComputeLease
    last_ready_at: float | None = None
    ready: bool = False
    ever_ready: bool = False

    @property
    def group(self) -> EngineGroup:
        return EngineGroup(self.process.pid, self.start_time)


@dataclass(frozen=True)
class EngineGroup:
    """The engine's recorded process-group identity -- the ONE place it is held: the group id is
    the engine leader's pid (it starts its own session), and `start_ticks` is the leader's start
    time (`/proc/<pid>/stat` field 22). Everything that ends an engine verifies this group through
    `group_members` (supervision, `stop`'s orphan path, a lost store); the run file records it as
    `engine_pid` / `engine_start_time`."""

    pgid: int  # = the leader's pid
    start_ticks: int

    @classmethod
    def from_run_file(cls, record: Mapping[str, object]) -> EngineGroup | None:
        """The group a run file records, or None unless both values are plain integers (a bool or
        a null is neither)."""
        pid, start = record.get("engine_pid"), record.get("engine_start_time")
        if (type(pid), type(start)) != (int, int):
            return None
        return cls(cast(int, pid), cast(int, start))


def resolve_adapter_versions(
    store: ServingStore, project_id: uuid.UUID, serving: Mapping[str, object]
) -> dict[str, ApprovedAdapter] | ServingOutcome:
    """FTF-1004: each requested adapter route name resolved to an APPROVED adapter version of
    this organization and project, by version id only (never a path, never a name alone).
    Anything that is not such a version is one answer, `adapter_not_approved`, given before
    any file is looked at. Shared by the local and the Kubernetes serving controllers."""
    from app.serving.serving_deployment_store import ServingDeploymentError

    names = serving.get("adapters", [])
    versions = serving.get(ADAPTER_VERSIONS_KEY, {})
    if (
        type(names) is not list
        or len(names) > _MAX_ADAPTERS
        or not all(type(name) is str for name in names)
        or type(versions) is not dict
        or set(versions) != set(names)
        or len(set(names)) != len(names)
    ):
        # every requested route names its version, and no version is named for another route
        return ServingOutcome("REFUSED", "adapter_not_approved")
    resolved: dict[str, ApprovedAdapter] = {}
    for name in names:
        try:
            version_id = uuid.UUID(versions[name]) if type(versions[name]) is str else None
        except ValueError:
            version_id = None
        if version_id is None or str(version_id) != versions[name]:
            return ServingOutcome("REFUSED", "adapter_not_approved")
        try:
            resolved[name] = store.approve_adapter(project_id, version_id)
        except ServingDeploymentError as exc:
            return ServingOutcome("REFUSED", exc.code)
        except StoreUnavailable:
            return ServingOutcome("BLOCKED", "store_unavailable", blocked_external=True)
    return resolved


class ServingController:
    def __init__(
        self,
        *,
        organization_id: uuid.UUID,
        settings: ServingSettings,
        store: ServingStore,
        secrets_source: SecretSource,
        provider: LeaseProvider,
        probe: EngineProbe | None = None,
        adapter_probe: Callable[[str, Sequence[str]], EngineProbe] | None = None,
        engine_command: Sequence[str] | None = None,
        validate: Callable[[CompiledServingInputs], object] = validate_with_pinned_vllm,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        emit: Callable[[dict[str, object]], None] = lambda _event: None,
        events: Callable[[TelemetryEvent], None] = lambda _event: None,
        timer: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._organization_id = organization_id
        self._settings = settings
        self._store = store
        self._secrets = secrets_source
        self._provider = provider
        if probe is None:
            # FTF-1005's liveness/readiness adapter (imported here: it imports this module)
            from workers.deploy.adapters.vllm_adapter.serving_health_checks import (
                ServingHealthChecks,
            )

            probe = ServingHealthChecks()
        self._probe = probe
        self._adapter_probe = adapter_probe
        self._before_launch: Callable[[], str | None] = lambda: None
        self._engine_command = tuple(engine_command or (str(ENGINE_PYTHON), *ENGINE_MODULE))
        self._validate = validate
        self._clock = clock
        self._sleep = sleep
        self._emit = emit
        self._events = events
        self._timer = timer
        self._supervision: _Supervision | None = None
        self._stop = threading.Event()

    # -- evidence --------------------------------------------------------------------------------

    def _record(
        self, operation: str, result: ServingOutcome | ServingStatus | ServingHealth, began: float
    ) -> None:
        """One FTF-0903 `span` (timing, ok/error, the typed code) and one `log` (request and
        deployment identity, the typed answer) per operation: content-free by construction --
        never a value, a path, a key, a prompt or a count that was not measured."""
        request_id = str(uuid.uuid4())
        code, answer, deployment = _answer(result)
        span: dict[str, object] = {
            "span_id": request_id,
            "name": f"vllm_serving_{operation}",
            "duration_ms": round(max(self._timer() - began, 0.0) * 1000, 3),
            "status": "ok" if code is None else "error",
        }
        if code is not None:
            span["error_code"] = code
        self._events(emit_event("span", span))
        level = _OUTCOME_LEVEL.get(answer, "info") if code is not None else "info"
        self._log(level, code or answer, deployment, request_id)

    def _log(
        self, level: str, message_code: str, deployment: str | None, request_id: str | None = None
    ) -> None:
        log: dict[str, object] = {"level": level, "message_code": message_code}
        if request_id is not None:
            log["request_id"] = request_id
        if deployment is not None:
            log["job_id"] = deployment
        self._events(emit_event("log", log))

    # -- start -----------------------------------------------------------------------------------

    def start(
        self,
        *,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
        deployment_key: str,
        serving: Mapping[str, object],
    ) -> ServingOutcome:
        began = self._timer()
        result = self._start(project_id, model_version_id, deployment_key, serving)
        self._record("start", result, began)
        return result

    def _start(
        self,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
        deployment_key: str,
        serving: Mapping[str, object],
    ) -> ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        if not isinstance(deployment_key, str) or _KEY.fullmatch(deployment_key) is None:
            return ServingOutcome("REFUSED", "invalid_request")
        try:
            approved = self._store.approve(project_id, model_version_id)
        except ServingDeploymentError as exc:
            return ServingOutcome("REFUSED", exc.code)
        except StoreUnavailable:
            return ServingOutcome("BLOCKED", "store_unavailable", blocked_external=True)
        adapters = self._approve_adapters(project_id, serving)
        if isinstance(adapters, ServingOutcome):
            return adapters
        compiled = self._compile(approved, deployment_key, serving, adapters)
        if isinstance(compiled, ServingOutcome):
            return compiled
        try:
            self._validate(compiled)
        except VllmServingConfigError as exc:
            status, external = _REFUSAL.get(exc.state, ("REFUSED", False))
            return ServingOutcome(status, exc.code, blocked_external=external)
        try:
            # the exact argv about to run, against this host's declaration, before anything is
            # leased or recorded
            check_vllm_arguments(compiled.argv, self._settings.declaration())
        except VllmServingConfigError as exc:
            return ServingOutcome("REFUSED", exc.code)
        # FTF-1006-P3a: the deployment is named now, so its engine key can be its own: minted
        # fresh, stored under the host reference's path, never the host's shared key
        deployment_id = uuid.uuid4()
        try:
            key_ref, api_key = self._secrets.deployment_key(
                self._settings.api_key_secret_ref, str(deployment_id)
            )
        except Exception:  # noqa: BLE001 -- every secret failure is the same typed block
            return ServingOutcome("BLOCKED", "secret_unavailable", blocked_external=True)
        if type(api_key) is not str or not api_key or api_key.isspace():
            # an empty or whitespace-only key is no key
            self._delete_engine_key(key_ref, None)
            return ServingOutcome("BLOCKED", "secret_unavailable", blocked_external=True)
        try:
            # bound before anything is leased or launched: a port clash starts nothing
            server = self._serve_health()
        except OSError:
            self._delete_engine_key(key_ref, None)
            return ServingOutcome("REFUSED", "health_port_unavailable")
        try:
            try:
                front = self._serve_front(compiled)
            except OSError:
                return ServingOutcome("REFUSED", "serving_port_unavailable")
            try:
                # `start` supervises until the deployment has ended (or never began)
                return self._lease_and_launch(
                    project_id,
                    model_version_id,
                    deployment_key,
                    compiled,
                    api_key,
                    deployment_id=deployment_id,
                    engine_key_ref=key_ref,
                )
            finally:
                front.close()
        finally:
            server.shutdown()
            server.server_close()
            # whatever ended it (a refusal before the launch, a stop, a failure): this key
            # served this deployment only, so it is removed from the secret store now
            self._delete_engine_key(key_ref, str(deployment_id))

    def _delete_engine_key(self, reference: str | None, deployment: str | None) -> None:
        """Best effort: the per-deployment key is removed from the secret store once nothing
        can use it; the outcome is logged by code only (never the key, never the reference)."""
        if reference is None:
            return
        try:
            self._secrets.delete(reference)
        except Exception:  # noqa: BLE001 -- best effort, typed outcome
            self._log("warning", "engine_key_delete_failed", deployment)
            return
        self._log("info", "engine_key_deleted", deployment)

    def _lease_and_launch(
        self,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
        deployment_key: str,
        compiled: CompiledServingInputs,
        api_key: str,
        *,
        deployment_id: uuid.UUID,
        engine_key_ref: str,
    ) -> ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        if self._stop.is_set():
            return ServingOutcome("REFUSED", "stop_requested")
        holder = f"serving:{project_id}:{deployment_key}"
        lease = self._provider.provision_now(ComputeRequest(holder, self._settings.min_vram_bytes))
        if isinstance(lease, ProviderBlocked):
            return ServingOutcome("BLOCKED", lease.code, blocked_external=lease.blocked_external)
        if isinstance(lease, LeaseRefused):
            return ServingOutcome("REFUSED", lease.code)
        if lease.replayed:
            # this key's lease is held by a live (or not verifiably stopped) deployment: never
            # release a lease this call did not create
            return ServingOutcome("REFUSED", "deployment_key_in_use")
        try:
            row = self._store.create(
                project_id=project_id,
                model_version_id=model_version_id,
                deployment_key=deployment_key,
                serving_provider=PROVIDER,
                serving_config_sha256=compiled.serving_config_sha256,
                weights_digest=compiled.weights_digest,
                vllm_version=VLLM_PINNED_VERSION,
                endpoint=_address(self._settings.bind_host, self._settings.port),
                health_endpoint=_address(self._settings.bind_host, self._settings.health_port),
                provider_ref=lease.lease_id,
                deployment_id=deployment_id,
                engine_key_ref=engine_key_ref,
                # FTF-1006-P2b-A1: the parser this configuration was compiled with
                tool_call_parser=compiled.tool_call_parser,
            )
        except ServingDeploymentError as exc:
            # FTF-0802-F1: nothing was started under this lease; the provider still verifies
            # the device free on this host before it releases (bound to holder and epoch).
            self._release(lease, ())
            return ServingOutcome("REFUSED", exc.code)
        except StoreUnavailable:
            # nothing launched: the lease this call took is released (FTF-0802-F1: bound to its
            # holder and epoch, the device verified free on this host first)
            self._release(lease, ())
            return ServingOutcome("BLOCKED", "store_unavailable", blocked_external=True)
        if self._stop.is_set():
            return self._close(row, lease, None, ())
        return self._launch_and_supervise(row, compiled, api_key, lease)

    def _approve_adapters(
        self, project_id: uuid.UUID, serving: Mapping[str, object]
    ) -> dict[str, ApprovedAdapter] | ServingOutcome:
        return resolve_adapter_versions(self._store, project_id, serving)

    def _compile(
        self,
        approved: ApprovedVersion,
        deployment_key: str,
        serving: Mapping[str, object],
        adapters: Mapping[str, ApprovedAdapter],
    ) -> CompiledServingInputs | ServingOutcome:
        # imported here: lora_loading imports this module
        from workers.deploy.adapters.vllm_adapter.lora_loading import verify_lora_loading

        if set(serving) & _CONTROLLER_KEYS:
            # identity, address and port come from the record and the host declaration only
            return ServingOutcome("REFUSED", "serving_flag_not_allowed")
        roots = [r for r in self._settings.approved_roots if (r / approved.source_uri).exists()]
        if len(roots) != 1:
            return ServingOutcome("REFUSED", "path_not_approved")
        references: list[ApprovedAdapterRef] = []
        for name, adapter in adapters.items():
            # the route's files are the approved version's own, found under exactly one
            # approved root by the recorded location; the request supplies no path
            found = [r for r in self._settings.approved_roots if (r / adapter.source_uri).exists()]
            if len(found) != 1:
                return ServingOutcome("REFUSED", "path_not_approved")
            references.append(
                ApprovedAdapterRef(
                    name=name,
                    organization_id=adapter.organization_id,
                    project_id=adapter.project_id,
                    model_version_id=adapter.model_version_id,
                    approved_root=found[0],
                    source_uri=adapter.source_uri,
                    registry_weights_digest=adapter.weights_digest,
                    base_weights_digest=adapter.base_weights_digest,
                )
            )
        request = {
            **{key: value for key, value in serving.items() if key != ADAPTER_VERSIONS_KEY},
            "organization_id": approved.organization_id,
            "project_id": approved.project_id,
            "model_version_id": approved.model_version_id,
            "deployment_id": deployment_key,
            "host": ENGINE_HOST,
            "port": self._settings.engine_port,
        }
        artifact = VerifiedArtifactRef(
            organization_id=approved.organization_id,
            project_id=approved.project_id,
            model_version_id=approved.model_version_id,
            approved_root=roots[0],
            source_uri=approved.source_uri,
            registry_weights_digest=approved.weights_digest,
            tool_call_parser=approved.tool_call_parser,
        )
        declaration = self._settings.declaration()

        def compiled() -> CompiledServingInputs:
            if references:
                verify_lora_loading(
                    request, artifact=artifact, adapters=references, declaration=declaration
                )
            return compile_serving_inputs(
                request, declaration=declaration, artifact=artifact, adapters=references
            )

        try:
            first = compiled()
        except VllmServingConfigError as exc:
            return ServingOutcome("REFUSED", exc.code)

        def before_launch() -> str | None:
            """Every adapter (and the base under it) re-hashed and re-read immediately before
            the engine is launched, against the same recorded digests the compile used: files
            that changed since are refused, so what is launched is what was compiled."""
            try:
                compiled()
            except VllmServingConfigError as exc:
                return exc.code
            return None

        self._before_launch = before_launch if references else (lambda: None)
        return first

    def _run_paths(self, deployment_id: str) -> tuple[Path, Path]:
        base = self._settings.run_dir / deployment_id
        return base, self._settings.run_dir / f"{deployment_id}.json"

    def _launch_and_supervise(
        self,
        row: DeploymentRow,
        compiled: CompiledServingInputs,
        api_key: str,
        lease: ComputeLease,
    ) -> ServingOutcome:
        base, run_file = self._run_paths(row.id)
        for sub in ("home", "tmp", "cache"):
            (base / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
        environment = engine_environment(
            compiled, api_key=api_key, device_uuid=lease.device_uuid, run_dir=base
        )
        changed = self._before_launch()
        if changed is not None:
            return self._close(row, lease, changed, ())
        try:
            with open(base / "engine.log", "ab") as log:
                process = subprocess.Popen(  # noqa: S603 -- fixed engine command, compiled argv
                    [*self._engine_command, *compiled.argv],
                    env=environment,
                    cwd=str(base),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError:
            return self._close(row, lease, "engine_launch_failed", ())
        start_time = process_start_time(process.pid)
        if start_time is None:
            # no identity to supervise by (the leader already exited): KILL its whole group while
            # the unreaped leader still holds the pid, and release only once the group is empty
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            emptied = self._group_emptied(process.pid)
            process.wait()
            if not emptied:
                row = self._move(row, "failed", "termination_unverified")
                return ServingOutcome("FAILED", "termination_unverified", row)
            return self._close(row, lease, "engine_exited", ())
        self._write_run_file(run_file, row, process.pid, start_time)
        self._supervision = _Supervision(row, process, start_time, lease)
        self._emit({"event": "starting", "deployment": _row_dict(row)})
        self._log("info", "deployment_starting", row.id)
        try:
            return self._supervise(compiled, api_key)
        except StoreUnavailable:
            return self._store_lost()

    def _store_lost(self) -> ServingOutcome:
        """The record's database was lost while supervising: nobody could record what happens
        next, so the engine is not left running unwatched. Its group is stopped and verified gone,
        then the lease is released if the lease store answers (otherwise it is KEPT for FTF-0808's
        reconciliation). The record keeps its last written state; the controller's health endpoint
        closes with this call, so `status` reports the deployment `unknown`
        (`controller_unreachable`), never its stale `ready`."""
        supervision = self._supervision
        assert supervision is not None
        self._emit({"event": "store_unavailable", "deployment": {"id": supervision.row.id}})
        group = supervision.group
        if not self._stop_engine(group.pgid, group.start_ticks):
            return ServingOutcome("BLOCKED", "termination_unverified", supervision.row)
        supervision.process.wait()
        engine = _engine_identity(group.pgid, group.start_ticks)
        with contextlib.suppress(Exception):  # an unreachable lease store keeps the lease
            # FTF-0802-F1: bound to the lease's holder and epoch; the stopped group is verified
            # gone again and the device checked free before the release.
            self._release(supervision.lease, None if engine is None else (engine,))
        return ServingOutcome(
            "BLOCKED", "store_unavailable", supervision.row, blocked_external=True
        )

    def _write_run_file(self, path: Path, row: DeploymentRow, pid: int, start_time: int) -> None:
        own = process_start_time(os.getpid())
        document = {
            "deployment_id": row.id,
            "project_id": row.project_id,
            "lease_id": row.provider_ref,
            "controller_pid": os.getpid(),
            "controller_start_time": own,
            "engine_pid": pid,
            "engine_start_time": start_time,
        }
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
        temporary.chmod(_RUN_FILE_MODE)
        temporary.replace(path)

    def request_stop(self) -> None:
        """A stop at any point: before the lease it refuses the start, before the launch it closes
        the record without starting a process, afterwards it stops the engine."""
        self._stop.set()

    def _move(
        self, row: DeploymentRow, state: str, failure_code: str | None = None
    ) -> DeploymentRow:
        moved = self._store.transition(
            uuid.UUID(row.project_id),
            uuid.UUID(row.id),
            observed=row.state,
            state=state,
            failure_code=failure_code,
        )
        self._emit({"event": state, "deployment": _row_dict(moved)})
        self._log(_TRANSITION_LEVEL.get(state, "info"), f"deployment_{state}", moved.id)
        return moved

    def _transition(self, state: str, failure_code: str | None = None) -> None:
        supervision = self._supervision
        assert supervision is not None
        supervision.row = self._move(supervision.row, state, failure_code)

    def _supervise(self, compiled: CompiledServingInputs, api_key: str) -> ServingOutcome:
        supervision = self._supervision
        assert supervision is not None
        started = self._clock()
        served = str(compiled.expected_namespace["served_model_name"][0])
        probe = self._probe_for(served, compiled)
        while not self._stop.is_set():
            if supervision.process.poll() is not None:
                return self._terminate_and_close("engine_exited")
            result = probe.probe(
                supervision.row.endpoint,
                served,
                api_key,
                engine=_address(ENGINE_HOST, self._settings.engine_port),
            )
            if result.unsafe:
                return self._terminate_and_close(result.code)
            if result.ready:
                supervision.last_ready_at = self._clock()
                if not supervision.ready:
                    self._transition("ready")
                supervision.ready = supervision.ever_ready = True
            elif supervision.ready:
                self._transition("unknown")
                supervision.ready = False
            elif not supervision.ever_ready and (
                self._clock() - started > self._settings.startup_timeout_s
            ):
                cause = startup_failure_code(probe)
                self._log("warning", cause, supervision.row.id)
                return self._terminate_and_close(cause)
            self._stop.wait(self._settings.probe_interval_s)
        return self._terminate_and_close(None)

    def _probe_for(self, served: str, compiled: CompiledServingInputs) -> EngineProbe:
        """The base-only probe, or -- when adapters are served -- the probe that also requires
        every adapter route to be listed under the base and to answer as itself (FTF-1004)."""
        return readiness_probe(served, compiled, self._probe, self._adapter_probe)

    def _terminate_and_close(self, failure_code: str | None) -> ServingOutcome:
        supervision = self._supervision
        assert supervision is not None
        group = supervision.group
        if not self._stop_engine(group.pgid, group.start_ticks):
            self._transition("failed", "termination_unverified")
            return ServingOutcome("FAILED", "termination_unverified", supervision.row)
        supervision.process.wait()
        engine = _engine_identity(supervision.process.pid, supervision.start_time)
        return self._close(
            supervision.row,
            supervision.lease,
            failure_code,
            None if engine is None else (engine,),
        )

    def _group_emptied(self, pgid: int, wait: float = 10.0) -> bool:
        """True once the group has no running member, checked until `wait` has passed."""
        deadline = self._clock() + wait
        while self._clock() < deadline:
            if not group_members(pgid, None):
                return True
            self._sleep(0.2)
        return not group_members(pgid, None)

    def _stop_engine(self, pid: int, start_time: int) -> bool:
        """TERM, grace, KILL of the engine's whole process group (`stop_process_group`)."""
        return stop_process_group(
            pid,
            start_time,
            grace_s=self._settings.stop_grace_s,
            clock=self._clock,
            sleep=self._sleep,
        )

    def _release(
        self, lease: ComputeLease | ComputeStatus, started: Sequence[TrainerIdentity] | None
    ) -> object:
        """FTF-0802-F1: release through the provider's kill-and-verify: bound to the lease's holder
        and epoch, with the engine group this controller started (verified gone again) and the
        device's compute processes checked empty on this host before the lease is released."""
        return self._provider.terminate_now(
            lease.lease_id,
            holder_ref=lease.holder_ref,
            fencing_epoch=lease.fencing_epoch,
            started=started,
        )

    def _close(
        self,
        row: DeploymentRow,
        lease: ComputeLease | ComputeStatus,
        failure_code: str | None,
        started: Sequence[TrainerIdentity] | None,
    ) -> ServingOutcome:
        """The engine is verifiably gone (or never started): release the lease, close the record.
        A failure is recorded first, so the record keeps why it ended."""
        if failure_code is not None and row.failure_code is None:
            row = self._move(row, "failed", failure_code)
        released = self._release(lease, started)
        if not isinstance(released, TerminationResult):
            if row.failure_code is None:
                row = self._move(row, "failed", "lease_release_failed")
            return ServingOutcome("FAILED", "lease_release_failed", row)
        row = self._move(row, "terminated")
        _, run_file = self._run_paths(row.id)
        run_file.unlink(missing_ok=True)
        return ServingOutcome("FAILED" if row.failure_code else "TERMINATED", row.failure_code, row)

    # -- the controller's own health endpoint ----------------------------------------------------

    def serving_id(self) -> str | None:
        """The deployment this controller supervises (None before the launch)."""
        supervision = self._supervision
        return None if supervision is None else supervision.row.id

    def health(self) -> tuple[bool, bool]:
        """(live, ready) as the controller knows them right now."""
        supervision = self._supervision
        if supervision is None:
            return False, False
        live = supervision.process.poll() is None
        fresh = supervision.last_ready_at is not None and (
            self._clock() - supervision.last_ready_at
            <= readiness_window_s(self._settings.probe_interval_s)
        )
        return live, live and fresh and supervision.ready

    def _health_answer(self, which: str) -> tuple[int, bytes]:
        live, ready = self.health()
        ok = live if which == "live" else ready
        body = json.dumps(
            {"status": "ok" if ok else "unavailable", "deployment_id": self.serving_id()}
        ).encode()
        return (200 if ok else 503), body

    def _serve_front(self, compiled: CompiledServingInputs) -> ServingFront:
        limits = compiled.front_limits
        front = ServingFront(
            bind_host=self._settings.bind_host,
            port=self._settings.port,
            engine_port=self._settings.engine_port,
            limits=FrontLimits(
                max_request_bytes=limits["max_request_bytes"],
                max_output_tokens=limits["max_output_tokens"],
                max_response_s=float(limits["max_response_s"]),
                max_in_flight=int(compiled.expected_namespace["max_num_queued_reqs"]),
            ),
            health=self._health_answer,
            event=lambda level, code: self._log(level, code, self.serving_id()),
        )
        front.start()
        return front

    def _serve_health(self) -> ThreadingHTTPServer:
        controller = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 -- http.server's hook name
                which = {"/health/live": "live", "/health/ready": "ready"}.get(self.path)
                if which is None:
                    self.send_error(404)
                    return
                status, body = controller._health_answer(which)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            # no access log: request lines never reach stderr (the CLI's event stream)
            log_message = _silent

        host = self._settings.bind_host
        server_class = _V6Server if _is_v6(host) else ThreadingHTTPServer
        server = server_class((host, self._settings.health_port), Handler)
        # a short poll: closing the health endpoint returns within one poll, not 0.5 s
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": _HEALTH_POLL_S}, daemon=True
        )
        thread.start()
        return server

    # -- status / stop ---------------------------------------------------------------------------

    def status(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ServingStatus | ServingOutcome:
        began = self._timer()
        result = self._status(project_id, deployment_id)
        self._record("status", result, began)
        return result

    def _status(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ServingStatus | ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        try:
            row = self._store.get(project_id, deployment_id)
        except ServingDeploymentError as exc:
            return ServingOutcome("REFUSED", exc.code)
        if _RECORDED_FINAL.get(row.state, False):
            return ServingStatus(row, row.state, "recorded")
        live = _own_health(row, "live")
        ready = _own_health(row, "ready")
        if live == _FOREIGN or ready == _FOREIGN:
            return ServingStatus(row, "unknown", "health_endpoint_foreign")
        if live == 0:
            return ServingStatus(row, "unknown", "controller_unreachable")
        if ready == 200:
            return ServingStatus(row, "ready", "controller_ready")
        # this deployment's controller answers but its readiness does not: never ready
        return ServingStatus(row, _NOT_READY.get(row.state, "unknown"), f"controller_live_{live}")

    def observe_health(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ServingHealth | ServingOutcome:
        began = self._timer()
        result = self._observe_health(project_id, deployment_id)
        self._record("observe_health", result, began)
        return result

    def _observe_health(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ServingHealth | ServingOutcome:
        """The controller's own `/health/live` and `/health/ready` answers, as observed now."""
        from app.serving.serving_deployment_store import ServingDeploymentError

        try:
            row = self._store.get(project_id, deployment_id)
        except ServingDeploymentError as exc:
            return ServingOutcome("REFUSED", exc.code)
        return ServingHealth(row.id, _own_health(row, "live"), _own_health(row, "ready"))

    def stop(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID, *, wait_s: float = 60.0
    ) -> ServingOutcome:
        began = self._timer()
        result = self._stop_deployment(project_id, deployment_id, wait_s)
        self._record("stop", result, began)
        return result

    def _stop_deployment(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID, wait_s: float
    ) -> ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        try:
            row = self._store.get(project_id, deployment_id)
        except ServingDeploymentError as exc:
            return ServingOutcome("REFUSED", exc.code)
        if _CLOSED.get(row.state, False):
            return ServingOutcome("TERMINATED", row.failure_code, row)
        _, run_file = self._run_paths(row.id)
        try:
            record = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ServingOutcome("BLOCKED", "engine_state_unknown", row)
        if (record.get("deployment_id"), record.get("lease_id")) != (row.id, row.provider_ref):
            return ServingOutcome("BLOCKED", "engine_state_unknown", row)
        controller_pid = record.get("controller_pid")
        controller_start = record.get("controller_start_time")
        # a pid and a start time are plain integers (a bool or a null is neither): only then can
        # the recorded controller be told from a reused pid
        if (type(controller_pid), type(controller_start)) == (int, int) and _alive(
            controller_pid, controller_start
        ):
            os.kill(controller_pid, signal.SIGTERM)
            deadline = self._clock() + wait_s
            while self._clock() < deadline:
                current = self._store.get(project_id, deployment_id)
                if _CLOSED.get(current.state, False):
                    return ServingOutcome("TERMINATED", current.failure_code, current)
                self._sleep(0.5)
            return ServingOutcome(
                "BLOCKED", "stop_unconfirmed", self._store.get(project_id, deployment_id)
            )
        group = EngineGroup.from_run_file(record)
        if group is None:
            return ServingOutcome("BLOCKED", "engine_state_unknown", row)
        if not self._stop_engine(group.pgid, group.start_ticks):
            return ServingOutcome("BLOCKED", "termination_unverified", row)
        # FTF-0802-F1: the release is bound to the lease's stored holder and epoch, read back here.
        lease = self._provider.get_status_now(row.provider_ref)
        if not isinstance(lease, ComputeStatus):
            return ServingOutcome("BLOCKED", "engine_state_unknown", row)
        engine = _engine_identity(group.pgid, group.start_ticks)
        closed = self._close(row, lease, "controller_lost", None if engine is None else (engine,))
        # the controller that minted this deployment's key is gone: remove the key here
        self._delete_engine_key(row.engine_key_ref, row.id)
        return closed
