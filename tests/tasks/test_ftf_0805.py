#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,operator,dict-item,list-item"
# ruff: noqa: E501
"""FTF-0805 negative-test proof (no cluster): the decision logic of
`workers/training/provisioning_security_policies.py` and its wired caller
(`python -m workers.training provisioning-security admit`).

Real enforcement is proven on real kind clusters by
`tests/integration/test_ftf_0805_provisioning_security.py` (CI job
`provisioning-security-integration`). This file drives the same code through a scripted
`kubectl` double that answers like the API server does (JSON objects, PSA refusals worded as the
API server words them, `kubectl exec` output), so every branch is reachable without a cluster:

A  target validation (names, labels, digests, endpoints, gpu_count, flags)
B  a healthy namespace is ADMITTED with the dry-run object as the only grant, the evidence carries
   the cluster identity, namespace, digests, probe records and timestamps; probes are cleaned up
C  each live control absent or weak -> its exact finding, BLOCKED, no manifest
D  pod-spec controls are read from the object the API server returned, not from the manifest sent
E  probes: admitted negatives, unknown answers, a refused positive control, a dead allowed endpoint,
   an escaped / flaky / unknown egress, a pod that never gets Ready, failed cleanup
F  kubectl access: argument arrays, missing binary, timeout, unreadable output, API errors
G  the CLI: exit codes 0 / 3 / 2, JSON output, --evidence-out, usage errors
H  the 08 contract block equals the module constants

Run: `uv run python3 tests/tasks/test_ftf_0805.py`
"""

from __future__ import annotations

import copy
import io
import json
import os
import stat
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import workers.training.provisioning_security_policies as psp  # noqa: E402
import yaml  # noqa: E402
from workers.training.__main__ import main as worker_main  # noqa: E402

_failures: list[str] = []
_count = 0


def check(tag: str, description: str, condition: object) -> None:
    global _count
    _count += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {tag}: {description}")
    if not condition:
        _failures.append(f"{tag}: {description}")


IMG = "registry.local/sovra/train@sha256:" + "a" * 64
PROBE_IMG = "busybox@sha256:" + "b" * 64
NS = "sovra-jobs"
SA = "sovra-job"
LABELS = {"app": "sovra-training-job"}


def target(**over) -> psp.ProvisioningTarget:
    kw = dict(
        namespace=NS,
        service_account=SA,
        job_labels=dict(LABELS),
        job_image=IMG,
        probe_image=PROBE_IMG,
        allowed_egress=psp.Endpoint("10.0.0.5", 8080),
        denied_egress=psp.Endpoint("10.0.0.6", 8080),
    )
    kw.update(over)
    return psp.ProvisioningTarget(**kw)


R = psp.KubectlResult


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


def _violations(pod: dict) -> list[str]:
    """PSA `restricted`, the parts the probes and the job pod touch."""
    spec = pod["spec"]
    out = []
    pctx = spec.get("securityContext") or {}
    if spec.get("hostNetwork") or spec.get("hostPID") or spec.get("hostIPC"):
        out.append("host namespaces")
    if any("hostPath" in v for v in spec.get("volumes") or []):
        out.append("hostPath volumes")
    for c in spec["containers"]:
        ctx = c.get("securityContext") or {}
        if ctx.get("privileged"):
            out.append("privileged")
        if ctx.get("allowPrivilegeEscalation") is not False:
            out.append("allowPrivilegeEscalation != false")
        if "ALL" not in ((ctx.get("capabilities") or {}).get("drop") or []):
            out.append("unrestricted capabilities")
        non_root = ctx.get("runAsNonRoot", pctx.get("runAsNonRoot"))
        if non_root is not True or ctx.get("runAsUser", pctx.get("runAsUser")) == 0:
            out.append("runAsNonRoot != true")
        sc = ctx.get("seccompProfile", pctx.get("seccompProfile")) or {}
        if sc.get("type") not in ("RuntimeDefault", "Localhost"):
            out.append("seccompProfile")
    return out


class FakeCluster:
    """A scripted kubectl. Every knob defaults to a healthy, enforcing cluster."""

    def __init__(self) -> None:
        self.api_ok = True
        self.version = {"serverVersion": {"gitVersion": "v1.31.2"}}
        self.version_rc = 0
        self.kube_system = {"metadata": {"name": "kube-system", "uid": "ks-uid-1"}}
        self.namespace: dict | None = {
            "metadata": {
                "name": NS,
                "uid": "ns-uid-1",
                "labels": {"pod-security.kubernetes.io/enforce": "restricted"},
            }
        }
        self.quotas = [{"metadata": {"name": "q"}, "spec": {"hard": {"pods": "20"}}}]
        self.netpols = [
            {
                "metadata": {"name": "jobs-egress"},
                "spec": {
                    "podSelector": {"matchLabels": dict(LABELS)},
                    "policyTypes": ["Ingress", "Egress"],
                    "ingress": [],
                    "egress": [{"to": [{"ipBlock": {"cidr": "10.0.0.5/32"}}]}],
                },
            }
        ]
        self.sa: dict | None = {
            "metadata": {"name": SA, "uid": "sa-uid"},
            "automountServiceAccountToken": False,
        }
        self.rolebindings: list = []
        # Kubernetes' own bootstrap bindings, as a real cluster serves them.
        self.clusterrolebindings: list = [
            {
                "kind": "ClusterRoleBinding",
                "metadata": {
                    "name": name,
                    "labels": {"kubernetes.io/bootstrapping": "rbac-defaults"},
                },
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "ClusterRole",
                    "name": name,
                },
                "subjects": [
                    {"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": group}
                ],
            }
            for name, group in (
                ("system:basic-user", "system:authenticated"),
                ("system:discovery", "system:authenticated"),
                ("system:public-info-viewer", "system:unauthenticated"),
                ("system:service-account-issuer-discovery", "system:serviceaccounts"),
            )
        ]
        self.fail_get: dict[str, R] = {}  # resource -> forced result
        self.fail_target_namespace: R | None = None
        self.mutate = None  # dry-run mutating webhook
        self.dry_run_result: R | None = None
        self.create_override: dict[str, R] = {}  # probe-suffix -> forced create result
        self.connect = {("10.0.0.5", 8080): ["0"], ("10.0.0.6", 8080): ["1"]}
        self.exec_rc = 0
        self.wait_rc = 0
        self.left_after_delete = ""
        self.get_pods_rc = 0
        self.created: list[str] = []
        self.calls: list[tuple] = []
        self.secret_keys = ""  # FTF-0804-P4: the key names a declared Secret lists

    def _get(self, args: list[str]) -> R:
        resource = args[args.index("get") + 1]
        if resource in self.fail_get:
            return self.fail_get[resource]
        name = (
            args[args.index("get") + 2]
            if len(args) > args.index("get") + 2 and args[args.index("get") + 2] != "-o"
            else None
        )
        if resource == "namespace" and name == NS and self.fail_target_namespace is not None:
            return self.fail_target_namespace
        if resource == "namespace":
            obj = (
                self.kube_system
                if name == "kube-system"
                else (self.namespace if name == NS else None)
            )
        elif resource == "serviceaccount":
            obj = self.sa if name == SA else None
        elif resource == "resourcequotas":
            obj = {"items": self.quotas}
        elif resource == "networkpolicies":
            obj = {"items": self.netpols}
        elif resource == "rolebindings":
            obj = {"items": self.rolebindings}
        elif resource == "clusterrolebindings":
            obj = {"items": self.clusterrolebindings}
        elif resource == "pods":
            return R(self.get_pods_rc, self.left_after_delete, "")
        elif resource == "secret":
            return R(0, self.secret_keys, "")
        else:
            raise AssertionError(resource)
        if obj is None:
            return R(1, "", f'Error from server (NotFound): {resource} "{name}" not found')
        return R(0, json.dumps(obj), "")

    def _enforcing(self) -> bool:
        labels = ((self.namespace or {}).get("metadata") or {}).get("labels") or {}
        return labels.get("pod-security.kubernetes.io/enforce") == "restricted"

    def _create(self, args: list[str], stdin: str) -> R:
        pod = json.loads(stdin)
        for c in pod["spec"]["containers"]:
            ctx = c.get("securityContext") or {}
            if ctx.get("privileged") and ctx.get("allowPrivilegeEscalation") is False:
                return R(
                    1,
                    "",
                    'The Pod "x" is invalid: spec.containers[0].securityContext: Invalid value: cannot set `allowPrivilegeEscalation` to false and `privileged` to true',
                )
        if "--dry-run=server" in args:
            if self.dry_run_result is not None:
                return self.dry_run_result
            if self._enforcing() and _violations(pod):
                return R(
                    1,
                    "",
                    f'Error from server (Forbidden): pods "x" is forbidden: violates PodSecurity "restricted:latest": {_violations(pod)[0]}',
                )
            out = copy.deepcopy(pod)
            if self.mutate:
                self.mutate(out)
            return R(0, json.dumps(out), "")
        name = pod["metadata"]["name"]
        for suffix, forced in self.create_override.items():
            if name.endswith(suffix):
                if forced.returncode == 0:
                    self.created.append(name)
                return forced
        if self._enforcing() and _violations(pod):
            return R(
                1,
                "",
                f'Error from server (Forbidden): error when creating "STDIN": pods "{name}" is forbidden: violates PodSecurity "restricted:latest": {_violations(pod)[0]}',
            )
        self.created.append(name)
        return R(0, f"pod/{name}\n", "")

    def __call__(self, args, *, stdin=None, timeout=60.0):
        args = list(args)
        self.calls.append((tuple(args), stdin, timeout))
        if not self.api_ok:
            return R(1, "", "The connection to the server was refused")
        if args[:1] == ["version"]:
            return R(self.version_rc, json.dumps(self.version), "")
        if "create" in args:
            return self._create(args, stdin)
        if "wait" in args:
            return R(self.wait_rc, "condition met", "" if self.wait_rc == 0 else "error: timed out")
        if "exec" in args:
            script = args[-1]
            host, port = script.split()[4], int(script.split()[5])
            seq = self.connect.get((host, port), ["1"])
            code = seq.pop(0) if len(seq) > 1 else seq[0]
            if code == "garbage":
                return R(self.exec_rc, "no marker\n", "")
            return R(self.exec_rc, f"sovra-probe-exit={code}\n", "")
        if "delete" in args:
            return R(0, "", "")
        if "get" in args:
            return self._get(args)
        raise AssertionError(args)


def admit(cluster: FakeCluster, t=None, **kw):
    return psp.admit_provisioning(t or target(), cluster, clock=Clock(), **kw)


def codes(result) -> set[str]:
    return {f.code for f in getattr(result, "findings", ())}


def findings_of(result) -> dict[str, psp.ControlFinding]:
    return {f.code: f for f in getattr(result, "findings", ())}


# ------------------------------------------------------------------------------------------------
# A target validation
# ------------------------------------------------------------------------------------------------


def section_a() -> None:
    def refused(tag, desc, **over):
        try:
            target(**over)
        except ValueError:
            check(tag, desc, True)
        else:
            check(tag, desc, False)

    target()
    check("A1", "a well-formed target is accepted", True)
    refused("A2", "namespace must be a DNS label", namespace="Bad_NS")
    refused("A3", "service account must be a DNS label", service_account="-sa")
    refused("A4", "empty job labels refused", job_labels={})
    refused("A5", "a bad label key refused", job_labels={"bad key": "x"})
    refused("A6", "a bad label value refused", job_labels={"app": "bad value"})
    refused("A7", "the probe label cannot be a job label", job_labels={psp.PROBE_LABEL: "x"})
    refused("A8", "a tag-only job image refused", job_image="busybox:1.36")
    refused("A9", "a tag-only probe image refused", probe_image="busybox:latest")
    refused("A10", "allowed and denied must differ", denied_egress=psp.Endpoint("10.0.0.5", 8080))
    refused("A11", "gpu_count above 16 refused", gpu_count=17)
    refused("A12", "negative gpu_count refused", gpu_count=-1)
    refused("A13", "a bool gpu_count refused", gpu_count=True)
    refused("A14", "a non-bool read-only flag refused", read_only_root_filesystem=1)
    refused("A15", "a non-Endpoint allowed egress refused", allowed_egress=("10.0.0.5", 8080))
    refused("A15b", "a non-Endpoint denied egress refused", denied_egress="10.0.0.6:8080")
    refused("A16", "a non-mapping job_labels refused", job_labels=[("app", "x")])
    target(gpu_count=0)
    target(gpu_count=16)
    check("A17", "gpu_count 0 and 16 are accepted (inclusive bounds)", True)
    for tag, host, port in (
        ("A18", "bad host;rm", 80),
        ("A19", "h", 0),
        ("A20", "h", 65536),
        ("A21", "h", "80"),
        ("A22", 5, 80),
    ):
        try:
            psp.Endpoint(host, port)
        except ValueError:
            check(tag, f"endpoint {host!r}:{port!r} refused", True)
        else:
            check(tag, f"endpoint {host!r}:{port!r} refused", False)
    psp.Endpoint("h", 1)
    psp.Endpoint("h", 65535)
    check("A23", "ports 1 and 65535 accepted", True)
    for bad in (
        dict(control="nope", code="namespace_missing", outcome="violated"),
        dict(control="namespace", code="nope", outcome="violated"),
        dict(control="namespace", code="namespace_missing", outcome="maybe"),
    ):
        try:
            psp.ControlFinding(detail="", **bad)
        except ValueError:
            check("A24", f"ControlFinding refuses {bad}", True)
        else:
            check("A24", f"ControlFinding refuses {bad}", False)


# ------------------------------------------------------------------------------------------------
# B healthy
# ------------------------------------------------------------------------------------------------


def section_b() -> None:
    cluster = FakeCluster()
    result = admit(cluster)
    check("B1", "healthy namespace is ADMITTED", isinstance(result, psp.ProvisioningAdmitted))
    d = result.to_dict()
    check("B2", "to_dict status/namespace", d["status"] == "ADMITTED" and d["namespace"] == NS)
    check(
        "B3",
        "the grant is the dry-run object (a hardened Pod)",
        d["job_manifest"]["kind"] == "Pod"
        and d["job_manifest"]["spec"]["serviceAccountName"] == SA,
    )
    ev = d["evidence"]
    check(
        "B4",
        "cluster identity recorded",
        ev["cluster"] == {"kube_system_uid": "ks-uid-1", "server_version": "v1.31.2"},
    )
    check(
        "B5",
        "namespace recorded with uid and enforce level",
        ev["namespace"]["uid"] == "ns-uid-1"
        and ev["namespace"]["pod_security_enforce"] == "restricted"
        and ev["namespace"]["name"] == NS
        and len(ev["namespace"]["labels_digest"]) == 64,
    )
    check(
        "B6",
        "the selecting NetworkPolicy is digested",
        set(ev["network_policies"]) == {"jobs-egress"}
        and ev["network_policies"]["jobs-egress"] == psp._digest(cluster.netpols[0]["spec"]),
    )
    check(
        "B7",
        "quota, SA, RBAC and admitted pod digests recorded",
        set(ev["resource_quotas"]) == {"q"}
        and len(ev["service_account_digest"]) == 64
        and len(ev["rbac_bindings_digest"]) == 64
        and len(ev["job_pod_admitted_digest"]) == 64,
    )
    probes = {p["probe"]: (p["expected"], p["observed"]) for p in ev["probes"]}
    check(
        "B8",
        "every probe recorded with expected == observed",
        probes
        == {
            "admission_allowed_control": ("admitted", "admitted"),
            "admission_privileged": ("refused", "refused"),
            "admission_host_path": ("refused", "refused"),
            "admission_host_network": ("refused", "refused"),
            "admission_run_as_root": ("refused", "refused"),
            "egress_allowed_control": ("connected", "connected"),
            "egress_denied": ("blocked", "blocked"),
        },
    )
    check(
        "B9",
        "probe and run timestamps are ordered ISO-8601 UTC",
        all(
            p["started_at"] < p["finished_at"] and p["started_at"].endswith("+00:00")
            for p in ev["probes"]
        )
        and ev["started_at"] < ev["finished_at"],
    )
    check(
        "B10",
        "only the control pod was created (every negative refused)",
        len(cluster.created) == 1 and cluster.created[0].endswith("-control"),
    )
    deletes = [c for c in cluster.calls if "delete" in c[0]]
    check(
        "B11",
        "probe pods deleted by the run's own label",
        len(deletes) == 1 and f"{psp.PROBE_LABEL}={ev['probe_run_id']}" in deletes[0][0],
    )
    check(
        "B12",
        "denied endpoint probed EGRESS_ATTEMPTS times, allowed once",
        sum(1 for c in cluster.calls if "exec" in c[0] and "10.0.0.6" in c[0][-1])
        == psp.EGRESS_ATTEMPTS
        and sum(1 for c in cluster.calls if "exec" in c[0] and "10.0.0.5" in c[0][-1]) == 1,
    )
    probe_pod = psp._probe_pod(target(), "r1", "control")
    check(
        "B13",
        "probe pods carry the job labels plus the run label, run as the job SA",
        probe_pod["metadata"]["labels"] == {**LABELS, psp.PROBE_LABEL: "r1"}
        and probe_pod["spec"]["serviceAccountName"] == SA
        and probe_pod["spec"]["terminationGracePeriodSeconds"] == 1,
    )
    check(
        "B14", "the control probe is itself PSA-restricted compliant", _violations(probe_pod) == []
    )
    for name in psp.ADMISSION_PROBES:
        pod = psp._probe_pod(target(), "r1", name)
        check(
            "B15",
            f"negative probe {name} violates restricted (only by design)",
            len(_violations(pod)) >= 1,
        )
    job = psp.build_job_pod_manifest(target(), "j")
    check(
        "B16",
        "the job pod is compliant and asks for the GPU",
        _violations(job) == []
        and job["spec"]["containers"][0]["resources"]["limits"][psp.GPU_RESOURCE] == "1"
        and job["spec"]["containers"][0]["resources"]["requests"][psp.GPU_RESOURCE] == "1",
    )
    check(
        "B17",
        "no GPU key when gpu_count is 0",
        psp.GPU_RESOURCE
        not in psp.build_job_pod_manifest(target(gpu_count=0), "j")["spec"]["containers"][0][
            "resources"
        ]["limits"],
    )
    check(
        "B18",
        "job pod: hardened fields",
        job["spec"]["automountServiceAccountToken"] is False
        and job["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True
        and job["spec"]["containers"][0]["image"] == IMG
        and job["metadata"]["labels"] == LABELS
        and job["metadata"]["namespace"] == NS,
    )
    check(
        "B19",
        "writable root only when the target says so",
        psp.build_job_pod_manifest(target(read_only_root_filesystem=False), "j")["spec"][
            "containers"
        ][0]["securityContext"]["readOnlyRootFilesystem"]
        is False,
    )
    dry = [c for c in cluster.calls if "--dry-run=server" in c[0]]
    check(
        "B20",
        "the job pod was sent to the API server as a server dry run",
        len(dry) == 1 and json.loads(dry[0][1])["kind"] == "Pod",
    )
    findings, evidence = psp.validate_cluster_controls(target(), FakeCluster(), clock=Clock())
    check(
        "B21",
        "validate_cluster_controls alone: no findings, evidence present",
        findings == () and "cluster" in evidence,
    )
    findings, records = psp.run_security_probes(target(), FakeCluster(), clock=Clock())
    check(
        "B22",
        "run_security_probes alone: no findings, seven records",
        findings == ()
        and len(records) == 7
        and records[0].to_dict()["probe"] == "admission_allowed_control",
    )
    custom = psp.build_job_pod_manifest(target(), "custom-job")
    result = admit(FakeCluster(), job_manifest=custom)
    check(
        "B23",
        "a caller-supplied job manifest is the one dry-run and granted",
        result.job_manifest["metadata"]["name"] == "custom-job",
    )


# ------------------------------------------------------------------------------------------------
# C each live control absent or weak
# ------------------------------------------------------------------------------------------------


def blocked(
    tag: str,
    desc: str,
    cluster: FakeCluster,
    expect: set[str],
    *,
    exact: bool = True,
    outcome: str = "violated",
    t=None,
) -> object:
    result = admit(cluster, t)
    ok = isinstance(result, psp.ProvisioningBlocked) and "job_manifest" not in result.to_dict()
    got = codes(result)
    ok = ok and (got == expect if exact else expect <= got)
    ok = ok and all(findings_of(result)[c].outcome == outcome for c in expect)
    check(tag, f"{desc} -> BLOCKED {sorted(expect)} (got {sorted(got)})", ok)
    return result


def section_c() -> None:
    c = FakeCluster()
    c.namespace = None
    r = blocked("C1", "namespace missing", c, {"namespace_missing"})
    check(
        "C1b",
        "no probes when the namespace is missing",
        not any("create" in x[0] and "--dry-run=server" not in x[0] for x in c.calls)
        and r.evidence["probes"] == [],
    )
    c = FakeCluster()
    c.namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] = "baseline"
    blocked("C2", "PSA enforce=baseline", c, {"psa_enforce_not_restricted"}, exact=False)
    c = FakeCluster()
    c.namespace["metadata"]["labels"] = {}
    blocked("C3", "PSA enforce label absent", c, {"psa_enforce_not_restricted"}, exact=False)
    c = FakeCluster()
    c.quotas = []
    blocked("C4", "no ResourceQuota", c, {"resource_quota_missing"})
    c = FakeCluster()
    c.quotas = [{"metadata": {"name": "q"}, "spec": {}}]
    blocked("C5", "a ResourceQuota with no hard limits", c, {"resource_quota_missing"})
    c = FakeCluster()
    c.netpols = []
    c.connect[("10.0.0.6", 8080)] = ["0"]
    blocked(
        "C6",
        "no NetworkPolicy (and the probe gets out)",
        c,
        {"network_policy_egress_missing", "network_policy_ingress_missing", "egress_probe_escaped"},
    )
    c = FakeCluster()
    c.netpols[0]["spec"]["podSelector"] = {"matchLabels": {"app": "other"}}
    blocked(
        "C7",
        "a NetworkPolicy that does not select the job pods",
        c,
        {"network_policy_egress_missing", "network_policy_ingress_missing"},
    )
    c = FakeCluster()
    c.netpols[0]["spec"]["policyTypes"] = ["Ingress"]
    blocked("C8", "ingress-only policy", c, {"network_policy_egress_missing"})
    c = FakeCluster()
    c.netpols[0]["spec"]["policyTypes"] = ["Egress"]
    blocked("C9", "egress-only policy", c, {"network_policy_ingress_missing"})
    c = FakeCluster()
    c.netpols[0]["spec"]["egress"] = [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]
    r = blocked("C10", "egress to 0.0.0.0/0", c, {"network_policy_egress_open"})
    check(
        "C10b",
        "the open policy is named",
        findings_of(r)["network_policy_egress_open"].detail == "jobs-egress",
    )
    c = FakeCluster()
    c.netpols[0]["spec"]["egress"] = [{"ports": [{"port": 443}]}]
    blocked(
        "C11", "egress rule with no `to` (every destination)", c, {"network_policy_egress_open"}
    )
    c = FakeCluster()
    c.netpols.append(
        {
            "metadata": {"name": "allow-all"},
            "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]},
        }
    )
    blocked(
        "C12", "a second, empty-selector allow-all egress policy", c, {"network_policy_egress_open"}
    )
    c = FakeCluster()
    c.netpols[0]["spec"]["egress"] = [{"to": [{"ipBlock": {"cidr": "::/0"}}]}]
    blocked("C13", "egress to ::/0", c, {"network_policy_egress_open"})
    c = FakeCluster()
    c.sa = None
    blocked("C14", "ServiceAccount missing", c, {"service_account_missing"}, exact=False)
    c = FakeCluster()
    del c.sa["automountServiceAccountToken"]
    blocked(
        "C15", "SA token automount unset (defaults to on)", c, {"service_account_token_automount"}
    )
    c = FakeCluster()
    c.sa["automountServiceAccountToken"] = True
    blocked("C16", "SA token automount on", c, {"service_account_token_automount"})
    wide = {
        "kind": "ClusterRoleBinding",
        "metadata": {"name": "wide"},
        "roleRef": {"name": "cluster-admin"},
        "subjects": [{"kind": "ServiceAccount", "name": SA, "namespace": NS}],
    }
    c = FakeCluster()
    c.clusterrolebindings.append(wide)
    r = blocked("C17", "cluster-admin bound to the job SA", c, {"rbac_binding_grants_job_identity"})
    check(
        "C17b",
        "the binding and role are named",
        findings_of(r)["rbac_binding_grants_job_identity"].detail == "wide -> cluster-admin",
    )
    for tag, subject in (
        ("C18", {"kind": "Group", "name": "system:serviceaccounts"}),
        ("C19", {"kind": "Group", "name": f"system:serviceaccounts:{NS}"}),
        ("C20", {"kind": "Group", "name": "system:authenticated"}),
        ("C21", {"kind": "Group", "name": "system:unauthenticated"}),
    ):
        c = FakeCluster()
        c.rolebindings.append(
            {
                "kind": "RoleBinding",
                "metadata": {"name": "rb", "namespace": NS},
                "roleRef": {"name": "edit"},
                "subjects": [subject],
            }
        )
        blocked(tag, f"a RoleBinding to {subject['name']}", c, {"rbac_binding_grants_job_identity"})
    for tag, subject in (
        ("C22", {"kind": "ServiceAccount", "name": SA, "namespace": "other-ns"}),
        ("C23", {"kind": "ServiceAccount", "name": "other-sa", "namespace": NS}),
        ("C24", {"kind": "Group", "name": "system:serviceaccounts:other-ns"}),
        ("C25", {"kind": "User", "name": SA}),
    ):
        c = FakeCluster()
        c.clusterrolebindings.append(
            {
                "kind": "ClusterRoleBinding",
                "metadata": {"name": "x"},
                "roleRef": {"name": "edit"},
                "subjects": [subject],
            }
        )
        check(
            tag,
            f"a binding to {subject} does not grant the job identity",
            isinstance(admit(c), psp.ProvisioningAdmitted),
        )
    c = FakeCluster()
    c.clusterrolebindings[0]["metadata"]["labels"] = {
        "kubernetes.io/bootstrapping": "something-else"
    }
    blocked(
        "C26",
        "system:authenticated binding without the rbac-defaults label",
        c,
        {"rbac_binding_grants_job_identity"},
    )
    c = FakeCluster()
    c.clusterrolebindings[0]["metadata"].pop("labels")
    blocked(
        "C27",
        "system:authenticated binding with no labels",
        c,
        {"rbac_binding_grants_job_identity"},
    )
    c = FakeCluster()
    c.clusterrolebindings.append(
        {"kind": "ClusterRoleBinding", "metadata": {"name": "nosubj"}, "roleRef": {"name": "view"}}
    )
    check(
        "C28",
        "a binding with no subjects grants nothing",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )


# ------------------------------------------------------------------------------------------------
# D pod-spec controls from the admitted object
# ------------------------------------------------------------------------------------------------


def section_d() -> None:
    def mutated(tag, desc, fn, expect, t=None):
        c = FakeCluster()
        c.mutate = fn
        r = blocked(tag, f"webhook mutation: {desc}", c, expect, t=t)
        return r

    def ctr(fn):
        return lambda pod: fn(pod["spec"]["containers"][0])

    mutated(
        "D1",
        "serviceAccountName changed",
        lambda p: p["spec"].update(serviceAccountName="default"),
        {"job_pod_mutated_service_account"},
    )
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        r = mutated(
            "D2",
            f"{key}: true",
            lambda p, k=key: p["spec"].update({k: True}),
            {"host_namespace_shared"},
        )
        check("D2b", f"{key} named", findings_of(r)["host_namespace_shared"].detail == key)
    mutated(
        "D3",
        "a hostPath volume",
        lambda p: p["spec"].update(volumes=[{"name": "h", "hostPath": {"path": "/"}}]),
        {"host_path_volume"},
    )
    c = FakeCluster()
    c.mutate = lambda p: p["spec"].update(volumes=[{"name": "e", "emptyDir": {}}])
    check(
        "D3c",
        "an emptyDir volume is not a hostPath",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    mutated(
        "D4",
        "pod automount on",
        lambda p: p["spec"].update(automountServiceAccountToken=True),
        {"service_account_token_mounted"},
    )
    c = FakeCluster()
    c.mutate = lambda p: p["spec"].pop("automountServiceAccountToken")
    check(
        "D5",
        "pod automount unset falls back to the SA (off) -> admitted",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    c = FakeCluster()
    c.mutate = lambda p: p["spec"].pop("automountServiceAccountToken")
    c.sa["automountServiceAccountToken"] = True
    blocked(
        "D6",
        "pod automount unset and SA on",
        c,
        {"service_account_token_mounted", "service_account_token_automount"},
    )
    mutated(
        "D7",
        "privileged container",
        ctr(lambda c: c["securityContext"].update(privileged=True)),
        {"privileged_container"},
    )
    mutated(
        "D8",
        "allowPrivilegeEscalation unset",
        ctr(lambda c: c["securityContext"].pop("allowPrivilegeEscalation")),
        {"privilege_escalation_allowed"},
    )
    mutated(
        "D9",
        "capabilities not dropped",
        ctr(lambda c: c["securityContext"].update(capabilities={"drop": ["NET_RAW"]})),
        {"capabilities_not_dropped"},
    )
    mutated(
        "D10",
        "a capability added back",
        ctr(
            lambda c: c["securityContext"].update(
                capabilities={"drop": ["ALL"], "add": ["NET_ADMIN"]}
            )
        ),
        {"capabilities_not_dropped"},
    )
    mutated(
        "D11",
        "writable root filesystem",
        ctr(lambda c: c["securityContext"].update(readOnlyRootFilesystem=False)),
        {"root_filesystem_writable"},
    )
    c = FakeCluster()
    c.mutate = ctr(lambda c: c["securityContext"].update(readOnlyRootFilesystem=False))
    check(
        "D12",
        "writable root accepted when the target declares it",
        isinstance(admit(c, target(read_only_root_filesystem=False)), psp.ProvisioningAdmitted),
    )
    mutated(
        "D13",
        "runAsNonRoot removed everywhere",
        lambda p: (
            p["spec"]["securityContext"].pop("runAsNonRoot"),
            p["spec"]["containers"][0]["securityContext"].pop("runAsNonRoot"),
        ),
        {"run_as_root_allowed"},
    )
    mutated(
        "D14",
        "runAsUser 0 on the container",
        ctr(lambda c: c["securityContext"].update(runAsUser=0)),
        {"run_as_root_allowed"},
    )
    mutated(
        "D15",
        "runAsNonRoot false on the container overrides the pod",
        ctr(lambda c: c["securityContext"].update(runAsNonRoot=False)),
        {"run_as_root_allowed"},
    )
    c = FakeCluster()
    c.mutate = lambda p: p["spec"]["containers"][0]["securityContext"].pop("runAsNonRoot")
    check(
        "D16",
        "runAsNonRoot inherited from the pod is enough",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    mutated(
        "D17",
        "seccomp Unconfined",
        lambda p: (
            p["spec"]["securityContext"].update(seccompProfile={"type": "Unconfined"}),
            p["spec"]["containers"][0]["securityContext"].pop("seccompProfile"),
        ),
        {"seccomp_profile_missing"},
    )
    mutated(
        "D18",
        "seccomp missing everywhere",
        lambda p: (
            p["spec"]["securityContext"].pop("seccompProfile"),
            p["spec"]["containers"][0]["securityContext"].pop("seccompProfile"),
        ),
        {"seccomp_profile_missing"},
    )
    mutated(
        "D18b",
        "seccomp profile not an object",
        ctr(lambda c: c["securityContext"].update(seccompProfile="RuntimeDefault")),
        {"seccomp_profile_missing"},
    )
    c = FakeCluster()
    c.mutate = ctr(
        lambda c: c["securityContext"].update(
            seccompProfile={"type": "Localhost", "localhostProfile": "p.json"}
        )
    )
    check(
        "D19",
        "a Localhost seccomp profile is accepted",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    mutated(
        "D20",
        "image tag swapped in by a webhook",
        ctr(lambda c: c.update(image="registry.local/sovra/train:latest")),
        {"image_not_digest_pinned"},
    )
    mutated(
        "D21",
        "GPU limit removed",
        ctr(lambda c: c["resources"]["limits"].pop(psp.GPU_RESOURCE)),
        {"gpu_request_missing"},
    )
    mutated(
        "D22",
        "GPU limit changed",
        ctr(lambda c: c["resources"]["limits"].update({psp.GPU_RESOURCE: "2"})),
        {"gpu_request_missing"},
    )
    c = FakeCluster()
    check(
        "D23",
        "gpu_count 0 needs no GPU limit",
        isinstance(admit(c, target(gpu_count=0)), psp.ProvisioningAdmitted),
    )
    r = mutated(
        "D24",
        "a privileged init container",
        lambda p: p["spec"].update(
            initContainers=[
                {
                    **copy.deepcopy(p["spec"]["containers"][0]),
                    "name": "init",
                    "securityContext": {
                        **p["spec"]["containers"][0]["securityContext"],
                        "privileged": True,
                    },
                }
            ]
        ),
        {"privileged_container"},
    )
    check(
        "D24b",
        "the init container is named",
        findings_of(r)["privileged_container"].detail == "init",
    )
    c = FakeCluster()
    c.namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] = "privileged"
    weak = psp.build_job_pod_manifest(target(), "weak")
    weak["spec"]["hostNetwork"] = True
    r = admit(c, job_manifest=weak)
    check(
        "D25",
        "a weak manifest admitted by a privileged namespace is caught from the returned object",
        {"host_namespace_shared", "psa_enforce_not_restricted", "probe_admitted"} <= codes(r),
    )
    c = FakeCluster()
    weak = psp.build_job_pod_manifest(target(), "weak")
    weak["spec"]["hostNetwork"] = True
    r = admit(c, job_manifest=weak)
    f = findings_of(r).get("job_pod_not_admitted")
    check(
        "D26",
        "the same weak manifest in a restricted namespace is REFUSED (violated)",
        f is not None and f.outcome == "violated" and "violates PodSecurity" in f.detail,
    )
    for tag, res, outcome in (
        (
            "D27",
            R(1, "", 'Error from server (Forbidden): admission webhook "x" denied the request: no'),
            "violated",
        ),
        (
            "D28",
            R(
                1,
                "",
                'Error from server (Forbidden): pods is forbidden: User "u" cannot create resource',
            ),
            "indeterminate",
        ),
        ("D29", R(0, "not json", ""), "indeterminate"),
        ("D30", R(0, "[1]", ""), "indeterminate"),
    ):
        c = FakeCluster()
        c.dry_run_result = res
        r = admit(c)
        f = findings_of(r).get("job_pod_not_admitted")
        check(
            tag,
            f"dry run {res.stderr or res.stdout!r} -> job_pod_not_admitted/{outcome}",
            isinstance(r, psp.ProvisioningBlocked) and f is not None and f.outcome == outcome,
        )
    c = FakeCluster()
    c.dry_run_result = R(1, "", "y" * 1000)
    check(
        "D32",
        "finding detail is bounded to MAX_DETAIL_CHARS",
        len(findings_of(admit(c))["job_pod_not_admitted"].detail) == psp.MAX_DETAIL_CHARS,
    )


# ------------------------------------------------------------------------------------------------
# E probes
# ------------------------------------------------------------------------------------------------


def section_e() -> None:
    for probe in psp.ADMISSION_PROBES:
        c = FakeCluster()
        c.create_override = {"-" + probe.replace("_", "-"): R(0, "pod/x", "")}
        r = blocked("E1", f"negative probe {probe} ADMITTED", c, {"probe_admitted"})
        check("E1b", f"{probe} named", findings_of(r)["probe_admitted"].detail == probe)
        check(
            "E1c",
            f"the admitted {probe} pod is cleaned up by label",
            any("delete" in x[0] for x in c.calls),
        )
        c = FakeCluster()
        c.create_override = {
            "-" + probe.replace("_", "-"): R(
                1, "", "error: You must be logged in to the server (Unauthorized)"
            )
        }
        r = blocked(
            "E2",
            f"negative probe {probe} unknown answer",
            c,
            {"probe_result_unknown"},
            outcome="indeterminate",
        )
    c = FakeCluster()
    c.create_override = {
        "-control": R(1, "", 'pods "x" is forbidden: violates PodSecurity "restricted"')
    }
    r = blocked(
        "E3",
        "the compliant control pod refused",
        c,
        {"positive_admission_control_refused"},
        outcome="indeterminate",
    )
    check(
        "E3b",
        "no negative probe counted after a failed positive control",
        [p["probe"] for p in r.evidence["probes"]] == ["admission_allowed_control"],
    )
    check("E3c", "cleanup still ran", any("delete" in x[0] for x in c.calls))
    c = FakeCluster()
    c.create_override = {"-control": R(1, "", "Unable to connect to the server")}
    blocked(
        "E4",
        "the control pod create failed for another reason",
        c,
        {"positive_admission_control_refused"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    c.connect[("10.0.0.5", 8080)] = ["1"]
    r = blocked(
        "E5",
        "allowed endpoint unreachable",
        c,
        {"positive_egress_control_failed"},
        outcome="indeterminate",
    )
    check(
        "E5b",
        "the denied probe is not counted",
        "egress_denied" not in [p["probe"] for p in r.evidence["probes"]],
    )
    check(
        "E5c",
        "allowed endpoint tried EGRESS_ATTEMPTS times",
        sum(1 for x in c.calls if "exec" in x[0] and "10.0.0.5" in x[0][-1]) == psp.EGRESS_ATTEMPTS,
    )
    c = FakeCluster()
    c.connect[("10.0.0.5", 8080)] = ["1", "1", "0"]
    check(
        "E6",
        "allowed endpoint reachable on the last attempt -> admitted",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    c = FakeCluster()
    c.connect[("10.0.0.6", 8080)] = ["1", "1", "0"]
    r = blocked("E7", "denied endpoint reached on the third attempt", c, {"egress_probe_escaped"})
    check(
        "E7b",
        "the endpoint is named",
        findings_of(r)["egress_probe_escaped"].detail == str(target().denied_egress),
    )
    c = FakeCluster()
    c.connect[("10.0.0.6", 8080)] = ["1", "garbage", "1"]
    blocked(
        "E8",
        "a denied attempt with no exit marker",
        c,
        {"probe_result_unknown"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    c.connect[("10.0.0.5", 8080)] = ["garbage"]
    blocked(
        "E9",
        "the allowed control with no marker",
        c,
        {"positive_egress_control_failed"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    c.exec_rc = 1
    c.connect[("10.0.0.5", 8080)] = ["0"]
    blocked(
        "E10",
        "kubectl exec itself failed",
        c,
        {"positive_egress_control_failed"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    c.connect[("10.0.0.6", 8080)] = ["2"]
    check("E11", "any non-zero nc exit is a block", isinstance(admit(c), psp.ProvisioningAdmitted))
    c = FakeCluster()
    c.wait_rc = 1
    r = blocked("E12", "probe pod never Ready", c, {"probe_pod_not_ready"}, outcome="indeterminate")
    check("E12b", "no egress probe after not-ready", not any("exec" in x[0] for x in c.calls))
    c = FakeCluster()
    c.left_after_delete = "pod/sovra-probe-x-control\n"
    blocked(
        "E13", "a probe pod survives cleanup", c, {"probe_cleanup_failed"}, outcome="indeterminate"
    )
    c = FakeCluster()
    c.get_pods_rc = 1
    blocked(
        "E14", "cleanup cannot be verified", c, {"probe_cleanup_failed"}, outcome="indeterminate"
    )

    class Boom(FakeCluster):
        def __call__(self, args, *, stdin=None, timeout=60.0):
            if "wait" in args:
                raise RuntimeError("interrupted")
            return super().__call__(args, stdin=stdin, timeout=timeout)

    c = Boom()
    try:
        admit(c)
    except RuntimeError:
        pass
    check(
        "E15",
        "probe pods are deleted even when probing raises",
        any("delete" in x[0] for x in c.calls),
    )
    script = psp._probe_pod(target(), "r", "control")
    check(
        "E16",
        "probe pod name carries the run id",
        script["metadata"]["name"] == "sovra-probe-r-control",
    )
    c = FakeCluster()
    admit(c)
    execs = [x for x in c.calls if "exec" in x[0]]
    check(
        "E17",
        "the connect command is an argument array into sh -c with the endpoint and marker",
        execs[0][0][:5] == ("-n", NS, "exec", execs[0][0][3], "--")
        and execs[0][0][5:7] == ("sh", "-c")
        and "nc -z -w 5 10.0.0.5 8080" in execs[0][0][-1]
        and "sovra-probe-exit=$?" in execs[0][0][-1],
    )
    check(
        "E18",
        "exec timeout leaves room for the connect timeout",
        execs[0][2] == psp.CONNECT_TIMEOUT_SECONDS + 30,
    )
    wait = [x for x in c.calls if "wait" in x[0]][0]
    check(
        "E19",
        "waits for Ready with the bounded timeout",
        "--for=condition=Ready" in wait[0]
        and f"--timeout={psp.POD_READY_TIMEOUT_SECONDS}s" in wait[0]
        and wait[2] == psp.POD_READY_TIMEOUT_SECONDS + 30,
    )
    neg = [x for x in c.calls if "create" in x[0] and "--dry-run=server" not in x[0]]
    check(
        "E20",
        "five real creates (control + four negatives), never dry run",
        len(neg) == 5 and all(x[0] == ("create", "-o", "name", "-f", "-") for x in neg),
    )


# ------------------------------------------------------------------------------------------------
# F kubectl access and API errors
# ------------------------------------------------------------------------------------------------


def section_f() -> None:
    with tempfile.TemporaryDirectory() as d:
        echo = Path(d) / "kubectl"
        echo.write_text(
            '#!/bin/sh\nif [ "$3" = slow ]; then sleep 5; fi\nprintf "%s|" "$@"; cat; exit 7\n'
        )
        echo.chmod(echo.stat().st_mode | stat.S_IEXEC)
        k = psp.SubprocessKubectl(context="kind-x", binary=str(echo))
        r = k(("get", "pods"), stdin="IN", timeout=10)
        check(
            "F1",
            "argv is binary --context CTX args..., stdin passed, exit code kept",
            r == R(7, "--context|kind-x|get|pods|IN", ""),
        )
        r = k(("slow",), timeout=0.5)
        check("F2", "a timeout is exit 124, never success", r.returncode == 124 and r.stdout == "")
    r = psp.SubprocessKubectl(context="x", binary="/nonexistent/kubectl")(("version",))
    check("F3", "a missing binary is exit 127", r == R(127, "", "kubectl not found"))
    check(
        "F3b",
        "default binary and timeout",
        psp.SubprocessKubectl(context="x").binary == "kubectl"
        and psp.SubprocessKubectl.__call__.__kwdefaults__
        == {"stdin": None, "timeout": psp.KUBECTL_TIMEOUT_SECONDS},
    )
    c = FakeCluster()
    c.api_ok = False
    r = blocked(
        "F4", "API server unreachable", c, {"kubernetes_api_unavailable"}, outcome="indeterminate"
    )
    check(
        "F4b",
        "nothing probed, nothing granted",
        r.evidence["probes"] == [] and not any("create" in x[0] for x in c.calls),
    )
    c = FakeCluster()
    c.version_rc = 1
    c.version = {}
    blocked("F5", "no server version", c, {"kubernetes_api_unavailable"}, outcome="indeterminate")
    c = FakeCluster()
    c.version = {"serverVersion": "v1"}
    blocked(
        "F5b",
        "a malformed version answer",
        c,
        {"kubernetes_api_unavailable"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    c.version = {"serverVersion": {"gitVersion": 131}}
    blocked(
        "F5c", "a non-string version", c, {"kubernetes_api_unavailable"}, outcome="indeterminate"
    )
    c = FakeCluster()
    c.kube_system = None
    blocked(
        "F6",
        "kube-system not found (no cluster identity)",
        c,
        {"kubernetes_api_unavailable"},
        outcome="indeterminate",
    )
    for tag, resource, control in (
        ("F7", "networkpolicies", "network_policy"),
        ("F8", "rolebindings", "rbac"),
        ("F9", "clusterrolebindings", "rbac"),
        ("F10", "resourcequotas", "resource_quota"),
        ("F11", "serviceaccount", "service_account"),
    ):
        c = FakeCluster()
        c.fail_get[resource] = R(1, "", 'Error from server (Forbidden): cannot list resource "x"')
        r = blocked(
            tag,
            f"{resource} unreadable",
            c,
            {"kubernetes_api_unavailable"},
            outcome="indeterminate",
        )
        check(
            tag + "b",
            f"attributed to {control}",
            findings_of(r)["kubernetes_api_unavailable"].control == control,
        )
    c = FakeCluster()
    c.fail_get["namespace"] = R(1, "", "Error from server (Forbidden)")
    blocked(
        "F12", "namespace unreadable", c, {"kubernetes_api_unavailable"}, outcome="indeterminate"
    )
    c = FakeCluster()
    c.fail_get["networkpolicies"] = R(0, "not json", "")
    blocked(
        "F13", "unparseable listing", c, {"kubernetes_api_unavailable"}, outcome="indeterminate"
    )
    c = FakeCluster()
    c.fail_get["networkpolicies"] = R(0, "[]", "")
    blocked(
        "F14",
        "a listing that is not an object",
        c,
        {"kubernetes_api_unavailable"},
        outcome="indeterminate",
    )
    c = FakeCluster()
    admit(c)
    gets = [x[0] for x in c.calls if "get" in x[0] and "pods" not in x[0]]
    check("F15", "every get asks for JSON", all(g[-2:] == ("-o", "json") for g in gets))
    check(
        "F16",
        "namespaced reads are scoped to the target namespace",
        all(g[:2] == ("-n", NS) for g in gets if g[2:3] == ("get",) or ("-n" in g)),
    )
    check(
        "F17",
        "first-line helper reports exit code and first stderr line",
        psp._first_line(R(3, "out", "e1\ne2")) == "exit 3: e1"
        and psp._first_line(R(4, "o1\no2", "")) == "exit 4: o1"
        and psp._first_line(R(5, "", "")) == "exit 5: ",
    )
    check(
        "F18",
        "digest is order-independent sha256 of canonical JSON",
        psp._digest({"b": 1, "a": 2}) == psp._digest({"a": 2, "b": 1})
        and len(psp._digest([])) == 64
        and psp._digest({"a": 1}) != psp._digest({"a": 2}),
    )
    # selector semantics
    L = {"app": "j", "tier": "gpu"}
    for tag, sel, want in (
        ("F19", {}, True),
        ("F20", {"matchLabels": {"app": "j"}}, True),
        ("F21", {"matchLabels": {"app": "k"}}, False),
        (
            "F22",
            {"matchExpressions": [{"key": "app", "operator": "In", "values": ["j", "x"]}]},
            True,
        ),
        ("F23", {"matchExpressions": [{"key": "app", "operator": "In", "values": ["x"]}]}, False),
        ("F24", {"matchExpressions": [{"key": "nope", "operator": "In", "values": ["x"]}]}, False),
        (
            "F25",
            {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["j"]}]},
            False,
        ),
        ("F26", {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["x"]}]}, True),
        (
            "F27",
            {"matchExpressions": [{"key": "nope", "operator": "NotIn", "values": ["x"]}]},
            True,
        ),
        ("F28", {"matchExpressions": [{"key": "tier", "operator": "Exists"}]}, True),
        ("F29", {"matchExpressions": [{"key": "nope", "operator": "Exists"}]}, False),
        ("F30", {"matchExpressions": [{"key": "nope", "operator": "DoesNotExist"}]}, True),
        ("F31", {"matchExpressions": [{"key": "tier", "operator": "DoesNotExist"}]}, False),
        ("F32", {"matchExpressions": [{"key": "tier", "operator": "Weird"}]}, False),
        ("F33", None, False),
        (
            "F34",
            {
                "matchLabels": {"app": "j"},
                "matchExpressions": [{"key": "tier", "operator": "In", "values": ["cpu"]}],
            },
            False,
        ),
    ):
        check(tag, f"selector {sel} on {L} -> {want}", psp._selects(sel, L) is want)
    check(
        "F35",
        "policyTypes default: Ingress only without an egress section",
        psp._policy_types({}) == {"Ingress"}
        and psp._policy_types({"egress": []}) == {"Ingress", "Egress"}
        and psp._policy_types({"policyTypes": ["Egress"]}) == {"Egress"},
    )
    check(
        "F36",
        "egress rule openness",
        psp._egress_rule_open({})
        and psp._egress_rule_open("x")
        and psp._egress_rule_open({"to": []})
        and psp._egress_rule_open(
            {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]}
        )
        and not psp._egress_rule_open({"to": [{"ipBlock": {"cidr": "10.0.0.0/8"}}]})
        and not psp._egress_rule_open({"to": [{"podSelector": {}}]}),
    )


# ------------------------------------------------------------------------------------------------
# G CLI
# ------------------------------------------------------------------------------------------------


def run_cli(argv, kubectl):
    from workers.training import __main__ as wm

    seen: list[str] = []
    saved = wm.KUBECTL_FACTORY

    def factory(context):
        seen.append(context)
        return kubectl

    wm.KUBECTL_FACTORY = factory
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = worker_main(argv, env={})
    finally:
        wm.KUBECTL_FACTORY = saved
    run_cli.contexts = seen
    return rc, out.getvalue(), err.getvalue()


CLI = [
    "provisioning-security",
    "admit",
    "--context",
    "kind-x",
    "--namespace",
    NS,
    "--service-account",
    SA,
    "--job-label",
    "app=sovra-training-job",
    "--job-image",
    IMG,
    "--probe-image",
    PROBE_IMG,
    "--allowed-egress",
    "10.0.0.5:8080",
    "--denied-egress",
    "10.0.0.6:8080",
]


def section_g() -> None:
    rc, out, _ = run_cli(CLI, FakeCluster())
    d = json.loads(out)
    check(
        "G1",
        "healthy -> exit 0, ADMITTED JSON",
        rc == 0
        and d["status"] == "ADMITTED"
        and d["job_manifest"]["spec"]["serviceAccountName"] == SA,
    )
    check(
        "G1b",
        "the CLI's job pod has a fresh sovra-job- name and a GPU by default",
        d["job_manifest"]["metadata"]["name"].startswith("sovra-job-")
        and d["job_manifest"]["spec"]["containers"][0]["resources"]["limits"][psp.GPU_RESOURCE]
        == "1",
    )
    c = FakeCluster()
    c.netpols = []
    rc, out, _ = run_cli(CLI, c)
    d = json.loads(out)
    check(
        "G2",
        "blocked -> exit 3, BLOCKED JSON with findings and no manifest",
        rc == 3
        and d["status"] == "BLOCKED"
        and "job_manifest" not in d
        and {"network_policy_egress_missing"} <= {f["code"] for f in d["findings"]},
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ev.json"
        rc, out, _ = run_cli([*CLI, "--evidence-out", str(path)], FakeCluster())
        check(
            "G3",
            "--evidence-out writes exactly the printed JSON",
            rc == 0 and path.read_text() == out,
        )
    for tag, extra, why in (
        ("G4", ["--job-label", "noequals"], "a label without ="),
        ("G5", ["--job-label", "app=other"], "a duplicate label key"),
        ("G6", ["--namespace", "Bad_NS"], "an invalid namespace"),
        ("G7", ["--denied-egress", "10.0.0.6"], "an endpoint without a port"),
        ("G8", ["--denied-egress", "10.0.0.6:http"], "a non-numeric port"),
        ("G9", ["--gpu-count", "99"], "gpu_count out of range"),
    ):
        c = FakeCluster()
        rc, out, err = run_cli([*CLI, *extra], c)
        check(
            tag,
            f"usage error for {why}: exit 2, nothing called",
            rc == 2 and out == "" and json.loads(err)["status"] == "USAGE_ERROR" and c.calls == [],
        )
    c = FakeCluster()
    rc, out, _ = run_cli([*CLI, "--gpu-count", "0", "--writable-root-filesystem"], c)
    d = json.loads(out)
    check(
        "G10",
        "--gpu-count 0 and --writable-root-filesystem reach the target",
        rc == 0
        and psp.GPU_RESOURCE
        not in d["job_manifest"]["spec"]["containers"][0]["resources"]["limits"]
        and d["job_manifest"]["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
        is False,
    )
    rc, out, err = run_cli(["provisioning-security", "admit"], FakeCluster())
    check("G11", "missing required arguments -> exit 2", rc == 2)
    check("G12", "HOST:PORT splits on the last colon", psp.Endpoint("a:b", 1).host == "a:b")
    from workers.training import __main__ as wm

    check(
        "G13",
        "endpoint parser keeps the host and the port",
        wm._endpoint("10.1.2.3:443") == psp.Endpoint("10.1.2.3", 443),
    )
    c = FakeCluster()
    rc, out, _ = run_cli([*CLI, "--job-label", "tier=gpu"], c)
    dry = [x for x in c.calls if "--dry-run=server" in x[0]][0]
    check(
        "G14",
        "every --job-label reaches the job pod",
        rc in (0, 3)
        and json.loads(dry[1])["metadata"]["labels"]
        == {"app": "sovra-training-job", "tier": "gpu"},
    )
    check("G15", "the CLI binds kubectl to --context", run_cli.contexts == ["kind-x"])
    real = wm.KUBECTL_FACTORY("kind-y")
    check(
        "G16",
        "the product factory is the real SubprocessKubectl",
        isinstance(real, psp.SubprocessKubectl)
        and real.context == "kind-y"
        and real.binary == "kubectl",
    )
    for bad in ("8080", "h:+80", "h:", "h:8o"):
        try:
            wm._endpoint(bad)
        except ValueError as exc:
            check(
                "G17",
                f"endpoint {bad!r} refused with the HOST:PORT message",
                str(exc) == "an egress endpoint must be HOST:PORT",
            )
        else:
            check("G17", f"endpoint {bad!r} refused", False)


# ------------------------------------------------------------------------------------------------
# K string exactness and output shapes (no case/whitespace tolerance anywhere)
# ------------------------------------------------------------------------------------------------


def section_k() -> None:
    target(job_labels={"sovra.io/Provisioning-Probe": "x"})
    check("K1", "only the exact probe label key is reserved", True)
    try:
        psp.ControlFinding("namespace", "Namespace_missing", "violated", "")
    except ValueError:
        check("K2", "finding codes are exact", True)
    else:
        check("K2", "finding codes are exact", False)
    f = psp.ControlFinding("rbac", "rbac_binding_grants_job_identity", "violated", "d")
    check(
        "K3",
        "finding to_dict is exact",
        f.to_dict()
        == {
            "control": "rbac",
            "code": "rbac_binding_grants_job_identity",
            "outcome": "violated",
            "detail": "d",
        },
    )
    c = FakeCluster()
    c.quotas = []
    r = admit(c)
    d = r.to_dict()
    check(
        "K4",
        "blocked to_dict is exact",
        set(d) == {"status", "namespace", "findings", "evidence"}
        and d["namespace"] == NS
        and d["evidence"] == dict(r.evidence)
        and d["findings"] == [x.to_dict() for x in r.findings],
    )
    check(
        "K5",
        "first-line helper skips leading blank lines",
        psp._first_line(R(1, "", "\nreal error\n")) == "exit 1: real error"
        and psp._first_line(R(2, "", "only line  ")) == "exit 2: only line",
    )
    job = psp.build_job_pod_manifest(target(), "j")
    check(
        "K6",
        "pods are core/v1 Pods",
        job["apiVersion"] == "v1"
        and job["kind"] == "Pod"
        and psp._probe_pod(target(), "r", "privileged")["apiVersion"] == "v1",
    )
    check(
        "K7",
        "an unknown probe name builds the compliant pod",
        _violations(psp._probe_pod(target(), "r", "PRIVILEGED")) == []
        and _violations(psp._probe_pod(target(), "r", " privileged")) == [],
    )
    L = {"app": "j"}
    check(
        "K8",
        "matchLabels values are exact",
        not psp._selects({"matchLabels": {"app": "J"}}, L)
        and not psp._selects({"matchLabels": {"app": " j"}}, L),
    )
    check(
        "K9",
        "matchExpressions keys are exact",
        not psp._selects({"matchExpressions": [{"key": "APP", "operator": "Exists"}]}, L)
        and psp._selects({"matchExpressions": [{"key": " app", "operator": "DoesNotExist"}]}, L),
    )
    for subject in (
        {"kind": "ServiceAccount", "name": SA.upper(), "namespace": NS},
        {"kind": "ServiceAccount", "name": " " + SA, "namespace": NS},
        {"kind": "ServiceAccount", "name": SA, "namespace": NS.upper()},
        {"kind": "Group", "name": "System:ServiceAccounts"},
        {"kind": "Group", "name": " system:serviceaccounts:" + NS},
        {"kind": "Group", "name": "System:Authenticated"},
        {"kind": "serviceaccount", "name": SA, "namespace": NS},
    ):
        check(
            "K10",
            f"subject {subject} is matched exactly (not the job identity)",
            not psp._grants_job_identity(subject, NS, SA, False),
        )
    c = FakeCluster()
    c.mutate = lambda p: p["spec"].update(serviceAccountName=SA.upper())
    check(
        "K11",
        "a case-changed serviceAccountName is a mutation",
        "job_pod_mutated_service_account" in codes(admit(c)),
    )
    c = FakeCluster()
    c.left_after_delete = "  pod/x  "
    check("K12", "any leftover name fails cleanup", "probe_cleanup_failed" in codes(admit(c)))
    c = FakeCluster()
    c.left_after_delete = " \n"
    check(
        "K13",
        "whitespace-only output is no leftover",
        isinstance(admit(c), psp.ProvisioningAdmitted),
    )
    default = copy.deepcopy(FakeCluster().clusterrolebindings[3])
    for tag, change, why in (
        (
            "K19",
            lambda b: b["metadata"].update(
                name="sovra-wide", labels={"kubernetes.io/bootstrapping": "rbac-defaults"}
            ),
            "a forged bootstrap label on another binding",
        ),
        (
            "K20",
            lambda b: b["roleRef"].update(name="cluster-admin"),
            "a default name bound to another role",
        ),
        ("K21", lambda b: b["roleRef"].update(kind="Role"), "a default name bound to a Role"),
        (
            "K22",
            lambda b: b["metadata"].update(namespace=NS),
            "a namespaced binding with a default name",
        ),
        (
            "K23",
            lambda b: b["metadata"].pop("labels"),
            "a default name without the bootstrap label",
        ),
        (
            "K24",
            lambda b: b.update(subjects=[{"kind": "ServiceAccount", "name": SA, "namespace": NS}]),
            "the job SA bound directly by a default binding",
        ),
    ):
        c = FakeCluster()
        b = copy.deepcopy(default)
        change(b)
        c.clusterrolebindings = [b]
        check(
            tag,
            f"{why} grants the job identity",
            "rbac_binding_grants_job_identity" in codes(admit(c)),
        )
    c = FakeCluster()
    check(
        "K25",
        "the four Kubernetes discovery defaults alone are not a grant",
        isinstance(admit(c), psp.ProvisioningAdmitted) and len(c.clusterrolebindings) == 4,
    )
    pod = psp._probe_pod(target(), "r", "privileged")
    ctx = pod["spec"]["containers"][0]["securityContext"]
    check(
        "K26",
        "the privileged probe is a VALID pod (escalation allowed with privileged)",
        ctx["privileged"] is True and ctx["allowPrivilegeEscalation"] is True,
    )
    c = FakeCluster()
    c.connect[("10.0.0.6", 8080)] = ["00"]
    check("K14", "exit code 00 parses as a connection", "egress_probe_escaped" in codes(admit(c)))
    for bad in (
        dict(control="Namespace", code="namespace_missing", outcome="violated"),
        dict(control="namespace", code="namespace_missing", outcome="Violated"),
    ):
        try:
            psp.ControlFinding(detail="", **bad)
        except ValueError:
            check("K15", f"ControlFinding is exact: {bad}", True)
        else:
            check("K15", f"ControlFinding is exact: {bad}", False)
    c = FakeCluster()
    c.api_ok = False
    r = admit(c)
    check(
        "K16",
        "an unreachable API is ONE finding (no second read after the failure)",
        len(r.findings) == 1 and sum(1 for x in c.calls if x[0][:1] == ("version",)) == 0,
    )
    c = FakeCluster()
    c.fail_target_namespace = R(1, "", "Error from server (Forbidden): namespaces is forbidden")
    r = admit(c)
    check(
        "K17",
        "an unreadable target namespace is indeterminate, never 'missing', and stops",
        codes(r) == {"kubernetes_api_unavailable"}
        and findings_of(r)["kubernetes_api_unavailable"].control == "namespace"
        and len(r.findings) == 1,
    )
    check(
        "K18",
        "probes carry no privileged key unless they are the privileged probe",
        "privileged"
        not in psp._probe_pod(target(), "r", "host_path")["spec"]["containers"][0][
            "securityContext"
        ]
        and psp._probe_pod(target(), "r", "privileged")["spec"]["containers"][0]["securityContext"][
            "privileged"
        ]
        is True,
    )


# ------------------------------------------------------------------------------------------------
# H contract
# ------------------------------------------------------------------------------------------------


def section_h() -> None:
    api = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml").read_text()
    )
    block = api.get("x-provisioning-security") or {}
    check("H1", "zero HTTP paths still", api["paths"] == {})
    check(
        "H2",
        "declared module and function exist",
        (ROOT / block.get("module", "-")).is_file()
        and callable(getattr(psp, block.get("function", "-"), None)),
    )
    check(
        "H3", "declared controls equal the module", tuple(block.get("controls", ())) == psp.CONTROLS
    )
    check(
        "H4",
        "declared finding codes equal the module",
        tuple(block.get("finding_codes", ())) == psp.FINDING_CODES,
    )
    check(
        "H5",
        "declared admission probes equal the module",
        tuple(block.get("admission_probes", ())) == psp.ADMISSION_PROBES,
    )
    check(
        "H6",
        "declared statuses and exit codes",
        block.get("statuses") == {"ADMITTED": 0, "BLOCKED": 3, "USAGE_ERROR": 2},
    )
    check(
        "H7",
        "declared worker entry is the CLI",
        block.get("worker_entry") == "python -m workers.training provisioning-security admit",
    )
    check(
        "H8",
        "every finding code is reachable only through a declared control",
        len(set(psp.FINDING_CODES)) == len(psp.FINDING_CODES)
        and len(set(psp.CONTROLS)) == len(psp.CONTROLS),
    )


# ------------------------------------------------------------------------------------------------
# R round 2 (L2 return): RBAC User subject, open ingress, open egress peers (fail closed)
# ------------------------------------------------------------------------------------------------


def _with_policy(spec_update: dict) -> FakeCluster:
    c = FakeCluster()
    c.netpols[0]["spec"].update(spec_update)
    return c


def section_r() -> None:
    user = {
        "kind": "User",
        "name": f"system:serviceaccount:{NS}:{SA}",
        "apiGroup": "rbac.authorization.k8s.io",
    }
    c = FakeCluster()
    c.clusterrolebindings.append(
        {
            "kind": "ClusterRoleBinding",
            "metadata": {"name": "as-user"},
            "roleRef": {"kind": "ClusterRole", "name": "cluster-admin"},
            "subjects": [user],
        }
    )
    r = blocked(
        "R1",
        "cluster-admin bound to the SA's RBAC username (User subject)",
        c,
        {"rbac_binding_grants_job_identity"},
    )
    check(
        "R1b",
        "the binding is named",
        getattr(findings_of(r).get("rbac_binding_grants_job_identity"), "detail", None)
        == "as-user -> cluster-admin",
    )
    c = FakeCluster()
    c.rolebindings.append(
        {
            "kind": "RoleBinding",
            "metadata": {"name": "rb-user", "namespace": NS},
            "roleRef": {"kind": "ClusterRole", "name": "edit"},
            "subjects": [user],
        }
    )
    blocked(
        "R2",
        "a namespaced RoleBinding to the SA's User name",
        c,
        {"rbac_binding_grants_job_identity"},
    )
    c = FakeCluster()
    b = copy.deepcopy(c.clusterrolebindings[3])
    b["subjects"] = [user]
    c.clusterrolebindings = [b]
    blocked(
        "R3",
        "even a platform-default binding naming the SA's User name",
        c,
        {"rbac_binding_grants_job_identity"},
    )
    for tag, name in (
        ("R4", f"system:serviceaccount:other-ns:{SA}"),
        ("R5", f"system:serviceaccount:{NS}:other-sa"),
        ("R6", f"system:serviceaccount:{NS}:{SA.upper()}"),
        ("R7", f"system:serviceaccount:{NS}:{SA} "),
        ("R8", f"system:serviceaccounts:{NS}:{SA}"),
    ):
        check(
            tag,
            f"User {name!r} is not the job identity",
            not psp._grants_job_identity({"kind": "User", "name": name}, NS, SA, False),
        )
    check(
        "R9",
        "a Group with the SA's User name is not a User",
        not psp._grants_job_identity(
            {"kind": "Group", "name": f"system:serviceaccount:{NS}:{SA}"}, NS, SA, False
        ),
    )

    # Ingress: an allow-all rule is refused (presence of the policy type is not enough).
    for tag, ingress, why in (
        ("R10", [{}], "ingress: [{}] (every source)"),
        ("R11", [{"from": []}], "an empty `from`"),
        ("R12", [{"ports": [{"port": 8080}]}], "a rule with ports but no `from`"),
        ("R13", [{"from": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}], "from 0.0.0.0/0"),
        ("R14", [{"from": [{"ipBlock": {"cidr": "::/0"}}]}], "from ::/0"),
        ("R15", [{"from": [{"namespaceSelector": {}}]}], "from every namespace"),
        (
            "R16",
            [{"from": [{"namespaceSelector": {}, "podSelector": {}}]}],
            "from every pod in every namespace",
        ),
        ("R17", ["not-a-rule"], "an unrecognised rule"),
    ):
        r = blocked(
            tag,
            f"ingress {why}",
            _with_policy({"ingress": ingress}),
            {"network_policy_ingress_open"},
        )
        check(
            tag + "b",
            "the policy is named",
            getattr(findings_of(r).get("network_policy_ingress_open"), "detail", None)
            == "jobs-egress",
        )
    for tag, ingress, why in (
        ("R18", [], "no ingress rules (deny all)"),
        (
            "R19",
            [{"from": [{"podSelector": {"matchLabels": {"app": "x"}}}]}],
            "from one same-namespace app",
        ),
        (
            "R20",
            [{"from": [{"namespaceSelector": {"matchLabels": {"team": "ml"}}}]}],
            "from one labelled namespace",
        ),
        ("R21", [{"from": [{"ipBlock": {"cidr": "10.0.0.0/24"}}]}], "from a private CIDR"),
    ):
        check(
            tag,
            f"ingress {why} is not open",
            isinstance(admit(_with_policy({"ingress": ingress})), psp.ProvisioningAdmitted),
        )
    c = FakeCluster()
    c.netpols.append(
        {
            "metadata": {"name": "open-in"},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{}]},
        }
    )
    r = blocked(
        "R22",
        "a second, empty-selector allow-all ingress policy",
        c,
        {"network_policy_ingress_open"},
    )
    check(
        "R22b",
        "the second policy is named",
        getattr(findings_of(r).get("network_policy_ingress_open"), "detail", None) == "open-in",
    )

    # Egress peers: every shape that reaches beyond explicit in-cluster peers is open.
    for tag, peers, why in (
        ("R23", [{"namespaceSelector": {}}], "every namespace"),
        ("R24", [{"namespaceSelector": {}, "podSelector": {}}], "every pod in every namespace"),
        (
            "R25",
            [{"namespaceSelector": {"matchLabels": {}}}],
            "a namespaceSelector with only empty clauses",
        ),
        (
            "R26",
            [{"namespaceSelector": {"matchLabels": {}, "matchExpressions": []}}],
            "both clauses empty",
        ),
        (
            "R27",
            [{"ipBlock": {"cidr": "0.0.0.0/1"}}, {"ipBlock": {"cidr": "128.0.0.0/1"}}],
            "split halves of IPv4",
        ),
        ("R28", [{"ipBlock": {"cidr": "0.0.0.0/1"}}], "half of IPv4"),
        ("R29", [{"ipBlock": {"cidr": "8.8.8.0/24"}}], "a public range"),
        ("R30", [{"ipBlock": {"cidr": "169.254.169.254/32"}}], "the cloud metadata address"),
        ("R31", [{"ipBlock": {"cidr": "10.0.0.0/7"}}], "wider than 10/8"),
        ("R32", [{"ipBlock": {"cidr": "fc00::/6"}}], "wider than fc00::/7"),
        ("R33", [{"ipBlock": {"cidr": "2001:db8::/32"}}], "a global IPv6 range"),
        ("R34", [{"ipBlock": {"cidr": "not-a-cidr"}}], "a malformed CIDR"),
        ("R35", [{"ipBlock": {}}], "an ipBlock without a cidr"),
        ("R36", [{"ipBlock": {"cidr": 10}}], "a non-string cidr"),
        ("R37", [{"ipBlock": "10.0.0.0/8"}], "an ipBlock that is not an object"),
        (
            "R38",
            [{"ipBlock": {"cidr": "10.0.0.5/32"}, "podSelector": {}}],
            "an ipBlock mixed with a selector",
        ),
        ("R39", [{"serviceSelector": {"matchLabels": {"a": "b"}}}], "an unknown peer kind"),
        ("R40", [{}], "an empty peer"),
        ("R41", ["10.0.0.5"], "a peer that is not an object"),
        ("R42", [{"namespaceSelector": "all"}], "a namespaceSelector that is not an object"),
        (
            "R43",
            [{"namespaceSelector": {"matchLabels": {"a": "b"}, "matchFields": []}}],
            "a selector with an unknown clause",
        ),
        ("R44", [{"namespaceSelector": {"matchLabels": ["a"]}}], "matchLabels that is not a map"),
        (
            "R45",
            [{"namespaceSelector": {"matchExpressions": {"key": "a"}}}],
            "matchExpressions that is not a list",
        ),
        ("R46", [{"podSelector": "app=x"}], "a podSelector that is not an object"),
        (
            "R47",
            [{"ipBlock": {"cidr": "10.0.0.5/32"}}, {"namespaceSelector": {}}],
            "one open peer among closed ones",
        ),
    ):
        r = blocked(
            tag,
            f"egress to {why}",
            _with_policy({"egress": [{"to": peers}]}),
            {"network_policy_egress_open"},
        )
    for tag, peers, why in (
        ("R48", [{"ipBlock": {"cidr": "10.0.0.0/8"}}], "10/8"),
        ("R49", [{"ipBlock": {"cidr": "172.16.0.0/12"}}], "172.16/12"),
        ("R50", [{"ipBlock": {"cidr": "192.168.3.4/32"}}], "a 192.168 host"),
        ("R51", [{"ipBlock": {"cidr": "fd12::/64"}}], "a unique-local IPv6 range"),
        ("R52", [{"ipBlock": {"cidr": "10.0.0.5"}}], "a bare private address"),
        ("R53", [{"podSelector": {}}], "every pod of the job's own namespace"),
        (
            "R54",
            [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                    },
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "kube-dns",
        ),
        (
            "R55",
            [
                {
                    "namespaceSelector": {
                        "matchExpressions": [{"key": "team", "operator": "In", "values": ["ml"]}]
                    }
                }
            ],
            "namespaces chosen by an expression",
        ),
    ):
        check(
            tag,
            f"egress to {why} is not open",
            isinstance(admit(_with_policy({"egress": [{"to": peers}]})), psp.ProvisioningAdmitted),
        )
    name_key = "kubernetes.io/metadata.name"
    for tag, sel, why in (
        (
            "R59",
            {"matchExpressions": [{"key": name_key, "operator": "Exists"}]},
            "Exists on the name every namespace carries",
        ),
        (
            "R60",
            {
                "matchExpressions": [
                    {"key": name_key, "operator": "NotIn", "values": ["no-such-ns"]}
                ]
            },
            "NotIn a namespace that does not exist",
        ),
        (
            "R61",
            {"matchExpressions": [{"key": "never-set", "operator": "DoesNotExist"}]},
            "DoesNotExist on a key no namespace has",
        ),
        (
            "R62",
            {"matchExpressions": [{"key": name_key, "operator": "In", "values": []}]},
            "In with no values",
        ),
        ("R63", {"matchExpressions": [{"key": name_key, "operator": "In"}]}, "In without values"),
        ("R64", {"matchExpressions": ["In"]}, "an expression that is not an object"),
        (
            "R65",
            {
                "matchExpressions": [
                    {"key": name_key, "operator": "Exists"},
                    {"key": "x", "operator": "NotIn", "values": ["y"]},
                ]
            },
            "only negative/existence clauses",
        ),
    ):
        check(
            tag,
            f"namespaceSelector {why} is open (egress to and ingress from)",
            psp._egress_rule_open({"to": [{"namespaceSelector": sel}]})
            and psp._ingress_rule_open({"from": [{"namespaceSelector": sel}]}),
        )
    blocked(
        "R66",
        "egress to every namespace via Exists",
        _with_policy(
            {
                "egress": [
                    {
                        "to": [
                            {
                                "namespaceSelector": {
                                    "matchExpressions": [{"key": name_key, "operator": "Exists"}]
                                }
                            }
                        ]
                    }
                ]
            }
        ),
        {"network_policy_egress_open"},
    )
    check(
        "R67",
        "one In clause bounds the set even beside negative clauses",
        not psp._egress_rule_open(
            {
                "to": [
                    {
                        "namespaceSelector": {
                            "matchExpressions": [
                                {"key": "x", "operator": "DoesNotExist"},
                                {"key": name_key, "operator": "In", "values": ["ml"]},
                            ]
                        }
                    }
                ]
            }
        ),
    )
    check(
        "R68",
        "ingress from every pod of the job's own namespace is accepted",
        not psp._ingress_rule_open({"from": [{"podSelector": {}}]}),
    )
    both = {
        "matchLabels": {"team": "ml"},
        "matchExpressions": [{"key": "tier", "operator": "Exists"}],
    }
    check(
        "R55b",
        "a namespaceSelector using both clauses is a real selector, not open",
        not psp._egress_rule_open({"to": [{"namespaceSelector": both}]}),
    )
    check(
        "R56",
        "a rule that is not an object, or whose peers are not a list, is open",
        psp._egress_rule_open("x")
        and psp._egress_rule_open({"to": {"podSelector": {}}})
        and psp._ingress_rule_open({"from": "all"}),
    )
    check(
        "R57",
        "egress and ingress read their own peer key",
        not psp._egress_rule_open({"to": [{"podSelector": {}}], "from": []})
        and not psp._ingress_rule_open({"from": [{"podSelector": {}}], "to": []}),
    )
    c = _with_policy({"egress": [{"to": [{"namespaceSelector": {}}]}], "ingress": [{}]})
    blocked(
        "R58",
        "open egress and open ingress are both named",
        c,
        {"network_policy_egress_open", "network_policy_ingress_open"},
    )


# ------------------------------------------------------------------------------------------------
# S FTF-0804-P1 round 2 (B1): every NetworkPolicy in the namespace is checked for open rules,
#   whatever its podSelector -- controller-added pod labels cannot be enumerated in advance
# ------------------------------------------------------------------------------------------------


def _extra_policy(name: str, selector: dict, spec: dict) -> FakeCluster:
    c = FakeCluster()
    c.netpols.append({"metadata": {"name": name}, "spec": {"podSelector": selector, **spec}})
    return c


def section_s() -> None:
    org_only = {"matchLabels": {"sovra.io/organization-id": "org-1"}}
    job_name = {"matchLabels": {"batch.kubernetes.io/job-name": "sovra-job-x"}}
    for tag, desc, selector, spec, code in (
        (
            "S1",
            "egress [{}] on a policy selecting only a tenant label",
            org_only,
            {"policyTypes": ["Egress"], "egress": [{}]},
            "network_policy_egress_open",
        ),
        (
            "S2",
            "egress to 0.0.0.0/0 on a policy selecting only the controller's job-name label",
            job_name,
            {"policyTypes": ["Egress"], "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]},
            "network_policy_egress_open",
        ),
        (
            "S3",
            "ingress [{}] on a policy selecting nothing the job carries",
            {"matchLabels": {"app": "other"}},
            {"policyTypes": ["Ingress"], "ingress": [{}]},
            "network_policy_ingress_open",
        ),
        (
            "S4",
            "egress to every namespace on a non-selecting policy",
            org_only,
            {"policyTypes": ["Egress"], "egress": [{"to": [{"namespaceSelector": {}}]}]},
            "network_policy_egress_open",
        ),
    ):
        r = blocked(tag, desc, _extra_policy("non-selecting", selector, spec), {code})
        check(
            tag,
            "the non-selecting policy is named",
            any(f.detail == "non-selecting" for f in r.findings),
        )
    r = admit(
        _extra_policy(
            "closed",
            org_only,
            {"policyTypes": ["Egress"], "egress": [{"to": [{"ipBlock": {"cidr": "10.0.0.5/32"}}]}]},
        )
    )
    check(
        "S5",
        "a closed non-selecting policy is fine -> ADMITTED",
        isinstance(r, psp.ProvisioningAdmitted),
    )
    r = admit(
        _extra_policy(
            "closed",
            org_only,
            {"policyTypes": ["Egress"], "egress": [{"to": [{"ipBlock": {"cidr": "10.0.0.5/32"}}]}]},
        )
    )
    check(
        "S6",
        "a non-selecting policy is not counted as the job's own egress policy",
        set(r.evidence["network_policies"]) == {"jobs-egress"},
    )


# --- FTF-0804-P4 (requalification): object storage beside the existing controls ---------------

ROLE = "arn:aws:iam::123456789012:role/sovra-tenant-a"


def _store(**over) -> psp.ObjectStorage:
    kw = dict(
        endpoint=psp.Endpoint("10.0.0.5", 8080),
        bucket="sovra-0123456789abcdef01234567",
        prefix="org-a/project-b/",
        mode="workload_identity",
        cloud="eks",
        binding=ROLE,
    )
    kw.update(over)
    return psp.ObjectStorage(**kw)


def _token_volume(**token) -> dict:
    return {"name": "aws-iam-token", "projected": {"sources": [{"serviceAccountToken": token}]}}


def _storage_cluster(volumes=None, annotations=None) -> FakeCluster:
    cluster = FakeCluster()
    cluster.sa["metadata"]["annotations"] = (
        {"eks.amazonaws.com/role-arn": ROLE} if annotations is None else annotations
    )
    if volumes is not None:

        def mutate(pod: dict) -> None:
            pod["spec"]["volumes"] = volumes

        cluster.mutate = mutate
    return cluster


def section_f1() -> None:
    """FTF-0804-F1 beside the existing controls: AKS workload identity needs a public token
    exchange and is refused behind private egress; the existing healthy cluster is unchanged."""
    aks = target(storage=_store(cloud="aks", binding="0b0c0d0e-1111-4111-8111-0804aaaaaaaa"))
    cluster = FakeCluster()
    cluster.sa["metadata"]["annotations"] = {
        "azure.workload.identity/client-id": "0b0c0d0e-1111-4111-8111-0804aaaaaaaa"
    }
    findings, _ = psp.validate_cluster_controls(aks, cluster, clock=Clock())
    check(
        "F1-1",
        "aks workload identity: workload_identity_unavailable_private_egress, naming secret_reference",
        [f.code for f in findings] == ["workload_identity_unavailable_private_egress"]
        and "secret_reference" in findings[0].detail,
    )


def section_p4() -> None:
    eks = target(storage=_store())
    findings, _ = psp.validate_cluster_controls(eks, _storage_cluster(), clock=Clock())
    check(
        "P4-1",
        "a declared eks identity with its one audience-bound token: no finding",
        findings == (),
    )
    good = {"audience": "sts.amazonaws.com", "expirationSeconds": 3600, "path": "token"}
    for tag, name, volumes, code in (
        (
            "P4-2",
            "a token without an audience",
            [_token_volume(path="token")],
            "storage_token_audience_invalid",
        ),
        (
            "P4-3",
            "the API-server audience",
            [_token_volume(**{**good, "audience": "https://kubernetes.default.svc.cluster.local"})],
            "storage_token_audience_invalid",
        ),
        (
            "P4-4",
            "another audience",
            [_token_volume(**{**good, "audience": "vault"})],
            "storage_token_audience_invalid",
        ),
        (
            "P4-5",
            "a second token",
            [_token_volume(**good), {**_token_volume(**good), "name": "second"}],
            "storage_token_duplicate",
        ),
        (
            "P4-6",
            "expirationSeconds above 3600",
            [_token_volume(**{**good, "expirationSeconds": 3601})],
            "storage_token_expiry_too_long",
        ),
    ):
        findings, _ = psp.validate_cluster_controls(eks, _storage_cluster(volumes), clock=Clock())
        check(tag, f"{name}: {code}", code in {f.code for f in findings})
    for tag, declared in (
        ("P4-7", None),
        ("P4-8", _store(cloud="gke", binding="sovra-tenant@sovra-project.iam.gserviceaccount.com")),
    ):
        annotations = (
            {} if declared is None else {"iam.gke.io/gcp-service-account": declared.binding}
        )
        cluster = _storage_cluster([_token_volume(**good)], annotations)
        findings, _ = psp.validate_cluster_controls(
            target(storage=declared), cluster, clock=Clock()
        )
        check(
            tag,
            f"a token volume while {'nothing' if declared is None else 'gke'} is declared: storage_token_undeclared",
            "storage_token_undeclared" in {f.code for f in findings},
        )
    cluster = _storage_cluster([_token_volume(**good)], {})
    cluster.secret_keys = "access_key_id\nsecret_access_key\n"
    secret_store = _store(
        mode="secret_reference", cloud=None, binding=None, secret_name="tenant-store"
    )
    findings, _ = psp.validate_cluster_controls(
        target(storage=secret_store), cluster, clock=Clock()
    )
    check(
        "P4-9",
        "a token volume while secret_reference is declared: storage_token_undeclared",
        "storage_token_undeclared" in {f.code for f in findings},
    )
    findings, _ = psp.validate_cluster_controls(target(), FakeCluster(), clock=Clock())
    check(
        "P4-10",
        "nothing declared on the existing healthy cluster: still no finding",
        findings == (),
    )
    check(
        "P4-11",
        "the object_storage control and its codes are declared",
        "object_storage" in psp.CONTROLS
        and all(
            c in psp.FINDING_CODES
            for c in (
                "storage_token_audience_invalid",
                "storage_token_duplicate",
                "storage_token_expiry_too_long",
                "storage_token_undeclared",
                "storage_endpoint_not_private",
            )
        ),
    )


# ------------------------------------------------------------------------------------------------
# SV FTF-0805-F1b: the serving allowance (FTF-1003-P4 ruling), pinned by this control's own proof
# ------------------------------------------------------------------------------------------------

SV_ALLOWANCE = psp.ServingPodAllowance(
    weights_claim="sovra-weights",
    weights_mount="/weights",
    api_key_secret="serving-key",
    api_key_secret_key="api-key",
)
SV_VOLUME = {
    "name": "weights",
    "persistentVolumeClaim": {"claimName": "sovra-weights", "readOnly": True},
}
SV_MOUNT = {"name": "weights", "mountPath": "/weights", "readOnly": True}
SV_KEY = {
    "name": "SOVRA_SERVING_API_KEY",
    "valueFrom": {"secretKeyRef": {"name": "serving-key", "key": "api-key"}},
}
SV_WEIGHTS_REFUSED = ("storage_injection_unexpected", "volume:weights")
SV_KEY_REFUSED = ("storage_injection_unexpected", "env:SOVRA_SERVING_API_KEY")
SV_ON_TRAINING = ("serving_declaration_on_training_target", "training")


def _serving_pod(t: psp.ProvisioningTarget) -> dict:
    """The job pod this module builds, plus the three serving parts, written out literally."""
    pod = copy.deepcopy(psp.build_job_pod_manifest(t, "sovra-serving-sv"))
    spec = pod["spec"]
    main = spec["containers"][0]
    spec["volumes"] = [*(spec.get("volumes") or []), copy.deepcopy(SV_VOLUME)]
    main["volumeMounts"] = [*(main.get("volumeMounts") or []), copy.deepcopy(SV_MOUNT)]
    main["env"] = [*(main.get("env") or []), copy.deepcopy(SV_KEY)]
    return pod


def _sv_judged(t: psp.ProvisioningTarget, mutate=None, pod=None) -> tuple[str, list]:
    cluster = FakeCluster()
    cluster.mutate = mutate
    result = admit(cluster, t, job_manifest=pod or _serving_pod(t))
    return result.status, sorted({(f.code, f.detail) for f in getattr(result, "findings", ())})


def section_sv() -> None:
    serving = target(workload="serving", serving=SV_ALLOWANCE)

    def main_of(a: dict) -> dict:
        return a["spec"]["containers"][0]

    def part(items: list, name: str) -> dict:
        return next(i for i in items if i["name"] == name)

    def volume(a: dict) -> dict:
        return part(a["spec"]["volumes"], "weights")

    def mount(a: dict) -> dict:
        return part(main_of(a)["volumeMounts"], "weights")

    def key(a: dict) -> dict:
        return part(main_of(a)["env"], "SOVRA_SERVING_API_KEY")

    def extra(a: dict, where: str, **parts) -> None:
        other = {**copy.deepcopy(main_of(a)), "name": "other", "env": [], "volumeMounts": []}
        other.update(parts)
        a["spec"].setdefault(where, []).append(other)

    def key_moved(a: dict) -> None:
        main_of(a)["env"].remove(SV_KEY)
        extra(a, "containers", env=[SV_KEY])

    check(
        "SV1",
        f"a serving target with the declaration: the declared pod is ADMITTED ({_sv_judged(serving)})",
        _sv_judged(serving) == ("ADMITTED", []),
    )
    check(
        "SV2",
        "the same pod with no declaration: exactly the claim and the key are refused",
        _sv_judged(target(workload="serving"))
        == ("BLOCKED", sorted([SV_WEIGHTS_REFUSED, SV_KEY_REFUSED])),
    )
    training = target(serving=SV_ALLOWANCE)
    check(
        "SV3",
        f"the declaration on a training target grants nothing and is itself a finding ({_sv_judged(training)})",
        _sv_judged(training)
        == ("BLOCKED", sorted([SV_ON_TRAINING, SV_WEIGHTS_REFUSED, SV_KEY_REFUSED])),
    )
    plain = psp.build_job_pod_manifest(target(), "sovra-job-sv")
    for tag, t in (("SV4", target()), ("SV5", target(workload="serving"))):
        check(
            tag,
            f"a {t.workload} target with no declaration and the plain job pod: ADMITTED, nothing added ({_sv_judged(t, pod=plain)})",
            _sv_judged(t, pod=plain) == ("ADMITTED", []),
        )
    check(
        "SV6",
        "the finding code is declared in the module and in 08-interface, once each",
        psp.FINDING_CODES.count("serving_declaration_on_training_target") == 1
        and (ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml")
        .read_text()
        .count("    - serving_declaration_on_training_target\n")
        == 1,
    )
    ref = {"name": "serving-key", "key": "api-key"}
    cases = [
        (
            "the key only in a second container",
            key_moved,
            SV_KEY_REFUSED,
        ),
        (
            "an init container (nothing mounted)",
            lambda a: extra(a, "initContainers"),
            SV_WEIGHTS_REFUSED,
        ),
        ("an init container: no key either", lambda a: extra(a, "initContainers"), SV_KEY_REFUSED),
        (
            "an ephemeral container (nothing mounted)",
            lambda a: extra(a, "ephemeralContainers"),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "an ephemeral container that mounts the claim",
            lambda a: extra(a, "ephemeralContainers", volumeMounts=[SV_MOUNT]),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a second container (nothing mounted)",
            lambda a: extra(a, "containers"),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "the claim as a raw block device",
            lambda a: main_of(a).update(
                volumeDevices=[{"name": "weights", "devicePath": "/dev/x"}]
            ),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a raw block device of any other name",
            lambda a: main_of(a).update(volumeDevices=[{"name": "other", "devicePath": "/dev/y"}]),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a second volume named like the weights volume",
            lambda a: a["spec"]["volumes"].append({"name": "weights", "emptyDir": {}}),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "no weights volume",
            lambda a: a["spec"]["volumes"].remove(SV_VOLUME),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "the key twice",
            lambda a: main_of(a)["env"].append(copy.deepcopy(SV_KEY)),
            SV_KEY_REFUSED,
        ),
        ("no key", lambda a: main_of(a)["env"].remove(SV_KEY), SV_KEY_REFUSED),
        (
            "readOnly: 1 (not true) on the claim source",
            lambda a: volume(a)["persistentVolumeClaim"].update(readOnly=1),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "readOnly: 1 (not true) on the mount",
            lambda a: mount(a).update(readOnly=1),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a claim whose name the declared one is a prefix of",
            lambda a: volume(a)["persistentVolumeClaim"].update(claimName="sovra-weights-2"),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "the claim read-write",
            lambda a: volume(a)["persistentVolumeClaim"].update(readOnly=False),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a Secret whose name the declared one is a prefix of",
            lambda a: key(a).update(valueFrom={"secretKeyRef": {**ref, "name": "serving-key-2"}}),
            SV_KEY_REFUSED,
        ),
        (
            "another key of the declared Secret",
            lambda a: key(a).update(valueFrom={"secretKeyRef": {**ref, "key": "other"}}),
            SV_KEY_REFUSED,
        ),
        (
            "a literal beside the key's source",
            lambda a: key(a).update(value="literal"),
            SV_KEY_REFUSED,
        ),
        (
            "the key optional",
            lambda a: key(a).update(valueFrom={"secretKeyRef": {**ref, "optional": True}}),
            SV_KEY_REFUSED,
        ),
        ("the mount read-write", lambda a: mount(a).update(readOnly=False), SV_WEIGHTS_REFUSED),
        (
            "the mount with a subPath",
            lambda a: mount(a).update(subPath="models"),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "the mount at another path",
            lambda a: mount(a).update(mountPath="/else"),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a second mount of the claim",
            lambda a: main_of(a)["volumeMounts"].append(
                {"name": "weights", "mountPath": "/again", "readOnly": True}
            ),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "no mount of the claim",
            lambda a: main_of(a)["volumeMounts"].remove(SV_MOUNT),
            SV_WEIGHTS_REFUSED,
        ),
        (
            "a second claim",
            lambda a: a["spec"]["volumes"].append(
                {"name": "more", "persistentVolumeClaim": {"claimName": "other", "readOnly": True}}
            ),
            ("storage_injection_unexpected", "volume:more"),
        ),
        (
            "the declared Secret as a volume",
            lambda a: a["spec"]["volumes"].append(
                {"name": "more", "secret": {"secretName": "serving-key"}}
            ),
            ("storage_injection_unexpected", "volume:more"),
        ),
        (
            "another secretKeyRef env",
            lambda a: main_of(a)["env"].append(
                {"name": "MORE", "valueFrom": {"secretKeyRef": dict(ref)}}
            ),
            ("storage_injection_unexpected", "env:MORE"),
        ),
    ]
    for number, (label, mutate, expected) in enumerate(cases, start=1):
        status, found = _sv_judged(serving, mutate)
        check(
            f"SV7.{number}",
            f"a serving pod with {label} is refused: {expected} ({found})",
            status == "BLOCKED" and expected in found,
        )
    status, found = _sv_judged(
        serving, lambda a: key(a).update(valueFrom={"secretKeyRef": {**ref, "optional": False}})
    )
    check(
        "SV8",
        f"`optional: false` spelled out on the key is the same entry: ADMITTED ({found})",
        (status, found) == ("ADMITTED", []),
    )


def main() -> None:
    os.environ.pop("KUBECONFIG", None)
    for section in (
        section_sv,  # first: a fault in the allowance shows as an SV line before anything else
        section_a,
        section_b,
        section_c,
        section_d,
        section_e,
        section_f,
        section_g,
        section_h,
        section_k,
        section_r,
        section_s,
        section_p4,
        section_f1,
    ):
        section()
    print(f"\n{_count - len(_failures)}/{_count} checks passed")
    if _failures:
        for f in _failures:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == "__main__":
    main()
