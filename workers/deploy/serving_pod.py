"""FTF-1003-P4 -- the serving pod: `python -m workers.deploy serving pod --plan-json <plan>`.

Runs inside the BYOC serving Job's single container. The out-of-cluster controller planned the
deployment (`plan_serving_inputs`) and recorded its `serving_config_sha256`; it cannot read the
weights, which sit on the declared read-only claim. Here, before anything starts:

  1. the endpoint key is read from the `secretKeyRef` environment variable (never an argument);
  2. the artifact is compiled for real (`compile_serving_inputs`: the weights digest is recomputed
     from the mounted files, code and pickle weights refused) and the result must reproduce the
     recorded plan's `serving_config_sha256` exactly -- any difference refuses to serve;
  3. the installed engine's identity is verified (`validate`, production:
     `validate_with_pinned_vllm`, unconditional) and the exact argv re-checked;

then the same bounded front as the local controller (serving_front.py) listens on the pod's
container port, the pinned engine runs on loopback (its own process group), and readiness
(`/health/ready`) comes only from the engine's own `/health` plus the authenticated, uncached
inference probe through the front. An engine exit or an unsafe probe ends the pod with a typed
code (the Job fails: restartPolicy Never, backoffLimit 0); SIGTERM -- a deletion or the Job's
`activeDeadlineSeconds` -- stops the engine's process group and ends the pod.

No simulation exists here: `launch` and `validate` are required arguments. The `serving pod`
command passes the pinned engine launcher and `validate_with_pinned_vllm`; only a test-side
entry (tests/) can pass anything else.
"""

from __future__ import annotations

import hmac
import json
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from packages.security.content_free_telemetry import TelemetryEvent, emit_event

from workers.deploy.adapters.vllm_adapter.serving_config_compiler import (
    ENGINE_PYTHON,
    VLLM_SERVING_ERROR_CODES,
    ApprovedAdapterRef,
    CompiledServingInputs,
    ServingDeclaration,
    VerifiedArtifactRef,
    VllmServingConfigError,
    check_vllm_arguments,
    compile_serving_inputs,
)
from workers.deploy.adapters.vllm_adapter.serving_front import FrontLimits, ServingFront
from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
    READINESS_CODES,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    ENGINE_HOST,
    ENGINE_MODULE,
    EngineProbe,
    engine_environment,
    process_start_time,
    readiness_probe,
    readiness_window_s,
    startup_failure_code,
    stop_process_group,
)

# the endpoint key's environment variable, set by the Job's `secretKeyRef` (byoc_serving_manifests)
API_KEY_ENV: Final = "SOVRA_SERVING_API_KEY"
EXIT_STOPPED: Final = 0
EXIT_REFUSED: Final = 3
EXIT_FAILED: Final = 4
_ID: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_PLAN_KEYS: Final = frozenset(
    {
        "request",
        "organization_id",
        "project_id",
        "model_version_id",
        "source_uri",
        "weights_digest",
        "weights_mount",
        "api_key_secret_ref",
        "engine_port",
        "front_port",
        "serving_config_sha256",
        "deployment_id",
    }
)
# present only when the deployment has them: adapters (FTF-1004-P3), a recorded parser (FTF-1006-P2)
# and the controller's absolute startup deadline for the pod (FTF-1006-P2b-A2-F1)
_OPTIONAL_PLAN_KEYS: Final = frozenset({"adapters", "tool_call_parser", "startup_deadline_utc"})
# FTF-1006-P2b-A2-F1: the production pod runner's probe cadence and stop grace (`run_pod`'s
# defaults), which the BYOC controller allows for when it sets the pod's deadline
POD_PROBE_INTERVAL_S: Final = 5.0
POD_STOP_GRACE_S: Final = 30.0
# the least startup budget a pod starts its engine with: less left at start (the schedule and
# image pull used the rest) ends the pod at once with `startup_deadline_exhausted`
POD_STARTUP_FLOOR_S: Final = 30.0
# a plan's deadline is a UTC epoch second after 2020-01-01 and before 2100-01-01
_DEADLINE_RANGE: Final = (1577836800.0, 4102444800.0)

Launcher = Callable[[Sequence[str], Mapping[str, str], Path], "subprocess.Popen[bytes]"]


@dataclass(frozen=True)
class PodPlan:
    """What the controller planned and recorded for this pod (the Job's `--plan-json`)."""

    request: Mapping[str, object]
    artifact: VerifiedArtifactRef
    declaration: ServingDeclaration
    serving_config_sha256: str
    front_port: int
    engine_port: int
    deployment_id: str
    # FTF-1004-P3: the approved adapters, each under the weights mount (empty: base only)
    adapters: tuple[ApprovedAdapterRef, ...] = ()
    # FTF-1006-P2b-A2-F1: the UTC epoch second by which this pod must be ready, set by the
    # controller ahead of its own close so the pod ends first and reports why. Absolute: the
    # time the pod spent being scheduled and pulled comes out of its budget, whatever it was.
    # None: the runner's own relative default.
    startup_deadline_utc: float | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                # a base-only plan carries no `adapters` key (its text is what it always was)
                **(
                    {
                        "adapters": [
                            {
                                "name": ref.name,
                                "model_version_id": ref.model_version_id,
                                "source_uri": ref.source_uri,
                                "weights_digest": ref.registry_weights_digest,
                                "base_weights_digest": ref.base_weights_digest,
                            }
                            for ref in self.adapters
                        ]
                    }
                    if self.adapters
                    else {}
                ),
                # FTF-1006-P2: the recorded parser, only when there is one (a plan without it
                # keeps its text)
                **(
                    {"tool_call_parser": self.artifact.tool_call_parser}
                    if self.artifact.tool_call_parser is not None
                    else {}
                ),
                **(
                    {"startup_deadline_utc": self.startup_deadline_utc}
                    if self.startup_deadline_utc is not None
                    else {}
                ),
                "request": dict(self.request),
                "organization_id": self.artifact.organization_id,
                "project_id": self.artifact.project_id,
                "model_version_id": self.artifact.model_version_id,
                "source_uri": self.artifact.source_uri,
                "weights_digest": self.artifact.registry_weights_digest,
                "weights_mount": str(self.artifact.approved_root),
                "api_key_secret_ref": self.declaration.api_key_secret_ref,
                "engine_port": self.engine_port,
                "front_port": self.front_port,
                "serving_config_sha256": self.serving_config_sha256,
                "deployment_id": self.deployment_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


_ADAPTER_KEYS: Final = frozenset(
    {"name", "model_version_id", "source_uri", "weights_digest", "base_weights_digest"}
)
PLAN_PART_CHARS: Final = 1000  # FTF-0804 bounds each Job command argument at 1024 characters


def plan_arguments(plan: PodPlan) -> list[str]:
    """`--plan-part <chunk>` pairs carrying the plan's JSON inside the Job command's bounds."""
    text = plan.to_json()
    parts = [text[i : i + PLAN_PART_CHARS] for i in range(0, len(text), PLAN_PART_CHARS)]
    return [arg for part in parts for arg in ("--plan-part", part)]


def parse_plan(text: str) -> PodPlan:
    """The plan from its JSON, strictly: a closed key set and a shape for every value."""
    document = json.loads(text)
    if type(document) is not dict or set(document) - _OPTIONAL_PLAN_KEYS != _PLAN_KEYS:
        raise ValueError("the pod plan has missing or unknown keys")
    request = document["request"]
    if type(request) is not dict:
        raise ValueError("the pod plan's request must be an object")
    for key in ("organization_id", "project_id", "model_version_id", "deployment_id"):
        if type(document[key]) is not str or not _UUID.fullmatch(document[key]):
            raise ValueError("a pod plan identity is not a canonical UUID")
    if type(document["serving_config_sha256"]) is not str or not _SHA.fullmatch(
        document["serving_config_sha256"]
    ):
        raise ValueError("the pod plan's serving_config_sha256 is malformed")
    ports = (document["engine_port"], document["front_port"])
    if any(type(p) is not int or not 1024 <= p <= 65535 for p in ports) or ports[0] == ports[1]:
        raise ValueError("the pod plan's ports are invalid")
    for key in ("source_uri", "weights_digest", "weights_mount", "api_key_secret_ref"):
        if type(document[key]) is not str or not document[key]:
            raise ValueError("a pod plan value is missing")
    mount = Path(document["weights_mount"])
    if not mount.is_absolute():
        raise ValueError("the weights mount must be absolute")
    parser = document.get("tool_call_parser", None)
    if "tool_call_parser" in document and (type(parser) is not str or not parser):
        raise ValueError("the pod plan's tool_call_parser must be a parser name when present")
    deadline = document.get("startup_deadline_utc", None)
    if "startup_deadline_utc" in document and not (
        type(deadline) in (int, float) and _DEADLINE_RANGE[0] <= deadline <= _DEADLINE_RANGE[1]
    ):
        raise ValueError("the pod plan's startup_deadline_utc is not a UTC epoch second")
    listed = document.get("adapters", None)
    if "adapters" in document and (type(listed) is not list or not listed):
        raise ValueError("the pod plan's adapters must be a non-empty list when present")
    adapters = []
    for entry in listed or []:
        if type(entry) is not dict or set(entry) != _ADAPTER_KEYS:
            raise ValueError("a pod plan adapter has missing or unknown keys")
        if not all(type(value) is str and value for value in entry.values()):
            raise ValueError("a pod plan adapter value is missing")
        if not _UUID.fullmatch(entry["model_version_id"]):
            raise ValueError("a pod plan adapter identity is not a canonical UUID")
        adapters.append(
            ApprovedAdapterRef(
                name=entry["name"],
                organization_id=document["organization_id"],
                project_id=document["project_id"],
                model_version_id=entry["model_version_id"],
                approved_root=mount,
                source_uri=entry["source_uri"],
                registry_weights_digest=entry["weights_digest"],
                base_weights_digest=entry["base_weights_digest"],
            )
        )
    return PodPlan(
        request=request,
        artifact=VerifiedArtifactRef(
            organization_id=document["organization_id"],
            project_id=document["project_id"],
            model_version_id=document["model_version_id"],
            approved_root=mount,
            source_uri=document["source_uri"],
            registry_weights_digest=document["weights_digest"],
            tool_call_parser=parser,
        ),
        declaration=pod_declaration(document["api_key_secret_ref"], document["engine_port"], mount),
        serving_config_sha256=document["serving_config_sha256"],
        front_port=document["front_port"],
        engine_port=document["engine_port"],
        deployment_id=document["deployment_id"],
        adapters=tuple(adapters),
        startup_deadline_utc=None if deadline is None else float(deadline),
    )


def pod_declaration(api_key_secret_ref: str, engine_port: int, mount: Path) -> ServingDeclaration:
    """The engine's declaration inside the pod: loopback, the engine port, the weights mount."""
    return ServingDeclaration(
        bind_host=ENGINE_HOST,
        ports=(engine_port,),
        api_key_secret_ref=api_key_secret_ref,
        approved_roots=(mount,),
    )


# The pod's final answer is also its container's termination message (Kubernetes reads the file
# at TERMINATION_MESSAGE_PATH when the container ends, at most 4096 bytes): the controller then
# never depends on where that answer falls in a long container log.
TERMINATION_MESSAGE_PATH: Final = "/dev/termination-log"
TERMINATION_MESSAGE_MAX_BYTES: Final = 4096
# Every code a serving pod can end with -- the closed set the controller accepts from a pod.
POD_OUTCOME_CODES: Final = (
    frozenset(VLLM_SERVING_ERROR_CODES)
    | frozenset(
        {
            # FTF-1004-P3: what the pod's own adapter verification can refuse with
            "adapter_config_invalid",
            "adapter_rank_mismatch",
            "adapter_template_mismatch",
            "adapter_tokenizer_additions_refused",
            "authentication_required",
            "serving_config_mismatch",
            "engine_launch_failed",
            "engine_exited",
            "termination_unverified",
            "startup_timeout",
            # FTF-1006-P2b-A2-F1: less than the floor was left of the controller's deadline
            "startup_deadline_exhausted",
            "authentication_not_enforced",
        }
    )
    | READINESS_CODES
)  # FTF-1006-P2b-A2: a never-ready tool deployment ends with its own code


def write_termination_message(
    document: Mapping[str, object], path: str = TERMINATION_MESSAGE_PATH
) -> None:
    """The final answer, exactly as the pod prints it (status, deployment id, typed code; no key,
    prompt or payload), written where Kubernetes takes the termination message from. Best effort:
    an unwritable path leaves the log, then `engine_exited`, as the controller's reading."""
    text = json.dumps(dict(document), sort_keys=True)
    if len(text.encode("utf-8")) > TERMINATION_MESSAGE_MAX_BYTES:
        return
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError:
        return


def launch_pinned_engine(
    argv: Sequence[str], env: Mapping[str, str], cwd: Path
) -> subprocess.Popen[bytes]:
    """The production launcher: the pinned engine's own interpreter and serve module, the compiled
    argv, the allow-listed environment, its own process group."""
    with open(cwd / "engine.log", "ab") as log:
        return subprocess.Popen(  # noqa: S603 -- fixed engine command, compiled argv
            [str(ENGINE_PYTHON), *ENGINE_MODULE, *argv],
            env=dict(env),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


@dataclass
class _State:
    live: bool = False
    ready: bool = False
    last_ready_at: float | None = None
    process: subprocess.Popen[bytes] | None = None

    def engine_running(self) -> bool:
        # a local check of the engine process (no request): a dead engine is never live or ready
        return self.process is not None and self.process.poll() is None


def run_pod(
    plan: PodPlan,
    *,
    api_key: str,
    validate: Callable[[CompiledServingInputs], object],
    launch: Launcher,
    probe: EngineProbe,
    stop: threading.Event,
    run_dir: Path,
    events: Callable[[TelemetryEvent], None],
    emit: Callable[[Mapping[str, object]], None],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    probe_interval_s: float = POD_PROBE_INTERVAL_S,
    startup_timeout_s: float = 900.0,
    stop_grace_s: float = POD_STOP_GRACE_S,
    wall_clock: Callable[[], float] = time.time,
    final: Callable[[Mapping[str, object]], None],
    adapter_probe: Callable[[str, Sequence[str]], EngineProbe] | None = None,
) -> int:
    def log(level: str, code: str) -> None:
        events(
            emit_event("log", {"level": level, "message_code": code, "job_id": plan.deployment_id})
        )

    def end(status: str, code: str | None, exit_code: int) -> int:
        document: dict[str, object] = {"status": status, "deployment_id": plan.deployment_id}
        if code is not None:
            # `outcome` repeats the code under a name the provider's log redaction leaves intact,
            # so the controller can record why the pod ended (byoc_serving._pod_code)
            document["code"] = code
            document["outcome"] = code
        emit(document)
        final(document)  # the same answer, as the container's termination message
        log("info" if code is None else "error", code or status.lower())
        return exit_code

    if not api_key:
        return end("REFUSED", "authentication_required", EXIT_REFUSED)
    # imported here: lora_loading imports the controller module this one also imports
    from workers.deploy.adapters.vllm_adapter.lora_loading import verify_lora_loading

    def verified() -> CompiledServingInputs:
        """The base and every planned adapter, hashed and read from the mount as they are now."""
        if plan.adapters:
            verify_lora_loading(
                dict(plan.request),
                artifact=plan.artifact,
                adapters=plan.adapters,
                declaration=plan.declaration,
            )
        return compile_serving_inputs(
            dict(plan.request),
            declaration=plan.declaration,
            artifact=plan.artifact,
            adapters=plan.adapters,
        )

    try:
        compiled = verified()
    except VllmServingConfigError as exc:
        return end("REFUSED", exc.code, EXIT_REFUSED)
    if not hmac.compare_digest(compiled.serving_config_sha256, plan.serving_config_sha256):
        # the verified compile is not what the controller recorded: never serve it
        return end("REFUSED", "serving_config_mismatch", EXIT_REFUSED)
    try:
        validate(compiled)
        check_vllm_arguments(compiled.argv, plan.declaration)
    except VllmServingConfigError as exc:
        return end("BLOCKED" if exc.state == "blocked" else "REFUSED", exc.code, EXIT_REFUSED)

    state = _State()
    served = str(compiled.expected_namespace["served_model_name"][0])

    def health(which: str) -> tuple[int, bytes]:
        fresh = (
            state.last_ready_at is not None
            and clock() - state.last_ready_at <= readiness_window_s(probe_interval_s)
        )
        live = state.live and state.engine_running()
        # a lookup on the front's own route names, never a pattern on them
        ok = {"live": live}.get(which, live and state.ready and fresh)
        # Unauthenticated (the kubelet's probe): a status only -- no model name, path, digest,
        # identity or key -- and never an engine request: it reads the last answer of the
        # bounded-cadence authenticated probe (`_supervise`), stale after one whole probe round
        # (`readiness_window_s`: the interval plus the probe's own bound).
        return (200 if ok else 503), json.dumps({"status": "ok" if ok else "unavailable"}).encode()

    names = tuple(compiled.adapter_digests)
    if names:
        # adapters: re-hashed before anything is bound or launched (the mount is read-only
        # to this pod; a claim changed from outside meanwhile is refused here), and readiness
        # needs every adapter route listed under the base and answering as itself
        try:
            verified()
        except VllmServingConfigError as exc:
            return end("REFUSED", exc.code, EXIT_REFUSED)
    probe = readiness_probe(served, compiled, probe, adapter_probe)
    limits = compiled.front_limits
    front = ServingFront(
        bind_host="0.0.0.0",  # noqa: S104 -- the pod IP; ClusterIP + NetworkPolicy bound who calls
        port=plan.front_port,
        engine_port=plan.engine_port,
        limits=FrontLimits(
            max_request_bytes=limits["max_request_bytes"],
            max_output_tokens=limits["max_output_tokens"],
            max_response_s=float(limits["max_response_s"]),
            max_in_flight=int(compiled.expected_namespace["max_num_queued_reqs"]),
        ),
        health=health,
        event=log,
    )
    budget = startup_timeout_s
    if plan.startup_deadline_utc is not None:
        # FTF-1006-P2b-A2-F1: what is left of the controller's deadline, read from this node's
        # UTC clock (synchronised clocks assumed: the controller's buffer covers normal NTP skew)
        budget = plan.startup_deadline_utc - wall_clock()
        if not budget >= POD_STARTUP_FLOOR_S:
            # the schedule and image pull used the budget: a real, reportable cause, never an
            # engine started with too little time to get ready (and a deadline already past is
            # refused the same way)
            return end("FAILED", "startup_deadline_exhausted", EXIT_FAILED)
    for sub in ("home", "tmp", "cache"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = engine_environment(compiled, api_key=api_key, device_uuid=None, run_dir=run_dir)
    front.start()
    try:
        try:
            process = launch(compiled.argv, environment, run_dir)
        except OSError:
            return end("FAILED", "engine_launch_failed", EXIT_FAILED)
        start_time = process_start_time(process.pid)
        if start_time is None:
            process.kill()
            process.wait()
            return end("FAILED", "engine_exited", EXIT_FAILED)
        state.process, state.live = process, True
        emit({"status": "STARTING", "deployment_id": plan.deployment_id})
        code = _supervise(
            plan,
            process,
            served,
            api_key,
            probe,
            state,
            stop,
            clock,
            budget,  # FTF-1006-P2b-A2-F1: the rest of the controller's deadline, when planned
            probe_interval_s,
        )
        state.live = state.ready = False
        stopped = stop_process_group(
            process.pid, start_time, grace_s=stop_grace_s, clock=clock, sleep=sleep
        )
        if not stopped:
            return end("FAILED", "termination_unverified", EXIT_FAILED)
        process.wait()
        if code is not None:
            return end("FAILED", code, EXIT_FAILED)
        return end("TERMINATED", None, EXIT_STOPPED)
    finally:
        front.close()


def _supervise(
    plan: PodPlan,
    process: subprocess.Popen[bytes],
    served: str,
    api_key: str,
    probe: EngineProbe,
    state: _State,
    stop: threading.Event,
    clock: Callable[[], float],
    startup_timeout_s: float,
    probe_interval_s: float,
) -> str | None:
    """None when stopped; otherwise the typed reason the engine ended."""
    started = clock()
    front = f"127.0.0.1:{plan.front_port}"
    engine = f"{ENGINE_HOST}:{plan.engine_port}"
    while not stop.is_set():
        if process.poll() is not None:
            return "engine_exited"
        result = probe.probe(front, served, api_key, engine=engine)
        if result.unsafe:
            return result.code
        if result.ready:
            state.ready, state.last_ready_at = True, clock()
        else:
            state.ready = False
            if state.last_ready_at is None and clock() - started > startup_timeout_s:
                # FTF-1006-P2b-A2: the tool-call round trip's own code, as the controller records
                return startup_failure_code(probe)
        stop.wait(probe_interval_s)
    return None
