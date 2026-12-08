"""BYOC Kubernetes compute provider (FTF-0804; FINE_TUNING_FACTORY_RELEASE_1.md Sections 18, 20,
41-43, 70, 77, 81; AF-19; Q11, Q13-Q15).

`BYOCKubernetesProvider` is the `byoc_kubernetes` implementation of the Section 18 `ComputeProvider`
interface: it runs a training worker as a Kubernetes Job in a customer-controlled cluster. Like
FTF-0805 it talks to the real Kubernetes API only through `kubectl` (an argument array bound to one
kubeconfig context, never a shell; no Kubernetes client package is added), and it lives only in the
training worker (`python -m workers.training byoc-kubernetes ...`); nothing in `apps/api` or
`apps/web` imports it.

Slice P1 builds the typed contract and four operations:

- `provision(request)` submits one job. In order: the request is validated (a digest-pinned image,
  a bounded command, explicit CPU / memory / ephemeral-storage / GPU requests and a deadline); the
  namespace must be assigned to this provider's organization AND project (its
  `sovra.io/organization-id` and `sovra.io/project-id` labels; a namespace with no project label is
  `namespace_project_unbound`); a job already submitted for the same holder is
  replayed when its request fingerprint matches and refused (`holder_conflict`) when it does not;
  a GPU request needs a schedulable node that advertises that many `nvidia.com/gpu` (otherwise
  `gpu_capacity_unavailable`, `blocked_external`: a GPU node pool with the NVIDIA device plugin is
  missing); then FTF-0805's `admit_provisioning` proves the namespace's live controls and probes
  the job pod. Only an ADMITTED namespace gets a Job, and the Job's pod template is exactly the pod
  spec that admission accepted. A BLOCKED namespace gets nothing and its findings are returned.
- `get_status(lease_id)` reads the Job and maps its real conditions to `pending`, `running`,
  `succeeded`, `failed` or `terminating`.
- `get_logs(lease_id)` reads the bounded log of the Job's newest pod.
- `terminate(lease_id)` deletes the Job in the foreground and verifies that neither the Job nor any
  of its pods remains; anything less is `termination_unverified`, never success.

Tenant scoping (Law 18, default deny): a provider is bound to one organization and project; every
object it creates carries both as labels, and every lookup selects on lease id AND organization
AND project, then re-checks the labels on what came back. Another tenant's lease id and an unknown
one are the same `job_not_found`. Cluster state that cannot be read is `cluster_unreachable`
(BLOCKED), never a guessed state (Law 17).

Slice P2 adds `validate()` and the GPU qualification path, all from live cluster objects:

- `validate()` identifies the cluster (server version, kube-system UID), checks the tenant's
  namespace like `provision` does, and reports the GPU node pool: every node advertising
  `nvidia.com/gpu` (allocatable count, `nvidia.com/gpu.product`, Ready, cordoned, its
  NoSchedule/NoExecute taints and which of them are not on an operator-approved toleration key)
  and every DaemonSet running NVIDIA's device plugin image with its ready count. A cluster with
  no eligible GPU node or no ready device plugin is still AVAILABLE for CPU jobs; its
  `gpu_pool.ready` is false and `gpu_pool.blocker` names what is missing.
- A GPU request needs a ready device plugin AND an eligible node (Ready, schedulable, every
  blocking taint on an approved key) advertising enough GPUs; otherwise `gpu_capacity_unavailable`
  (`blocked_external`, with the discovered pool as evidence). Advertised capacity without a
  device plugin does not count. There is never a CPU fallback.
- The GPU Job's pod template requests and limits exactly the GPUs asked for and tolerates
  exactly the blocking taints of the eligible nodes (approved keys only).
- GPU isolation is checked on the pod the API server admitted (after any mutating webhook): no
  container may carry `NVIDIA_VISIBLE_DEVICES` / `NVIDIA_DRIVER_CAPABILITIES` or an `envFrom`, and
  only the main container may hold GPUs, exactly the requested number (`gpu_isolation_violated`).
  This applies to CPU jobs too: a CPU job must not get a GPU through the runtime.

The isolated GPU job on a real GPU node pool remains BLOCKED_EXTERNAL until such a cluster
exists. `get_cost(query)` (FTF-0807) reconciles the Job lease's actual cost from the stores behind
the `CostReader` port, or is a typed BLOCKED. Not built here: durable lease, heartbeat and
reconciliation records (FTF-0802 / FTF-0808).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, TypeVar, cast

from packages.component_contracts.job_identity import (
    MAX_TTL_SECONDS,
    WorkerJobIdentityError,
    mint_worker_job_identity,
    sign_worker_job_identity,
    verify_worker_job_identity,
)
from packages.security.content_free_telemetry import TelemetryEvent, emit_event
from packages.security.log_redaction import LogRedactionError, redact_text

from workers.training.actual_compute_cost import (
    ActualCost,
    BlockedCost,
    CostQuery,
    CostReader,
    read_cost,
)
from workers.training.compute_estimation import (
    BlockedEstimate,
    ComputeEstimate,
    DeviceDescriptor,
    EstimateRequest,
    estimate_on_device,
)
from workers.training.local_nvidia_provider import LeaseStoreRefused
from workers.training.provisioning_security_policies import (
    GPU_RESOURCE,
    Endpoint,
    Kubectl,
    KubectlResult,
    ObjectStorage,
    ProvisioningAdmitted,
    ProvisioningBlocked,
    ProvisioningTarget,
    ServingPodAllowance,
    admit_provisioning,
    build_job_pod_manifest,
    validate_cluster_controls,
)
from workers.training.verified_termination import (
    CLEARED,
    MAX_ATTEMPTS_CAP,
    RECONCILIATION_REQUIRED,
    ReconciliationRecord,
    ReconciliationStore,
    scope_digest,
)

__all__ = [
    "StorageDeclaration",
    "storage_location",
    "BLOCKED_CODES",
    "JOB_STATES",
    "OPERATIONS",
    "ORGANIZATION_LABEL",
    "PROJECT_LABEL",
    "LEASE_LABEL",
    "PROVIDER_KIND",
    "REFUSAL_CODES",
    "AdmissionPolicy",
    "BYOCKubernetesProvider",
    "DevicePlugin",
    "GPU_ISOLATION_ENV",
    "GpuNode",
    "GpuPool",
    "KubernetesClusterValidation",
    "KubernetesJobBlocked",
    "KubernetesJobCancelled",
    "KubernetesJobLease",
    "KubernetesJobLogs",
    "KubernetesJobRefused",
    "KubernetesJobRequest",
    "KubernetesJobStatus",
]

PROVIDER_KIND = "byoc_kubernetes"
OPERATIONS: tuple[str, ...] = (
    "validate",
    "estimate",
    "provision",
    "get_status",
    "get_logs",
    "terminate",
)
JOB_STATES: tuple[str, ...] = (
    "pending",
    "running",
    "succeeding",
    "succeeded",
    "failing",
    "failed",
    "terminating",
)
# REFUSED: the request or the tenant scope is wrong; nothing about the cluster is implied.
REFUSAL_CODES: tuple[str, ...] = (
    "invalid_request",
    "namespace_not_assigned_to_tenant",
    "namespace_project_unbound",
    "namespace_changed_during_admission",
    "holder_conflict",
    "job_not_found",
    "logs_not_available",
    # FTF-0808-F1: the job's lease was released or superseded before (or while) it was created.
    "lease_not_active",
    # FTF-0802-F1: a verified termination named another fencing epoch than the Job's lease.
    "stale_epoch",
)
# BLOCKED: the cluster could not be shown to be safe or its state could not be read.
BLOCKED_CODES: tuple[str, ...] = (
    "admission_not_configured",
    "admission_blocked",
    "gpu_capacity_unavailable",
    "cluster_unreachable",
    "job_create_failed",
    "job_state_unknown",
    "termination_unverified",
    "job_template_mutated",
    "log_redaction_failed",
    "gpu_isolation_violated",
    "cluster_permission_denied",
    "lease_store_not_configured",
    "lease_store_unavailable",
    "identity_key_not_configured",
)
ORGANIZATION_LABEL = "sovra.io/organization-id"
PROJECT_LABEL = "sovra.io/project-id"
LEASE_LABEL = "sovra.io/lease-id"
HOLDER_LABEL = "sovra.io/holder-digest"
FINGERPRINT_ANNOTATION = "sovra.io/request-fingerprint"
# P3c: the durable lease record (FTF-0803-P2 table, byoc_kubernetes row) and its fencing epoch.
LEASE_RECORD_ANNOTATION = "sovra.io/lease-record-id"
EPOCH_ANNOTATION = "sovra.io/fencing-epoch"
# P3c: the Job's signed resource identity, FTF-R002's job_identity envelope (HMAC-SHA256 over the
# organization, project, lease (job_id), fencing epoch, component and policy version).
IDENTITY_ANNOTATION = "sovra.io/job-identity"
IDENTITY_COMPONENT = "axolotl"
IDENTITY_POLICY_VERSION = "ftf-0804-byoc-kubernetes.v1"
LEASE_REF_PREFIX = "compute-lease:"
# sha256 of the Pod spec the API server returned for the server-side dry run (defaults applied).
ADMISSION_ANNOTATION = "sovra.io/server-defaulted-pod-spec-digest"
JOB_NAME_PREFIX = "sovra-job-"
KUBECTL_TIMEOUT_SECONDS = 60.0
DELETE_TIMEOUT_SECONDS = 180
MAX_HOLDER_REF_CHARS = 128
MAX_COMMAND_ARGS = 64
MAX_ARG_CHARS = 1024
# Bounded so the fetched text (limit + LOG_FETCH_MARGIN_BYTES) stays within FTF-0904's redaction
# input bound (packages/security/log_redaction.MAX_TEXT_LENGTH, 262144 characters).
MAX_LOG_BYTES = 248 * 1024
# Read past the limit, redact the whole text, then cut: a secret that straddles the limit is
# redacted before the cut, never returned half. An answer that reaches the fetch bound loses its
# last, incomplete line before redaction (a secret cut there could no longer be recognised).
LOG_FETCH_MARGIN_BYTES = 4096
DEFAULT_LOG_BYTES = 64 * 1024
MAX_DETAIL_CHARS = 240
SCRATCH_VOLUME = "scratch"
SCRATCH_MOUNT = "/tmp"
_PRINTABLE = re.compile(r"[\x21-\x7e]+")
# kubectl's exact answer for a container that has not started yet (kubelet `waiting to start`).
_NOT_STARTED = re.compile(
    r'Error from server \(BadRequest\): container "[^"]+" in pod "[^"]+" is waiting to start: \S'
)
# Environment variables through which a container runtime hands GPUs to a container regardless of
# its resource request (NVIDIA Container Toolkit). A job pod may carry none of them.
GPU_ISOLATION_ENV: tuple[str, ...] = ("NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES")
# The image of NVIDIA's Kubernetes device plugin (standalone or GPU-operator managed), by path.
_DEVICE_PLUGIN_IMAGE = re.compile(r"(^|/)nvidia/k8s-device-plugin([:@]|$)")
_TAINT_EFFECTS_BLOCKING = ("NoSchedule", "NoExecute")
# A Job name the sweeper may put in a reconciliation key (DNS-1123 label, FTF-0808-F2).
_JOB_NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_LABEL_KEY = re.compile(r"([a-z0-9.-]{1,253}/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
GPU_PRODUCT_LABEL = "nvidia.com/gpu.product"
# NVIDIA GPU Feature Discovery's per-device memory label, in MiB (total memory; no free memory).
GPU_MEMORY_LABEL = "nvidia.com/gpu.memory"
MIB = 1024 * 1024
# Plausibility ceiling for one device's memory label: no GPU ships with more than 1 TiB of device
# memory, so a larger value (a forged or corrupt label) is reported as implausible, never used.
MAX_GPU_MEMORY_MIB = 1024 * 1024
# Where a device fact came from: GPU Feature Discovery's node label, or why it is unknown.
FACT_PROVENANCE: tuple[str, ...] = ("node_label", "absent", "unreadable", "implausible")
MAX_GPUS_PER_JOB = 16
# Job conditions whose `status: Unknown` (or, for Suspended, `True`) leaves the state unknown.
_DECISIVE_CONDITIONS = (
    "Complete",
    "Failed",
    "Suspended",
    "FailureTarget",
    "SuccessCriteriaMet",
)
# Labels the Job controller adds to every Job's pod template, and the Job metadata field each
# one must equal (Kubernetes >= 1.27 sets both the legacy and the batch.kubernetes.io forms).
_CONTROLLER_LABELS = {
    "controller-uid": "uid",
    "batch.kubernetes.io/controller-uid": "uid",
    "job-name": "name",
    "batch.kubernetes.io/job-name": "name",
}
# The Pod-spec fields compared between the admitted (dry-run) Pod and the live Job's template.
# Pod-only admission plugins (DefaultTolerationSeconds, Priority) add tolerations / priority to a
# Pod but never to a template, so those are compared against what was sent instead.
_TEMPLATE_FIELDS = (
    "containers",
    "initContainers",
    "ephemeralContainers",
    "volumes",
    "securityContext",
    "serviceAccountName",
    "automountServiceAccountToken",
    "hostNetwork",
    "hostPID",
    "hostIPC",
    "hostUsers",
    "shareProcessNamespace",
    "restartPolicy",
    "runtimeClassName",
    "nodeName",
    "nodeSelector",
    "affinity",
)
_CONDITION_STATUSES = ("True", "False", "Unknown")


def _template_projection(
    job_spec: Mapping[str, object], pod_spec: Mapping[str, object], tolerations: object
) -> dict[str, object]:
    """What a Job's identity can bind: the compared Pod-spec fields (`_TEMPLATE_FIELDS`, of the
    admitted Pod or the live template), the template's tolerations (as sent) and the Job's own
    retry and deadline bounds."""
    return {
        **{field_: pod_spec.get(field_) for field_ in _TEMPLATE_FIELDS},
        "tolerations": tolerations,
        "backoffLimit": job_spec.get("backoffLimit"),
        "activeDeadlineSeconds": job_spec.get("activeDeadlineSeconds"),
    }


# --------------------------------------------------------------------------------------------
# Request and admission policy
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KubernetesJobRequest:
    """One training job. `holder_ref` is the job's own printable reference; asking again with the
    same reference and the same request replays the submission (no second Job)."""

    holder_ref: str
    image: str
    command: tuple[str, ...]
    cpu_millicores: int
    memory_mib: int
    ephemeral_storage_mib: int
    gpu_count: int
    active_deadline_seconds: int

    def fingerprint(self, organization_id: str, project_id: str) -> str:
        canonical = json.dumps(
            [
                organization_id,
                project_id,
                self.holder_ref,
                self.image,
                list(self.command),
                self.cpu_millicores,
                self.memory_mib,
                self.ephemeral_storage_mib,
                self.gpu_count,
                self.active_deadline_seconds,
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _request_valid(request: object) -> bool:
    if not isinstance(request, KubernetesJobRequest):
        return False
    command = request.command
    return (
        isinstance(request.holder_ref, str)
        and len(request.holder_ref) <= MAX_HOLDER_REF_CHARS
        and _PRINTABLE.fullmatch(request.holder_ref) is not None
        and isinstance(command, tuple)
        and 0 < len(command) <= MAX_COMMAND_ARGS
        and all(isinstance(a, str) and len(a) <= MAX_ARG_CHARS and "\x00" not in a for a in command)
        and _int_in(request.cpu_millicores, 10, 256_000)
        and _int_in(request.memory_mib, 16, 4 * 1024 * 1024)
        and _int_in(request.ephemeral_storage_mib, 1, 4 * 1024 * 1024)
        and _int_in(request.gpu_count, 0, MAX_GPUS_PER_JOB)
        and _int_in(request.active_deadline_seconds, 1, 7 * 24 * 3600)
    )


def storage_location(organization_id: str, project_id: str) -> tuple[str, str]:
    """(bucket, prefix) of one organisation's project: derived from the two ids, never taken from
    a request. The bucket is per (organisation, project), so a storage identity scoped to it
    cannot reach another tenant's or another project's objects; the prefix names both again."""
    digest = hashlib.sha256(f"{organization_id}\n{project_id}".encode()).hexdigest()[:24]
    return f"sovra-{digest}", f"org-{organization_id}/project-{project_id}/"


@dataclass(frozen=True)
class StorageDeclaration:
    """The tenant's declared object storage (FTF-0804-P4): the private endpoint (it must be the
    policy's allowed egress) and one identity mode. The bucket and prefix are not declared: the
    provider derives them from its organisation and project (`storage_location`)."""

    endpoint: Endpoint
    mode: str
    cloud: str | None = None
    binding: str | None = None
    secret_name: str | None = None

    def bound(self, organization_id: str, project_id: str) -> ObjectStorage:
        bucket, prefix = storage_location(organization_id, project_id)
        return ObjectStorage(
            endpoint=self.endpoint,
            bucket=bucket,
            prefix=prefix,
            mode=self.mode,
            cloud=self.cloud,
            binding=self.binding,
            secret_name=self.secret_name,
        )

    def __post_init__(self) -> None:
        # FTF-0805's own ObjectStorage validation, at configuration time (ValueError otherwise).
        self.bound(str(uuid.UUID(int=0)), str(uuid.UUID(int=0)))


@dataclass(frozen=True)
class AdmissionPolicy:
    """How FTF-0805 proves the namespace before each submission: the job's ServiceAccount and the
    labels the namespace's NetworkPolicy selects, the digest-pinned probe image, and one endpoint
    the job must reach and one it must not."""

    service_account: str
    job_labels: Mapping[str, str]
    probe_image: str
    allowed_egress: Endpoint
    denied_egress: Endpoint
    storage: StorageDeclaration | None = None
    # FTF-1003-P4: the serving declaration admission may honour, for a serving provider only.
    serving: ServingPodAllowance | None = None

    def __post_init__(self) -> None:
        if self.serving is not None and not isinstance(self.serving, ServingPodAllowance):
            raise ValueError("serving must be a ServingPodAllowance")
        if self.storage is not None and not isinstance(self.storage, StorageDeclaration):
            raise ValueError("storage must be a StorageDeclaration")
        # FTF-0805's own target validation, at configuration time: the ServiceAccount, the job
        # labels, the probe image's digest, the endpoints and the flag (ValueError otherwise).
        ProvisioningTarget(
            namespace="policy-check",
            service_account=self.service_account,
            job_labels=self.job_labels,
            job_image=self.probe_image,
            probe_image=self.probe_image,
            allowed_egress=self.allowed_egress,
            denied_egress=self.denied_egress,
            gpu_count=0,
            read_only_root_filesystem=True,
        )


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KubernetesJobLease:
    provider: Literal["byoc_kubernetes"]
    status: Literal["SUBMITTED"]
    lease_id: str
    holder_ref: str
    organization_id: str
    project_id: str
    namespace: str
    job_name: str
    job_uid: str
    image: str
    gpu_count: int
    request_fingerprint: str
    server_defaulted_pod_spec_digest: str
    submitted_at: str
    replayed: bool
    admission_evidence: Mapping[str, object] = field(default_factory=dict)
    lease_record_id: str = ""
    fencing_epoch: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "holder_ref": self.holder_ref,
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "namespace": self.namespace,
            "job_name": self.job_name,
            "job_uid": self.job_uid,
            "image": self.image,
            "gpu_count": self.gpu_count,
            "request_fingerprint": self.request_fingerprint,
            "server_defaulted_pod_spec_digest": self.server_defaulted_pod_spec_digest,
            "submitted_at": self.submitted_at,
            "replayed": self.replayed,
            "admission_evidence": dict(self.admission_evidence),
            "lease_record_id": self.lease_record_id,
            "fencing_epoch": self.fencing_epoch,
        }


@dataclass(frozen=True)
class KubernetesJobStatus:
    provider: Literal["byoc_kubernetes"]
    status: Literal["STATUS"]
    lease_id: str
    job_name: str
    job_uid: str
    state: str
    active: int
    ready: int
    succeeded: int
    failed: int
    start_time: str | None
    completion_time: str | None
    observed_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "job_name": self.job_name,
            "job_uid": self.job_uid,
            "state": self.state,
            "active": self.active,
            "ready": self.ready,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "start_time": self.start_time,
            "completion_time": self.completion_time,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class KubernetesJobLogs:
    provider: Literal["byoc_kubernetes"]
    status: Literal["LOGS"]
    lease_id: str
    pod_name: str
    text: str
    byte_count: int
    limit_bytes: int
    truncated: bool
    redacted: Literal[True]

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "pod_name": self.pod_name,
            "text": self.text,
            "byte_count": self.byte_count,
            "limit_bytes": self.limit_bytes,
            "truncated": self.truncated,
            "redacted": self.redacted,
        }


@dataclass(frozen=True)
class KubernetesJobCancelled:
    provider: Literal["byoc_kubernetes"]
    status: Literal["TERMINATED"]
    lease_id: str
    job_name: str
    job_uid: str
    verified: Literal[True]
    terminated_at: str
    # P3c: the Job's durable lease, released after the deletion was verified ("" when the Job
    # carries no lease record: it was submitted before leases were recorded).
    lease_record_id: str = ""
    lease_released: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "job_name": self.job_name,
            "job_uid": self.job_uid,
            "verified": self.verified,
            "terminated_at": self.terminated_at,
            "lease_record_id": self.lease_record_id,
            "lease_released": self.lease_released,
        }


@dataclass(frozen=True)
class KubernetesJobRefused:
    provider: Literal["byoc_kubernetes"]
    status: Literal["REFUSED"]
    operation: str
    code: str
    detail: str

    def __post_init__(self) -> None:
        if self.operation not in OPERATIONS or self.code not in REFUSAL_CODES:
            raise ValueError("unknown operation or refusal code")

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "operation": self.operation,
            "code": self.code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class KubernetesJobBlocked:
    provider: Literal["byoc_kubernetes"]
    status: Literal["BLOCKED"]
    operation: str
    code: str
    detail: str
    blocked_external: bool
    findings: tuple[Mapping[str, str], ...] = ()
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.operation not in OPERATIONS or self.code not in BLOCKED_CODES:
            raise ValueError("unknown operation or blocked code")

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "operation": self.operation,
            "code": self.code,
            "detail": self.detail,
            "blocked_external": self.blocked_external,
            "findings": [dict(f) for f in self.findings],
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class KubernetesClusterValidation:
    """The cluster is reachable and identified, the namespace is this tenant's, and the GPU pool
    is reported as found. `gpu_pool.ready` is false (with its blocker) when no GPU job could run:
    that is reported, never hidden, and CPU jobs are still possible."""

    provider: Literal["byoc_kubernetes"]
    status: Literal["AVAILABLE"]
    organization_id: str
    project_id: str
    namespace: str
    server_version: str
    kube_system_uid: str
    gpu_pool: Mapping[str, object]
    gpu_toleration_keys: tuple[str, ...]
    observed_at: str
    admission_controls: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "admission_controls": dict(self.admission_controls),
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "namespace": self.namespace,
            "server_version": self.server_version,
            "kube_system_uid": self.kube_system_uid,
            "gpu_pool": dict(self.gpu_pool),
            "gpu_toleration_keys": list(self.gpu_toleration_keys),
            "observed_at": self.observed_at,
        }


Unsuccessful = KubernetesJobRefused | KubernetesJobBlocked
ValidateResult = KubernetesClusterValidation | Unsuccessful
ProvisionResult = KubernetesJobLease | Unsuccessful
StatusResult = KubernetesJobStatus | Unsuccessful
LogsResult = KubernetesJobLogs | Unsuccessful
TerminateResult = KubernetesJobCancelled | Unsuccessful


_Op = TypeVar("_Op", bound=Callable[..., object])


def _observed(operation: str) -> Callable[[_Op], _Op]:
    """Times one Section 18 operation and hands its content-free events to the provider's sink."""

    def wrap(method: _Op) -> _Op:
        @functools.wraps(method)
        def run(self: BYOCKubernetesProvider, *args: object, **kwargs: object) -> object:
            started = self._timer()
            result = method(self, *args, **kwargs)
            try:
                self._emit(operation, result, self._timer() - started, args)
            except Exception:  # noqa: BLE001, S110 -- telemetry never changes an operation's result
                pass
            return result

        return cast(_Op, run)

    return wrap


def _estimate_blocked(code: str, detail: str, external: bool = False) -> BlockedEstimate:
    return BlockedEstimate(
        provider="byoc_kubernetes",
        code=code,
        detail=detail[:MAX_DETAIL_CHARS],
        blocked_external=external,
    )


def _refused(operation: str, code: str, detail: str) -> KubernetesJobRefused:
    return KubernetesJobRefused(
        "byoc_kubernetes", "REFUSED", operation, code, detail[:MAX_DETAIL_CHARS]
    )


class _RecordUnwritten(RuntimeError):
    """FTF-0808-F2: the provision's reconciliation record could not be written (the reason)."""


_T = TypeVar("_T")


def _run_store(call: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """FTF-0808-F2: drive the async reconciliation store from this synchronous provider (a
    worker thread or the synchronous CLI). Refused inside a running event loop, where blocking
    it would stall every other task: the record is then `record_unwritten`, never skipped."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(call())
    raise _RecordUnwritten("the reconciliation store cannot be driven inside a running event loop")


def _blocked(
    operation: str,
    code: str,
    detail: str,
    *,
    blocked_external: bool = False,
    findings: tuple[Mapping[str, str], ...] = (),
    evidence: Mapping[str, object] | None = None,
) -> KubernetesJobBlocked:
    return KubernetesJobBlocked(
        "byoc_kubernetes",
        "BLOCKED",
        operation,
        code,
        detail[:MAX_DETAIL_CHARS],
        blocked_external,
        findings,
        dict(evidence or {}),
    )


def _first_line(result: KubectlResult) -> str:
    text = (result.stderr or result.stdout).strip().splitlines()
    return f"exit {result.returncode}: {text[0] if text else ''}"


def _api_error(result: KubectlResult, reason: str) -> bool:
    """True when kubectl reports the API server's structured `reason` (NotFound, AlreadyExists),
    in the exact form kubectl prints it: `Error from server (<reason>): ...`."""
    marker = f"Error from server ({reason}):"
    return any(line.startswith(marker) for line in result.stderr.splitlines())


def _digest(obj: object) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return value if str(parsed) == value else None


class _Malformed(Exception):
    """A cluster answer whose shape is not what the Kubernetes API serves."""


@dataclass(frozen=True)
class GpuNode:
    """One node that advertises `nvidia.com/gpu`, as the API server reports it."""

    name: str
    allocatable_gpus: int
    product: str | None
    memory_mib: int | None
    ready: bool
    schedulable: bool
    blocking_taints: tuple[tuple[str, str, str], ...]
    untolerated_taints: tuple[str, ...]
    # A Ready pod of an NVIDIA device-plugin DaemonSet runs on this node (P2 L2 advisory 3).
    device_plugin_ready: bool = False
    memory_provenance: str = "absent"

    @property
    def eligible(self) -> bool:
        return self.ready and self.schedulable and not self.untolerated_taints

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "allocatable_gpus": self.allocatable_gpus,
            "product": self.product,
            "memory_mib": self.memory_mib,
            "memory_provenance": self.memory_provenance,
            "ready": self.ready,
            "schedulable": self.schedulable,
            "blocking_taints": [list(t) for t in self.blocking_taints],
            "untolerated_taints": list(self.untolerated_taints),
            "eligible": self.eligible,
            "device_plugin_ready": self.device_plugin_ready,
        }


@dataclass(frozen=True)
class DevicePlugin:
    """One DaemonSet running NVIDIA's device plugin image, and the nodes where one of its own pods
    (owned by this DaemonSet's uid, running that image) is Ready."""

    namespace: str
    name: str
    desired: int
    ready: int
    uid: str = ""
    selector: tuple[tuple[str, str], ...] = ()
    ready_nodes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "namespace": self.namespace,
            "name": self.name,
            "desired": self.desired,
            "ready": self.ready,
            "ready_nodes": list(self.ready_nodes),
        }


@dataclass(frozen=True)
class GpuPool:
    """The cluster's GPU node pool and device plugins, discovered from live objects."""

    nodes: tuple[GpuNode, ...]
    device_plugins: tuple[DevicePlugin, ...]

    @property
    def max_eligible_gpus(self) -> int:
        return max([n.allocatable_gpus for n in self.nodes if n.eligible], default=0)

    def fitting(self, gpu_count: int) -> tuple[GpuNode, ...]:
        """The eligible nodes large enough to take a job of `gpu_count` GPUs whose own device
        plugin pod is Ready (a DaemonSet that is ready elsewhere does not count)."""
        return tuple(
            n
            for n in self.nodes
            if n.eligible and n.device_plugin_ready and n.allocatable_gpus >= gpu_count
        )

    @property
    def plugin_ready(self) -> bool:
        return any(n.eligible and n.device_plugin_ready for n in self.nodes)

    def blocker(self, gpu_count: int) -> str | None:
        """Why `gpu_count` GPUs cannot be scheduled here, or None when they can."""
        missing = []
        if not self.plugin_ready:
            missing.append("no ready NVIDIA device plugin pod on an eligible GPU node")
        if self.max_eligible_gpus < gpu_count:
            missing.append(
                f"no eligible node advertises {gpu_count} {GPU_RESOURCE}"
                f" (largest eligible: {self.max_eligible_gpus})"
            )
        elif self.plugin_ready and not self.fitting(gpu_count):
            missing.append(
                f"no eligible node with {gpu_count} {GPU_RESOURCE} runs a ready device plugin pod"
            )
        if not missing:
            return None
        return "; ".join(missing) + "; a GPU node pool with the NVIDIA device plugin is required"

    def tolerations(self, gpu_count: int) -> list[dict[str, str]]:
        """Exactly the blocking taints of the nodes that could take this job, all of them on
        operator-approved keys (an untolerated taint already made its node ineligible)."""
        seen = sorted({t for n in self.fitting(gpu_count) for t in n.blocking_taints})
        out = []
        for key, value, effect in seen:
            tol = {"key": key, "operator": "Equal", "value": value, "effect": effect}
            if not value:
                tol = {"key": key, "operator": "Exists", "effect": effect}
            out.append(tol)
        return out

    def to_dict(self, gpu_count: int = 1) -> dict[str, object]:
        blocker = self.blocker(gpu_count)
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "device_plugins": [d.to_dict() for d in self.device_plugins],
            "max_eligible_gpus": self.max_eligible_gpus,
            "ready": blocker is None,
            "blocker": blocker,
        }


def _items(listed: object) -> list:
    """The `items` of a list answer; a missing or non-list `items` is malformed."""
    if not isinstance(listed, dict) or not isinstance(listed.get("items"), list):
        raise _Malformed("the list answer has no items list")
    return listed["items"]


def _list_of_objects(parent: dict, key: str) -> list[dict]:
    value = parent.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise _Malformed(f"{key} is not a list of objects")
    return value


def _count(value: object, what: str) -> int:
    if value is None:
        return 0
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise _Malformed(f"{what} is not a count")


def _gpu_node(node: object, tolerated: tuple[str, ...]) -> GpuNode | None:
    metadata = _object(node, "metadata")
    status = _object(node, "status")
    spec = _object(node, "spec")
    name = metadata.get("name")
    if not isinstance(name, str) or not name:
        raise _Malformed("a node has no name")
    gpus = _count(_object(status, "allocatable").get(GPU_RESOURCE), "allocatable gpu")
    ready = any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in _list_of_objects(status, "conditions")
    )
    taints = []
    for t in _list_of_objects(spec, "taints"):
        key, value, effect = t.get("key"), t.get("value", ""), t.get("effect")
        if not isinstance(key, str) or not isinstance(value, str) or not isinstance(effect, str):
            raise _Malformed("a taint is malformed")
        if effect in _TAINT_EFFECTS_BLOCKING:
            taints.append((key, value, effect))
    if gpus == 0:
        return None
    labels = _object(metadata, "labels")
    product = labels.get(GPU_PRODUCT_LABEL)
    memory_mib, memory_provenance = _memory_mib(labels.get(GPU_MEMORY_LABEL))
    return GpuNode(
        name=name,
        allocatable_gpus=gpus,
        product=product if isinstance(product, str) and product else None,
        memory_mib=memory_mib,
        memory_provenance=memory_provenance,
        ready=ready,
        schedulable=spec.get("unschedulable") is not True,
        blocking_taints=tuple(sorted(taints)),
        untolerated_taints=tuple(sorted({k for k, _, _ in taints if k not in tolerated})),
    )


def _memory_mib(label: object) -> tuple[int | None, str]:
    """GPU Feature Discovery's memory label as MiB, with its provenance. Absent, unreadable (empty,
    signed, non-ASCII digits) and implausible (zero, or above MAX_GPU_MEMORY_MIB) values stay
    unknown: they are reported, never used."""
    if label is None:
        return None, "absent"
    if not isinstance(label, str) or re.fullmatch(r"[0-9]+", label) is None:
        return None, "unreadable"
    mib = int(label)
    if not 0 < mib <= MAX_GPU_MEMORY_MIB:
        return None, "implausible"
    return mib, "node_label"


def _device_plugin(daemonset: object) -> DevicePlugin | None:
    metadata = _object(daemonset, "metadata")
    template = _object(_object(daemonset, "spec"), "template")
    containers = _list_of_objects(_object(template, "spec"), "containers")
    images = [c.get("image") for c in containers]
    if not all(isinstance(i, str) for i in images):
        raise _Malformed("a container image is not a string")
    if not any(_DEVICE_PLUGIN_IMAGE.search(str(i).split("@")[0]) for i in images):
        return None
    status = _object(daemonset, "status")
    selector = _object(_object(_object(daemonset, "spec"), "selector"), "matchLabels")
    if not all(isinstance(v, str) for v in selector.values()):
        raise _Malformed("a selector label is not a string")
    uid = metadata.get("uid")
    return DevicePlugin(
        namespace=str(metadata.get("namespace", "")),
        name=str(metadata.get("name", "")),
        desired=_count(status.get("desiredNumberScheduled"), "desiredNumberScheduled"),
        ready=_count(status.get("numberReady"), "numberReady"),
        uid=uid if isinstance(uid, str) else "",
        selector=tuple(sorted(selector.items())),
    )


def _plugin_ready_nodes(plugin: DevicePlugin, pods: object) -> tuple[str, ...]:
    """The nodes where a pod OWNED by this DaemonSet (its uid, as controller) runs the device
    plugin image and is Ready. A look-alike pod, or one that is not Ready, does not count."""
    uid = plugin.uid
    if not uid:
        return ()
    nodes = set()
    for pod in _items(pods):
        metadata, spec, status = (_object(pod, k) for k in ("metadata", "spec", "status"))
        owners = _list_of_objects(metadata, "ownerReferences")
        owned = any(
            (o.get("kind"), o.get("uid"), o.get("controller")) == ("DaemonSet", uid, True)
            for o in owners
        )
        images = [c.get("image") for c in _list_of_objects(spec, "containers")]
        runs_plugin = any(
            isinstance(i, str) and _DEVICE_PLUGIN_IMAGE.search(i.split("@")[0]) for i in images
        )
        ready = any(
            (c.get("type"), c.get("status")) == ("Ready", "True")
            for c in _list_of_objects(status, "conditions")
        )
        node = spec.get("nodeName")
        if owned and runs_plugin and ready and isinstance(node, str) and node:
            nodes.add(node)
    return tuple(sorted(nodes))


def _gpu_pool(
    nodes: object, plugins: Sequence[DevicePlugin], tolerated: tuple[str, ...]
) -> GpuPool:
    """Raises _Malformed for any answer whose shape the Kubernetes API would not serve."""
    found = [_gpu_node(n, tolerated) for n in _items(nodes)]
    covered = {n for p in plugins for n in p.ready_nodes}
    return GpuPool(
        nodes=tuple(
            sorted(
                (replace(n, device_plugin_ready=n.name in covered) for n in found if n),
                key=lambda n: n.name,
            )
        ),
        device_plugins=tuple(sorted(plugins, key=lambda d: (d.namespace, d.name))),
    )


def _isolation_violations(pod: Mapping[str, object], gpu_count: int) -> list[str]:
    """GPU isolation on the pod the API server admitted: no container may get GPUs except the
    main one through its explicit request, and none may carry the runtime's GPU env switches."""
    spec = pod.get("spec")
    if not isinstance(spec, dict):
        return ["the admitted pod has no spec"]
    containers = [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]
    out = []
    for index, c in enumerate(containers):
        name = str(c.get("name", index))
        for env in c.get("env") or []:
            if env.get("name") in GPU_ISOLATION_ENV:
                out.append(f"{name}: env {env.get('name')}")
        if c.get("envFrom"):
            out.append(f"{name}: envFrom")
        resources = c.get("resources") or {}
        expected = gpu_count if c is (spec.get("containers") or [None])[0] else 0
        for kind in ("limits", "requests"):
            actual = (resources.get(kind) or {}).get(GPU_RESOURCE, "0")
            if str(actual) != str(expected):
                out.append(f"{name}: {kind} {GPU_RESOURCE}={actual}, expected {expected}")
    return out


def _object(parent: object, key: str) -> dict:
    """`parent[key]` as a JSON object ({} when absent or null); anything else raises _Malformed."""
    if not isinstance(parent, dict):
        raise _Malformed(f"{key}: parent is not an object")
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _Malformed(f"{key} is not an object")
    return value


def _conditions(status: object) -> dict[str, str] | None:
    """A Job's conditions as {type: status}, or None when the status object is malformed."""
    if not isinstance(status, dict):
        return None
    raw = status.get("conditions") or []
    if not isinstance(raw, list):
        return None
    out: dict[str, str] = {}
    for c in raw:
        if (
            not isinstance(c, dict)
            or not isinstance(c.get("type"), str)
            or c.get("status") not in _CONDITION_STATUSES
            or c["type"] in out
        ):
            return None
        out[c["type"]] = c["status"]
    return out


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


class _ClusterUnreadable(Exception):
    """A read the provider needed could not be made; the caller turns it into BLOCKED."""


class _ClusterForbidden(_ClusterUnreadable):
    """The API server answered Forbidden: this identity lacks the RBAC verb, the cluster is up."""


# FTF-0809: the most Jobs one orphan sweep pass reads from one namespace. A larger listing is
# BLOCKED (`job_state_unknown`) and alerts: a pass never works on a silently cut inventory.
MAX_SWEEP_JOBS = 500
# kubectl's wording for a credential the API server rejected (HTTP 401) or a context with none.
_CREDENTIAL_MARKERS: tuple[str, ...] = (
    "Error from server (Unauthorized):",
    "Error from server (Forbidden):",
    "error: You must be logged in to the server",
)
# Anywhere in a line: a kubeconfig credential plugin (exec) or token refresh that failed, or the
# API server asking for credentials. The cause is authentication, never reachability.
_CREDENTIAL_FRAGMENTS: tuple[str, ...] = (
    "getting credentials: exec",
    "the server has asked for the client to provide credentials",
    "failed to refresh token",
    "cannot fetch token",
)
_CREDENTIAL_FRAGMENT = re.compile("|".join(re.escape(f) for f in _CREDENTIAL_FRAGMENTS))


@dataclass(frozen=True)
class SweptJob:
    """One Job the orphan sweeper saw under this tenant's labels (FTF-0809), content-free.

    `signed` is true only when the Job's signed identity verifies with this provider's key for
    exactly this organization, project and lease; `lease_record_id` is then the durable lease the
    identity names (signed, so it cannot be swapped). Nothing else about the Job is believed."""

    lease_id: str | None
    lease_record_id: str | None
    signed: bool
    # FTF-0808-F2: the signed Job's name (a DNS-1123 name), the job part of the one distinct
    # reconciliation key a provision writes when the lease's own record is already CLEARED.
    job_name: str | None = None


def _sweep_read(kubectl: Kubectl, args: Sequence[str]) -> dict:
    """One read for the orphan sweeper (FTF-0809). A rejected or missing credential is
    `_ClusterForbidden` (the sweeper alerts `credentials_lost`); any other failure is
    `_ClusterUnreadable`. NotFound is not an answer here: every read must exist."""
    result = kubectl([*args, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS)
    if result.returncode != 0:
        lines = (result.stderr or "").splitlines()
        if any(line.startswith(_CREDENTIAL_MARKERS) for line in lines) or any(
            _CREDENTIAL_FRAGMENT.search(line) for line in lines
        ):
            raise _ClusterForbidden(_first_line(result))
        raise _ClusterUnreadable(_first_line(result))
    try:
        parsed = json.loads(result.stdout)
    except ValueError as exc:
        raise _ClusterUnreadable("not JSON") from exc
    if not isinstance(parsed, dict):
        raise _ClusterUnreadable("not a JSON object")
    return parsed


# FTF-0809 discovery bounds: a larger listing is BLOCKED (never a silently cut inventory).
MAX_SWEEP_NAMESPACES = 500
MAX_SWEEP_CLUSTER_JOBS = 5000


@dataclass(frozen=True)
class SweepBinding:
    """One namespace bound to one organization and project by FTF-0804's labels (both canonical
    UUIDs): one scope the sweeper visits."""

    organization_id: str
    project_id: str
    namespace: str


@dataclass(frozen=True)
class SweepDiscovery:
    """What one cluster shows the sweeper (FTF-0809, Control-plane ruling: enumerate from the
    live cluster). Counts only for what is never touched; no name leaves the provider."""

    kube_system_uid: str
    bindings: tuple[SweepBinding, ...]
    # Namespaces carrying the organization label without a valid organization AND project binding.
    invalid_namespaces: int
    # Namespaces that hold Factory-labelled Jobs but are not a valid binding.
    unbound_job_namespaces: int
    # Factory-labelled Jobs whose organization or project label differs from their namespace's.
    conflicting_jobs: int

    def scope_digest(self, binding: SweepBinding) -> str:
        return scope_digest(PROVIDER_KIND, self.kube_system_uid, binding.namespace)


def discover_sweep_scopes(kubectl: Kubectl) -> SweepDiscovery | KubernetesJobBlocked:
    """FTF-0809: the scopes of one cluster, from live objects only: the kube-system UID, every
    namespace carrying the organization label (a binding needs canonical organization AND project
    UUIDs) and every Job carrying it, in any namespace. A label can only point a pass at an
    organization; ownership is still decided per Job by that organization's signature, lease
    and scope digest. An unreadable or oversized answer is BLOCKED."""
    operation = "get_status"
    try:
        kube_system = _sweep_read(kubectl, ("get", "namespace", "kube-system"))
        uid = _object(kube_system, "metadata").get("uid")
        namespaces = _sweep_read(kubectl, ("get", "namespaces", "-l", ORGANIZATION_LABEL))
        jobs = _sweep_read(kubectl, ("get", "jobs", "--all-namespaces", "-l", ORGANIZATION_LABEL))
    except _ClusterForbidden as exc:
        return _blocked(operation, "cluster_permission_denied", str(exc))
    except (_ClusterUnreadable, _Malformed) as exc:
        return _blocked(operation, "cluster_unreachable", str(exc))
    if not isinstance(uid, str) or not uid or "\n" in uid:
        return _blocked(operation, "cluster_unreachable", "kube-system has no uid")
    ns_items, job_items = namespaces.get("items"), jobs.get("items")
    if not isinstance(ns_items, list) or not isinstance(job_items, list):
        return _blocked(operation, "cluster_unreachable", "a list has no items")
    if len(ns_items) > MAX_SWEEP_NAMESPACES or len(job_items) > MAX_SWEEP_CLUSTER_JOBS:
        return _blocked(operation, "job_state_unknown", "too many objects for one sweep pass")
    bound: dict[str, tuple[str, str]] = {}
    invalid = 0
    for item in ns_items:
        metadata = _dict(_dict(item).get("metadata"))
        labels = _dict(metadata.get("labels"))
        name = metadata.get("name")
        org = _canonical_uuid(labels.get(ORGANIZATION_LABEL))
        project = _canonical_uuid(labels.get(PROJECT_LABEL))
        if not isinstance(name, str) or not name or org is None or project is None:
            invalid += 1
            continue
        bound[name] = (org, project)
    unbound: set[str] = set()
    conflicting = 0
    for item in job_items:
        metadata = _dict(_dict(item).get("metadata"))
        labels = _dict(metadata.get("labels"))
        namespace = metadata.get("namespace")
        where = bound.get(namespace) if isinstance(namespace, str) else None
        if where is None:
            unbound.add(str(namespace))
        elif (labels.get(ORGANIZATION_LABEL), labels.get(PROJECT_LABEL)) != where:
            conflicting += 1
    return SweepDiscovery(
        kube_system_uid=uid,
        bindings=tuple(
            SweepBinding(organization_id=org, project_id=project, namespace=name)
            for name, (org, project) in sorted(bound.items())
        ),
        invalid_namespaces=invalid,
        unbound_job_namespaces=len(unbound),
        conflicting_jobs=conflicting,
    )


@dataclass(frozen=True)
class SweepInventory:
    """What one sweep pass read from the cluster: the live scope digest and the Jobs."""

    scope: str
    jobs: tuple[SweptJob, ...]


# --------------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JobLeaseRow:
    """One stored `byoc_kubernetes` lease (FTF-0803-P2 table, migration 0051) as plain values."""

    lease_record_id: str
    holder_ref: str
    resource_id: str
    state: str
    fencing_epoch: int
    # 0054: where the Job lives (sha256 of provider, kube-system UID, namespace); None only on a
    # row from before 0054, which verified termination treats as unverified.
    scope_digest: str | None = None


class JobLeaseStore(Protocol):
    """The durable lease store for Kubernetes Jobs, bound to one organization (row-level security
    decides what an id can see). A refusal raises `LeaseStoreRefused` with its code; any other
    exception is a store fault. The fencing epoch is the store's, never the caller's."""

    def acquire(
        self, holder_ref: str, resource_id: str, scope_digest: str
    ) -> tuple[JobLeaseRow, bool]: ...

    def get(self, lease_record_id: uuid.UUID) -> JobLeaseRow: ...

    def release(
        self, lease_record_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> tuple[JobLeaseRow, bool]: ...

    def find(self, resource_id: str) -> JobLeaseRow | None: ...


class BYOCKubernetesProvider:
    """`byoc_kubernetes` ComputeProvider bound to one organization, one project and one namespace
    of one cluster (`kubectl` carries the kubeconfig context). With no `admission` policy every
    submission is BLOCKED (`admission_not_configured`): nothing runs on an unproven namespace."""

    kind = PROVIDER_KIND
    # What admission is told this provider's pods are. Only a serving provider says "serving";
    # a serving declaration in the policy of any other provider is an admission finding.
    WORKLOAD = "training"

    def __init__(
        self,
        *,
        kubectl: Kubectl,
        organization_id: str,
        project_id: str,
        namespace: str,
        admission: AdmissionPolicy | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        admit: Callable[..., object] = admit_provisioning,
        gpu_toleration_keys: tuple[str, ...] = (GPU_RESOURCE,),
        controls: Callable[..., object] = validate_cluster_controls,
        events: Callable[[TelemetryEvent], None] = lambda event: None,
        timer: Callable[[], float] = time.monotonic,
        job_leases: JobLeaseStore | None = None,
        identity_key: bytes | None = None,
        cost_reader: CostReader | None = None,
        reconciliation_store_for: Callable[[str], ReconciliationStore | None] | None = None,
    ) -> None:
        org, project = _canonical_uuid(organization_id), _canonical_uuid(project_id)
        if org is None or project is None:
            raise ValueError("organization_id and project_id must be canonical UUIDs")
        if not isinstance(namespace, str) or not re.fullmatch(
            r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", namespace
        ):
            raise ValueError("namespace must be a DNS-1123 label")
        self._kubectl = kubectl
        self._org = org
        self._project = project
        self._namespace = namespace
        if (
            not isinstance(gpu_toleration_keys, tuple)
            or len(gpu_toleration_keys) > 16
            or not all(isinstance(k, str) and _LABEL_KEY.fullmatch(k) for k in gpu_toleration_keys)
        ):
            raise ValueError("gpu_toleration_keys must be a tuple of up to 16 taint keys")
        self._admission = admission
        self._clock = clock
        self._admit = admit
        self._controls = controls
        self._events = events
        self._timer = timer
        self._job_leases = job_leases
        self._cost_reader = cost_reader
        if identity_key is not None and (type(identity_key) is not bytes or len(identity_key) < 32):
            raise ValueError("the job identity key must be at least 32 bytes")
        self._identity_key = identity_key
        self._tolerated = gpu_toleration_keys
        # FTF-0808-F2: the tenant's reconciliation store for a scope digest (the lease's), used
        # only when a provision's own cleanup could not be verified. None: nothing is recorded,
        # and the result says so (`record_unwritten`) with an alert.
        self._reconciliation_store_for = reconciliation_store_for

    # -- helpers -------------------------------------------------------------------------------

    def _emit(self, operation: str, result: object, seconds: float, args: tuple) -> None:
        """One FTF-0903 `span` (timing, ok/error, the typed code) and one `log` (request and job
        identity, the state or typed code) per operation: content-free by construction, never a
        detail, a log line, a name from the cluster or a count that was not measured."""
        sink = self._events
        request_id = str(uuid.uuid4())
        code = getattr(result, "code", None)
        status = getattr(result, "status", None)
        span: dict[str, object] = {
            "span_id": request_id,
            "name": f"{PROVIDER_KIND}_{operation}",
            "duration_ms": round(max(seconds, 0.0) * 1000, 3),
            "status": "ok" if code is None else "error",
        }
        level = {"REFUSED": "warning", "BLOCKED": "error"}.get(str(status), "info")
        message = code if code is not None else getattr(result, "state", str(status).lower())
        log: dict[str, object] = {"request_id": request_id, "level": level, "message_code": message}
        if code is not None:
            span["error_code"] = code
        lease = getattr(result, "lease_id", None) or (args[0] if args else None)
        if _canonical_uuid(lease) is not None:
            log["job_id"] = lease
        sink(emit_event("span", span))
        sink(emit_event("log", log))

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat()

    def _get_json(self, args: Sequence[str]) -> dict | None:
        """One `kubectl get ... -o json`: the object, None for NotFound, or _ClusterUnreadable."""
        result = self._kubectl([*args, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS)
        if result.returncode != 0:
            if _api_error(result, "NotFound"):
                return None
            if _api_error(result, "Forbidden"):
                raise _ClusterForbidden(_first_line(result))
            raise _ClusterUnreadable(_first_line(result))
        try:
            parsed = json.loads(result.stdout)
        except ValueError as exc:
            raise _ClusterUnreadable("not JSON") from exc
        if not isinstance(parsed, dict):
            raise _ClusterUnreadable("not a JSON object")
        return parsed

    def _tenant_labels(self) -> dict[str, str]:
        return {ORGANIZATION_LABEL: self._org, PROJECT_LABEL: self._project}

    def _owned(self, obj: Mapping[str, object], lease_id: str | None = None) -> bool:
        metadata = obj.get("metadata")
        labels = metadata.get("labels") if isinstance(metadata, dict) else None
        if not isinstance(labels, dict):
            return False
        expected = self._tenant_labels()
        if lease_id is not None:
            expected[LEASE_LABEL] = lease_id
        seen = {key: labels.get(key) for key in expected}
        return seen == expected

    def _selector(self, lease_id: str) -> str:
        return (
            f"{LEASE_LABEL}={lease_id},{ORGANIZATION_LABEL}={self._org},"
            f"{PROJECT_LABEL}={self._project}"
        )

    def _list(self, kind: str, lease_id: str) -> list[dict]:
        selector = self._selector(lease_id)
        listed = self._get_json(("-n", self._namespace, "get", kind, "-l", selector))
        items = (listed or {}).get("items")
        if not isinstance(items, list):
            raise _ClusterUnreadable(f"{kind} list has no items")
        return [i for i in items if isinstance(i, dict) and self._owned(i, lease_id)]

    def _job_for(self, operation: str, lease_id: str) -> dict | Unsuccessful:
        """The one Job this tenant owns under `lease_id`, or a typed refusal."""
        if _canonical_uuid(lease_id) is None:
            return _refused(operation, "invalid_request", "lease_id must be a canonical UUID")
        try:
            jobs = self._list("jobs", lease_id)
        except _ClusterUnreadable as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        if not jobs:
            return _refused(operation, "job_not_found", "no such job")
        if len(jobs) > 1:
            return _blocked(operation, "job_state_unknown", "more than one job carries this lease")
        if self._identity_key is None:
            return _blocked(
                operation, "identity_key_not_configured", "no job identity key is configured"
            )
        if not self._identity_holds(jobs[0], lease_id):
            # A missing, unsigned, foreign-key or other-scope identity: the same answer as no Job.
            return _refused(operation, "job_not_found", "no such job")
        return jobs[0]

    def _sign(
        self,
        lease_id: str,
        held: JobLeaseRow,
        request: KubernetesJobRequest,
        projection: Mapping[str, object],
    ) -> str:
        identity = mint_worker_job_identity(
            organization_id=uuid.UUID(self._org),
            project_id=uuid.UUID(self._project),
            job_id=uuid.UUID(lease_id),
            component_key=IDENTITY_COMPONENT,
            policy_version=IDENTITY_POLICY_VERSION,
            # The durable lease record is signed too: its annotation cannot be swapped.
            allowed_object_refs=frozenset({LEASE_REF_PREFIX + held.lease_record_id})
            | self._template_refs(projection),
            issued_at=self._clock(),
            ttl_seconds=min(MAX_TTL_SECONDS, request.active_deadline_seconds + 3600),
            fencing_epoch=held.fencing_epoch,
        )
        return sign_worker_job_identity(identity, signing_key=cast(bytes, self._identity_key))

    def _identity_holds(self, job: Mapping[str, object], lease_id: str) -> bool:
        """The Job's signed identity verifies with this provider's key and names exactly this
        organization, project, lease, epoch, component and policy. It is checked as of the Job's
        own creation time (the API server's), so a long Job stays reachable after the envelope's
        expiry but an envelope already expired when the Job was created never verifies."""
        metadata = _dict(job.get("metadata"))
        annotations = _dict(metadata.get("annotations"))
        token, epoch = annotations.get(IDENTITY_ANNOTATION), annotations.get(EPOCH_ANNOTATION)
        record = annotations.get(LEASE_RECORD_ANNOTATION)
        template = _dict(_dict(_dict(job.get("spec")).get("template")).get("spec"))
        try:
            created = datetime.fromisoformat(str(metadata.get("creationTimestamp")))
            # A missing or non-string token, or a naive creation time, is refused by the verifier.
            identity = verify_worker_job_identity(
                cast(str, token), signing_key=cast(bytes, self._identity_key), now=created
            )
        except (ValueError, WorkerJobIdentityError):
            return False
        claimed = (
            identity.organization_id,
            identity.project_id,
            identity.job_id,
            str(identity.fencing_epoch),
            identity.component_key,
            identity.policy_version,
            identity.allowed_object_refs,
        )
        return claimed == (
            uuid.UUID(self._org),
            uuid.UUID(self._project),
            uuid.UUID(lease_id),
            epoch,
            IDENTITY_COMPONENT,
            IDENTITY_POLICY_VERSION,
            frozenset({f"{LEASE_REF_PREFIX}{record}"})
            | self._template_refs(
                _template_projection(_dict(job.get("spec")), template, template.get("tolerations"))
            ),
        )

    def _template_refs(self, projection: Mapping[str, object]) -> frozenset[str]:
        """Object refs that bind the Job's pod template into its signed identity. None here; a
        subclass whose template carries state the record depends on (the serving pod's plan,
        image, probe) binds a digest of it. Signed from the ADMITTED pod and verified against the
        live template: creation already requires the two to be equal on these fields
        (`_template_drift`), so any later difference (a recreated Job) never verifies."""
        return frozenset()

    def _job_name(self, holder_ref: str) -> str:
        digest = hashlib.sha256(f"{self._org}\n{self._project}\n{holder_ref}".encode()).hexdigest()
        return JOB_NAME_PREFIX + digest[:20]

    def _lease_from_job(
        self,
        job: Mapping[str, object],
        request: KubernetesJobRequest,
        fingerprint: str,
        replayed: bool,
        admission_evidence: Mapping[str, object],
        held: JobLeaseRow,
    ) -> KubernetesJobLease:
        metadata = job["metadata"]
        assert isinstance(metadata, dict)
        labels = metadata.get("labels") or {}
        annotations = metadata.get("annotations") or {}
        return KubernetesJobLease(
            provider="byoc_kubernetes",
            status="SUBMITTED",
            lease_id=str(labels.get(LEASE_LABEL)),
            holder_ref=request.holder_ref,
            organization_id=self._org,
            project_id=self._project,
            namespace=self._namespace,
            job_name=str(metadata.get("name")),
            job_uid=str(metadata.get("uid")),
            image=request.image,
            gpu_count=request.gpu_count,
            request_fingerprint=fingerprint,
            server_defaulted_pod_spec_digest=str(annotations.get(ADMISSION_ANNOTATION, "")),
            submitted_at=str(metadata.get("creationTimestamp")),
            replayed=replayed,
            admission_evidence=admission_evidence,
            lease_record_id=held.lease_record_id,
            fencing_epoch=held.fencing_epoch,
        )

    def _existing(
        self, job: Mapping[str, object], request: KubernetesJobRequest, fingerprint: str
    ) -> ProvisionResult:
        """A Job already exists under this holder's name: replay it or refuse."""
        metadata = job.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        annotations = metadata.get("annotations")
        lease = (metadata.get("labels") or {}).get(LEASE_LABEL)
        if (
            not self._owned(job)
            or _canonical_uuid(lease) is None
            or not isinstance(annotations, dict)
            or annotations.get(FINGERPRINT_ANNOTATION)
            != request.fingerprint(self._org, self._project)
        ):
            return _refused(
                "provision", "holder_conflict", "the holder already has a different job"
            )
        if not self._identity_holds(job, str(lease)):
            return _refused(
                "provision", "holder_conflict", "the holder's job carries no valid identity"
            )
        # FTF-0809-P2a (FTF-0808-F1 certification, ruling (i)): a released lease is final for
        # its Job. A Job whose newest lease is released is being (or was) terminated: re-adopting
        # it under a new lease would race the verified delete and leave a live lease on a gone
        # Job. Store faults are BLOCKED, never a re-adoption.
        try:
            newest = cast(JobLeaseStore, self._job_leases).find(str(lease))
        except Exception as exc:  # noqa: BLE001 -- an unreadable lease never re-adopts
            detail = f"the job's lease could not be read: {type(exc).__name__}"
            return _blocked("provision", "lease_store_unavailable", detail)
        if newest is not None and (newest.state,) != ("active",):
            return _refused("provision", "lease_not_active", "the job's lease was released")
        held = self._acquire(request.holder_ref, str(lease))
        if not isinstance(held, JobLeaseRow):
            return held
        if newest is not None and (held.lease_record_id,) != (newest.lease_record_id,):
            # Released between the read and the acquire: the new lease is given back.
            return self._release_after(
                _refused("provision", "lease_not_active", "the job's lease was released"), held
            )
        return self._lease_from_job(job, request, fingerprint, True, {}, held)

    def _cluster_scope(self, operation: str) -> str | KubernetesJobBlocked:
        """Where this provider's Jobs live, read live: sha256 of the provider, the cluster's
        kube-system namespace UID (a context name can be reused for another cluster; the UID
        cannot) and the namespace. An unreadable UID is BLOCKED, never a guess."""
        try:
            kube_system = self._get_json(("get", "namespace", "kube-system"))
            uid = _object(kube_system or {}, "metadata").get("uid")
        except (_ClusterUnreadable, _Malformed) as exc:
            return _blocked(operation, "cluster_unreachable", f"cluster identity: {exc}")
        if not isinstance(uid, str) or not uid or "\n" in uid:
            return _blocked(operation, "cluster_unreachable", "kube-system has no uid")
        return scope_digest(PROVIDER_KIND, uid, self._namespace)

    @property
    def lease_store_configured(self) -> bool:
        return self._job_leases is not None

    def cluster_scope_now(self) -> str | KubernetesJobBlocked:
        """FTF-0808-P2-F1: the live scope digest verified termination compares and records."""
        return self._cluster_scope("terminate")

    def lease_scope_now(self, lease_id: str, live_scope: str) -> str:
        """FTF-0808-P2-F1: how the shared lease of `lease_id` relates to `live_scope` -- `match`,
        `mismatch` (the lease was written for another cluster or namespace), `unverified` (an
        active lease with no stored scope: a row from before 0054), `released_unscoped` (a
        released lease with no stored scope), `absent` (no lease) or `unknown` (no store, a
        store fault). Read before any reconciliation record is written or any delete is sent."""
        try:
            # No store (None) raises here too: the same `unknown` as a store fault.
            row = cast(JobLeaseStore, self._job_leases).find(lease_id)
        except Exception:  # noqa: BLE001 -- an unreadable lease is never a match
            return "unknown"
        if row is None:
            return "absent"
        if row.scope_digest is None:
            return "released_unscoped" if (row.state,) == ("released",) else "unverified"
        return "match" if (row.scope_digest,) == (live_scope,) else "mismatch"

    def _discover_gpu_pool(self, operation: str) -> GpuPool | Unsuccessful:
        """The live GPU node pool and NVIDIA device plugins (cluster-scoped reads)."""
        try:
            nodes = self._get_json(("get", "nodes"))
            daemonsets = self._get_json(("get", "daemonsets", "--all-namespaces"))
        except _ClusterForbidden as exc:
            # GPU discovery lists nodes and DaemonSets cluster-wide; a tenant identity without
            # those list rights is a permission gap to fix in RBAC, not an unreachable cluster.
            return _blocked(
                operation,
                "cluster_permission_denied",
                f"list nodes and daemonsets (all namespaces) is forbidden: {exc}",
            )
        except _ClusterUnreadable as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        try:
            listed = [_device_plugin(d) for d in _items(daemonsets)]
            plugins = []
            for plugin in (p for p in listed if p):
                pods: dict | None = None
                if plugin.selector:
                    selector = ",".join(f"{k}={v}" for k, v in plugin.selector)
                    pods = self._get_json(("-n", plugin.namespace, "get", "pods", "-l", selector))
                if pods is None:
                    pods = {"items": []}
                plugins.append(replace(plugin, ready_nodes=_plugin_ready_nodes(plugin, pods)))
            return _gpu_pool(nodes, plugins, self._tolerated)
        except _ClusterForbidden as exc:
            return _blocked(
                operation,
                "cluster_permission_denied",
                f"list the device plugin's pods is forbidden: {exc}",
            )
        except _ClusterUnreadable as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        except _Malformed as exc:
            return _blocked(operation, "cluster_unreachable", f"malformed node list: {exc}")

    def _gpu_capacity(self, gpu_count: int, operation: str) -> GpuPool | Unsuccessful:
        pool = self._discover_gpu_pool(operation)
        if not isinstance(pool, GpuPool):
            return pool
        blocker = pool.blocker(gpu_count)
        if blocker is not None:
            return _blocked(
                operation,
                "gpu_capacity_unavailable",
                blocker,
                blocked_external=True,
                evidence={"gpu_pool": pool.to_dict(gpu_count)},
            )
        return pool

    def _assigned_namespace(self, operation: str) -> str | Unsuccessful:
        """The namespace's UID when it is this tenant's (organization AND project labels), else a
        typed refusal; an unreadable or malformed namespace is BLOCKED."""
        try:
            namespace = self._get_json(("get", "namespace", self._namespace))
            metadata = _object(namespace or {}, "metadata")
            labels = _object(metadata, "labels")
        except _ClusterUnreadable as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        except _Malformed:
            return _blocked(operation, "cluster_unreachable", "malformed namespace object")
        assigned = self._tenant_labels()
        seen = {key: labels.get(key) for key in assigned}
        if seen != assigned:
            if (
                seen[ORGANIZATION_LABEL] == assigned[ORGANIZATION_LABEL]
                and seen[PROJECT_LABEL] is None
            ):
                return _refused(
                    operation,
                    "namespace_project_unbound",
                    f"namespace {self._namespace} carries no {PROJECT_LABEL} label",
                )
            return _refused(
                operation,
                "namespace_not_assigned_to_tenant",
                f"namespace {self._namespace} is not assigned to this organization and project",
            )
        uid = metadata.get("uid")
        if not isinstance(uid, str) or not uid:
            return _blocked(operation, "cluster_unreachable", "the namespace has no uid")
        return uid

    def _delete_and_verify(self, name: str, lease_id: str) -> str | None:
        """Foreground-delete the Job, then verify no Job or pod of the lease remains. None when
        verified; otherwise what could not be verified."""
        deleted = self._kubectl(
            (
                "-n",
                self._namespace,
                "delete",
                "job",
                name,
                "--cascade=foreground",
                "--wait=true",
                f"--timeout={DELETE_TIMEOUT_SECONDS}s",
            ),
            timeout=DELETE_TIMEOUT_SECONDS + 30,
        )
        if deleted.returncode != 0 and not _api_error(deleted, "NotFound"):
            return _first_line(deleted)
        try:
            left = len(self._list("jobs", lease_id)) + len(self._list("pods", lease_id))
        except _ClusterUnreadable as exc:
            return str(exc)
        if left:
            return f"{left} object(s) of the job remain"
        return None

    def _template_drift(
        self, job: Mapping[str, object], admitted: Mapping[str, object], sent: Mapping[str, object]
    ) -> list[str]:
        """Fields where the live Job's pod template differs from the admitted Pod (or, for
        labels and tolerations, from what was sent)."""
        template = _dict(_dict(job).get("spec")).get("template")
        if not isinstance(template, dict):
            return ["template"]
        live, live_meta = _dict(template.get("spec")), _dict(template.get("metadata"))
        pod_spec, sent_spec = _dict(admitted.get("spec")), _dict(sent.get("spec"))
        drift = [f for f in _TEMPLATE_FIELDS if live.get(f) != pod_spec.get(f)]
        if live.get("tolerations") != sent_spec.get("tolerations"):
            drift.append("tolerations")
        job_meta = _dict(_dict(job).get("metadata"))
        controller = {key: job_meta.get(value_key) for key, value_key in _CONTROLLER_LABELS.items()}
        sent_labels = _dict(_dict(sent.get("metadata")).get("labels"))
        live_labels = _dict(live_meta.get("labels"))
        # The API server adds exactly its own selector labels (the Job's name and uid) to the
        # template; anything else that differs from what was sent is drift.
        expected = {
            **sent_labels,
            **{key: controller[key] for key in controller.keys() & live_labels.keys()},
        }
        if live_labels != expected:
            drift.append("labels")
        return drift

    def _pod_manifest(
        self,
        policy: AdmissionPolicy,
        request: KubernetesJobRequest,
        name: str,
        lease_id: str,
        pool: GpuPool | None,
    ) -> tuple[ProvisioningTarget, dict[str, object]]:
        # B1: admission sees the FULL label set the Job's pods carry (policy, tenant and lease
        # labels), so the probes are selected by exactly the NetworkPolicies the job pod is.
        labels = {**dict(policy.job_labels), **self._tenant_labels(), LEASE_LABEL: lease_id}
        target = ProvisioningTarget(
            namespace=self._namespace,
            service_account=policy.service_account,
            job_labels=labels,
            job_image=request.image,
            probe_image=policy.probe_image,
            allowed_egress=policy.allowed_egress,
            denied_egress=policy.denied_egress,
            gpu_count=request.gpu_count,
            read_only_root_filesystem=True,
            storage=(
                None if policy.storage is None else policy.storage.bound(self._org, self._project)
            ),
            workload=self.WORKLOAD,
            serving=policy.serving,
        )
        pod = build_job_pod_manifest(target, name)
        metadata = cast(dict, pod["metadata"])
        spec = cast(dict, pod["spec"])
        # The policy, tenant and lease labels plus any the declared storage identity needs.
        metadata["labels"] = {**cast(dict, metadata.get("labels") or {}), **labels}
        amounts = {
            "cpu": f"{request.cpu_millicores}m",
            "memory": f"{request.memory_mib}Mi",
            "ephemeral-storage": f"{request.ephemeral_storage_mib}Mi",
        }
        if request.gpu_count:
            amounts[GPU_RESOURCE] = str(request.gpu_count)
        container = spec["containers"][0]
        container["command"] = list(request.command)
        container["resources"] = {"requests": dict(amounts), "limits": dict(amounts)}
        # Scratch beside the declared storage token mount (if any), never instead of it.
        container["volumeMounts"] = [
            {"name": SCRATCH_VOLUME, "mountPath": SCRATCH_MOUNT},
            *cast(list, container.get("volumeMounts") or []),
        ]
        scratch = {"sizeLimit": f"{request.ephemeral_storage_mib}Mi"}
        spec["volumes"] = [
            {"name": SCRATCH_VOLUME, "emptyDir": scratch},
            *cast(list, spec.get("volumes") or []),
        ]
        if pool is not None:
            # Only the taints of the eligible GPU nodes, on operator-approved keys.
            tolerations = pool.tolerations(request.gpu_count)
            if tolerations:
                spec["tolerations"] = tolerations
        return target, pod

    # -- Section 18 operations -----------------------------------------------------------------

    async def validate(self) -> ValidateResult:
        """Section 18 `validate`: the cluster, the tenant's namespace and the GPU pool, live."""
        return await asyncio.to_thread(self.validate_now)

    @_observed("validate")
    def validate_now(self) -> ValidateResult:
        version = self._kubectl(("version", "-o", "json"), timeout=KUBECTL_TIMEOUT_SECONDS)
        try:
            server = json.loads(version.stdout).get("serverVersion", {}).get("gitVersion")
        except (ValueError, AttributeError):
            server = None
        if version.returncode != 0 or not isinstance(server, str) or not server:
            return _blocked("validate", "cluster_unreachable", _first_line(version))
        try:
            kube_system = self._get_json(("get", "namespace", "kube-system"))
            uid = _object(kube_system or {}, "metadata").get("uid")
        except _ClusterUnreadable as exc:
            return _blocked("validate", "cluster_unreachable", str(exc))
        except _Malformed:
            uid = None
        if not isinstance(uid, str) or not uid:
            return _blocked("validate", "cluster_unreachable", "kube-system has no uid")
        checked = self._assigned_namespace("validate")
        if not isinstance(checked, str):
            return checked
        pool = self._discover_gpu_pool("validate")
        if not isinstance(pool, GpuPool):
            return pool
        controls = self._admission_controls()
        if not isinstance(controls, dict):
            return controls
        return KubernetesClusterValidation(
            provider="byoc_kubernetes",
            status="AVAILABLE",
            organization_id=self._org,
            project_id=self._project,
            namespace=self._namespace,
            server_version=server,
            kube_system_uid=uid,
            gpu_pool=pool.to_dict(1),
            gpu_toleration_keys=self._tolerated,
            observed_at=self._now(),
            admission_controls=controls,
        )

    def _admission_controls(self) -> dict[str, object] | Unsuccessful:
        """FTF-0805's read-only control check (no probe pods) on the pod a CPU job would get, so
        `validate` never reports AVAILABLE for a namespace that `provision` would refuse at
        admission: its pod security, quotas, NetworkPolicies, service account, RBAC and the
        server-side dry run of the job pod."""
        if self._admission is None:
            return _blocked(
                "validate", "admission_not_configured", "no admission policy is configured"
            )
        sample = KubernetesJobRequest(
            holder_ref="sovra-validate",
            image=self._admission.probe_image,
            command=("true",),
            cpu_millicores=100,
            memory_mib=64,
            ephemeral_storage_mib=32,
            gpu_count=0,
            active_deadline_seconds=60,
        )
        name = self._job_name(sample.holder_ref)
        try:
            target, pod = self._pod_manifest(self._admission, sample, name, str(uuid.uuid4()), None)
            checked = self._controls(target, self._kubectl, job_manifest=pod, clock=self._clock)
            findings, evidence = cast(tuple, checked)
            listed = [f.to_dict() for f in findings]
        except Exception as exc:  # noqa: BLE001 -- an unfinished check is BLOCKED, never AVAILABLE
            detail = f"the admission control check did not complete: {type(exc).__name__}"
            return _blocked("validate", "admission_blocked", detail)
        if listed:
            return _blocked(
                "validate",
                "admission_blocked",
                f"namespace {self._namespace} would not be admitted",
                findings=tuple(listed),
                evidence=dict(evidence),
            )
        digest = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        controls: dict[str, object] = {
            "checked": "read_only",
            "findings": [],
            "evidence_sha256": digest,
        }
        # FTF-0804-F1: what a declared workload identity needs from the network (and a GKE
        # metadata allowance in use), stated to the operator with its unverified status.
        if "workload_identity_network" in evidence:
            controls["workload_identity_network"] = evidence["workload_identity_network"]
        if "cloud_metadata_egress" in evidence:
            controls["cloud_metadata_egress"] = evidence["cloud_metadata_egress"]
        return controls

    async def estimate(
        self, gpu_count: int, request: EstimateRequest
    ) -> ComputeEstimate | BlockedEstimate:
        """Section 18 `estimate` (FTF-0806's estimator on this cluster's live GPU node pool)."""
        return await asyncio.to_thread(self.estimate_now, gpu_count, request)

    @_observed("estimate")
    def estimate_now(
        self, gpu_count: int, request: EstimateRequest
    ) -> ComputeEstimate | BlockedEstimate:
        """Estimate a job of `gpu_count` GPUs on the nodes that could take it. Every device fact
        comes from live node objects (GPU Feature Discovery's product and memory labels); what no
        node reports stays unknown. A pool that cannot take the job is `gpu_capacity_unavailable`
        (`blocked_external`), exactly as `provision` would find it; nodes that differ in product or
        memory are `gpu_pool_heterogeneous` (the estimate would depend on where the job lands)."""
        if not _int_in(gpu_count, 0, MAX_GPUS_PER_JOB):
            return _estimate_blocked("invalid_estimate_request", "the GPU count is malformed")
        checked = self._assigned_namespace("estimate")
        if not isinstance(checked, str):
            return _estimate_blocked(checked.code, checked.detail)
        if gpu_count == 0:
            return _estimate_blocked(
                "cpu_estimate_unsupported", "a CPU-only job has no per-GPU-hour estimate"
            )
        pool = self._gpu_capacity(gpu_count, "estimate")
        if not isinstance(pool, GpuPool):
            external = isinstance(pool, KubernetesJobBlocked) and pool.blocked_external
            return _estimate_blocked(pool.code, pool.detail, external)
        nodes = pool.fitting(gpu_count)
        kinds = sorted({(n.product or "", n.memory_mib or 0) for n in nodes})
        if len(kinds) != 1:
            return _estimate_blocked(
                "gpu_pool_heterogeneous",
                "the nodes that could take the job differ: "
                + ", ".join(f"{p or 'unknown'}/{m or 'unknown'} MiB" for p, m in kinds),
            )
        node = nodes[0]
        memory = None if node.memory_mib is None else node.memory_mib * MIB
        source = f"kubernetes node labels {GPU_PRODUCT_LABEL}, {GPU_MEMORY_LABEL}"
        device = DeviceDescriptor(
            provider="byoc_kubernetes",
            name=node.product,
            memory_total_bytes=memory,
            memory_free_bytes=None,
            count=gpu_count,
            source=source,
            block={
                "nodes": [n.name for n in nodes],
                "product": node.product,
                "memory_per_device_bytes": memory,
                "memory_provenance": node.memory_provenance,
                "product_provenance": "absent" if node.product is None else "node_label",
                "count": gpu_count,
                "source": source,
            },
            facts={
                "namespace": self._namespace,
                "namespace_uid": checked,
                "gpu_count": gpu_count,
                "nodes": [n.to_dict() for n in nodes],
                "device_plugins": [d.to_dict() for d in pool.device_plugins],
            },
        )
        return estimate_on_device(device, request)

    async def provision(self, request: KubernetesJobRequest) -> ProvisionResult:
        """Section 18 `provision`: admit the namespace, then submit one Job, or a typed result."""
        return await asyncio.to_thread(self.provision_now, request)

    @_observed("provision")
    def provision_now(self, request: KubernetesJobRequest) -> ProvisionResult:
        if not _request_valid(request):
            return _refused("provision", "invalid_request", "the request is malformed")
        checked = self._assigned_namespace("provision")
        if not isinstance(checked, str):
            return checked
        if self._job_leases is None:
            return _blocked(
                "provision", "lease_store_not_configured", "no job lease store is configured"
            )
        if self._identity_key is None:
            return _blocked(
                "provision", "identity_key_not_configured", "no job identity key is configured"
            )
        fingerprint = request.fingerprint(self._org, self._project)
        name = self._job_name(request.holder_ref)
        try:
            existing = self._get_json(("-n", self._namespace, "get", "job", name))
        except _ClusterUnreadable as exc:
            return _blocked("provision", "cluster_unreachable", str(exc))
        if existing is not None:
            return self._existing(existing, request, fingerprint)
        if self._admission is None:
            return _blocked(
                "provision", "admission_not_configured", "no admission policy is configured"
            )
        pool = None
        if request.gpu_count:
            found = self._gpu_capacity(request.gpu_count, "provision")
            if not isinstance(found, GpuPool):
                return found
            pool = found
        lease_id = str(uuid.uuid4())
        try:
            target, pod = self._pod_manifest(self._admission, request, name, lease_id, pool)
        except ValueError as exc:
            return _refused("provision", "invalid_request", str(exc))
        try:
            admitted = self._admit(target, self._kubectl, job_manifest=pod, clock=self._clock)
        except Exception as exc:  # noqa: BLE001 -- any failure to admit is BLOCKED, never success
            detail = f"admission did not complete: {type(exc).__name__}"
            return _blocked("provision", "admission_blocked", detail)
        if isinstance(admitted, ProvisioningBlocked):
            data = admitted.to_dict()
            return _blocked(
                "provision",
                "admission_blocked",
                f"namespace {self._namespace} was not admitted",
                findings=tuple(data["findings"]),  # type: ignore[arg-type]
                evidence=data["evidence"],  # type: ignore[arg-type]
            )
        if not isinstance(admitted, ProvisioningAdmitted):
            return _blocked("provision", "admission_blocked", "admission returned no result")
        violations = _isolation_violations(admitted.job_manifest, request.gpu_count)
        if violations:
            return _blocked(
                "provision",
                "gpu_isolation_violated",
                "the admitted pod breaks GPU isolation: " + "; ".join(violations),
            )
        evidence = dict(admitted.evidence)
        admitted_digest = str(evidence.get("job_pod_admitted_digest", ""))
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "namespace": self._namespace,
                "labels": {
                    **self._tenant_labels(),
                    LEASE_LABEL: lease_id,
                    HOLDER_LABEL: hashlib.sha256(request.holder_ref.encode()).hexdigest()[:40],
                },
                "annotations": {
                    FINGERPRINT_ANNOTATION: fingerprint,
                    ADMISSION_ANNOTATION: admitted_digest,
                },
            },
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": request.active_deadline_seconds,
                "template": {
                    "metadata": {"labels": dict(pod["metadata"]["labels"])},  # type: ignore[index]
                    "spec": pod["spec"],
                },
            },
        }
        # B3: the namespace may have been relabelled or replaced while admission ran (minutes).
        recheck = self._assigned_namespace("provision")
        if isinstance(recheck, KubernetesJobBlocked):
            return recheck
        namespace_info = evidence.get("namespace")
        admitted_uid = namespace_info.get("uid") if isinstance(namespace_info, dict) else None
        if not isinstance(recheck, str) or {recheck, admitted_uid} != {checked}:
            return _refused(
                "provision",
                "namespace_changed_during_admission",
                f"namespace {self._namespace} changed between the tenant check and the create",
            )
        held = self._acquire(request.holder_ref, lease_id)
        if (getattr(held, "status", None), getattr(held, "code", None)) == (
            "REFUSED",
            "holder_conflict",
        ):
            # Another submission of this holder holds the lease: if its Job exists, replay it.
            try:
                raced = self._get_json(("-n", self._namespace, "get", "job", name))
            except _ClusterUnreadable as exc:
                return _blocked("provision", "cluster_unreachable", str(exc))
            if raced is None:
                return cast(KubernetesJobRefused, held)
            return self._existing(raced, request, fingerprint)
        if not isinstance(held, JobLeaseRow):
            return held
        annotations = cast(dict, cast(dict, job["metadata"])["annotations"])
        annotations[LEASE_RECORD_ANNOTATION] = held.lease_record_id
        annotations[EPOCH_ANNOTATION] = str(held.fencing_epoch)
        annotations[IDENTITY_ANNOTATION] = self._sign(
            lease_id,
            held,
            request,
            _template_projection(
                _dict(job.get("spec")),
                _dict(admitted.job_manifest.get("spec")),
                _dict(pod.get("spec")).get("tolerations"),
            ),
        )
        created = self._create_leased(
            job, request, fingerprint, name, lease_id, pod, admitted, held
        )
        if (getattr(created, "status", None), getattr(created, "lease_id", None)) == (
            "SUBMITTED",
            lease_id,
        ):
            return created
        # No Job of this lease runs (refused, blocked, or another submission's Job): release.
        return self._release_after(created, held)

    def _create_leased(
        self,
        job: dict,
        request: KubernetesJobRequest,
        fingerprint: str,
        name: str,
        lease_id: str,
        pod: dict,
        admitted: ProvisioningAdmitted,
        held: JobLeaseRow,
    ) -> ProvisionResult:
        evidence = dict(admitted.evidence)
        # FTF-0808-F1: a verified termination may release this lease between the acquire and the
        # create (it sees no Job yet); the create is fenced on the lease still being this one,
        # active, in this scope and at this epoch. Nothing is created otherwise.
        fenced = self._lease_fence(held, "before the create")
        if fenced is not None:
            return fenced
        created = self._kubectl(
            ("create", "-o", "json", "-f", "-"),
            stdin=json.dumps(job),
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if created.returncode != 0:
            if _api_error(created, "AlreadyExists"):
                # A concurrent submission for the same holder won the name: replay or refuse.
                try:
                    raced = self._get_json(("-n", self._namespace, "get", "job", name))
                except _ClusterUnreadable as exc:
                    return _blocked("provision", "cluster_unreachable", str(exc))
                if raced is not None:
                    # A Job created outside any lease of ours won the name: ours is released
                    # first, so the replay below can take the holder's lease on that Job.
                    released = self._release_after(
                        _refused("provision", "holder_conflict", ""), held
                    )
                    if not isinstance(released, KubernetesJobRefused):
                        return released
                    return self._existing(raced, request, fingerprint)
            return _blocked("provision", "job_create_failed", _first_line(created))
        try:
            obj = json.loads(created.stdout)
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or not self._owned(obj, lease_id):
            return _blocked("provision", "job_state_unknown", "the created job could not be read")
        # The live Job, read back: a Job-level mutating webhook may have changed its template.
        try:
            live = self._get_json(("-n", self._namespace, "get", "job", name))
        except _ClusterUnreadable as exc:
            # Not a template finding: the created Job could not be verified, so it is removed.
            cleanup = self._delete_and_verify(name, lease_id)
            if cleanup is not None:
                detail = f"the created job could not be read back ({exc}); cleanup: {cleanup}"
                return self._record_unverified(name, lease_id, held, detail, "read_back")
            detail = f"the created job could not be read back and was deleted: {exc}"
            return _blocked("provision", "cluster_unreachable", detail)
        drift = self._template_drift(live or {}, admitted.job_manifest, pod)
        if _dict(_dict(live).get("metadata")).get("uid") != _dict(obj.get("metadata")).get("uid"):
            drift.append("uid")  # not the Job that was just created (deleted and recreated)
        if drift:
            cleanup = self._delete_and_verify(name, lease_id)
            if cleanup is not None:
                detail = f"job template mutated ({', '.join(drift)}); cleanup unverified: {cleanup}"
                return self._record_unverified(name, lease_id, held, detail, "template_drift")
            detail = f"the live job template differs from the admitted pod: {', '.join(drift)}"
            return _blocked("provision", "job_template_mutated", detail)
        # The lease may have been released after the fence and before the create returned: a
        # Job whose lease is no longer active is removed, never left running uncharged.
        fenced = self._lease_fence(held, "after the create")
        if fenced is not None:
            cleanup = self._delete_and_verify(name, lease_id)
            if cleanup is not None:
                detail = f"{fenced.detail}; cleanup unverified: {cleanup}"
                return self._record_unverified(name, lease_id, held, detail, "lease_fence")
            return fenced
        return self._lease_from_job(obj, request, fingerprint, False, evidence, held)

    def _record_unverified(
        self, name: str, lease_id: str, held: JobLeaseRow, detail: str, path: str
    ) -> KubernetesJobBlocked:
        """FTF-0808-F2: a provision whose own cleanup of the Job it created could not be verified
        leaves an open reconciliation record (pending charge open) and alerts, exactly as a
        verified termination that ran out of attempts would. The result stays BLOCKED
        `termination_unverified`; its evidence names the record's key and state, and which
        cleanup path wrote it (`read_back`, `template_drift`, `lease_fence`). A record that
        could not be written is said (`record_unwritten`, with the reason in the evidence) and
        alerted, never passed over."""
        try:
            record = self._write_unverified_record(name, lease_id, held)
        except Exception as exc:  # noqa: BLE001 -- an unwritten record is said, never a success
            reason = str(exc) if isinstance(exc, _RecordUnwritten) else type(exc).__name__
            unwritten = "reconciliation_record_unwritten"
            self._alert_unverified(lease_id, lease_id, f"provision-{uuid.uuid4()}", 0, unwritten)
            # Said first: the detail is bounded, and the record's fate must survive the cut.
            return _blocked(
                "provision",
                "termination_unverified",
                f"record_unwritten; {detail}",
                evidence={
                    "reconciliation_record": {"state": "unwritten", "reason": reason, "path": path}
                },
            )
        self._alert_unverified(
            record.job_id,
            lease_id,
            record.request_id,
            record.attempts,
            "termination_blocked",
            project_id=record.project_id,
        )
        return _blocked(
            "provision",
            "termination_unverified",
            f"reconciliation record open; {detail}",
            evidence={
                "reconciliation_record": {"key": record.key, "state": record.state, "path": path}
            },
        )

    def _write_unverified_record(
        self, name: str, lease_id: str, held: JobLeaseRow
    ) -> ReconciliationRecord:
        """The record a provision's unverified cleanup leaves, in the lease's own scope. Its key
        is the sweeper's (`org/<lease>/<lease>`) while that record is open or absent: an open
        record is moved to RECONCILIATION_REQUIRED through the store's own fenced update. A
        CLEARED record is final (the database refuses to rewrite it), so a Job created again
        under that lease is recorded under ONE distinct key, `org/<Job name>/<lease>`, which a
        second unverified cleanup reuses while it is open; a cleared distinct record is not
        replaced by a third key (`record_unwritten`)."""
        factory = self._reconciliation_store_for
        if factory is None:
            raise _RecordUnwritten("no reconciliation store is configured")
        if held.scope_digest is None:
            raise _RecordUnwritten("the lease has no stored scope")
        store = factory(held.scope_digest)
        if store is None:
            raise _RecordUnwritten("no reconciliation store is configured")
        key, job_id = f"{self._org}/{lease_id}/{lease_id}", lease_id
        prior = _run_store(lambda: store.read(key))
        if prior is not None and prior.state == CLEARED:
            key, job_id = f"{self._org}/{name}/{lease_id}", name
            prior = _run_store(lambda: store.read(key))
            if prior is not None and prior.state == CLEARED:
                raise _RecordUnwritten(f"the record {key} is already cleared")
        record = ReconciliationRecord(
            key=key,
            organization_id=self._org,
            project_id=self._project if prior is None else prior.project_id,
            job_id=job_id,
            lease_id=lease_id,
            provider=PROVIDER_KIND,
            state=RECONCILIATION_REQUIRED,
            attempts=1 if prior is None else min(prior.attempts + 1, MAX_ATTEMPTS_CAP),
            last_code="termination_blocked",
            pending_charges_open=True,
            request_id=f"provision-{uuid.uuid4()}" if prior is None else prior.request_id,
        )
        _run_store(lambda: store.write(record))
        return record

    def _alert_unverified(
        self,
        job_id: str,
        lease_id: str,
        request_id: str,
        attempts: int,
        code: str,
        *,
        project_id: str | None = None,
    ) -> None:
        """One content-free `reconciliation_alert`; a sink that fails never changes the result."""
        try:
            self._events(
                emit_event(
                    "reconciliation_alert",
                    {
                        "organization_id": self._org,
                        "project_id": project_id or self._project,
                        "job_id": job_id,
                        "lease_id": lease_id,
                        "request_id": request_id,
                        "provider": PROVIDER_KIND,
                        "code": code,
                        "attempts": attempts,
                    },
                )
            )
        except Exception:  # noqa: BLE001
            return

    def _lease_fence(self, held: JobLeaseRow, when: str) -> Unsuccessful | None:
        """None while the stored lease is still exactly `held` (same record, Job, scope and
        fencing epoch) and active; otherwise the typed refusal (a store fault is BLOCKED)."""
        try:
            row = cast(JobLeaseStore, self._job_leases).get(uuid.UUID(held.lease_record_id))
        except Exception as exc:  # noqa: BLE001 -- an unreadable lease never admits a create
            detail = f"the job lease could not be re-read {when}: {type(exc).__name__}"
            return _blocked("provision", "lease_store_unavailable", detail)
        if (
            row.lease_record_id,
            row.resource_id,
            row.scope_digest,
            row.fencing_epoch,
            row.state,
        ) != (
            held.lease_record_id,
            held.resource_id,
            held.scope_digest,
            held.fencing_epoch,
            "active",
        ):
            return _refused(
                "provision", "lease_not_active", f"the job lease was released or superseded {when}"
            )
        return None

    def _acquire(self, holder_ref: str, lease_id: str) -> JobLeaseRow | Unsuccessful:
        """The holder's durable lease on this Job (a replay returns the same row and epoch),
        written with the live scope of the cluster the Job is created in (0054)."""
        scope = self._cluster_scope("provision")
        if not isinstance(scope, str):
            return scope
        store = cast(JobLeaseStore, self._job_leases)
        try:
            row, _ = store.acquire(holder_ref, lease_id, scope)
        except LeaseStoreRefused as exc:
            if (exc.code,) == ("holder_conflict",):
                detail = "the holder already holds an active lease on another job"
                return _refused("provision", "holder_conflict", detail)
            return _blocked("provision", "lease_store_unavailable", f"lease refused: {exc.code}")
        except Exception as exc:  # noqa: BLE001 -- a store fault is BLOCKED, never a lease
            detail = f"the lease store failed: {type(exc).__name__}"
            return _blocked("provision", "lease_store_unavailable", detail)
        if (row.holder_ref, row.resource_id, row.state, row.scope_digest) != (
            holder_ref,
            lease_id,
            "active",
            scope,
        ):
            return _blocked("provision", "lease_store_unavailable", "the lease row does not match")
        return row

    def _release_after(self, result: ProvisionResult, held: JobLeaseRow) -> ProvisionResult:
        """Release a lease whose Job does not run; a release that fails is reported with it."""
        try:
            cast(JobLeaseStore, self._job_leases).release(
                uuid.UUID(held.lease_record_id),
                holder_ref=held.holder_ref,
                fencing_epoch=held.fencing_epoch,
            )
        except LeaseStoreRefused as refused:
            if refused.code in ("stale_epoch", "lease_holder_mismatch") and (
                getattr(result, "code", None) == "lease_not_active"
            ):
                # FTF-0802-F1: the fence already found the lease superseded; the bound release
                # rightly refuses to touch the newer lease. The cause stays the fence's.
                return result
            code = getattr(result, "code", getattr(result, "status", ""))
            detail = f"{code}; the job lease could not be released: LeaseStoreRefused"
            return _blocked("provision", "lease_store_unavailable", detail)
        except Exception as exc:  # noqa: BLE001 -- the lease stays active until FTF-0802 expiry
            code = getattr(result, "code", getattr(result, "status", ""))
            detail = f"{code}; the job lease could not be released: {type(exc).__name__}"
            return _blocked("provision", "lease_store_unavailable", detail)
        return result

    async def get_cost(self, query: CostQuery) -> ActualCost | BlockedCost:
        """Section 18 `get_cost` (FTF-0807): the Job lease's reconciled actual cost."""
        return await asyncio.to_thread(self.get_cost_now, query)

    def get_cost_now(self, query: CostQuery) -> ActualCost | BlockedCost:
        return read_cost(self._cost_reader, "byoc_kubernetes", query)

    async def get_status(self, lease_id: str) -> StatusResult:
        """Section 18 `get_status`: the Job's real state, read from the API server."""
        return await asyncio.to_thread(self.get_status_now, lease_id)

    @_observed("get_status")
    def get_status_now(self, lease_id: str) -> StatusResult:
        job = self._job_for("get_status", lease_id)
        if not isinstance(job, dict):
            return job
        metadata = job.get("metadata") or {}
        status = job.get("status", {})
        conditions = _conditions(status)
        if conditions is None:
            return _blocked("get_status", "job_state_unknown", "job conditions are unreadable")
        counts = {k: status.get(k, 0) for k in ("active", "ready", "succeeded", "failed")}
        if not all(type(v) is int and v >= 0 for v in counts.values()):
            return _blocked("get_status", "job_state_unknown", "job status counts are unreadable")
        decisive = [conditions.get(t) for t in _DECISIVE_CONDITIONS]
        complete, failed, suspended, failure_target, success_met = (v == "True" for v in decisive)
        succeeding, failing = complete or success_met, failed or failure_target
        if "Unknown" in decisive or suspended or (succeeding and failing):
            detail = "the job reports an unknown, suspended or contradictory condition"
            return _blocked("get_status", "job_state_unknown", detail)
        if complete:
            state = "succeeded"
        elif failed:
            state = "failed"
        elif success_met:
            state = "succeeding"
        elif failure_target:
            state = "failing"
        elif metadata.get("deletionTimestamp"):
            state = "terminating"
        elif counts["ready"] > 0:
            state = "running"
        else:
            state = "pending"
        return KubernetesJobStatus(
            provider="byoc_kubernetes",
            status="STATUS",
            lease_id=lease_id,
            job_name=str(metadata.get("name")),
            job_uid=str(metadata.get("uid")),
            state=state,
            active=counts["active"],
            ready=counts["ready"],
            succeeded=counts["succeeded"],
            failed=counts["failed"],
            start_time=status.get("startTime"),
            completion_time=status.get("completionTime"),
            observed_at=self._now(),
        )

    async def get_logs(self, lease_id: str, limit_bytes: int = DEFAULT_LOG_BYTES) -> LogsResult:
        """The bounded log of the Job's newest pod."""
        return await asyncio.to_thread(self.get_logs_now, lease_id, limit_bytes)

    @_observed("get_logs")
    def get_logs_now(self, lease_id: str, limit_bytes: int = DEFAULT_LOG_BYTES) -> LogsResult:
        if not _int_in(limit_bytes, 1, MAX_LOG_BYTES):
            detail = f"limit_bytes must be 1..{MAX_LOG_BYTES}"
            return _refused("get_logs", "invalid_request", detail)
        job = self._job_for("get_logs", lease_id)
        if not isinstance(job, dict):
            return job
        try:
            pods = self._list("pods", lease_id)
        except _ClusterUnreadable as exc:
            return _blocked("get_logs", "cluster_unreachable", str(exc))
        if not pods:
            return _refused("get_logs", "logs_not_available", "the job has no pod yet")
        pod = max(pods, key=lambda p: str((p.get("metadata") or {}).get("creationTimestamp", "")))
        pod_name = str((pod.get("metadata") or {}).get("name"))
        if (pod.get("status") or {}).get("phase") == "Pending":
            return _refused("get_logs", "logs_not_available", "the job's pod has not started")
        fetch = limit_bytes + LOG_FETCH_MARGIN_BYTES
        result = self._kubectl(
            ("-n", self._namespace, "logs", pod_name, f"--limit-bytes={fetch}"),
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            if any(_NOT_STARTED.match(line) for line in result.stderr.splitlines()):
                return _refused("get_logs", "logs_not_available", "the job's pod has not started")
            if _api_error(result, "NotFound"):
                return _refused("get_logs", "logs_not_available", "the job's pod is gone")
            return _blocked("get_logs", "cluster_unreachable", _first_line(result))
        # B2: bounded here (kubectl's own bound is not trusted) and redacted (FTF-0904) before it
        # leaves the provider: cut at the fetch bound, redact the whole text, then cut to the limit.
        raw = result.stdout.encode("utf-8")
        cut_at_fetch = len(raw) >= fetch
        fetched_bytes = raw[:fetch]
        if cut_at_fetch:
            # The answer was cut at the fetch bound: its last line may end inside a secret that
            # the redactor can no longer recognise, so that incomplete line is dropped.
            fetched_bytes = fetched_bytes[: fetched_bytes.rfind(b"\n") + 1]
        fetched = fetched_bytes.decode("utf-8", errors="ignore")
        try:
            redacted = redact_text(fetched).encode("utf-8")
        except Exception as exc:  # noqa: BLE001 -- any redactor failure withholds the log
            kind = "" if isinstance(exc, LogRedactionError) else f" ({type(exc).__name__})"
            detail = f"the log could not be redacted{kind}"
            return _blocked("get_logs", "log_redaction_failed", detail)
        text = redacted[:limit_bytes].decode("utf-8", errors="ignore")
        return KubernetesJobLogs(
            provider="byoc_kubernetes",
            status="LOGS",
            lease_id=lease_id,
            pod_name=pod_name,
            text=text,
            byte_count=len(text.encode("utf-8")),
            limit_bytes=limit_bytes,
            truncated=cut_at_fetch or len(redacted) > limit_bytes,
            redacted=True,
        )

    async def job_lease_state(self, lease_id: str) -> str:
        """FTF-0808-P2-F1: what the shared lease store says about a Job this cluster reports
        "not found". `released` is the only answer verified termination believes as absent.

        - a released lease: `released`;
        - an active lease written for THIS cluster and namespace (its stored scope equals the live
          one), with no Job and no pod of the lease left here: the Job was removed out of band,
          so this provider releases the lease itself and answers `released`;
        - an active lease of another scope: `active` (the Job may run there);
        - an active lease with no stored scope (before 0054): `unverified`;
        - no lease: `absent`; no store, a store fault, an unreadable cluster: `unknown`."""
        return await asyncio.to_thread(self.job_lease_state_now, lease_id)

    def job_lease_state_now(self, lease_id: str) -> str:
        store = cast(JobLeaseStore, self._job_leases)
        try:
            # No store (None) raises here too: the same `unknown` as a store fault.
            row = store.find(lease_id)
        except Exception:  # noqa: BLE001 -- an unreadable lease is never "released"
            return "unknown"
        if row is None:
            return "absent"
        if (row.state,) == ("released",):
            return "released"
        if row.scope_digest is None:
            return "unverified"
        live = self._cluster_scope("terminate")
        if not isinstance(live, str):
            return "unknown"
        if (live,) != (row.scope_digest,):
            return "active"
        try:
            left = len(self._list("jobs", lease_id)) + len(self._list("pods", lease_id))
        except _ClusterUnreadable:
            return "unknown"
        if left:
            return "active"
        try:
            store.release(
                uuid.UUID(row.lease_record_id),
                holder_ref=row.holder_ref,
                fencing_epoch=row.fencing_epoch,
            )
        except Exception:  # noqa: BLE001 -- the lease stays active; nothing is cleared
            return "unknown"
        # FTF-0808-F1: a provision may have created the Job between the list above and the
        # release (its own post-create fence saw the lease still active). Listed again after the
        # release: anything of the lease there means the release raced a create, so nothing is
        # believed cleared (the verified termination stays open and re-drives the delete).
        try:
            left = len(self._list("jobs", lease_id)) + len(self._list("pods", lease_id))
        except _ClusterUnreadable:
            return "unknown"
        return "unknown" if left else "released"

    def _sweep_json(self, args: Sequence[str]) -> dict:
        return _sweep_read(self._kubectl, args)

    def sweep_inventory_now(self) -> SweepInventory | KubernetesJobBlocked:
        """FTF-0809: the live scope and every Job in this namespace that carries this tenant's
        organization AND project labels (an exact label selector, re-checked on what came back;
        never a name or a prefix). Each Job's signed identity is verified here, with this
        provider's key. No key, a rejected credential or an unreadable cluster is BLOCKED: the
        sweeper never reads "no Jobs" from a cluster it could not read."""
        operation = "get_status"
        if self._identity_key is None:
            return _blocked(
                operation, "identity_key_not_configured", "no job identity key is configured"
            )
        selector = f"{ORGANIZATION_LABEL}={self._org},{PROJECT_LABEL}={self._project}"
        try:
            kube_system = self._sweep_json(("get", "namespace", "kube-system"))
            uid = _object(kube_system, "metadata").get("uid")
            listed = self._sweep_json(("-n", self._namespace, "get", "jobs", "-l", selector))
        except _ClusterForbidden as exc:
            return _blocked(operation, "cluster_permission_denied", str(exc))
        except (_ClusterUnreadable, _Malformed) as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        if not isinstance(uid, str) or not uid or "\n" in uid:
            return _blocked(operation, "cluster_unreachable", "kube-system has no uid")
        items = listed.get("items")
        if not isinstance(items, list):
            return _blocked(operation, "cluster_unreachable", "the job list has no items")
        if len(items) > MAX_SWEEP_JOBS:
            return _blocked(operation, "job_state_unknown", "too many jobs for one sweep pass")
        jobs = []
        for item in items:
            # A Job the selector should not have returned is dropped here (label re-check).
            if not isinstance(item, dict) or not self._owned(item):
                continue
            lease = _dict(_dict(item.get("metadata")).get("labels")).get(LEASE_LABEL)
            if _canonical_uuid(lease) is None:
                jobs.append(SweptJob(lease_id=None, lease_record_id=None, signed=False))
                continue
            lease_id = cast(str, lease)
            signed = self._owned(item, lease_id) and self._identity_holds(item, lease_id)
            record = _dict(_dict(item.get("metadata")).get("annotations")).get(
                LEASE_RECORD_ANNOTATION
            )
            job_name = _dict(item.get("metadata")).get("name")
            jobs.append(
                SweptJob(
                    lease_id=lease_id,
                    lease_record_id=str(record) if signed else None,
                    signed=signed,
                    job_name=(
                        job_name
                        if signed and isinstance(job_name, str) and _JOB_NAME.fullmatch(job_name)
                        else None
                    ),
                )
            )
        return SweepInventory(
            scope=scope_digest(PROVIDER_KIND, uid, self._namespace), jobs=tuple(jobs)
        )

    async def terminate(
        self, lease_id: str, *, fencing_epoch: int | None = None
    ) -> TerminateResult:
        """Section 18 `terminate`: delete the Job and its pods, then verify none remains. With
        `fencing_epoch` (FTF-0802-F1, verified termination always passes it), a Job whose lease
        is at another epoch is refused `stale_epoch` before anything is deleted."""
        return await asyncio.to_thread(self.terminate_now, lease_id, fencing_epoch=fencing_epoch)

    @_observed("terminate")
    def terminate_now(self, lease_id: str, *, fencing_epoch: int | None = None) -> TerminateResult:
        job = self._job_for("terminate", lease_id)
        if not isinstance(job, dict):
            return job
        metadata = job.get("metadata") or {}
        name, uid = str(metadata.get("name")), str(metadata.get("uid"))
        record = _dict(metadata.get("annotations")).get(LEASE_RECORD_ANNOTATION)
        if fencing_epoch is not None:
            stale = self._epoch_refusal(record, fencing_epoch)
            if stale is not None:
                return stale
        # Stopping the compute comes first, whatever the lease store's state.
        unverified = self._delete_and_verify(name, lease_id)
        if unverified is not None:
            return _blocked("terminate", "termination_unverified", unverified)
        # The record is signed into the verified identity, so it is this Job's own lease.
        failure = self._release_job_lease(record, lease_id)
        if failure is not None:
            return failure
        return KubernetesJobCancelled(
            provider="byoc_kubernetes",
            status="TERMINATED",
            lease_id=lease_id,
            job_name=name,
            job_uid=uid,
            verified=True,
            terminated_at=self._now(),
            lease_record_id=str(record),
            lease_released=True,
        )

    def _epoch_refusal(
        self, record: object, fencing_epoch: int
    ) -> KubernetesJobRefused | KubernetesJobBlocked | None:
        """None when the Job's signed lease record is at `fencing_epoch`."""
        if self._job_leases is None:
            return _blocked(
                "terminate", "lease_store_not_configured", "the job lease cannot be read (no store)"
            )
        try:
            row = self._job_leases.get(uuid.UUID(str(record)))
        except Exception as exc:  # noqa: BLE001 -- an unreadable lease terminates nothing
            detail = f"the job lease could not be read: {type(exc).__name__}"
            return _blocked("terminate", "lease_store_unavailable", detail)
        if row.fencing_epoch != fencing_epoch:
            return _refused("terminate", "stale_epoch", "the job lease is at another fencing epoch")
        return None

    def _release_job_lease(self, record: object, lease_id: str) -> KubernetesJobBlocked | None:
        """Release the lease the deleted Job carried, after checking it is this Job's lease."""
        gone = "the job was deleted and verified gone, but its lease"
        if self._job_leases is None:
            return _blocked(
                "terminate", "lease_store_not_configured", f"{gone} was not released (no store)"
            )
        try:
            record_id = uuid.UUID(str(record))
            row = self._job_leases.get(record_id)
            if (row.resource_id,) != (lease_id,):
                return _blocked(
                    "terminate", "lease_store_unavailable", f"{gone} record is another job's"
                )
            self._job_leases.release(
                record_id, holder_ref=row.holder_ref, fencing_epoch=row.fencing_epoch
            )
        except Exception as exc:  # noqa: BLE001 -- the lease stays active until FTF-0802 expiry
            detail = f"{gone} could not be released: {type(exc).__name__}"
            return _blocked("terminate", "lease_store_unavailable", detail)
        return None
