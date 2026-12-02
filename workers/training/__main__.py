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

`compute-estimate` is the same provider's Section 18 `estimate` (FTF-0806): it reads the training
experiment, the project's budget policy and the dated cost profile from the database
(`compute_estimate_binding`, app-role `SOVRA_DATABASE_URL`), probes the real machine, and prints the
typed `ComputeEstimate` (always `kind: estimate`) or `BlockedEstimate`. `--declared-facts` is an
optional JSON file with the facts no store records yet: `model` (FTF-0702 `ModelFacts`),
`train_record_count` and a measured `throughput`; each one that is absent leaves its part of the
estimate `unknown`. Exit 0 for an estimate, 3 for BLOCKED and 2 for a usage error.

FTF-0702-P2 records the AUTO inputs the API reads (through the same app-role, tenant-scoped
database path as the device lease; `apps/api` is put on the path for these commands only):

- `validate-environment ... --record-organization-id <org>` also stores the result (SUPPORTED, or
  BLOCKED with the failed probe) for that organization with this worker's identity
  (`SOVRA_TRAINING_WORKER_ID`, required with the flag). The exit code is unchanged (0 / 3).
- `record-auto-inputs` verifies the approved base artifact (FTF-0706), derives and stores its model
  facts, and stores the FTF-0510 token statistics of the locked split manifest's train records
  (`--train-records`: JSON lines `{"record_id", "messages", "metadata"}`, each checked against the
  frozen manifest). Object store: the `SOVRA_STORAGE_S3_*` variables plus `--artifact-bucket` and
  `--tenant-key-prefix`. Exit 0 when recorded, 3 when refused (`{"status": "REFUSED", "code"}`),
  2 for a usage error.
- `preflight-calibration` (FTF-0703-P2) validates this machine, verifies the experiment's base
  artifact, runs one real timed preflight of the stored config on `--device-index` and records the
  measured tokens per second (`preflight_calibration_recording`). Exit 0 when recorded, 3 for a
  typed refusal (BLOCKED_EXTERNAL when there is no NVIDIA GPU), 2 for a usage error.

`provisioning-security admit` is the job-admission stage for a Kubernetes namespace (FTF-0805,
Section 20): through the real `kubectl` bound to `--context`, it validates the namespace's live
security controls and launches the denial probes (`provisioning_security_policies`). It prints the
typed `ProvisioningAdmitted` (carrying the admitted job pod manifest, the only grant) or
`ProvisioningBlocked` (every missing, weak or unproven control, and no manifest) as one JSON object,
optionally also writes it to `--evidence-out`, and exits 0 when admitted, 3 when blocked and 2 for a
usage error.

`byoc-kubernetes validate|submit|status|logs|cancel` is the byoc_kubernetes ComputeProvider
(FTF-0804, Sections 18 and 20): bound by `--context`, `--namespace`, `--organization-id` and
`--project-id` to one tenant's namespace of a customer cluster. `submit` runs FTF-0805's admission
first (the same flags as `provisioning-security admit`) and creates the Kubernetes Job only when
the namespace is ADMITTED; `status`, `logs` and `cancel` find the job by `--lease-id` within that
tenant only. `validate` reports the cluster, the namespace and the GPU node pool (FTF-0804-P2);
`--gpu-toleration-key` (repeatable, default `nvidia.com/gpu`) names the taint keys a GPU job may
tolerate. Each prints the typed result as one JSON object and exits 0 when the operation succeeded,
3 when it was blocked or refused and 2 for a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packages.security.content_free_telemetry import TelemetryEvent

from workers.training.auto_config_rule_engine import ModelFacts
from workers.training.byoc_kubernetes_provider import (
    AdmissionPolicy,
    BYOCKubernetesProvider,
    JobLeaseStore,
    KubernetesJobBlocked,
    KubernetesJobRefused,
    KubernetesJobRequest,
)
from workers.training.compute_estimation import (
    BlockedEstimate,
    ComputeEstimate,
    EstimateRequest,
    ThroughputObservation,
)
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
from workers.training.provisioning_security_policies import (
    Endpoint,
    Kubectl,
    ProvisioningAdmitted,
    ProvisioningTarget,
    SubprocessKubectl,
    admit_provisioning,
    validate_cluster_controls,
)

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
    validate.add_argument("--record-organization-id", default=None)
    record = commands.add_parser(
        "record-auto-inputs", help="record the AUTO model facts and token statistics"
    )
    for flag in (
        "--organization-id",
        "--project-id",
        "--artifact-id",
        "--split-manifest-id",
        "--train-records",
        "--artifact-bucket",
        "--tenant-key-prefix",
    ):
        record.add_argument(flag, required=True)
    record.add_argument("--work-dir", default=None)
    record.set_defaults(handler=_record_auto_inputs)
    calibrate = commands.add_parser(
        "preflight-calibration",
        help="measure and record a real preflight of one stored experiment on one GPU",
    )
    for flag in (
        "--organization-id",
        "--project-id",
        "--experiment-id",
        "--artifact-bucket",
        "--tenant-key-prefix",
    ):
        calibrate.add_argument(flag, required=True)
    calibrate.add_argument("--device-index", type=int, required=True)
    calibrate.add_argument("--min-gpu-vram-gb", type=int, required=True)
    calibrate.add_argument("--min-free-storage-gb", type=int, required=True)
    calibrate.add_argument("--work-dir", default=None)
    calibrate.add_argument("--allow-development-host", action="store_true")
    calibrate.set_defaults(handler=_preflight_calibration)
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

    estimate = commands.add_parser(
        "compute-estimate", help="the local_nvidia provider's estimate for one training experiment"
    )
    for flag in ("--organization-id", "--project-id", "--experiment-id", "--cost-profile-id"):
        estimate.add_argument(flag, required=True)
    estimate.add_argument("--device-uuid", required=True)
    estimate.add_argument("--min-free-storage-gb", type=int, required=True)
    estimate.add_argument("--work-dir", default=None)
    estimate.add_argument("--allow-development-host", action="store_true")
    estimate.add_argument("--declared-facts", default=None)
    estimate.set_defaults(handler=_compute_estimate)

    security = commands.add_parser(
        "provisioning-security", help="prove a Kubernetes namespace's live security controls"
    )
    security_ops = security.add_subparsers(dest="security_command", required=True)
    admit = security_ops.add_parser("admit", help="validate, probe and admit (or block) a job")
    admit.add_argument("--context", required=True)
    admit.add_argument("--namespace", required=True)
    admit.add_argument("--service-account", required=True)
    admit.add_argument("--job-label", action="append", required=True, metavar="KEY=VALUE")
    admit.add_argument("--job-image", required=True)
    admit.add_argument("--probe-image", required=True)
    admit.add_argument("--allowed-egress", required=True, metavar="HOST:PORT")
    admit.add_argument("--denied-egress", required=True, metavar="HOST:PORT")
    admit.add_argument("--gpu-count", type=int, default=1)
    admit.add_argument("--writable-root-filesystem", action="store_true")
    admit.add_argument("--evidence-out", default=None)
    security.set_defaults(handler=_provisioning_security)

    byoc = commands.add_parser(
        "byoc-kubernetes", help="the byoc_kubernetes provider: one tenant's Kubernetes jobs"
    )
    byoc_ops = byoc.add_subparsers(dest="byoc_command", required=True)
    byoc_validate = byoc_ops.add_parser(
        "validate", help="the cluster, the tenant's namespace and the GPU node pool, live"
    )
    _byoc_scope(byoc_validate)
    _byoc_policy(byoc_validate)
    byoc_validate.set_defaults(byoc_run=_byoc_validate)
    byoc_estimate = byoc_ops.add_parser(
        "estimate", help="FTF-0806's estimate for one experiment on the live GPU node pool"
    )
    _byoc_scope(byoc_estimate)
    for flag in ("--experiment-id", "--cost-profile-id"):
        byoc_estimate.add_argument(flag, required=True)
    byoc_estimate.add_argument("--gpu-count", type=int, required=True)
    byoc_estimate.add_argument("--declared-facts", default=None)
    byoc_estimate.set_defaults(byoc_run=_byoc_estimate)
    submit = byoc_ops.add_parser("submit", help="admit the namespace, then submit one job")
    _byoc_scope(submit)
    _byoc_policy(submit)
    submit.add_argument("--holder-ref", required=True)
    submit.add_argument("--image", required=True)
    submit.add_argument("--command-json", required=True, metavar="JSON_ARRAY")
    submit.add_argument("--cpu-millicores", type=int, required=True)
    submit.add_argument("--memory-mib", type=int, required=True)
    submit.add_argument("--ephemeral-storage-mib", type=int, required=True)
    submit.add_argument("--gpu-count", type=int, required=True)
    submit.add_argument("--active-deadline-seconds", type=int, required=True)
    submit.add_argument("--evidence-out", default=None)
    submit.set_defaults(byoc_run=_byoc_submit)
    for byoc_name, byoc_text, byoc_run in (
        ("status", "read a job's real state", _byoc_status),
        ("logs", "read a job's bounded log", _byoc_logs),
        ("cancel", "delete a job and verify nothing of it remains", _byoc_cancel),
    ):
        byoc_op = byoc_ops.add_parser(byoc_name, help=byoc_text)
        _byoc_scope(byoc_op)
        byoc_op.add_argument("--lease-id", required=True)
        if byoc_run is _byoc_logs:
            byoc_op.add_argument("--limit-bytes", type=int, default=65536)
        byoc_op.set_defaults(byoc_run=byoc_run)
    byoc.set_defaults(handler=_byoc_kubernetes)
    return parser


def _byoc_scope(op: argparse.ArgumentParser) -> None:
    for flag in ("--context", "--namespace", "--organization-id", "--project-id"):
        op.add_argument(flag, required=True)
    op.add_argument("--gpu-toleration-key", action="append", default=None, metavar="TAINT_KEY")


def _byoc_policy(op: argparse.ArgumentParser) -> None:
    """The admission policy: `submit` admits with it, `validate` checks its controls read-only."""
    op.add_argument("--service-account", required=True)
    op.add_argument("--job-label", action="append", required=True, metavar="KEY=VALUE")
    op.add_argument("--probe-image", required=True)
    op.add_argument("--allowed-egress", required=True, metavar="HOST:PORT")
    op.add_argument("--denied-egress", required=True, metavar="HOST:PORT")


def _endpoint(text: str) -> Endpoint:
    host, sep, port = text.rpartition(":")
    if not sep or not port.isdigit():
        raise ValueError("an egress endpoint must be HOST:PORT")
    return Endpoint(host, int(port))


# The Kubernetes access the admission stage uses; the task test swaps it for a scripted double.
KUBECTL_FACTORY: Callable[[str], Kubectl] = SubprocessKubectl
# FTF-0805's read-only control check `byoc-kubernetes validate` runs; the task test swaps it too.
BYOC_CONTROLS: Callable[..., object] = validate_cluster_controls


def _provisioning_security(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    try:
        labels = dict(item.split("=", 1) for item in args.job_label if "=" in item)
        if len(labels) != len(args.job_label):
            raise ValueError("every --job-label must be KEY=VALUE, each key once")
        target = ProvisioningTarget(
            namespace=args.namespace,
            service_account=args.service_account,
            job_labels=labels,
            job_image=args.job_image,
            probe_image=args.probe_image,
            allowed_egress=_endpoint(args.allowed_egress),
            denied_egress=_endpoint(args.denied_egress),
            gpu_count=args.gpu_count,
            read_only_root_filesystem=not args.writable_root_filesystem,
        )
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    result = admit_provisioning(target, KUBECTL_FACTORY(args.context))
    text = json.dumps(result.to_dict(), sort_keys=True)
    print(text)
    if args.evidence_out:
        Path(args.evidence_out).write_text(text + "\n", encoding="utf-8")
    return EXIT_SUPPORTED if isinstance(result, ProvisioningAdmitted) else EXIT_BLOCKED


def _job_labels(items: Sequence[str]) -> dict[str, str]:
    labels = dict(item.split("=", 1) for item in items if "=" in item)
    if len(labels) != len(items):
        raise ValueError("every --job-label must be KEY=VALUE, each key once")
    return labels


def _byoc_submit(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    command = json.loads(args.command_json)
    if not isinstance(command, list) or not all(isinstance(a, str) for a in command):
        raise ValueError("--command-json must be a JSON array of strings")
    request = KubernetesJobRequest(
        holder_ref=args.holder_ref,
        image=args.image,
        command=tuple(command),
        cpu_millicores=args.cpu_millicores,
        memory_mib=args.memory_mib,
        ephemeral_storage_mib=args.ephemeral_storage_mib,
        gpu_count=args.gpu_count,
        active_deadline_seconds=args.active_deadline_seconds,
    )
    return asyncio.run(provider.provision(request))


def _byoc_validate(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    return asyncio.run(provider.validate())


def _byoc_estimate(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    """The experiment's config, the project's budget policy and the dated cost profile are read
    under the provider's own organization (row-level security), never another tenant's."""
    model, count, throughput = _declared_facts(args.declared_facts)
    stored = _stored_inputs_loader(environ)(
        _canonical_uuid(args.organization_id),
        project_id=_canonical_uuid(args.project_id),
        experiment_id=_canonical_uuid(args.experiment_id),
        cost_profile_id=_canonical_uuid(args.cost_profile_id),
    )
    request = EstimateRequest(
        device_uuid="",
        config=stored.config,
        rate_profile=stored.rate_profile,
        budget=stored.budget,
        as_of=datetime.now(UTC),
        model=model,
        train_record_count=count,
        throughput=throughput,
    )
    return asyncio.run(provider.estimate(args.gpu_count, request))


def _byoc_status(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    return asyncio.run(provider.get_status(args.lease_id))


def _byoc_logs(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    return asyncio.run(provider.get_logs(args.lease_id, args.limit_bytes))


def _byoc_cancel(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> object:
    return asyncio.run(provider.terminate(args.lease_id))


def _sql_job_lease_store(
    environ: Mapping[str, str], organization_id: uuid.UUID
) -> JobLeaseStore | None:
    """The durable job lease store when the worker has a database; without one, submit is BLOCKED
    `lease_store_not_configured` (never a Job without a lease record)."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.device_lease_binding import SqlJobLeaseStore

    return SqlJobLeaseStore.from_environment(
        environ, organization_id, request_id=f"byoc-job-lease-{uuid.uuid4()}"
    )


IDENTITY_KEY_REF_ENV = "SOVRA_JOB_IDENTITY_KEY_REF"


def _resolve_identity_key(environ: Mapping[str, str]) -> bytes | None:
    """The job identity signing key, read through the secret manager (FTF-0202 OpenBao) from the
    REFERENCE in SOVRA_JOB_IDENTITY_KEY_REF; never a plain value from the environment. Absent or
    unresolvable -> None (the provider is then BLOCKED `identity_key_not_configured`). The key is
    never printed; a failure names only its class."""
    ref = environ.get(IDENTITY_KEY_REF_ENV, "")
    if not ref:
        return None
    from packages.litellm_client.secret_manager_integration import (
        OpenBaoConfig,
        resolve_secret_ref,
    )

    try:
        value = resolve_secret_ref(ref, config=OpenBaoConfig.from_env(environ))
    except Exception as exc:  # noqa: BLE001 -- any resolution failure fails closed
        print(
            json.dumps({"identity_key": "unresolved", "reason": type(exc).__name__}),
            file=sys.stderr,
        )
        return None
    key = value.encode("utf-8")
    return key if len(key) >= 32 else None


# The identity key resolver and the job lease store; the task test swaps both for doubles.
BYOC_IDENTITY_KEY: Callable[[Mapping[str, str]], bytes | None] = _resolve_identity_key

BYOC_JOB_LEASES: Callable[[Mapping[str, str], uuid.UUID], JobLeaseStore | None] = (
    _sql_job_lease_store
)


def _event_to_stderr(event: TelemetryEvent) -> None:
    """FTF-0903 content-free events, one JSON line each on stderr (stdout stays the result)."""
    print(json.dumps({"event": event.kind, **event.fields}, sort_keys=True), file=sys.stderr)


def _byoc_kubernetes(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    try:
        admission = None
        if args.byoc_run in (_byoc_submit, _byoc_validate):
            admission = AdmissionPolicy(
                service_account=args.service_account,
                job_labels=_job_labels(args.job_label),
                probe_image=args.probe_image,
                allowed_egress=_endpoint(args.allowed_egress),
                denied_egress=_endpoint(args.denied_egress),
            )
        provider = BYOCKubernetesProvider(
            kubectl=KUBECTL_FACTORY(args.context),
            organization_id=args.organization_id,
            project_id=args.project_id,
            namespace=args.namespace,
            admission=admission,
            gpu_toleration_keys=tuple(args.gpu_toleration_key or ("nvidia.com/gpu",)),
            controls=BYOC_CONTROLS,
            events=_event_to_stderr,
            job_leases=(
                BYOC_JOB_LEASES(environ, uuid.UUID(args.organization_id))
                if args.byoc_run in (_byoc_submit, _byoc_cancel)
                else None
            ),
            identity_key=(
                None
                if args.byoc_run in (_byoc_validate, _byoc_estimate)
                else BYOC_IDENTITY_KEY(environ)
            ),
        )
        result = args.byoc_run(provider, args, environ)
    except (ValueError, TypeError, OSError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    text = json.dumps(result.to_dict(), sort_keys=True)
    print(text)
    if getattr(args, "evidence_out", None):
        Path(args.evidence_out).write_text(text + "\n", encoding="utf-8")
    failed = isinstance(result, KubernetesJobBlocked | KubernetesJobRefused | BlockedEstimate)
    return EXIT_BLOCKED if failed else EXIT_SUPPORTED


def _sql_lease_store(environ: Mapping[str, str], organization_id: uuid.UUID) -> LeaseStore:
    """The durable store, built only for the lease commands: it needs `apps/api` importable."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.device_lease_binding import SqlLeaseStore

    return SqlLeaseStore.from_environment(
        environ, organization_id, request_id=f"device-lease-{uuid.uuid4()}"
    )


def _api_on_path() -> None:
    api = str(Path(__file__).resolve().parents[2] / "apps" / "api")
    if sys.path.count(api) == 0:
        sys.path.insert(0, api)


def _canonical_id(value: str, name: str) -> uuid.UUID:
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise ValueError(f"{name} must be a canonical lowercase UUID")
    return parsed


def _train_records(path: str) -> dict[str, dict[str, object]]:
    records: dict[str, dict[str, object]] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle.read().splitlines():
            if not line or line.isspace():
                continue
            item = json.loads(line)
            if type(item) is not dict or set(item) != {"record_id", "messages", "metadata"}:
                raise ValueError("each train record is {record_id, messages, metadata}")
            record_id = item["record_id"]
            if type(record_id) is not str or record_id in records:
                raise ValueError("train record ids are unique strings")
            records[record_id] = {"messages": item["messages"], "metadata": item["metadata"]}
    return records


def _artifact_connection(environ: Mapping[str, str], bucket: str, prefix: str) -> Any:
    from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig
    from app.services.storage_semantics_client import S3Credentials, S3Endpoint
    from workers.training.object_store_probe import ENV_VARS

    values = {k: environ.get(v, "").strip() for k, v in ENV_VARS.items()}
    del values["bucket"]  # the artifact bucket is a command argument, not the probe's bucket
    if any(not v for v in values.values()) or not values["port"].isdigit():
        raise ValueError("the SOVRA_STORAGE_S3_* variables are not all set")
    return PrivateS3ConnectionConfig(
        endpoint=S3Endpoint(
            scheme=values["scheme"],
            host=values["host"],
            port=int(values["port"]),
            region=values["region"],
        ),
        credentials=S3Credentials(access_key=values["access_key"], secret_key=values["secret_key"]),
        expected_bucket=bucket,
        tenant_key_prefix=prefix,
    )


def _record_auto_inputs(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    del host
    _api_on_path()
    from app.training.auto_inputs_store import AutoInputsRecordError
    from workers.training import auto_input_recording as recording
    from workers.training.auto_input_derivation import AutoInputDerivationError
    from workers.training.base_artifact_loading import BaseArtifactLoadError

    try:
        organization_id = _canonical_id(args.organization_id, "organization id")
        ids = {
            name: _canonical_id(getattr(args, name), name)
            for name in ("project_id", "artifact_id", "split_manifest_id")
        }
        work_dir = args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", "")
        if not work_dir or not Path(work_dir).is_dir():
            raise ValueError("the work directory must exist")
        records = _train_records(args.train_records)
        connection = _artifact_connection(environ, args.artifact_bucket, args.tenant_key_prefix)
        factory = recording.session_factory_from_environment(environ)
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    try:
        recorded = recording.record_artifact_inputs(
            factory,
            organization_id,
            project_id=ids["project_id"],
            artifact_id=ids["artifact_id"],
            split_manifest_id=ids["split_manifest_id"],
            train_records=records,
            connection=connection,
            work_dir=Path(work_dir),
            request_id=f"record-auto-inputs-{uuid.uuid4()}",
        )
    except (BaseArtifactLoadError, AutoInputDerivationError, AutoInputsRecordError) as exc:
        print(json.dumps({"status": "REFUSED", "code": exc.code}, sort_keys=True))
        return EXIT_BLOCKED
    print(
        json.dumps(
            {
                "status": "RECORDED",
                "model_facts_id": str(recorded.model_facts_id),
                "token_statistics_id": str(recorded.token_statistics_id),
            },
            sort_keys=True,
        )
    )
    return EXIT_SUPPORTED


def _preflight_calibration(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """FTF-0703-P2: exit 0 when a measurement was recorded, 3 for a typed refusal (BLOCKED, with
    BLOCKED_EXTERNAL when this machine has no NVIDIA GPU), 2 for a usage error."""
    _api_on_path()
    from workers.training import auto_input_recording as recording
    from workers.training.preflight_calibration import MeasuredCalibration
    from workers.training.preflight_calibration_recording import run_preflight_calibration

    try:
        organization_id = _canonical_id(args.organization_id, "organization id")
        ids = {
            name: _canonical_id(getattr(args, name), name)
            for name in ("project_id", "experiment_id")
        }
        work_dir = args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", "")
        if not work_dir or not Path(work_dir).is_dir():
            raise ValueError("the work directory must exist")
        worker_id = environ.get(recording.WORKER_ID_ENV, "")
        if not worker_id:
            raise ValueError(f"{recording.WORKER_ID_ENV} is required to record a calibration")
        connection = _artifact_connection(environ, args.artifact_bucket, args.tenant_key_prefix)
        factory = recording.session_factory_from_environment(environ)
        store = probe_from_environment(environ)

        def requirements_for(compute_dtype: str) -> EnvironmentRequirements:
            return EnvironmentRequirements(
                min_gpu_vram_gb=args.min_gpu_vram_gb,
                require_bf16=_REQUIRES_BF16[compute_dtype],
                storage_path=work_dir,
                min_free_storage_bytes=args.min_free_storage_gb * GIB,
                object_store=store,
                allow_development_host=args.allow_development_host,
            )

        requirements_for(next(iter(_REQUIRES_BF16)))  # every argument checked before any work
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    run = run_preflight_calibration(
        factory,
        organization_id,
        project_id=ids["project_id"],
        experiment_id=ids["experiment_id"],
        device_index=args.device_index,
        requirements_for=requirements_for,
        connection=connection,
        work_dir=Path(work_dir),
        worker_id=worker_id,
        request_id=f"preflight-calibration-{uuid.uuid4()}",
        host=host,
    )
    print(json.dumps(run.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if isinstance(run.result, MeasuredCalibration) else EXIT_BLOCKED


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
    print(json.dumps(result.to_dict(), sort_keys=True))
    ok = isinstance(result, ComputeLease | ComputeStatus | TerminationResult)
    return EXIT_SUPPORTED if ok else EXIT_BLOCKED


def _canonical_uuid(value: str) -> uuid.UUID:
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise ValueError("ids must be canonical lowercase UUIDs")
    return parsed


def _exact(value: object, keys: tuple[str, ...], name: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != set(keys):
        raise ValueError(f"declared {name} must have exactly the keys {sorted(keys)}")
    return value


_MODEL_KEYS = tuple(ModelFacts.__dataclass_fields__)
_THROUGHPUT_KEYS = tuple(ThroughputObservation.__dataclass_fields__)


def _declared_facts(
    path: str | None,
) -> tuple[ModelFacts | None, int | None, ThroughputObservation | None]:
    """The optional facts file. Every part is checked exactly; a wrong file is a usage error."""
    if path is None:
        return None, None, None
    facts = json.loads(Path(path).read_text(encoding="utf-8"))
    if type(facts) is not dict or not set(facts) <= {"model", "train_record_count", "throughput"}:
        raise ValueError("declared facts may hold only model, train_record_count and throughput")
    model = None
    if "model" in facts:
        raw = _exact(facts["model"], _MODEL_KEYS, "model")
        model = ModelFacts(
            **{
                **raw,
                "method_support": tuple(raw["method_support"]),
                "quantization_support": tuple(raw["quantization_support"]),
            }
        )
        if type(model.parameter_count) is not int or model.parameter_count < 1:
            raise ValueError("declared model parameter_count must be a positive integer")
    throughput = None
    if "throughput" in facts:
        raw = _exact(facts["throughput"], _THROUGHPUT_KEYS, "throughput")
        measured = datetime.fromisoformat(raw["measured_at"])
        if measured.tzinfo is None:
            raise ValueError("declared throughput measured_at needs a time zone")
        throughput = ThroughputObservation(**{**raw, "measured_at": measured})
    return model, facts.get("train_record_count"), throughput


EstimateInputsLoader = Callable[..., Any]


def _stored_inputs_loader(environ: Mapping[str, str]) -> EstimateInputsLoader:
    """The database reader, built only for `compute-estimate`: it needs `apps/api` importable."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.compute_estimate_binding import (
        load_estimate_inputs,
        session_factory_from_environment,
    )

    factory = session_factory_from_environment(environ)
    return lambda organization_id, **ids: load_estimate_inputs(factory, organization_id, **ids)


def _compute_estimate(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    host: HostAccess | None,
) -> int:
    try:
        organization_id = _canonical_uuid(args.organization_id)
        ids = {
            "project_id": _canonical_uuid(args.project_id),
            "experiment_id": _canonical_uuid(args.experiment_id),
            "cost_profile_id": _canonical_uuid(args.cost_profile_id),
        }
        model, count, throughput = _declared_facts(args.declared_facts)
        provider = LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", ""),
            min_free_storage_bytes=args.min_free_storage_gb * GIB,
            object_store=probe_from_environment(environ),
            allow_development_host=args.allow_development_host,
            host=host,
        )
        stored = _stored_inputs_loader(environ)(organization_id, **ids)
    except (ValueError, TypeError, OSError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    request = EstimateRequest(
        device_uuid=args.device_uuid,
        config=stored.config,
        rate_profile=stored.rate_profile,
        budget=stored.budget,
        as_of=datetime.now(UTC),
        model=model,
        train_record_count=count,
        throughput=throughput,
    )
    result = asyncio.run(provider.estimate(request))
    print(json.dumps(result.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if isinstance(result, ComputeEstimate) else EXIT_BLOCKED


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
        record_org = (
            None
            if args.record_organization_id is None
            else _canonical_id(args.record_organization_id, "organization id")
        )
        worker_id = environ.get("SOVRA_TRAINING_WORKER_ID", "")
        if record_org is not None and not worker_id:
            raise ValueError("SOVRA_TRAINING_WORKER_ID is required to record the profile")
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
    output = result.to_dict()
    if record_org is not None:
        _api_on_path()
        from workers.training import auto_input_recording as recording

        try:
            factory = recording.session_factory_from_environment(environ)
        except ValueError as exc:
            print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
            return EXIT_USAGE
        profile_id = recording.record_hardware_profile_result(
            factory,
            record_org,
            result,
            worker_id=worker_id,
            request_id=f"validate-environment-{uuid.uuid4()}",
        )
        output = {**output, "recorded_profile_id": str(profile_id)}
    print(json.dumps(output, sort_keys=True))
    return EXIT_SUPPORTED if isinstance(result, SupportedNvidiaProfile) else EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
