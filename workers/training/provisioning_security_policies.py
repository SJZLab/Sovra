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
from typing import Literal, Protocol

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

    def __post_init__(self) -> None:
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
    return _pod(
        name,
        target,
        target.job_labels,
        target.job_image,
        ("python", "-m", "workers.training"),
        resources,
        target.read_only_root_filesystem,
    )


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
    for policy in listing.get("items") or []:
        spec = policy.get("spec") or {}
        for key, is_open, code in (
            ("egress", _egress_rule_open, "network_policy_egress_open"),
            ("ingress", _ingress_rule_open, "network_policy_ingress_open"),
        ):
            if any(is_open(r) for r in spec.get(key) or []):
                run.find("network_policy", code, "violated", policy["metadata"]["name"])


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


def _validate(run: _Run, job_manifest: Mapping[str, object]) -> dict | None:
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
    _validate(run, job_manifest or build_job_pod_manifest(target, "sovra-job-validation"))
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
