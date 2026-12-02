#!/usr/bin/env python3
"""FTF-0804-F1 -- cloud workload identity behind FTF-0805's private-only egress (certifier advisory
A2 on FTF-0804; Control-plane ruling 2026-12-02).

workers/training/provisioning_security_policies.py:
  G  GKE: a NetworkPolicy may carry the GKE metadata server's egress ONLY in GKE workload identity
     mode and ONLY in the exact shape: one ipBlock of exactly 169.254.169.252/32 with exactly one
     {TCP, 988}, and (Dataplane V2) 169.254.169.254/32 {TCP, 80} only in a policy that also carries
     the 988 rule. Every near miss (another CIDR, a wider block, `except`, another port, another
     protocol, no ports, two ports, endPort, an extra peer, a string port) and every other mode
     (eks, aks, secret_reference, no storage) stays `network_policy_egress_open`. The admission
     evidence names the rules, the documentation they follow, and that they are NOT verified on a
     real GKE cluster (owed row C2).
  S  The store endpoint classifier is unchanged: a store endpoint at either metadata address is
     still `storage_endpoint_not_private` in GKE mode.
  A  AKS: `workload_identity` + `aks` needs a public Microsoft Entra ID token exchange, so it is
     refused at validate (`validate_cluster_controls`) and at admission (`admit_provisioning`) with
     `workload_identity_unavailable_private_egress`, whose detail names `secret_reference`; the
     BYOC provider's `validate` reports it as admission_blocked. Nothing of an AKS token, webhook
     env or use label is rendered.
  E  EKS: no code change; the evidence states the regional STS interface-endpoint requirement and
     that it is not verified on a real EKS cluster (owed row C1).
  C  The contract (08-interface.yaml finding codes) carries the new code, in the module's order.

The kind half (RED: an AKS workload identity refused at validate; GREEN: GKE allowance admitted,
the same policy blocked in EKS mode) is tests/integration/test_ftf_0804_byoc_kubernetes.py
`run_f1`. Run: `uv run python3 tests/tasks/test_ftf_0804_f1.py`
"""

from __future__ import annotations

import copy
import importlib.util
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import workers.training.byoc_kubernetes_provider as bk  # noqa: E402
import workers.training.provisioning_security_policies as psp  # noqa: E402

CID = "FTF-0804-F1"
CHECKS = [0]
FAILURES: list[str] = []


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


p4 = _load("t0804p4_for_f1", "tests/tasks/test_ftf_0804_p4.py")
t5 = p4.t5

SERVER = {
    "to": [{"ipBlock": {"cidr": "169.254.169.252/32"}}],
    "ports": [{"protocol": "TCP", "port": 988}],
}
DATAPLANE = {
    "to": [{"ipBlock": {"cidr": "169.254.169.254/32"}}],
    "ports": [{"protocol": "TCP", "port": 80}],
}


def cluster(*rules: dict, cloud: str | None = "gke", extra_policy: list | None = None) -> Any:
    """FTF-0805's healthy scripted cluster, its job egress policy carrying `rules` too, and the
    ServiceAccount bound for `cloud` (None: no binding)."""
    c = p4.StorageCluster()
    c.netpols[0]["spec"]["egress"] = [*c.netpols[0]["spec"]["egress"], *copy.deepcopy(rules)]
    if extra_policy is not None:
        c.netpols.append(
            {
                "metadata": {"name": "metadata-egress"},
                "spec": {
                    "podSelector": {"matchLabels": dict(t5.LABELS)},
                    "policyTypes": ["Egress"],
                    "egress": copy.deepcopy(extra_policy),
                },
            }
        )
    binding = {"gke": p4.GSA, "eks": p4.ARN, "aks": p4.AZ}
    if cloud is not None:
        p4.annotate(c, **{psp.CLOUD_IDENTITIES[cloud].annotation: binding[cloud]})
    return c


def gke() -> Any:
    return p4.target(p4.wi("gke", p4.GSA))


def findings(c: Any, t: Any) -> tuple[set[str], dict]:
    found, evidence = psp.validate_cluster_controls(t, c, clock=t5.Clock())
    return {f.code for f in found}, dict(evidence)


def is_open(c: Any, t: Any) -> bool:
    return "network_policy_egress_open" in findings(c, t)[0]


# --- G: the GKE metadata allowance -------------------------------------------------------------


def section_g() -> None:
    codes, evidence = findings(cluster(SERVER), gke())
    check("G1", f"gke mode, the metadata server's exact rule: admitted ({codes})", codes == set())
    meta = evidence.get("cloud_metadata_egress") or {}
    check(
        "G2",
        "the evidence names the rule, the documentation it follows, and that it is NOT verified on "
        "a real GKE cluster (owed row C2)",
        meta.get("cloud") == "gke"
        and meta.get("rules") == [["jobs-egress", "169.254.169.252/32", "TCP", 988]]
        and meta.get("verified_on_real_cluster") is False
        and meta.get("owed") == "C2"
        and str(meta.get("source", "")).startswith("https://cloud.google.com/kubernetes-engine/"),
    )
    codes, evidence = findings(cluster(SERVER, DATAPLANE), gke())
    check(
        "G3",
        "Dataplane V2: the 80 rule beside the 988 rule in the same policy is admitted",
        codes == set() and len(evidence["cloud_metadata_egress"]["rules"]) == 2,
    )
    check("G4", "the Dataplane V2 rule alone is open", is_open(cluster(DATAPLANE), gke()))
    check(
        "G5",
        "the Dataplane V2 rule in one policy and the 988 rule in another: still open",
        is_open(cluster(DATAPLANE, extra_policy=[SERVER]), gke()),
    )
    check(
        "G5b",
        "the same split with the 988 rule's policy listed first: still open (each policy alone)",
        is_open(cluster(SERVER, extra_policy=[DATAPLANE]), gke()),
    )
    codes, _ = findings(cluster(extra_policy=[SERVER, DATAPLANE]), gke())
    check(
        "G6",
        f"both rules in their own (second) policy: admitted ({codes})",
        codes == set(),
    )

    def near(**change: Any) -> dict:
        rule = copy.deepcopy(SERVER)
        for key, value in change.items():
            if value is None:
                rule.pop(key, None)
            else:
                rule[key] = value
        return rule

    misses = {
        "a /31 around the metadata server": near(to=[{"ipBlock": {"cidr": "169.254.169.252/31"}}]),
        "the link-local /16": near(to=[{"ipBlock": {"cidr": "169.254.0.0/16"}}]),
        "another link-local /32": near(to=[{"ipBlock": {"cidr": "169.254.169.253/32"}}]),
        "the metadata address on port 988": near(to=[{"ipBlock": {"cidr": "169.254.169.254/32"}}]),
        "an ipBlock with except": near(
            to=[{"ipBlock": {"cidr": "169.254.169.252/32", "except": ["169.254.169.252/32"]}}]
        ),
        "port 989": near(ports=[{"protocol": "TCP", "port": 989}]),
        "UDP 988": near(ports=[{"protocol": "UDP", "port": 988}]),
        "the port as a string": near(ports=[{"protocol": "TCP", "port": "988"}]),
        "a port without a protocol": near(ports=[{"port": 988}]),
        "an endPort range": near(ports=[{"protocol": "TCP", "port": 988, "endPort": 990}]),
        "two ports": near(
            ports=[{"protocol": "TCP", "port": 988}, {"protocol": "TCP", "port": 80}]
        ),
        "no ports (every port)": near(ports=None),
        "an empty ports list": near(ports=[]),
        "a float port": near(ports=[{"protocol": "TCP", "port": 988.0}]),
        "an extra rule key": {**SERVER, "extra": True},
        "a second peer": near(
            to=[{"ipBlock": {"cidr": "169.254.169.252/32"}}, {"ipBlock": {"cidr": "8.8.8.8/32"}}]
        ),
        "a namespaceSelector beside the ipBlock": near(
            to=[{"ipBlock": {"cidr": "169.254.169.252/32"}, "namespaceSelector": {}}]
        ),
        "the Dataplane V2 address on port 988 beside the server rule": near(
            to=[{"ipBlock": {"cidr": "169.254.169.254/32"}}]
        ),
    }
    for index, (label, rule) in enumerate(misses.items(), start=1):
        check(
            f"G7.{index}",
            f"gke mode, {label}: network_policy_egress_open",
            is_open(cluster(rule), gke()),
        )
    check(
        "G8",
        "the Dataplane V2 rule on port 81 beside the server rule: open",
        is_open(cluster(SERVER, {**DATAPLANE, "ports": [{"protocol": "TCP", "port": 81}]}), gke()),
    )
    for label, t, cloud in (
        ("eks workload identity", p4.target(p4.wi("eks", p4.ARN)), "eks"),
        ("aks workload identity", p4.target(p4.wi("aks", p4.AZ)), "aks"),
        ("secret_reference", p4.target(p4.storage()), None),
        ("no storage declared", p4.target(None), None),
    ):
        check(
            f"G9 {label}",
            f"{label}: the exact GKE metadata rule is network_policy_egress_open",
            is_open(cluster(SERVER, cloud=cloud), t),
        )
    _, evidence = findings(cluster(SERVER, cloud="eks"), p4.target(p4.wi("eks", p4.ARN)))
    check(
        "G10", "no allowance is recorded outside gke mode", "cloud_metadata_egress" not in evidence
    )
    result = psp.admit_provisioning(gke(), cluster(SERVER), clock=t5.Clock())
    check(
        "G11",
        f"admission (dry run, probes) admits the gke allowance ({type(result).__name__})",
        isinstance(result, psp.ProvisioningAdmitted)
        and dict(cast(dict, result.evidence["cloud_metadata_egress"])).get(
            "verified_on_real_cluster"
        )
        is False,
    )


# --- S: the store endpoint classifier is unchanged -----------------------------------------------


def section_s() -> None:
    for host, port in (("169.254.169.252", 988), ("169.254.169.254", 80)):
        endpoint = psp.Endpoint(host, port)
        store = p4.wi("gke", p4.GSA, endpoint=endpoint)
        t = p4.target(store, allowed_egress=endpoint)
        codes, _ = findings(cluster(SERVER, DATAPLANE), t)
        check(
            f"S1 {host}",
            f"gke mode, a store endpoint at {host}: storage_endpoint_not_private ({codes})",
            "storage_endpoint_not_private" in codes,
        )


# --- A: AKS is refused, naming the supported mode -----------------------------------------------


def section_a() -> None:
    aks = p4.target(p4.wi("aks", p4.AZ))
    found, _ = psp.validate_cluster_controls(aks, cluster(cloud="aks"), clock=t5.Clock())
    refusal = [f for f in found if f.code == "workload_identity_unavailable_private_egress"]
    check(
        "A1",
        "validate: aks workload identity is refused with the typed code, naming secret_reference",
        len(refusal) == 1
        and refusal[0].control == "object_storage"
        and refusal[0].outcome == "violated"
        and "secret_reference" in refusal[0].detail,
    )
    result = psp.admit_provisioning(aks, cluster(cloud="aks"), clock=t5.Clock())
    check(
        "A2",
        "admission: BLOCKED with the same code",
        isinstance(result, psp.ProvisioningBlocked)
        and "workload_identity_unavailable_private_egress" in {f.code for f in result.findings},
    )
    codes, _ = findings(cluster(cloud=None), p4.target(p4.storage()))
    check("A3", f"secret_reference on the same cluster: no finding ({codes})", codes == set())
    for cloud in ("eks", "gke"):
        codes, _ = findings(
            cluster(cloud=cloud), p4.target(p4.wi(cloud, {"eks": p4.ARN, "gke": p4.GSA}[cloud]))
        )
        check(
            f"A4 {cloud}",
            f"{cloud} workload identity is not refused by this rule",
            "workload_identity_unavailable_private_egress" not in codes,
        )
    env, volumes, mounts, labels = psp.storage_pod_parts(p4.wi("aks", p4.AZ))
    check(
        "A5",
        "nothing of an AKS token, webhook env or use label is rendered",
        [e["name"] for e in env] == list(psp.STORAGE_ENV)
        and (volumes, mounts, labels) == ([], [], {})
        and psp.CLOUD_IDENTITIES["aks"].webhook_env == frozenset(),
    )
    check(
        "A6",
        "the closed set of clouds that need a public token exchange is exactly aks",
        psp.PUBLIC_TOKEN_EXCHANGE == frozenset({"aks"}),
    )
    t4 = _load("t0804_for_f1", "tests/tasks/test_ftf_0804.py")
    k = t4.FakeK8s()
    decl = bk.StorageDeclaration(
        endpoint=psp.Endpoint("10.0.0.5", 8080),
        mode="workload_identity",
        cloud="aks",
        binding=p4.AZ,
    )
    real = t4.provider(k, adm=t4.policy(storage=decl))

    def controls(target: Any, kubectl: Any, **_: Any) -> Any:
        return psp.validate_cluster_controls(target, cluster(cloud="aks"), clock=t5.Clock())

    real._controls = controls
    validated = real.validate_now()
    check(
        "A7",
        "the BYOC provider's validate: admission_blocked naming the refusal "
        f"({getattr(validated, 'code', None)})",
        getattr(validated, "status", None) == "BLOCKED"
        and getattr(validated, "code", None) == "admission_blocked"
        and any(
            f.get("code") == "workload_identity_unavailable_private_egress"
            for f in getattr(validated, "findings", ())
        ),
    )


# --- E: EKS and GKE requirements in the evidence -------------------------------------------------


def section_e() -> None:
    for cloud, binding, owed in (("eks", p4.ARN, "C1"), ("gke", p4.GSA, "C2")):
        _, evidence = findings(cluster(cloud=cloud), p4.target(p4.wi(cloud, binding)))
        need = evidence.get("workload_identity_network") or {}
        check(
            f"E1 {cloud}",
            f"{cloud}: the evidence states the network requirement, NOT verified (owed {owed})",
            need.get("cloud") == cloud
            and need.get("verified_on_real_cluster") is False
            and need.get("owed") == owed
            and bool(need.get("requirement")),
        )
    _, evidence = findings(cluster(cloud="eks"), p4.target(p4.wi("eks", p4.ARN)))
    check(
        "E2",
        "eks: the requirement is a regional STS interface endpoint with a private address",
        "STS" in evidence["workload_identity_network"]["requirement"]
        and "interface endpoint" in evidence["workload_identity_network"]["requirement"],
    )
    t4 = _load("t0804_for_f1e", "tests/tasks/test_ftf_0804.py")
    for cloud, binding, rules, owed in (
        ("eks", p4.ARN, (), "C1"),
        ("gke", p4.GSA, (SERVER,), "C2"),
    ):
        decl = bk.StorageDeclaration(
            endpoint=psp.Endpoint("10.0.0.5", 8080),
            mode="workload_identity",
            cloud=cloud,
            binding=binding,
        )
        provider = t4.provider(t4.FakeK8s(), adm=t4.policy(storage=decl))

        def controls(
            target: Any, kubectl: Any, cloud: str = cloud, rules: tuple = rules, **_: Any
        ) -> Any:
            return psp.validate_cluster_controls(
                target, cluster(*rules, cloud=cloud), clock=t5.Clock()
            )

        provider._controls = controls
        out = provider.validate_now()
        shown = getattr(out, "admission_controls", {}) or {}
        need = shown.get("workload_identity_network") or {}
        check(
            f"E4 {cloud}",
            f"byoc-kubernetes validate (AVAILABLE) shows the {cloud} requirement, not verified "
            f"(owed {owed}) ({getattr(out, 'status', None)})",
            getattr(out, "status", None) == "AVAILABLE"
            and need.get("owed") == owed
            and need.get("verified_on_real_cluster") is False
            and (("cloud_metadata_egress" in shown) == (cloud == "gke")),
        )
    _, evidence = findings(cluster(cloud=None), p4.target(p4.storage()))
    check(
        "E3",
        "secret_reference: no workload identity requirement",
        "workload_identity_network" not in evidence,
    )


# --- C: the contract ----------------------------------------------------------------------------


def section_c() -> None:
    doc = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml").read_text()
    )
    codes = tuple(doc["x-provisioning-security"]["finding_codes"])
    check(
        "C1",
        "08-interface carries the new code, in the module's order",
        codes == psp.FINDING_CODES and "workload_identity_unavailable_private_egress" in codes,
    )


def main() -> None:
    section_g()
    section_s()
    section_a()
    section_e()
    section_c()
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
