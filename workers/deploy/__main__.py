"""Operator entry for the vLLM serving controller (FTF-1003-P2): the live caller.

    python -m workers.deploy serving start  --organization-id O --project-id P \\
        --model-version-id M --deployment-key K --config serving.json [--min-free-storage-gb N]
    python -m workers.deploy serving status --organization-id O --project-id P --deployment-id D
    python -m workers.deploy serving stop   --organization-id O --project-id P --deployment-id D
    python -m workers.deploy serving health --organization-id O --project-id P --deployment-id D
    python -m workers.deploy serving register --organization-id O --project-id P --deployment-id D \
        --connection-id C --alias A
    python -m workers.deploy serving unregister --organization-id O --project-id P --deployment-id D

`start` runs the deployment in the FOREGROUND (run it under the host's process manager): it prints
one JSON line per lifecycle event (`starting`, `ready`, `unknown`, `failed`, `terminated`) and a
final JSON result, and returns on stop (SIGTERM/SIGINT, or `serving stop`) or failure. While it
supervises, the controller's own `/health/ready` (on SOVRA_SERVING_HEALTH_PORT) is 200 only while
the latest full readiness probe succeeded within one probe round: the probe interval plus the
probe's own bound of 50 s (5 requests x 10 s); a failing probe ends readiness at once, a hung one
within that bound. The other commands print one JSON object. Exit codes: 0 ok
(started-and-stopped cleanly, status, health answered), 3 blocked / refused / failed (a database
that cannot be reached is BLOCKED `store_unavailable`), 2 usage.

`register` (FTF-1006-P3a) makes a READY local deployment a candidate alias in the organization's
LiteLLM gateway through the connection's management binding
(workers/deploy/gateway_registration.py):
one JSON answer, `REGISTERED` or a typed `BLOCKED` / `FAILED`, recorded on the binding row. A
gateway outage never affects serving. `unregister`, and `stop` best effort after the deployment
stops, delete the deployment's gateway models and record each outcome (`stop` adds them to its
answer as `gateway`).

Configuration (environment): `SOVRA_DATABASE_URL` (app role), `SOVRA_SERVING_BIND_HOST`,
`SOVRA_SERVING_PORT` (the bounded front), `SOVRA_SERVING_HEALTH_PORT`,
`SOVRA_SERVING_ENGINE_PORT` (the engine, loopback only), `SOVRA_SERVING_API_KEY_REF`
(`openbao://...`), `SOVRA_SERVING_APPROVED_ROOTS`, `SOVRA_SERVING_RUN_DIR`,
`SOVRA_SERVING_MIN_VRAM_GB`, `SOVRA_OPENBAO_ADDR` / `SOVRA_OPENBAO_TOKEN`, and the local provider's
own `SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS` (the run directory must lie under one).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import threading
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "apps" / "api") not in sys.path:
    sys.path.insert(0, str(_ROOT / "apps" / "api"))

from packages.security.content_free_telemetry import TelemetryEvent  # noqa: E402

from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (  # noqa: E402
    ServingController,
    ServingHealth,
    ServingOutcome,
    ServingSettings,
    ServingStatus,
    StoreUnavailable,
)

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BLOCKED = 3
GIB = 1 << 30


class OpenBaoSecretSource:
    """Resolves the endpoint key reference with FTF-0202's OpenBao integration."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env

    def resolve(self, reference: str) -> str:
        from packages.litellm_client.secret_manager_integration import (
            OpenBaoConfig,
            resolve_secret_ref,
        )

        return resolve_secret_ref(reference, config=OpenBaoConfig.from_env(self._env))

    def deployment_key(self, reference: str, deployment_id: str) -> tuple[str, str]:
        """FTF-1006-P3a: a fresh key for ONE deployment, stored at
        `<host reference path>/deployments/<deployment id>` (same mount and field), after the
        host reference itself is read. The key reaches the engine only through its environment;
        it is never printed or recorded."""
        from packages.litellm_client.secret_manager_integration import (
            OpenBaoConfig,
            parse_secret_ref,
            store_secret_ref,
        )

        # the host reference must still be readable (FTF-1003-P2-F1: a field OpenBao does not hold
        # is BLOCKED `secret_unavailable` before anything is leased); its value is not used
        self.resolve(reference)
        host = parse_secret_ref(reference)
        key = secrets.token_urlsafe(32)
        stored = store_secret_ref(
            config=OpenBaoConfig.from_env(self._env),
            mount=host.mount,
            path=f"{host.path}/deployments/{uuid.UUID(deployment_id)}",
            field=host.field,
            value=key,
        )
        return stored, key

    def delete(self, reference: str) -> None:
        from packages.litellm_client.secret_manager_integration import (
            OpenBaoConfig,
            delete_secret_ref,
        )

        delete_secret_ref(reference, config=OpenBaoConfig.from_env(self._env))


def _uuid(value: str) -> uuid.UUID:
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise ValueError("ids must be canonical lowercase UUIDs")
    return parsed


# What an operator must know before serving (Control-plane ruling, FTF-1003-P3), shown by
# `serving start --help`.
SERVING_START_HELP = (
    "Start serving an approved model version behind the bounded serving front. "
    "Restrict ingress to the serving address to your declared clients with a network policy: "
    "/health/live and /health/ready answer without a key, and a client that reaches the "
    "address can hold the front's connection slots with slow requests. "
    "The front's bounds (request bytes, output tokens, duration, concurrency) hold at the "
    "serving address only: a local process on the host that holds the key can reach the "
    "engine directly on loopback. "
    "LoRA adapters: list the route names in `adapters` with `max_lora_rank`, and give each "
    "route its approved adapter model version id in `adapter_versions` (never a path); an "
    "adapter that is not approved for this project, or not of the served base, is refused. "
    "On Kubernetes (SOVRA_SERVING_PROVIDER=byoc_kubernetes) you pre-provision two objects in the "
    "namespace, and this command creates neither: the claim that holds the approved weights "
    "(SOVRA_SERVING_BYOC_WEIGHTS_CLAIM) and the Secret key that holds the endpoint key "
    "(SOVRA_SERVING_BYOC_KEY_SECRET, SOVRA_SERVING_BYOC_KEY_SECRET_KEY). Job admission "
    "admits exactly those two on the serving pod, the claim mounted read-only, and refuses any "
    "other volume or Secret reference; weights on the claim that differ from the approved "
    "artifact's digest are refused before the engine starts. "
    "SOVRA_SERVING_BYOC_PRIORITY_CLASS names the PriorityClass the serving pod runs in, so a "
    "cluster that ranks serving above training keeps it in place; unset, the pod names none."
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m workers.deploy")
    groups = parser.add_subparsers(dest="group", required=True)
    serving = groups.add_parser("serving").add_subparsers(dest="command", required=True)
    start = serving.add_parser("start", description=SERVING_START_HELP)
    start.set_defaults(starting=True, act=None)
    for command, act in (
        ("status", ServingController.status),
        ("stop", ServingController.stop),
        ("health", ServingController.observe_health),
    ):
        sub = serving.add_parser(command)
        sub.set_defaults(starting=False, act=act)
        sub.add_argument("--organization-id", required=True)
        sub.add_argument("--project-id", required=True)
        sub.add_argument("--deployment-id", required=True)
    start.add_argument("--organization-id", required=True)
    start.add_argument("--project-id", required=True)
    start.add_argument("--model-version-id", required=True)
    start.add_argument("--deployment-key", required=True)
    start.add_argument("--config", required=True)
    start.add_argument("--min-free-storage-gb", type=int, default=50)
    register = serving.add_parser("register")
    register.set_defaults(
        starting=False, act=None, gateway=True, registering=True, reconciling=False
    )
    unregister = serving.add_parser("unregister")
    unregister.set_defaults(
        starting=False, act=None, gateway=True, registering=False, reconciling=False
    )
    # FTF-1006-P3a-F1: one binding stuck in `registering`, or one whose model was left behind
    reconcile = serving.add_parser("reconcile")
    reconcile.set_defaults(
        starting=False, act=None, gateway=True, registering=False, reconciling=True
    )
    reconcile.add_argument("--binding-id", required=True)
    for sub in (register, unregister, reconcile):
        sub.add_argument("--organization-id", required=True)
        sub.add_argument("--project-id", required=True)
        sub.add_argument("--deployment-id", required=True)
    register.add_argument("--connection-id", required=True)
    register.add_argument("--alias", required=True)
    # FTF-1008-P2: stage a registered deployment as a candidate (never production adoption)
    stage = serving.add_parser("stage")
    stage.set_defaults(starting=False, act=None, staging=True, unstaging=False)
    stage.add_argument("--organization-id", required=True)
    stage.add_argument("--project-id", required=True)
    stage.add_argument("--deployment-id", required=True)
    stage.add_argument("--binding-id", required=True)
    unstage = serving.add_parser("unstage")
    unstage.set_defaults(starting=False, act=None, staging=True, unstaging=True)
    unstage.add_argument("--organization-id", required=True)
    unstage.add_argument("--project-id", required=True)
    unstage.add_argument("--staging-id", required=True)
    pod = serving.add_parser("pod")  # FTF-1003-P4: inside the BYOC serving Job's container
    pod.set_defaults(starting=False, act=None)
    pod.add_argument("--plan-part", action="append", required=True)
    return parser


def _answer(result: Any, store: Any, project_id: uuid.UUID) -> dict[str, object]:
    """The command's JSON answer. FTF-1006-P2: a `status` also says whether the deployment
    serves tool calls (`served` | `not_served` | `unknown`). FTF-1006-P2b-A1: read from the
    parser the deployment was compiled with, never from its model version's record."""
    body: dict[str, object] = result.to_dict()
    if isinstance(result, ServingStatus):
        lookup = getattr(store, "tool_calls", None)
        body["tool_calls"] = (
            lookup(project_id, uuid.UUID(result.deployment.id)) if callable(lookup) else "unknown"
        )
    return body


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True), flush=True)


def _event_to_stderr(event: TelemetryEvent) -> None:
    """FTF-0903 content-free events, one JSON line each on stderr (stdout stays the result)."""
    print(json.dumps({"event": event.kind, **event.fields}, sort_keys=True), file=sys.stderr)


def _serving_pod(plan_json: str, environ: Mapping[str, str]) -> int:
    """`serving pod`: the production pod entry. The pinned engine launcher and the installed
    engine's identity check are fixed here; nothing selects another engine."""
    from workers.deploy.adapters.vllm_adapter.serving_config_compiler import (
        validate_with_pinned_vllm,
    )
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import HttpEngineProbe
    from workers.deploy.serving_pod import (
        API_KEY_ENV,
        launch_pinned_engine,
        parse_plan,
        run_pod,
        write_termination_message,
    )

    try:
        plan = parse_plan(plan_json)
    except ValueError as exc:
        _print({"status": "USAGE_ERROR", "detail": type(exc).__name__})
        return EXIT_USAGE
    stop = threading.Event()
    # the pod's own process: SIGTERM (a deletion, the Job's deadline) and SIGINT stop it cleanly
    previous = {
        sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        return run_pod(
            plan,
            api_key=environ.get(API_KEY_ENV, ""),
            validate=validate_with_pinned_vllm,
            launch=launch_pinned_engine,
            probe=HttpEngineProbe(),
            stop=stop,
            run_dir=Path(environ.get("TMPDIR", "/tmp")) / "serving",  # noqa: S108 -- the pod's emptyDir
            events=_event_to_stderr,
            emit=_print,
            final=write_termination_message,
        )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class MissingSetting(ValueError):
    """A required declaration is not set: the usage answer names it (a name, never a value)."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} is not set")
        self.name = name


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "")
    if not value:
        raise MissingSetting(name)
    return value


def _usage_detail(exc: Exception) -> str:
    return f"{exc.name.lower()}_not_set" if isinstance(exc, MissingSetting) else type(exc).__name__


def _byoc(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    store: Any,
    controller_options: Mapping[str, Any] | None = None,
) -> int:
    """FTF-1003-P4: `serving start|status|stop` on the operator's Kubernetes namespace
    (SOVRA_SERVING_PROVIDER=byoc_kubernetes). The cluster access, the job identity key and the
    durable job lease store are FTF-0804's own (workers.training's swappable factories)."""
    from workers.deploy.byoc_serving import (
        POD_ENTRY,
        ByocServingController,
        ByocServingSettings,
        ServingKubernetesProvider,
    )
    from workers.training import __main__ as training
    from workers.training.byoc_kubernetes_provider import AdmissionPolicy

    if frozenset(("start", "status", "stop")).isdisjoint((args.command,)):
        _print({"status": "USAGE_ERROR", "detail": "command_not_offered_for_provider"})
        return EXIT_USAGE
    settings = ByocServingSettings.from_environment(environ)
    labels = [item for item in environ.get("SOVRA_SERVING_BYOC_JOB_LABELS", "").split(",") if item]
    policy = AdmissionPolicy(
        service_account=_required(environ, "SOVRA_SERVING_BYOC_SERVICE_ACCOUNT"),
        job_labels=training._job_labels(labels),
        probe_image=_required(environ, "SOVRA_SERVING_BYOC_PROBE_IMAGE"),
        allowed_egress=training._endpoint(_required(environ, "SOVRA_SERVING_BYOC_ALLOWED_EGRESS")),
        denied_egress=training._endpoint(_required(environ, "SOVRA_SERVING_BYOC_DENIED_EGRESS")),
        # the operator's declared claim and Secret key: the only two things admission lets the
        # serving pod carry beyond a training pod
        serving=settings.serving.allowance(),
    )
    namespace = _required(environ, "SOVRA_SERVING_BYOC_NAMESPACE")
    if store is None:
        from workers.deploy.serving_store_binding import SqlServingStore

        store = SqlServingStore.from_environment(
            environ, organization_id, request_id=f"serving-{uuid.uuid4()}"
        )
    tolerations = tuple(
        key for key in environ.get("SOVRA_SERVING_BYOC_GPU_TOLERATION_KEYS", "").split(",") if key
    )
    provider = ServingKubernetesProvider(
        serving=settings.serving,
        kubectl=training.KUBECTL_FACTORY(_required(environ, "SOVRA_SERVING_BYOC_CONTEXT")),
        organization_id=str(organization_id),
        project_id=str(project_id),
        namespace=namespace,
        admission=policy,
        job_leases=training.BYOC_JOB_LEASES(environ, organization_id),
        identity_key=training.BYOC_IDENTITY_KEY(environ),
        events=_event_to_stderr,
        **({"gpu_toleration_keys": tolerations} if tolerations else {}),
    )
    controller = ByocServingController(
        organization_id=organization_id,
        settings=settings,
        store=store,
        provider=provider,
        namespace=namespace,
        # the pod's command is the production entry; only a proof's harness passes another (a
        # test image holds no pinned engine), never the command line or the environment
        pod_entry=tuple((controller_options or {}).get("pod_entry", POD_ENTRY)),
        emit=_print,
    )
    result: ServingOutcome | ServingStatus
    if args.starting:
        loaded = json.loads(Path(args.config).read_text(encoding="utf-8"))
        if type(loaded) is not dict:
            raise ValueError("the serving configuration file must hold a JSON object")
        result = controller.start(
            project_id=project_id,
            model_version_id=_uuid(args.model_version_id),
            deployment_key=args.deployment_key,
            serving=loaded,
        )
    else:
        action = {"status": controller.status, "stop": controller.stop}[args.command]
        result = action(project_id, _uuid(args.deployment_id))
    _print(_answer(result, store, project_id))
    ok = not isinstance(result, ServingOutcome) or result.ok
    return EXIT_OK if ok else EXIT_BLOCKED


def _gateway_ports(
    environ: Mapping[str, str], organization_id: uuid.UUID, store: Any, policy: Any
) -> tuple[Any, Any, Any, Any, Any, Any, Any, Any]:
    """The registration store, secret resolver, capability check and gateway calls (register,
    unregister, the tool-call probe through the alias, and the verified removal)."""
    from packages.litellm_client.gateway_model_registration import (
        gateway_http,
        model_listed,
        register_model,
        remove_model,
        unregister_model,
    )
    from packages.litellm_client.litellm_registration_capability_detection import (
        default_capability_detection_policy,
        detect_registration_capability,
    )
    from packages.litellm_client.secret_manager_integration import OpenBaoConfig

    from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
        ToolCallCompatibility,
    )

    if store is None:
        from workers.deploy.gateway_registration_binding import SqlRegistrationStore

        store = SqlRegistrationStore.from_environment(
            environ, organization_id, request_id=f"gateway-{uuid.uuid4()}"
        )
    policy = policy or default_capability_detection_policy(name="litellm-model-registration")
    secrets_source = OpenBaoSecretSource(environ)

    def detect(base_url: str, reference: str) -> str:
        return detect_registration_capability(
            base_url=base_url,
            secret_ref=reference,
            secret_config=OpenBaoConfig.from_env(environ),
            policy=policy,
        ).state.value

    def gateway_register(**fields: Any) -> Any:
        return register_model(policy=policy, **fields)

    def gateway_unregister(**fields: Any) -> Any:
        return unregister_model(policy=policy, **fields)

    def gateway_probe(base_url: str, model: str, management_key: str) -> Any:
        return ToolCallCompatibility(http=gateway_http(policy)).check_gateway(
            base_url=base_url, model=model, api_key=management_key
        )

    def gateway_remove(**fields: Any) -> Any:
        return remove_model(policy=policy, **fields)

    def gateway_listed(**fields: Any) -> Any:
        return model_listed(policy=policy, **fields)

    return (
        store,
        secrets_source.resolve,
        detect,
        gateway_register,
        gateway_unregister,
        gateway_probe,
        gateway_remove,
        gateway_listed,
    )


def _gateway_command(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    options: Mapping[str, Any],
) -> int:
    """`serving register` / `unregister` / `reconcile`: one JSON answer, never a key."""
    from app.litellm.connection_crud import ConnectionNotFoundError
    from app.serving.gateway_alias_binding_store import GatewayAliasBindingError
    from app.serving.serving_deployment_store import ServingDeploymentError
    from workers.deploy import gateway_registration

    deployment_id = _uuid(args.deployment_id)
    (
        store,
        resolve,
        detect,
        gateway_register,
        gateway_unregister,
        gateway_probe,
        gateway_remove,
        gateway_listed,
    ) = _gateway_ports(environ, organization_id, options.get("store"), options.get("policy"))
    # a proof's harness may stand in for the secret backend or the gateway calls (never the
    # command line or the environment)
    resolve = options.get("resolve", resolve)
    detect = options.get("detect", detect)
    gateway_register = options.get("gateway_register", gateway_register)
    gateway_unregister = options.get("gateway_unregister", gateway_unregister)
    gateway_probe = options.get("gateway_probe", gateway_probe)
    gateway_remove = options.get("gateway_remove", gateway_remove)
    gateway_listed = options.get("gateway_listed", gateway_listed)
    try:
        if args.reconciling:
            store.deployment(project_id, deployment_id)  # another project's deployment is not found
            outcome = gateway_registration.reconcile(
                store=store,
                resolve=resolve,
                gateway_remove=gateway_remove,
                gateway_listed=gateway_listed,
                deployment_id=deployment_id,
                binding_id=_uuid(args.binding_id),
            )
            _print(outcome.to_dict())
            return EXIT_OK if outcome.ok else EXIT_BLOCKED
        if args.registering:
            outcome = gateway_registration.register(
                store=store,
                resolve=resolve,
                detect=detect,
                gateway_register=gateway_register,
                gateway_probe=gateway_probe,
                gateway_remove=gateway_remove,
                **(
                    {"engine_models": options["engine_models"]}
                    if "engine_models" in options
                    else {}
                ),
                project_id=project_id,
                deployment_id=deployment_id,
                connection_id=_uuid(args.connection_id),
                alias=args.alias,
            )
            _print(outcome.to_dict())
            return EXIT_OK if outcome.ok else EXIT_BLOCKED
        store.deployment(project_id, deployment_id)  # another project's deployment is not found
        outcomes = gateway_registration.unregister(
            store=store,
            resolve=resolve,
            gateway_unregister=gateway_unregister,
            gateway_remove=gateway_remove,
            gateway_listed=gateway_listed,
            deployment_id=deployment_id,
        )
    except (ServingDeploymentError, GatewayAliasBindingError) as exc:
        _print({"status": "BLOCKED", "code": str(exc)})
        return EXIT_BLOCKED
    except ConnectionNotFoundError:
        _print({"status": "BLOCKED", "code": "connection_not_found"})
        return EXIT_BLOCKED
    _print({"status": "UNREGISTERED", "bindings": [o.to_dict() for o in outcomes]})
    return EXIT_OK if all(o.ok for o in outcomes) else EXIT_BLOCKED


def _approved_roots(environ: Mapping[str, str]) -> tuple[Path, ...]:
    """The serving approved roots when configured (absolute paths only), for an adapter's gate."""
    raw = environ.get("SOVRA_SERVING_APPROVED_ROOTS", "")
    roots = tuple(Path(p) for p in raw.split(os.pathsep) if p)
    return roots if all(root.is_absolute() for root in roots) else ()


def _staging_command(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    options: Mapping[str, Any],
) -> int:
    """`serving stage` / `serving unstage` (FTF-1008-P2): one JSON answer, never a key."""
    import secrets as _secrets

    from packages.litellm_client.gateway_model_registration import gateway_http
    from packages.litellm_client.litellm_registration_capability_detection import (
        default_capability_detection_policy,
    )

    from app.litellm.connection_crud import ConnectionNotFoundError
    from app.serving.deployment_staging_store import DeploymentStagingError
    from app.serving.serving_deployment_store import ServingDeploymentError
    from workers.deploy import staging_deployment
    from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
        ToolCallCompatibility,
    )
    from workers.deploy.gateway_registration import served_model_name

    store = options.get("staging_store")
    if store is None:
        from workers.deploy.staging_deployment_binding import SqlStagingStore

        store = SqlStagingStore.from_environment(
            environ,
            organization_id,
            request_id=f"staging-{uuid.uuid4()}",
            approved_roots=_approved_roots(environ),
        )
    policy = options.get("policy") or default_capability_detection_policy(
        name="litellm-model-registration"
    )
    http = gateway_http(policy)

    def gateway_chat(base_url: str, model: str, api_key: str, nonce: str) -> Any:
        from workers.deploy.staging_deployment_binding import gateway_http_with_headers

        return staging_deployment.gateway_chat(
            gateway_http_with_headers(policy), base_url, model, api_key, nonce
        )

    def gateway_route(base_url: str, model: str, management_key: str) -> Any:
        from workers.deploy.staging_deployment_binding import gateway_http_with_headers

        return staging_deployment.gateway_route(
            gateway_http_with_headers(policy), base_url, model, management_key
        )

    def gateway_probe(base_url: str, model: str, management_key: str) -> Any:
        return staging_deployment.probe_gateway(
            ToolCallCompatibility, http, base_url, model, management_key
        )

    # a proof's harness may stand in for the secret backend or the gateway calls (never the
    # command line or the environment)
    resolve = options.get("resolve") or OpenBaoSecretSource(environ).resolve
    try:
        if args.unstaging:
            outcome = staging_deployment.unstage(
                store=store,
                project_id=project_id,
                staging_id=_uuid(args.staging_id),
                interrupt_after=options.get(
                    "staging_interrupt_after", staging_deployment.STAGE_INTERRUPT_AFTER
                ),
            )
        else:
            outcome = staging_deployment.stage_candidate(
                store=store,
                resolve=resolve,
                engine_models=options.get("engine_models", served_model_name),
                gateway_chat=options.get("gateway_chat", gateway_chat),
                gateway_route=options.get("gateway_route", gateway_route),
                gateway_probe=options.get("gateway_probe", gateway_probe),
                project_id=project_id,
                deployment_id=_uuid(args.deployment_id),
                binding_id=_uuid(args.binding_id),
                nonce=_secrets.token_hex(16),
            )
    except (ServingDeploymentError, DeploymentStagingError) as exc:
        _print({"status": "BLOCKED", "code": str(exc)})
        return EXIT_BLOCKED
    except ConnectionNotFoundError:
        _print({"status": "BLOCKED", "code": "connection_not_found"})
        return EXIT_BLOCKED
    _print(outcome.to_dict())
    return EXIT_OK if outcome.ok else EXIT_BLOCKED


def _closed_by_stop(result: Any) -> bool:
    """A stop that left the deployment terminated -- whatever closed it (a clean stop, or a
    controller found gone): it serves nothing now, so its gateway bindings go."""
    return (
        isinstance(result, ServingOutcome)
        and result.deployment is not None
        and result.deployment.state == "terminated"
    )


def _ended_deployment(result: Any) -> uuid.UUID | None:
    """The deployment a result left terminated (FTF-1006-P3a-F1), or None."""
    return uuid.UUID(str(result.deployment.id)) if _closed_by_stop(result) else None


def _unregister_after_stop(
    environ: Mapping[str, str],
    organization_id: uuid.UUID,
    deployment_id: uuid.UUID,
    options: Mapping[str, Any],
) -> list[dict[str, object]]:
    """`serving stop`, best effort: the stop's own result never depends on the gateway."""
    from workers.deploy import gateway_registration

    try:
        store, resolve, _, _, gateway_unregister, _, gateway_remove, gateway_listed = (
            _gateway_ports(environ, organization_id, options.get("store"), options.get("policy"))
        )
        resolve = options.get("resolve", resolve)
        gateway_unregister = options.get("gateway_unregister", gateway_unregister)
        gateway_remove = options.get("gateway_remove", gateway_remove)
        gateway_listed = options.get("gateway_listed", gateway_listed)
        return [
            o.to_dict()
            for o in gateway_registration.unregister(
                store=store,
                resolve=resolve,
                gateway_unregister=gateway_unregister,
                gateway_remove=gateway_remove,
                gateway_listed=gateway_listed,
                deployment_id=deployment_id,
            )
        ]
    except Exception:  # noqa: BLE001 -- a gateway or store problem never fails the stop
        return [{"status": "FAILED", "code": "gateway_unregister_failed"}]


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    host: Any = None,
    lease_store: Any = None,
    store: Any = None,
    secrets_source: Any = None,
    object_store: Any = None,
    controller_options: Mapping[str, Any] | None = None,
    termination_facts: Any = None,
    gateway_options: Mapping[str, Any] | None = None,
) -> int:
    """Every command answers one typed JSON result: a database that cannot be reached is BLOCKED
    `store_unavailable` (exit 3), never a driver traceback."""
    from sqlalchemy.exc import InterfaceError, OperationalError

    try:
        return _main(
            argv,
            env,
            host=host,
            lease_store=lease_store,
            store=store,
            secrets_source=secrets_source,
            object_store=object_store,
            controller_options=controller_options,
            termination_facts=termination_facts,
            gateway_options=gateway_options or {},
        )
    except (StoreUnavailable, OperationalError, InterfaceError):
        _print({"status": "BLOCKED", "code": "store_unavailable"})
        return EXIT_BLOCKED


def _restore_hold(environ: Mapping[str, str], organization_id: uuid.UUID) -> dict[str, Any] | None:
    """The typed BLOCKED result while the organisation holds a restore hold (or the hold cannot be
    read), else None (FTF-1603-P1)."""
    api = str(Path(__file__).resolve().parents[2] / "apps" / "api")
    if api not in sys.path:
        sys.path.insert(0, api)
    from app.operations import effect_gate

    return effect_gate.restore_hold_block(environ, organization_id)


def _main(
    argv: Sequence[str] | None,
    env: Mapping[str, str] | None,
    *,
    host: Any,
    lease_store: Any,
    store: Any,
    secrets_source: Any,
    object_store: Any,
    controller_options: Mapping[str, Any] | None,
    termination_facts: Any,
    gateway_options: Mapping[str, Any],
) -> int:
    environ = os.environ if env is None else env
    try:
        args = _parser().parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    plan_parts = vars(args).get("plan_part")  # only the `pod` subcommand has it
    if plan_parts is not None:
        return _serving_pod("".join(plan_parts), environ)
    try:
        organization_id = _uuid(args.organization_id)
        project_id = _uuid(args.project_id)
        if (
            args.starting
            or vars(args).get("registering")
            or (vars(args).get("staging") and not args.unstaging)
        ):
            # FTF-1603-P1: a restored system serves and registers nothing until its hold is released
            held = _restore_hold(environ, organization_id)
            if held is not None:
                _print(held)
                return EXIT_BLOCKED
        if vars(args).get("gateway"):
            return _gateway_command(args, environ, organization_id, project_id, gateway_options)
        if vars(args).get("staging"):
            return _staging_command(args, environ, organization_id, project_id, gateway_options)
        if environ.get("SOVRA_SERVING_PROVIDER", "local_nvidia") == "byoc_kubernetes":
            return _byoc(args, environ, organization_id, project_id, store, controller_options)
        settings = ServingSettings.from_environment(environ)
        request_id = f"serving-{uuid.uuid4()}"
        if store is None:
            from workers.deploy.serving_store_binding import SqlServingStore

            # FTF-0716: a factory package is approved only from its copy under these roots
            store = SqlServingStore.from_environment(
                environ,
                organization_id,
                request_id=request_id,
                approved_roots=settings.approved_roots,
            )
        if lease_store is None:
            from workers.training.device_lease_binding import SqlLeaseStore

            lease_store = SqlLeaseStore.from_environment(
                environ, organization_id, request_id=request_id
            )
        if termination_facts is None:
            # FTF-0802-F1: what the provider's kill-and-verify release reads (recorded trainers,
            # the reap-due clock) from the same database.
            from workers.training.heartbeat_binding import SqlTrainerFacts

            termination_facts = SqlTrainerFacts.from_environment(
                environ, organization_id, request_id=request_id
            )
        from workers.training.local_nvidia_provider import ApprovedLocalPaths, LocalNvidiaProvider
        from workers.training.object_store_probe import probe_from_environment

        provider = LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=str(settings.run_dir),
            min_free_storage_bytes=getattr(args, "min_free_storage_gb", 1) * GIB,
            object_store=object_store
            if object_store is not None
            else probe_from_environment(environ),
            host=host,
            lease_store=lease_store,
            termination_facts=termination_facts,
        )
        serving: dict[str, object] = {}
        if args.starting:
            model_version_id = _uuid(args.model_version_id)
            loaded = json.loads(Path(args.config).read_text(encoding="utf-8"))
            if type(loaded) is not dict:
                raise ValueError("the serving configuration file must hold a JSON object")
            serving = loaded
        else:
            deployment_id = _uuid(args.deployment_id)
    except (ValueError, OSError) as exc:
        _print({"status": "USAGE_ERROR", "detail": _usage_detail(exc)})
        return EXIT_USAGE

    controller = ServingController(
        organization_id=organization_id,
        settings=settings,
        store=store,
        secrets_source=secrets_source or OpenBaoSecretSource(environ),
        provider=provider,
        emit=_print,
        events=_event_to_stderr,
        **dict(controller_options or {}),
    )
    result: ServingOutcome | ServingStatus | ServingHealth
    if args.starting:
        previous = {}
        if threading.current_thread() is threading.main_thread():
            previous = {
                sig: signal.signal(sig, lambda *_: controller.request_stop())
                for sig in (signal.SIGTERM, signal.SIGINT)
            }
        try:
            result = controller.start(
                project_id=project_id,
                model_version_id=model_version_id,
                deployment_key=args.deployment_key,
                serving=serving,
            )
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    else:
        result = args.act(controller, project_id, deployment_id)
    answer = _answer(result, store, project_id)
    if args.act is ServingController.stop and _closed_by_stop(result):
        answer["gateway"] = _unregister_after_stop(
            environ, organization_id, deployment_id, gateway_options
        )
    elif args.starting and (ended := _ended_deployment(result)) is not None:
        # FTF-1006-P3a-F1: `serving start` ends its own deployment too (the engine exited, the
        # startup timed out, a signal stopped it): the same best-effort unregister as a stop
        answer["gateway"] = _unregister_after_stop(environ, organization_id, ended, gateway_options)
    _print(answer)
    ok = not isinstance(result, ServingOutcome) or result.ok
    return EXIT_OK if ok else EXIT_BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
