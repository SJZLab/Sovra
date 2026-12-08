"""Operator entry for the vLLM serving controller (FTF-1003-P2): the live caller.

    python -m workers.deploy serving start  --organization-id O --project-id P \\
        --model-version-id M --deployment-key K --config serving.json [--min-free-storage-gb N]
    python -m workers.deploy serving status --organization-id O --project-id P --deployment-id D
    python -m workers.deploy serving stop   --organization-id O --project-id P --deployment-id D
    python -m workers.deploy serving health --organization-id O --project-id P --deployment-id D

`start` runs the deployment in the FOREGROUND (run it under the host's process manager): it prints
one JSON line per lifecycle event (`starting`, `ready`, `unknown`, `failed`, `terminated`) and a
final JSON result, and returns on stop (SIGTERM/SIGINT, or `serving stop`) or failure. While it
supervises, the controller's own `/health/ready` (on SOVRA_SERVING_HEALTH_PORT) is 200 only while
the latest full readiness probe succeeded within one probe round: the probe interval plus the
probe's own bound of 50 s (5 requests x 10 s); a failing probe ends readiness at once, a hung one
within that bound. The other commands print one JSON object. Exit codes: 0 ok
(started-and-stopped cleanly, status, health answered), 3 blocked / refused / failed (a database
that cannot be reached is BLOCKED `store_unavailable`), 2 usage.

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
    "engine directly on loopback."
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
    return parser


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True), flush=True)


def _event_to_stderr(event: TelemetryEvent) -> None:
    """FTF-0903 content-free events, one JSON line each on stderr (stdout stays the result)."""
    print(json.dumps({"event": event.kind, **event.fields}, sort_keys=True), file=sys.stderr)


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
        )
    except (StoreUnavailable, OperationalError, InterfaceError):
        _print({"status": "BLOCKED", "code": "store_unavailable"})
        return EXIT_BLOCKED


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
) -> int:
    environ = os.environ if env is None else env
    try:
        args = _parser().parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    try:
        organization_id = _uuid(args.organization_id)
        project_id = _uuid(args.project_id)
        settings = ServingSettings.from_environment(environ)
        request_id = f"serving-{uuid.uuid4()}"
        if store is None:
            from workers.deploy.serving_store_binding import SqlServingStore

            store = SqlServingStore.from_environment(
                environ, organization_id, request_id=request_id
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
        _print({"status": "USAGE_ERROR", "detail": type(exc).__name__})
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
    _print(result.to_dict())
    ok = not isinstance(result, ServingOutcome) or result.ok
    return EXIT_OK if ok else EXIT_BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
