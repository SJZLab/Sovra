"""FTF-1003-P4 -- the Kubernetes objects a BYOC serving deployment adds around its Job.

Pure builders and checks (no cluster access). Control-plane ruling 2026-12-02:

  * Service: ClusterIP only. `build_service` emits nothing that could expose the endpoint, and
    `service_exposure` re-checks the object the API server returns from a server-side dry run
    (type, externalIPs, loadBalancer*, externalTrafficPolicy, nodePort, externalName). A
    finding is a refusal; nothing is created.
  * NetworkPolicy: the stock FTF-0902 template (deny-by-default ingress AND egress, no DNS, no
    endpoints) selecting the deployment's pods, plus ONE ingress policy that admits only the
    operator-declared client selector to the front port. Policies are additive, so the pods are
    reachable from that client and nothing else, and reach nothing.
  * Pod: `pod_exposure` re-checks the admitted pod (the server dry run) for hostNetwork and any
    container hostPort, which FTF-0805 admission does not check by itself.
  * The weights volume is the declared claim, mounted read-only; the endpoint key is a
    `secretKeyRef` to the declared Secret. Neither comes from a request.
  * FTF-R008-P2c-S: the pod's PriorityClass is the operator's declaration too
    (`SOVRA_SERVING_BYOC_PRIORITY_CLASS`): on a cluster that keeps serving above training (the
    internal production chart's `<release>-serving` class, PreemptLowerPriority, over a training
    class that never preempts), a training run cannot take the serving pod's place. Declared, the
    built pod and the admitted pod (server dry run) carry exactly that class, or nothing is
    created; a `system-` class is refused (those are the cluster's own). Undeclared, the pod names
    none, as before.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from packages.security.network_policy_templates import (
    NetworkPolicyTemplate,
    render_network_policy_manifest,
)

from workers.deploy.serving_pod import API_KEY_ENV, TERMINATION_MESSAGE_PATH
from workers.training.provisioning_security_policies import ServingPodAllowance

READINESS_PATH: Final = "/health/ready"
READINESS_PERIOD_S: Final = 5
_DNS_LABEL: Final = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_LABEL_KEY: Final = re.compile(
    r"([a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
)
_LABEL_VALUE: Final = re.compile(r"([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?")
_SECRET_KEY: Final = re.compile(r"[-._a-zA-Z0-9]{1,253}")
_MOUNT: Final = re.compile(r"/[A-Za-z0-9._/-]{1,200}")
# A PriorityClass name is a DNS-1123 subdomain; `system-` names are the cluster's own critical
# classes, never a serving pod's.
_PRIORITY_CLASS: Final = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_RESERVED_PRIORITY_PREFIX: Final = "system-"
WEIGHTS_VOLUME: Final = "weights"
_EXPOSING_SPEC_KEYS: Final = ("externalIPs", "externalName", "externalTrafficPolicy")


@dataclass(frozen=True)
class ClientSelector:
    """Who may call the endpoint: pods with `pod_labels` in namespaces with `namespace_labels`."""

    namespace_labels: Mapping[str, str]
    pod_labels: Mapping[str, str]


@dataclass(frozen=True)
class ServingPodDeclaration:
    """The operator's declaration for serving in one namespace (never taken from a request)."""

    weights_claim: str
    weights_mount: str
    api_key_secret: str
    api_key_secret_key: str
    front_port: int
    client: ClientSelector
    # The PriorityClass the serving pod runs in; None: the pod names none.
    priority_class: str | None = None

    def __post_init__(self) -> None:
        if self.priority_class is not None and (
            type(self.priority_class) is not str
            or not _PRIORITY_CLASS.fullmatch(self.priority_class)
            or self.priority_class.startswith(_RESERVED_PRIORITY_PREFIX)
        ):
            raise ValueError("the priority class must be a DNS-1123 name outside system-")
        if not _DNS_LABEL.fullmatch(self.weights_claim):
            raise ValueError("the weights claim must be a DNS-1123 name")
        if not _MOUNT.fullmatch(self.weights_mount) or "/../" in f"{self.weights_mount}/":
            raise ValueError("the weights mount must be an absolute path without '..'")
        if not _DNS_LABEL.fullmatch(self.api_key_secret):
            raise ValueError("the endpoint key Secret must be a DNS-1123 name")
        if not _SECRET_KEY.fullmatch(self.api_key_secret_key):
            raise ValueError("the endpoint key's Secret key is not a valid key")
        if type(self.front_port) is not int or not 1024 <= self.front_port <= 65535:
            raise ValueError("the front port must lie in [1024, 65535]")
        for labels in (self.client.namespace_labels, self.client.pod_labels):
            _check_labels(labels)
        if not self.client.pod_labels and not self.client.namespace_labels:
            raise ValueError("the client selector must name at least one label")

    def allowance(self) -> ServingPodAllowance:
        """This declaration as FTF-0805's admission reads it: the one claim and the one Secret
        key a serving pod may carry (the admission policy of a serving provider names it)."""
        return ServingPodAllowance(
            weights_claim=self.weights_claim,
            weights_mount=self.weights_mount,
            api_key_secret=self.api_key_secret,
            api_key_secret_key=self.api_key_secret_key,
        )


def _check_labels(labels: Mapping[str, str]) -> None:
    if not isinstance(labels, Mapping) or len(labels) > 16:
        raise ValueError("a selector holds up to 16 labels")
    for key, value in labels.items():
        if not (
            type(key) is str
            and type(value) is str
            and _LABEL_KEY.fullmatch(key)
            and _LABEL_VALUE.fullmatch(value)
        ):
            raise ValueError("a selector label is not a valid Kubernetes label")


# -- the pod -------------------------------------------------------------------------------------


def serving_container_additions(declaration: ServingPodDeclaration) -> dict[str, object]:
    """What the serving container adds to the admitted Job pod: its port (no hostPort), the key
    from the declared Secret, and the declared claim mounted read-only."""
    return {
        "ports": [{"name": "serving", "containerPort": declaration.front_port, "protocol": "TCP"}],
        "env": [
            {
                "name": API_KEY_ENV,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": declaration.api_key_secret,
                        "key": declaration.api_key_secret_key,
                    }
                },
            }
        ],
        "volumeMount": {
            "name": WEIGHTS_VOLUME,
            "mountPath": declaration.weights_mount,
            "readOnly": True,
        },
        "volume": {
            "name": WEIGHTS_VOLUME,
            "persistentVolumeClaim": {"claimName": declaration.weights_claim, "readOnly": True},
        },
        # The pod's final typed answer reaches the controller as the container's termination
        # message (the file, never "FallbackToLogsOnError": the log is not the answer's source).
        "terminationMessagePath": TERMINATION_MESSAGE_PATH,
        "terminationMessagePolicy": "File",
        # The only readiness signal: the kubelet's httpGet of the pod's own /health/ready.
        "readinessProbe": {
            "httpGet": {"path": READINESS_PATH, "port": declaration.front_port},
            "periodSeconds": READINESS_PERIOD_S,
            "timeoutSeconds": 3,
            "failureThreshold": 1,
        },
    }


def pod_exposure(pod: Mapping[str, object], declaration: ServingPodDeclaration) -> list[str]:
    """Findings on the admitted pod (server dry run): host networking or ports, the weights claim
    not the declared one or not read-only, the key not from the declared Secret, a declared
    PriorityClass not the pod's."""
    spec = pod.get("spec") if isinstance(pod.get("spec"), Mapping) else {}
    assert isinstance(spec, Mapping)
    findings = [key for key in ("hostNetwork", "hostPID", "hostIPC") if spec.get(key)]
    # Declared, the class is exactly the declared one (an undeclared class is left to the
    # cluster: its global default, if it has one, is the API server's choice).
    if declaration.priority_class is not None and (
        spec.get("priorityClassName") != declaration.priority_class
    ):
        findings.append("priority_class")
    containers = [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]
    for container in containers:
        for port in container.get("ports") or []:
            if port.get("hostPort") or port.get("hostIP"):
                findings.append("hostPort")
    claims = [
        v.get("persistentVolumeClaim")
        for v in spec.get("volumes") or []
        if "persistentVolumeClaim" in v
    ]
    if claims != [{"claimName": declaration.weights_claim, "readOnly": True}]:
        findings.append("weights_claim")
    mounts = [
        m
        for c in containers
        for m in c.get("volumeMounts") or []
        if m.get("name") == WEIGHTS_VOLUME
    ]
    if not mounts or not all(m.get("readOnly") is True for m in mounts):
        findings.append("weights_mount_writable")
    keys = [
        e.get("valueFrom", {}).get("secretKeyRef")
        for c in containers
        for e in c.get("env") or []
        if e.get("name") == API_KEY_ENV
    ]
    expected = {"name": declaration.api_key_secret, "key": declaration.api_key_secret_key}
    if [{field: (key or {}).get(field) for field in expected} for key in keys] != [expected]:
        findings.append("api_key_source")
    if any(
        "value" in e for c in containers for e in c.get("env") or [] if e.get("name") == API_KEY_ENV
    ):
        findings.append("api_key_inline")
    serving = [c for c in spec.get("containers") or [] if c.get("ports")]
    if not serving or any(
        (c.get("terminationMessagePath"), c.get("terminationMessagePolicy"))
        != (TERMINATION_MESSAGE_PATH, "File")
        for c in serving
    ):
        findings.append("termination_message")
    return findings + probe_findings(containers, declaration)


def probe_findings(containers: list, declaration: ServingPodDeclaration) -> list[str]:
    """The only readiness signal is the kubelet's httpGet of /health/ready on the front port: no
    liveness or startup probe anywhere, no exec / tcpSocket / grpc readiness, no other host,
    scheme, path, port or header, and exactly one readiness probe in the pod."""
    findings = [
        kind
        for container in containers
        for kind in ("livenessProbe", "startupProbe")
        if container.get(kind) is not None
    ]
    probes = [c.get("readinessProbe") for c in containers if c.get("readinessProbe") is not None]
    if len(probes) != 1 or not isinstance(probes[0], Mapping):
        return [*findings, "readiness_probe"]
    (probe,) = probes
    if any(key in probe for key in ("exec", "tcpSocket", "grpc")):
        findings.append("readiness_probe_handler")
    get = probe.get("httpGet")
    target = {"path": READINESS_PATH, "port": declaration.front_port}
    if (
        not isinstance(get, Mapping)
        or {key: value for key, value in get.items() if key != "scheme"} != target
        or get.get("scheme", "HTTP") != "HTTP"
    ):
        findings.append("readiness_probe_target")
    return findings


# -- the Service ---------------------------------------------------------------------------------


def build_service(
    *, name: str, namespace: str, labels: Mapping[str, str], selector: Mapping[str, str], port: int
) -> dict[str, object]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
        "spec": {
            "type": "ClusterIP",
            "selector": dict(selector),
            "ports": [{"name": "serving", "port": port, "targetPort": port, "protocol": "TCP"}],
        },
    }


def service_exposure(service: Mapping[str, object]) -> list[str]:
    """Findings on a Service (as the API server returns it): anything but an internal ClusterIP."""
    spec = service.get("spec") if isinstance(service.get("spec"), Mapping) else {}
    assert isinstance(spec, Mapping)
    findings = []
    if spec.get("type", "ClusterIP") != "ClusterIP":
        findings.append("type")
    findings += [key for key in _EXPOSING_SPEC_KEYS if spec.get(key)]
    findings += sorted(key for key in spec if key.startswith("loadBalancer") and spec.get(key))
    if any(port.get("nodePort") for port in spec.get("ports") or []):
        findings.append("nodePort")
    return findings


# -- the NetworkPolicies -------------------------------------------------------------------------


def build_network_policies(
    *,
    name: str,
    namespace: str,
    organization_id: str,
    project_id: str,
    selector: Mapping[str, str],
    declaration: ServingPodDeclaration,
) -> list[dict[str, object]]:
    """The stock FTF-0902 isolation (deny all in and out, no DNS) plus one ingress allowance from
    the declared client to the front port."""
    isolation = render_network_policy_manifest(
        NetworkPolicyTemplate(
            schema_version=1,
            template_id=f"{name}-isolation",
            organization_id=organization_id,
            project_id=project_id,
            namespace=namespace,
            pod_selector=dict(selector),
            cni_profile="calico",
            deny_by_default_egress=True,
            deny_by_default_ingress=True,
            block_metadata_endpoint=True,
            ipv6_policy="blocked",
            allowed_internal_endpoints=(),
            allow_dns=False,
        )
    )
    peer = declared_peer(declaration)
    ingress: dict[str, object] = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": f"{name}-ingress",
            "namespace": namespace,
            "labels": dict(_dict(_dict(isolation.get("metadata")).get("labels"))),
        },
        "spec": {
            "podSelector": {"matchLabels": dict(selector)},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [peer],
                    "ports": [{"protocol": "TCP", "port": declaration.front_port}],
                }
            ],
        },
    }
    return [isolation, ingress]


def declared_peer(declaration: ServingPodDeclaration) -> dict[str, object]:
    """The one ingress peer: the declared client's namespace and / or pod labels."""
    peer: dict[str, object] = {}
    if declaration.client.namespace_labels:
        peer["namespaceSelector"] = {"matchLabels": dict(declaration.client.namespace_labels)}
    if declaration.client.pod_labels:
        peer["podSelector"] = {"matchLabels": dict(declaration.client.pod_labels)}
    return peer


def ingress_exposure(policy: Mapping[str, object], declaration: ServingPodDeclaration) -> list[str]:
    """Findings on the ingress allowance as admitted: any peer other than exactly the declared
    client (an ipBlock, an empty or widened selector, a second peer), any other port or type."""
    spec = _dict(policy.get("spec"))
    findings = []
    if spec.get("policyTypes") != ["Ingress"]:
        findings.append("policyTypes")
    rules = spec.get("ingress") or []
    if not isinstance(rules, list) or len(rules) != 1:
        return [*findings, "ingress_rules"]
    rule = _dict(rules[0])
    if rule.get("from") != [declared_peer(declaration)]:
        findings.append("ingress_from")
    if rule.get("ports") != [{"protocol": "TCP", "port": declaration.front_port}]:
        findings.append("ingress_ports")
    return findings


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}
