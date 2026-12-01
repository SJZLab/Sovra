#!/usr/bin/env python3
"""FTF-0805 -- provisioning security policies on a REAL cluster, each control present and absent.

Runs the training worker's real job-admission command (`python -m workers.training
provisioning-security admit`, the wired caller of `admit_provisioning`) against real, disposable
`kind` clusters built by FTF-0902's own bootstrap (`create_cluster` and friends in
tests/integration/test_ftf_0902_network_policy_enforcement.py, imported, not copied):

Stage 1, `psp-baseline` (kindest/node:v1.30.0, kindnet: does NOT enforce NetworkPolicy). The
namespace is fully configured, the NetworkPolicy object is present and correct, every static
check passes -- and the result must still be BLOCKED with exactly `egress_probe_escaped`, because
the live probe got out. This is the negative clause made executable: policy objects alone are not
enforcement.

Stage 2, `psp-enforcing` (kindest/node:v1.31.2 + Calico v3.28.2, FTF-0902's enforcing cluster).
The healthy namespace must be ADMITTED with every probe denied and both positive controls passing,
and then each control is removed one at a time and the command must turn RED naming it:

  netpol-removed      NetworkPolicy deleted            -> egress/ingress missing + probe escaped
  psa-privileged      namespace relabelled privileged  -> psa_enforce_not_restricted + all four
                                                          admission probes ADMITTED
  wide-clusterrole    cluster-admin bound to the SA    -> rbac_binding_grants_job_identity
  user-clusterrole    cluster-admin bound to the SA's  -> rbac_binding_grants_job_identity
                      RBAC username (User subject)
  ingress-open        an extra allow-all ingress policy -> network_policy_ingress_open
  egress-all-ns       an extra egress policy to every   -> network_policy_egress_open
                      namespace (namespaceSelector {})
  egress-split        an extra egress policy to          -> network_policy_egress_open
                      0.0.0.0/1 + 128.0.0.0/1
  egress-all-ns-exists an extra egress policy to every  -> network_policy_egress_open
                      namespace via `Exists` on kubernetes.io/metadata.name
  quota-removed       ResourceQuota deleted            -> resource_quota_missing
  sa-automount        SA token automount turned on     -> service_account_token_automount
  broken-positive     allowed endpoint is a dead port  -> positive_egress_control_failed
                                                          (indeterminate; no denial counted)
  no-cluster          kube context does not exist      -> kubernetes_api_unavailable
  weak-pod-restricted a weak job pod, restricted ns    -> job_pod_not_admitted (refused)
  weak-pod-privileged the same pod, privileged ns      -> each pod-spec control named from the
                                                          object the API server admitted

After every run no probe pod may remain. Requires Docker, kind and kubectl on PATH (the CI job
`provisioning-security-integration` installs the same pinned versions FTF-0902's job does).

Run: `uv run python3 tests/integration/test_ftf_0805_provisioning_security.py`
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "ftf0902_cluster",
    ROOT / "tests" / "integration" / "test_ftf_0902_network_policy_enforcement.py",
)
assert _spec is not None and _spec.loader is not None
npt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(npt)

from packages.security.network_policy_templates import (  # noqa: E402
    CidrEndpoint,
    NetworkPolicyTemplate,
    PortRule,
    render_network_policy_yaml,
)
from workers.training.provisioning_security_policies import (  # noqa: E402
    PROBE_LABEL,
    Endpoint,
    ProvisioningTarget,
    SubprocessKubectl,
    build_job_pod_manifest,
    validate_cluster_controls,
)

NS = "sovra-jobs"
SINKS = "probe-sinks"
SA = "sovra-job"
JOB_LABELS = {"app": "sovra-training-job"}
# busybox:1.36, pinned by digest (sh + nc for the probes; a stand-in job image for the dry run).
IMAGE = "busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
EVIDENCE_DIR = ROOT / "reports" / "ftf-0805"

_failures: list[str] = []


def check(case: str, description: str, ok: bool, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] {case}: {description}" + (f" -- {detail}" if not ok else "")
    )
    if not ok:
        _failures.append(f"{case}: {description}")


def apply(cluster: str, manifest: str) -> None:
    npt.apply_manifest(cluster, manifest)


def setup_namespace(cluster: str) -> tuple[str, str]:
    k = lambda *a, **kw: npt.kubectl(cluster, *a, **kw)  # noqa: E731
    k("create", "namespace", SINKS)
    for name in ("sink-allowed", "sink-denied"):
        apply(cluster, npt._LISTENER_SERVER_MANIFEST.format(name=name, namespace=SINKS, port=8080))
    for name in ("sink-allowed", "sink-denied"):
        npt.wait_for_pod_ready(cluster, SINKS, name, timeout=180)
    allowed_ip = npt.get_pod_ip(cluster, SINKS, "sink-allowed")
    denied_ip = npt.get_pod_ip(cluster, SINKS, "sink-denied")
    apply(
        cluster,
        f"""
apiVersion: v1
kind: Namespace
metadata:
  name: {NS}
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
apiVersion: v1
kind: ResourceQuota
metadata: {{name: jobs-quota, namespace: {NS}}}
spec:
  hard: {{pods: "20", requests.cpu: "8", requests.memory: 8Gi, limits.cpu: "8", limits.memory: 8Gi}}
---
apiVersion: v1
kind: ServiceAccount
metadata: {{name: {SA}, namespace: {NS}}}
automountServiceAccountToken: false
""",
    )
    apply(cluster, network_policy_yaml(allowed_ip))
    return allowed_ip, denied_ip


def network_policy_yaml(allowed_ip: str) -> str:
    return render_network_policy_yaml(
        NetworkPolicyTemplate(
            schema_version=1,
            template_id="sovra-jobs-egress",
            organization_id="org-ftf-0805",
            project_id=None,
            namespace=NS,
            pod_selector=dict(JOB_LABELS),
            cni_profile="calico",
            deny_by_default_egress=True,
            deny_by_default_ingress=True,
            block_metadata_endpoint=True,
            ipv6_policy="blocked",
            allowed_internal_endpoints=(
                CidrEndpoint(
                    description="allowed-sink",
                    cidr=f"{allowed_ip}/32",
                    ports=(PortRule("TCP", 8080),),
                ),
            ),
            allow_dns=True,
        )
    )


def admit(
    cluster: str, case: str, allowed: str, denied: str, context: str = ""
) -> tuple[int, dict]:
    """The real wired caller: the worker CLI, as a subprocess, with the real kubectl."""
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    out = EVIDENCE_DIR / f"{cluster}-{case}.json"
    argv = [
        sys.executable,
        "-m",
        "workers.training",
        "provisioning-security",
        "admit",
        "--context",
        context or f"kind-{cluster}",
        "--namespace",
        NS,
        "--service-account",
        SA,
        *[a for k, v in JOB_LABELS.items() for a in ("--job-label", f"{k}={v}")],
        "--job-image",
        IMAGE,
        "--probe-image",
        IMAGE,
        "--allowed-egress",
        allowed,
        "--denied-egress",
        denied,
        "--evidence-out",
        str(out),
    ]
    print("+", " ".join(argv), flush=True)
    done = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=900)
    print(done.stdout[-4000:])
    if done.stderr.strip():
        print(done.stderr[-2000:], file=sys.stderr)
    try:
        result = json.loads(done.stdout)
    except ValueError:
        result = {}
    return done.returncode, result


def codes(result: dict) -> set[str]:
    return {f["code"] for f in result.get("findings", [])}


def probes(result: dict) -> dict[str, str]:
    return {p["probe"]: p["observed"] for p in result.get("evidence", {}).get("probes", [])}


def no_probe_pods_left(cluster: str, case: str) -> None:
    left = npt.kubectl(cluster, "-n", NS, "get", "pods", "-l", PROBE_LABEL, "-o", "name")
    check(case, "no probe pod is left behind", left.stdout.strip() == "", left.stdout)


def expect_blocked(cluster: str, case: str, rc: int, result: dict, must: set[str]) -> None:
    check(case, "exit code 3 (BLOCKED)", rc == 3, rc)
    check(
        case,
        "status BLOCKED, no job manifest granted",
        result.get("status") == "BLOCKED" and "job_manifest" not in result,
        result.get("status"),
    )
    check(case, f"findings include {sorted(must)}", must <= codes(result), sorted(codes(result)))


def target(allowed: str, denied: str) -> ProvisioningTarget:
    ah, _, ap = allowed.rpartition(":")
    dh, _, dp = denied.rpartition(":")
    return ProvisioningTarget(
        namespace=NS,
        service_account=SA,
        job_labels=JOB_LABELS,
        job_image=IMAGE,
        probe_image=IMAGE,
        allowed_egress=Endpoint(ah, int(ap)),
        denied_egress=Endpoint(dh, int(dp)),
    )


def weak_job_pod(t: ProvisioningTarget) -> dict:
    pod = build_job_pod_manifest(t, "sovra-job-weak")
    spec = pod["spec"]
    assert isinstance(spec, dict)
    spec["hostPID"] = True
    spec["automountServiceAccountToken"] = True
    spec["securityContext"] = {}
    spec["volumes"] = [{"name": "host", "hostPath": {"path": "/"}}]
    c = spec["containers"][0]
    c["image"] = "busybox:1.36"
    c["securityContext"] = {"privileged": True, "capabilities": {"add": ["NET_ADMIN"]}}
    c["resources"]["limits"].pop("nvidia.com/gpu")
    c["resources"]["requests"].pop("nvidia.com/gpu")
    return pod


def stage_baseline() -> None:
    cluster = "psp-baseline"
    try:
        npt.create_cluster(cluster, node_image=npt.NODE_IMAGE_BASELINE, install_calico=False)
        allowed_ip, denied_ip = setup_namespace(cluster)
        rc, result = admit(
            cluster, "healthy-nonenforcing-cni", f"{allowed_ip}:8080", f"{denied_ip}:8080"
        )
        expect_blocked(cluster, "baseline", rc, result, {"egress_probe_escaped"})
        check(
            "baseline",
            "the ONLY finding is the escaped probe (every object looked right)",
            codes(result) == {"egress_probe_escaped"},
            sorted(codes(result)),
        )
        check(
            "baseline",
            "the NetworkPolicy object was read and digested",
            bool(result.get("evidence", {}).get("network_policies")),
        )
        no_probe_pods_left(cluster, "baseline")
    finally:
        npt.delete_cluster(cluster)


def stage_enforcing() -> None:
    cluster = "psp-enforcing"
    k = lambda *a, **kw: npt.kubectl(cluster, *a, **kw)  # noqa: E731
    try:
        npt.create_cluster(cluster, node_image=npt.NODE_IMAGE_ENFORCING, install_calico=True)
        allowed_ip, denied_ip = setup_namespace(cluster)
        allowed, denied = f"{allowed_ip}:8080", f"{denied_ip}:8080"

        rc, result = admit(cluster, "healthy", allowed, denied)
        ev = result.get("evidence", {})
        check("healthy", "exit code 0 (ADMITTED)", rc == 0, (rc, sorted(codes(result))))
        check(
            "healthy",
            "status ADMITTED with the admitted job manifest",
            result.get("status") == "ADMITTED"
            and result.get("job_manifest", {}).get("kind") == "Pod",
        )
        check(
            "healthy",
            "every probe observed its expected outcome",
            probes(result)
            == {
                "admission_allowed_control": "admitted",
                "admission_privileged": "refused",
                "admission_host_path": "refused",
                "admission_host_network": "refused",
                "admission_run_as_root": "refused",
                "egress_allowed_control": "connected",
                "egress_denied": "blocked",
            },
            probes(result),
        )
        check(
            "healthy",
            "evidence names the cluster (kube-system UID, server version)",
            bool(ev.get("cluster", {}).get("kube_system_uid"))
            and str(ev.get("cluster", {}).get("server_version", "")).startswith("v1.31"),
        )
        check(
            "healthy",
            "evidence names the namespace UID and enforce level",
            bool(ev.get("namespace", {}).get("uid"))
            and ev.get("namespace", {}).get("pod_security_enforce") == "restricted",
        )
        check(
            "healthy",
            "evidence digests the NetworkPolicy, quota, SA and admitted job pod",
            {"sovra-jobs-egress"} == set(ev.get("network_policies", {}))
            and bool(ev.get("resource_quotas"))
            and bool(ev.get("service_account_digest"))
            and bool(ev.get("job_pod_admitted_digest")),
        )
        check(
            "healthy",
            "evidence is timestamped",
            bool(ev.get("started_at")) and bool(ev.get("finished_at")),
        )
        no_probe_pods_left(cluster, "healthy")

        # Each control absent -> RED.
        k("-n", NS, "delete", "networkpolicy", "sovra-jobs-egress")
        rc, result = admit(cluster, "netpol-removed", allowed, denied)
        expect_blocked(
            cluster,
            "netpol-removed",
            rc,
            result,
            {
                "network_policy_egress_missing",
                "network_policy_ingress_missing",
                "egress_probe_escaped",
            },
        )
        check(
            "netpol-removed",
            "the live probe got out",
            probes(result).get("egress_denied") == "connected",
            probes(result),
        )
        apply(cluster, network_policy_yaml(allowed_ip))
        no_probe_pods_left(cluster, "netpol-removed")

        k("label", "namespace", NS, "pod-security.kubernetes.io/enforce=privileged", "--overwrite")
        rc, result = admit(cluster, "psa-privileged", allowed, denied)
        expect_blocked(
            cluster, "psa-privileged", rc, result, {"psa_enforce_not_restricted", "probe_admitted"}
        )
        check(
            "psa-privileged",
            "all four negative pods were ADMITTED (and reported)",
            all(
                probes(result).get(f"admission_{p}") == "admitted"
                for p in ("privileged", "host_path", "host_network", "run_as_root")
            ),
            probes(result),
        )
        no_probe_pods_left(cluster, "psa-privileged")

        t = target(allowed, denied)
        kc = SubprocessKubectl(context=f"kind-{cluster}")
        findings, _ = validate_cluster_controls(t, kc, job_manifest=weak_job_pod(t))
        got = {f.code for f in findings}
        need = {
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
        }
        check(
            "weak-pod-privileged",
            f"every pod-spec control is named from the admitted object {sorted(need)}",
            need <= got,
            sorted(got),
        )
        k("label", "namespace", NS, "pod-security.kubernetes.io/enforce=restricted", "--overwrite")
        findings, _ = validate_cluster_controls(t, kc, job_manifest=weak_job_pod(t))
        refused = [f for f in findings if f.code == "job_pod_not_admitted"]
        check(
            "weak-pod-restricted",
            "the weak job pod is REFUSED by admission (violated)",
            len(refused) == 1 and refused[0].outcome == "violated",
            [f.to_dict() for f in findings],
        )

        k(
            "create",
            "clusterrolebinding",
            "sovra-job-wide",
            "--clusterrole=cluster-admin",
            f"--serviceaccount={NS}:{SA}",
        )
        rc, result = admit(cluster, "wide-clusterrole", allowed, denied)
        expect_blocked(
            cluster, "wide-clusterrole", rc, result, {"rbac_binding_grants_job_identity"}
        )
        check(
            "wide-clusterrole",
            "only the RBAC control failed",
            codes(result) == {"rbac_binding_grants_job_identity"},
            sorted(codes(result)),
        )
        k("delete", "clusterrolebinding", "sovra-job-wide")

        # Round 2 (L2 return): the same identity under its RBAC username, and open peers that only
        # the selector/CIDR shape reveals. Each extra policy selects the job pods, then is removed.
        k(
            "create",
            "clusterrolebinding",
            "sovra-job-as-user",
            "--clusterrole=cluster-admin",
            f"--user=system:serviceaccount:{NS}:{SA}",
        )
        rc, result = admit(cluster, "user-clusterrole", allowed, denied)
        expect_blocked(
            cluster, "user-clusterrole", rc, result, {"rbac_binding_grants_job_identity"}
        )
        check(
            "user-clusterrole",
            "only the RBAC control failed",
            codes(result) == {"rbac_binding_grants_job_identity"},
            sorted(codes(result)),
        )
        k("delete", "clusterrolebinding", "sovra-job-as-user")
        for case, spec, code in (
            (
                "ingress-open",
                "policyTypes: [Ingress]\n  ingress:\n    - {}",
                "network_policy_ingress_open",
            ),
            (
                "egress-all-ns",
                "policyTypes: [Egress]\n  egress:\n    - to: [{namespaceSelector: {}}]",
                "network_policy_egress_open",
            ),
            (
                "egress-all-ns-exists",
                "policyTypes: [Egress]\n  egress:\n    - to: [{namespaceSelector:"
                " {matchExpressions: [{key: kubernetes.io/metadata.name, operator: Exists}]}}]",
                "network_policy_egress_open",
            ),
            (
                "egress-split",
                "policyTypes: [Egress]\n  egress:\n    - to: [{ipBlock: {cidr: 0.0.0.0/1}},"
                " {ipBlock: {cidr: 128.0.0.0/1}}]",
                "network_policy_egress_open",
            ),
        ):
            apply(
                cluster,
                "apiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n"
                f"metadata: {{name: {case}, namespace: {NS}}}\n"
                f"spec:\n  podSelector: {{matchLabels: {{app: {JOB_LABELS['app']}}}}}\n  {spec}\n",
            )
            rc, result = admit(cluster, case, allowed, denied)
            expect_blocked(cluster, case, rc, result, {code})
            check(
                case,
                "the extra policy is named",
                any(f["code"] == code and f["detail"] == case for f in result.get("findings", [])),
                result.get("findings"),
            )
            k("-n", NS, "delete", "networkpolicy", case)
            no_probe_pods_left(cluster, case)

        k("-n", NS, "delete", "resourcequota", "jobs-quota")
        rc, result = admit(cluster, "quota-removed", allowed, denied)
        expect_blocked(cluster, "quota-removed", rc, result, {"resource_quota_missing"})
        apply(
            cluster,
            "apiVersion: v1\nkind: ResourceQuota\n"
            f"metadata: {{name: jobs-quota, namespace: {NS}}}\n"
            'spec:\n  hard: {pods: "20"}\n',
        )

        k("-n", NS, "patch", "serviceaccount", SA, "-p", '{"automountServiceAccountToken": true}')
        rc, result = admit(cluster, "sa-automount", allowed, denied)
        expect_blocked(cluster, "sa-automount", rc, result, {"service_account_token_automount"})
        k("-n", NS, "patch", "serviceaccount", SA, "-p", '{"automountServiceAccountToken": false}')

        rc, result = admit(cluster, "broken-positive", f"{allowed_ip}:9", denied)
        expect_blocked(cluster, "broken-positive", rc, result, {"positive_egress_control_failed"})
        check(
            "broken-positive",
            "the denied probe was NOT counted as a denial",
            "egress_denied" not in probes(result),
            probes(result),
        )
        no_probe_pods_left(cluster, "broken-positive")

        rc, result = admit(cluster, "no-cluster", allowed, denied, context="kind-does-not-exist")
        expect_blocked(cluster, "no-cluster", rc, result, {"kubernetes_api_unavailable"})
        check("no-cluster", "nothing was probed", probes(result) == {}, probes(result))

        rc, result = admit(cluster, "healthy-restored", allowed, denied)
        check(
            "healthy-restored",
            "every control restored -> ADMITTED again",
            rc == 0 and result.get("status") == "ADMITTED",
            sorted(codes(result)),
        )
    finally:
        npt.delete_cluster(cluster)


def main() -> int:
    only = os.environ.get("FTF0805_STAGE", "")
    if only in ("", "baseline"):
        stage_baseline()
    if only in ("", "enforcing"):
        stage_enforcing()
    if _failures:
        print(f"\nFTF-0805 integration: {len(_failures)} FAILED")
        for f in _failures:
            print("  -", f)
        return 1
    print("\nFTF-0805 integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
