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

Not in P1 (stated in the PR): the real GPU job qualification on a GPU node pool (BLOCKED_EXTERNAL),
`estimate` / `get_cost` (FTF-0806 / FTF-0807) and durable lease, heartbeat and reconciliation
records (FTF-0802 / FTF-0808).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, cast

from packages.security.log_redaction import LogRedactionError, redact_text

from workers.training.provisioning_security_policies import (
    GPU_RESOURCE,
    Endpoint,
    Kubectl,
    KubectlResult,
    ProvisioningAdmitted,
    ProvisioningBlocked,
    ProvisioningTarget,
    admit_provisioning,
    build_job_pod_manifest,
)

__all__ = [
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
    "KubernetesJobBlocked",
    "KubernetesJobCancelled",
    "KubernetesJobLease",
    "KubernetesJobLogs",
    "KubernetesJobRefused",
    "KubernetesJobRequest",
    "KubernetesJobStatus",
]

PROVIDER_KIND = "byoc_kubernetes"
OPERATIONS: tuple[str, ...] = ("provision", "get_status", "get_logs", "terminate")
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
)
ORGANIZATION_LABEL = "sovra.io/organization-id"
PROJECT_LABEL = "sovra.io/project-id"
LEASE_LABEL = "sovra.io/lease-id"
HOLDER_LABEL = "sovra.io/holder-digest"
FINGERPRINT_ANNOTATION = "sovra.io/request-fingerprint"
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
_NOT_STARTED = ("waiting to start", "ContainerCreating", "PodInitializing")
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
        and _int_in(request.gpu_count, 0, 16)
        and _int_in(request.active_deadline_seconds, 1, 7 * 24 * 3600)
    )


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

    def __post_init__(self) -> None:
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

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "job_name": self.job_name,
            "job_uid": self.job_uid,
            "verified": self.verified,
            "terminated_at": self.terminated_at,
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


Unsuccessful = KubernetesJobRefused | KubernetesJobBlocked
ProvisionResult = KubernetesJobLease | Unsuccessful
StatusResult = KubernetesJobStatus | Unsuccessful
LogsResult = KubernetesJobLogs | Unsuccessful
TerminateResult = KubernetesJobCancelled | Unsuccessful


def _refused(operation: str, code: str, detail: str) -> KubernetesJobRefused:
    return KubernetesJobRefused(
        "byoc_kubernetes", "REFUSED", operation, code, detail[:MAX_DETAIL_CHARS]
    )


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


def _largest_gpu_node(nodes: Mapping[str, object] | None) -> int:
    """The most `nvidia.com/gpu` one Ready, schedulable node advertises. A malformed node list
    raises _Malformed; the caller turns that into BLOCKED."""
    best = 0
    items = (nodes or {}).get("items", [])
    if not isinstance(items, list):
        raise _Malformed("items is not a list")
    for node in items:
        status = _object(node, "status")
        conditions = status.get("conditions") or []
        if not isinstance(conditions, list):
            raise _Malformed("conditions is not a list")
        ready = False
        for c in conditions:
            if not isinstance(c, dict):
                raise _Malformed("a node condition is not an object")
            ready = ready or (c.get("type") == "Ready" and c.get("status") == "True")
        if not ready or _object(node, "spec").get("unschedulable"):
            continue
        raw = _object(status, "allocatable").get(GPU_RESOURCE, "0")
        best = max(best, int(raw) if str(raw).isdigit() else 0)
    return best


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


# --------------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------------


class BYOCKubernetesProvider:
    """`byoc_kubernetes` ComputeProvider bound to one organization, one project and one namespace
    of one cluster (`kubectl` carries the kubeconfig context). With no `admission` policy every
    submission is BLOCKED (`admission_not_configured`): nothing runs on an unproven namespace."""

    kind = PROVIDER_KIND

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
        self._admission = admission
        self._clock = clock
        self._admit = admit

    # -- helpers -------------------------------------------------------------------------------

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat()

    def _get_json(self, args: Sequence[str]) -> dict | None:
        """One `kubectl get ... -o json`: the object, None for NotFound, or _ClusterUnreadable."""
        result = self._kubectl([*args, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS)
        if result.returncode != 0:
            if _api_error(result, "NotFound"):
                return None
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
        return jobs[0]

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
        return self._lease_from_job(job, request, fingerprint, True, {})

    def _gpu_capacity(self, gpu_count: int) -> Unsuccessful | None:
        try:
            nodes = self._get_json(("get", "nodes"))
        except _ClusterUnreadable as exc:
            return _blocked("provision", "cluster_unreachable", str(exc))
        try:
            best = _largest_gpu_node(nodes)
        except _Malformed as exc:
            return _blocked("provision", "cluster_unreachable", f"malformed node list: {exc}")
        if best < gpu_count:
            return _blocked(
                "provision",
                "gpu_capacity_unavailable",
                f"no schedulable node advertises {gpu_count} {GPU_RESOURCE} (largest: {best});"
                " a GPU node pool with the NVIDIA device plugin is required",
                blocked_external=True,
            )
        return None

    def _assigned_namespace(self, operation: str) -> str | Unsuccessful:
        """The namespace's UID when it is this tenant's (organization AND project labels), else a
        typed refusal; an unreadable or malformed namespace is BLOCKED."""
        try:
            namespace = self._get_json(("get", "namespace", self._namespace))
        except _ClusterUnreadable as exc:
            return _blocked(operation, "cluster_unreachable", str(exc))
        metadata = (namespace or {}).get("metadata") or {}
        labels = metadata.get("labels") or {} if isinstance(metadata, dict) else None
        if not isinstance(labels, dict):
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
        self, policy: AdmissionPolicy, request: KubernetesJobRequest, name: str, lease_id: str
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
        )
        pod = build_job_pod_manifest(target, name)
        metadata = cast(dict, pod["metadata"])
        spec = cast(dict, pod["spec"])
        metadata["labels"] = dict(labels)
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
        container["volumeMounts"] = [{"name": SCRATCH_VOLUME, "mountPath": SCRATCH_MOUNT}]
        scratch = {"sizeLimit": f"{request.ephemeral_storage_mib}Mi"}
        spec["volumes"] = [{"name": SCRATCH_VOLUME, "emptyDir": scratch}]
        return target, pod

    # -- Section 18 operations -----------------------------------------------------------------

    async def provision(self, request: KubernetesJobRequest) -> ProvisionResult:
        """Section 18 `provision`: admit the namespace, then submit one Job, or a typed result."""
        return await asyncio.to_thread(self.provision_now, request)

    def provision_now(self, request: KubernetesJobRequest) -> ProvisionResult:
        if not _request_valid(request):
            return _refused("provision", "invalid_request", "the request is malformed")
        checked = self._assigned_namespace("provision")
        if not isinstance(checked, str):
            return checked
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
        if request.gpu_count:
            refused = self._gpu_capacity(request.gpu_count)
            if refused is not None:
                return refused
        lease_id = str(uuid.uuid4())
        try:
            target, pod = self._pod_manifest(self._admission, request, name, lease_id)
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
        except _ClusterUnreadable:
            live = None
        drift = self._template_drift(live or {}, admitted.job_manifest, pod)
        if _dict(_dict(live).get("metadata")).get("uid") != _dict(obj.get("metadata")).get("uid"):
            drift.append("uid")  # not the Job that was just created (deleted and recreated)
        if drift:
            cleanup = self._delete_and_verify(name, lease_id)
            if cleanup is not None:
                detail = f"job template mutated ({', '.join(drift)}); cleanup unverified: {cleanup}"
                return _blocked("provision", "termination_unverified", detail)
            detail = f"the live job template differs from the admitted pod: {', '.join(drift)}"
            return _blocked("provision", "job_template_mutated", detail)
        return self._lease_from_job(obj, request, fingerprint, False, evidence)

    async def get_status(self, lease_id: str) -> StatusResult:
        """Section 18 `get_status`: the Job's real state, read from the API server."""
        return await asyncio.to_thread(self.get_status_now, lease_id)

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
            if any(marker in result.stderr for marker in _NOT_STARTED):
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
        except LogRedactionError:
            return _blocked("get_logs", "log_redaction_failed", "the log could not be redacted")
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

    async def terminate(self, lease_id: str) -> TerminateResult:
        """Section 18 `terminate`: delete the Job and its pods, then verify none remains."""
        return await asyncio.to_thread(self.terminate_now, lease_id)

    def terminate_now(self, lease_id: str) -> TerminateResult:
        job = self._job_for("terminate", lease_id)
        if not isinstance(job, dict):
            return job
        metadata = job.get("metadata") or {}
        name, uid = str(metadata.get("name")), str(metadata.get("uid"))
        unverified = self._delete_and_verify(name, lease_id)
        if unverified is not None:
            return _blocked("terminate", "termination_unverified", unverified)
        return KubernetesJobCancelled(
            provider="byoc_kubernetes",
            status="TERMINATED",
            lease_id=lease_id,
            job_name=name,
            job_uid=uid,
            verified=True,
            terminated_at=self._now(),
        )
