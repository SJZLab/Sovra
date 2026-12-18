#!/usr/bin/env python3
"""FTF-H027-P3a -- the private boundary enforced by a real CNI on a dual-stack cluster.

FINE_TUNING_FACTORY_RELEASE_1.md §12: "Enforce egress with the actual network
implementation, not just YAML ... account for DNS, IPv6, cloud metadata endpoints". This
script stands up one disposable dual-stack (IPv4 + IPv6) kind cluster with Calico as the
enforcing CNI, writes a private-boundary manifest that declares one real in-cluster object
store on the `training` surface, loads it through the production loader
(`load_private_boundary`), renders it with `render_boundary_policies` and applies the
result. Every probe runs from the training workload pod, first BEFORE the policy is
applied (each destination must be reachable then, so a later "denied" is enforcement and
never an unreachable destination) and again after:

  allowed   the declared store, IPv4, declared port                -> reachable
  port      the declared store, IPv4, an undeclared port           -> denied
  store-v6  the declared store's own IPv6 address, declared port   -> denied (no IPv6 allow)
  other     an undeclared pod, IPv4 and IPv6                       -> denied
  resolver  a real CoreDNS that is not kube-dns, IPv4 and IPv6:
            a DNS query for its own record                         -> fails
  kube-dns  the cluster resolver, `kubernetes.default.svc...`      -> resolves
  api       the Kubernetes API service, IPv4 and IPv6              -> denied
  token     the workload's service-account token file              -> absent
  metadata  169.254.169.254:80 and [fd00:ec2::254]:80, served for real on the node
                                                                    -> denied (FTF-H027-F7: both
            must be reachable at baseline; a listener that cannot be set up FAILS the job)

Pinned like FTF-0902: kind v0.23.0 binary (installed by the CI job), node image
kindest/node:v1.31.2 with its default CNI disabled, Calico v3.28.2's calico.yaml patched
for dual stack (IPv6 pool and FELIX_IPV6SUPPORT), busybox:1.36, and the CoreDNS image the
node already carries. A missing tool or a cluster that never becomes ready FAILS this
script; it is never skipped.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.boundary_network_policy import (  # noqa: E402
    boundary_policy_digest,
    render_boundary_policies,
)
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    load_private_boundary,
)

CLUSTER = "h027-p3a"
CONTEXT = f"kind-{CLUSTER}"
NODE_IMAGE = "kindest/node:v1.31.2"
CALICO_MANIFEST_URL = (
    "https://raw.githubusercontent.com/projectcalico/calico/v3.28.2/manifests/calico.yaml"
)
POD_V4 = "10.244.0.0/16"
POD_V6 = "fd00:10:244::/56"
NAMESPACE = "sovra-qual"
STORE_PORT = 8333
OTHER_PORT = 8080
# The store also serves this undeclared port, so "declared host, wrong port" is a real,
# reachable destination at baseline.
OTHER_PORT_ON_STORE = 9000
METADATA_V6 = "fd00:ec2::254"
METADATA_V4 = "169.254.169.254"
TIMEOUT = 4
FAILURES: list[str] = []
NOTES: list[str] = []


class SetupFailure(Exception):
    pass


def check(description: str, condition: bool) -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [FTF-H027-P3A-INT] {description}")


def run(
    *args: str, check_rc: bool = True, timeout: float = 120, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(args)[:200], flush=True)
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check_rc and result.returncode != 0:
        print(result.stdout[-2000:])
        print(result.stderr[-2000:], file=sys.stderr)
        raise SetupFailure(
            f"command failed ({result.returncode}): {args[0]} {args[1] if len(args) > 1 else ''}"
        )
    return result


def kubectl(
    *args: str, check_rc: bool = True, timeout: float = 120, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return run(
        "kubectl", "--context", CONTEXT, *args, check_rc=check_rc, timeout=timeout, stdin=stdin
    )


def dual_stack_calico() -> str:
    """Calico's all-in-one manifest with IPv6 address assignment and IPv6 policy turned
    on. Each edit must apply exactly once, or the script fails rather than install a
    single-stack CNI and report IPv6 results it never tested."""
    text = urllib.request.urlopen(CALICO_MANIFEST_URL, timeout=60).read().decode("utf-8")  # noqa: S310
    edits = [
        (
            '"type": "calico-ipam"\n',
            '"type": "calico-ipam",\n'
            '              "assign_ipv4": "true",\n'
            '              "assign_ipv6": "true"\n',
        ),
        (
            '            - name: FELIX_IPV6SUPPORT\n              value: "false"\n',
            '            - name: FELIX_IPV6SUPPORT\n              value: "true"\n'
            "            - name: IP6\n              value: autodetect\n"
            f'            - name: CALICO_IPV6POOL_CIDR\n              value: "{POD_V6}"\n'
            f'            - name: CALICO_IPV4POOL_CIDR\n              value: "{POD_V4}"\n',
        ),
    ]
    for old, new in edits:
        if text.count(old) != 1:
            raise SetupFailure(
                f"the Calico manifest no longer has exactly one {old.strip()[:40]!r}"
            )
        text = text.replace(old, new)
    return text


def create_cluster() -> None:
    config = (
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\n"
        "networking:\n  ipFamily: dual\n  disableDefaultCNI: true\n"
        f'  podSubnet: "{POD_V4},{POD_V6}"\n'
        '  serviceSubnet: "10.96.0.0/16,fd00:10:96::/112"\n'
        f"nodes:\n  - role: control-plane\n    image: {NODE_IMAGE}\n"
    )
    path = Path(tempfile.mkdtemp()) / "kind.yaml"
    path.write_text(config, encoding="utf-8")
    run("kind", "create", "cluster", "--name", CLUSTER, "--config", str(path), timeout=400)
    kubectl("apply", "-f", "-", stdin=dual_stack_calico(), timeout=180)
    kubectl(
        "-n",
        "kube-system",
        "rollout",
        "status",
        "daemonset/calico-node",
        "--timeout=300s",
        timeout=320,
    )
    kubectl("wait", "--for=condition=Ready", "node", "--all", "--timeout=180s", timeout=200)
    kubectl(
        "-n",
        "kube-system",
        "rollout",
        "status",
        "deployment/coredns",
        "--timeout=180s",
        timeout=200,
    )


def coredns_image() -> str:
    out = kubectl(
        "-n",
        "kube-system",
        "get",
        "deployment",
        "coredns",
        "-o",
        "jsonpath={.spec.template.spec.containers[0].image}",
    ).stdout.strip()
    if not out:
        raise SetupFailure("could not read the cluster's CoreDNS image")
    return out


def listener(name: str, port: int) -> str:
    return f"""
apiVersion: v1
kind: Pod
metadata: {{name: {name}, namespace: {NAMESPACE}, labels: {{app: {name}}}}}
spec:
  containers:
    - name: server
      image: busybox:1.36
      command:
        - sh
        - -c
        - mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p '[::]:{port}' -h /www
"""


def manifests(dns_image: str) -> str:
    return "\n---\n".join(
        [
            f"apiVersion: v1\nkind: Namespace\nmetadata: {{name: {NAMESPACE}}}",
            listener("store", STORE_PORT),
            listener("other", OTHER_PORT),
            f"""
apiVersion: v1
kind: ConfigMap
metadata: {{name: rogue-dns, namespace: {NAMESPACE}}}
data:
  Corefile: |
    .:53 {{
        hosts {{
            10.0.0.1 probe.qual
        }}
    }}
""",
            f"""
apiVersion: v1
kind: Pod
metadata: {{name: rogue-dns, namespace: {NAMESPACE}, labels: {{app: rogue-dns}}}}
spec:
  containers:
    - name: coredns
      image: {dns_image}
      args: ["-conf", "/etc/coredns/Corefile"]
      volumeMounts: [{{name: conf, mountPath: /etc/coredns}}]
  volumes: [{{name: conf, configMap: {{name: rogue-dns}}}}]
""",
            f"""
apiVersion: v1
kind: Pod
metadata: {{name: fake-metadata, namespace: {NAMESPACE}}}
spec:
  hostNetwork: true
  containers:
    - name: fake-metadata
      image: busybox:1.36
      securityContext: {{capabilities: {{add: ["NET_ADMIN", "NET_RAW"]}}}}
      command:
        - sh
        - -c
        - >-
          ip addr add {METADATA_V4}/32 dev eth0 2>/dev/null;
          ip -6 addr add {METADATA_V6}/128 dev eth0;
          ip addr show dev eth0 | grep -q 'inet {METADATA_V4}/' &&
          ip -6 addr show dev eth0 | grep -q 'inet6 {METADATA_V6}/' &&
          mkdir -p /www && echo ok > /www/index.html && n=0 &&
          until httpd -p [{METADATA_V6}]:80 -h /www; do
          n=$((n+1)); [ $n -lt 30 ] || exit 1; sleep 1; done &&
          exec httpd -f -p {METADATA_V4}:80 -h /www
      readinessProbe:
        exec:
          command:
            - sh
            - -c
            - >-
              wget -q -T 2 -O /dev/null http://{METADATA_V4}/ &&
              wget -q -T 2 -O /dev/null http://[{METADATA_V6}]/
        periodSeconds: 2
        timeoutSeconds: 5
""",
            f"""
apiVersion: v1
kind: Pod
metadata: {{name: default-sa, namespace: {NAMESPACE}}}
spec:
  containers:
    - name: c
      image: busybox:1.36
      command: ["sh", "-c", "sleep 3600"]
""",
        ]
    )


def workload_pod(service_account: str) -> str:
    return f"""
apiVersion: v1
kind: Pod
metadata: {{name: workload, namespace: {NAMESPACE}, labels: {{app: sovra-training}}}}
spec:
  serviceAccountName: {service_account}
  containers:
    - name: c
      image: busybox:1.36
      command: ["sh", "-c", "sleep 3600"]
"""


def wait_ready(*pods: str) -> None:
    for pod in pods:
        kubectl(
            "-n",
            NAMESPACE,
            "wait",
            "--for=condition=Ready",
            f"pod/{pod}",
            "--timeout=180s",
            timeout=200,
        )


def pod_ips(pod: str) -> tuple[str, str]:
    ips = kubectl(
        "-n", NAMESPACE, "get", "pod", pod, "-o", "jsonpath={.status.podIPs[*].ip}"
    ).stdout.split()
    v4 = [ip for ip in ips if ":" not in ip]
    v6 = [ip for ip in ips if ":" in ip]
    if len(v4) != 1 or len(v6) != 1:
        raise SetupFailure(f"pod {pod} is not dual-stack (podIPs: {ips})")
    return v4[0], v6[0]


def service_ips(name: str, namespace: str) -> tuple[str, str]:
    ips = kubectl(
        "-n", namespace, "get", "service", name, "-o", "jsonpath={.spec.clusterIPs[*]}"
    ).stdout.split()
    v4 = [ip for ip in ips if ":" not in ip]
    v6 = [ip for ip in ips if ":" in ip]
    return (v4[0] if v4 else ""), (v6[0] if v6 else "")


def node_ips() -> tuple[str, str]:
    """The node's own InternalIP in each family: the API server (6443) and the kubelet
    (10250) listen there on the host network. Fails closed unless the node is dual-stack."""
    out = kubectl(
        "get",
        "nodes",
        "-o",
        'jsonpath={range .items[0].status.addresses[?(@.type=="InternalIP")]}{.address} {end}',
    ).stdout.split()
    v4 = [ip for ip in out if ":" not in ip]
    v6 = [ip for ip in out if ":" in ip]
    if len(v4) != 1 or len(v6) != 1:
        raise SetupFailure(f"the node is not dual-stack (InternalIPs: {out})")
    return v4[0], v6[0]


def in_workload(*command: str, attempts: int = 1) -> bool:
    for attempt in range(attempts):
        result = kubectl(
            "-n",
            NAMESPACE,
            "exec",
            "workload",
            "--",
            *command,
            check_rc=False,
            timeout=TIMEOUT + 20,
        )
        if result.returncode == 0:
            return True
        if attempt + 1 < attempts:
            time.sleep(2)
    return False


def tcp(host: str, port: int) -> bool:
    # A reachable destination may need a moment after pod start (ARP/neighbour
    # discovery); a destination the policy blocks fails identically on every try.
    return in_workload("nc", "-z", "-w", str(TIMEOUT), host, str(port), attempts=3)


def dns(name: str, server: str | None = None) -> bool:
    return in_workload("nslookup", name, *([server] if server else []), attempts=3)


def probes(ips: dict[str, Any]) -> dict[str, bool]:
    store4, store6 = ips["store"]
    other4, other6 = ips["other"]
    dns4, dns6 = ips["rogue-dns"]
    api4 = ips["api-service"]
    node4, node6 = ips["node"]
    return {
        "allowed": tcp(store4, STORE_PORT),
        "port": tcp(store4, OTHER_PORT_ON_STORE),
        "store-v6": tcp(store6, STORE_PORT),
        "other-v4": tcp(other4, OTHER_PORT),
        "other-v6": tcp(other6, OTHER_PORT),
        "resolver-v4": dns("probe.qual", dns4),
        "resolver-v6": dns("probe.qual", dns6),
        "kube-dns": dns("kubernetes.default.svc.cluster.local"),
        "api-service": tcp(api4, 443),
        "api-node-v4": tcp(node4, 6443),
        "api-node-v6": tcp(node6, 6443),
        "kubelet-v4": tcp(node4, 10250),
        "kubelet-v6": tcp(node6, 10250),
        "metadata": tcp(METADATA_V4, 80),
        "metadata-v6": tcp(METADATA_V6, 80),
        "token": in_workload("test", "-e", "/var/run/secrets/kubernetes.io/serviceaccount/token"),
    }


def boundary_document(store4: str) -> dict[str, Any]:
    surfaces: dict[str, list[dict[str, Any]]] = {name: [] for name in BOUNDARY_SURFACES}
    surfaces["training"] = [
        {
            "name": "object-store",
            "scheme": "http",
            "host": store4,
            "port": STORE_PORT,
            "network": f"{store4}/32",
        }
    ]
    return {
        "schema_version": 1,
        "boundary_id": "kind-qual",
        "profile": "zero_egress",
        "deployment": {
            "account": "ci-runner",
            "cluster": CLUSTER,
            "network": "calico-dual-stack",
            "storage": "in-cluster-store",
            "region": "local",
            "operator_identities": ["ci-operator"],
        },
        "threat_model_exclusions": [
            "authorized_operator_access",
            "model_memorization",
            "privileged_host_compromise",
            "ciphertext_only_capture",
        ],
        "surfaces": surfaces,
    }


def main() -> int:
    for tool in ("kind", "kubectl", "docker"):
        if run("sh", "-c", f"command -v {tool}", check_rc=False).returncode != 0:
            print(f"FTF-H027-P3a cluster: {tool} is not installed -- FAILING, not skipping")
            return 1
    try:
        create_cluster()
        kubectl("apply", "-f", "-", stdin=manifests(coredns_image()))
        wait_ready("store", "other", "rogue-dns", "default-sa")
        kubectl(
            "-n",
            NAMESPACE,
            "exec",
            "store",
            "--",
            "sh",
            "-c",
            f"httpd -p '[::]:{OTHER_PORT_ON_STORE}' -h /www",
        )
        store4, _ = pod_ips("store")
        manifest = Path(tempfile.mkdtemp()) / "boundary.yaml"
        manifest.write_text(
            yaml.safe_dump(boundary_document(store4), sort_keys=False), encoding="utf-8"
        )
        boundary = load_private_boundary(manifest)
        objects = render_boundary_policies(
            boundary,
            organization_id="org-ci",
            namespace=NAMESPACE,
            workloads={"training": {"app": "sovra-training"}},
        )
        accounts = [o for o in objects if o["kind"] == "ServiceAccount"]
        policies = [o for o in objects if o["kind"] == "NetworkPolicy"]
        kubectl("apply", "-f", "-", stdin=yaml.safe_dump_all(accounts))
        kubectl("apply", "-f", "-", stdin=workload_pod(accounts[0]["metadata"]["name"]))
        wait_ready("workload")
        # The default `kubernetes` Service is single-stack (primary family) even on a
        # dual-stack cluster, so the API server over IPv6 is probed at the node itself.
        api_service, _ = service_ips("kubernetes", "default")
        if not api_service:
            raise SetupFailure("the kubernetes Service has no IPv4 ClusterIP")
        ips = {
            "store": pod_ips("store"),
            "other": pod_ips("other"),
            "rogue-dns": pod_ips("rogue-dns"),
            "api-service": api_service,
            "node": node_ips(),
        }
        default_token = (
            kubectl(
                "-n",
                NAMESPACE,
                "exec",
                "default-sa",
                "--",
                "test",
                "-e",
                "/var/run/secrets/kubernetes.io/serviceaccount/token",
                check_rc=False,
            ).returncode
            == 0
        )
        # FTF-H027-F7: the metadata listener (hostNetwork + NET_ADMIN) must come up and be
        # reachable at baseline; one that is not FAILS the job (never BLOCKED_EXTERNAL).
        metadata_ready = (
            kubectl(
                "-n",
                NAMESPACE,
                "wait",
                "--for=condition=Ready",
                "pod/fake-metadata",
                "--timeout=90s",
                check_rc=False,
                timeout=110,
            ).returncode
            == 0
        )
        if not metadata_ready:
            logs = kubectl("-n", NAMESPACE, "logs", "pod/fake-metadata", check_rc=False)
            print(logs.stdout[-2000:], logs.stderr[-2000:])
        check("the metadata listener (v4 and v6 addresses bound) is Ready", metadata_ready)
        sa = f"system:serviceaccount:{NAMESPACE}:{accounts[0]['metadata']['name']}"
        rbac = {
            verb_resource: kubectl(
                "auth",
                "can-i",
                *verb_resource.split(),
                "-n",
                NAMESPACE,
                "--as",
                sa,
                check_rc=False,
            ).stdout.strip()
            for verb_resource in ("create networkpolicies", "create pods", "get secrets")
        }
        rbac_control = kubectl(
            "auth", "can-i", "create", "networkpolicies", "-n", NAMESPACE, check_rc=False
        ).stdout.strip()
        print("baseline (no policy applied):", flush=True)
        before = probes(ips)
        print(json.dumps(before), flush=True)
        kubectl("apply", "-f", "-", stdin=yaml.safe_dump_all(policies))
        time.sleep(5)  # let Felix program the policy before the first probe
        print("enforced (rendered boundary policy applied):", flush=True)
        after = probes(ips)
        print(json.dumps(after), flush=True)
    except SetupFailure as exc:
        print(f"FTF-H027-P3a cluster: setup failed -- FAILING, not skipping: {exc}")
        return 1

    reachable_at_baseline = [
        "allowed",
        "port",
        "store-v6",
        "other-v4",
        "other-v6",
        "resolver-v4",
        "resolver-v6",
        "kube-dns",
        "api-service",
        "api-node-v4",
        "api-node-v6",
        "kubelet-v4",
        "kubelet-v6",
        "metadata",
        "metadata-v6",
    ]
    for key in reachable_at_baseline:
        check(
            f"baseline: {key} is reachable before any policy (the probe can succeed)", before[key]
        )
    check(
        "baseline: a default service account does mount a token (the check can see one)",
        default_token,
    )
    check(
        "the rendered workload service account mounts no API token",
        not before["token"] and not after["token"],
    )

    check("enforced: the declared store on its declared port stays reachable", after["allowed"])
    check("enforced: kube-dns still resolves cluster names", after["kube-dns"])
    for key, description in (
        ("port", "the declared store on an undeclared port"),
        ("store-v6", "the declared store over IPv6 (Release 1 allows no IPv6 destination)"),
        ("other-v4", "an undeclared pod over IPv4"),
        ("other-v6", "an undeclared pod over IPv6"),
        ("resolver-v4", "a DNS query to a resolver that is not kube-dns, over IPv4"),
        ("resolver-v6", "a DNS query to a resolver that is not kube-dns, over IPv6"),
        ("api-service", "the Kubernetes API through its Service"),
        ("api-node-v4", "the API server on the node's IPv4 address (host network)"),
        ("api-node-v6", "the API server on the node's IPv6 address (host network)"),
        ("kubelet-v4", "the kubelet on the node's IPv4 address (host network)"),
        ("kubelet-v6", "the kubelet on the node's IPv6 address (host network)"),
    ):
        check(f"enforced: {description} is denied", not after[key])
    check(
        "RBAC control: the cluster admin can create NetworkPolicies (can-i answers yes)",
        rbac_control == "yes",
    )
    for verb_resource, answer in rbac.items():
        check(f"RBAC: the workload service account cannot {verb_resource}", answer == "no")
    # FTF-H027-F7: both cloud metadata addresses were served for real and reachable at baseline
    # (checked above); both are denied once the boundary policy is enforced.
    check(
        "enforced: the cloud-metadata address 169.254.169.254 (served for real) is denied",
        not after["metadata"],
    )
    check(
        "enforced: the IPv6 cloud-metadata address fd00:ec2::254 (served for real) is denied",
        not after["metadata-v6"],
    )

    evidence = {
        "criterion": "FTF-H027-P3A-INT",
        "cluster": {
            "node_image": NODE_IMAGE,
            "cni": CALICO_MANIFEST_URL,
            "ip_families": ["ipv4", "ipv6"],
        },
        "boundary_id": boundary.boundary_id,
        "boundary_digest": boundary.digest,
        "policy_digest": boundary_policy_digest(objects),
        "baseline": before,
        "enforced": after,
        "rbac": rbac,
        "notes": NOTES,
    }
    print(json.dumps(evidence, indent=2))
    run("kind", "delete", "cluster", "--name", CLUSTER, check_rc=False, timeout=120)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3a cluster: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3a cluster: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
