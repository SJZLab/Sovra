"""Training worker entry (`python -m workers.training <command>`).

`validate-environment` is the worker's preflight (FTF-0705, Section 19 "Validation checks"): it
runs `validate_nvidia_environment` against the real machine, prints the typed result as one JSON
object and exits 0 for SUPPORTED, 3 for BLOCKED and 2 for a usage error. A worker that is not
SUPPORTED must not accept a training job; the exit code is how its supervisor knows.

Requirements come from the model's Section 13 `TrainingCapability` (`--min-gpu-vram-gb`,
`--precision`), the job's storage need (`--min-free-storage-gb`) and the worker's configuration:
`SOVRA_TRAINING_WORK_DIR` (or `--work-dir`) and the `SOVRA_STORAGE_S3_*` /
`SOVRA_TRAINING_OBJECT_STORE_BUCKET` variables read by `object_store_probe.probe_from_environment`.
Secrets are never printed.

`compute-inventory` is the local_nvidia ComputeProvider's `validate()` (FTF-0803, Section 18-19):
the work directory must resolve inside a root approved by `SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS`
(path-separator list), then the real machine is probed. It prints the typed `ComputeInventory` or
`ProviderBlocked` as one JSON object and exits 0 for AVAILABLE, 3 for BLOCKED (an unapproved path
included) and 2 for a usage error.

`device-lease provision|status|terminate` is the same provider's durable, exclusive device lease
(FTF-0803-P2, Section 18 `provision` / `get_status` / `terminate`): it needs `--organization-id`
and the app-role `SOVRA_DATABASE_URL`, prints the typed `ComputeLease` / `ComputeStatus` /
`TerminationResult` (or the `ProviderBlocked` / `LeaseRefused`) as one JSON object and exits 0 when
the operation succeeded, 3 when it was blocked or refused, and 2 for a usage error. `status` and
`terminate` never probe the GPU.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from workers.training.local_nvidia_provider import (
    ApprovedLocalPaths,
    ComputeInventory,
    ComputeLease,
    ComputeRequest,
    ComputeStatus,
    LeaseStore,
    LocalNvidiaProvider,
    TerminationResult,
)
from workers.training.nvidia_environment_validation import (
    EnvironmentRequirements,
    HostAccess,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.object_store_probe import probe_from_environment

__all__ = ["EXIT_BLOCKED", "EXIT_SUPPORTED", "EXIT_USAGE", "main"]

EXIT_SUPPORTED = 0
EXIT_USAGE = 2
EXIT_BLOCKED = 3
GIB = 1024**3
_REQUIRES_BF16 = {"bf16": True, "fp16": False}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m workers.training")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate-environment", help="probe this machine's NVIDIA training environment"
    )
    validate.add_argument("--min-gpu-vram-gb", type=int, required=True)
    validate.add_argument("--precision", choices=("bf16", "fp16"), required=True)
    validate.add_argument("--min-free-storage-gb", type=int, required=True)
    validate.add_argument("--work-dir", default=None)
    validate.add_argument("--allow-development-host", action="store_true")
    inventory = commands.add_parser(
        "compute-inventory", help="the local_nvidia provider's real GPU inventory"
    )
    inventory.add_argument("--min-free-storage-gb", type=int, required=True)
    inventory.add_argument("--work-dir", default=None)
    inventory.add_argument("--allow-development-host", action="store_true")
    inventory.set_defaults(handler=_compute_inventory)
    lease = commands.add_parser(
        "device-lease", help="the local_nvidia provider's durable, exclusive device lease"
    )
    lease_ops = lease.add_subparsers(dest="lease_command", required=True)
    provision = lease_ops.add_parser("provision", help="lease one qualified GPU for a holder")
    provision.add_argument("--organization-id", required=True)
    provision.add_argument("--holder-ref", required=True)
    provision.add_argument("--min-vram-gb", type=int, required=True)
    provision.add_argument("--min-free-storage-gb", type=int, required=True)
    provision.add_argument("--work-dir", default=None)
    provision.add_argument("--allow-development-host", action="store_true")
    provision.set_defaults(lease_run=_lease_provision)
    for name, text, run in (
        ("status", "read a lease", _lease_status),
        ("terminate", "release a lease", _lease_terminate),
    ):
        op = lease_ops.add_parser(name, help=text)
        op.add_argument("--organization-id", required=True)
        op.add_argument("--lease-id", required=True)
        op.set_defaults(lease_run=run)
    lease.set_defaults(handler=_device_lease)
    return parser


def _sql_lease_store(environ: Mapping[str, str], organization_id: uuid.UUID) -> LeaseStore:
    """The durable store, built only for the lease commands: it needs `apps/api` importable."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.device_lease_binding import SqlLeaseStore

    return SqlLeaseStore.from_environment(
        environ, organization_id, request_id=f"device-lease-{uuid.uuid4()}"
    )


def _lease_provision(provider: LocalNvidiaProvider, args: argparse.Namespace) -> object:
    request = ComputeRequest(holder_ref=args.holder_ref, min_vram_bytes=args.min_vram_gb * GIB)
    return asyncio.run(provider.provision(request))


def _lease_status(provider: LocalNvidiaProvider, args: argparse.Namespace) -> object:
    return asyncio.run(provider.get_status(args.lease_id))


def _lease_terminate(provider: LocalNvidiaProvider, args: argparse.Namespace) -> object:
    return asyncio.run(provider.terminate(args.lease_id))


def _device_lease(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    host: HostAccess | None,
    lease_store: LeaseStore | None = None,
) -> int:
    probes_machine = args.lease_run is _lease_provision
    try:
        organization_id = uuid.UUID(args.organization_id)
        if str(organization_id) != args.organization_id:
            raise ValueError("organization id must be a canonical lowercase UUID")
        store = lease_store or _sql_lease_store(environ, organization_id)
        provider = LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=(args.work_dir if probes_machine else None)
            or environ.get("SOVRA_TRAINING_WORK_DIR", ""),
            min_free_storage_bytes=(args.min_free_storage_gb * GIB) if probes_machine else 1,
            object_store=probe_from_environment(environ) if probes_machine else None,
            allow_development_host=probes_machine and args.allow_development_host,
            host=host,
            lease_store=store,
        )
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    result = args.lease_run(provider, args)
    print(json.dumps(result.to_dict(), sort_keys=True))  # type: ignore[attr-defined]
    ok = isinstance(result, ComputeLease | ComputeStatus | TerminationResult)
    return EXIT_SUPPORTED if ok else EXIT_BLOCKED


def _compute_inventory(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    try:
        provider = LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", ""),
            min_free_storage_bytes=args.min_free_storage_gb * GIB,
            object_store=probe_from_environment(environ),
            allow_development_host=args.allow_development_host,
            host=host,
        )
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    result = asyncio.run(provider.validate())
    print(json.dumps(result.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if isinstance(result, ComputeInventory) else EXIT_BLOCKED


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    host: HostAccess | None = None,
    lease_store: LeaseStore | None = None,
) -> int:
    environ = os.environ if env is None else env
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_SUPPORTED
    handler = getattr(args, "handler", None)
    if handler is _device_lease:
        return _device_lease(args, environ, host, lease_store)
    if handler is not None:
        return int(handler(args, environ, host))
    work_dir = args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", "")
    try:
        requirements = EnvironmentRequirements(
            min_gpu_vram_gb=args.min_gpu_vram_gb,
            require_bf16=_REQUIRES_BF16[args.precision],
            storage_path=work_dir,
            min_free_storage_bytes=args.min_free_storage_gb * GIB,
            object_store=probe_from_environment(environ),
            allow_development_host=args.allow_development_host,
        )
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    result = validate_nvidia_environment(requirements, host)
    print(json.dumps(result.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if isinstance(result, SupportedNvidiaProfile) else EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
