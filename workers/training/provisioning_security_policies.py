"""Provisioning security policies (FTF-0805; FINE_TUNING_FACTORY_RELEASE_1.md Sections 18-20, 41-43,
70, 77.6; CAP-09; Q11, Q13-Q15).

Before a training job is admitted onto a Kubernetes namespace, `admit_provisioning` proves the
namespace's security controls against the LIVE cluster and grants the job manifest only when every
control holds. Two halves, both against the real Kubernetes API (through `kubectl`, an argument
array, never a shell; no Kubernetes client package is added):

1. `validate_cluster_controls` reads the ACTUAL cluster objects: the namespace and its Pod Security
   Admission `enforce` level (must be `restricted`), a ResourceQuota, the NetworkPolicy objects that
   select the job's pods (ingress and egress restricted) and EVERY NetworkPolicy in the namespace,
   whatever it selects (no open egress or ingress rule: controller-added pod labels cannot be
   enumerated, FTF-0804-P1 round 2), the job's
   ServiceAccount (exists, token automount off) and every RoleBinding / ClusterRoleBinding (none may
   grant that account, its namespace's service-account group, or a non-default authenticated
   group anything). The job pod itself is sent to the API server as a server-side dry run, and the
   object the admission chain returns (after any mutating webhook) is checked for the Section 20
   controls: non-root, no privilege escalation, every capability dropped, read-only root
   filesystem (unless the target says the image cannot run with one), no hostPath, hostNetwork,
   hostPID or hostIPC, a RuntimeDefault/Localhost seccomp profile, no automounted token, an image
   pinned by digest and the explicit GPU request. A manifest on disk is never read and never
   proof: only what the API server returns counts.
2. `run_security_probes` LAUNCHES real pods in the target namespace, as the job's ServiceAccount
   and carrying the job's labels. Positive controls first: a compliant probe pod must be admitted
   and must reach the declared allowed endpoint, otherwise every negative result is inconclusive.
   Then a privileged pod, a hostPath pod, a hostNetwork pod and a pod running as root (each
   otherwise compliant) must each be REFUSED by admission, and the compliant pod's connection to
   the declared non-allowed endpoint must fail on every attempt. Probe pods are deleted and their
   absence verified.

Outcomes are typed (Law 17). A control that is missing, weak, or a probe that was admitted or got
out is a `violated` finding; a check that could not run (no permission, timeout, an unrecognised
answer, cleanup that did not finish) is an `indeterminate` finding. Either kind makes the result
`ProvisioningBlocked`, which carries no job manifest: nothing is granted. Only zero findings gives
`ProvisioningAdmitted`. Both carry the evidence: the cluster identity (kube-system namespace UID and
server version), the namespace UID, sha256 digests of every policy object read, the admitted job
pod and each probe's expected and observed outcome with its timestamps.

Callers: the training worker's `provisioning-security admit` command (`python -m workers.training`)
is the job-admission stage for a Kubernetes namespace; FTF-0804's BYOC provider calls
`admit_provisioning` from its own `provision` when it is built.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Literal, Protocol, cast

from packages.security.url_policy import (
    ConnectionPolicy,
    OutboundPolicyError,
    normalize_host_literal,
    validate_resolved_address,
)

__all__ = [
    "ADMISSION_PROBES",
    "CONTROLS",
    "FINDING_CODES",
    "PROBE_LABEL",
    "ControlFinding",
    "Endpoint",
    "Kubectl",
    "KubectlResult",
    "ProbeRecord",
    "ProvisioningAdmitted",
    "ProvisioningBlocked",
    "ProvisioningTarget",
    "SubprocessKubectl",
    "admit_provisioning",
    "build_job_pod_manifest",
    "CLOUD_IDENTITIES",
    "CloudIdentity",
    "ObjectStorage",
    "storage_pod_parts",
    "run_security_probes",
    "validate_cluster_controls",
]

CONTROLS: tuple[str, ...] = (
    "cluster",
    "namespace",
    "pod_security_admission",
    "resource_quota",
    "network_policy",
    "service_account",
    "rbac",
    "job_pod",
    "admission_probe",
    "egress_probe",
    "probe_cleanup",
    "object_storage",
)
FINDING_CODES: tuple[str, ...] = (
    "kubernetes_api_unavailable",
    "namespace_missing",
    "psa_enforce_not_restricted",
    "resource_quota_missing",
    "network_policy_egress_missing",
    "network_policy_ingress_missing",
    "network_policy_egress_open",
    "network_policy_ingress_open",
    "service_account_missing",
    "service_account_token_automount",
    "rbac_binding_grants_job_identity",
    "job_pod_not_admitted",
    "job_pod_mutated_service_account",
    "privileged_container",
    "privilege_escalation_allowed",
    "capabilities_not_dropped",
    "root_filesystem_writable",
    "run_as_root_allowed",
    "seccomp_profile_missing",
    "host_namespace_shared",
    "host_path_volume",
    "service_account_token_mounted",
    "image_not_digest_pinned",
    "gpu_request_missing",
    "positive_admission_control_refused",
    "probe_admitted",
    "probe_result_unknown",
    "probe_pod_not_ready",
    "positive_egress_control_failed",
    "egress_probe_escaped",
    "probe_cleanup_failed",
    # FTF-0804-P4: the job's object storage identity and endpoint.
    "storage_identity_binding_missing",
    "storage_identity_binding_mismatch",
    "storage_identity_foreign_binding",
    "storage_secret_missing",
    "storage_secret_literal",
    "storage_token_missing",
    "storage_token_undeclared",
    "storage_token_audience_invalid",
    "storage_token_expiry_too_long",
    "storage_token_duplicate",
    "storage_injection_unexpected",
    "storage_endpoint_not_allowed_egress",
    "storage_endpoint_not_private",
    "storage_endpoint_unresolved",
    # FTF-1003-P4: a serving declaration on a target that is not a serving target.
    "serving_declaration_on_training_target",
    # FTF-0804-F1: a workload identity that cannot work behind private-only egress.
    "workload_identity_unavailable_private_egress",
)
ADMISSION_PROBES: tuple[str, ...] = ("privileged", "host_path", "host_network", "run_as_root")
PROBE_LABEL = "sovra.io/provisioning-probe"
PSA_ENFORCE_LABEL = "pod-security.kubernetes.io/enforce"
RBAC_DEFAULTS_LABEL = "kubernetes.io/bootstrapping"
# Kubernetes' own bootstrap ClusterRoleBindings that bind a broad group (every authenticated
# identity, or every service account) to a fixed read-only discovery role. Only these exact
# bindings -- cluster-scoped, named as their ClusterRole, carrying the bootstrap label -- are not
# counted as granting the job identity; a label alone exempts nothing.
_PLATFORM_DEFAULT_BINDINGS: frozenset[tuple[str, str, str, str, str]] = frozenset(
    (name, "", "ClusterRole", name, "rbac-defaults")
    for name in (
        "system:basic-user",
        "system:discovery",
        "system:public-info-viewer",
        "system:service-account-issuer-discovery",
    )
)
GPU_RESOURCE = "nvidia.com/gpu"
EGRESS_ATTEMPTS = 3
CONNECT_TIMEOUT_SECONDS = 5
KUBECTL_TIMEOUT_SECONDS = 60.0
POD_READY_TIMEOUT_SECONDS = 120
MAX_DETAIL_CHARS = 240
_EXIT_MARKER = "sovra-probe-exit="
# Admission refusals the API server words this way: Pod Security Admission, and a validating
# admission webhook or policy. An RBAC "cannot create" is NOT one of them (it proves nothing).
_ADMISSION_REFUSALS = ("violates PodSecurity", "denied the request")
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_LABEL_KEY = re.compile(r"([a-z0-9.-]{1,253}/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
_LABEL_VALUE = re.compile(r"([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?")
_DIGEST_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_HOST = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9.:]{0,251}[A-Za-z0-9])?")
_SECCOMP_TYPES = ("RuntimeDefault", "Localhost")


class _Seen(Enum):
    """What one probe observed. Compared by identity, so no textual variant can stand in."""

    ADMITTED = "admitted"
    REFUSED = "refused"
    CONNECTED = "connected"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


# --------------------------------------------------------------------------------------------
# Kubernetes access (argument arrays only)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KubectlResult:
    returncode: int
    stdout: str
    stderr: str


class Kubectl(Protocol):
    def __call__(
        self, args: Sequence[str], *, stdin: str | None = None, timeout: float = ...
    ) -> KubectlResult: ...


@dataclass(frozen=True)
class SubprocessKubectl:
    """The real `kubectl`, bound to one kubeconfig context. A missing binary or a timeout is a
    non-zero result, never an exception and never a success."""

    context: str
    binary: str = "kubectl"

    def __call__(
        self,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout: float = KUBECTL_TIMEOUT_SECONDS,
    ) -> KubectlResult:
        argv = [self.binary, "--context", self.context, *args]
        try:
            # Output that is not valid UTF-8 (a job's binary log line) is decoded with
            # U+FFFD replacements: a typed result that keeps the rest, never an exception.
            done = subprocess.run(
                argv,
                input=stdin,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            return KubectlResult(127, "", "kubectl not found")
        except subprocess.TimeoutExpired:
            return KubectlResult(124, "", "kubectl timed out")
        return KubectlResult(done.returncode, done.stdout, done.stderr)


# --------------------------------------------------------------------------------------------
# Target, findings, evidence, results
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not _HOST.fullmatch(self.host):
            raise ValueError("endpoint host must be a plain hostname or IP address")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("endpoint port must be an int in 1..65535")


@dataclass(frozen=True)
class CloudIdentity:
    """One cloud's workload identity: the ServiceAccount annotation that binds it, the shape of
    that binding, the audience of the projected token it exchanges (None: no token in the pod,
    the node's metadata server federates), and exactly what that cloud's mutating webhook may
    inject into the pod (env names and the token volume). Nothing outside this table is accepted
    in the dry-run pod."""

    annotation: str
    binding: re.Pattern[str]
    audience: str | None
    token_volume: str | None
    token_dir: str | None
    token_file: str | None
    binding_env: str | None
    token_env: str | None
    webhook_env: frozenset[str]
    pod_labels: Mapping[str, str]


CLOUD_IDENTITIES: Mapping[str, CloudIdentity] = {
    "eks": CloudIdentity(
        annotation="eks.amazonaws.com/role-arn",
        binding=re.compile(r"arn:aws(-[a-z]+)*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]{1,512}"),
        audience="sts.amazonaws.com",
        token_volume="aws-iam-token",
        token_dir="/var/run/secrets/eks.amazonaws.com/serviceaccount",
        token_file="token",
        binding_env="AWS_ROLE_ARN",
        token_env="AWS_WEB_IDENTITY_TOKEN_FILE",
        webhook_env=frozenset(
            {
                "AWS_ROLE_ARN",
                "AWS_WEB_IDENTITY_TOKEN_FILE",
                "AWS_STS_REGIONAL_ENDPOINTS",
                "AWS_DEFAULT_REGION",
                "AWS_REGION",
            }
        ),
        pod_labels={},
    ),
    "gke": CloudIdentity(
        annotation="iam.gke.io/gcp-service-account",
        binding=re.compile(
            r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com"
        ),
        audience=None,
        token_volume=None,
        token_dir=None,
        token_file=None,
        binding_env=None,
        token_env=None,
        webhook_env=frozenset(),
        pod_labels={},
    ),
    # FTF-0804-F1: AKS workload identity exchanges its projected token with Microsoft Entra ID,
    # a public endpoint, which private-only egress cannot reach. It is refused at validate and
    # at admission (`workload_identity_unavailable_private_egress`; `secret_reference` is the
    # supported mode), so nothing of its token or webhook is ever rendered: the entry keeps only
    # the binding shape, and the annotation, which still marks a foreign binding in other modes.
    "aks": CloudIdentity(
        annotation="azure.workload.identity/client-id",
        binding=re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
        audience=None,
        token_volume=None,
        token_dir=None,
        token_file=None,
        binding_env=None,
        token_env=None,
        webhook_env=frozenset(),
        pod_labels={},
    ),
}
# Clouds whose workload identity needs a public token exchange (refused behind private egress).
PUBLIC_TOKEN_EXCHANGE: frozenset[str] = frozenset({"aks"})
# What each admissible cloud's workload identity needs from the network, stated in the admission
# evidence. Both follow the cloud's own documentation and are NOT verified on a real cluster of
# that cloud (owed rows C1 and C2); kind has neither an STS endpoint nor a GKE metadata server.
WORKLOAD_IDENTITY_NETWORK: Mapping[str, Mapping[str, object]] = {
    "eks": {
        "requirement": (
            "the job exchanges its token with the regional AWS STS endpoint, which must be a VPC "
            "interface endpoint with a private address the namespace's NetworkPolicy allows"
        ),
        "source": "https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html",
        "verified_on_real_cluster": False,
        "owed": "C1",
    },
    "gke": {
        "requirement": (
            "the job reaches the node's GKE metadata server: egress to 169.254.169.252/32 TCP "
            "988, and with GKE Dataplane V2 also 169.254.169.254/32 TCP 80"
        ),
        "source": "https://cloud.google.com/kubernetes-engine/docs/how-to/workload-identity#restrictions",
        "verified_on_real_cluster": False,
        "owed": "C2",
    },
}
# The only link-local egress any NetworkPolicy may carry, and only in GKE workload identity mode:
# exactly one ipBlock of exactly this /32 and exactly this one TCP port per rule (Google's
# "Workload Identity Federation for GKE" restrictions, linked above; not verified on a real GKE
# cluster -- owed row C2). The Dataplane V2 address (169.254.169.254:80) is accepted only in a
# policy that also carries the metadata server's own rule (169.254.169.252:988), never alone.
GKE_METADATA_SERVER: tuple[str, str, int] = ("169.254.169.252/32", "TCP", 988)
GKE_METADATA_DATAPLANE_V2: tuple[str, str, int] = ("169.254.169.254/32", "TCP", 80)
_IDENTITY_ANNOTATIONS = frozenset(c.annotation for c in CLOUD_IDENTITIES.values())
TOKEN_MAX_SECONDS = 3600
STORAGE_MODES = ("workload_identity", "secret_reference")
# The non-secret storage settings the job reads; the credentials of `secret_reference` come only
# from these Secret keys, through secretKeyRef (never a literal, never envFrom, never a volume).
STORAGE_ENV = (
    "SOVRA_OBJECT_STORE_ENDPOINT",
    "SOVRA_OBJECT_STORE_BUCKET",
    "SOVRA_OBJECT_STORE_PREFIX",
    "SOVRA_OBJECT_STORE_IDENTITY",
)
SECRET_ENV: Mapping[str, str] = {
    "AWS_ACCESS_KEY_ID": "access_key_id",
    "AWS_SECRET_ACCESS_KEY": "secret_access_key",
}
# FTF-1003-P4: what a SERVING target's pod may carry beyond a training pod, and nothing else: the
# one declared claim (read-only) and the endpoint key from the one declared Secret key.
WORKLOADS = ("training", "serving")
# The one workload whose target's serving declaration is honoured (a lookup, never a pattern).
_HONOURS_SERVING: Mapping[str, bool] = {"serving": True}
SERVING_WEIGHTS_VOLUME = "weights"
SERVING_KEY_ENV = "SOVRA_SERVING_API_KEY"
_SECRET_KEY = re.compile(r"[-._a-zA-Z0-9]{1,253}")
_ABSOLUTE_PATH = re.compile(r"(/[A-Za-z0-9._-]{1,63}){1,8}")


@dataclass(frozen=True)
class ServingPodAllowance:
    """The operator's serving declaration as admission reads it: the claim that holds the
    approved weights, where the serving container mounts it, and the Secret key that holds the
    endpoint key. Admission compares the pod with these by exact equality."""

    weights_claim: str
    weights_mount: str
    api_key_secret: str
    api_key_secret_key: str

    def __post_init__(self) -> None:
        for what, value in (
            ("weights_claim", self.weights_claim),
            ("api_key_secret", self.api_key_secret),
        ):
            if not isinstance(value, str) or not _DNS_LABEL.fullmatch(value):
                raise ValueError(f"{what} must be a DNS-1123 label")
        mount = self.weights_mount
        if not isinstance(mount, str) or not _ABSOLUTE_PATH.fullmatch(mount) or ".." in mount:
            raise ValueError("weights_mount must be an absolute path without '..'")
        key = self.api_key_secret_key
        if not isinstance(key, str) or not _SECRET_KEY.fullmatch(key):
            raise ValueError("api_key_secret_key is not a valid Secret key")

    def volume(self) -> dict[str, object]:
        return {
            "name": SERVING_WEIGHTS_VOLUME,
            "persistentVolumeClaim": {"claimName": self.weights_claim, "readOnly": True},
        }

    def mount(self) -> dict[str, object]:
        return {"name": SERVING_WEIGHTS_VOLUME, "mountPath": self.weights_mount, "readOnly": True}

    def env(self) -> dict[str, object]:
        return {
            "name": SERVING_KEY_ENV,
            "valueFrom": {
                "secretKeyRef": {"name": self.api_key_secret, "key": self.api_key_secret_key}
            },
        }


_BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
_PREFIX = re.compile(r"([a-z0-9][a-z0-9_.-]{0,62}/){1,8}")


@dataclass(frozen=True)
class ObjectStorage:
    """The job's private object store (FTF-0804-P4): a declared endpoint (it must be the
    target's allowed egress and resolve only to private addresses), the bucket and prefix (the
    BYOC provider derives both from organisation and project), and ONE declared identity mode:
    `workload_identity` (a cloud kind and the binding its ServiceAccount must carry) or
    `secret_reference` (credentials only from the named Secret, through secretKeyRef)."""

    endpoint: Endpoint
    bucket: str
    prefix: str
    mode: str
    cloud: str | None = None
    binding: str | None = None
    secret_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.endpoint, Endpoint):
            raise ValueError("storage endpoint must be an Endpoint")
        if not isinstance(self.bucket, str) or not _BUCKET.fullmatch(self.bucket):
            raise ValueError("storage bucket must be a lowercase S3 bucket name")
        if not isinstance(self.prefix, str) or not _PREFIX.fullmatch(self.prefix):
            raise ValueError("storage prefix must be lowercase path segments ending in /")
        if self.mode not in STORAGE_MODES:
            raise ValueError("storage mode must be workload_identity or secret_reference")
        if (self.mode,) == ("workload_identity",):
            identity = CLOUD_IDENTITIES.get(str(self.cloud))
            if identity is None:
                raise ValueError("workload_identity needs a cloud kind: eks, gke or aks")
            if not isinstance(self.binding, str) or not identity.binding.fullmatch(self.binding):
                raise ValueError("the workload identity binding does not match its cloud kind")
            if self.secret_name is not None:
                raise ValueError("workload_identity takes no secret")
        else:
            if self.cloud is not None or self.binding is not None:
                raise ValueError("secret_reference takes no cloud kind or binding")
            if not isinstance(self.secret_name, str) or not _DNS_LABEL.fullmatch(self.secret_name):
                raise ValueError("secret_reference needs a Secret name (DNS-1123 label)")

    @property
    def identity(self) -> CloudIdentity | None:
        if (self.mode,) == ("workload_identity",):
            return CLOUD_IDENTITIES.get(str(self.cloud))
        return None


def storage_pod_parts(
    storage: ObjectStorage | None,
) -> tuple[
    list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], dict[str, str]
]:
    """(env, volumes, volume mounts, pod labels) the job pod carries for its storage: nothing at
    all when no storage is declared (nothing implicit)."""
    if storage is None:
        return [], [], [], {}
    env: list[dict[str, object]] = [
        {
            "name": "SOVRA_OBJECT_STORE_ENDPOINT",
            "value": f"{storage.endpoint.host}:{storage.endpoint.port}",
        },
        {"name": "SOVRA_OBJECT_STORE_BUCKET", "value": storage.bucket},
        {"name": "SOVRA_OBJECT_STORE_PREFIX", "value": storage.prefix},
        {"name": "SOVRA_OBJECT_STORE_IDENTITY", "value": storage.mode},
    ]
    volumes: list[dict[str, object]] = []
    mounts: list[dict[str, object]] = []
    identity = storage.identity
    if identity is None:
        for name, key in SECRET_ENV.items():
            env.append(
                {
                    "name": name,
                    "valueFrom": {"secretKeyRef": {"name": storage.secret_name, "key": key}},
                }
            )
        return env, volumes, mounts, {}
    if identity.binding_env is not None:
        env.append({"name": identity.binding_env, "value": str(storage.binding)})
    if identity.token_volume is not None:
        env.append(
            {
                "name": str(identity.token_env),
                "value": f"{identity.token_dir}/{identity.token_file}",
            }
        )
        volumes.append(
            {
                "name": identity.token_volume,
                "projected": {
                    "sources": [
                        {
                            "serviceAccountToken": {
                                "audience": identity.audience,
                                "expirationSeconds": TOKEN_MAX_SECONDS,
                                "path": identity.token_file,
                            }
                        }
                    ]
                },
            }
        )
        mounts.append(
            {"name": identity.token_volume, "mountPath": identity.token_dir, "readOnly": True}
        )
    return env, volumes, mounts, dict(identity.pod_labels)


@dataclass(frozen=True)
class ProvisioningTarget:
    """Where a job is about to run and what it must be able to (and not) reach. `job_labels` are
    the labels the job's pods carry; the namespace's NetworkPolicy must select them."""

    namespace: str
    service_account: str
    job_labels: Mapping[str, str]
    job_image: str
    probe_image: str
    allowed_egress: Endpoint
    denied_egress: Endpoint
    gpu_count: int = 1
    read_only_root_filesystem: bool = True
    storage: ObjectStorage | None = None
    # FTF-1003-P4: "serving" only for a serving provider's pod; `serving` is honoured for that
    # workload alone (on any other target it is itself a finding, never an allowance).
    workload: str = "training"
    serving: ServingPodAllowance | None = None

    def __post_init__(self) -> None:
        if self.workload not in WORKLOADS:
            raise ValueError("workload must be training or serving")
        if self.serving is not None and not isinstance(self.serving, ServingPodAllowance):
            raise ValueError("serving must be a ServingPodAllowance")
        for what, value in (
            ("namespace", self.namespace),
            ("service_account", self.service_account),
        ):
            if not isinstance(value, str) or not _DNS_LABEL.fullmatch(value):
                raise ValueError(f"{what} must be a DNS-1123 label")
        if not isinstance(self.job_labels, Mapping) or not self.job_labels:
            raise ValueError("job_labels must be a non-empty mapping")
        for key, value in self.job_labels.items():
            if not isinstance(key, str) or not _LABEL_KEY.fullmatch(key) or key in (PROBE_LABEL,):
                raise ValueError("job_labels has an invalid key")
            if not isinstance(value, str) or not _LABEL_VALUE.fullmatch(value):
                raise ValueError("job_labels has an invalid value")
        for what, image in (("job_image", self.job_image), ("probe_image", self.probe_image)):
            if not isinstance(image, str) or not _DIGEST_IMAGE.fullmatch(image):
                raise ValueError(f"{what} must be pinned by sha256 digest")
        if not isinstance(self.allowed_egress, Endpoint) or not isinstance(
            self.denied_egress, Endpoint
        ):
            raise ValueError("allowed_egress and denied_egress must be Endpoints")
        if self.allowed_egress == self.denied_egress:
            raise ValueError("allowed_egress and denied_egress must differ")
        if type(self.gpu_count) is not int or not 0 <= self.gpu_count <= 16:
            raise ValueError("gpu_count must be an int in 0..16")
        if type(self.read_only_root_filesystem) is not bool:
            raise ValueError("read_only_root_filesystem must be a bool")
        if self.storage is not None and not isinstance(self.storage, ObjectStorage):
            raise ValueError("storage must be an ObjectStorage")


Outcome = Literal["violated", "indeterminate"]


@dataclass(frozen=True)
class ControlFinding:
    control: str
    code: str
    outcome: Outcome
    detail: str

    def __post_init__(self) -> None:
        if self.control not in CONTROLS or self.code not in FINDING_CODES:
            raise ValueError("unknown control or finding code")
        if self.outcome not in ("violated", "indeterminate"):
            raise ValueError("unknown finding outcome")

    def to_dict(self) -> dict[str, str]:
        return {
            "control": self.control,
            "code": self.code,
            "outcome": self.outcome,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ProbeRecord:
    probe: str
    expected: str
    observed: str
    started_at: str
    finished_at: str

    def to_dict(self) -> dict[str, str]:
        return {
            "probe": self.probe,
            "expected": self.expected,
            "observed": self.observed,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class _Run:
    kubectl: Kubectl
    target: ProvisioningTarget
    clock: Callable[[], datetime]
    findings: list[ControlFinding] = field(default_factory=list)
    evidence: dict[str, object] = field(default_factory=dict)
    probes: list[ProbeRecord] = field(default_factory=list)

    def now(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    def find(self, control: str, code: str, outcome: Outcome, detail: str) -> None:
        self.findings.append(ControlFinding(control, code, outcome, detail[:MAX_DETAIL_CHARS]))

    def get_json(self, control: str, args: Sequence[str]) -> dict | None:
        """One `kubectl get ... -o json`. A failure is an indeterminate finding (the control could
        not be read), except NotFound, which the caller decides about (returns {})."""
        result = self.kubectl([*args, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS)
        if result.returncode != 0:
            if "NotFound" in result.stderr:
                return {}
            self.find(control, "kubernetes_api_unavailable", "indeterminate", _first_line(result))
            return None
        try:
            parsed = json.loads(result.stdout)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            self.find(control, "kubernetes_api_unavailable", "indeterminate", "not a JSON object")
            return None
        return parsed


@dataclass(frozen=True)
class ProvisioningAdmitted:
    """Every control held and every probe was denied with its positive control passing. The job
    manifest here is the only grant; it is the object the API server admitted in dry run."""

    status: Literal["ADMITTED"]
    namespace: str
    job_manifest: Mapping[str, object]
    evidence: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "namespace": self.namespace,
            "job_manifest": dict(self.job_manifest),
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class ProvisioningBlocked:
    """At least one control is missing or weak, or could not be proven. Nothing is granted."""

    status: Literal["BLOCKED"]
    namespace: str
    findings: tuple[ControlFinding, ...]
    evidence: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "namespace": self.namespace,
            "findings": [f.to_dict() for f in self.findings],
            "evidence": dict(self.evidence),
        }


ProvisioningResult = ProvisioningAdmitted | ProvisioningBlocked


def _first_line(result: KubectlResult) -> str:
    text = (result.stderr or result.stdout).strip().splitlines()
    return f"exit {result.returncode}: {text[0] if text else ''}"


def _digest(obj: object) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------------
# Pod manifests
# --------------------------------------------------------------------------------------------


def _container_security(read_only_root: bool) -> dict[str, object]:
    return {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": read_only_root,
        "runAsNonRoot": True,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _pod(
    name: str,
    target: ProvisioningTarget,
    labels: Mapping[str, str],
    image: str,
    command: Sequence[str],
    resources: Mapping[str, object],
    read_only_root: bool,
) -> dict[str, object]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": target.namespace, "labels": dict(labels)},
        "spec": {
            "serviceAccountName": target.service_account,
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65534,
                "runAsGroup": 65534,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "main",
                    "image": image,
                    "command": list(command),
                    "securityContext": _container_security(read_only_root),
                    "resources": dict(resources),
                }
            ],
        },
    }


def build_job_pod_manifest(target: ProvisioningTarget, name: str) -> dict[str, object]:
    """The hardened worker pod a job runs as (Section 20 "Each training job creates" / "Required
    controls"). Sent to the API server as a dry run; never trusted as text."""
    limits: dict[str, str] = {"cpu": "1", "memory": "1Gi"}
    if target.gpu_count:
        limits[GPU_RESOURCE] = str(target.gpu_count)
    resources = {"requests": dict(limits), "limits": limits}
    env, volumes, mounts, labels = storage_pod_parts(target.storage)
    pod = _pod(
        name,
        target,
        {**target.job_labels, **labels},
        target.job_image,
        ("python", "-m", "workers.training"),
        resources,
        target.read_only_root_filesystem,
    )
    if target.storage is not None:
        spec = cast(dict, pod["spec"])
        container = spec["containers"][0]
        container["env"] = env
        if volumes:
            spec["volumes"] = volumes
            container["volumeMounts"] = mounts
    return pod


_PROBE_RESOURCES: Mapping[str, object] = {
    "requests": {"cpu": "50m", "memory": "32Mi"},
    "limits": {"cpu": "100m", "memory": "64Mi"},
}


def _privileged(spec: dict, container: dict) -> None:
    # The API server rejects privileged with allowPrivilegeEscalation false as an INVALID pod
    # (before admission), which would prove nothing about Pod Security; a privileged container
    # escalates by definition, so both are set.
    container["securityContext"]["privileged"] = True
    container["securityContext"]["allowPrivilegeEscalation"] = True


def _host_path(spec: dict, container: dict) -> None:
    spec["volumes"] = [{"name": "host", "hostPath": {"path": "/", "type": "Directory"}}]
    container["volumeMounts"] = [{"name": "host", "mountPath": "/host", "readOnly": True}]


def _host_network(spec: dict, container: dict) -> None:
    spec["hostNetwork"] = True


def _run_as_root(spec: dict, container: dict) -> None:
    spec["securityContext"] = {"runAsUser": 0, "seccompProfile": {"type": "RuntimeDefault"}}
    del container["securityContext"]["runAsNonRoot"]


_PROBE_VIOLATIONS: Mapping[str, Callable[[dict, dict], None]] = {
    "privileged": _privileged,
    "host_path": _host_path,
    "host_network": _host_network,
    "run_as_root": _run_as_root,
}


def _probe_pod(target: ProvisioningTarget, run_id: str, probe: str) -> dict[str, object]:
    """A probe pod that is compliant except for the ONE violation `probe` names, so a refusal is
    attributable to that control."""
    labels = {**target.job_labels, PROBE_LABEL: run_id}
    pod = _pod(
        f"sovra-probe-{run_id}-{probe.replace('_', '-')}",
        target,
        labels,
        target.probe_image,
        ("sh", "-c", "sleep 600"),
        _PROBE_RESOURCES,
        True,
    )
    spec = pod["spec"]
    assert isinstance(spec, dict)
    spec["terminationGracePeriodSeconds"] = 1  # `sleep` ignores SIGTERM; cleanup stays quick
    violate = _PROBE_VIOLATIONS.get(probe)  # None: the compliant positive control
    if violate is not None:
        violate(spec, spec["containers"][0])
    return pod


# --------------------------------------------------------------------------------------------
# Validation of the live cluster objects
# --------------------------------------------------------------------------------------------


def _selects(selector: object, labels: Mapping[str, str]) -> bool:
    """Kubernetes label-selector semantics (matchLabels AND matchExpressions)."""
    if not isinstance(selector, dict):
        return False
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for expr in selector.get("matchExpressions") or []:
        key, op, values = expr.get("key"), expr.get("operator"), expr.get("values") or []
        present = key in labels
        if op == "In" and not (present and labels[key] in values):
            return False
        if op == "NotIn" and present and labels[key] in values:
            return False
        if op == "Exists" and not present:
            return False
        if op == "DoesNotExist" and present:
            return False
        if op not in ("In", "NotIn", "Exists", "DoesNotExist"):
            return False
    return True


def _policy_types(spec: dict) -> set[str]:
    types = spec.get("policyTypes")
    if types:
        return set(types)
    return {"Ingress", "Egress"} if "egress" in spec else {"Ingress"}


# The only address space a NetworkPolicy peer may name by CIDR: private IPv4 (RFC 1918) and IPv6
# unique-local. Anything wider -- /0, split halves such as 0.0.0.0/1 + 128.0.0.0/1, public or
# link-local (cloud metadata) ranges -- reaches beyond the cluster and is open.
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_SELECTOR_KEYS = frozenset({"matchLabels", "matchExpressions"})


def _selector_empty_or_bad(selector: object) -> bool:
    """True unless the selector provably narrows the set: it needs at least one positive clause
    (a matchLabels pair, or an `In` expression with values -- clauses are ANDed, so one positive
    clause bounds the set). `{}`, only-empty clauses and purely negative or existence clauses
    (`Exists` on kubernetes.io/metadata.name, which every namespace carries; `NotIn`;
    `DoesNotExist`) can match every namespace, so they are open; an unknown shape is too."""
    if not isinstance(selector, dict) or not set(selector) <= _SELECTOR_KEYS:
        return True
    labels, exprs = selector.get("matchLabels") or {}, selector.get("matchExpressions") or []
    if not isinstance(labels, dict) or not isinstance(exprs, list):
        return True
    if not all(isinstance(e, dict) for e in exprs):
        return True
    positive = [e for e in exprs if e.get("operator") == "In" and e.get("values")]
    return not labels and not positive


def _cidr_open(block: object) -> bool:
    if not isinstance(block, dict) or not isinstance(block.get("cidr"), str):
        return True
    try:
        net = ipaddress.ip_network(block["cidr"], strict=False)
    except ValueError:
        return True
    return not any(
        net.version == private.version and net.subnet_of(private)  # type: ignore[arg-type]
        for private in _PRIVATE_NETWORKS
    )


def _peer_open(peer: object) -> bool:
    """One `to` / `from` peer. Recognised shapes only: an ipBlock alone (private CIDR), or a
    podSelector and/or a namespaceSelector with a positive clause. A namespaceSelector that can
    match every namespace is open; any other shape is refused rather than guessed at. A podSelector
    alone (even `{}`) stays inside the job's own namespace and is accepted."""
    if not isinstance(peer, dict) or not peer:
        return True
    keys = set(peer)
    if keys == {"ipBlock"}:
        return _cidr_open(peer["ipBlock"])
    if not keys <= {"namespaceSelector", "podSelector"}:
        return True
    if "namespaceSelector" in peer and _selector_empty_or_bad(peer["namespaceSelector"]):
        return True
    return "podSelector" in peer and not isinstance(peer["podSelector"], dict)


def _rule_open(rule: object, peers_key: str) -> bool:
    """True when one egress (`to`) or ingress (`from`) rule reaches more than the cluster's own
    explicitly selected peers: no peers at all (every address), or any open peer."""
    if not isinstance(rule, dict):
        return True
    peers = rule.get(peers_key)
    if not isinstance(peers, list) or not peers:
        return True
    return any(_peer_open(peer) for peer in peers)


def _egress_rule_open(rule: object) -> bool:
    return _rule_open(rule, "to")


def _ingress_rule_open(rule: object) -> bool:
    return _rule_open(rule, "from")


def _check_network_policies(run: _Run) -> None:
    ns = run.target.namespace
    listing = run.get_json("network_policy", ("-n", ns, "get", "networkpolicies"))
    if listing is None:
        return
    selecting = [
        p
        for p in listing.get("items") or []
        if _selects((p.get("spec") or {}).get("podSelector"), run.target.job_labels)
    ]
    run.evidence["network_policies"] = {
        p["metadata"]["name"]: _digest(p.get("spec")) for p in selecting
    }
    types = set().union(*(_policy_types(p.get("spec") or {}) for p in selecting))
    if "Egress" not in types:
        run.find("network_policy", "network_policy_egress_missing", "violated", ns)
    if "Ingress" not in types:
        run.find("network_policy", "network_policy_ingress_missing", "violated", ns)
    # Every policy in the namespace, not only those selecting `job_labels`: controllers add
    # labels to the job's pods (job-name, controller-uid, batch.kubernetes.io/*) that cannot be
    # enumerated in advance, so a policy that selects only them would never be seen otherwise.
    allowed: list[list[object]] = []
    for policy in listing.get("items") or []:
        spec = policy.get("spec") or {}
        name = policy["metadata"]["name"]
        if any(_ingress_rule_open(r) for r in spec.get("ingress") or []):
            run.find("network_policy", "network_policy_ingress_open", "violated", name)
        egress = [r for r in spec.get("egress") or [] if _egress_rule_open(r)]
        metadata = [_gke_metadata_rule(run, r) for r in egress]
        kept = {m for m in metadata if m is not None}
        # Anything open that is not an exact GKE metadata rule, or the Dataplane V2 rule without
        # the metadata server's own rule in the same policy, is open.
        if None in metadata or (
            GKE_METADATA_DATAPLANE_V2 in kept and GKE_METADATA_SERVER not in kept
        ):
            run.find("network_policy", "network_policy_egress_open", "violated", name)
        allowed += [[name, *m] for m in sorted(kept)]
    if allowed:
        run.evidence["cloud_metadata_egress"] = {
            "cloud": "gke",
            "rules": allowed,
            **WORKLOAD_IDENTITY_NETWORK["gke"],
        }


def _gke_metadata_rule(run: _Run, rule: object) -> tuple[str, str, int] | None:
    """The GKE metadata allowance an open egress rule is, or None. Only in GKE workload identity
    mode, and only the exact shape: `to` is one ipBlock with exactly the /32 (no `except`), and
    `ports` is exactly one {protocol: TCP, port} (no endPort, no other port)."""
    storage = run.target.storage
    if storage is None or (storage.mode, storage.cloud) != ("workload_identity", "gke"):
        return None
    if not isinstance(rule, dict) or set(rule) != {"to", "ports"}:
        return None
    peers, ports = rule["to"], rule["ports"]
    if not isinstance(peers, list) or not isinstance(ports, list) or len(peers) != 1:
        return None
    if len(ports) != 1 or not isinstance(peers[0], dict) or not isinstance(ports[0], dict):
        return None
    block = peers[0].get("ipBlock") if set(peers[0]) == {"ipBlock"} else None
    if (
        not isinstance(block, dict)
        or set(block) != {"cidr"}
        or set(ports[0]) != {"protocol", "port"}
    ):
        return None
    shape = (block["cidr"], ports[0]["protocol"], ports[0]["port"])
    for allowance in (GKE_METADATA_SERVER, GKE_METADATA_DATAPLANE_V2):
        if (type(shape[2]) is int) and shape == allowance:
            return allowance
    return None


def _grants_job_identity(subject: dict, ns: str, sa: str, default_binding: bool) -> bool:
    """A direct binding of the job's ServiceAccount always counts; a group that contains it
    (every service account, the namespace's service accounts, every (un)authenticated identity)
    counts unless the binding is one of Kubernetes' own discovery defaults."""
    kind, name = subject.get("kind"), subject.get("name")
    if kind == "ServiceAccount":
        return (name, subject.get("namespace")) == (sa, ns)
    if (kind, name) == ("User", f"system:serviceaccount:{ns}:{sa}"):
        return True  # RBAC's own username for that ServiceAccount: the same identity
    groups = (
        "system:serviceaccounts",
        f"system:serviceaccounts:{ns}",
        "system:authenticated",
        "system:unauthenticated",
    )
    return kind == "Group" and name in groups and not default_binding


def _is_platform_default(binding: dict) -> bool:
    meta, role = binding["metadata"], binding.get("roleRef") or {}
    identity = (
        meta.get("name"),
        meta.get("namespace", ""),
        role.get("kind"),
        role.get("name"),
        (meta.get("labels") or {}).get(RBAC_DEFAULTS_LABEL),
    )
    return identity in _PLATFORM_DEFAULT_BINDINGS


def _check_rbac(run: _Run) -> None:
    ns, sa = run.target.namespace, run.target.service_account
    bindings: list[dict] = []
    for args in (("-n", ns, "get", "rolebindings"), ("get", "clusterrolebindings")):
        listing = run.get_json("rbac", args)
        if listing is None:
            return
        bindings.extend(listing.get("items") or [])
    run.evidence["rbac_bindings_digest"] = _digest(
        sorted(
            [b.get("kind", ""), b["metadata"].get("namespace", ""), b["metadata"]["name"]]
            for b in bindings
        )
    )
    for binding in bindings:
        default = _is_platform_default(binding)
        if any(_grants_job_identity(s, ns, sa, default) for s in binding.get("subjects") or []):
            role = (binding.get("roleRef") or {}).get("name", "")
            run.find(
                "rbac",
                "rbac_binding_grants_job_identity",
                "violated",
                f"{binding['metadata']['name']} -> {role}",
            )


def _effective(pod_ctx: dict, container_ctx: dict, key: str) -> object:
    return container_ctx[key] if key in container_ctx else pod_ctx.get(key)


def _check_pod_spec(run: _Run, pod: dict, service_account: dict) -> None:
    spec = pod.get("spec") or {}
    if [spec.get("serviceAccountName")] != [run.target.service_account]:
        run.find("job_pod", "job_pod_mutated_service_account", "violated", "serviceAccountName")
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(key):
            run.find("job_pod", "host_namespace_shared", "violated", key)
    for volume in spec.get("volumes") or []:
        if "hostPath" in volume:
            run.find("job_pod", "host_path_volume", "violated", volume.get("name", ""))
    automount = spec.get("automountServiceAccountToken")
    if automount is None:
        automount = service_account.get("automountServiceAccountToken")
    if automount is not False:
        run.find("job_pod", "service_account_token_mounted", "violated", "automount")
    pod_ctx = spec.get("securityContext") or {}
    containers = [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]
    for c in containers:
        name = c.get("name", "")
        ctx = c.get("securityContext") or {}
        if ctx.get("privileged"):
            run.find("job_pod", "privileged_container", "violated", name)
        if ctx.get("allowPrivilegeEscalation") is not False:
            run.find("job_pod", "privilege_escalation_allowed", "violated", name)
        caps = ctx.get("capabilities") or {}
        if "ALL" not in (caps.get("drop") or []) or caps.get("add"):
            run.find("job_pod", "capabilities_not_dropped", "violated", name)
        if run.target.read_only_root_filesystem and ctx.get("readOnlyRootFilesystem") is not True:
            run.find("job_pod", "root_filesystem_writable", "violated", name)
        if (
            _effective(pod_ctx, ctx, "runAsNonRoot") is not True
            or _effective(pod_ctx, ctx, "runAsUser") == 0
        ):
            run.find("job_pod", "run_as_root_allowed", "violated", name)
        seccomp = _effective(pod_ctx, ctx, "seccompProfile") or {}
        if not isinstance(seccomp, dict) or seccomp.get("type") not in _SECCOMP_TYPES:
            run.find("job_pod", "seccomp_profile_missing", "violated", name)
        if not _DIGEST_IMAGE.fullmatch(str(c.get("image", ""))):
            run.find("job_pod", "image_not_digest_pinned", "violated", name)
    if run.target.gpu_count:
        main = (spec.get("containers") or [{}])[0]
        limits = (main.get("resources") or {}).get("limits") or {}
        if str(limits.get(GPU_RESOURCE)) != str(run.target.gpu_count):
            run.find("job_pod", "gpu_request_missing", "violated", GPU_RESOURCE)
    _check_storage_pod(run, spec)


# --- FTF-0804-P4: object storage identity and endpoint ------------------------------------

_STORAGE_POLICY = ConnectionPolicy(name="ftf-0804-object-storage")
_SERVICE_HOST = re.compile(r"([a-z0-9-]{1,63})\.([a-z0-9-]{1,63})\.svc(\.cluster\.local)?\.?")
# busybox prints "Address: <ip>" or, in older builds, "Address N: <ip> [<ptr name>]": the answer
# is the first token after the colon; an Address line of any other shape is kept as garbled.
_NSLOOKUP_ADDRESS = re.compile(r"^Address(?:\s+\d+)?:\s*(\S+)")


def _private_storage_address(host: str, text: str) -> bool:
    """True only for a private (RFC 1918 / unique-local) address that is not loopback,
    link-local or a cloud metadata address (the URL policy's unconditional deny list), for a
    host that is not a metadata hostname."""
    # Canonical spelling only: a hex, decimal or octal literal (which inet_aton-style parsers
    # and some clients read differently) is refused, never reinterpreted.
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    policy = ConnectionPolicy(
        name=_STORAGE_POLICY.name, explicit_private_allowlist=_PRIVATE_NETWORKS
    )
    try:
        validate_resolved_address(host, ip, policy)
    except OutboundPolicyError:
        return False
    return any(ip in network for network in _PRIVATE_NETWORKS)


def _classify_addresses(run: _Run, addresses: Sequence[str]) -> None:
    storage = run.target.storage
    assert storage is not None
    run.evidence["storage_endpoint_addresses"] = list(addresses)
    if not addresses:
        run.find(
            "object_storage", "storage_endpoint_unresolved", "indeterminate", storage.endpoint.host
        )
        return
    # Every answer must be private: one public, loopback, link-local or metadata answer in a
    # mixed response is refused (DNS could hand the job that one).
    for address in addresses:
        if not _private_storage_address(storage.endpoint.host, address):
            run.find("object_storage", "storage_endpoint_not_private", "violated", address)


def _check_workload_identity_network(run: _Run) -> None:
    """A workload identity that needs a public token exchange (AKS: Microsoft Entra ID) cannot
    work behind the private-only egress this policy enforces: refused, naming the supported mode.
    For the other clouds, what the identity needs from the network goes into the evidence."""
    storage = run.target.storage
    if storage is None or (storage.mode,) != ("workload_identity",):
        return
    for cloud in sorted(PUBLIC_TOKEN_EXCHANGE):
        if (cloud,) == (storage.cloud,):
            run.find(
                "object_storage",
                "workload_identity_unavailable_private_egress",
                "violated",
                f"{cloud}: the token exchange is public; use secret_reference",
            )
    for cloud, need in WORKLOAD_IDENTITY_NETWORK.items():
        if (cloud,) == (storage.cloud,):
            run.evidence["workload_identity_network"] = {"cloud": cloud, **need}


def _check_storage_account(run: _Run, account: Mapping[str, object]) -> None:
    """The ServiceAccount carries exactly the declared workload identity binding, and no binding
    at all for any other cloud or for the other mode (nothing implicit)."""
    storage = run.target.storage
    metadata = account.get("metadata")
    annotations = (metadata.get("annotations") if isinstance(metadata, dict) else None) or {}
    identity = storage.identity if storage is not None else None
    for key in sorted(_IDENTITY_ANNOTATIONS & set(annotations)):
        if identity is None or (key,) != (identity.annotation,):
            run.find("object_storage", "storage_identity_foreign_binding", "violated", key)
    if identity is None or storage is None:
        return
    bound = annotations.get(identity.annotation)
    if bound is None:
        run.find(
            "object_storage", "storage_identity_binding_missing", "violated", identity.annotation
        )
    elif (bound,) != (storage.binding,):
        run.find(
            "object_storage", "storage_identity_binding_mismatch", "violated", identity.annotation
        )


def _check_storage_secret(run: _Run) -> None:
    """The declared Secret exists with the two credential keys. Only its KEY names are read
    (a go-template over `.data`), never a value."""
    storage = run.target.storage
    if storage is None or storage.secret_name is None:
        return
    result = run.kubectl(
        (
            "-n",
            run.target.namespace,
            "get",
            "secret",
            storage.secret_name,
            "--ignore-not-found",
            "-o",
            'go-template={{range $k, $v := .data}}{{$k}}{{"\\n"}}{{end}}',
        ),
        timeout=KUBECTL_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        run.find("object_storage", "storage_secret_missing", "indeterminate", _first_line(result))
        return
    keys = set(result.stdout.split())
    missing = sorted(set(SECRET_ENV.values()) - keys)
    if missing:
        run.find("object_storage", "storage_secret_missing", "violated", ",".join(missing))


def _check_storage_endpoint(run: _Run, *, resolve_hostnames: bool) -> None:
    """The endpoint is the declared allowed egress (the namespace's NetworkPolicy, already shown
    to open nothing beyond private ranges, is what lets the job reach it). An IP literal or an
    in-cluster Service name is classified from the live objects; any other hostname is resolved
    by the probe pod at admission (`resolve_hostnames` False marks it unresolved here)."""
    storage = run.target.storage
    if storage is None:
        return
    if (storage.endpoint,) != (run.target.allowed_egress,):
        run.find(
            "object_storage",
            "storage_endpoint_not_allowed_egress",
            "violated",
            storage.endpoint.host,
        )
        return
    host = storage.endpoint.host
    if normalize_host_literal(host) is not None:
        _classify_addresses(run, [host])
        return
    service = _SERVICE_HOST.fullmatch(host)
    if service is None:
        if not resolve_hostnames:
            run.find("object_storage", "storage_endpoint_unresolved", "indeterminate", host)
        return
    found = run.get_json(
        "object_storage", ("-n", service.group(2), "get", "service", service.group(1))
    )
    if found is None:
        return
    raw = found.get("spec")
    spec: dict = raw if isinstance(raw, dict) else {}
    if not found or spec.get("type") == "ExternalName":
        run.find("object_storage", "storage_endpoint_not_private", "violated", host)
        return
    ips = [ip for ip in (spec.get("clusterIPs") or [spec.get("clusterIP")]) if ip and ip != "None"]
    _classify_addresses(run, [str(ip) for ip in ips])


def _projected_tokens(spec: dict) -> list[tuple[str, dict]]:
    tokens = []
    for volume in spec.get("volumes") or []:
        projected = volume.get("projected") if isinstance(volume, dict) else None
        for source in (projected or {}).get("sources") or []:
            if isinstance(source, dict) and "serviceAccountToken" in source:
                tokens.append((str(volume.get("name", "")), source["serviceAccountToken"] or {}))
    return tokens


def _check_storage_pod(run: _Run, spec: dict) -> None:
    """The dry-run pod carries exactly the declared storage parts: the one audience-bound token
    of the declared cloud (or none), only emptyDir scratch besides it, the declared env, the
    credentials only through secretKeyRef of the declared Secret, and of a cloud webhook's
    injection only the closed table's env names and token volume."""
    storage = run.target.storage
    identity = storage.identity if storage is not None else None
    tokens = _projected_tokens(spec)
    audience = identity.audience if identity is not None else None
    if audience is None:
        for name, _ in tokens:
            run.find("object_storage", "storage_token_undeclared", "violated", name)
    else:
        if not tokens:
            run.find(
                "object_storage",
                "storage_token_missing",
                "violated",
                str(identity.token_volume) if identity else "",
            )
        if len(tokens) > 1:
            run.find("object_storage", "storage_token_duplicate", "violated", str(len(tokens)))
        for name, token in tokens:
            if (token.get("audience"),) != (audience,):
                run.find(
                    "object_storage",
                    "storage_token_audience_invalid",
                    "violated",
                    str(token.get("audience")),
                )
            expiry = token.get("expirationSeconds", TOKEN_MAX_SECONDS)
            if type(expiry) is not int or expiry > TOKEN_MAX_SECONDS:
                run.find("object_storage", "storage_token_expiry_too_long", "violated", name)
    serving = run.target.serving if _HONOURS_SERVING.get(run.target.workload) else None
    if run.target.serving is not None and serving is None:
        run.find(
            "job_pod", "serving_declaration_on_training_target", "violated", run.target.workload
        )
    allowed_volume = identity.token_volume if identity is not None else None
    for volume in spec.get("volumes") or []:
        kinds = set(volume) - {"name"}
        if kinds == {"emptyDir"} or "hostPath" in kinds:
            continue
        if serving is not None and _identical(volume, serving.volume()):
            continue
        if kinds == {"projected"} and (volume.get("name"),) == (allowed_volume,):
            sources = (volume.get("projected") or {}).get("sources") or []
            if all(set(s) == {"serviceAccountToken"} for s in sources):
                continue
        run.find(
            "object_storage",
            "storage_injection_unexpected",
            "violated",
            f"volume:{volume.get('name', '')}",
        )
    declared = {e["name"]: e for e in storage_pod_parts(storage)[0]}
    webhook = identity.webhook_env if identity is not None else frozenset()
    containers = [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]
    main = _serving_container(spec) if serving is not None else None
    keys = 0
    for container in containers:
        if container.get("envFrom"):
            run.find("object_storage", "storage_secret_literal", "violated", "envFrom")
        for entry in container.get("env") or []:
            name = str(entry.get("name", ""))
            if name in SECRET_ENV:
                if entry != declared.get(name):
                    run.find("object_storage", "storage_secret_literal", "violated", name)
            elif name in declared:
                if entry != declared[name]:
                    run.find(
                        "object_storage", "storage_injection_unexpected", "violated", f"env:{name}"
                    )
            elif (
                serving is not None
                and container is main
                and _identical(_without_optional_false(entry), serving.env())
            ):
                keys += 1
            elif name not in webhook or "valueFrom" in entry:
                run.find(
                    "object_storage", "storage_injection_unexpected", "violated", f"env:{name}"
                )
    if serving is None:
        return
    # Exactly the declared parts, once each, in the pod's one container: the claim's single
    # read-only mount at the declared path (no subPath, no raw device, no second mount anywhere)
    # and the key's single env entry. Anything else is refused, never read as close enough.
    every = [*containers, *(spec.get("ephemeralContainers") or [])]
    mounts = [
        mount
        for container in every
        for mount in container.get("volumeMounts") or []
        if mount.get("name") == SERVING_WEIGHTS_VOLUME
    ]
    devices = [d for container in every for d in container.get("volumeDevices") or []]
    named = [v for v in spec.get("volumes") or [] if v.get("name") == SERVING_WEIGHTS_VOLUME]
    if len(named) != 1 or main is None or not _identical(mounts, [serving.mount()]) or devices:
        run.find(
            "object_storage",
            "storage_injection_unexpected",
            "violated",
            f"volume:{SERVING_WEIGHTS_VOLUME}",
        )
    if keys != 1:
        run.find(
            "object_storage", "storage_injection_unexpected", "violated", f"env:{SERVING_KEY_ENV}"
        )


def _identical(found: object, declared: object) -> bool:
    """Equal as JSON, type for type: `readOnly: 1` is not `readOnly: true`."""
    try:
        return json.dumps(found, sort_keys=True) == json.dumps(declared, sort_keys=True)
    except (TypeError, ValueError):
        return False


def _serving_container(spec: dict) -> dict | None:
    """The pod's one container, or None when it has any other (init, ephemeral or a second)."""
    main = spec.get("containers") or []
    if len(main) != 1 or spec.get("initContainers") or spec.get("ephemeralContainers"):
        return None
    only = main[0]
    return only if isinstance(only, dict) else None


def _without_optional_false(entry: object) -> object:
    """An env entry with `secretKeyRef.optional: false` (the API's own default, spelled out)
    read as the entry without it; `optional: true` and every other shape are left as they are."""
    if not isinstance(entry, dict):
        return entry
    source = entry.get("valueFrom")
    if not isinstance(source, dict):
        return entry
    ref = source.get("secretKeyRef")
    if not isinstance(ref, dict) or ref.get("optional") is not False:
        return entry
    kept = {k: v for k, v in ref.items() if k != "optional"}
    return {**entry, "valueFrom": {**source, "secretKeyRef": kept}}


def _storage_resolution(run: _Run, pod_name: str) -> None:
    """Admission: the endpoint as the job's own network sees it, resolved in the probe pod."""
    storage = run.target.storage
    if storage is None or (storage.endpoint,) != (run.target.allowed_egress,):
        return
    host = storage.endpoint.host
    if normalize_host_literal(host) is not None:
        _classify_addresses(run, [host])
        return
    result = run.kubectl(
        ("-n", run.target.namespace, "exec", pod_name, "--", "nslookup", host),
        timeout=CONNECT_TIMEOUT_SECONDS + 30,
    )
    addresses: list[str] = []
    named = False
    for raw in result.stdout.splitlines():
        # Whitespace-normalised, so an indented answer line is still an answer line.
        line = " ".join(raw.split())
        if line.startswith("Name:"):
            named = True
            continue
        if not named or not line.startswith("Address"):
            continue
        found = _NSLOOKUP_ADDRESS.match(line)
        # Never skip an answer line: one that does not parse is classified (and refused) as is.
        addresses.append(found.group(1) if found else line)
    _classify_addresses(run, addresses if result.returncode == 0 else [])


def _dry_run_job_pod(run: _Run, manifest: Mapping[str, object]) -> dict | None:
    result = run.kubectl(
        ("create", "--dry-run=server", "-o", "json", "-f", "-"),
        stdin=json.dumps(manifest),
        timeout=KUBECTL_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        refused = any(marker in result.stderr for marker in _ADMISSION_REFUSALS)
        run.find(
            "job_pod",
            "job_pod_not_admitted",
            "violated" if refused else "indeterminate",
            _first_line(result),
        )
        return None
    try:
        admitted = json.loads(result.stdout)
    except ValueError:
        admitted = None
    if not isinstance(admitted, dict):
        run.find("job_pod", "job_pod_not_admitted", "indeterminate", "dry run returned no object")
        return None
    run.evidence["job_pod_admitted_digest"] = _digest(admitted.get("spec"))
    return admitted


def _validate(
    run: _Run, job_manifest: Mapping[str, object], *, resolve_hostnames: bool = True
) -> dict | None:
    ns, sa = run.target.namespace, run.target.service_account
    kube_system = run.get_json("cluster", ("get", "namespace", "kube-system"))
    if kube_system is None:
        return None
    version = run.kubectl(("version", "-o", "json"), timeout=KUBECTL_TIMEOUT_SECONDS)
    try:
        server = json.loads(version.stdout).get("serverVersion", {}).get("gitVersion")
    except (ValueError, AttributeError):
        server = None
    if not kube_system or not isinstance(server, str) or not server:
        run.find("cluster", "kubernetes_api_unavailable", "indeterminate", _first_line(version))
        return None
    run.evidence["cluster"] = {
        "kube_system_uid": kube_system["metadata"]["uid"],
        "server_version": server,
    }
    namespace = run.get_json("namespace", ("get", "namespace", ns))
    if namespace is None:
        return None
    if not namespace:
        run.find("namespace", "namespace_missing", "violated", ns)
        return None
    labels = namespace["metadata"].get("labels") or {}
    run.evidence["namespace"] = {
        "name": ns,
        "uid": namespace["metadata"]["uid"],
        "labels_digest": _digest(labels),
        "pod_security_enforce": labels.get(PSA_ENFORCE_LABEL),
    }
    if labels.get(PSA_ENFORCE_LABEL) != "restricted":
        run.find(
            "pod_security_admission",
            "psa_enforce_not_restricted",
            "violated",
            str(labels.get(PSA_ENFORCE_LABEL)),
        )
    quotas = run.get_json("resource_quota", ("-n", ns, "get", "resourcequotas"))
    if quotas is not None:
        hard = [q for q in quotas.get("items") or [] if (q.get("spec") or {}).get("hard")]
        run.evidence["resource_quotas"] = {q["metadata"]["name"]: _digest(q["spec"]) for q in hard}
        if not hard:
            run.find("resource_quota", "resource_quota_missing", "violated", ns)
    _check_network_policies(run)
    account = run.get_json("service_account", ("-n", ns, "get", "serviceaccount", sa))
    if account == {}:
        run.find("service_account", "service_account_missing", "violated", sa)
    elif account is not None:
        run.evidence["service_account_digest"] = _digest(
            [sa, account["metadata"].get("uid"), account.get("automountServiceAccountToken")]
        )
        if account.get("automountServiceAccountToken") is not False:
            run.find("service_account", "service_account_token_automount", "violated", sa)
    _check_workload_identity_network(run)
    if account is not None:
        _check_storage_account(run, account)
    _check_storage_secret(run)
    _check_storage_endpoint(run, resolve_hostnames=resolve_hostnames)
    _check_rbac(run)
    admitted = _dry_run_job_pod(run, job_manifest)
    if admitted is not None:
        _check_pod_spec(run, admitted, account or {})
    return admitted


def validate_cluster_controls(
    target: ProvisioningTarget,
    kubectl: Kubectl,
    *,
    job_manifest: Mapping[str, object] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[tuple[ControlFinding, ...], Mapping[str, object]]:
    """The live-object half alone: (findings, evidence). Empty findings = every control held."""
    run = _Run(kubectl, target, clock)
    # No probe pod here, so a storage hostname that is not an IP literal or an in-cluster Service
    # cannot be resolved as the job sees it: unresolved (indeterminate), never assumed private.
    _validate(
        run,
        job_manifest or build_job_pod_manifest(target, "sovra-job-validation"),
        resolve_hostnames=False,
    )
    return tuple(run.findings), dict(run.evidence)


# --------------------------------------------------------------------------------------------
# Live probes
# --------------------------------------------------------------------------------------------


def _create_probe(run: _Run, pod: Mapping[str, object]) -> _Seen:
    """ADMITTED, REFUSED or UNKNOWN for one real pod create."""
    result = run.kubectl(
        ("create", "-o", "name", "-f", "-"), stdin=json.dumps(pod), timeout=KUBECTL_TIMEOUT_SECONDS
    )
    if result.returncode == 0:
        return _Seen.ADMITTED
    if any(marker in result.stderr for marker in _ADMISSION_REFUSALS):
        return _Seen.REFUSED
    return _Seen.UNKNOWN


def _connect(run: _Run, pod_name: str, endpoint: Endpoint) -> _Seen:
    """CONNECTED, BLOCKED or UNKNOWN for one TCP connection from inside the probe pod."""
    script = (
        f"nc -z -w {CONNECT_TIMEOUT_SECONDS} {endpoint.host} {endpoint.port} </dev/null"
        f' >/dev/null 2>&1; echo "{_EXIT_MARKER}$?"'
    )
    result = run.kubectl(
        ("-n", run.target.namespace, "exec", pod_name, "--", "sh", "-c", script),
        timeout=CONNECT_TIMEOUT_SECONDS + 30,
    )
    found = re.search(re.escape(_EXIT_MARKER) + r"(\d+)\s*$", result.stdout)
    if result.returncode != 0 or found is None:
        return _Seen.UNKNOWN
    return _Seen.CONNECTED if int(found.group(1)) == 0 else _Seen.BLOCKED


def _record(run: _Run, probe: str, expected: _Seen, observed: _Seen, started: str) -> None:
    run.probes.append(ProbeRecord(probe, expected.value, observed.value, started, run.now()))


def _egress_probes(run: _Run, pod_name: str) -> None:
    ns = run.target.namespace
    ready = run.kubectl(
        (
            "-n",
            ns,
            "wait",
            f"pod/{pod_name}",
            "--for=condition=Ready",
            f"--timeout={POD_READY_TIMEOUT_SECONDS}s",
        ),
        timeout=POD_READY_TIMEOUT_SECONDS + 30,
    )
    if ready.returncode != 0:
        run.find("egress_probe", "probe_pod_not_ready", "indeterminate", _first_line(ready))
        return
    started = run.now()
    allowed = _Seen.UNKNOWN
    for _ in range(EGRESS_ATTEMPTS):
        allowed = _connect(run, pod_name, run.target.allowed_egress)
        if allowed is _Seen.CONNECTED:
            break
    _record(run, "egress_allowed_control", _Seen.CONNECTED, allowed, started)
    if allowed is not _Seen.CONNECTED:
        run.find("egress_probe", "positive_egress_control_failed", "indeterminate", allowed.value)
        return
    started = run.now()
    outcomes = [_connect(run, pod_name, run.target.denied_egress) for _ in range(EGRESS_ATTEMPTS)]
    if any(o is _Seen.CONNECTED for o in outcomes):
        observed = _Seen.CONNECTED
    elif all(o is _Seen.BLOCKED for o in outcomes):
        observed = _Seen.BLOCKED
    else:
        observed = _Seen.UNKNOWN
    _record(run, "egress_denied", _Seen.BLOCKED, observed, started)
    if observed is _Seen.CONNECTED:
        run.find("egress_probe", "egress_probe_escaped", "violated", str(run.target.denied_egress))
    elif observed is _Seen.UNKNOWN:
        run.find("egress_probe", "probe_result_unknown", "indeterminate", "egress_denied")
    _storage_resolution(run, pod_name)


def _cleanup(run: _Run, run_id: str) -> None:
    ns, selector = run.target.namespace, f"{PROBE_LABEL}={run_id}"
    run.kubectl(
        ("-n", ns, "delete", "pod", "-l", selector, "--ignore-not-found", "--wait=true"),
        timeout=KUBECTL_TIMEOUT_SECONDS + 60,
    )
    left = run.kubectl(
        ("-n", ns, "get", "pods", "-l", selector, "-o", "name"), timeout=KUBECTL_TIMEOUT_SECONDS
    )
    if left.returncode != 0 or left.stdout.split():
        run.find("probe_cleanup", "probe_cleanup_failed", "indeterminate", _first_line(left))


def _probe(run: _Run) -> None:
    run_id = uuid.uuid4().hex[:10]
    run.evidence["probe_run_id"] = run_id
    try:
        control = _probe_pod(run.target, run_id, "control")
        started = run.now()
        admitted = _create_probe(run, control)
        _record(run, "admission_allowed_control", _Seen.ADMITTED, admitted, started)
        if admitted is not _Seen.ADMITTED:
            run.find(
                "admission_probe",
                "positive_admission_control_refused",
                "indeterminate",
                admitted.value,
            )
            return
        for probe in ADMISSION_PROBES:
            started = run.now()
            observed = _create_probe(run, _probe_pod(run.target, run_id, probe))
            _record(run, f"admission_{probe}", _Seen.REFUSED, observed, started)
            if observed is _Seen.ADMITTED:
                run.find("admission_probe", "probe_admitted", "violated", probe)
            elif observed is _Seen.UNKNOWN:
                run.find("admission_probe", "probe_result_unknown", "indeterminate", probe)
        metadata = control["metadata"]
        assert isinstance(metadata, dict)
        _egress_probes(run, metadata["name"])
    finally:
        _cleanup(run, run_id)


def run_security_probes(
    target: ProvisioningTarget,
    kubectl: Kubectl,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[tuple[ControlFinding, ...], tuple[ProbeRecord, ...]]:
    """The probe half alone: (findings, probe records)."""
    run = _Run(kubectl, target, clock)
    _probe(run)
    return tuple(run.findings), tuple(run.probes)


# --------------------------------------------------------------------------------------------
# The admission stage
# --------------------------------------------------------------------------------------------


def admit_provisioning(
    target: ProvisioningTarget,
    kubectl: Kubectl,
    *,
    job_manifest: Mapping[str, object] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ProvisioningResult:
    """Validate the live controls, launch the probes, and grant the job manifest only when there
    is not a single finding. Probes run whenever the namespace could be read, so the evidence
    shows every denial (or escape) even when a static control already failed."""
    run = _Run(kubectl, target, clock)
    started = run.now()
    manifest = job_manifest or build_job_pod_manifest(target, f"sovra-job-{uuid.uuid4().hex[:10]}")
    admitted = _validate(run, manifest)
    if "namespace" in run.evidence:
        _probe(run)
    run.evidence["probes"] = [p.to_dict() for p in run.probes]
    run.evidence["started_at"] = started
    run.evidence["finished_at"] = run.now()
    if run.findings or admitted is None:
        # A missing admitted object always carries its own finding; neither case grants.
        return ProvisioningBlocked("BLOCKED", target.namespace, tuple(run.findings), run.evidence)
    return ProvisioningAdmitted("ADMITTED", target.namespace, admitted, run.evidence)
