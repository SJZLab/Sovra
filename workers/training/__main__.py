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

`compute-cost` is the worker-entry stand-in for either provider's Section 18 `get_cost`
(FTF-0807-P1; the provider methods come with the ledger slice): it reads the lease's own
acquisition and release, the FTF-0808 reconciliation record of the same key (termination counts as
verified only when it is `CLEARED`) and the dated cost profile from the database
(`actual_cost_binding`, app-role `SOVRA_DATABASE_URL`), takes the provider's meter, invoice and
committed minimum from `--facts` (an optional JSON file of decimal strings), and prints the typed
`ActualCost` (always `kind: actual`, `SETTLED` or `PENDING`) or `BlockedCost`. It is the live caller
of the provider's `get_cost` (FTF-0807-P2: both providers are built with the `CostReader` of the
same database configuration as the lease store); `--record` appends that reconciliation to the
actual-cost ledger and nothing else writes. A BYOC cost also needs `--context` and `--namespace`.
Exit 0 for a cost, 3 for BLOCKED (a refusal of the store included, with its code), 2 for usage.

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

`device-lease terminate-verified|reconcile` and `byoc-kubernetes terminate-verified|reconcile` are
FTF-0808's verified termination (FTF-0808-P2, Section 70.2), driving the real provider through
`verified_termination.terminate_and_verify` with the durable reconciliation record
(`reconciliation_binding`, app-role `SOVRA_DATABASE_URL`). A `TERMINATING` record is stored before
any provider call; `CLEARED` needs the provider's verified termination AND an absent read-back.
`reconcile --key` re-drives a stored `TERMINATING` / `RECONCILIATION_REQUIRED` record; a `CLEARED`
key replays with no provider call; an unknown key and another organization's key answer the same
`reconciliation_record_not_found`. A record written from another scope (provider, cluster context,
namespace) is `reconciliation_scope_mismatch`. A `RECONCILIATION_REQUIRED` result raises one
content-free `reconciliation_alert` event on stderr. `--deadline-seconds` may only lower the
900 s cap (0 or less, or above 900, is a usage error) and `--max-attempts` is 1-5. Exit 0 for
CLEARED, 3 for RECONCILIATION_REQUIRED or REFUSED, 2 for a usage error.

`device-lease heartbeat|reap-expired` and `byoc-kubernetes heartbeat|reap-expired` are FTF-0802's
worker heartbeat (`worker_heartbeat`, store `heartbeat_binding`, app-role `SOVRA_DATABASE_URL`).
`heartbeat` sends ONE signed beat for a stored lease at its stored holder and fencing epoch, under
the per-lease key derived from the job identity key (`SOVRA_JOB_IDENTITY_KEY_REF`); the BYOC form
beats only after a verified read-back of the tenant's own Job (a finished, foreign or invisible
Job is not beaten). The server's interval and expiry come from `SOVRA_HEARTBEAT_INTERVAL_SECONDS`
and `SOVRA_HEARTBEAT_EXPIRY_SECONDS` (30 s / 90 s; out of bounds is a usage error). Exit 0 for
ACCEPTED, 3 for a missed beat or a refusal (`LEASE_LOST` means the lease is no longer this
worker's). `reap-expired` claims every lease of that provider (and, for BYOC, of that project) that
stopped beating and hands each to the verified termination above; it never releases a lease
itself. Exit 0 when every claimed lease is CLEARED (or none stopped), 3 otherwise.

`training-job run` (FTF-R003-P4, `workers/training/training_job.py`) runs one already-compiled job
(`--job-directory`, whose `axolotl/compiled.json` must hash to `--inputs-sha256`) under an ACTIVE
`local_nvidia` lease of this organization held by `--holder-ref`, bound to `--project-id` /
`--job-id` / `--worker-id` by its first heartbeat and beating while it runs; every run needs the
lease, `--device cpu` included (the lease is the job's authority and fence, not only its GPU). It
resumes from the job's latest intact published checkpoint when later published files are gone,
and does nothing for a complete publication (`ALREADY_PUBLISHED`). It acquires and releases
nothing. Exit 0 for COMPLETED / ALREADY_PUBLISHED, 3 for BLOCKED (nothing launched) or FAILED.
Admission and the activity that invokes it are FTF-0801's.

`training-job prepare` (FTF-R003-P5b, `workers/training/training_job_prepare.py`) is the step
before it: for one stored experiment (`--experiment-id`) under the same lease, it resolves the
experiment's base artifact and its approved dataset version (the locked split manifest the
experiment was created against) as the application role (`SOVRA_DATABASE_URL`), prepares the job
directory under `--work-dir` (or `SOVRA_TRAINING_WORK_DIR`) with the dataset mounted from the
upload store (`SOVRA_UPLOAD_S3_*`) by `TrainingDataMount`, compiles it and prints the job directory
and inputs digest `run` takes. Every refusal that needs no work sends no beat; from the mount on it
beats like `run`. Exit 0 for PREPARED / ALREADY_PREPARED, 3 for BLOCKED or FAILED (nothing left
behind), 2 for a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import re
import signal
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

from packages.security.content_free_telemetry import TelemetryEvent, emit_event

from workers.training import orphan_resource_sweeper as sweeper
from workers.training import verified_termination as vt
from workers.training import worker_heartbeat as wh
from workers.training.actual_compute_cost import (
    INVOICE_REQUIRED,
    BlockedCost,
    CostQuery,
    CostReader,
    CostReaderRefused,
)
from workers.training.auto_config_rule_engine import ModelFacts
from workers.training.byoc_kubernetes_provider import (
    AdmissionPolicy,
    BYOCKubernetesProvider,
    JobLeaseStore,
    KubernetesJobBlocked,
    KubernetesJobRefused,
    KubernetesJobRequest,
    KubernetesJobStatus,
    StorageDeclaration,
    SweepBinding,
    discover_sweep_scopes,
)
from workers.training.compute_estimation import (
    BlockedEstimate,
    ComputeEstimate,
    EstimateRequest,
    ThroughputObservation,
)
from workers.training.local_nvidia_provider import (
    COMPUTE_APPS_QUERY,
    ApprovedLocalPaths,
    ComputeInventory,
    ComputeLease,
    ComputeRequest,
    ComputeStatus,
    LeaseStore,
    LocalNvidiaProvider,
    TerminationResult,
    compute_app_devices,
)
from workers.training.nvidia_environment_validation import (
    EnvironmentRequirements,
    HostAccess,
    RealHostAccess,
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
        ("status", "read a lease (holder and fencing epoch included)", _lease_status),
        (
            "terminate",
            "kill and verify the lease's trainer and device free on this host, then release it",
            _lease_terminate,
        ),
    ):
        op = lease_ops.add_parser(name, help=text)
        op.add_argument("--organization-id", required=True)
        op.add_argument("--lease-id", required=True)
        if run is _lease_terminate:
            op.add_argument("--holder-ref", required=True)
            _epoch_arg(op)
        op.set_defaults(lease_run=run)
    verified = lease_ops.add_parser(
        "terminate-verified", help="release a lease, verify it gone, keep a durable record"
    )
    verified.add_argument("--organization-id", required=True)
    verified.add_argument("--project-id", required=True)
    verified.add_argument("--job-id", required=True)
    verified.add_argument("--lease-id", required=True)
    verified.add_argument("--holder-ref", required=True)
    _epoch_arg(verified)
    _verified_limits(verified)
    verified.set_defaults(lease_run=_lease_terminate_verified)
    lease_reconcile = lease_ops.add_parser(
        "reconcile", help="re-drive a stored termination record until it is verified"
    )
    lease_reconcile.add_argument("--organization-id", required=True)
    lease_reconcile.add_argument("--key", required=True)
    lease_reconcile.add_argument("--holder-ref", required=True)
    _epoch_arg(lease_reconcile)
    _verified_limits(lease_reconcile)
    lease_reconcile.set_defaults(lease_run=_lease_reconcile)
    lease_beat = lease_ops.add_parser("heartbeat", help="send one signed heartbeat for a lease")
    _beat_args(lease_beat)
    lease_beat.add_argument("--organization-id", required=True)
    lease_beat.add_argument("--project-id", required=True)
    lease_beat.add_argument("--state", required=True, choices=sorted(wh.LAST_STATES))
    lease_beat.set_defaults(handler=_heartbeat_command, lease_run=_lease_heartbeat)
    lease_reap = lease_ops.add_parser(
        "reap-expired", help="terminate (verified) every lease that stopped beating"
    )
    lease_reap.add_argument("--organization-id", required=True)
    _verified_limits(lease_reap)
    lease_reap.set_defaults(handler=_heartbeat_command, lease_run=_lease_reap)
    lease_sweep = lease_ops.add_parser(
        "sweep",
        help="FTF-0809-P2: claim and terminate (verified) the configured organizations' device "
        "leases that never beat",
    )
    lease_sweep.add_argument(
        "--organization-id", action="append", default=None, metavar="ORGANIZATION_ID"
    )
    lease_sweep.add_argument("--max-attempts", type=int, default=vt.DEFAULT_MAX_ATTEMPTS)
    lease_sweep.add_argument("--every", type=float, default=sweeper.DEFAULT_EVERY_SECONDS)
    lease_sweep.add_argument("--passes", type=int, default=1)
    lease_sweep.add_argument("--evidence-out", default=None)
    lease_sweep.set_defaults(handler=_device_lease_sweep)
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

    cost = commands.add_parser(
        "compute-cost", help="the actual cost of one lease (reconciled, never an estimate)"
    )
    cost.add_argument("--provider", required=True, choices=("local_nvidia", "byoc_kubernetes"))
    for flag in ("--organization-id", "--project-id", "--job-id", "--lease-id"):
        cost.add_argument(flag, required=True)
    # The lease's own cost binding (FTF-0807-P2) supplies both once it exists; the first record
    # of a lease must name them, and a later call that names different ones is refused.
    # A BYOC provider is bound to a cluster context and namespace (no cluster is contacted).
    cost.add_argument("--context", default=None)
    cost.add_argument("--namespace", default=None)
    cost.add_argument("--cost-profile-id", default=None)
    cost.add_argument("--gpu-count", type=int, default=None)
    cost.add_argument("--cancelled", action="store_true")
    cost.add_argument("--facts", default=None)
    cost.add_argument(
        "--record",
        action="store_true",
        help="append the reconciled cost to the ledger (a BLOCKED cost writes nothing)",
    )
    cost.set_defaults(handler=_compute_cost)

    job = commands.add_parser(
        "training-job", help="run one compiled training job under its device lease (FTF-R003-P4)"
    )
    job_ops = job.add_subparsers(dest="job_command", required=True)
    run_help = (
        "run (or resume) one compiled job under an ACTIVE local_nvidia lease; every run, "
        "--device cpu included, needs the lease: it is the job's authority and fence (holder, "
        "fencing epoch, heartbeat), not only its GPU. It acquires, releases and reserves nothing. "
        "The BYOC form is FTF-0804/FTF-0801's; admission and the compile are FTF-0801's."
    )
    job_run = job_ops.add_parser(
        "run",
        description=run_help,
        help=run_help,
    )
    for flag in (
        "--job-directory",
        "--inputs-sha256",
        "--organization-id",
        "--project-id",
        "--job-id",
        "--lease-id",
        "--holder-ref",
        "--worker-id",
    ):
        job_run.add_argument(flag, required=True)
    job_run.add_argument("--device", required=True, choices=("cpu", "cuda"))
    job_run.set_defaults(handler=_training_job_run)
    materialise_help = (
        "FTF-0716: copy a registered factory adapter package, verified, under an approved serving "
        "root (the only place serving approval looks for it)"
    )
    job_materialise = job_ops.add_parser(
        "materialise", description=materialise_help, help=materialise_help
    )
    for flag in ("--organization-id", "--project-id", "--model-version-id", "--approved-root"):
        job_materialise.add_argument(flag, required=True)
    job_materialise.set_defaults(handler=_training_job_materialise)
    reload_help = (
        "FTF-0716: reload a materialised factory adapter over its verified base on CPU and answer "
        "the serving probe's fixed question (a smoke check: it qualifies nothing)"
    )
    job_reload = job_ops.add_parser("reload-probe", description=reload_help, help=reload_help)
    for flag in ("--organization-id", "--project-id", "--model-version-id"):
        job_reload.add_argument(flag, required=True)
    job_reload.set_defaults(handler=_training_job_reload_probe)
    status_help = (
        "FTF-0716-P4: the newest reload record of an adapter's binding (smoke status, never "
        "qualification); refused unless it is a non-simulated smoke_passed"
    )
    job_status = job_ops.add_parser("reload-status", description=status_help, help=status_help)
    for flag in ("--organization-id", "--project-id", "--model-version-id"):
        job_status.add_argument(flag, required=True)
    job_status.set_defaults(handler=_training_job_reload_status)
    prepare_help = (
        "prepare and compile one stored experiment's job on its approved dataset version, under "
        "the same lease `run` needs (FTF-R003-P5b); prints the --job-directory and "
        "--inputs-sha256 that `run` takes. A second prepare of a prepared job changes nothing."
    )
    job_prepare = job_ops.add_parser("prepare", description=prepare_help, help=prepare_help)
    for flag in (
        "--organization-id",
        "--project-id",
        "--experiment-id",
        "--job-id",
        "--lease-id",
        "--holder-ref",
        "--worker-id",
        "--artifact-bucket",
        "--tenant-key-prefix",
    ):
        job_prepare.add_argument(flag, required=True)
    job_prepare.add_argument("--device", required=True, choices=("cpu", "cuda"))
    job_prepare.add_argument("--work-dir", default=None)
    job_prepare.set_defaults(handler=_training_job_prepare)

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
    byoc_verified = byoc_ops.add_parser(
        "terminate-verified", help="delete a job, verify it gone, keep a durable record"
    )
    _byoc_scope(byoc_verified)
    byoc_verified.add_argument("--job-id", required=True)
    byoc_verified.add_argument("--lease-id", required=True)
    _epoch_arg(byoc_verified)
    _verified_limits(byoc_verified)
    byoc_verified.set_defaults(byoc_run=_byoc_terminate_verified)
    byoc_reconcile = byoc_ops.add_parser(
        "reconcile", help="re-drive a stored termination record until it is verified"
    )
    _byoc_scope(byoc_reconcile)
    byoc_reconcile.add_argument("--key", required=True)
    _epoch_arg(byoc_reconcile)
    _verified_limits(byoc_reconcile)
    byoc_reconcile.set_defaults(byoc_run=_byoc_reconcile)
    byoc_beat = byoc_ops.add_parser(
        "heartbeat", help="read the tenant's own Job back, then send one signed heartbeat"
    )
    _byoc_scope(byoc_beat)
    _beat_args(byoc_beat)
    byoc_beat.add_argument("--lease-record-id", required=True)
    byoc_beat.set_defaults(handler=_heartbeat_command, byoc_run=_byoc_heartbeat)
    byoc_reap = byoc_ops.add_parser(
        "reap-expired", help="terminate (verified) every job lease that stopped beating"
    )
    _byoc_scope(byoc_reap)
    _verified_limits(byoc_reap)
    byoc_reap.set_defaults(handler=_heartbeat_command, byoc_run=_byoc_reap)
    byoc_sweep = byoc_ops.add_parser(
        "sweep",
        help="FTF-0809: find and terminate orphaned Factory-owned jobs (signed, leased, in scope) "
        "in every namespace of the configured clusters whose organization is bound to its "
        "context. A stale lease (active, no Job) is released only when absent on two "
        "consecutive passes of one run: run long-lived (--passes N --every SECONDS); with "
        "--passes 1 stale leases are report-only",
    )
    byoc_sweep.add_argument("--context", action="append", default=None, metavar="KUBE_CONTEXT")
    byoc_sweep.add_argument(
        "--bind", action="append", default=None, metavar="KUBE_CONTEXT=ORG_ID[,ORG_ID]"
    )
    byoc_sweep.add_argument("--max-attempts", type=int, default=vt.DEFAULT_MAX_ATTEMPTS)
    byoc_sweep.add_argument("--every", type=float, default=sweeper.DEFAULT_EVERY_SECONDS)
    byoc_sweep.add_argument("--passes", type=int, default=1)
    byoc_sweep.add_argument("--evidence-out", default=None)
    byoc_sweep.set_defaults(byoc_run=_byoc_sweep)
    byoc.set_defaults(handler=_byoc_kubernetes)
    return parser


def _beat_args(op: argparse.ArgumentParser) -> None:
    for flag in ("--job-id", "--lease-id", "--worker-id"):
        op.add_argument(flag, required=True)


def _verified_limits(op: argparse.ArgumentParser) -> None:
    op.add_argument("--max-attempts", type=int, default=vt.DEFAULT_MAX_ATTEMPTS)
    op.add_argument("--deadline-seconds", type=float, default=vt.DEFAULT_DEADLINE_SECONDS)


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
    # FTF-0804-P4: the job's private object storage, declared or absent (nothing implicit).
    op.add_argument("--storage-endpoint", default=None, metavar="HOST:PORT")
    op.add_argument(
        "--storage-identity", default=None, choices=("workload_identity", "secret_reference")
    )
    op.add_argument("--storage-cloud", default=None, choices=("eks", "gke", "aks"))
    op.add_argument("--storage-binding", default=None)
    op.add_argument("--storage-secret", default=None, metavar="SECRET_NAME")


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


def _storage_declaration(args: argparse.Namespace) -> StorageDeclaration | None:
    """The declared storage, or None when no storage flag is given; a partial declaration is a
    usage error (ValueError), never a default."""
    given = (
        args.storage_endpoint,
        args.storage_identity,
        args.storage_cloud,
        args.storage_binding,
        args.storage_secret,
    )
    if all(value is None for value in given):
        return None
    if args.storage_endpoint is None or args.storage_identity is None:
        raise ValueError("--storage-endpoint and --storage-identity are declared together")
    return StorageDeclaration(
        endpoint=_endpoint(args.storage_endpoint),
        mode=args.storage_identity,
        cloud=args.storage_cloud,
        binding=args.storage_binding,
        secret_name=args.storage_secret,
    )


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
    if args.byoc_run is _byoc_sweep:
        return _byoc_sweep(args, environ)
    try:
        admission = None
        if args.byoc_run in (_byoc_submit, _byoc_validate):
            admission = AdmissionPolicy(
                service_account=args.service_account,
                job_labels=_job_labels(args.job_label),
                probe_image=args.probe_image,
                allowed_egress=_endpoint(args.allowed_egress),
                denied_egress=_endpoint(args.denied_egress),
                storage=_storage_declaration(args),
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
                if args.byoc_run
                in (_byoc_submit, _byoc_cancel, _byoc_terminate_verified, _byoc_reconcile)
                else None
            ),
            identity_key=(
                None
                if args.byoc_run in (_byoc_validate, _byoc_estimate)
                else BYOC_IDENTITY_KEY(environ)
            ),
            cost_reader=COST_READER(environ, uuid.UUID(args.organization_id)),
            # FTF-0808-F2: a submission whose own cleanup is unverified records it (open charge).
            reconciliation_store_for=(
                _provision_records(environ, args.organization_id)
                if args.byoc_run is _byoc_submit
                else None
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
    return EXIT_BLOCKED if failed or _unverified(result) else EXIT_SUPPORTED


def _sql_lease_store(environ: Mapping[str, str], organization_id: uuid.UUID) -> LeaseStore:
    """The durable store, built only for the lease commands: it needs `apps/api` importable."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.device_lease_binding import SqlLeaseStore

    return SqlLeaseStore.from_environment(
        environ, organization_id, request_id=f"device-lease-{uuid.uuid4()}"
    )


def _sql_cost_reader(environ: Mapping[str, str], organization_id: uuid.UUID) -> CostReader | None:
    """The `get_cost` store of both providers (FTF-0807-P2): the same database configuration the
    lease store uses (`SOVRA_DATABASE_URL`, app role). With none configured there is no cost store
    and `get_cost` is BLOCKED `cost_store_not_configured`, never a guessed cost. Built lazily: the
    database is touched only when `get_cost` is called, never when a provider is constructed."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training.actual_cost_binding import SqlCostReader

    return SqlCostReader(
        lambda org, **ids: _cost_inputs_loader(environ)(org, **ids), organization_id
    )


# The cost reader both providers are built with; the task test swaps it for a double.
COST_READER: Callable[[Mapping[str, str], uuid.UUID], CostReader | None] = _sql_cost_reader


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
    return asyncio.run(
        provider.terminate(
            args.lease_id, holder_ref=args.holder_ref, fencing_epoch=args.fencing_epoch
        )
    )


def _epoch_arg(parser: argparse.ArgumentParser) -> None:
    """FTF-0802-F1: the lease's fencing epoch (`device-lease status` / `byoc-kubernetes status`
    shows it). A terminate at any other epoch is refused `stale_epoch`."""
    parser.add_argument("--fencing-epoch", type=_positive_epoch, required=True)


def _positive_epoch(text: str) -> int:
    if not text.isascii() or not text.isdigit() or len(text) > 19:
        raise argparse.ArgumentTypeError("the fencing epoch is a positive integer")
    value = int(text)
    if not 1 <= value <= vt.MAX_FENCING_EPOCH:
        raise argparse.ArgumentTypeError("the fencing epoch is a positive integer")
    return value


def _sql_trainer_facts(environ: Mapping[str, str], organization_id: uuid.UUID) -> object | None:
    """FTF-0802-F1: the trainer identities and reap-due check a local terminate needs (None with
    no database: the terminate is then BLOCKED `trainer_store_not_configured`, never a release)."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training.heartbeat_binding import SqlTrainerFacts

    return SqlTrainerFacts.from_environment(
        environ, organization_id, request_id=f"trainer-facts-{uuid.uuid4()}"
    )


TRAINER_FACTS = _sql_trainer_facts


def _device_lease(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    host: HostAccess | None,
    lease_store: LeaseStore | None = None,
) -> int:
    probes_machine = args.lease_run is _lease_provision
    verified = args.lease_run in (_lease_terminate_verified, _lease_reconcile)
    if verified and lease_store is None and not environ.get("SOVRA_DATABASE_URL"):
        # No database: neither the lease nor the reconciliation record can be read, so nothing
        # is terminated -- the same typed refusal as byoc-kubernetes (never a usage error).
        print(json.dumps(_refused_result(STORE_NOT_CONFIGURED).to_dict(), sort_keys=True))
        return EXIT_BLOCKED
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
            cost_reader=COST_READER(environ, organization_id),
            termination_facts=cast(Any, TRAINER_FACTS(environ, organization_id)),
        )
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    if args.lease_run in (_lease_terminate_verified, _lease_reconcile):
        try:
            result = args.lease_run(provider, args, environ)
        except ValueError as exc:
            print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
            return EXIT_USAGE
    else:
        result = args.lease_run(provider, args)
    print(json.dumps(result.to_dict(), sort_keys=True))
    ok = isinstance(result, ComputeLease | ComputeStatus | TerminationResult | vt.TerminationResult)
    return EXIT_SUPPORTED if ok and not _unverified(result) else EXIT_BLOCKED


# --- FTF-0808-P2: verified termination through the durable reconciliation record ------------

SCOPE_MISMATCH = "reconciliation_scope_mismatch"
RECORD_NOT_FOUND = "reconciliation_record_not_found"
STORE_UNAVAILABLE = "reconciliation_store_unavailable"
STORE_NOT_CONFIGURED = "reconciliation_store_not_configured"


def _sql_reconciliation_store(
    environ: Mapping[str, str], organization_id: uuid.UUID, scope: str
) -> vt.ReconciliationStore | None:
    """The durable record when the worker has a database; without one the command is REFUSED
    `reconciliation_store_not_configured` and nothing is terminated (never an unrecorded
    cleanup)."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training.reconciliation_binding import SqlReconciliationStore

    return SqlReconciliationStore.from_environment(
        environ, organization_id, scope=scope, request_id=f"reconcile-{uuid.uuid4()}"
    )


# The record store, the back-off sleep and the event sink; the task test swaps them for doubles.
RECONCILIATION_STORE: Callable[
    [Mapping[str, str], uuid.UUID, str], vt.ReconciliationStore | None
] = _sql_reconciliation_store
VERIFIED_SLEEP: Callable[[float], Any] = asyncio.sleep


def _provision_records(
    environ: Mapping[str, str], organization_id: str
) -> Callable[[str], vt.ReconciliationStore | None]:
    """FTF-0808-F2: the tenant's record store for the lease's scope, built only when a
    submission's own cleanup could not be verified (a store that cannot be built is then said
    as `record_unwritten`, never a reason to refuse the submission up front)."""
    org = _canonical_uuid(organization_id)

    def store_for(scope: str) -> vt.ReconciliationStore | None:
        return RECONCILIATION_STORE(environ, org, scope)

    return store_for


class _AlertEvents:
    """FTF-0808's `AlertSink` on the FTF-0903 content-free sink: one `reconciliation_alert` event.
    An alert the closed schema refuses, or a sink that fails, is undelivered (reported by the
    activity as `alert_delivered: false`); it never changes the stored state."""

    def __init__(self, sink: Callable[[TelemetryEvent], None]) -> None:
        self._sink = sink

    async def raise_alert(self, alert: vt.ReconciliationAlert) -> None:
        self._sink(
            emit_event(
                "reconciliation_alert",
                {
                    "organization_id": alert.organization_id,
                    "project_id": alert.project_id,
                    "job_id": alert.job_id,
                    "lease_id": alert.lease_id,
                    "request_id": alert.request_id,
                    "provider": alert.provider,
                    "code": alert.code,
                    "attempts": alert.attempts,
                },
            )
        )


def _activity_events(
    sink: Callable[[TelemetryEvent], None],
) -> Callable[[Mapping[str, object]], None]:
    """The activity's progress events as content-free `log` events (name, job and request)."""

    def emit(event: Mapping[str, object]) -> None:
        sink(
            emit_event(
                "log",
                {
                    "level": "info",
                    "message_code": f"reconciliation_{event['event']}",
                    "job_id": event["job_id"],
                    "request_id": event["request_id"],
                },
            )
        )

    return emit


def _limits(args: argparse.Namespace) -> tuple[int, float]:
    attempts, deadline = args.max_attempts, args.deadline_seconds
    if not 1 <= attempts <= vt.MAX_ATTEMPTS_CAP:
        raise ValueError(f"--max-attempts must be 1-{vt.MAX_ATTEMPTS_CAP}")
    # The deadline may only be lowered: zero, negative or above the cap is refused.
    if not 0 < deadline <= vt.DEADLINE_CAP_SECONDS:
        raise ValueError(
            f"--deadline-seconds must be above 0 and at most {vt.DEADLINE_CAP_SECONDS}"
        )
    return attempts, deadline


def _refused_result(code: str) -> vt.TerminationResult:
    return vt.TerminationResult(status="REFUSED", code=code, attempts=0)


def _unverified(result: object) -> bool:
    return isinstance(result, vt.TerminationResult) and result.status != vt.CLEARED


def _verified_run(
    port: vt.ProviderPort,
    store: vt.ReconciliationStore | None,
    request: vt.TerminationRequest | None,
    *,
    reconcile_key: str | None = None,
    reconcile_as: tuple[str, str | None, str | None] = ("", None, None),
    reconcile_epoch: int | None = None,
    limits: tuple[int, float] = (vt.DEFAULT_MAX_ATTEMPTS, vt.DEFAULT_DEADLINE_SECONDS),
) -> vt.TerminationResult:
    """One verified termination. For `reconcile`, the stored record names the resource: `request`
    is None and `reconcile_as` is (provider, project the command is bound to, holder)."""

    async def run() -> vt.TerminationResult:
        if store is None:
            return _refused_result(STORE_NOT_CONFIGURED)
        key = reconcile_key if request is None else request.key()
        try:
            prior = await store.read(str(key))
        except vt.ScopeMismatchError:
            return _refused_result(SCOPE_MISMATCH)
        except Exception:  # noqa: BLE001 -- an unreadable record terminates nothing
            return _refused_result(STORE_UNAVAILABLE)
        todo = request
        if todo is None:
            provider, project, holder = reconcile_as
            # An unknown key, another tenant's key (row-level security) and a record of another
            # provider or project read the same: nothing to reconcile here.
            if prior is None or (prior.provider, project or prior.project_id) != (
                provider,
                prior.project_id,
            ):
                return _refused_result(RECORD_NOT_FOUND)
            # A CLEARED record is replayed by the activity itself, before any provider call.
            attempts, deadline = limits
            todo = vt.TerminationRequest(
                organization_id=prior.organization_id,
                project_id=prior.project_id,
                job_id=prior.job_id,
                lease_id=prior.lease_id,
                provider=provider,
                request_id=f"reconcile-{uuid.uuid4()}",
                holder_ref=holder,
                fencing_epoch=reconcile_epoch,
                max_attempts=attempts,
                deadline_seconds=deadline,
            )
        return await vt.terminate_and_verify(
            todo,
            provider=port,
            store=store,
            alerts=_AlertEvents(_event_to_stderr),
            sleep=VERIFIED_SLEEP,
            on_event=_activity_events(_event_to_stderr),
        )

    return asyncio.run(run())


def _local_scope() -> str:
    return vt.scope_digest("local_nvidia")


SCOPE_UNVERIFIED = "reconciliation_scope_unverified"
CLUSTER_IDENTITY_UNAVAILABLE = "cluster_identity_unavailable"
LEASE_STORE_UNAVAILABLE = "lease_store_unavailable"
# FTF-0808-P2-F1: how the stored lease scope gates a BYOC terminate-verified run. `match`,
# `absent` (no lease to charge) and `released_unscoped` (a pre-0054 lease already released: the
# store is authoritative that nothing is charged) go on; everything else is refused here, before
# any reconciliation record is written and before any delete is sent.
_LEASE_SCOPE_REFUSALS: Final = {
    "mismatch": "reconciliation_scope_mismatch",
    "unverified": SCOPE_UNVERIFIED,
    "unknown": LEASE_STORE_UNAVAILABLE,
}


def _byoc_live_scope(provider: BYOCKubernetesProvider) -> str | vt.TerminationResult:
    """The scope of the cluster `kubectl` is actually talking to (kube-system UID + namespace),
    never the CLI's context name: a reused context name points at another cluster's UID. With no
    database there is no lease store either: the documented no-database refusal, before any
    cluster call."""
    if not provider.lease_store_configured:
        return _refused_result(STORE_NOT_CONFIGURED)
    live = provider.cluster_scope_now()
    if not isinstance(live, str):
        return _refused_result(CLUSTER_IDENTITY_UNAVAILABLE)
    return live


def _lease_terminate_verified(
    provider: LocalNvidiaProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> vt.TerminationResult:
    attempts, deadline = _limits(args)
    org = _canonical_uuid(args.organization_id)
    for value in (args.project_id, args.job_id, args.lease_id):
        _canonical_uuid(value)
    request = vt.TerminationRequest(
        organization_id=str(org),
        project_id=args.project_id,
        job_id=args.job_id,
        lease_id=args.lease_id,
        provider="local_nvidia",
        request_id=f"terminate-{uuid.uuid4()}",
        holder_ref=args.holder_ref,
        fencing_epoch=args.fencing_epoch,
        max_attempts=attempts,
        deadline_seconds=deadline,
    )
    store = RECONCILIATION_STORE(environ, org, _local_scope())
    return _verified_run(vt.adapt_local_nvidia_provider(provider), store, request)


def _lease_reconcile(
    provider: LocalNvidiaProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> vt.TerminationResult:
    limits = _limits(args)
    org = _canonical_uuid(args.organization_id)
    store = RECONCILIATION_STORE(environ, org, _local_scope())
    return _verified_run(
        vt.adapt_local_nvidia_provider(provider),
        store,
        None,
        reconcile_key=args.key,
        reconcile_as=("local_nvidia", None, args.holder_ref),
        reconcile_epoch=args.fencing_epoch,
        limits=limits,
    )


def _byoc_terminate_verified(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> vt.TerminationResult:
    attempts, deadline = _limits(args)
    org = _canonical_uuid(args.organization_id)
    for value in (args.project_id, args.job_id, args.lease_id):
        _canonical_uuid(value)
    request = vt.TerminationRequest(
        organization_id=str(org),
        project_id=args.project_id,
        job_id=args.job_id,
        lease_id=args.lease_id,
        provider="byoc_kubernetes",
        request_id=f"terminate-{uuid.uuid4()}",
        fencing_epoch=args.fencing_epoch,
        max_attempts=attempts,
        deadline_seconds=deadline,
    )
    live = _byoc_live_scope(provider)
    if not isinstance(live, str):
        return live
    refusal = _LEASE_SCOPE_REFUSALS.get(provider.lease_scope_now(args.lease_id, live))
    if refusal is not None:
        return _refused_result(refusal)
    store = RECONCILIATION_STORE(environ, org, live)
    return _verified_run(vt.adapt_byoc_provider(provider), store, request)


def _byoc_reconcile(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> vt.TerminationResult:
    limits = _limits(args)
    org = _canonical_uuid(args.organization_id)
    _canonical_uuid(args.project_id)
    live = _byoc_live_scope(provider)
    if not isinstance(live, str):
        return live
    # The record was written with the scope its terminate run verified against the lease; a run
    # against any other cluster or namespace reads it as a scope mismatch and is refused.
    store = RECONCILIATION_STORE(environ, org, live)
    return _verified_run(
        vt.adapt_byoc_provider(provider),
        store,
        None,
        reconcile_key=args.key,
        reconcile_as=("byoc_kubernetes", args.project_id, None),
        reconcile_epoch=args.fencing_epoch,
        limits=limits,
    )


# --- FTF-0809: the orphan-resource sweeper's live caller ----------------------------------------


class _SweepAlertEvents:
    """The sweeper's `SweepAlertSink` on the FTF-0903 content-free sink: one `sweeper_alert`
    event. A refused or failing emit is undelivered (counted in the pass result)."""

    def __init__(self, sink: Callable[[TelemetryEvent], None]) -> None:
        self._sink = sink

    async def raise_alert(self, alert: sweeper.SweepAlert) -> None:
        self._sink(emit_event("sweeper_alert", alert.to_dict()))


@dataclasses.dataclass(frozen=True)
class _SweepRun:
    """Every pass of one `sweep` invocation (each also printed as its own JSON line)."""

    passes: tuple[sweeper.ClusterSweepResult, ...]

    @property
    def needs_attention(self) -> bool:
        return any(p.needs_attention for p in self.passes)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "SWEEP_RUN",
            "passes": len(self.passes),
            # A stale lease is released only when absent on two consecutive passes of one run.
            "stale_leases": "report_only" if len(self.passes) < 2 else "cleared_when_absent_twice",
            "passes_needing_attention": sum(p.needs_attention for p in self.passes),
            "last": self.passes[-1].to_dict(),
        }


def _sweep_events(
    sink: Callable[[TelemetryEvent], None],
) -> Callable[[Mapping[str, object]], None]:
    """The pass's (and its terminations') progress as content-free `log` events: the event name,
    the request and, when there is one, the job (lease) id. Nothing from the cluster."""

    def emit(event: Mapping[str, object]) -> None:
        fields: dict[str, object] = {
            "level": "info",
            "message_code": f"sweeper_{event['event']}",
            "request_id": event["request_id"],
        }
        job = event.get("job_id", event.get("lease_id"))
        if job is not None:
            fields["job_id"] = job
        sink(emit_event("log", fields))

    return emit


SWEEP_CONTEXTS_ENV = "SOVRA_SWEEP_CONTEXTS"
SWEEP_BINDINGS_ENV = "SOVRA_SWEEP_BINDINGS"
_KUBE_CONTEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:/-]{0,252}")


class _SweepCluster:
    """One configured kube context as the sweeper's `ClusterTarget`: its scopes come from the
    live cluster; each scope gets a provider bound to that organization, project and namespace."""

    def __init__(
        self, context: str, identity_key: bytes | None, organizations: frozenset[str]
    ) -> None:
        self._context = context
        self._identity_key = identity_key
        # The organizations the deployment bound to this context (empty: BLOCKED, alerted).
        self.organizations = organizations

    def discover(self) -> object:
        return discover_sweep_scopes(KUBECTL_FACTORY(self._context))

    def provider_for(self, binding: object, leases: object) -> BYOCKubernetesProvider:
        return BYOCKubernetesProvider(
            kubectl=KUBECTL_FACTORY(self._context),
            organization_id=cast(SweepBinding, binding).organization_id,
            project_id=cast(SweepBinding, binding).project_id,
            namespace=cast(SweepBinding, binding).namespace,
            events=_event_to_stderr,
            job_leases=cast("JobLeaseStore | None", leases),
            identity_key=self._identity_key,
        )


def _sweep_contexts(args: argparse.Namespace, environ: Mapping[str, str]) -> tuple[str, ...]:
    """The deployment-owned kube contexts: `--context` (repeatable) or SOVRA_SWEEP_CONTEXTS
    (comma-separated). None configured is not an error here: the pass is BLOCKED with an alert."""
    given = list(args.context or [])
    if not given:
        parts = [part.strip() for part in environ.get(SWEEP_CONTEXTS_ENV, "").split(",")]
        given = [part for part in parts if part]
    for context in given:
        if _KUBE_CONTEXT.fullmatch(context) is None:
            raise ValueError("a kube context name is malformed")
    if len(set(given)) != len(given):
        raise ValueError("a kube context is listed twice")
    return tuple(given)


def _sweep_bindings(
    args: argparse.Namespace, environ: Mapping[str, str], contexts: tuple[str, ...]
) -> dict[str, frozenset[str]]:
    """Which organizations each kube context may serve: `--bind CONTEXT=ORG[,ORG...]`
    (repeatable) or SOVRA_SWEEP_BINDINGS (the same entries, `;`-separated, each entry trimmed),
    in the deployment
    configuration that lists the contexts. A cluster's own labels never bind an organization to
    it. A context left unbound is not an error here: its pass is BLOCKED with an alert."""
    given = list(args.bind or [])
    if not given:
        parts = [part.strip() for part in environ.get(SWEEP_BINDINGS_ENV, "").split(";")]
        given = [part for part in parts if part]
    out: dict[str, frozenset[str]] = {}
    for entry in given:
        context, sep, orgs = entry.partition("=")
        if not sep or contexts.count(context) != 1:
            raise ValueError("a binding names no configured kube context")
        if context in out:
            raise ValueError("a kube context is bound twice")
        # Exact ids only: no padding, no case folding (a canonical UUID is lowercase).
        ids = orgs.split(",")
        for org in ids:
            _canonical_uuid(org)
        if len(set(ids)) != len(ids):
            raise ValueError("an organization is bound twice to one kube context")
        out[context] = frozenset(ids)
    return out


# The pause between passes; the task test swaps it for a recorder.
SWEEP_SLEEP: Callable[[float], Any] = asyncio.sleep


def _byoc_sweep(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    try:
        every, passes, attempts = float(args.every), args.passes, args.max_attempts
        if not sweeper.MIN_EVERY_SECONDS <= every <= sweeper.MAX_EVERY_SECONDS:
            raise ValueError(
                f"--every must be {sweeper.MIN_EVERY_SECONDS:g}-"
                f"{sweeper.MAX_EVERY_SECONDS:g} seconds"
            )
        if isinstance(passes, bool) or not 1 <= passes <= sweeper.MAX_PASSES:
            raise ValueError(f"--passes must be 1-{sweeper.MAX_PASSES}")
        # The attempts may only be lowered (FTF-0808's default is the ceiling here).
        if isinstance(attempts, bool) or not 1 <= attempts <= vt.DEFAULT_MAX_ATTEMPTS:
            raise ValueError(f"--max-attempts must be 1-{vt.DEFAULT_MAX_ATTEMPTS}")
        contexts = _sweep_contexts(args, environ)
        bindings = _sweep_bindings(args, environ, contexts)
    except (ValueError, TypeError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    key = BYOC_IDENTITY_KEY(environ) if contexts else None
    clusters = tuple(
        _SweepCluster(context, key, bindings.get(context, frozenset())) for context in contexts
    )

    def leases_for(org: str) -> sweeper.SweepLeases | None:
        # A store that cannot be built (no or a malformed database URL) is none: alerted.
        return cast("sweeper.SweepLeases | None", BYOC_JOB_LEASES(environ, _canonical_uuid(org)))

    def store_for(org: str, live: str) -> vt.ReconciliationStore | None:
        return RECONCILIATION_STORE(environ, _canonical_uuid(org), live)

    async def run() -> _SweepRun:
        done: list[sweeper.ClusterSweepResult] = []
        # Leases seen without their Job on the previous pass, per scope (two consecutive passes).
        absent: Mapping[str, frozenset[str]] = {}
        for number in range(passes):
            if number:
                await SWEEP_SLEEP(every)
            result = await sweeper.sweep_clusters(
                cast("tuple[sweeper.ClusterTarget, ...]", clusters),
                request_id=f"sweep-{uuid.uuid4()}",
                leases_for=leases_for,
                store_for=store_for,
                adapt=lambda provider: vt.adapt_byoc_provider(
                    cast(BYOCKubernetesProvider, provider)
                ),
                alerts=_SweepAlertEvents(_event_to_stderr),
                termination_alerts=_AlertEvents(_event_to_stderr),
                sleep=VERIFIED_SLEEP,
                on_event=_sweep_events(_event_to_stderr),
                previously_absent=absent,
                max_attempts=attempts,
            )
            absent = result.absent
            print(json.dumps(result.to_dict(), sort_keys=True))
            done.append(result)
        return _SweepRun(passes=tuple(done))

    summary = asyncio.run(run())
    text = json.dumps(summary.to_dict(), sort_keys=True)
    print(text)
    if args.evidence_out:
        Path(args.evidence_out).write_text(text + "\n", encoding="utf-8")
    return EXIT_BLOCKED if summary.needs_attention else EXIT_SUPPORTED


# --- FTF-0809-P2: the local sweep of device leases that never beat ------------------------------

SWEEP_ORGANIZATIONS_ENV = "SOVRA_SWEEP_ORGANIZATIONS"


def _sql_unbeaten_claims(environ: Mapping[str, str], organization_id: uuid.UUID) -> Any:
    """FTF-0802's heartbeat store plus the P2 claim calls, or None without a database."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training.unbeaten_claim_binding import SqlUnbeatenClaims

    return SqlUnbeatenClaims.from_environment(
        environ, organization_id, server_key=None, request_id=f"sweep-{uuid.uuid4()}"
    )


# The claim store; the task test swaps it for a double.
UNBEATEN_CLAIMS: Callable[[Mapping[str, str], uuid.UUID], Any] = _sql_unbeaten_claims


def _sweep_organizations(args: argparse.Namespace, environ: Mapping[str, str]) -> tuple[str, ...]:
    """The organizations this host's local worker serves: `--organization-id` (repeatable) or
    SOVRA_SWEEP_ORGANIZATIONS (comma-separated), canonical UUIDs. None is not an error here: the
    pass is BLOCKED with an alert."""
    given = list(args.organization_id or [])
    if not given:
        parts = [part.strip() for part in environ.get(SWEEP_ORGANIZATIONS_ENV, "").split(",")]
        given = [part for part in parts if part]
    for org in given:
        _canonical_uuid(org)
    if len(set(given)) != len(given):
        raise ValueError("an organization is listed twice")
    return tuple(given)


# FTF-0809-P3: the deployed sweeper's liveness file (time and status of the last pass, written
# atomically after each pass). When it is set, a pass that runs longer than PASS_DEADLINE_FACTOR
# times --every ends the process (SIGALRM), so the container's restart policy applies.
SWEEP_LIVENESS_FILE_ENV = "SOVRA_SWEEP_LIVENESS_FILE"
PASS_DEADLINE_FACTOR = 5
# FTF-R008-P2c-QW: the placement says the sweeper has no host process view (`unavailable`: a
# Kubernetes pod without hostPID). Unset means the host's own view (the local Docker placement).
SWEEP_GPU_PROCESS_VIEW_ENV = "SOVRA_SWEEP_GPU_PROCESS_VIEW"


def _gpu_compute_devices(host: HostAccess) -> frozenset[str]:
    """FTF-0809-P3: the devices this host's GPU compute processes run on. FTF-0809-P3-F1: the
    same query and parser as FTF-0802-F1's free-device check (`COMPUTE_APPS_QUERY`,
    `compute_app_devices`); only the device UUIDs leave the parser, so no pid reaches an alert,
    a log line, the liveness file or telemetry. No `nvidia-smi` on the host is
    `GpuProcessesAbsent`; any other failure or an unexpected line is an unreadable inventory
    (raised)."""
    done = host.run(COMPUTE_APPS_QUERY, timeout=30)
    if done.returncode is None and not done.timed_out:
        raise sweeper.GpuProcessesAbsent()
    if done.timed_out or done.returncode != 0:
        raise RuntimeError("the GPU process list could not be read")
    devices = compute_app_devices(done.stdout)
    if devices is None or not all(sweeper.GPU_UUID.fullmatch(d) for d in devices):
        raise RuntimeError("the GPU process list is malformed")
    return frozenset(devices)


def _no_process_view() -> frozenset[str]:
    """FTF-R008-P2c-QW: the placement gives no host process view: said as such, never read."""
    raise sweeper.HostProcessViewUnavailable()


def _overrun_line(request_id: str) -> bytes:
    """FTF-0809-P3-F1: the one content-free `sweeper_alert` an overrunning pass leaves on stderr,
    built before the pass so the signal handler only writes bytes and exits."""
    event = emit_event(
        "sweeper_alert",
        {"request_id": request_id, "provider": "local_nvidia", "code": "pass_overrun"},
    )
    return (json.dumps({"event": event.kind, **event.fields}, sort_keys=True) + "\n").encode()


def _overrun_handler(line: bytes) -> Callable[[int, object], None]:
    """Async-signal-simple: write the prepared line, then end the process with EXIT_BLOCKED
    (os._exit: no cleanup runs, so no liveness file is written on the way out)."""

    def handle(_signum: int, _frame: object) -> None:
        try:
            os.write(2, line)
        finally:
            os._exit(EXIT_BLOCKED)

    return handle


def _write_liveness(path: str, status: str, at: float) -> None:
    """Time and status only (no organization, lease or device), replaced atomically."""
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"at": round(at, 3), "status": status}) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _device_lease_sweep(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    try:
        every, passes, attempts = float(args.every), args.passes, args.max_attempts
        if not sweeper.MIN_EVERY_SECONDS <= every <= sweeper.MAX_EVERY_SECONDS:
            raise ValueError(
                f"--every must be {sweeper.MIN_EVERY_SECONDS:g}-"
                f"{sweeper.MAX_EVERY_SECONDS:g} seconds"
            )
        if isinstance(passes, bool) or not 1 <= passes <= sweeper.MAX_PASSES:
            raise ValueError(f"--passes must be 1-{sweeper.MAX_PASSES}")
        if isinstance(attempts, bool) or not 1 <= attempts <= vt.DEFAULT_MAX_ATTEMPTS:
            raise ValueError(f"--max-attempts must be 1-{vt.DEFAULT_MAX_ATTEMPTS}")
        organizations = _sweep_organizations(args, environ)
        process_view = environ.get(SWEEP_GPU_PROCESS_VIEW_ENV, "")
        if process_view not in ("", "unavailable"):
            raise ValueError(f"{SWEEP_GPU_PROCESS_VIEW_ENV} must be unset or unavailable")
    except (ValueError, TypeError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE

    def port_for(org: str) -> vt.ProviderPort:
        provider = LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=environ.get("SOVRA_TRAINING_WORK_DIR", ""),
            min_free_storage_bytes=1,
            object_store=None,
            allow_development_host=False,
            host=host,
            lease_store=LEASE_STORE(environ, _canonical_uuid(org)),
            termination_facts=cast(Any, TRAINER_FACTS(environ, _canonical_uuid(org))),
        )
        return vt.adapt_local_nvidia_provider(provider)

    def store_for(org: str) -> vt.ReconciliationStore | None:
        return RECONCILIATION_STORE(environ, _canonical_uuid(org), sweeper.LOCAL_SCOPE)

    def active_devices_for(org: str) -> frozenset[str]:
        store = LEASE_STORE(environ, _canonical_uuid(org))
        return cast(Any, store).active_device_uuids()

    probe_host: HostAccess = host if host is not None else RealHostAccess()
    liveness = environ.get(SWEEP_LIVENESS_FILE_ENV, "")
    passes_run = attention = 0
    last: sweeper.LocalSweepResult | None = None

    async def run() -> None:
        nonlocal passes_run, attention, last
        for number in range(passes):
            if number:
                await SWEEP_SLEEP(every)
            request_id = f"sweep-{uuid.uuid4()}"
            if liveness:
                signal.signal(signal.SIGALRM, _overrun_handler(_overrun_line(request_id)))
                signal.alarm(int(every * PASS_DEADLINE_FACTOR))
            result = await sweeper.sweep_local(
                organizations,
                request_id=request_id,
                claims_for=lambda org: UNBEATEN_CLAIMS(environ, _canonical_uuid(org)),
                port_for=port_for,
                store_for=store_for,
                alerts=_SweepAlertEvents(_event_to_stderr),
                termination_alerts=_AlertEvents(_event_to_stderr),
                sleep=VERIFIED_SLEEP,
                on_event=_sweep_events(_event_to_stderr),
                max_attempts=attempts,
                gpu_devices=(
                    _no_process_view
                    if process_view == "unavailable"
                    else lambda: _gpu_compute_devices(probe_host)
                ),
                active_devices_for=active_devices_for,
                leases_for=lambda org: cast(
                    "sweeper.LocalLeases", LEASE_STORE(environ, _canonical_uuid(org))
                ),
            )
            if liveness:
                signal.alarm(0)
            line = result.to_dict()
            print(json.dumps(line, sort_keys=True), flush=True)
            passes_run += 1
            attention += result.needs_attention
            last = result
            if liveness:
                _write_liveness(liveness, result.health, time.time())

    try:
        asyncio.run(run())
    except OSError:
        # The liveness file cannot be written: never run on unseen; the restart policy applies.
        print(json.dumps({"status": "BLOCKED", "detail": "liveness_unwritable"}), file=sys.stderr)
        return EXIT_BLOCKED
    assert last is not None
    text = json.dumps(
        {
            "status": "SWEEP_RUN",
            "passes": passes_run,
            "passes_needing_attention": attention,
            "last": last.to_dict(),
        },
        sort_keys=True,
    )
    print(text)
    if args.evidence_out:
        Path(args.evidence_out).write_text(text + "\n", encoding="utf-8")
    return EXIT_BLOCKED if attention else EXIT_SUPPORTED


def _canonical_uuid(value: str) -> uuid.UUID:
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise ValueError("ids must be canonical lowercase UUIDs")
    return parsed


# --- FTF-0802: worker heartbeat and the reaping of leases that stopped beating ---------------

HEARTBEAT_STORE_NOT_CONFIGURED = "heartbeat_store_not_configured"


class HeartbeatRefusal:
    """A heartbeat command that sent no accepted beat: refused before or by the store, or
    `LEASE_LOST` (the lease is no longer this worker's)."""

    ok = False

    def __init__(self, status: str, code: str) -> None:
        self.status, self.code = status, code

    def to_dict(self) -> dict[str, object]:
        return {"status": self.status, "code": self.code}


def _sql_heartbeat_store(
    environ: Mapping[str, str], organization_id: uuid.UUID, server_key: bytes | None
) -> Any:
    """The durable heartbeat store when the worker has a database, else None (REFUSED)."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training.heartbeat_binding import SqlHeartbeatStore

    return SqlHeartbeatStore.from_environment(
        environ, organization_id, server_key=server_key, request_id=f"heartbeat-{uuid.uuid4()}"
    )


# The heartbeat store; the task test swaps it for a double.
HEARTBEAT_STORE: Callable[[Mapping[str, str], uuid.UUID, bytes | None], Any] = _sql_heartbeat_store


def _beat_once(
    store: Any, binding: wh.LeaseBinding, server_key: bytes, state: str
) -> wh.BeatOutcome | HeartbeatRefusal:
    from packages.component_contracts.lease_heartbeat import derive_lease_key

    key = derive_lease_key(
        server_key,
        uuid.UUID(binding.organization_id),
        uuid.UUID(binding.lease_id),
        binding.fencing_epoch,
    )
    beater = wh.Heartbeater(
        binding,
        key,
        store,
        interval_seconds=store.settings.interval_seconds,
        expiry_seconds=store.settings.expiry_seconds,
    )
    try:
        return beater.beat(state)
    except wh.LeaseLost as lost:
        return HeartbeatRefusal("LEASE_LOST", lost.code)


def _beat_setup(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> tuple[uuid.UUID, Any, bytes] | HeartbeatRefusal:
    org = _canonical_uuid(args.organization_id)
    for value in (args.project_id, args.job_id, args.lease_id):
        _canonical_uuid(value)
    server_key = BYOC_IDENTITY_KEY(environ)
    if server_key is None:
        return HeartbeatRefusal("REFUSED", "key_not_configured")
    store = HEARTBEAT_STORE(environ, org, server_key)
    if store is None:
        return HeartbeatRefusal("REFUSED", HEARTBEAT_STORE_NOT_CONFIGURED)
    return org, store, server_key


def _stored_binding(
    store: Any,
    args: argparse.Namespace,
    org: uuid.UUID,
    record_id: str,
    provider: str,
    resource_id: str | None,
) -> wh.LeaseBinding | HeartbeatRefusal:
    """The lease exactly as stored; another provider's, another resource's, another tenant's and
    an unknown lease all read `lease_not_found`."""
    try:
        facts = store.lease(_canonical_uuid(record_id))
    except wh.HeartbeatRefused as refused:
        return HeartbeatRefusal("REFUSED", refused.code)
    if (facts.provider, facts.resource_id) != (provider, resource_id):
        return HeartbeatRefusal("REFUSED", "lease_not_found")
    return wh.LeaseBinding(
        organization_id=str(org),
        project_id=args.project_id,
        job_id=args.job_id,
        lease_id=record_id,
        provider=provider,
        holder_ref=facts.holder_ref,
        fencing_epoch=facts.fencing_epoch,
        worker_id=args.worker_id,
    )


def _lease_heartbeat(
    provider: LocalNvidiaProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> wh.BeatOutcome | HeartbeatRefusal:
    setup = _beat_setup(args, environ)
    if isinstance(setup, HeartbeatRefusal):
        return setup
    org, store, server_key = setup
    binding = _stored_binding(store, args, org, args.lease_id, "local_nvidia", None)
    if isinstance(binding, HeartbeatRefusal):
        return binding
    return _beat_once(store, binding, server_key, args.state)


def _byoc_heartbeat(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> wh.BeatOutcome | HeartbeatRefusal:
    setup = _beat_setup(args, environ)
    if isinstance(setup, HeartbeatRefusal):
        return setup
    org, store, server_key = setup
    # Beat only for the tenant's own Job, read back now with its signed identity verified: a Job
    # that is gone, foreign, unreadable or finished is not beaten.
    status = provider.get_status_now(args.lease_id)
    if not isinstance(status, KubernetesJobStatus):
        return HeartbeatRefusal("REFUSED", str(getattr(status, "code", "job_not_found")))
    state = wh.byoc_beat_state(status.state)
    if state is None:
        return HeartbeatRefusal("REFUSED", "job_finished")
    binding = _stored_binding(
        store, args, org, args.lease_record_id, "byoc_kubernetes", args.lease_id
    )
    if isinstance(binding, HeartbeatRefusal):
        return binding
    return _beat_once(store, binding, server_key, state)


def _reap(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    provider_name: str,
    port: vt.ProviderPort,
    scope: str,
    project_id: str | None,
    *,
    local: bool,
    precheck: Callable[[Any], vt.TerminationResult | None] | None = None,
) -> wh.ReapReport | HeartbeatRefusal:
    attempts, deadline = _limits(args)
    org = _canonical_uuid(args.organization_id)
    store = HEARTBEAT_STORE(environ, org, None)
    if store is None:
        return HeartbeatRefusal("REFUSED", HEARTBEAT_STORE_NOT_CONFIGURED)
    records = RECONCILIATION_STORE(environ, org, scope)

    def terminate(stopped: Any) -> vt.TerminationResult:
        refused = None if precheck is None else precheck(stopped)
        if refused is not None:
            return refused
        request = vt.TerminationRequest(
            organization_id=str(org),
            project_id=stopped.project_id,
            job_id=stopped.job_id,
            # The provider's own id: the device lease itself, or the BYOC Job's lease id.
            lease_id=stopped.lease_id if local else stopped.resource_id,
            provider=provider_name,
            request_id=f"reap-{uuid.uuid4()}",
            holder_ref=stopped.holder_ref if local else None,
            fencing_epoch=stopped.fencing_epoch,
            max_attempts=attempts,
            deadline_seconds=deadline,
        )
        # A BYOC Job removed outside the provider clears only when FTF-0808-P2-F1's read-back
        # finds its lease released (scope-checked); that read-back releases it, not this reap.
        return _verified_run(port, records, request)

    return wh.reap_expired(store, provider_name, terminate, project_id=project_id)


def _lease_reap(
    provider: LocalNvidiaProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> wh.ReapReport | HeartbeatRefusal:
    port = vt.adapt_local_nvidia_provider(provider)
    return _reap(args, environ, "local_nvidia", port, _local_scope(), None, local=True)


def _byoc_reap(
    provider: BYOCKubernetesProvider, args: argparse.Namespace, environ: Mapping[str, str]
) -> wh.ReapReport | HeartbeatRefusal:
    """The BYOC reap under FTF-0808-P2-F1's scope rules: the live cluster scope (never the context
    name), each stopped lease's stored scope checked before its termination (another cluster's or
    namespace's lease, an unscoped one or an unreadable store is refused, never cleared), and the
    records under that live scope."""
    _canonical_uuid(args.project_id)
    live = _byoc_live_scope(provider)
    if not isinstance(live, str):
        return HeartbeatRefusal("REFUSED", live.code)

    def scope_check(stopped: Any) -> vt.TerminationResult | None:
        refusal = _LEASE_SCOPE_REFUSALS.get(provider.lease_scope_now(stopped.resource_id, live))
        return None if refusal is None else _refused_result(refusal)

    port = vt.adapt_byoc_provider(provider)
    return _reap(
        args,
        environ,
        "byoc_kubernetes",
        port,
        live,
        args.project_id,
        local=False,
        precheck=scope_check,
    )


def _heartbeat_command(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`device-lease heartbeat|reap-expired` and `byoc-kubernetes heartbeat|reap-expired`: build
    the provider the verb needs (no machine probe; BYOC job leases only for the reap, which
    releases them), run it, print the typed result and exit 0 only for ACCEPTED / REAPED."""
    try:
        org = _canonical_uuid(args.organization_id)
        provider: LocalNvidiaProvider | BYOCKubernetesProvider
        run: Callable[..., Any] | None = getattr(args, "lease_run", None)
        if run is not None:
            provider = LocalNvidiaProvider(
                approved_paths=ApprovedLocalPaths.from_environment(environ),
                work_dir=environ.get("SOVRA_TRAINING_WORK_DIR", ""),
                min_free_storage_bytes=1,
                object_store=None,
                allow_development_host=False,
                host=host,
                lease_store=LEASE_STORE(environ, org),
                termination_facts=cast(Any, TRAINER_FACTS(environ, org)),
            )
        else:
            run = args.byoc_run
            assert run is not None
            provider = BYOCKubernetesProvider(
                kubectl=KUBECTL_FACTORY(args.context),
                organization_id=args.organization_id,
                project_id=args.project_id,
                namespace=args.namespace,
                admission=None,
                gpu_toleration_keys=tuple(args.gpu_toleration_key or ("nvidia.com/gpu",)),
                controls=BYOC_CONTROLS,
                events=_event_to_stderr,
                job_leases=BYOC_JOB_LEASES(environ, org) if run is _byoc_reap else None,
                identity_key=BYOC_IDENTITY_KEY(environ),
            )
        result = run(provider, args, environ)
    except (ValueError, TypeError, OSError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps(result.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if result.ok else EXIT_BLOCKED


# The local lease store for the heartbeat command's provider; the task test swaps it for a double.
LEASE_STORE: Callable[[Mapping[str, str], uuid.UUID], LeaseStore] = _sql_lease_store


# --- FTF-R003-P4: one compiled training job, run under its device lease ----------------------


def _sql_hardware_profiles(environ: Mapping[str, str], organization_id: uuid.UUID) -> Any:
    """The stored FTF-0705 hardware profiles (app role), or None without a database."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training import auto_input_recording as recording
    from workers.training.training_job import SqlHardwareProfiles

    return SqlHardwareProfiles(recording.session_factory_from_environment(environ), organization_id)


# The profile reader and the trainer's interpreter; the task test swaps both.
HARDWARE_PROFILES: Callable[[Mapping[str, str], uuid.UUID], Any] = _sql_hardware_profiles
TRAINING_INTERPRETER: Callable[[], str] = lambda: sys.executable  # noqa: E731


def _adapter_packager(environ: Mapping[str, str]) -> Any:
    """FTF-0715-P3: the run's final adapter packager (`job_packaging`), or why it has none."""
    _api_on_path()
    from workers.training.job_packaging import packager_from_environment

    return packager_from_environment(environ, request_id=f"training-job-run-{uuid.uuid4()}")


# The package store and registry; the task test swaps it for a double.
ADAPTER_PACKAGER: Callable[[Mapping[str, str]], Any] = _adapter_packager


def _materialise_binding(environ: Mapping[str, str]) -> Any:
    """FTF-0716: (session factory, package storage) for `training-job materialise`, or why there
    is none (the package storage settings and key of `training-job run`, the app-role database)."""
    _api_on_path()
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
    from workers.training.job_packaging import _storage

    url = environ.get("SOVRA_DATABASE_URL", "").strip()
    if not url:
        return "database_not_configured"
    storage = _storage(environ)
    if isinstance(storage, str):
        return storage
    engine = create_platform_engine(url)
    install_tenant_pool_reset_guard(engine)
    return sessionmaker(bind=engine), storage


# The registry and package store; the task test swaps it for a double.
MATERIALISE_BINDING: Callable[[Mapping[str, str]], Any] = _materialise_binding


def _training_job_materialise(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`training-job materialise`: see `workers/training/artifact_reload_inference.py`."""
    _api_on_path()
    from app.artifacts.artifact_crud import ActorInfo
    from workers.training import artifact_reload_inference as ari
    from workers.training.heartbeat_binding import WORKER_ACTOR_ID

    try:
        org = _canonical_uuid(args.organization_id)
        project = _canonical_uuid(args.project_id)
        version = _canonical_uuid(args.model_version_id)
        root = Path(args.approved_root)
        roots = tuple(
            Path(p) for p in environ.get("SOVRA_SERVING_APPROVED_ROOTS", "").split(os.pathsep) if p
        )
        if not root.is_absolute() or not all(r.is_absolute() for r in roots):
            raise ValueError("--approved-root and SOVRA_SERVING_APPROVED_ROOTS must be absolute")
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    binding = MATERIALISE_BINDING(environ)
    if isinstance(binding, str):
        print(json.dumps({"status": "BLOCKED", "code": "adapter_package_storage_unconfigured",
                          "reason": binding}, sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    session_factory, storage = binding
    actor = ActorInfo(
        actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=f"materialise-{uuid.uuid4()}"
    )
    try:
        done = ari.materialise_version(
            session_factory,
            storage,
            organization_id=org,
            project_id=project,
            model_version_id=version,
            approved_root=root,
            serving_roots=roots,
            actor=actor,
        )
    except ari.MaterialiseError as refused:
        print(json.dumps({"status": "REFUSED", "code": refused.code, "reason": refused.reason},
                         sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    print(json.dumps({
        "status": "MATERIALISED" if done.written else "ALREADY_MATERIALISED",
        "location": done.location,
        "weights_digest": done.weights_digest,
    }, sort_keys=True))  # fmt: skip
    return EXIT_SUPPORTED


def _reload_binding(environ: Mapping[str, str]) -> Any:
    """FTF-0716-P2: the app-role session factory for `training-job reload-probe`, or why there is
    none (it reads no object store: the copies it loads are already materialised and verified)."""
    _api_on_path()
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard

    url = environ.get("SOVRA_DATABASE_URL", "").strip()
    if not url:
        return "database_not_configured"
    engine = create_platform_engine(url)
    install_tenant_pool_reset_guard(engine)
    return sessionmaker(bind=engine)


# The registry; the task test swaps it for a double.
RELOAD_BINDING: Callable[[Mapping[str, str]], Any] = _reload_binding


def _training_job_reload_probe(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`training-job reload-probe`: see `workers/training/adapter_reload_probe.py`."""
    _api_on_path()
    from app.artifacts.artifact_crud import ActorInfo
    from workers.training import adapter_reload_probe as arp
    from workers.training.heartbeat_binding import WORKER_ACTOR_ID

    try:
        org = _canonical_uuid(args.organization_id)
        project = _canonical_uuid(args.project_id)
        version = _canonical_uuid(args.model_version_id)
        roots = tuple(
            Path(p) for p in environ.get("SOVRA_SERVING_APPROVED_ROOTS", "").split(os.pathsep) if p
        )
        if not roots or not all(r.is_absolute() for r in roots):
            raise ValueError("SOVRA_SERVING_APPROVED_ROOTS must name absolute serving roots")
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    binding = RELOAD_BINDING(environ)
    if isinstance(binding, str):
        print(json.dumps({"status": "BLOCKED", "code": "registry_unconfigured",
                          "reason": binding}, sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    actor = ActorInfo(
        actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=f"reload-probe-{uuid.uuid4()}"
    )
    try:
        probe = arp.probe_reload_version(
            binding,
            organization_id=org,
            project_id=project,
            model_version_id=version,
            serving_roots=roots,
            actor=actor,
            interpreter=TRAINING_INTERPRETER(),
        )
    except arp.ReloadProbeError as refused:
        print(json.dumps({"status": "REFUSED", "code": refused.code, "reason": refused.reason},
                         sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    print(json.dumps({
        "status": "RELOADED",
        "serving_profile": probe.serving_profile,
        "simulated": probe.simulated,
        "adapter_weights_digest": probe.adapter_weights_digest,
        "base_model_version_id": str(probe.base_model_version_id),
        "base_weights_digest": probe.base_weights_digest,
        "probe_prompt_sha256": probe.probe_prompt_sha256,
        "decoding_sha256": probe.decoding_sha256,
        "answer_sha256": probe.answer_sha256,
        "base_answer_sha256": probe.base_answer_sha256,
        "max_logit_delta": probe.max_logit_delta,
    }, sort_keys=True))  # fmt: skip
    return EXIT_SUPPORTED


def _training_job_reload_status(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`training-job reload-status`: see `workers/training/adapter_reload_probe.py`."""
    _api_on_path()
    from workers.training import adapter_reload_probe as arp

    try:
        org = _canonical_uuid(args.organization_id)
        project = _canonical_uuid(args.project_id)
        version = _canonical_uuid(args.model_version_id)
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    binding = RELOAD_BINDING(environ)
    if isinstance(binding, str):
        print(json.dumps({"status": "BLOCKED", "code": "registry_unconfigured",
                          "reason": binding}, sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    try:
        found = arp.reload_status_version(
            binding, organization_id=org, project_id=project, model_version_id=version
        )
    except arp.ReloadProbeError as refused:
        print(json.dumps({"status": "REFUSED", "code": refused.code, "reason": refused.reason},
                         sort_keys=True))  # fmt: skip
        return EXIT_BLOCKED
    print(json.dumps({
        "status": found.status.upper(),
        "serving_profile": found.serving_profile,
        "simulated": found.simulated,
        "max_logit_delta": found.max_logit_delta,
        "answer_sha256": found.answer_sha256,
        "record_id": str(found.record_id),
        "qualification": "not_a_qualification",
    }, sort_keys=True))  # fmt: skip
    return EXIT_SUPPORTED


def _training_job_run(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`training-job run`: see `workers/training/training_job.py`."""
    from workers.training import training_job as tj

    try:
        org = _canonical_uuid(args.organization_id)
        for value in (args.project_id, args.job_id, args.lease_id):
            _canonical_uuid(value)
        directory = Path(args.job_directory)
        if not directory.is_absolute():
            raise ValueError("--job-directory must be an absolute path")
        request = tj.JobRequest(
            organization_id=org,
            project_id=args.project_id,
            job_id=args.job_id,
            lease_id=args.lease_id,
            holder_ref=args.holder_ref,
            worker_id=args.worker_id,
            job_directory=directory,
            inputs_sha256=args.inputs_sha256,
            device=args.device,
        )
        server_key = BYOC_IDENTITY_KEY(environ)
        store = None if server_key is None else HEARTBEAT_STORE(environ, org, server_key)
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE

    def leased_device_uuid() -> str | None:
        try:
            row = LEASE_STORE(environ, org).get(uuid.UUID(args.lease_id))
        except Exception:  # noqa: BLE001 -- an unreadable lease has no device: profile_missing
            return None
        return row.device_uuid or None

    outcome = tj.run_compiled_job(
        request,
        server_key=server_key,
        store=store,
        leased_device_uuid=leased_device_uuid,
        profiles=lambda: HARDWARE_PROFILES(environ, org),
        interpreter=TRAINING_INTERPRETER(),
        packager=ADAPTER_PACKAGER(environ),
    )
    print(json.dumps(outcome.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if outcome.ok else EXIT_BLOCKED


def _sql_job_source(environ: Mapping[str, str], organization_id: uuid.UUID) -> Any:
    """The stored experiments, artifacts and dataset versions (app role), or None without a
    database. The dataset bytes come from the upload store's bucket (`SOVRA_UPLOAD_S3_*`)."""
    if not environ.get("SOVRA_DATABASE_URL"):
        return None
    _api_on_path()
    from workers.training import auto_input_recording as recording
    from workers.training.training_job_prepare import SqlJobSource

    def storage() -> Any:
        from app.datasets.dataset_object_source import DatasetObjectStorage
        from app.datasets.direct_object_storage_upload import UploadStorageSettings

        try:
            settings = UploadStorageSettings.from_env(environ)
        except ValueError:
            return None
        if settings is None:
            return None
        return DatasetObjectStorage(client=settings.client(), bucket=settings.bucket)

    return SqlJobSource(
        recording.session_factory_from_environment(environ), organization_id, storage=storage
    )


# The stored-job reader and the base-artifact fetch; the task tests swap them. None is the
# worker's own default fetch (through the declared private boundary when one is configured).
JOB_SOURCE: Callable[[Mapping[str, str], uuid.UUID], Any] = _sql_job_source
ARTIFACT_FETCH: Callable[..., Any] | None = None


def _training_job_prepare(
    args: argparse.Namespace, environ: Mapping[str, str], host: HostAccess | None
) -> int:
    """`training-job prepare`: see `workers/training/training_job_prepare.py`."""
    del host
    _api_on_path()
    from workers.training import training_job_prepare as tp

    try:
        org = _canonical_uuid(args.organization_id)
        for value in (args.project_id, args.experiment_id, args.job_id, args.lease_id):
            _canonical_uuid(value)
        work_dir = args.work_dir or environ.get("SOVRA_TRAINING_WORK_DIR", "")
        if not work_dir or not Path(work_dir).is_absolute() or not Path(work_dir).is_dir():
            raise ValueError("the work directory must be an existing absolute directory")
        connection = _artifact_connection(environ, args.artifact_bucket, args.tenant_key_prefix)
        request = tp.PrepareRequest(
            organization_id=org,
            project_id=args.project_id,
            experiment_id=args.experiment_id,
            job_id=args.job_id,
            lease_id=args.lease_id,
            holder_ref=args.holder_ref,
            worker_id=args.worker_id,
            workspace_root=Path(work_dir),
            device=args.device,
        )
        server_key = BYOC_IDENTITY_KEY(environ)
        store = None if server_key is None else HEARTBEAT_STORE(environ, org, server_key)
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE

    def leased_device_uuid() -> str | None:
        try:
            row = LEASE_STORE(environ, org).get(uuid.UUID(args.lease_id))
        except Exception:  # noqa: BLE001 -- an unreadable lease has no device: profile_missing
            return None
        return row.device_uuid or None

    fetch = {} if ARTIFACT_FETCH is None else {"fetch": ARTIFACT_FETCH}
    outcome = tp.prepare_job(
        request,
        server_key=server_key,
        store=store,
        source=lambda: JOB_SOURCE(environ, org),
        connection=lambda: connection,
        leased_device_uuid=leased_device_uuid,
        profiles=lambda: HARDWARE_PROFILES(environ, org),
        **fetch,
    )
    print(json.dumps(outcome.to_dict(), sort_keys=True))
    return EXIT_SUPPORTED if outcome.ok else EXIT_BLOCKED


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


def _cost_inputs_loader(environ: Mapping[str, str]) -> Callable[..., Any]:
    """The database reader, built only for the cost commands: it needs `apps/api` importable."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.actual_cost_binding import load_cost_inputs
    from workers.training.compute_estimate_binding import session_factory_from_environment

    factory = session_factory_from_environment(environ)
    return lambda organization_id, **ids: load_cost_inputs(factory, organization_id, **ids)


def _cost_recorder(environ: Mapping[str, str]) -> Callable[..., Any]:
    """The ledger writer, built only for `compute-cost --record` (same database, same role)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))
    from workers.training.actual_cost_binding import record_actual_cost
    from workers.training.compute_estimate_binding import session_factory_from_environment

    factory = session_factory_from_environment(environ)
    return lambda organization_id, **kwargs: record_actual_cost(factory, organization_id, **kwargs)


def _cost_provider(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    host: HostAccess | None,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    reader: CostReader | None,
) -> LocalNvidiaProvider | BYOCKubernetesProvider:
    """The provider whose `get_cost` the entry calls. No machine or cluster is touched to build
    it: a local one is built like the heartbeat command's, a BYOC one needs the namespace and
    kube context the deployment binds it to (and never contacts the cluster for a cost)."""

    def local() -> LocalNvidiaProvider:
        return LocalNvidiaProvider(
            approved_paths=ApprovedLocalPaths.from_environment(environ),
            work_dir=environ.get("SOVRA_TRAINING_WORK_DIR", ""),
            min_free_storage_bytes=1,
            object_store=None,
            allow_development_host=False,
            host=host,
            cost_reader=reader,
        )

    def byoc() -> BYOCKubernetesProvider:
        if not args.namespace or not args.context:
            raise ValueError("--namespace and --context are required for byoc_kubernetes")
        return BYOCKubernetesProvider(
            kubectl=KUBECTL_FACTORY(args.context),
            organization_id=str(organization_id),
            project_id=str(project_id),
            namespace=args.namespace,
            events=_event_to_stderr,
            cost_reader=reader,
        )

    builders: dict[str, Callable[[], LocalNvidiaProvider | BYOCKubernetesProvider]] = {
        "local_nvidia": local,
        "byoc_kubernetes": byoc,
    }
    return builders[args.provider]()


def _compute_cost(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    host: HostAccess | None,
) -> int:
    """`compute-cost`: the live caller of both providers' Section 18 `get_cost` (FTF-0807). The
    provider answers from the stores behind its `CostReader`; `--record` appends that same
    reconciliation to the ledger; a BLOCKED cost is printed with its code and written nowhere."""
    try:
        if args.provider not in INVOICE_REQUIRED:
            raise ValueError("provider is not a shipped compute provider")
        organization_id = _canonical_uuid(args.organization_id)
        project_id = _canonical_uuid(args.project_id)
        lease_id = _canonical_uuid(args.lease_id)
        profile_id = None if args.cost_profile_id is None else _canonical_uuid(args.cost_profile_id)
        facts_text = None if args.facts is None else Path(args.facts).read_text(encoding="utf-8")
        _api_on_path()
        from workers.training.actual_cost_binding import parse_declared_facts

        facts = parse_declared_facts(facts_text)
        query = CostQuery(
            lease_id=str(lease_id),
            project_id=str(project_id),
            job_id=args.job_id,
            cost_profile_id=None if profile_id is None else str(profile_id),
            gpu_count=args.gpu_count,
            cancelled=args.cancelled,
            meter=facts.meter,
            invoice=facts.invoice,
            committed_minimum=facts.committed_minimum,
            estimate=facts.estimate,
        )
        reader = COST_READER(environ, organization_id)
        provider = _cost_provider(args, environ, host, organization_id, project_id, reader)
    except (ValueError, TypeError, OSError, ArithmeticError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    if not args.record:
        result = asyncio.run(provider.get_cost(query))
        print(json.dumps(result.to_dict(), sort_keys=True))
        return EXIT_BLOCKED if isinstance(result, BlockedCost) else EXIT_SUPPORTED
    if reader is None:
        none = BlockedCost("cost_store_not_configured", "no cost store is configured")
        print(json.dumps(none.to_dict(), sort_keys=True))
        return EXIT_BLOCKED
    try:
        prepared = cast(Any, reader).prepare(args.provider, query)
    except CostReaderRefused as refused:
        # A refusal of the store keeps its code and is visible like any BLOCKED cost.
        text = f"the cost store refused: {refused.code}"
        print(json.dumps(BlockedCost(refused.code, text).to_dict(), sort_keys=True))
        return EXIT_BLOCKED
    except Exception as exc:  # noqa: BLE001 - a store fault stays visible as blocked (Law 17)
        fault = BlockedCost(
            "cost_store_unavailable", f"the cost store failed: {type(exc).__name__}"
        )
        print(json.dumps(fault.to_dict(), sort_keys=True))
        return EXIT_BLOCKED
    document = prepared.result.to_dict()
    if isinstance(prepared.result, BlockedCost):
        # Visible with its code, written nowhere (Law 17).
        print(json.dumps(document, sort_keys=True))
        return EXIT_BLOCKED
    try:
        recorded = _cost_recorder(environ)(
            organization_id,
            lease_id=lease_id,
            project_id=project_id,
            stored=prepared.stored,
            request=prepared.request,
            result=prepared.result,
        )
    except (ValueError, TypeError, OSError, ArithmeticError) as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    document["recorded"] = {"seq": recorded.seq, "appended": recorded.appended}
    print(json.dumps(document, sort_keys=True))
    return EXIT_SUPPORTED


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
