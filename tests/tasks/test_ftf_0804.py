#!/usr/bin/env python3
# mypy: disable-error-code="func-returns-value,arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,operator,dict-item,list-item"
# ruff: noqa: E501
"""FTF-0804-P1 negative-test proof (no cluster): `workers/training/byoc_kubernetes_provider.py`
and its wired caller (`python -m workers.training byoc-kubernetes submit|status|logs|cancel`).

The real cluster half is `tests/integration/test_ftf_0804_byoc_kubernetes.py` (CI job
`byoc-kubernetes-integration`, a real kind + Calico cluster). Here a scripted `kubectl` double
answers like the API server does (JSON objects, NotFound / AlreadyExists worded as kubectl words
them, label selectors applied), so every branch is reachable:

A  request and constructor validation (digest image, bounded command and resources, UUID scope)
B  submit: namespace tenant check, admission FIRST, Job built from the admitted pod spec, labels,
   annotations, quotas, scratch volume, no Job when admission is BLOCKED / not configured
C  submit replay and conflict (same holder: same fingerprint replays, different one refused,
   another tenant's labels refused, a create race replays), GPU capacity BLOCKED_EXTERNAL,
   every unreadable cluster answer BLOCKED (never success)
D  status: every Job condition mapped, cross-tenant and unknown ids are job_not_found, two
   jobs under one lease and unreadable counts are job_state_unknown
E  logs: newest pod, not-started, bounded and truncated, limit validation, API errors
F  cancel: foreground delete, verified absence, leftovers / errors are termination_unverified
G  the CLI: exit codes 0 / 3 / 2, JSON output, --evidence-out, usage errors
H  the 08 contract block equals the module constants
I  the pod handed to admission passes FTF-0805's REAL admit_provisioning (its scripted cluster)
R  P3a estimate: FTF-0806's estimator on the live GPU node pool (GPU Feature Discovery labels),
   the provider-neutral DeviceDescriptor, unknown facts, heterogeneous pools, every BLOCKED path,
   the 08-domain ByocComputeEstimate, and the `byoc-kubernetes estimate` CLI

Run: `uv run python3 tests/tasks/test_ftf_0804.py`
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import importlib.util
import io
import json
import os
import re
import secrets
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.byoc_kubernetes_provider as bk  # noqa: E402
import workers.training.local_nvidia_provider as lp  # noqa: E402

ORIGINAL_JOB_LEASES = worker.BYOC_JOB_LEASES
ORIGINAL_IDENTITY_KEY = worker.BYOC_IDENTITY_KEY
# The job identity signing key the tests sign with (the real one comes from the secret manager).
IDENTITY_KEY = bytes(range(32))
import collectors_guard  # noqa: E402  (FTF-TESTXMOD-F1)
import workers.training.provisioning_security_policies as psp  # noqa: E402
import yaml  # noqa: E402

_failures: list[str] = []
_count = 0


def check(tag: str, description: str, condition: object) -> None:
    global _count
    _count += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {tag}: {description}")
    if not condition:
        _failures.append(f"{tag}: {description}")


ORG = "11111111-1111-4111-8111-111111111111"
PROJ = "22222222-2222-4222-8222-222222222222"
OTHER_ORG = "33333333-3333-4333-8333-333333333333"
OTHER_PROJ = "44444444-4444-4444-8444-444444444444"
NS = "sovra-jobs"
SA = "sovra-job"
JOB_LABELS = {"app": "sovra-training-job"}
IMG = "registry.local/sovra/train@sha256:" + "a" * 64
PROBE_IMG = "busybox@sha256:" + "b" * 64
R = psp.KubectlResult


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


def request(**over) -> bk.KubernetesJobRequest:
    kw = dict(
        holder_ref="job-ref-1",
        image=IMG,
        command=("python", "-m", "train"),
        cpu_millicores=500,
        memory_mib=256,
        ephemeral_storage_mib=128,
        gpu_count=0,
        active_deadline_seconds=600,
    )
    kw.update(over)
    return bk.KubernetesJobRequest(**kw)


def policy(**over) -> bk.AdmissionPolicy:
    kw = dict(
        service_account=SA,
        job_labels=dict(JOB_LABELS),
        probe_image=PROBE_IMG,
        allowed_egress=psp.Endpoint("10.0.0.5", 8080),
        denied_egress=psp.Endpoint("10.0.0.6", 8080),
    )
    kw.update(over)
    return bk.AdmissionPolicy(**kw)


def _selector_match(selector: str, labels: dict) -> bool:
    for term in selector.split(","):
        k, _, v = term.partition("=")
        if labels.get(k) != v:
            return False
    return True


class FakeK8s:
    """A scripted kubectl for the Job half. Defaults: a namespace assigned to ORG/PROJ, one ready
    CPU node, no jobs."""

    def __init__(self) -> None:
        self.namespace: dict | None = {
            "metadata": {
                "name": NS,
                "uid": "ns-uid-1",
                "labels": {
                    bk.ORGANIZATION_LABEL: ORG,
                    bk.PROJECT_LABEL: PROJ,
                    "pod-security.kubernetes.io/enforce": "restricted",
                },
            }
        }
        self.jobs: dict[str, dict] = {}
        self.pods: list[dict] = []
        self.nodes: list[dict] = [node(gpus=None)]
        self.daemonsets: list[dict] = []
        # None: every DaemonSet has a Ready pod on every GPU node (a healthy plugin rollout).
        self.plugin_pods: list[dict] | None = None
        self.fail: dict[str, R] = {}
        self.ignore_selector = False
        self.logs: dict[str, str] = {}
        self.delete_keeps = False
        self.create_stdout: str | None = None
        self.race: dict | None = None
        self.create_mutate = None  # a Job-level mutating webhook: changes the stored Job
        self.calls: list[tuple] = []
        self.uid = 0

    def _plugin_pods(self) -> list[dict]:
        if self.plugin_pods is not None:
            return self.plugin_pods
        gpu_nodes = [
            n["metadata"]["name"]
            for n in self.nodes
            if isinstance(n, dict)
            and isinstance(n.get("status"), dict)
            and n["status"].get("allocatable", {}).get(psp.GPU_RESOURCE) not in (None, "0")
        ]
        return [
            plugin_pod(name, ds, ready="True" if ds["status"].get("numberReady") else "False")
            for ds in self.daemonsets
            if isinstance(ds, dict) and "selector" in ds.get("spec", {})
            for name in gpu_nodes
        ]

    def _items(self, items: list[dict], selector: str | None) -> R:
        if selector and not self.ignore_selector:
            items = [i for i in items if _selector_match(selector, i["metadata"].get("labels", {}))]
        return R(0, json.dumps({"items": items}), "")

    def __call__(self, args, *, stdin=None, timeout=60.0):
        args = list(args)
        self.calls.append((tuple(args), stdin, timeout))
        if args[:1] == ["version"]:
            if "version" in self.fail:
                return self.fail["version"]
            return R(0, json.dumps({"serverVersion": {"gitVersion": "v1.31.2"}}), "")
        verb = next(a for a in args if a in ("get", "create", "logs", "delete"))
        what = args[args.index(verb) + 1] if verb != "create" else "create"
        key = what if verb == "get" else verb
        if key in self.fail:
            return self.fail[key]
        if verb == "get":
            selector = args[args.index("-l") + 1] if "-l" in args else None
            if what == "namespace" and args[args.index("namespace") + 1] == "kube-system":
                if "kube-system" in self.fail:
                    return self.fail["kube-system"]
                return R(0, json.dumps({"metadata": {"name": "kube-system", "uid": "ks-uid"}}), "")
            if what == "namespace":
                obj = self.namespace if args[args.index("namespace") + 1] == NS else None
                if obj is None:
                    return R(1, "", 'Error from server (NotFound): namespaces "x" not found')
                return R(0, json.dumps(obj), "")
            if what == "job":
                name = args[args.index("job") + 1]
                if name not in self.jobs:
                    return R(1, "", f'Error from server (NotFound): jobs.batch "{name}" not found')
                return R(0, json.dumps(self.jobs[name]), "")
            if what == "jobs":
                return self._items(list(self.jobs.values()), selector)
            if what == "pods" and "-n" in args and args[args.index("-n") + 1] == "kube-system":
                return self._items(self._plugin_pods(), selector)
            if what == "pods":
                return self._items(self.pods, selector)
            if what == "nodes":
                return R(0, json.dumps({"items": self.nodes}), "")
            if what == "daemonsets":
                return R(0, json.dumps({"items": self.daemonsets}), "")
            raise AssertionError(args)
        if verb == "create":
            job = json.loads(stdin)
            name = job["metadata"]["name"]
            if self.race is not None:
                self.jobs[name] = self.race
                return R(
                    1, "", f'Error from server (AlreadyExists): jobs.batch "{name}" already exists'
                )
            self.uid += 1
            job["metadata"]["uid"] = f"job-uid-{self.uid}"
            # Like the real API server: the Job controller's selector labels go on the template.
            for key, field in bk._CONTROLLER_LABELS.items():
                job["spec"]["template"]["metadata"]["labels"][key] = job["metadata"][field]
            job["spec"]["selector"] = {
                "matchLabels": {"batch.kubernetes.io/controller-uid": job["metadata"]["uid"]}
            }
            if self.create_mutate is not None:
                self.create_mutate(job)
            job["metadata"]["creationTimestamp"] = "2026-12-01T12:00:00Z"
            self.jobs[name] = job
            return R(
                0, self.create_stdout if self.create_stdout is not None else json.dumps(job), ""
            )
        if verb == "logs":
            pod = args[args.index("logs") + 1]
            limit = int(next(a for a in args if a.startswith("--limit-bytes=")).split("=")[1])
            return R(0, self.logs.get(pod, "")[:limit], "")
        if verb == "delete":
            name = args[args.index("job") + 1]
            if name not in self.jobs:
                return R(1, "", f'Error from server (NotFound): jobs.batch "{name}" not found')
            if not self.delete_keeps:
                job = self.jobs.pop(name)
                lease = job["metadata"]["labels"][bk.LEASE_LABEL]
                self.pods = [
                    p for p in self.pods if p["metadata"]["labels"].get(bk.LEASE_LABEL) != lease
                ]
            return R(0, f'job.batch "{name}" deleted', "")
        raise AssertionError(args)


def node(
    gpus: str | None,
    ready: str = "True",
    unschedulable: bool = False,
    name: str = "n",
    taints: list | None = None,
    product: str | None = None,
    memory: str | None = None,
) -> dict:
    alloc = {"cpu": "4", "memory": "8Gi"}
    if gpus is not None:
        alloc[psp.GPU_RESOURCE] = gpus
    spec: dict = {"unschedulable": True} if unschedulable else {}
    if taints is not None:
        spec["taints"] = taints
    metadata: dict = {"name": name}
    if product is not None:
        metadata["labels"] = {"nvidia.com/gpu.product": product}
    if memory is not None:
        metadata.setdefault("labels", {})["nvidia.com/gpu.memory"] = memory
    return {
        "metadata": metadata,
        "spec": spec,
        "status": {"allocatable": alloc, "conditions": [{"type": "Ready", "status": ready}]},
    }


PLUGIN_IMAGE = "nvcr.io/nvidia/k8s-device-plugin:v0.17.0"


def plugin(ready: int = 1, image: str = PLUGIN_IMAGE, name: str = "nvidia-device-plugin") -> dict:
    return {
        "metadata": {"namespace": "kube-system", "name": name, "uid": f"ds-uid-{name}"},
        "spec": {
            "selector": {"matchLabels": {"name": name}},
            "template": {"spec": {"containers": [{"name": "p", "image": image}]}},
        },
        "status": {"desiredNumberScheduled": 1, "numberReady": ready},
    }


def plugin_pod(
    node_name: str,
    ds: dict | None = None,
    ready: str = "True",
    image: str | None = None,
    owner_uid: str | None = None,
    kind: str = "DaemonSet",
    controller: bool = True,
) -> dict:
    """A pod of a device-plugin DaemonSet as the API server lists it."""
    ds = ds or plugin()
    return {
        "metadata": {
            "name": f"{ds['metadata']['name']}-{node_name}",
            "labels": dict(ds["spec"]["selector"]["matchLabels"]),
            "ownerReferences": [
                {
                    "kind": kind,
                    "uid": ds["metadata"]["uid"] if owner_uid is None else owner_uid,
                    "controller": controller,
                }
            ],
        },
        "spec": {
            "nodeName": node_name,
            "containers": [
                {
                    "name": "p",
                    "image": image or ds["spec"]["template"]["spec"]["containers"][0]["image"],
                }
            ],
        },
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": ready}]},
    }


def gpu_cluster(gpus: str = "2", **node_kw) -> FakeK8s:
    k = FakeK8s()
    k.nodes = [node(gpus, name="gpu-1", **node_kw)]
    k.daemonsets = [plugin()]
    return k


class Admit:
    """Records what the provider handed to admission and answers ADMITTED or BLOCKED."""

    def __init__(self, admitted: bool = True, during=None, evidence=None, mutate=None) -> None:
        self.admitted = admitted
        self.mutate = mutate  # a mutating webhook: changes the object the API server returns
        self.during = during  # something that happens to the cluster while admission runs
        self.evidence = evidence
        self.calls: list[tuple] = []

    def __call__(self, target, kubectl, *, job_manifest=None, clock=None):
        self.calls.append((target, kubectl, job_manifest, clock))
        if self.during is not None:
            self.during()
        evidence = self.evidence or {
            "job_pod_admitted_digest": "d" * 64,
            "probe_run_id": "run1",
            "namespace": {"uid": "ns-uid-1"},
        }
        if self.admitted:
            returned = copy.deepcopy(job_manifest)
            if self.mutate is not None:
                self.mutate(returned)
            return psp.ProvisioningAdmitted("ADMITTED", target.namespace, returned, evidence)
        finding = psp.ControlFinding(
            "egress_probe", "egress_probe_escaped", "violated", "10.0.0.6:8080"
        )
        return psp.ProvisioningBlocked("BLOCKED", target.namespace, (finding,), evidence)


class JobLeases:
    """The FTF-0803-P2 store's byoc_kubernetes half as a double: one active lease per holder
    (replay for the same Job, holder_conflict for another), epochs from one counter."""

    def __init__(self, fail=None, release_fails=None) -> None:
        self.rows: dict[str, bk.JobLeaseRow] = {}
        self.epoch = 100
        self.fail = fail
        self.release_fails = release_fails
        self.calls: list[tuple] = []

    def acquire(self, holder_ref, resource_id, scope_digest=None):
        self.calls.append(("acquire", holder_ref, resource_id))
        if self.fail is not None:
            raise self.fail
        for row in self.rows.values():
            if row.holder_ref == holder_ref and row.state == "active":
                if row.resource_id != resource_id:
                    raise lp.LeaseStoreRefused("holder_conflict")
                return row, True
        self.epoch += 1
        row = bk.JobLeaseRow(
            str(uuid.uuid4()), holder_ref, resource_id, "active", self.epoch, scope_digest
        )
        self.rows[row.lease_record_id] = row
        return row, False

    def get(self, lease_record_id):
        self.calls.append(("get", lease_record_id))
        row = self.rows.get(str(lease_record_id))
        if row is None:
            raise lp.LeaseStoreRefused("lease_not_found")
        return row

    def find(self, resource_id):
        # FTF-0808-P2-F1: the newest lease of one Job (the store orders by fencing epoch).
        self.calls.append(("find", resource_id))
        found = [row for row in self.rows.values() if row.resource_id == resource_id]
        return found[-1] if found else None

    def release(self, lease_record_id, *, holder_ref, fencing_epoch):
        # FTF-0802-F1: a release names the holder and epoch it holds, as the SQL store does.
        self.calls.append(("release", lease_record_id))
        if self.release_fails is not None:
            raise self.release_fails
        row = self.get(lease_record_id)
        if row.holder_ref != holder_ref:
            raise lp.LeaseStoreRefused("lease_holder_mismatch")
        if row.fencing_epoch != fencing_epoch:
            raise lp.LeaseStoreRefused("stale_epoch")
        released = row.state == "released"
        self.rows[row.lease_record_id] = dataclasses.replace(row, state="released")
        return self.rows[row.lease_record_id], released

    def active(self):
        return [r for r in self.rows.values() if r.state == "active"]


class Controls:
    """FTF-0805's read-only validate_cluster_controls double: records what validate handed it and
    answers with findings (empty = every control held) and evidence."""

    def __init__(self, findings=(), evidence=None, raises=None) -> None:
        self.findings = findings
        self.evidence = {"namespace": {"uid": "ns-uid-1"}} if evidence is None else evidence
        self.raises = raises
        self.calls: list[tuple] = []

    def __call__(self, target, kubectl, *, job_manifest=None, clock=None):
        self.calls.append((target, kubectl, job_manifest, clock))
        if self.raises is not None:
            raise self.raises
        return tuple(self.findings), dict(self.evidence)


def leases_of(k) -> JobLeases:
    """One lease store per scripted cluster (a provider rebuilt on the same cluster shares it)."""
    if not hasattr(k, "job_leases"):
        k.job_leases = JobLeases()
    return k.job_leases


def provider(
    k: FakeK8s,
    admit: Admit | None = None,
    org=ORG,
    proj=PROJ,
    adm="default",
    controls=None,
    leases=None,
):
    return bk.BYOCKubernetesProvider(
        kubectl=k,
        organization_id=org,
        project_id=proj,
        namespace=NS,
        admission=policy() if adm == "default" else adm,
        clock=Clock(),
        admit=admit or Admit(),
        controls=controls or Controls(),
        job_leases=leases_of(k) if leases is None else leases,
        identity_key=IDENTITY_KEY,
    )


def submitted(k: FakeK8s, admit: Admit | None = None, **over) -> bk.KubernetesJobLease:
    result = provider(k, admit).provision_now(request(**over))
    assert isinstance(result, bk.KubernetesJobLease), result
    return result


def add_pod(
    k: FakeK8s,
    lease: bk.KubernetesJobLease,
    name: str,
    created: str,
    phase: str = "Running",
    org=ORG,
) -> None:
    k.pods.append(
        {
            "metadata": {
                "name": name,
                "creationTimestamp": created,
                "labels": {
                    bk.ORGANIZATION_LABEL: org,
                    bk.PROJECT_LABEL: PROJ,
                    bk.LEASE_LABEL: lease.lease_id,
                },
            },
            "status": {"phase": phase},
        }
    )


def _without_controller(labels: dict) -> dict:
    return {k: v for k, v in labels.items() if k not in bk._CONTROLLER_LABELS}


def is_refused(result, code: str, op: str) -> bool:
    return (
        isinstance(result, bk.KubernetesJobRefused)
        and result.code == code
        and result.operation == op
        and result.status == "REFUSED"
        and result.provider == "byoc_kubernetes"
    )


def is_blocked(result, code: str, op: str, external: bool = False) -> bool:
    return (
        isinstance(result, bk.KubernetesJobBlocked)
        and result.code == code
        and result.operation == op
        and result.status == "BLOCKED"
        and result.provider == "byoc_kubernetes"
        and result.blocked_external is external
    )


def creates(k: FakeK8s) -> list:
    return [c for c in k.calls if "create" in c[0]]


# ------------------------------------------------------------------------------------------------
# A request and constructor validation
# ------------------------------------------------------------------------------------------------


def section_a() -> None:
    k = FakeK8s()
    p = provider(k)
    check("A1", "a well-formed request is valid", bk._request_valid(request()))
    for tag, desc, over in (
        ("A2", "empty holder_ref", dict(holder_ref="")),
        ("A3", "holder_ref over 128 chars", dict(holder_ref="x" * 129)),
        ("A4", "holder_ref with a space", dict(holder_ref="a b")),
        ("A5", "holder_ref not a str", dict(holder_ref=5)),
        ("A6", "command a list, not a tuple", dict(command=["a"])),
        ("A7", "empty command", dict(command=())),
        ("A8", "65 command args", dict(command=("a",) * 65)),
        ("A9", "an arg over 1024 chars", dict(command=("a" * 1025,))),
        ("A10", "an arg with NUL", dict(command=("a\x00b",))),
        ("A11", "a non-str arg", dict(command=(1,))),
        ("A12", "cpu below 10m", dict(cpu_millicores=9)),
        ("A13", "cpu above the cap", dict(cpu_millicores=256_001)),
        ("A14", "memory below 16Mi", dict(memory_mib=15)),
        ("A15", "memory above the cap", dict(memory_mib=4 * 1024 * 1024 + 1)),
        ("A16", "ephemeral storage 0", dict(ephemeral_storage_mib=0)),
        ("A17", "ephemeral storage above the cap", dict(ephemeral_storage_mib=4 * 1024 * 1024 + 1)),
        ("A18", "gpu_count -1", dict(gpu_count=-1)),
        ("A19", "gpu_count 17", dict(gpu_count=17)),
        ("A20", "gpu_count bool", dict(gpu_count=True)),
        ("A21", "deadline 0", dict(active_deadline_seconds=0)),
        ("A22", "deadline over 7 days", dict(active_deadline_seconds=7 * 24 * 3600 + 1)),
        ("A23", "cpu as float", dict(cpu_millicores=500.0)),
    ):
        r = p.provision_now(request(**over))
        check(
            tag,
            f"{desc} -> invalid_request, nothing touched",
            is_refused(r, "invalid_request", "provision") and not k.calls,
        )
    for tag, over in (
        (
            "A24",
            dict(
                cpu_millicores=10,
                memory_mib=16,
                ephemeral_storage_mib=1,
                gpu_count=0,
                active_deadline_seconds=1,
                holder_ref="x" * 128,
                command=("a" * 1024,) * 64,
            ),
        ),
        (
            "A25",
            dict(
                cpu_millicores=256_000,
                memory_mib=4 * 1024 * 1024,
                ephemeral_storage_mib=4 * 1024 * 1024,
                gpu_count=16,
                active_deadline_seconds=7 * 24 * 3600,
            ),
        ),
    ):
        check(tag, "boundary values are valid", bk._request_valid(request(**over)))
    check("A26", "a non-request object is invalid", not bk._request_valid({"holder_ref": "x"}))
    r = p.provision_now(request(image="busybox:1.36"))
    check(
        "A27",
        "a tag-only image is refused at manifest build (invalid_request), no create",
        is_refused(r, "invalid_request", "provision") and not creates(k),
    )
    for tag, kw in (
        ("A28", dict(organization_id="not-a-uuid", project_id=PROJ, namespace=NS)),
        (
            "A29",
            dict(
                organization_id=ORG, project_id="AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", namespace=NS
            ),
        ),
        ("A30", dict(organization_id=ORG, project_id=PROJ, namespace="Bad_NS")),
        ("A31", dict(organization_id=ORG, project_id=PROJ, namespace=5)),
        ("A32", dict(organization_id=5, project_id=PROJ, namespace=NS)),
        ("A33", dict(organization_id=ORG, project_id="{" + PROJ[1:] + "}", namespace=NS)),
        (
            "A33b",
            dict(organization_id=ORG, project_id=PROJ.replace("-", "") + "xxxx", namespace=NS),
        ),
    ):
        try:
            bk.BYOCKubernetesProvider(
                job_leases=JobLeases(), identity_key=IDENTITY_KEY, kubectl=k, **kw
            )
        except ValueError:
            check(tag, "a malformed scope is refused at construction", True)
        else:
            check(tag, "a malformed scope is refused at construction", False)
    try:
        bk.KubernetesJobRefused("byoc_kubernetes", "REFUSED", "provision", "made_up", "")
        check("A34", "an unknown refusal code cannot be built", False)
    except ValueError:
        check("A34", "an unknown refusal code cannot be built", True)
    try:
        bk.KubernetesJobBlocked(
            "byoc_kubernetes", "BLOCKED", "fly", "cluster_unreachable", "", False
        )
        check("A35", "an unknown operation cannot be built", False)
    except ValueError:
        check("A35", "an unknown operation cannot be built", True)
    try:
        bk.KubernetesJobBlocked(
            "byoc_kubernetes", "BLOCKED", "provision", "job_not_found", "", False
        )
        check("A36", "a refusal code is not a blocked code", False)
    except ValueError:
        check("A36", "a refusal code is not a blocked code", True)
    try:
        bk.KubernetesJobRefused("byoc_kubernetes", "REFUSED", "nope", "job_not_found", "")
        check("A37", "a refusal with an unknown operation cannot be built", False)
    except ValueError:
        check("A37", "a refusal with an unknown operation cannot be built", True)
    f1 = request().fingerprint(ORG, PROJ)
    check("A38", "the fingerprint is a sha256 hex", len(f1) == 64 and int(f1, 16) >= 0)
    changed = [
        request(holder_ref="other").fingerprint(ORG, PROJ),
        request(image="r@sha256:" + "c" * 64).fingerprint(ORG, PROJ),
        request(command=("x",)).fingerprint(ORG, PROJ),
        request(cpu_millicores=501).fingerprint(ORG, PROJ),
        request(memory_mib=257).fingerprint(ORG, PROJ),
        request(ephemeral_storage_mib=129).fingerprint(ORG, PROJ),
        request(gpu_count=1).fingerprint(ORG, PROJ),
        request(active_deadline_seconds=601).fingerprint(ORG, PROJ),
        request().fingerprint(OTHER_ORG, PROJ),
        request().fingerprint(ORG, OTHER_PROJ),
    ]
    check(
        "A39",
        "every request field and the tenant scope change the fingerprint",
        f1 not in changed and len(set(changed)) == len(changed),
    )
    check("A40", "the fingerprint is stable", request().fingerprint(ORG, PROJ) == f1)
    check(
        "A41",
        "detail is bounded",
        len(bk._refused("provision", "invalid_request", "x" * 999).detail) == bk.MAX_DETAIL_CHARS,
    )
    check(
        "A42",
        "blocked detail is bounded",
        len(bk._blocked("provision", "cluster_unreachable", "x" * 999).detail)
        == bk.MAX_DETAIL_CHARS,
    )
    for tag, desc, over in (
        ("A43", "a tag-only probe image", dict(probe_image="busybox:1.36")),
        ("A44", "an empty job label set", dict(job_labels={})),
        ("A45", "a bad service account", dict(service_account="Bad_SA")),
        (
            "A46",
            "identical allowed and denied endpoints",
            dict(denied_egress=psp.Endpoint("10.0.0.5", 8080)),
        ),
    ):
        try:
            policy(**over)
        except ValueError:
            check(tag, f"{desc} is refused when the admission policy is configured", True)
        else:
            check(tag, f"{desc} is refused when the admission policy is configured", False)


# ------------------------------------------------------------------------------------------------
# B submit: the happy path and admission first
# ------------------------------------------------------------------------------------------------


def section_b() -> None:
    k, admit = FakeK8s(), Admit()
    lease = submitted(k, admit)
    check(
        "B1",
        "status SUBMITTED, not a replay",
        lease.status == "SUBMITTED"
        and lease.replayed is False
        and lease.provider == "byoc_kubernetes",
    )
    check(
        "B2",
        "admission ran exactly once, before the Job create",
        len(admit.calls) == 1 and len(creates(k)) == 1,
    )
    target, kc, pod, clock = admit.calls[0]
    check("B3", "admission got the provider's own kubectl and clock", kc is k and callable(clock))
    check(
        "B4",
        "the admission target carries the namespace, SA, labels, request image, gpu count and endpoints",
        target.namespace == NS
        and target.service_account == SA
        and dict(target.job_labels)
        == {
            **JOB_LABELS,
            bk.ORGANIZATION_LABEL: ORG,
            bk.PROJECT_LABEL: PROJ,
            bk.LEASE_LABEL: lease.lease_id,
        }
        and target.job_image == IMG
        and target.probe_image == PROBE_IMG
        and target.gpu_count == 0
        and target.allowed_egress == psp.Endpoint("10.0.0.5", 8080)
        and target.denied_egress == psp.Endpoint("10.0.0.6", 8080)
        and target.read_only_root_filesystem is True,
    )
    job = k.jobs[lease.job_name]
    tmpl = job["spec"]["template"]
    check("B5", "the Job's pod template spec IS the admitted pod spec", tmpl["spec"] == pod["spec"])
    check(
        "B6",
        "the Job's template labels are the admitted pod labels (plus only the controller's own)",
        _without_controller(tmpl["metadata"]["labels"]) == pod["metadata"]["labels"],
    )
    labels = pod["metadata"]["labels"]
    check(
        "B7",
        "pod labels: the NetworkPolicy job labels + organization + project + lease",
        labels
        == {
            **JOB_LABELS,
            bk.ORGANIZATION_LABEL: ORG,
            bk.PROJECT_LABEL: PROJ,
            bk.LEASE_LABEL: lease.lease_id,
        },
    )
    c = pod["spec"]["containers"][0]
    amounts = {"cpu": "500m", "memory": "256Mi", "ephemeral-storage": "128Mi"}
    check(
        "B8",
        "explicit requests == limits for cpu, memory, ephemeral storage (no GPU key at 0)",
        c["resources"] == {"requests": amounts, "limits": amounts},
    )
    check(
        "B9",
        "the container runs the requested command and image",
        c["command"] == ["python", "-m", "train"] and c["image"] == IMG,
    )
    check(
        "B10",
        "a bounded scratch emptyDir is the only volume, mounted at /tmp",
        pod["spec"]["volumes"] == [{"name": "scratch", "emptyDir": {"sizeLimit": "128Mi"}}]
        and c["volumeMounts"] == [{"name": "scratch", "mountPath": "/tmp"}],
    )
    sc = c["securityContext"]
    check(
        "B11",
        "Section 20 controls on the container (from FTF-0805's hardened pod)",
        sc["allowPrivilegeEscalation"] is False
        and sc["readOnlyRootFilesystem"] is True
        and sc["runAsNonRoot"] is True
        and sc["capabilities"] == {"drop": ["ALL"]}
        and sc["seccompProfile"] == {"type": "RuntimeDefault"},
    )
    spec = pod["spec"]
    check(
        "B12",
        "no host namespaces, no token, the job SA, restartPolicy Never",
        spec["hostNetwork"] is False
        and spec["hostPID"] is False
        and spec["hostIPC"] is False
        and spec["automountServiceAccountToken"] is False
        and spec["serviceAccountName"] == SA
        and spec["restartPolicy"] == "Never",
    )
    meta = job["metadata"]
    check(
        "B13",
        "Job labels: organization, project, lease and the holder digest",
        meta["labels"][bk.ORGANIZATION_LABEL] == ORG
        and meta["labels"][bk.PROJECT_LABEL] == PROJ
        and meta["labels"][bk.LEASE_LABEL] == lease.lease_id
        and len(meta["labels"][bk.HOLDER_LABEL]) == 40
        and "job-ref-1" not in json.dumps(meta),
    )
    check(
        "B14",
        "Job annotations: the request fingerprint and the admitted pod digest",
        meta["annotations"]
        == {
            bk.FINGERPRINT_ANNOTATION: request().fingerprint(ORG, PROJ),
            bk.ADMISSION_ANNOTATION: "d" * 64,
            bk.LEASE_RECORD_ANNOTATION: meta["annotations"][bk.LEASE_RECORD_ANNOTATION],
            bk.EPOCH_ANNOTATION: meta["annotations"][bk.EPOCH_ANNOTATION],
            bk.IDENTITY_ANNOTATION: meta["annotations"][bk.IDENTITY_ANNOTATION],
        }
        and len(meta["annotations"][bk.LEASE_RECORD_ANNOTATION]) == 36
        and meta["annotations"][bk.EPOCH_ANNOTATION].isdigit(),
    )
    check(
        "B15",
        "Job spec: backoffLimit 0 (no silent duplicate spend) and the deadline",
        job["spec"]["backoffLimit"] == 0
        and job["spec"]["activeDeadlineSeconds"] == 600
        and job["apiVersion"] == "batch/v1"
        and job["kind"] == "Job",
    )
    check(
        "B16",
        "the Job lands in the bound namespace with the deterministic name",
        meta["namespace"] == NS
        and lease.job_name.startswith("sovra-job-")
        and len(lease.job_name) == 30,
    )
    check(
        "B17",
        "the lease reports what the API server returned",
        lease.job_uid == "job-uid-1"
        and lease.submitted_at == "2026-12-01T12:00:00Z"
        and lease.server_defaulted_pod_spec_digest == "d" * 64
        and lease.request_fingerprint == request().fingerprint(ORG, PROJ)
        and lease.organization_id == ORG
        and lease.project_id == PROJ
        and lease.namespace == NS
        and lease.image == IMG
        and lease.gpu_count == 0
        and lease.holder_ref == "job-ref-1"
        and bk._canonical_uuid(lease.lease_id) == lease.lease_id,
    )
    check(
        "B18",
        "the admission evidence travels with the lease",
        lease.admission_evidence.get("probe_run_id") == "run1",
    )
    d = lease.to_dict()
    check(
        "B19",
        "to_dict carries every field",
        set(d) == {f for f in bk.KubernetesJobLease.__dataclass_fields__}
        and d["admission_evidence"]
        == {
            "job_pod_admitted_digest": "d" * 64,
            "probe_run_id": "run1",
            "namespace": {"uid": "ns-uid-1"},
        }
        and d["lease_id"] == lease.lease_id
        and d["replayed"] is False
        and d["job_uid"] == "job-uid-1",
    )
    create = creates(k)[0]
    check(
        "B20",
        "the Job is created with an argument array and stdin JSON",
        create[0] == ("create", "-o", "json", "-f", "-")
        and json.loads(create[1])["kind"] == "Job"
        and create[2] == bk.KUBECTL_TIMEOUT_SECONDS,
    )
    check("B21", "a CPU job never reads the nodes", not any("nodes" in c[0] for c in k.calls))

    # Admission BLOCKED -> nothing created, findings returned.
    k2, blocked_admit = FakeK8s(), Admit(admitted=False)
    r = provider(k2, blocked_admit).provision_now(request())
    check(
        "B22",
        "a BLOCKED namespace -> admission_blocked, NO Job",
        is_blocked(r, "admission_blocked", "provision") and not creates(k2) and not k2.jobs,
    )
    check(
        "B23",
        "the admission findings and evidence are returned",
        r.findings
        and r.findings[0]["code"] == "egress_probe_escaped"
        and r.evidence.get("probe_run_id") == "run1",
    )
    rd = r.to_dict()
    check(
        "B24",
        "blocked to_dict carries findings and evidence",
        rd["findings"][0]["code"] == "egress_probe_escaped"
        and rd["evidence"]["probe_run_id"] == "run1"
        and rd["blocked_external"] is False
        and rd["code"] == "admission_blocked"
        and rd["operation"] == "provision"
        and rd["status"] == "BLOCKED"
        and rd["provider"] == "byoc_kubernetes"
        and "not admitted" in rd["detail"],
    )

    # No admission policy -> BLOCKED, admission never called, nothing created.
    k3, a3 = FakeK8s(), Admit()
    r = provider(k3, a3, adm=None).provision_now(request())
    check(
        "B25",
        "no admission policy -> admission_not_configured, nothing created",
        is_blocked(r, "admission_not_configured", "provision") and not a3.calls and not creates(k3),
    )

    # Namespace tenant checks.
    for tag, desc, mutate in (
        ("B26", "namespace missing", lambda k: setattr(k, "namespace", None)),
        (
            "B27",
            "namespace has no organization label",
            lambda k: k.namespace["metadata"]["labels"].pop(bk.ORGANIZATION_LABEL),
        ),
        (
            "B28",
            "namespace assigned to another organization",
            lambda k: k.namespace["metadata"]["labels"].update({bk.ORGANIZATION_LABEL: OTHER_ORG}),
        ),
        (
            "B29",
            "namespace assigned to another project",
            lambda k: k.namespace["metadata"]["labels"].update({bk.PROJECT_LABEL: OTHER_PROJ}),
        ),
        ("B30", "namespace with no labels at all", lambda k: k.namespace["metadata"].pop("labels")),
    ):
        kk, aa = FakeK8s(), Admit()
        mutate(kk)
        r = provider(kk, aa).provision_now(request())
        check(
            tag,
            f"{desc} -> namespace_not_assigned_to_tenant, no admission, no Job",
            is_refused(r, "namespace_not_assigned_to_tenant", "provision")
            and not aa.calls
            and not creates(kk),
        )
    check(
        "B31",
        "a namespace assigned to this exact organization and project is accepted",
        isinstance(provider(FakeK8s()).provision_now(request()), bk.KubernetesJobLease),
    )
    kk, aa = FakeK8s(), Admit()
    kk.namespace["metadata"]["labels"].pop(bk.PROJECT_LABEL)
    r = provider(kk, aa).provision_now(request())
    check(
        "B31a",
        "a namespace with the organization but NO project label -> namespace_project_unbound",
        is_refused(r, "namespace_project_unbound", "provision")
        and not aa.calls
        and not creates(kk)
        and bk.PROJECT_LABEL in r.detail,
    )
    kk.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = OTHER_ORG
    r = provider(kk, aa).provision_now(request())
    check(
        "B31b",
        "another organization and no project label -> namespace_not_assigned_to_tenant",
        is_refused(r, "namespace_not_assigned_to_tenant", "provision"),
    )
    for tag, desc, mutate, code in (
        (
            "B31c",
            "labels is a list",
            lambda k: k.namespace["metadata"].update({"labels": ["x"]}),
            "cluster_unreachable",
        ),
        (
            "B31d",
            "metadata is a string",
            lambda k: k.namespace.update({"metadata": "x"}),
            "cluster_unreachable",
        ),
        (
            "B31e",
            "labels is null",
            lambda k: k.namespace["metadata"].update({"labels": None}),
            "namespace_not_assigned_to_tenant",
        ),
    ):
        kk, aa = FakeK8s(), Admit()
        mutate(kk)
        r = provider(kk, aa).provision_now(request())
        ok = (
            is_blocked(r, code, "provision")
            if code == "cluster_unreachable"
            else is_refused(r, code, "provision")
        )
        check(
            tag, f"{desc} -> {code}, no admission, no Job", ok and not aa.calls and not creates(kk)
        )

    # A BYOC job always has a read-only root filesystem (round 2: no writable option).
    try:
        policy(read_only_root_filesystem=False)
        check("B32", "an admission policy cannot ask for a writable root filesystem", False)
    except TypeError:
        check("B32", "an admission policy cannot ask for a writable root filesystem", True)


# ------------------------------------------------------------------------------------------------
# C replay, conflict, GPU capacity, unreadable cluster
# ------------------------------------------------------------------------------------------------


def section_c() -> None:
    k, admit = FakeK8s(), Admit()
    first = submitted(k, admit)
    again = provider(k, admit).provision_now(request())
    check(
        "C1",
        "same holder + same request -> replay of the same lease, no second admission or create",
        isinstance(again, bk.KubernetesJobLease)
        and again.replayed is True
        and again.lease_id == first.lease_id
        and again.job_uid == first.job_uid
        and len(admit.calls) == 1
        and len(creates(k)) == 1,
    )
    check("C2", "a replay carries no admission evidence of its own", again.admission_evidence == {})
    diff = provider(k, admit).provision_now(request(cpu_millicores=600))
    check(
        "C3",
        "same holder, different request -> holder_conflict, no admission, no create",
        is_refused(diff, "holder_conflict", "provision")
        and len(admit.calls) == 1
        and len(creates(k)) == 1,
    )
    other = provider(k, admit).provision_now(request(holder_ref="job-ref-2"))
    check(
        "C4",
        "a different holder gets its own Job",
        isinstance(other, bk.KubernetesJobLease)
        and other.job_name != first.job_name
        and other.lease_id != first.lease_id,
    )
    # Same holder_ref, other tenant: a different Job name entirely.
    check(
        "C5",
        "the Job name depends on organization, project and holder",
        provider(k)._job_name("h") != provider(k, org=OTHER_ORG)._job_name("h")
        and provider(k)._job_name("h") != provider(k, proj=OTHER_PROJ)._job_name("h")
        and provider(k)._job_name("h") != provider(k)._job_name("h2"),
    )
    # An existing Job under the name whose labels or annotation are wrong is never replayed.
    for tag, desc, mutate in (
        (
            "C6",
            "existing job of another organization",
            lambda j: j["metadata"]["labels"].update({bk.ORGANIZATION_LABEL: OTHER_ORG}),
        ),
        (
            "C7",
            "existing job of another project",
            lambda j: j["metadata"]["labels"].update({bk.PROJECT_LABEL: OTHER_PROJ}),
        ),
        (
            "C8",
            "existing job with no lease label",
            lambda j: j["metadata"]["labels"].pop(bk.LEASE_LABEL),
        ),
        (
            "C9",
            "existing job with a malformed lease label",
            lambda j: j["metadata"]["labels"].update({bk.LEASE_LABEL: "nope"}),
        ),
        ("C10", "existing job with no annotations", lambda j: j["metadata"].pop("annotations")),
        ("C11", "existing job with no metadata", lambda j: j.pop("metadata")),
        ("C12", "existing job with no labels", lambda j: j["metadata"].pop("labels")),
    ):
        kk = FakeK8s()
        lease = submitted(kk)
        mutate(kk.jobs[lease.job_name])
        r = provider(kk).provision_now(request())
        check(tag, f"{desc} -> holder_conflict", is_refused(r, "holder_conflict", "provision"))

    # A concurrent submission wins the name between our read and our create.
    kk, aa = FakeK8s(), Admit()
    k_w = FakeK8s()
    w = submitted(k_w)
    kk.race = copy.deepcopy(k_w.jobs[w.job_name])
    r = provider(kk, aa).provision_now(request())
    check(
        "C13",
        "a create race with the same request -> replay of the winner",
        isinstance(r, bk.KubernetesJobLease) and r.replayed is True and r.lease_id == w.lease_id,
    )
    kk = FakeK8s()
    kk.race = copy.deepcopy(k_w.jobs[w.job_name])
    kk.race["metadata"]["annotations"][bk.FINGERPRINT_ANNOTATION] = "0" * 64
    r = provider(kk).provision_now(request())
    check(
        "C14",
        "a create race with a different request -> holder_conflict",
        is_refused(r, "holder_conflict", "provision"),
    )
    kk = FakeK8s()
    kk.fail["create"] = R(1, "", 'Error from server (AlreadyExists): jobs.batch "x" already exists')
    r = provider(kk).provision_now(request())
    check(
        "C15",
        "AlreadyExists but the winner cannot be found -> job_create_failed",
        is_blocked(r, "job_create_failed", "provision"),
    )

    # Create failures and unreadable creates.
    kk = FakeK8s()
    kk.fail["create"] = R(
        1, "", "Error from server (Forbidden): jobs.batch is forbidden: exceeded quota: jobs-quota"
    )
    r = provider(kk).provision_now(request())
    check(
        "C16",
        "a refused create (quota) -> job_create_failed with the API's first line",
        is_blocked(r, "job_create_failed", "provision")
        and "exceeded quota" in r.detail
        and r.detail.startswith("exit 1:"),
    )
    for tag, out in (
        ("C17", "not json"),
        ("C18", "[]"),
        ("C19", json.dumps({"metadata": {"labels": {}}})),
    ):
        kk = FakeK8s()
        kk.create_stdout = out
        r = provider(kk).provision_now(request())
        check(
            tag,
            "a create answer that is not our Job -> job_state_unknown",
            is_blocked(r, "job_state_unknown", "provision"),
        )

    # GPU capacity.
    for tag, desc, nodes, ok in (
        ("C20", "no nodes", [], False),
        ("C21", "CPU-only nodes", [node(None)], False),
        ("C22", "a GPU node that is not Ready", [node("4", ready="False")], False),
        ("C23", "a cordoned GPU node", [node("4", unschedulable=True)], False),
        ("C24", "a node with too few GPUs", [node("1")], False),
        (
            "C26",
            "GPUs split across nodes, none big enough",
            [node("1"), node("1", name="m")],
            False,
        ),
        ("C27", "a node with enough GPUs", [node("1"), node("2", name="m")], True),
        (
            "C28",
            "a node with exactly enough GPUs, no conditions on another",
            [node("2"), {"metadata": {"name": "bare"}, "status": {}}],
            True,
        ),
    ):
        kk, aa = FakeK8s(), Admit()
        kk.nodes = nodes
        kk.daemonsets = [plugin()]
        r = provider(kk, aa).provision_now(request(gpu_count=2))
        if ok:
            check(
                tag,
                f"{desc} -> admitted and submitted",
                isinstance(r, bk.KubernetesJobLease) and aa.calls and r.gpu_count == 2,
            )
        else:
            check(
                tag,
                f"{desc} -> gpu_capacity_unavailable (blocked_external), no admission, no Job",
                is_blocked(r, "gpu_capacity_unavailable", "provision", external=True)
                and not aa.calls
                and not creates(kk)
                and "NVIDIA device plugin" in r.detail,
            )
    kk, aa = gpu_cluster("2"), Admit()
    lease = provider(kk, aa).provision_now(request(gpu_count=2))
    c = aa.calls[0][2]["spec"]["containers"][0]
    check(
        "C29",
        "a GPU job requests and limits nvidia.com/gpu explicitly",
        c["resources"]["requests"][psp.GPU_RESOURCE] == "2"
        and c["resources"]["limits"][psp.GPU_RESOURCE] == "2"
        and aa.calls[0][0].gpu_count == 2,
    )
    kk = FakeK8s()
    kk.nodes = [node("4")]
    kk.fail["nodes"] = R(1, "", "Error from server (Forbidden): nodes is forbidden")
    r = provider(kk).provision_now(request(gpu_count=1))
    check(
        "C30",
        "nodes forbidden -> cluster_permission_denied, not a guess",
        is_blocked(r, "cluster_permission_denied", "provision")
        and "forbidden" in r.detail
        and r.blocked_external is False
        and not creates(kk),
    )
    kk = gpu_cluster("1")
    r = provider(kk).provision_now(request(gpu_count=2))
    check(
        "C31",
        "the blocked detail names the request and the largest eligible node",
        "2 nvidia.com/gpu" in r.detail and "largest eligible: 1" in r.detail,
    )
    kk = FakeK8s()
    kk.nodes = [node("lots")]
    kk.daemonsets = [plugin()]
    r = provider(kk).provision_now(request(gpu_count=1))
    check(
        "C25",
        "an unreadable GPU count is a malformed answer -> cluster_unreachable, never zero",
        is_blocked(r, "cluster_unreachable", "provision") and "malformed" in r.detail,
    )

    # Every unreadable cluster answer on the submit path is BLOCKED, never success.
    for tag, key, res in (
        ("C32", "namespace", R(1, "", "The connection to the server was refused")),
        ("C33", "namespace", R(0, "garbage", "")),
        ("C34", "namespace", R(0, "[1]", "")),
        ("C35", "job", R(1, "", "Unable to connect to the server: dial tcp: i/o timeout")),
        ("C36", "job", R(124, "", "kubectl timed out")),
    ):
        kk, aa = FakeK8s(), Admit()
        kk.fail[key] = res
        r = provider(kk, aa).provision_now(request())
        check(
            tag,
            f"unreadable {key} -> cluster_unreachable, no admission, no Job",
            is_blocked(r, "cluster_unreachable", "provision") and not aa.calls and not creates(kk),
        )
    kk = FakeK8s()
    kk.fail["create"] = R(1, "", 'Error from server (AlreadyExists): jobs.batch "x" already exists')
    orig = kk.__call__
    state = {"n": 0}

    def flaky(args, *, stdin=None, timeout=60.0):
        if "get" in args and "job" in args:
            state["n"] += 1
            if state["n"] == 2:
                return R(1, "", "connection refused")
        return orig(args, stdin=stdin, timeout=timeout)

    r = provider(flaky).provision_now(request())
    check(
        "C37",
        "the race re-read failing -> cluster_unreachable",
        is_blocked(r, "cluster_unreachable", "provision"),
    )


# ------------------------------------------------------------------------------------------------
# D status
# ------------------------------------------------------------------------------------------------


def section_d() -> None:
    k = FakeK8s()
    lease = submitted(k)
    p = provider(k)
    job = k.jobs[lease.job_name]
    for tag, status, meta, want in (
        ("D1", {}, {}, "pending"),
        ("D2", {"active": 1, "ready": 0}, {}, "pending"),
        ("D3", {"active": 1, "ready": 1, "startTime": "t0"}, {}, "running"),
        (
            "D4",
            {
                "succeeded": 1,
                "conditions": [{"type": "Complete", "status": "True"}],
                "completionTime": "t1",
            },
            {},
            "succeeded",
        ),
        ("D5", {"failed": 1, "conditions": [{"type": "Failed", "status": "True"}]}, {}, "failed"),
        ("D6", {"active": 1, "ready": 1}, {"deletionTimestamp": "t2"}, "terminating"),
        (
            "D7",
            {
                "conditions": [
                    {"type": "Complete", "status": "False"},
                    {"type": "Failed", "status": "False"},
                ],
                "ready": 0,
            },
            {},
            "pending",
        ),
        (
            "D8",
            {"conditions": [{"type": "Failed", "status": "True"}]},
            {"deletionTimestamp": "t2"},
            "failed",
        ),
        (
            "D9",
            {
                "conditions": [
                    {"type": "SuccessCriteriaMet", "status": "True"},
                    {"type": "Complete", "status": "True"},
                ]
            },
            {},
            "succeeded",
        ),
    ):
        job["status"] = status
        job["metadata"].pop("deletionTimestamp", None)
        job["metadata"].update(meta)
        r = p.get_status_now(lease.lease_id)
        check(
            tag,
            f"{json.dumps(status)[:60]} -> {want}",
            isinstance(r, bk.KubernetesJobStatus) and r.state == want,
        )
    job["metadata"].pop("deletionTimestamp", None)
    job["status"] = {
        "active": 2,
        "ready": 1,
        "succeeded": 3,
        "failed": 4,
        "startTime": "t0",
        "completionTime": "t1",
    }
    r = p.get_status_now(lease.lease_id)
    d = r.to_dict()
    check(
        "D10",
        "status reports the real counts, times, name, uid and an observation time",
        d
        == {
            "provider": "byoc_kubernetes",
            "status": "STATUS",
            "lease_id": lease.lease_id,
            "job_name": lease.job_name,
            "job_uid": lease.job_uid,
            "state": "running",
            "active": 2,
            "ready": 1,
            "succeeded": 3,
            "failed": 4,
            "start_time": "t0",
            "completion_time": "t1",
            "observed_at": d["observed_at"],
        }
        and d["observed_at"].startswith("2026-12-01T12:00"),
    )
    for tag, status in (
        ("D11", {"active": -1}),
        ("D12", {"ready": "1"}),
        ("D13", {"succeeded": None}),
        ("D14", {"failed": True}),
    ):
        job["status"] = status
        check(
            tag,
            f"unreadable counts {status} -> job_state_unknown",
            is_blocked(p.get_status_now(lease.lease_id), "job_state_unknown", "get_status"),
        )
    job["status"] = {}
    # Tenant scoping.
    for tag, desc, other in (
        ("D15", "another organization", provider(k, org=OTHER_ORG)),
        ("D16", "another project", provider(k, proj=OTHER_PROJ)),
    ):
        check(
            tag,
            f"{desc} reading this lease -> job_not_found",
            is_refused(other.get_status_now(lease.lease_id), "job_not_found", "get_status"),
        )
    sel = [c for c in k.calls if "jobs" in c[0]][-1][0]
    selector = sel[sel.index("-l") + 1]
    check(
        "D17",
        "the lookup selects on lease AND organization AND project",
        set(selector.split(","))
        == {
            f"{bk.LEASE_LABEL}={lease.lease_id}",
            f"{bk.ORGANIZATION_LABEL}={ORG}",
            f"{bk.PROJECT_LABEL}={OTHER_PROJ}",
        }
        and sel[:3] == ("-n", NS, "get"),
    )
    k.ignore_selector = True
    for tag, desc, other in (
        ("D18", "another organization (server ignores the selector)", provider(k, org=OTHER_ORG)),
        ("D19", "another project (server ignores the selector)", provider(k, proj=OTHER_PROJ)),
    ):
        check(
            tag,
            f"{desc} -> still job_not_found (labels re-checked)",
            is_refused(other.get_status_now(lease.lease_id), "job_not_found", "get_status"),
        )
    second = submitted(k, holder_ref="job-ref-9")
    check(
        "D20",
        "with the selector ignored, each lease still reads only its own job",
        p.get_status_now(lease.lease_id).job_uid == lease.job_uid
        and p.get_status_now(second.lease_id).job_uid == second.job_uid,
    )
    k.ignore_selector = False
    check(
        "D21",
        "an unknown lease -> job_not_found",
        is_refused(
            p.get_status_now("55555555-5555-4555-8555-555555555555"), "job_not_found", "get_status"
        ),
    )
    calls = len(k.calls)
    for tag, bad in (
        ("D22", "nope"),
        ("D23", lease.lease_id.upper()),
        ("D24", 5),
        ("D25", lease.lease_id + "x"),
    ):
        check(
            tag,
            f"malformed lease id {bad!r} -> invalid_request without touching the cluster",
            is_refused(p.get_status_now(bad), "invalid_request", "get_status"),
        )
    check("D26", "malformed ids made no kubectl call", len(k.calls) == calls)
    dup = copy.deepcopy(k.jobs[lease.job_name])
    dup["metadata"]["name"] = "dup"
    k.jobs["dup"] = dup
    check(
        "D27",
        "two jobs under one lease -> job_state_unknown",
        is_blocked(p.get_status_now(lease.lease_id), "job_state_unknown", "get_status"),
    )
    del k.jobs["dup"]
    for tag, res in (
        ("D28", R(1, "", "The connection to the server was refused")),
        ("D29", R(0, "{}", "")),
        ("D30", R(0, json.dumps({"items": {}}), "")),
    ):
        k.fail["jobs"] = res
        check(
            tag,
            "an unreadable job list -> cluster_unreachable (never not-found)",
            is_blocked(p.get_status_now(lease.lease_id), "cluster_unreachable", "get_status"),
        )
    k.fail["jobs"] = R(0, json.dumps({"items": ["junk", 5]}), "")
    check(
        "D31",
        "non-object items are ignored -> job_not_found",
        is_refused(p.get_status_now(lease.lease_id), "job_not_found", "get_status"),
    )
    k.fail.pop("jobs")
    k.fail["jobs"] = R(
        1, "", "Error from server (NotFound): the server could not find the requested resource"
    )
    check(
        "D32",
        "a NotFound on the list itself -> cluster_unreachable (no items)",
        is_blocked(p.get_status_now(lease.lease_id), "cluster_unreachable", "get_status"),
    )
    k.fail.pop("jobs")


# ------------------------------------------------------------------------------------------------
# E logs
# ------------------------------------------------------------------------------------------------


def section_e() -> None:
    k = FakeK8s()
    lease = submitted(k)
    p = provider(k)
    check(
        "E1",
        "no pod yet -> logs_not_available",
        is_refused(p.get_logs_now(lease.lease_id), "logs_not_available", "get_logs"),
    )
    add_pod(k, lease, "pod-old", "2026-12-01T12:00:01Z")
    add_pod(k, lease, "pod-new", "2026-12-01T12:00:09Z")
    add_pod(k, lease, "pod-foreign", "2026-12-01T12:00:59Z", org=OTHER_ORG)
    k.logs = {"pod-old": "old\n", "pod-new": "hello world\n", "pod-foreign": "SECRET\n"}
    r = p.get_logs_now(lease.lease_id)
    check(
        "E2",
        "the newest of THIS tenant's pods is read",
        isinstance(r, bk.KubernetesJobLogs)
        and r.pod_name == "pod-new"
        and r.text == "hello world\n",
    )
    check(
        "E3",
        "byte count, limit and not truncated",
        r.byte_count == 12 and r.limit_bytes == bk.DEFAULT_LOG_BYTES and r.truncated is False,
    )
    log_call = [c for c in k.calls if "logs" in c[0]][-1][0]
    check(
        "E4",
        "kubectl logs is bounded by --limit-bytes in the bound namespace",
        log_call
        == (
            "-n",
            NS,
            "logs",
            "pod-new",
            f"--limit-bytes={bk.DEFAULT_LOG_BYTES + bk.LOG_FETCH_MARGIN_BYTES}",
        ),
    )
    k.ignore_selector = True
    check(
        "E5",
        "a foreign pod returned by the server is still never read",
        p.get_logs_now(lease.lease_id).pod_name == "pod-new",
    )
    k.ignore_selector = False
    r = p.get_logs_now(lease.lease_id, 5)
    check(
        "E6",
        "a log at the limit is reported truncated",
        r.text == "hello" and r.byte_count == 5 and r.truncated is True and r.limit_bytes == 5,
    )
    r = p.get_logs_now(lease.lease_id, 13)
    check(
        "E7", "a log under the limit is not truncated", r.truncated is False and r.byte_count == 12
    )
    k.logs["pod-new"] = "é" * 3
    r = p.get_logs_now(lease.lease_id)
    check("E8", "byte_count counts UTF-8 bytes", r.byte_count == 6)
    d = r.to_dict()
    check(
        "E9",
        "logs to_dict",
        d
        == {
            "provider": "byoc_kubernetes",
            "status": "LOGS",
            "lease_id": lease.lease_id,
            "pod_name": "pod-new",
            "text": "é" * 3,
            "byte_count": 6,
            "limit_bytes": bk.DEFAULT_LOG_BYTES,
            "truncated": False,
            "redacted": True,
        },
    )
    for tag, lim in (("E10", 0), ("E11", bk.MAX_LOG_BYTES + 1), ("E12", "10"), ("E13", True)):
        check(
            tag,
            f"limit {lim!r} -> invalid_request",
            is_refused(p.get_logs_now(lease.lease_id, lim), "invalid_request", "get_logs"),
        )
    check(
        "E14",
        "the maximum limit is accepted",
        isinstance(p.get_logs_now(lease.lease_id, bk.MAX_LOG_BYTES), bk.KubernetesJobLogs),
    )
    check(
        "E15",
        "a limit of 1 is accepted",
        isinstance(p.get_logs_now(lease.lease_id, 1), bk.KubernetesJobLogs),
    )
    k.pods[1]["status"]["phase"] = "Pending"
    check(
        "E16",
        "newest pod Pending -> logs_not_available",
        is_refused(p.get_logs_now(lease.lease_id), "logs_not_available", "get_logs"),
    )
    k.pods[1]["status"]["phase"] = "Running"
    for tag, err in (
        (
            "E17",
            'Error from server (BadRequest): container "main" in pod "pod-new" is waiting to start: ContainerCreating',
        ),
        (
            "E18",
            'Error from server (BadRequest): container "main" in pod "pod-new" is waiting to start: PodInitializing',
        ),
    ):
        k.fail["logs"] = R(1, "", err)
        check(
            tag,
            "a container not yet started -> logs_not_available",
            is_refused(p.get_logs_now(lease.lease_id), "logs_not_available", "get_logs"),
        )
    k.fail["logs"] = R(
        1, "", "Error from server: Get https://node:10250/containerLogs: dial tcp: refused"
    )
    check(
        "E19",
        "any other logs failure -> cluster_unreachable",
        is_blocked(p.get_logs_now(lease.lease_id), "cluster_unreachable", "get_logs"),
    )
    k.fail.pop("logs")
    k.fail["pods"] = R(1, "", "connection refused")
    check(
        "E20",
        "pods unreadable -> cluster_unreachable",
        is_blocked(p.get_logs_now(lease.lease_id), "cluster_unreachable", "get_logs"),
    )
    k.fail.pop("pods")
    check(
        "E21",
        "another organization -> job_not_found",
        is_refused(
            provider(k, org=OTHER_ORG).get_logs_now(lease.lease_id), "job_not_found", "get_logs"
        ),
    )
    check(
        "E22",
        "a malformed lease id -> invalid_request",
        is_refused(p.get_logs_now("x"), "invalid_request", "get_logs"),
    )
    k.pods[1]["metadata"].pop("creationTimestamp")
    check(
        "E23",
        "a pod without a timestamp sorts oldest",
        p.get_logs_now(lease.lease_id).pod_name == "pod-old",
    )


# ------------------------------------------------------------------------------------------------
# F cancel
# ------------------------------------------------------------------------------------------------


def section_f() -> None:
    k = FakeK8s()
    lease = submitted(k)
    add_pod(k, lease, "pod-1", "t")
    keep = submitted(k, holder_ref="other-job")
    add_pod(k, keep, "pod-keep", "t")
    p = provider(k)
    check(
        "F1",
        "another organization cannot cancel -> job_not_found, Job untouched",
        is_refused(
            provider(k, org=OTHER_ORG).terminate_now(lease.lease_id), "job_not_found", "terminate"
        )
        and lease.job_name in k.jobs,
    )
    check(
        "F2",
        "another project cannot cancel -> job_not_found",
        is_refused(
            provider(k, proj=OTHER_PROJ).terminate_now(lease.lease_id), "job_not_found", "terminate"
        )
        and lease.job_name in k.jobs,
    )
    deletes_before = len([c for c in k.calls if "delete" in c[0]])
    stale = p.terminate_now(lease.lease_id, fencing_epoch=lease.fencing_epoch + 1)
    check(
        "F2b",
        "FTF-0802-F1: a terminate naming another fencing epoch than the Job's lease -> REFUSED "
        "stale_epoch before any delete; the Job and its lease untouched",
        is_refused(stale, "stale_epoch", "terminate")
        and lease.job_name in k.jobs
        and len([c for c in k.calls if "delete" in c[0]]) == deletes_before
        and leases_of(k).rows[lease.lease_record_id].state == "active",
    )
    r = p.terminate_now(lease.lease_id)
    check(
        "F3",
        "cancel -> TERMINATED and verified",
        isinstance(r, bk.KubernetesJobCancelled)
        and r.verified is True
        and r.status == "TERMINATED",
    )
    check(
        "F4",
        "the Job and its pods are gone; the other job is untouched",
        lease.job_name not in k.jobs
        and keep.job_name in k.jobs
        and [p_["metadata"]["name"] for p_ in k.pods] == ["pod-keep"],
    )
    dcall = [c for c in k.calls if "delete" in c[0]][-1]
    check(
        "F5",
        "foreground delete with wait and a bounded timeout",
        dcall[0]
        == (
            "-n",
            NS,
            "delete",
            "job",
            lease.job_name,
            "--cascade=foreground",
            "--wait=true",
            f"--timeout={bk.DELETE_TIMEOUT_SECONDS}s",
        )
        and dcall[2] == bk.DELETE_TIMEOUT_SECONDS + 30,
    )
    d = r.to_dict()
    check(
        "F6",
        "cancel to_dict",
        d
        == {
            "provider": "byoc_kubernetes",
            "status": "TERMINATED",
            "lease_id": lease.lease_id,
            "job_name": lease.job_name,
            "job_uid": lease.job_uid,
            "verified": True,
            "terminated_at": d["terminated_at"],
            "lease_record_id": lease.lease_record_id,
            "lease_released": True,
        }
        and d["terminated_at"].startswith("2026-12-01"),
    )
    check(
        "F7",
        "after cancel the lease is job_not_found",
        is_refused(p.get_status_now(lease.lease_id), "job_not_found", "get_status"),
    )
    check(
        "F8",
        "a second cancel -> job_not_found",
        is_refused(p.terminate_now(lease.lease_id), "job_not_found", "terminate"),
    )

    k2 = FakeK8s()
    l2 = submitted(k2)
    add_pod(k2, l2, "pod-1", "t")
    k2.delete_keeps = True
    r = provider(k2).terminate_now(l2.lease_id)
    check(
        "F9",
        "delete reported success but the Job and pod remain -> termination_unverified",
        is_blocked(r, "termination_unverified", "terminate") and "2 object" in r.detail,
    )
    k3 = FakeK8s()
    l3 = submitted(k3)
    add_pod(k3, l3, "pod-1", "t")
    orig = k3.__call__

    def delete_job_only(args, *, stdin=None, timeout=60.0):
        out = orig(args, stdin=stdin, timeout=timeout)
        if "delete" in args:
            add_pod(k3, l3, "pod-straggler", "t")
        return out

    r = provider(delete_job_only).terminate_now(l3.lease_id)
    check(
        "F10",
        "the Job is gone but a pod remains -> termination_unverified",
        is_blocked(r, "termination_unverified", "terminate") and "1 object" in r.detail,
    )
    k4 = FakeK8s()
    l4 = submitted(k4)
    k4.fail["delete"] = R(1, "", "error: timed out waiting for the condition on jobs/x")
    r = provider(k4).terminate_now(l4.lease_id)
    check(
        "F11",
        "a delete that times out -> termination_unverified naming the delete error",
        is_blocked(r, "termination_unverified", "terminate") and "timed out waiting" in r.detail,
    )
    k4b = FakeK8s()
    l4b = submitted(k4b)
    orig4b = k4b.__call__

    def delete_errors_but_gone(args, *, stdin=None, timeout=60.0):
        if "delete" in args:
            orig4b(args, stdin=stdin, timeout=timeout)
            return R(1, "", "error: an error on the server has prevented the request")
        return orig4b(args, stdin=stdin, timeout=timeout)

    r = provider(delete_errors_but_gone).terminate_now(l4b.lease_id)
    check(
        "F11b",
        "a delete that errors is never TERMINATED, even when the objects look gone",
        is_blocked(r, "termination_unverified", "terminate") and "prevented" in r.detail,
    )
    k5 = FakeK8s()
    l5 = submitted(k5)
    k5.fail["delete"] = R(1, "", 'Error from server (NotFound): jobs.batch "x" not found')
    r = provider(k5).terminate_now(l5.lease_id)
    check(
        "F12",
        "NotFound on delete but the Job is still listed -> termination_unverified",
        is_blocked(r, "termination_unverified", "terminate"),
    )
    ann5 = copy.deepcopy(k5.jobs[l5.job_name]["metadata"]["annotations"])
    k5.jobs.clear()
    orig5 = k5.__call__
    state = {"listed": 0}

    def gone_after_read(args, *, stdin=None, timeout=60.0):
        if "jobs" in args and state["listed"] == 0:
            state["listed"] = 1
            return R(
                0,
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": l5.job_name,
                                    "uid": "u",
                                    "annotations": ann5,
                                    "creationTimestamp": "2026-12-01T12:00:00Z",
                                    "labels": {
                                        bk.ORGANIZATION_LABEL: ORG,
                                        bk.PROJECT_LABEL: PROJ,
                                        bk.LEASE_LABEL: l5.lease_id,
                                    },
                                }
                            }
                        ]
                    }
                ),
                "",
            )
        return orig5(args, stdin=stdin, timeout=timeout)

    r = provider(gone_after_read, leases=leases_of(k5)).terminate_now(l5.lease_id)
    check(
        "F13",
        "NotFound on delete (raced) and nothing remains -> verified TERMINATED",
        isinstance(r, bk.KubernetesJobCancelled) and r.job_uid == "u",
    )
    k6 = FakeK8s()
    l6 = submitted(k6)
    orig6 = k6.__call__

    def list_fails_after_delete(args, *, stdin=None, timeout=60.0):
        if "pods" in args:
            return R(1, "", "connection refused")
        return orig6(args, stdin=stdin, timeout=timeout)

    r = provider(list_fails_after_delete).terminate_now(l6.lease_id)
    check(
        "F14",
        "verification unreadable -> termination_unverified (never success)",
        is_blocked(r, "termination_unverified", "terminate"),
    )
    k7 = FakeK8s()
    k7.fail["jobs"] = R(1, "", "connection refused")
    check(
        "F15",
        "the lookup unreadable -> cluster_unreachable, no delete",
        is_blocked(provider(k7).terminate_now(l6.lease_id), "cluster_unreachable", "terminate")
        and not any("delete" in c[0] for c in k7.calls),
    )
    check(
        "F16",
        "a malformed lease id -> invalid_request",
        is_refused(provider(k7).terminate_now("bad"), "invalid_request", "terminate"),
    )


# ------------------------------------------------------------------------------------------------
# G the CLI (the wired caller)
# ------------------------------------------------------------------------------------------------


def run_cli(argv: list[str], k: FakeK8s, controls=None) -> tuple[int, dict, str]:
    worker.KUBECTL_FACTORY = lambda context: k
    worker.BYOC_CONTROLS = controls or Controls()
    worker.BYOC_JOB_LEASES = lambda environ, org: leases_of(k)
    worker.BYOC_IDENTITY_KEY = lambda environ: IDENTITY_KEY
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = worker.main(argv, env={})
    try:
        payload = json.loads(out.getvalue())
    except ValueError:
        payload = {}
    return rc, payload, err.getvalue()


def scope(org: str = ORG) -> list[str]:
    return [
        "--context",
        "kind-x",
        "--namespace",
        NS,
        "--organization-id",
        org,
        "--project-id",
        PROJ,
    ]


def policy_args() -> list[str]:
    return [
        "--service-account",
        SA,
        "--job-label",
        "app=sovra-training-job",
        "--probe-image",
        PROBE_IMG,
        "--allowed-egress",
        "10.0.0.5:8080",
        "--denied-egress",
        "10.0.0.6:8080",
    ]


def submit_argv(**over) -> list[str]:
    args = {
        "--service-account": SA,
        "--probe-image": PROBE_IMG,
        "--allowed-egress": "10.0.0.5:8080",
        "--denied-egress": "10.0.0.6:8080",
        "--holder-ref": "cli-job",
        "--image": IMG,
        "--command-json": json.dumps(["sh", "-c", "echo hi"]),
        "--cpu-millicores": "100",
        "--memory-mib": "64",
        "--ephemeral-storage-mib": "32",
        "--gpu-count": "0",
        "--active-deadline-seconds": "300",
    }
    args.update(over)
    out = ["byoc-kubernetes", "submit", *scope(), "--job-label", "app=sovra-training-job"]
    for key, value in args.items():
        if value is not None:
            out += [key, value]
    return out


def section_g() -> None:
    saved = worker.KUBECTL_FACTORY
    saved_admit = bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"]
    admit = Admit()
    bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = admit
    try:
        k = FakeK8s()
        with tempfile.TemporaryDirectory() as tmp:
            ev = os.path.join(tmp, "ev.json")
            rc, out, _ = run_cli(submit_argv(**{"--evidence-out": ev}), k)
            check(
                "G1",
                "submit -> exit 0, SUBMITTED JSON",
                rc == 0 and out.get("status") == "SUBMITTED",
            )
            check(
                "G2", "--evidence-out holds the same JSON", json.loads(Path(ev).read_text()) == out
            )
        lease_id = out["lease_id"]
        target, kc, pod, _ = admit.calls[0]
        check(
            "G3",
            "the CLI built the admission policy from its flags",
            target.service_account == SA
            and {k: v for k, v in target.job_labels.items() if k in JOB_LABELS} == JOB_LABELS
            and target.allowed_egress == psp.Endpoint("10.0.0.5", 8080)
            and target.denied_egress == psp.Endpoint("10.0.0.6", 8080)
            and target.read_only_root_filesystem is True
            and kc is k,
        )
        check(
            "G4",
            "the CLI's request reached the pod",
            pod["spec"]["containers"][0]["command"] == ["sh", "-c", "echo hi"]
            and pod["spec"]["containers"][0]["resources"]["limits"]["cpu"] == "100m",
        )
        rc, out2, _ = run_cli(["byoc-kubernetes", "status", *scope(), "--lease-id", lease_id], k)
        check(
            "G5",
            "status -> exit 0, STATUS pending",
            rc == 0 and out2.get("status") == "STATUS" and out2.get("state") == "pending",
        )
        rc, out3, _ = run_cli(
            ["byoc-kubernetes", "status", *scope(OTHER_ORG), "--lease-id", lease_id], k
        )
        check(
            "G6",
            "status from another organization -> exit 3, job_not_found",
            rc == 3 and out3.get("code") == "job_not_found",
        )
        lease = bk.KubernetesJobLease(
            "byoc_kubernetes",
            "SUBMITTED",
            lease_id,
            "",
            ORG,
            PROJ,
            NS,
            "",
            "",
            IMG,
            0,
            "",
            "",
            "",
            False,
        )
        add_pod(k, lease, "cli-pod", "t")
        k.logs["cli-pod"] = "hi\n"
        rc, out4, _ = run_cli(
            ["byoc-kubernetes", "logs", *scope(), "--lease-id", lease_id, "--limit-bytes", "100"], k
        )
        check(
            "G7",
            "logs -> exit 0 with the text and the limit passed through",
            rc == 0 and out4.get("text") == "hi\n" and out4.get("limit_bytes") == 100,
        )
        rc, out5, _ = run_cli(["byoc-kubernetes", "logs", *scope(), "--lease-id", lease_id], k)
        check("G8", "logs default limit is 64 KiB", rc == 0 and out5.get("limit_bytes") == 65536)
        rc, out6, _ = run_cli(["byoc-kubernetes", "cancel", *scope(), "--lease-id", lease_id], k)
        check(
            "G9",
            "cancel -> exit 0, TERMINATED verified",
            rc == 0 and out6.get("status") == "TERMINATED" and out6.get("verified") is True,
        )
        rc, out7, _ = run_cli(["byoc-kubernetes", "cancel", *scope(), "--lease-id", lease_id], k)
        check(
            "G10",
            "cancel again -> exit 3, job_not_found",
            rc == 3 and out7.get("code") == "job_not_found",
        )
        k2 = FakeK8s()
        k2.fail["namespace"] = R(1, "", "connection refused")
        rc, out8, _ = run_cli(submit_argv(), k2)
        check(
            "G11",
            "submit against an unreachable cluster -> exit 3, BLOCKED",
            rc == 3
            and out8.get("status") == "BLOCKED"
            and out8.get("code") == "cluster_unreachable",
        )
        for tag, desc, argv in (
            ("G12", "a non-array --command-json", submit_argv(**{"--command-json": '"sh"'})),
            ("G13", "a --command-json with a number", submit_argv(**{"--command-json": "[1]"})),
            ("G14", "--command-json not JSON", submit_argv(**{"--command-json": "[oops"})),
            (
                "G15",
                "a bad --job-label",
                ["byoc-kubernetes", "submit", *submit_argv()[2:], "--job-label", "novalue"],
            ),
            ("G16", "a bad --allowed-egress", submit_argv(**{"--allowed-egress": "nohost"})),
            (
                "G17",
                "a bad organization id",
                [
                    "byoc-kubernetes",
                    "status",
                    "--context",
                    "c",
                    "--namespace",
                    NS,
                    "--organization-id",
                    "x",
                    "--project-id",
                    PROJ,
                    "--lease-id",
                    lease_id,
                ],
            ),
            ("G18", "a missing required flag", ["byoc-kubernetes", "status", *scope()]),
            ("G19", "a tag-only probe image", submit_argv(**{"--probe-image": "busybox:1.36"})),
        ):
            rc, out9, err = run_cli(argv, FakeK8s())
            check(tag, f"{desc} -> exit 2 (usage), no result printed", rc == 2 and out9 == {})
        rc, _, err = run_cli(submit_argv(**{"--command-json": '"sh"'}), FakeK8s())
        check(
            "G20",
            "a usage error names itself on stderr",
            json.loads(err).get("status") == "USAGE_ERROR",
        )
        rc, out10, _ = run_cli(submit_argv() + ["--writable-root-filesystem"], FakeK8s())
        check(
            "G21",
            "byoc-kubernetes has no --writable-root-filesystem (usage error, nothing submitted)",
            rc == 2 and out10 == {},
        )
        k3 = FakeK8s()
        rc, out11, _ = run_cli(
            submit_argv(**{"--image": "r@sha256:" + "c" * 64, "--gpu-count": "1"}), k3
        )
        check(
            "G22",
            "a GPU submit on a cluster without GPU nodes -> exit 3, blocked_external",
            rc == 3
            and out11.get("code") == "gpu_capacity_unavailable"
            and out11.get("blocked_external") is True,
        )
        rc, out12, _ = run_cli(submit_argv(**{"--cpu-millicores": "1"}), FakeK8s())
        check(
            "G23",
            "an out-of-range request -> exit 3, REFUSED invalid_request",
            rc == 3 and out12.get("code") == "invalid_request" and out12.get("status") == "REFUSED",
        )
    finally:
        worker.KUBECTL_FACTORY = saved
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
    check(
        "G24",
        "the provider's default admission is FTF-0805's admit_provisioning",
        saved_admit is psp.admit_provisioning,
    )
    check(
        "G25",
        "the worker's default kubectl is the real subprocess kubectl",
        saved is psp.SubprocessKubectl,
    )


# ------------------------------------------------------------------------------------------------
# H contract
# ------------------------------------------------------------------------------------------------


def section_h() -> None:
    api = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml").read_text()
    )
    block = api.get("x-byoc-kubernetes") or {}
    check("H1", "zero HTTP paths (internal worker contract only)", api["paths"] == {})
    check(
        "H2",
        "declared module exists and declares the class",
        (ROOT / block.get("module", "-")).is_file()
        and getattr(bk, block.get("class", "-"), None) is bk.BYOCKubernetesProvider,
    )
    check(
        "H3",
        "declared provider kind",
        block.get("provider")
        == bk.PROVIDER_KIND
        == bk.BYOCKubernetesProvider.kind
        == "byoc_kubernetes",
    )
    check(
        "H4",
        "declared operations equal the module and are coroutines",
        tuple(block.get("operations", ())) == bk.OPERATIONS
        and all(
            asyncio.iscoroutinefunction(getattr(bk.BYOCKubernetesProvider, o))
            for o in bk.OPERATIONS
        ),
    )
    check(
        "H5",
        "declared refusal codes equal the module",
        tuple(block.get("refusal_codes", ())) == bk.REFUSAL_CODES,
    )
    check(
        "H6",
        "declared blocked codes equal the module",
        tuple(block.get("blocked_codes", ())) == bk.BLOCKED_CODES,
    )
    check(
        "H7",
        "declared job states equal the module",
        tuple(block.get("job_states", ())) == bk.JOB_STATES,
    )
    check(
        "H8",
        "declared tenant labels equal the module",
        block.get("tenant_labels") == [bk.ORGANIZATION_LABEL, bk.PROJECT_LABEL, bk.LEASE_LABEL],
    )
    check(
        "H9",
        "declared statuses and exit codes",
        block.get("statuses")
        == {
            "AVAILABLE": 0,
            "ESTIMATED": 0,
            "SUBMITTED": 0,
            "STATUS": 0,
            "LOGS": 0,
            "TERMINATED": 0,
            "REFUSED": 3,
            "BLOCKED": 3,
            "USAGE_ERROR": 2,
        },
    )
    check(
        "H10",
        "declared worker entry and commands",
        block.get("worker_entry") == "python -m workers.training byoc-kubernetes"
        and block.get("commands") == ["validate", "estimate", "submit", "status", "logs", "cancel"],
    )
    check(
        "H11",
        "declared admission is FTF-0805's function",
        block.get("admission")
        == "workers/training/provisioning_security_policies.py#admit_provisioning",
    )
    check(
        "H12",
        "refusal and blocked codes are disjoint",
        not set(bk.REFUSAL_CODES) & set(bk.BLOCKED_CODES),
    )


# ------------------------------------------------------------------------------------------------
# I the pod passes FTF-0805's REAL admission decision (its scripted cluster)
# ------------------------------------------------------------------------------------------------


def _load_0805():
    spec = importlib.util.spec_from_file_location(
        "t0805", ROOT / "tests" / "tasks" / "test_ftf_0805.py"
    )
    mod = importlib.util.module_from_spec(spec)
    out = io.StringIO()
    with redirect_stdout(out):
        spec.loader.exec_module(mod)
    return mod


def section_i() -> None:
    t0805 = _load_0805()
    for tag, gpus in (("I1", 0), ("I2", 2)):
        fc = t0805.FakeCluster()
        k = FakeK8s()
        k.nodes = [node("2")]
        k.daemonsets = [plugin()]
        p = bk.BYOCKubernetesProvider(
            job_leases=JobLeases(),
            identity_key=IDENTITY_KEY,
            kubectl=k,
            organization_id=ORG,
            project_id=PROJ,
            namespace=NS,
            admission=policy(),
            clock=Clock(),
            admit=lambda t, _k, fc=fc, **kw: psp.admit_provisioning(t, fc, **kw),
        )
        r = p.provision_now(request(gpu_count=gpus))
        check(
            tag,
            f"gpu_count={gpus}: the real admit_provisioning ADMITS the provider's pod and the Job is created",
            isinstance(r, bk.KubernetesJobLease) and len(r.server_defaulted_pod_spec_digest) == 64,
        )
    fc = t0805.FakeCluster()
    fc.namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] = "privileged"
    k = FakeK8s()
    p = bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=k,
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        admission=policy(),
        clock=Clock(),
        admit=lambda t, _k, **kw: psp.admit_provisioning(t, fc, **kw),
    )
    r = p.provision_now(request())
    check(
        "I3",
        "the real admit_provisioning on a privileged namespace -> admission_blocked, no Job",
        is_blocked(r, "admission_blocked", "provision")
        and "psa_enforce_not_restricted" in {f["code"] for f in r.findings}
        and not creates(k),
    )


def section_j() -> None:
    """The async Section 18 surface runs the same code off the event loop."""
    k = FakeK8s()
    p = provider(k)
    lease = asyncio.run(p.provision(request()))
    check("J1", "async provision", isinstance(lease, bk.KubernetesJobLease))
    check(
        "J2",
        "async get_status",
        isinstance(asyncio.run(p.get_status(lease.lease_id)), bk.KubernetesJobStatus),
    )
    add_pod(k, lease, "p", "t")
    k.logs["p"] = "abc"
    logs = asyncio.run(p.get_logs(lease.lease_id, 2))
    check(
        "J3",
        "async get_logs passes the limit",
        isinstance(logs, bk.KubernetesJobLogs) and logs.text == "ab",
    )
    check(
        "J4",
        "async get_logs default limit",
        asyncio.run(p.get_logs(lease.lease_id)).limit_bytes == bk.DEFAULT_LOG_BYTES,
    )
    check(
        "J5",
        "async terminate",
        isinstance(asyncio.run(p.terminate(lease.lease_id)), bk.KubernetesJobCancelled),
    )
    rd = bk._refused("get_logs", "job_not_found", "d").to_dict()
    check(
        "J6",
        "refused to_dict",
        rd
        == {
            "provider": "byoc_kubernetes",
            "status": "REFUSED",
            "operation": "get_logs",
            "code": "job_not_found",
            "detail": "d",
        },
    )
    check(
        "J7",
        "_first_line falls back to stdout and to empty",
        bk._first_line(R(2, "out\nmore", "")) == "exit 2: out"
        and bk._first_line(R(3, "", "")) == "exit 3: ",
    )
    check(
        "J8",
        "_digest is order independent",
        bk._digest({"a": 1, "b": 2}) == bk._digest({"b": 2, "a": 1}) and len(bk._digest({})) == 64,
    )


def section_k() -> None:
    """Exact matches only (no case/whitespace tolerance), and failed reads never parse stdout."""
    check(
        "K1",
        "_first_line strips both ends of the first line",
        bk._first_line(R(1, "", "  \n  boom  \n")) == "exit 1: boom",
    )
    for tag, op, code in (
        ("K2", " provision", "job_not_found"),
        ("K3", "PROVISION", "job_not_found"),
        ("K4", "provision", "Job_Not_Found"),
        ("K5", "provision", "job_not_found "),
    ):
        try:
            bk.KubernetesJobRefused("byoc_kubernetes", "REFUSED", op, code, "")
            check(tag, f"Refused({op!r}, {code!r}) cannot be built", False)
        except ValueError:
            check(tag, f"Refused({op!r}, {code!r}) cannot be built", True)
        blocked_code = code.replace("job_not_found", "cluster_unreachable").replace(
            "Job_Not_Found", "Cluster_Unreachable"
        )
        try:
            bk.KubernetesJobBlocked("byoc_kubernetes", "BLOCKED", op, blocked_code, "", False)
            check(tag, f"Blocked({op!r}, {blocked_code!r}) cannot be built", False)
        except ValueError:
            check(tag, f"Blocked({op!r}, {blocked_code!r}) cannot be built", True)
    k = FakeK8s()
    owned = json.dumps({"metadata": {"labels": {bk.ORGANIZATION_LABEL: ORG}}})
    k.fail["namespace"] = R(1, owned, "boom")
    r = provider(k).provision_now(request())
    check(
        "K6",
        "a failed get is unreachable even when its stdout looks like an object",
        is_blocked(r, "cluster_unreachable", "provision") and "boom" in r.detail,
    )


def section_l() -> None:
    """Control-plane rulings on the review advisories: A2 status, A3 NotFound form, A4 malformed
    answers and a raising admission, A5 a vanished pod, A6 the unpinned faults."""
    k = FakeK8s()
    lease = submitted(k)
    p = provider(k)
    job = k.jobs[lease.job_name]
    for tag, desc, status in (
        ("L1", "Complete Unknown", {"conditions": [{"type": "Complete", "status": "Unknown"}]}),
        ("L2", "Failed Unknown", {"conditions": [{"type": "Failed", "status": "Unknown"}]}),
        ("L3", "Suspended Unknown", {"conditions": [{"type": "Suspended", "status": "Unknown"}]}),
        ("L4", "Suspended True", {"conditions": [{"type": "Suspended", "status": "True"}]}),
        (
            "L5",
            "Complete and Failed both True",
            {
                "conditions": [
                    {"type": "Complete", "status": "True"},
                    {"type": "Failed", "status": "True"},
                ]
            },
        ),
        ("L6", "conditions not a list", {"conditions": {"type": "Complete"}}),
        ("L6b", "conditions a number", {"conditions": 5}),
        ("L7", "a non-object condition", {"conditions": ["junk"]}),
        ("L8", "a condition without a type", {"conditions": [{"status": "True"}]}),
        (
            "L9",
            "a condition status outside True/False/Unknown",
            {"conditions": [{"type": "Complete", "status": "yes"}]},
        ),
        ("L10", "status is a list", []),
        ("L11", "status is null", None),
    ):
        job["status"] = status
        check(
            tag,
            f"{desc} -> job_state_unknown, never pending",
            is_blocked(p.get_status_now(lease.lease_id), "job_state_unknown", "get_status"),
        )
    job["status"] = {"conditions": [{"type": "Suspended", "status": "False"}], "ready": 1}
    check(
        "L12",
        "Suspended False does not block: running",
        p.get_status_now(lease.lease_id).state == "running",
    )
    job["status"] = {"conditions": [{"type": "PodDisruptionCondition", "status": "Unknown"}]}
    check(
        "L13",
        "Unknown on a non-decisive condition stays pending",
        p.get_status_now(lease.lease_id).state == "pending",
    )
    job.pop("status")
    check(
        "L14",
        "a Job with no status yet is pending",
        p.get_status_now(lease.lease_id).state == "pending",
    )

    # A3: only kubectl's exact structured form counts as NotFound / AlreadyExists.
    check(
        "L15",
        "structured NotFound on any line",
        bk._api_error(
            R(1, "", 'Warning: x\nError from server (NotFound): jobs.batch "a" not found'),
            "NotFound",
        ),
    )
    for tag, err in (
        ("L16", "error: NotFound"),
        ("L17", "Unable to connect to the server: proxy says NotFound"),
        ("L18", " Error from server (NotFound): leading space"),
        ("L19", "Error from server (NotFoundish): x"),
    ):
        check(tag, f"{err!r} is not a NotFound", not bk._api_error(R(1, "", err), "NotFound"))
    kk, aa = FakeK8s(), Admit()
    kk.fail["job"] = R(1, "", "error: the server reported NotFound for the proxy")
    r = provider(kk, aa).provision_now(request())
    check(
        "L20",
        "an unstructured NotFound on the holder read -> cluster_unreachable, no create",
        is_blocked(r, "cluster_unreachable", "provision") and not aa.calls and not creates(kk),
    )
    kk = FakeK8s()
    kk.fail["create"] = R(1, "", "error: AlreadyExists in some webhook message")
    r = provider(kk).provision_now(request())
    check(
        "L21",
        "an unstructured AlreadyExists -> job_create_failed (no replay read)",
        is_blocked(r, "job_create_failed", "provision"),
    )
    kk = FakeK8s()
    l3 = submitted(kk)
    ann3 = copy.deepcopy(kk.jobs[l3.job_name]["metadata"]["annotations"])
    kk.jobs.clear()
    kk.fail["delete"] = R(1, "", "error: NotFound-ish failure")
    orig = kk.__call__

    def listed_once(args, *, stdin=None, timeout=60.0):
        if "jobs" in args and not getattr(listed_once, "done", False):
            listed_once.done = True
            return R(
                0,
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": l3.job_name,
                                    "uid": "u",
                                    "annotations": ann3,
                                    "creationTimestamp": "2026-12-01T12:00:00Z",
                                    "labels": {
                                        bk.ORGANIZATION_LABEL: ORG,
                                        bk.PROJECT_LABEL: PROJ,
                                        bk.LEASE_LABEL: l3.lease_id,
                                    },
                                }
                            }
                        ]
                    }
                ),
                "",
            )
        return orig(args, stdin=stdin, timeout=timeout)

    r = provider(listed_once).terminate_now(l3.lease_id)
    check(
        "L22",
        "an unstructured NotFound on delete -> termination_unverified",
        is_blocked(r, "termination_unverified", "terminate") and "NotFound-ish" in r.detail,
    )

    # A4: malformed node lists and a raising / empty admission are typed BLOCKED.
    for tag, desc, nodes_out in (
        ("L23", "items is an object", {"items": {"a": 1}}),
        ("L23b", "items is a number", {"items": 5}),
        ("L23c", "conditions is a number", {"items": [{"status": {"conditions": 5}}]}),
        (
            "L23d",
            "conditions is an object",
            {"items": [{"status": {"conditions": {"type": "Ready"}}}]},
        ),
        ("L24", "a node is a string", {"items": ["node"]}),
        ("L25", "a node status is a list", {"items": [{"status": []}]}),
        ("L26", "conditions hold a string", {"items": [{"status": {"conditions": ["x"]}}]}),
        (
            "L27",
            "allocatable is a list",
            {
                "items": [
                    {
                        "status": {
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "allocatable": [],
                        }
                    }
                ]
            },
        ),
    ):
        kk, aa = FakeK8s(), Admit()
        kk.fail["nodes"] = R(0, json.dumps(nodes_out), "")
        r = provider(kk, aa).provision_now(request(gpu_count=1))
        check(
            tag,
            f"{desc} -> cluster_unreachable (malformed node list), no admission",
            is_blocked(r, "cluster_unreachable", "provision")
            and "malformed node list" in r.detail
            and not aa.calls,
        )

    kk = FakeK8s()
    kk.daemonsets = [plugin()]
    kk.nodes = [
        {
            "metadata": {"name": "gpu-null-spec"},
            "spec": None,
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {psp.GPU_RESOURCE: "1"},
            },
        }
    ]
    check(
        "L27b",
        "null spec on a Ready GPU node counts as absent (the node is used)",
        isinstance(provider(kk).provision_now(request(gpu_count=1)), bk.KubernetesJobLease),
    )

    class Boom(Admit):
        def __call__(self, *a, **kw):
            raise RuntimeError("probe pod crashed")

    kk = FakeK8s()
    r = provider(kk, Boom()).provision_now(request())
    check(
        "L28",
        "an admission that raises -> admission_blocked naming the error type, no Job",
        is_blocked(r, "admission_blocked", "provision")
        and "RuntimeError" in r.detail
        and not creates(kk),
    )

    class Nothing(Admit):
        def __call__(self, *a, **kw):
            return None

    kk = FakeK8s()
    r = provider(kk, Nothing()).provision_now(request())
    check(
        "L29",
        "an admission that returns no result -> admission_blocked, no Job",
        is_blocked(r, "admission_blocked", "provision")
        and "no result" in r.detail
        and not creates(kk),
    )

    # A5: a pod deleted between list and logs.
    kk = FakeK8s()
    l5 = submitted(kk)
    add_pod(kk, l5, "gone", "t")
    kk.fail["logs"] = R(1, "", 'Error from server (NotFound): pods "gone" not found')
    r = provider(kk).get_logs_now(l5.lease_id)
    check(
        "L30",
        "a pod gone before its log is read -> logs_not_available",
        is_refused(r, "logs_not_available", "get_logs") and "gone" in r.detail,
    )

    # A6 (F59): admission-policy labels can never override the tenant labels on the pod.
    kk, aa = FakeK8s(), Admit()
    hostile = policy(
        job_labels={
            **JOB_LABELS,
            bk.ORGANIZATION_LABEL: OTHER_ORG,
            bk.PROJECT_LABEL: OTHER_PROJ,
            bk.LEASE_LABEL: "11111111-0000-4000-8000-000000000000",
        }
    )
    lease6 = provider(kk, aa, adm=hostile).provision_now(request())
    labels = aa.calls[0][2]["metadata"]["labels"]
    check(
        "L31",
        "the pod's tenant and lease labels are the provider's own",
        labels[bk.ORGANIZATION_LABEL] == ORG
        and labels[bk.PROJECT_LABEL] == PROJ
        and labels[bk.LEASE_LABEL] == lease6.lease_id,
    )
    # A6 (F64): an existing job is never replayed into a namespace that is no longer assigned.
    kk = FakeK8s()
    submitted(kk)
    kk.namespace["metadata"]["labels"][bk.PROJECT_LABEL] = OTHER_PROJ
    r = provider(kk).provision_now(request())
    check(
        "L32",
        "replay re-checks the namespace assignment first",
        is_refused(r, "namespace_not_assigned_to_tenant", "provision"),
    )


# ------------------------------------------------------------------------------------------------
# Q  round 2 (L2 return): B1 admission sees the job pod's full labels, B2 redacted and bounded
#    logs, B3 namespace re-check before create, live template read-back, 1.31 conditions
# ------------------------------------------------------------------------------------------------


def section_q() -> None:
    t0805 = _load_0805()
    # B1(a): the admission target, and so every probe pod, carries the job pod's full label set.
    k, aa = FakeK8s(), Admit()
    lease = submitted(k, aa)
    target, _, pod, _ = aa.calls[0]
    full = {
        **JOB_LABELS,
        bk.ORGANIZATION_LABEL: ORG,
        bk.PROJECT_LABEL: PROJ,
        bk.LEASE_LABEL: lease.lease_id,
    }
    check(
        "Q1",
        "admission's job_labels == the Job template's pod labels",
        dict(target.job_labels)
        == full
        == pod["metadata"]["labels"]
        == _without_controller(k.jobs[lease.job_name]["spec"]["template"]["metadata"]["labels"]),
    )
    fc = t0805.FakeCluster()
    k = FakeK8s()
    p = bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=k,
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        admission=policy(),
        clock=Clock(),
        admit=lambda t, _k, fc=fc, **kw: psp.admit_provisioning(t, fc, **kw),
    )
    r = p.provision_now(request())
    probe_pods = [
        json.loads(c[1]) for c in fc.calls if "create" in c[0] and "--dry-run=server" not in c[0]
    ]
    check(
        "Q2",
        "every probe pod FTF-0805 launched carries the tenant and lease labels too",
        isinstance(r, bk.KubernetesJobLease)
        and probe_pods
        and all(
            {k_: v for k_, v in pp["metadata"]["labels"].items() if k_ != psp.PROBE_LABEL}
            == {
                **JOB_LABELS,
                bk.ORGANIZATION_LABEL: ORG,
                bk.PROJECT_LABEL: PROJ,
                bk.LEASE_LABEL: r.lease_id,
            }
            for pp in probe_pods
        ),
    )
    # B1 scenario: a policy that selects only the tenant label and opens egress.
    for tag, selector in (
        ("Q3", {"matchLabels": {bk.ORGANIZATION_LABEL: ORG}}),
        ("Q4", {"matchLabels": {"batch.kubernetes.io/job-name": "sovra-job-anything"}}),
    ):
        fc = t0805.FakeCluster()
        fc.netpols.append(
            {
                "metadata": {"name": "tenant-open"},
                "spec": {"podSelector": selector, "policyTypes": ["Egress"], "egress": [{}]},
            }
        )
        k = FakeK8s()
        p = bk.BYOCKubernetesProvider(
            job_leases=JobLeases(),
            identity_key=IDENTITY_KEY,
            kubectl=k,
            organization_id=ORG,
            project_id=PROJ,
            namespace=NS,
            admission=policy(),
            clock=Clock(),
            admit=lambda t, _k, fc=fc, **kw: psp.admit_provisioning(t, fc, **kw),
        )
        r = p.provision_now(request())
        check(
            tag,
            f"an open-egress policy selecting {list(selector['matchLabels'])[0]} -> admission_blocked, no Job",
            is_blocked(r, "admission_blocked", "provision")
            and any(
                f["code"] == "network_policy_egress_open" and f["detail"] == "tenant-open"
                for f in r.findings
            )
            and not creates(k),
        )

    # B2: redaction and a bound enforced by the provider itself.
    k = FakeK8s()
    lease = submitted(k)
    add_pod(k, lease, "p", "t")
    p = provider(k)
    k.logs["p"] = "step 1\npassword=hunter2\naws AKIAIOSFODNN7EXAMPLE\ndone\n"
    r = p.get_logs_now(lease.lease_id)
    check(
        "Q5",
        "secrets in job output are redacted",
        isinstance(r, bk.KubernetesJobLogs)
        and "hunter2" not in r.text
        and "AKIAIOSFODNN7EXAMPLE" not in r.text
        and "[REDACTED]" in r.text
        and "step 1" in r.text
        and r.redacted is True,
    )
    orig = k.__call__

    state_logs = {"size": 100_000}

    def ignores_limit(args, *, stdin=None, timeout=60.0):
        if "logs" in args:
            return R(0, ("y" * 49 + "\n") * (state_logs["size"] // 50), "")
        return orig(args, stdin=stdin, timeout=timeout)

    r = provider(ignores_limit).get_logs_now(lease.lease_id, 100)
    check(
        "Q6",
        "a kubectl that returns more than the limit is cut by the provider",
        r.text == ("y" * 49 + "\n") * 2 and r.byte_count == 100 and r.truncated is True,
    )
    k.logs["p"] = "x" * 9 + " AKIAIOSFODNN7EXAMPLE tail"
    r = provider(k).get_logs_now(lease.lease_id, 20)
    check(
        "Q7",
        "a secret straddling the limit is redacted before the cut (no prefix leaks)",
        "AKIA" not in r.text
        and r.text.startswith("x" * 9 + " ")
        and r.truncated is True
        and r.byte_count <= 20,
    )
    k.logs["p"] = "é" * 10
    r = provider(k).get_logs_now(lease.lease_id, 5)
    check(
        "Q8",
        "a cut inside a multi-byte character drops the partial character",
        r.text == "éé" and r.byte_count == 4 and r.truncated is True,
    )
    k.logs["p"] = "short"
    r = provider(k).get_logs_now(lease.lease_id, 5)
    check(
        "Q9",
        "a log exactly at the limit is not truncated",
        r.text == "short" and r.truncated is False,
    )
    saved = bk.redact_text

    def boom(text):
        raise bk.LogRedactionError

    bk.redact_text = boom
    try:
        r = provider(k).get_logs_now(lease.lease_id)
    finally:
        bk.redact_text = saved
    check(
        "Q10",
        "a redaction failure -> BLOCKED log_redaction_failed, no text",
        is_blocked(r, "log_redaction_failed", "get_logs")
        and "short" not in json.dumps(r.to_dict()),
    )
    k.logs["p"] = " AKIAIOSFODNN7EXAMPLE"
    r = provider(k).get_logs_now(lease.lease_id, 12)
    check(
        "Q9b",
        "a raw log over the limit whose redacted text fits whole is complete, not truncated",
        r.text == " [REDACTED]" and r.truncated is False,
    )
    state_logs["size"] = 0

    def many_keys(args, *, stdin=None, timeout=60.0):
        if "logs" in args:
            return R(0, " AKIAIOSFODNN7EXAMPLE" * 1000, "")
        return orig(args, stdin=stdin, timeout=timeout)

    r = provider(many_keys).get_logs_now(lease.lease_id, 6000)
    check(
        "Q9c",
        "an answer cut at the fetch bound inside a secret: the incomplete line is dropped, no partial key",
        r.truncated is True and r.text == "" and "AKIA" not in r.text,
    )
    exact = (" AKIAIOSFODNN7EXAMPLE\n" * 458) + " AKIAIOSFODNN7EXAMPL"
    assert len(exact.encode()) == 6000 + bk.LOG_FETCH_MARGIN_BYTES

    def cut_exactly(args, *, stdin=None, timeout=60.0):
        if "logs" in args:
            return R(0, exact, "")
        return orig(args, stdin=stdin, timeout=timeout)

    r = provider(cut_exactly).get_logs_now(lease.lease_id, 6000)
    check(
        "Q9d",
        "kubectl's own cut exactly at the fetch bound inside a key: the partial key is dropped",
        "AKIA" not in r.text and r.truncated is True and r.text.endswith("[REDACTED]\n"),
    )
    from packages.security.log_redaction import MAX_TEXT_LENGTH

    check(
        "Q11",
        "the largest fetch stays inside FTF-0904's redaction bound",
        bk.MAX_LOG_BYTES + bk.LOG_FETCH_MARGIN_BYTES <= MAX_TEXT_LENGTH,
    )
    state_logs["size"] = 400_000
    r = provider(ignores_limit).get_logs_now(lease.lease_id, bk.MAX_LOG_BYTES)
    check(
        "Q12",
        "the maximum limit with an oversized kubectl answer still redacts and bounds",
        isinstance(r, bk.KubernetesJobLogs) and r.byte_count == bk.MAX_LOG_BYTES,
    )
    provider(k).get_logs_now(lease.lease_id)
    log_call = [c for c in k.calls if "logs" in c[0]][-1][0]
    check(
        "Q13",
        "kubectl is asked for limit + margin",
        log_call[-1] == f"--limit-bytes={bk.DEFAULT_LOG_BYTES + bk.LOG_FETCH_MARGIN_BYTES}",
    )

    # B3: the namespace changes while admission runs.
    def relabel(k, key, value):
        return lambda: k.namespace["metadata"]["labels"].update({key: value})

    for tag, desc, during in (
        (
            "Q14",
            "relabelled to another organization",
            lambda k: relabel(k, bk.ORGANIZATION_LABEL, OTHER_ORG),
        ),
        (
            "Q15",
            "relabelled to another project",
            lambda k: relabel(k, bk.PROJECT_LABEL, OTHER_PROJ),
        ),
        (
            "Q16",
            "project label removed",
            lambda k: (lambda: k.namespace["metadata"]["labels"].pop(bk.PROJECT_LABEL)),
        ),
        (
            "Q17",
            "deleted and recreated (new uid)",
            lambda k: (lambda: k.namespace["metadata"].update({"uid": "ns-uid-2"})),
        ),
        ("Q18", "deleted", lambda k: (lambda: setattr(k, "namespace", None))),
    ):
        k = FakeK8s()
        r = provider(k, Admit(during=during(k))).provision_now(request())
        check(
            tag,
            f"namespace {desc} during admission -> namespace_changed_during_admission, no Job",
            is_refused(r, "namespace_changed_during_admission", "provision") and not creates(k),
        )
    for tag, desc, evidence in (
        ("Q19", "admission ran against another namespace uid", {"namespace": {"uid": "elsewhere"}}),
        ("Q20", "admission evidence names no namespace", {"job_pod_admitted_digest": "d" * 64}),
        ("Q21", "admission namespace evidence is not an object", {"namespace": "ns-uid-1"}),
    ):
        k = FakeK8s()
        r = provider(k, Admit(evidence=evidence)).provision_now(request())
        check(
            tag,
            f"{desc} -> namespace_changed_during_admission, no Job",
            is_refused(r, "namespace_changed_during_admission", "provision") and not creates(k),
        )
    k = FakeK8s()

    def replaced_before_admission_read():
        k.namespace["metadata"]["uid"] = "ns-uid-2"  # same tenant labels, new object

    r = provider(
        k,
        Admit(
            during=replaced_before_admission_read,
            evidence={"job_pod_admitted_digest": "d" * 64, "namespace": {"uid": "ns-uid-2"}},
        ),
    ).provision_now(request())
    check(
        "Q21b",
        "namespace replaced after the first check (admission and re-check both see the new uid)"
        " -> namespace_changed_during_admission, no Job",
        is_refused(r, "namespace_changed_during_admission", "provision") and not creates(k),
    )
    k = FakeK8s()
    k.namespace["metadata"]["uid"] = ""
    r = provider(k).provision_now(request())
    check(
        "Q22b",
        "a namespace with an empty uid -> BLOCKED, no admission",
        is_blocked(r, "cluster_unreachable", "provision") and not creates(k),
    )
    k = FakeK8s()
    k.namespace["metadata"].pop("uid")
    r = provider(k).provision_now(request())
    check(
        "Q22",
        "a namespace without a uid -> BLOCKED, no admission",
        is_blocked(r, "cluster_unreachable", "provision") and "uid" in r.detail,
    )
    k = FakeK8s()

    def unreachable():
        k.fail["namespace"] = R(1, "", "The connection to the server was refused")

    r = provider(k, Admit(during=unreachable)).provision_now(request())
    check(
        "Q23",
        "the re-check unreadable -> BLOCKED cluster_unreachable, no Job",
        is_blocked(r, "cluster_unreachable", "provision") and not creates(k),
    )

    # Live template read back after create; any drift -> the Job is deleted and verified gone.
    def tmpl(job):
        return job["spec"]["template"]

    for tag, desc, mutate, field in (
        (
            "Q24",
            "a privileged container injected",
            lambda j: tmpl(j)["spec"]["containers"][0]["securityContext"].update(
                {"privileged": True}
            ),
            "containers",
        ),
        (
            "Q25",
            "a hostPath volume injected",
            lambda j: tmpl(j)["spec"]["volumes"].append({"name": "h", "hostPath": {"path": "/"}}),
            "volumes",
        ),
        (
            "Q26",
            "hostNetwork turned on",
            lambda j: tmpl(j)["spec"].update({"hostNetwork": True}),
            "hostNetwork",
        ),
        (
            "Q27",
            "a toleration injected",
            lambda j: tmpl(j)["spec"].update({"tolerations": [{"operator": "Exists"}]}),
            "tolerations",
        ),
        (
            "Q28",
            "a pod label removed",
            lambda j: tmpl(j)["metadata"]["labels"].pop("app"),
            "labels",
        ),
        (
            "Q29",
            "the service account swapped",
            lambda j: tmpl(j)["spec"].update({"serviceAccountName": "default"}),
            "serviceAccountName",
        ),
        (
            "Q30",
            "a sidecar added",
            lambda j: tmpl(j)["spec"]["containers"].append({"name": "side", "image": "x"}),
            "containers",
        ),
        (
            "Q31",
            "a node selector added",
            lambda j: tmpl(j)["spec"].update({"nodeSelector": {"a": "b"}}),
            "nodeSelector",
        ),
        (
            "Q32",
            "the pod security context dropped",
            lambda j: tmpl(j)["spec"].pop("securityContext"),
            "securityContext",
        ),
        ("Q33", "the template removed", lambda j: j["spec"].pop("template"), "template"),
    ):
        k = FakeK8s()
        k.create_mutate = mutate
        r = provider(k).provision_now(request())
        check(
            tag,
            f"{desc} -> job_template_mutated naming {field}, Job deleted and verified gone",
            is_blocked(r, "job_template_mutated", "provision")
            and field in r.detail
            and not k.jobs
            and any("delete" in c[0] for c in k.calls),
        )
    for tag, desc, mutate in (
        (
            "Q33b",
            "a controller label with another job's uid",
            lambda j: tmpl(j)["metadata"]["labels"].update(
                {"batch.kubernetes.io/controller-uid": "someone-else"}
            ),
        ),
        (
            "Q33c",
            "a controller job-name label naming another job",
            lambda j: tmpl(j)["metadata"]["labels"].update({"job-name": "other"}),
        ),
        (
            "Q33d",
            "an unknown extra template label",
            lambda j: tmpl(j)["metadata"]["labels"].update({"team": "x"}),
        ),
        (
            "Q33e",
            "a tenant label rewritten",
            lambda j: tmpl(j)["metadata"]["labels"].update({bk.PROJECT_LABEL: OTHER_PROJ}),
        ),
    ):
        k = FakeK8s()
        k.create_mutate = mutate
        r = provider(k).provision_now(request())
        check(
            tag,
            f"{desc} -> job_template_mutated (labels), Job deleted",
            is_blocked(r, "job_template_mutated", "provision")
            and "labels" in r.detail
            and not k.jobs,
        )
    k = FakeK8s()
    k.create_mutate = lambda j: [
        tmpl(j)["metadata"]["labels"].pop(key) for key in bk._CONTROLLER_LABELS
    ]
    check(
        "Q33f",
        "an API server that adds no controller labels (older clusters) is not drift",
        isinstance(provider(k).provision_now(request()), bk.KubernetesJobLease),
    )
    k = FakeK8s()
    check(
        "Q33g",
        "the controller's own labels, with this Job's name and uid, are not drift",
        isinstance(provider(k).provision_now(request()), bk.KubernetesJobLease)
        and all(
            key in next(iter(k.jobs.values()))["spec"]["template"]["metadata"]["labels"]
            for key in bk._CONTROLLER_LABELS
        ),
    )
    k = FakeK8s()
    k.create_mutate = lambda j: tmpl(j)["spec"].update({"hostPID": True})
    k.delete_keeps = True
    r = provider(k).provision_now(request())
    check(
        "Q34",
        "drift and a deletion that does not take -> termination_unverified naming both",
        is_blocked(r, "termination_unverified", "provision")
        and "hostPID" in r.detail
        and "remain" in r.detail,
    )
    k = FakeK8s()
    orig_k = k.__call__
    state = {"creates": 0}

    def read_back_fails(args, *, stdin=None, timeout=60.0):
        if "create" in args:
            state["creates"] += 1
        if "get" in args and "job" in args and state["creates"]:
            return R(1, "", "The connection to the server was refused")
        return orig_k(args, stdin=stdin, timeout=timeout)

    r = provider(read_back_fails).provision_now(request())
    check(
        "Q35",
        "the live Job cannot be read back -> cluster_unreachable (not a template finding), Job deleted",
        is_blocked(r, "cluster_unreachable", "provision")
        and "could not be read back and was deleted" in r.detail
        and "refused" in r.detail
        and not k.jobs,
    )
    k = FakeK8s()
    k.delete_keeps = True
    orig_k2 = k.__call__
    state2 = {"creates": 0}

    def read_back_fails_and_stays(args, *, stdin=None, timeout=60.0):
        if "create" in args:
            state2["creates"] += 1
        if "get" in args and "job" in args and state2["creates"]:
            return R(1, "", "The connection to the server was refused")
        return orig_k2(args, stdin=stdin, timeout=timeout)

    r = provider(read_back_fails_and_stays).provision_now(request())
    check(
        "Q35b",
        "an unreadable read-back whose cleanup is not verified -> termination_unverified",
        is_blocked(r, "termination_unverified", "provision")
        and "could not be read back" in r.detail
        and "remain" in r.detail,
    )
    k, aa = FakeK8s(), Admit()
    r = provider(k, aa).provision_now(request())
    check(
        "Q36",
        "no drift -> the lease, and the live Job was read back",
        isinstance(r, bk.KubernetesJobLease)
        and sum(1 for c in k.calls if c[0][:4] == ("-n", NS, "get", "job")) == 2,
    )
    check(
        "Q36b",
        "the controller labels map to the Job's own uid and name (as the API server sets them)",
        bk._CONTROLLER_LABELS
        == {
            "controller-uid": "uid",
            "batch.kubernetes.io/controller-uid": "uid",
            "job-name": "name",
            "batch.kubernetes.io/job-name": "name",
        },
    )
    k = FakeK8s()
    orig_r = k.__call__
    seen_create = {"done": False}

    def recreated(args, *, stdin=None, timeout=60.0):
        out = orig_r(args, stdin=stdin, timeout=timeout)
        if "create" in args:
            seen_create["done"] = True
        elif seen_create["done"] and "get" in args and "job" in args and out.returncode == 0:
            job = json.loads(out.stdout)
            job["metadata"]["uid"] = "recreated-uid"
            seen_create["done"] = False
            return R(0, json.dumps(job), "")
        return out

    r = provider(recreated).provision_now(request())
    check(
        "Q36c",
        "a Job deleted and recreated under the same name before the read-back -> drift (uid)",
        is_blocked(r, "job_template_mutated", "provision") and "uid" in r.detail and not k.jobs,
    )
    check(
        "Q37",
        "the compared fields include every Section 20 control",
        {
            "containers",
            "initContainers",
            "volumes",
            "securityContext",
            "serviceAccountName",
            "automountServiceAccountToken",
            "hostNetwork",
            "hostPID",
            "hostIPC",
        }
        <= set(bk._TEMPLATE_FIELDS),
    )

    # Kubernetes 1.31 Job conditions.
    k = FakeK8s()
    lease = submitted(k)
    job = k.jobs[lease.job_name]
    p = provider(k)

    def conds(*pairs):
        return {"conditions": [{"type": t, "status": v} for t, v in pairs], "active": 1, "ready": 1}

    for tag, status, want in (
        ("Q38", conds(("FailureTarget", "True")), "failing"),
        ("Q39", conds(("SuccessCriteriaMet", "True")), "succeeding"),
        ("Q40", conds(("FailureTarget", "True"), ("Failed", "True")), "failed"),
        ("Q41", conds(("SuccessCriteriaMet", "True"), ("Complete", "True")), "succeeded"),
        ("Q42", conds(("FailureTarget", "False"), ("SuccessCriteriaMet", "False")), "running"),
    ):
        job["status"] = status
        r = p.get_status_now(lease.lease_id)
        check(
            tag,
            f"{[c['type'] + '=' + c['status'] for c in status['conditions']]} -> {want}",
            isinstance(r, bk.KubernetesJobStatus) and r.state == want,
        )
    for tag, status in (
        ("Q43", conds(("Complete", "True"), ("FailureTarget", "True"))),
        ("Q44", conds(("Failed", "True"), ("SuccessCriteriaMet", "True"))),
        ("Q45", conds(("FailureTarget", "True"), ("SuccessCriteriaMet", "True"))),
        ("Q46", conds(("FailureTarget", "Unknown"))),
        ("Q47", conds(("SuccessCriteriaMet", "Unknown"))),
        ("Q48", conds(("Complete", "False"), ("Complete", "True"))),
    ):
        job["status"] = status
        check(
            tag,
            f"{[c['type'] + '=' + c['status'] for c in status['conditions']]} -> job_state_unknown",
            is_blocked(p.get_status_now(lease.lease_id), "job_state_unknown", "get_status"),
        )
    check(
        "Q49",
        "the job states include failing and succeeding",
        {"failing", "succeeding"} <= set(bk.JOB_STATES),
    )
    check(
        "Q50",
        "the server-defaulted pod spec digest is named as such",
        bk.ADMISSION_ANNOTATION == "sovra.io/server-defaulted-pod-spec-digest"
        and "server_defaulted_pod_spec_digest" in bk.KubernetesJobLease.__dataclass_fields__
        and "admitted_pod_digest" not in bk.KubernetesJobLease.__dataclass_fields__,
    )


# ------------------------------------------------------------------------------------------------
# P  slice P2: validate(), the GPU node pool, device plugins, taints, isolation, advisories
# ------------------------------------------------------------------------------------------------

GPU_TAINT = {"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"}


def section_p() -> None:
    # validate on a CPU-only cluster: AVAILABLE, GPU pool reported not ready with its blocker.
    k = FakeK8s()
    v = provider(k).validate_now()
    check(
        "P1",
        "validate -> AVAILABLE",
        isinstance(v, bk.KubernetesClusterValidation)
        and v.status == "AVAILABLE"
        and v.provider == "byoc_kubernetes",
    )
    d = v.to_dict()
    check(
        "P2",
        "validate names the cluster, tenant, namespace and time",
        d["provider"] == "byoc_kubernetes"
        and d["status"] == "AVAILABLE"
        and d["server_version"] == "v1.31.2"
        and d["kube_system_uid"] == "ks-uid"
        and d["organization_id"] == ORG
        and d["project_id"] == PROJ
        and d["namespace"] == NS
        and d["gpu_toleration_keys"] == ["nvidia.com/gpu"]
        and d["observed_at"].startswith("2026-12-01"),
    )
    pool = d["gpu_pool"]
    check(
        "P3",
        "a CPU-only cluster: no GPU node, no plugin, not ready, the blocker names both",
        pool["nodes"] == []
        and pool["device_plugins"] == []
        and pool["max_eligible_gpus"] == 0
        and pool["ready"] is False
        and "no ready NVIDIA device plugin" in pool["blocker"]
        and "no eligible node advertises 1" in pool["blocker"],
    )
    # validate on a GPU cluster.
    k = gpu_cluster("4", taints=[GPU_TAINT], product="NVIDIA-A100-SXM4-80GB")
    v = provider(k).validate_now()
    pool = v.to_dict()["gpu_pool"]
    check(
        "P4",
        "a GPU cluster: the node is reported from its live object",
        pool["nodes"]
        == [
            {
                "name": "gpu-1",
                "allocatable_gpus": 4,
                "product": "NVIDIA-A100-SXM4-80GB",
                "memory_mib": None,
                "memory_provenance": "absent",
                "ready": True,
                "schedulable": True,
                "blocking_taints": [["nvidia.com/gpu", "present", "NoSchedule"]],
                "untolerated_taints": [],
                "eligible": True,
                "device_plugin_ready": True,
            }
        ],
    )
    check(
        "P5",
        "the device plugin is reported, the pool is ready",
        pool["device_plugins"]
        == [
            {
                "namespace": "kube-system",
                "name": "nvidia-device-plugin",
                "desired": 1,
                "ready": 1,
                "ready_nodes": ["gpu-1"],
            }
        ]
        and pool["ready"] is True
        and pool["blocker"] is None
        and pool["max_eligible_gpus"] == 4,
    )
    calls = [c[0] for c in k.calls]
    check(
        "P6",
        "validate reads version, kube-system, the namespace, nodes and every namespace's DaemonSets",
        ("version", "-o", "json") in calls
        and ("get", "nodes", "-o", "json") in calls
        and ("get", "daemonsets", "--all-namespaces", "-o", "json") in calls
        and ("get", "namespace", "kube-system", "-o", "json") in calls,
    )
    # validate refusals and unreadable answers.
    for tag, desc, key, res in (
        ("P7", "version refused", "version", R(1, "", "The connection to the server was refused")),
        ("P8", "version not JSON", "version", R(0, "nope", "")),
        (
            "P9",
            "version without gitVersion",
            "version",
            R(0, json.dumps({"serverVersion": {}}), ""),
        ),
        ("P10", "version a list", "version", R(0, "[]", "")),
        ("P11", "kube-system unreadable", "kube-system", R(1, "", "Forbidden")),
        ("P12", "kube-system without uid", "kube-system", R(0, json.dumps({"metadata": {}}), "")),
        (
            "P12b",
            "kube-system with an empty uid",
            "kube-system",
            R(0, json.dumps({"metadata": {"uid": ""}}), ""),
        ),
        (
            "P13",
            "kube-system metadata a list",
            "kube-system",
            R(0, json.dumps({"metadata": [1]}), ""),
        ),
        (
            "P13b",
            "kube-system NotFound",
            "kube-system",
            R(1, "", 'Error from server (NotFound): namespaces "kube-system" not found'),
        ),
        (
            "P14",
            "nodes forbidden",
            "nodes",
            R(1, "", "Error from server (Forbidden): nodes is forbidden"),
        ),
        (
            "P15",
            "daemonsets forbidden",
            "daemonsets",
            R(1, "", "Error from server (Forbidden): daemonsets.apps is forbidden"),
        ),
        ("P16", "node list without items", "nodes", R(0, "{}", "")),
        (
            "P17",
            "node list NotFound",
            "nodes",
            R(
                1,
                "",
                "Error from server (NotFound): the server could not find the requested resource",
            ),
        ),
        (
            "P18",
            "daemonset list without items",
            "daemonsets",
            R(0, json.dumps({"kind": "List"}), ""),
        ),
    ):
        kk = FakeK8s()
        kk.fail[key] = res
        r = provider(kk).validate_now()
        code = "cluster_permission_denied" if "(Forbidden)" in res.stderr else "cluster_unreachable"
        check(
            tag,
            f"validate: {desc} -> BLOCKED {code}",
            is_blocked(r, code, "validate"),
        )
    kk = FakeK8s()
    kk.namespace["metadata"]["labels"].pop(bk.PROJECT_LABEL)
    check(
        "P19",
        "validate: an unbound namespace -> namespace_project_unbound",
        is_refused(provider(kk).validate_now(), "namespace_project_unbound", "validate"),
    )
    check(
        "P20",
        "validate: another organization -> namespace_not_assigned_to_tenant",
        is_refused(
            provider(FakeK8s(), org=OTHER_ORG).validate_now(),
            "namespace_not_assigned_to_tenant",
            "validate",
        ),
    )
    kk = FakeK8s()
    kk.fail["version"] = R(1, "", "boom here")
    check(
        "P21",
        "the unreachable detail is kubectl's first line",
        "boom here" in provider(kk).validate_now().detail,
    )

    # Eligibility, taints and tolerations.
    for tag, desc, taints, keys, eligible in (
        ("P22", "the GPU taint on the approved key", [GPU_TAINT], ("nvidia.com/gpu",), True),
        (
            "P23",
            "a NoExecute taint on the approved key",
            [{"key": "nvidia.com/gpu", "effect": "NoExecute"}],
            ("nvidia.com/gpu",),
            True,
        ),
        (
            "P24",
            "a foreign NoSchedule taint",
            [{"key": "dedicated", "value": "team-a", "effect": "NoSchedule"}],
            ("nvidia.com/gpu",),
            False,
        ),
        (
            "P25",
            "a foreign taint on an approved key",
            [{"key": "dedicated", "value": "team-a", "effect": "NoSchedule"}],
            ("nvidia.com/gpu", "dedicated"),
            True,
        ),
        (
            "P26",
            "a PreferNoSchedule taint is not blocking",
            [{"key": "x", "value": "y", "effect": "PreferNoSchedule"}],
            ("nvidia.com/gpu",),
            True,
        ),
        (
            "P26b",
            "a taint key differing only in case from an approved key",
            [{"key": "Dedicated", "value": "x", "effect": "NoSchedule"}],
            ("nvidia.com/gpu", "dedicated"),
            False,
        ),
        (
            "P27",
            "the control-plane taint",
            [{"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}],
            ("nvidia.com/gpu",),
            False,
        ),
    ):
        kk = gpu_cluster("2", taints=taints)
        p = bk.BYOCKubernetesProvider(
            job_leases=JobLeases(),
            identity_key=IDENTITY_KEY,
            kubectl=kk,
            organization_id=ORG,
            project_id=PROJ,
            namespace=NS,
            admission=policy(),
            clock=Clock(),
            admit=Admit(),
            gpu_toleration_keys=keys,
        )
        r = p.provision_now(request(gpu_count=2))
        if eligible:
            check(tag, f"{desc} -> eligible, submitted", isinstance(r, bk.KubernetesJobLease))
        else:
            check(
                tag,
                f"{desc} -> ineligible -> gpu_capacity_unavailable",
                is_blocked(r, "gpu_capacity_unavailable", "provision", external=True)
                and r.evidence["gpu_pool"]["nodes"][0]["untolerated_taints"],
            )
    kk, aa = (
        gpu_cluster(
            "2",
            taints=[
                GPU_TAINT,
                {"key": "nvidia.com/gpu", "effect": "NoExecute"},
                {"key": "x", "value": "y", "effect": "PreferNoSchedule"},
            ],
        ),
        Admit(),
    )
    provider(kk, aa).provision_now(request(gpu_count=2))
    spec = aa.calls[0][2]["spec"]
    check(
        "P28",
        "the pod tolerates exactly the node's blocking taints: Equal with a value, Exists without",
        spec["tolerations"]
        == [
            {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoExecute"},
            {
                "key": "nvidia.com/gpu",
                "operator": "Equal",
                "value": "present",
                "effect": "NoSchedule",
            },
        ],
    )
    kk, aa = FakeK8s(), Admit()
    kk.daemonsets = [plugin()]
    kk.nodes = [
        node(
            "1",
            name="small",
            taints=[{"key": "nvidia.com/gpu", "value": "small", "effect": "NoSchedule"}],
        ),
        node(
            "2",
            name="big",
            taints=[{"key": "nvidia.com/gpu", "value": "big", "effect": "NoSchedule"}],
        ),
        node(
            "4",
            name="cordoned",
            unschedulable=True,
            taints=[{"key": "nvidia.com/gpu", "value": "cordoned", "effect": "NoSchedule"}],
        ),
    ]
    provider(kk, aa).provision_now(request(gpu_count=2))
    check(
        "P29",
        "only taints of eligible nodes large enough for the job are tolerated",
        aa.calls[0][2]["spec"]["tolerations"]
        == [{"key": "nvidia.com/gpu", "operator": "Equal", "value": "big", "effect": "NoSchedule"}],
    )
    kk, aa = gpu_cluster("2"), Admit()
    provider(kk, aa).provision_now(request(gpu_count=1))
    check(
        "P30",
        "an untainted GPU node -> no tolerations key at all",
        "tolerations" not in aa.calls[0][2]["spec"],
    )
    kk, aa = FakeK8s(), Admit()
    provider(kk, aa).provision_now(request())
    check(
        "P31",
        "a CPU job never reads nodes or DaemonSets and carries no toleration",
        "tolerations" not in aa.calls[0][2]["spec"]
        and not any("nodes" in c[0] or "daemonsets" in c[0] for c in kk.calls),
    )

    # Device plugin discovery.
    for tag, desc, dss, ready in (
        ("P32", "no device plugin", [], False),
        ("P33", "a plugin with no ready pod", [plugin(ready=0)], False),
        (
            "P34",
            "a look-alike image path",
            [plugin(image="example.com/evil/k8s-device-plugin:1")],
            False,
        ),
        (
            "P35",
            "a lookalike name suffix",
            [plugin(image="nvcr.io/nvidia/k8s-device-plugin-fake:1")],
            False,
        ),
        ("P36", "a lookalike name prefix", [plugin(image="evilnvidia/k8s-device-plugin:1")], False),
        (
            "P37",
            "GPU feature discovery is not the plugin",
            [plugin(image="nvcr.io/nvidia/gpu-feature-discovery:v0.8")],
            False,
        ),
        (
            "P38",
            "the plugin pinned by digest",
            [plugin(image="nvcr.io/nvidia/k8s-device-plugin@sha256:" + "e" * 64)],
            True,
        ),
        (
            "P39",
            "the plugin from Docker Hub, untagged",
            [plugin(image="nvidia/k8s-device-plugin")],
            True,
        ),
        (
            "P40",
            "one ready plugin among others",
            [plugin(ready=0, name="a"), plugin(name="b")],
            True,
        ),
    ):
        kk, aa = FakeK8s(), Admit()
        kk.nodes = [node("2", name="gpu-1")]
        kk.daemonsets = dss
        r = provider(kk, aa).provision_now(request(gpu_count=1))
        if ready:
            check(tag, f"{desc} -> counted, submitted", isinstance(r, bk.KubernetesJobLease))
        else:
            check(
                tag,
                f"{desc} -> gpu_capacity_unavailable naming the device plugin, no admission",
                is_blocked(r, "gpu_capacity_unavailable", "provision", external=True)
                and "no ready NVIDIA device plugin" in r.detail
                and "no eligible node" not in r.detail
                and not aa.calls,
            )
    kk = FakeK8s()
    kk.nodes = [node("2", name="gpu-1")]
    kk.daemonsets = [plugin()]
    kk.daemonsets[0]["status"] = {"desiredNumberScheduled": 3, "numberReady": 2}
    d = provider(kk).validate_now().to_dict()["gpu_pool"]["device_plugins"][0]
    check(
        "P41",
        "the plugin's desired and ready counts are reported",
        d["desired"] == 3 and d["ready"] == 2,
    )

    # GPU isolation on the ADMITTED object (a mutating webhook may change it).
    def env(name):
        def mutate(pod):
            pod["spec"]["containers"][0].setdefault("env", []).append(
                {"name": name, "value": "all"}
            )

        return mutate

    def add_init_gpu(pod):
        pod["spec"]["initContainers"] = [
            {"name": "init", "resources": {"limits": {psp.GPU_RESOURCE: "1"}}}
        ]

    def gpu_limit(n):
        def mutate(pod):
            pod["spec"]["containers"][0]["resources"]["limits"][psp.GPU_RESOURCE] = n

        return mutate

    def drop_spec(pod):
        pod.pop("spec")

    def env_from(pod):
        pod["spec"]["containers"][0]["envFrom"] = [{"configMapRef": {"name": "x"}}]

    def sidecar(pod):
        pod["spec"]["containers"].append(
            {"name": "sidecar", "resources": {"requests": {psp.GPU_RESOURCE: "1"}}}
        )

    for tag, desc, gpus, mutate, fragment in (
        (
            "P42",
            "NVIDIA_VISIBLE_DEVICES injected into a CPU job",
            0,
            env("NVIDIA_VISIBLE_DEVICES"),
            "env NVIDIA_VISIBLE_DEVICES",
        ),
        (
            "P43",
            "NVIDIA_DRIVER_CAPABILITIES injected into a GPU job",
            1,
            env("NVIDIA_DRIVER_CAPABILITIES"),
            "env NVIDIA_DRIVER_CAPABILITIES",
        ),
        ("P44", "an envFrom injected", 0, env_from, "envFrom"),
        (
            "P45",
            "an init container holding a GPU",
            1,
            add_init_gpu,
            "init: limits nvidia.com/gpu=1, expected 0",
        ),
        (
            "P46",
            "the main container's GPU limit raised",
            1,
            gpu_limit("2"),
            "limits nvidia.com/gpu=2, expected 1",
        ),
        (
            "P47",
            "a GPU limit added to a CPU job",
            0,
            gpu_limit("1"),
            "limits nvidia.com/gpu=1, expected 0",
        ),
        (
            "P48",
            "a sidecar requesting a GPU",
            1,
            sidecar,
            "sidecar: requests nvidia.com/gpu=1, expected 0",
        ),
        ("P49", "no spec in the admitted object", 0, drop_spec, "no spec"),
    ):
        kk = gpu_cluster("2")
        aa = Admit(mutate=mutate)
        r = provider(kk, aa).provision_now(request(gpu_count=gpus))
        check(
            tag,
            f"{desc} -> gpu_isolation_violated naming it, no Job",
            is_blocked(r, "gpu_isolation_violated", "provision")
            and fragment in r.detail
            and not creates(kk),
        )
    kk, aa = gpu_cluster("2"), Admit()
    provider(kk, aa).provision_now(request(gpu_count=1))
    pod = copy.deepcopy(aa.calls[0][2])
    env("HF_HOME")(pod)
    kk = gpu_cluster("2")
    r = provider(kk, Admit(mutate=env("HF_HOME"))).provision_now(request(gpu_count=1))
    check(
        "P50",
        "an ordinary env var is not an isolation finding (the later template read-back still"
        " reports the webhook's change as drift)",
        bk._isolation_violations(pod, 1) == []
        and is_blocked(r, "job_template_mutated", "provision")
        and "containers" in r.detail,
    )
    check(
        "P51",
        "the isolation env list is the contract's",
        bk.GPU_ISOLATION_ENV == ("NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES"),
    )
    kk, aa = gpu_cluster("2"), Admit()
    provider(kk, aa).provision_now(request(gpu_count=2))
    check(
        "P53",
        "the provider's own GPU pod has no isolation finding",
        bk._isolation_violations(aa.calls[0][2], 2) == []
        and bk._isolation_violations(aa.calls[0][2], 1) != [],
    )

    # Malformed answers (round-2 advisories): every one BLOCKED, never a refusal or a capacity verdict.
    for tag, desc, mutate in (
        (
            "P54",
            "namespace labels an empty list",
            lambda k: k.namespace["metadata"].update({"labels": []}),
        ),
        (
            "P55",
            "namespace labels an empty string",
            lambda k: k.namespace["metadata"].update({"labels": ""}),
        ),
        ("P56", "namespace metadata an empty list", lambda k: k.namespace.update({"metadata": []})),
        (
            "P57",
            "namespace metadata an empty string",
            lambda k: k.namespace.update({"metadata": ""}),
        ),
    ):
        kk, aa = FakeK8s(), Admit()
        mutate(kk)
        r = provider(kk, aa).provision_now(request())
        check(
            tag,
            f"{desc} -> BLOCKED malformed namespace object",
            is_blocked(r, "cluster_unreachable", "provision")
            and "malformed namespace" in r.detail
            and not aa.calls,
        )
    for tag, desc, nodes in (
        (
            "P58",
            "a NotReady node with a list spec",
            [
                {
                    "metadata": {"name": "a"},
                    "spec": [],
                    "status": {"conditions": [{"type": "Ready", "status": "False"}]},
                }
            ],
        ),
        ("P59", "a node without a name", [{"metadata": {}, "status": {}}]),
        ("P59b", "a node with an empty name", [{"metadata": {"name": ""}, "status": {}}]),
        ("P60", "a taint without an effect", [node("1", taints=[{"key": "k"}])]),
        (
            "P61",
            "a taint value that is a number",
            [node("1", taints=[{"key": "k", "value": 1, "effect": "NoSchedule"}])],
        ),
        (
            "P62",
            "taints not a list",
            [{"metadata": {"name": "a"}, "spec": {"taints": {}}, "status": {}}],
        ),
        ("P63", "a negative GPU count", [node(None)]),
    ):
        kk = FakeK8s()
        kk.daemonsets = [plugin()]
        kk.nodes = nodes
        if tag == "P63":
            kk.nodes[0]["status"]["allocatable"][psp.GPU_RESOURCE] = -1
        r = provider(kk).provision_now(request(gpu_count=1))
        check(
            tag,
            f"{desc} -> BLOCKED malformed",
            is_blocked(r, "cluster_unreachable", "provision") and "malformed" in r.detail,
        )
    for tag, desc, ds in (
        (
            "P64",
            "a DaemonSet image that is a number",
            {"metadata": {}, "spec": {"template": {"spec": {"containers": [{"image": 5}]}}}},
        ),
        (
            "P65",
            "a DaemonSet readiness that is a bool",
            {**plugin(), "status": {"numberReady": True}},
        ),
        (
            "P66",
            "containers not a list",
            {"metadata": {}, "spec": {"template": {"spec": {"containers": {}}}}},
        ),
    ):
        kk = gpu_cluster("2")
        kk.daemonsets = [ds]
        r = provider(kk).provision_now(request(gpu_count=1))
        check(
            tag,
            f"{desc} -> BLOCKED malformed",
            is_blocked(r, "cluster_unreachable", "provision") and "malformed" in r.detail,
        )
    check(
        "P67",
        "counts: digit strings parse, None is zero",
        bk._count("3", "x") == 3 and bk._count(None, "x") == 0 and bk._count(0, "x") == 0,
    )
    k = FakeK8s()
    lease = submitted(k)
    k.jobs[lease.job_name]["status"] = {
        "conditions": [
            {"type": "Complete", "status": "Unknown"},
            {"type": "Complete", "status": "True"},
        ]
    }
    check(
        "P68",
        "duplicate condition types -> job_state_unknown (no last-wins)",
        is_blocked(provider(k).get_status_now(lease.lease_id), "job_state_unknown", "get_status"),
    )
    add_pod(k, lease, "p", "t")
    for tag, err in (
        ("P69", "Error from server (BadRequest): container is waiting to start"),
        ("P70", "error: the pod ContainerCreating"),
        (
            "P71",
            ' Error from server (BadRequest): container "main" in pod "p" is waiting to start: ContainerCreating',
        ),
        (
            "P72",
            'Error from server (BadRequest): container "main" in pod "p" is waiting to start: ',
        ),
    ):
        k.fail["logs"] = R(1, "", err)
        check(
            tag,
            f"loose not-started text {err[:40]!r} -> cluster_unreachable",
            is_blocked(provider(k).get_logs_now(lease.lease_id), "cluster_unreachable", "get_logs"),
        )
    k.fail["logs"] = R(
        1,
        "",
        'Warning: x\nError from server (BadRequest): container "main" in pod "p" is waiting to start: ErrImagePull',
    )
    check(
        "P73",
        "the exact not-started line on any stderr line -> logs_not_available",
        is_refused(provider(k).get_logs_now(lease.lease_id), "logs_not_available", "get_logs"),
    )

    # Constructor and CLI.
    for tag, keys in (
        ("P74", ["nvidia.com/gpu"]),
        ("P75", ("bad key",)),
        ("P76", tuple(f"k{i}" for i in range(17))),
        ("P77", (5,)),
    ):
        try:
            bk.BYOCKubernetesProvider(
                job_leases=JobLeases(),
                identity_key=IDENTITY_KEY,
                kubectl=FakeK8s(),
                organization_id=ORG,
                project_id=PROJ,
                namespace=NS,
                gpu_toleration_keys=keys,
            )
            check(tag, f"gpu_toleration_keys {keys!r} refused", False)
        except ValueError:
            check(tag, f"gpu_toleration_keys {keys!r} refused", True)
    bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=FakeK8s(),
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        gpu_toleration_keys=tuple(f"k{i}" for i in range(16)),
    )
    check("P78", "16 toleration keys are accepted", True)
    saved = worker.KUBECTL_FACTORY
    try:
        k = gpu_cluster("2", taints=[{"key": "dedicated", "value": "ml", "effect": "NoSchedule"}])
        rc, out, _ = run_cli(["byoc-kubernetes", "validate", *scope(), *policy_args()], k)
        check(
            "P79",
            "CLI validate -> exit 0, AVAILABLE, the default toleration key",
            rc == 0
            and out.get("status") == "AVAILABLE"
            and out["gpu_toleration_keys"] == ["nvidia.com/gpu"]
            and out["gpu_pool"]["ready"] is False,
        )
        rc, out, _ = run_cli(
            [
                "byoc-kubernetes",
                "validate",
                *scope(),
                *policy_args(),
                "--gpu-toleration-key",
                "nvidia.com/gpu",
                "--gpu-toleration-key",
                "dedicated",
            ],
            k,
        )
        check(
            "P80",
            "--gpu-toleration-key widens eligibility",
            rc == 0
            and out["gpu_toleration_keys"] == ["nvidia.com/gpu", "dedicated"]
            and out["gpu_pool"]["ready"] is True,
        )
        rc, out, _ = run_cli(["byoc-kubernetes", "validate", *scope(OTHER_ORG), *policy_args()], k)
        check(
            "P81",
            "CLI validate for another organization -> exit 3",
            rc == 3 and out.get("code") == "namespace_not_assigned_to_tenant",
        )
        rc, out, _ = run_cli(
            [
                "byoc-kubernetes",
                "validate",
                *scope(),
                *policy_args(),
                "--gpu-toleration-key",
                "bad key",
            ],
            k,
        )
        check("P82", "a malformed toleration key -> exit 2", rc == 2 and out == {})
        kk = gpu_cluster("2", taints=[{"key": "dedicated", "value": "ml", "effect": "NoSchedule"}])
        saved_admit = bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"]
        admit = Admit()
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = admit
        try:
            rc, out, _ = run_cli(
                submit_argv(**{"--gpu-count": "1"}) + ["--gpu-toleration-key", "dedicated"], kk
            )
        finally:
            bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
        check(
            "P83",
            "CLI submit passes --gpu-toleration-key to the pod",
            rc == 0
            and admit.calls[0][2]["spec"]["tolerations"]
            == [{"key": "dedicated", "operator": "Equal", "value": "ml", "effect": "NoSchedule"}],
        )
    finally:
        worker.KUBECTL_FACTORY = saved
    check(
        "P84",
        "async validate",
        isinstance(asyncio.run(provider(FakeK8s()).validate()), bk.KubernetesClusterValidation),
    )
    pool = bk.GpuPool(nodes=(), device_plugins=())
    check(
        "P85",
        "an empty pool blocks a 1-GPU job with both reasons",
        pool.blocker(1).count(";") == 2 and pool.to_dict()["ready"] is False,
    )


# ------------------------------------------------------------------------------------------------
# R P3a estimate (FTF-0806's estimator on the live GPU node pool)
# ------------------------------------------------------------------------------------------------

A100 = "NVIDIA A100-SXM4-80GB"
GFD_SOURCE = "kubernetes node labels nvidia.com/gpu.product, nvidia.com/gpu.memory"
MIB = 1024 * 1024


def _load_0806():
    sys.path.insert(0, str(ROOT / "tests" / "tasks"))
    spec = importlib.util.spec_from_file_location(
        "t0806", ROOT / "tests" / "tasks" / "test_ftf_0806.py"
    )
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


def gfd_cluster(gpus: str = "4", product: str | None = A100, memory: str | None = "81920", **kw):
    return gpu_cluster(gpus, product=product, memory=memory, **kw)


def section_r() -> None:
    import workers.training.compute_estimation as ce

    t6 = _load_0806()
    defs = json.loads(
        (ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json").read_text()
    )["$defs"]

    def valid(result, name: str = "EstimateResult") -> bool:
        return t6.t3.validate(defs[name], defs, result.to_dict())

    def ereq(**over):
        return t6.request(device_uuid="", **over)

    def estimate(k, gpus: int = 1, **over):
        return provider(k).estimate_now(gpus, ereq(**over))

    # One A100 node with the device plugin: ESTIMATED from the node's live labels.
    one = estimate(gfd_cluster())
    d = one.to_dict()
    check(
        "R1",
        "a GPU pool with GPU Feature Discovery labels -> ESTIMATED by FTF-0806's estimator",
        isinstance(one, ce.ComputeEstimate)
        and d["status"] == "ESTIMATED"
        and d["kind"] == "estimate"
        and d["provider"] == "byoc_kubernetes"
        and d["rule_version"] == "compute_estimate.v1",
    )
    check(
        "R2",
        "the device is the pool's nodes, product, per-device memory and count, with its source",
        d["device"]
        == {
            "nodes": ["gpu-1"],
            "product": A100,
            "memory_per_device_bytes": 81920 * MIB,
            "memory_provenance": "node_label",
            "product_provenance": "node_label",
            "count": 1,
            "source": GFD_SOURCE,
        },
    )
    local = t6.est().to_dict()
    check(
        "R3",
        "one BYOC GPU estimates exactly as the same local device (duration, cost, budget)",
        d["duration"] == local["duration"]
        and d["cost"] == local["cost"]
        and d["budget"] == local["budget"]
        and d["rate_profile"] == local["rate_profile"]
        and d["config_sha256"] == local["config_sha256"],
    )
    check(
        "R4",
        "memory fit: FTF-0702's rule on the label's total; free memory is unknown (None), not assumed",
        {k: v for k, v in d["memory_fit"].items() if k != "device_memory_free_bytes"}
        == {k: v for k, v in local["memory_fit"].items() if k != "device_memory_free_bytes"}
        and d["memory_fit"]["device_memory_free_bytes"] is None
        and d["memory_fit"]["status"] == "fits",
    )
    check(
        "R5",
        "the result validates against 08-domain EstimateResult and ByocComputeEstimate, not the local shape",
        valid(one) and valid(one, "ByocComputeEstimate") and not valid(one, "ComputeEstimate"),
    )
    check(
        "R6",
        "a local estimate does not validate as a BYOC one",
        not t6.t3.validate(defs["ByocComputeEstimate"], defs, local),
    )
    # Two GPUs: priced per GPU-hour for both devices; throughput scaling is not assumed.
    two = estimate(gfd_cluster(), 2).to_dict()
    check(
        "R7",
        "2 GPUs: worst-case cost is twice the 1-GPU worst case (rate x devices x wall-clock cap)",
        two["device"]["count"] == 2
        and two["cost"]["max"]
        == {
            "amount": str(2 * __import__("decimal").Decimal(d["cost"]["max"]["amount"])),
            "currency": "USD",
        }
        and two["cost"]["max"]["amount"] == "9.6000",
    )
    check(
        "R8",
        "2 GPUs: a one-device throughput gives no duration (throughput_device_count_unmodelled)",
        two["duration"]["min_seconds"] is None
        and two["duration"]["unknown_reason"] == "throughput_device_count_unmodelled"
        and two["duration"]["exceeds_wall_clock_cap"] is None
        and two["cost"]["min"] is None
        and two["cost"]["unknown_reason"] == "throughput_device_count_unmodelled",
    )
    check(
        "R9",
        "2 GPUs: a model that fits one device fits",
        two["memory_fit"]["status"] == "fits" and two["memory_fit"]["unknown_reason"] is None,
    )
    big = t6.model(parameter_count=70_000_000_000)
    big2 = estimate(gfd_cluster(), 2, model=big).to_dict()["memory_fit"]
    big1 = estimate(gfd_cluster(), 1, model=big).to_dict()["memory_fit"]
    check(
        "R10",
        "2 GPUs, a model larger than one device: unknown (sharding is not modelled), never fits",
        big2["status"] == "unknown"
        and big2["unknown_reason"] == "multi_device_memory_unmodelled"
        and big2["required_bytes"] == big1["required_bytes"] > big2["usable_bytes"],
    )
    mid = t6.model(parameter_count=30_000_000_000)
    mid2 = estimate(gfd_cluster(), 2, model=mid).to_dict()["memory_fit"]
    mid1 = estimate(gfd_cluster(), 1, model=mid).to_dict()["memory_fit"]
    check(
        "R10b",
        "2 GPUs, a model over one device but under both together: still unknown, sharding is never assumed",
        mid1["status"] == "does_not_fit"
        and mid2["usable_bytes"] < mid2["required_bytes"] <= 2 * mid2["usable_bytes"]
        and mid2["status"] == "unknown"
        and mid2["unknown_reason"] == "multi_device_memory_unmodelled",
    )
    check(
        "R11",
        "1 GPU, the same model: does_not_fit",
        big1["status"] == "does_not_fit" and big1["unknown_reason"] is None,
    )
    check(
        "R12",
        "multi-GPU estimates validate against 08-domain",
        valid(estimate(gfd_cluster(), 2)) and valid(estimate(gfd_cluster(), 2, model=big)),
    )
    # Facts the cluster does not report stay unknown.
    nomem = estimate(gfd_cluster(memory=None))
    nm = nomem.to_dict()
    check(
        "R13",
        "no memory label: memory fit unknown (device_memory_unavailable), nothing assumed",
        nm["memory_fit"]["status"] == "unknown"
        and nm["memory_fit"]["unknown_reason"] == "device_memory_unavailable"
        and nm["memory_fit"]["usable_bytes"] is None
        and nm["memory_fit"]["device_memory_total_bytes"] is None
        and nm["memory_fit"]["required_bytes"] is None
        and nm["device"]["memory_per_device_bytes"] is None
        and valid(nomem),
    )
    check(
        "R14",
        "no memory label: cost and duration still come from the dated rate and the throughput",
        nm["cost"] == d["cost"] and nm["duration"] == d["duration"],
    )
    noprod = estimate(gfd_cluster(product=None))
    npd = noprod.to_dict()
    check(
        "R15",
        "no product label: product unknown, so a measured throughput cannot apply (mismatch)",
        npd["device"]["product"] is None
        and npd["duration"]["unknown_reason"] == "throughput_device_mismatch"
        and npd["memory_fit"]["status"] == "fits"
        and valid(noprod),
    )
    t4 = estimate(
        gfd_cluster(product="Tesla T4", memory="15360"),
        throughput=t6.throughput(device_name="Tesla T4"),
    )
    check(
        "R16",
        "a T4 pool: its own label memory and a T4 throughput apply",
        t4.to_dict()["memory_fit"]["device_memory_total_bytes"] == 15360 * MIB
        and t4.to_dict()["duration"]["unknown_reason"] is None
        and t4.to_dict()["duration"]["min_seconds"] == d["duration"]["min_seconds"],
    )
    for i, label in enumerate(("", "-1", "80GB", "\u0663", "0", " 81920", "81920 ", "1e5", "+5")):
        bad = estimate(gfd_cluster(memory=label)).to_dict()
        check(
            "R17",
            f"an unreadable memory label is unknown, never parsed loosely ({i})",
            bad["device"]["memory_per_device_bytes"] is None
            and bad["memory_fit"]["unknown_reason"] == "device_memory_unavailable",
        )
    check(
        "R18",
        "an empty product label is unknown",
        estimate(gfd_cluster(product="")).to_dict()["device"]["product"] is None,
    )
    check(
        "R19",
        "validate reports each GPU node's memory label (MiB)",
        provider(gfd_cluster()).validate_now().to_dict()["gpu_pool"]["nodes"][0]["memory_mib"]
        == 81920,
    )
    # Heterogeneous pools: the estimate would depend on where the job lands.
    k = gfd_cluster()
    k.nodes.append(node("4", name="gpu-2", product="Tesla T4", memory="15360"))
    het = estimate(k)
    check(
        "R20",
        "two eligible nodes with different products -> BLOCKED gpu_pool_heterogeneous (not external)",
        isinstance(het, ce.BlockedEstimate)
        and het.code == "gpu_pool_heterogeneous"
        and het.provider == "byoc_kubernetes"
        and het.blocked_external is False
        and "Tesla T4/15360 MiB" in het.detail
        and f"{A100}/81920 MiB" in het.detail
        and valid(het),
    )
    k = gfd_cluster()
    k.nodes.append(node("4", name="gpu-2", product=A100, memory="40960"))
    check(
        "R21",
        "same product, different memory -> heterogeneous",
        estimate(k).code == "gpu_pool_heterogeneous",
    )
    k = gfd_cluster()
    k.nodes.append(node("4", name="gpu-2", product=A100))
    het3 = estimate(k)
    check(
        "R22",
        "one node with and one without the memory label -> heterogeneous ('unknown' named)",
        het3.code == "gpu_pool_heterogeneous" and f"{A100}/unknown MiB" in het3.detail,
    )
    k = gfd_cluster()
    k.nodes.append(node("4", name="gpu-2", product="Tesla T4", memory="15360", unschedulable=True))
    k.nodes.append(node("1", name="gpu-3", product="Tesla T4", memory="15360"))
    k.nodes.append(node("4", name="gpu-4", product="Tesla T4", memory="15360", ready="False"))
    k.nodes.append(
        node(
            "4",
            name="gpu-5",
            product="Tesla T4",
            memory="15360",
            taints=[{"key": "dedicated", "value": "x", "effect": "NoSchedule"}],
        )
    )
    only = estimate(k, 2).to_dict()
    check(
        "R23",
        "only nodes that could take the job count: cordoned, too small, NotReady, untolerated ignored",
        only["status"] == "ESTIMATED" and only["device"]["nodes"] == ["gpu-1"],
    )
    k = gfd_cluster()
    k.nodes.append(node("8", name="gpu-0", product=A100, memory="81920"))
    check(
        "R24",
        "identical eligible nodes are one pool (all named, sorted)",
        estimate(k).to_dict()["device"]["nodes"] == ["gpu-0", "gpu-1"],
    )
    # BLOCKED paths: capacity, cluster, tenant, request.
    k = gfd_cluster()
    k.daemonsets = []
    noplug = estimate(k)
    check(
        "R25",
        "no ready device plugin -> gpu_capacity_unavailable, blocked_external (never an assumed device)",
        isinstance(noplug, ce.BlockedEstimate)
        and noplug.code == "gpu_capacity_unavailable"
        and noplug.blocked_external is True
        and noplug.provider == "byoc_kubernetes"
        and "no ready NVIDIA device plugin" in noplug.detail
        and valid(noplug),
    )
    small = estimate(gfd_cluster("1"), 2)
    check(
        "R26",
        "too few GPUs on any eligible node -> gpu_capacity_unavailable, blocked_external",
        small.code == "gpu_capacity_unavailable" and small.blocked_external is True,
    )
    check(
        "R27",
        "a CPU-only cluster -> gpu_capacity_unavailable, blocked_external",
        estimate(FakeK8s()).code == "gpu_capacity_unavailable",
    )
    k = gfd_cluster()
    k.fail["nodes"] = R(1, "", "Error from server (Forbidden): nodes is forbidden")
    forbidden = estimate(k)
    check(
        "R28",
        "a node list the cluster forbids -> cluster_permission_denied, not external, never a guess",
        forbidden.code == "cluster_permission_denied" and forbidden.blocked_external is False,
    )
    k = gfd_cluster()
    k.nodes = [{"metadata": {}, "spec": {}, "status": {}}]
    check(
        "R29", "a malformed node -> cluster_unreachable", estimate(k).code == "cluster_unreachable"
    )
    k = gfd_cluster()
    k.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = OTHER_ORG
    other = estimate(k)
    check(
        "R30",
        "another tenant's namespace -> namespace_not_assigned_to_tenant, no node read",
        other.code == "namespace_not_assigned_to_tenant"
        and other.provider == "byoc_kubernetes"
        and not any("nodes" in c[0] for c in k.calls),
    )
    k = gfd_cluster()
    del k.namespace["metadata"]["labels"][bk.PROJECT_LABEL]
    check(
        "R31",
        "a namespace with no project -> namespace_project_unbound",
        estimate(k).code == "namespace_project_unbound",
    )
    k = gfd_cluster()
    k.fail["namespace"] = R(1, "", "Unable to connect to the server")
    check(
        "R32",
        "an unreachable namespace read -> cluster_unreachable",
        estimate(k).code == "cluster_unreachable",
    )
    k = gfd_cluster()
    cpu = estimate(k, 0)
    check(
        "R33",
        "a CPU-only job -> cpu_estimate_unsupported (no per-GPU-hour estimate), no node read",
        cpu.code == "cpu_estimate_unsupported"
        and cpu.blocked_external is False
        and not any("nodes" in c[0] for c in k.calls)
        and valid(cpu),
    )
    k = gfd_cluster()
    k.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = OTHER_ORG
    check(
        "R34",
        "the tenant check comes before the CPU check",
        estimate(k, 0).code == "namespace_not_assigned_to_tenant",
    )
    for i, bad in enumerate((-1, 17, True, "1", 1.0, None)):
        k = gfd_cluster()
        r = provider(k).estimate_now(bad, ereq())
        check(
            "R35",
            f"a malformed GPU count is invalid_estimate_request before any cluster read ({i})",
            r.code == "invalid_estimate_request" and k.calls == [],
        )
    check(
        "R36",
        "16 GPUs is accepted as a count",
        estimate(gfd_cluster("16"), 16).status == "ESTIMATED",
    )
    # FTF-0806's own checks keep their codes, now on the BYOC provider.
    for tag, over, code in (
        ("R37", {"rate_profile": None}, "rate_profile_unavailable"),
        ("R38", {"rate_profile": t6.rate(rate_unit="per_hour")}, "rate_profile_wrong_unit"),
        ("R39", {"rate_profile": t6.rate(expires_at=t6.NOW)}, "rate_profile_expired"),
        ("R40", {"model": t6.model(artifact_id="x")}, "model_facts_mismatch"),
        ("R41", {"as_of": datetime(2026, 12, 1)}, "invalid_estimate_request"),
    ):
        r = estimate(gfd_cluster(), **over)
        check(
            tag,
            f"{code} on BYOC, provider byoc_kubernetes",
            r.code == code and r.provider == "byoc_kubernetes" and valid(r),
        )
    tampered = ce.ResolvedTrainingConfig(doc=t6.resolved().doc, config_sha256="0" * 64)
    check(
        "R42",
        "a config that does not hash to its sha256 -> config_integrity_failed",
        estimate(gfd_cluster(), config=tampered).code == "config_integrity_failed",
    )
    # The digest binds every input, including the live node facts.
    base = d["inputs_sha256"]
    check(
        "R43",
        "the same inputs give the same input digest",
        estimate(gfd_cluster()).to_dict()["inputs_sha256"] == base,
    )
    k = gfd_cluster()
    k.namespace["metadata"]["uid"] = "ns-uid-2"
    changed = (
        estimate(gfd_cluster(memory="81921")).to_dict()["inputs_sha256"],
        estimate(gfd_cluster(gpus="8")).to_dict()["inputs_sha256"],
        estimate(k).to_dict()["inputs_sha256"],
        estimate(gfd_cluster(), 2).to_dict()["inputs_sha256"],
        estimate(
            gfd_cluster(), rate_profile=t6.rate(rate_amount=__import__("decimal").Decimal("2.41"))
        ).to_dict()["inputs_sha256"],
    )
    check(
        "R44",
        "node memory, node size, namespace uid, GPU count and rate all bind the digest",
        base not in changed and len(set(changed)) == 5,
    )
    check("R45", "the BYOC digest differs from the local one", base != local["inputs_sha256"])
    # estimate_on_device refuses a malformed descriptor.
    good = ce.DeviceDescriptor(
        provider="byoc_kubernetes",
        name=A100,
        memory_total_bytes=81920 * MIB,
        memory_free_bytes=None,
        count=1,
        source=GFD_SOURCE,
        block={
            "nodes": ["n"],
            "product": A100,
            "memory_per_device_bytes": 81920 * MIB,
            "count": 1,
            "source": GFD_SOURCE,
        },
        facts={},
    )
    check(
        "R46",
        "a well-formed descriptor estimates",
        ce.estimate_on_device(good, ereq()).status == "ESTIMATED",
    )
    import dataclasses

    for i, over in enumerate(
        (
            {"provider": "aws"},
            {"name": ""},
            {"name": 5},
            {"memory_total_bytes": 0},
            {"memory_total_bytes": True},
            {"memory_total_bytes": 1.5},
            {"memory_free_bytes": -1},
            {"count": 0},
            {"count": True},
            {"count": "1"},
            {"source": ""},
            {"source": " " + GFD_SOURCE},
            {"source": "a\nb"},
            {"name": " " + A100},
            {"name": A100 + "\n"},
            {"provider": " byoc_kubernetes"},
            {"provider": "BYOC_KUBERNETES"},
            {"source": None},
            {"block": []},
        )
    ):
        r = ce.estimate_on_device(dataclasses.replace(good, **over), ereq())
        check(
            "R47",
            f"a malformed descriptor is invalid_estimate_request, under its own provider ({i})",
            r.code == "invalid_estimate_request"
            and r.provider
            == (
                "byoc_kubernetes"
                if over.get("provider", "byoc_kubernetes") == "byoc_kubernetes"
                else "local_nvidia"
            ),
        )
    check(
        "R48",
        "a non-descriptor is invalid_estimate_request",
        ce.estimate_on_device(t6.device(), ereq()).code == "invalid_estimate_request",
    )
    r = ce.estimate_on_device(good, ereq(train_record_count=0))
    check(
        "R49",
        "a malformed request on BYOC is invalid_estimate_request, provider byoc_kubernetes",
        r.code == "invalid_estimate_request" and r.provider == "byoc_kubernetes",
    )
    check(
        "R50",
        "the local descriptor reproduces the local device block and digest input",
        ce.DeviceDescriptor.from_inventory(t6.device()).block == local["device"]
        and ce.DeviceDescriptor.from_inventory(t6.device()).facts == t6.device().to_dict()
        and ce.DeviceDescriptor.from_inventory(t6.device()).count == 1
        and ce.DeviceDescriptor.from_inventory(t6.device()).source == "nvidia-smi",
    )
    check(
        "R51",
        "08-domain: the estimate codes, reasons and providers equal the module",
        defs["EstimateBlockedCode"]["enum"] == list(ce.ESTIMATE_BLOCKED_CODES)
        and defs["EstimateUnknownReason"]["enum"] == list(ce.UNKNOWN_REASONS)
        and defs["EstimateProvider"]["enum"] == list(ce.ESTIMATE_PROVIDERS)
        and {"$ref": "#/$defs/ByocComputeEstimate"} in defs["EstimateResult"]["oneOf"],
    )
    for tag, mutate in (
        ("R52", lambda x: x["device"].update(count=0)),
        ("R53", lambda x: x["device"].update(nodes=[])),
        ("R54", lambda x: x["memory_fit"].update(device_memory_free_bytes=1)),
        ("R55", lambda x: x.update(provider="local_nvidia")),
        ("R56", lambda x: x["device"].pop("source")),
    ):
        bad = copy.deepcopy(d)
        mutate(bad)
        check(
            tag,
            "a tampered BYOC estimate is refused by 08-domain",
            not t6.t3.validate(defs["EstimateResult"], defs, bad),
        )
    check(
        "R57",
        "estimate is a coroutine on the provider",
        asyncio.iscoroutinefunction(bk.BYOCKubernetesProvider.estimate),
    )
    check(
        "R58",
        "the async estimate returns the same result",
        asyncio.run(provider(gfd_cluster()).estimate(1, ereq())).to_dict() == d,
    )
    # The CLI: `python -m workers.training byoc-kubernetes estimate`.
    seen: list = []

    def loader(organization_id, **ids):
        seen.append((organization_id, ids))
        return worker_binding.StoredEstimateInputs(
            config=t6.resolved(), budget=t6.budget(), rate_profile=t6.rate()
        )

    sys.path.insert(0, str(ROOT / "apps" / "api"))
    import workers.training.compute_estimate_binding as worker_binding

    saved = worker._stored_inputs_loader
    worker._stored_inputs_loader = lambda environ: loader
    exp, cost = "33333333-3333-4333-8333-333333333333", t6.RATE_ID
    try:
        argv = [
            "byoc-kubernetes",
            "estimate",
            *scope(),
            "--experiment-id",
            exp,
            "--cost-profile-id",
            cost,
            "--gpu-count",
            "1",
        ]
        rc, out, _ = run_cli(argv, gfd_cluster())
        check(
            "R59",
            "CLI estimate -> exit 0, an ESTIMATED byoc_kubernetes JSON",
            rc == 0
            and out["status"] == "ESTIMATED"
            and out["provider"] == "byoc_kubernetes"
            and out["device"]["nodes"] == ["gpu-1"],
        )
        import uuid as _uuid

        check(
            "R60",
            "the stored inputs are read under the provider's own organization and project",
            seen[-1]
            == (
                _uuid.UUID(ORG),
                {
                    "project_id": _uuid.UUID(PROJ),
                    "experiment_id": _uuid.UUID(exp),
                    "cost_profile_id": _uuid.UUID(cost),
                },
            ),
        )
        check(
            "R61",
            "without declared facts the model and throughput are unknown",
            out["memory_fit"]["unknown_reason"] == "model_facts_unavailable"
            and out["duration"]["unknown_reason"] == "throughput_unavailable",
        )
        with tempfile.TemporaryDirectory() as tmp:
            facts = Path(tmp) / "facts.json"
            facts.write_text(
                json.dumps(
                    {
                        "model": {
                            **{
                                f: getattr(t6.model(), f)
                                for f in (
                                    "artifact_id",
                                    "weights_digest",
                                    "model_family",
                                    "parameter_count",
                                    "max_context_tokens",
                                    "supports_gradient_checkpointing",
                                )
                            },
                            "method_support": ["lora", "qlora"],
                            "quantization_support": ["nf4"],
                        },
                        "train_record_count": 1200,
                        "throughput": {
                            "tokens_per_second": 2048,
                            "device_name": A100,
                            "source": "fixture",
                            "measured_at": "2026-11-29T12:00:00+00:00",
                        },
                    }
                )
            )
            rc2, out2, _ = run_cli([*argv, "--declared-facts", str(facts)], gfd_cluster())
        check(
            "R62",
            "declared facts reach the estimate (fit and duration known)",
            rc2 == 0
            and out2["memory_fit"]["status"] == "fits"
            and out2["duration"]["min_seconds"] == d["duration"]["min_seconds"],
        )
        k = gfd_cluster()
        k.daemonsets = []
        rc3, out3, _ = run_cli(argv, k)
        check(
            "R63",
            "CLI: no GPU pool -> exit 3, BLOCKED gpu_capacity_unavailable, blocked_external",
            rc3 == 3
            and out3["code"] == "gpu_capacity_unavailable"
            and out3["blocked_external"] is True,
        )
        rc4, _, err4 = run_cli([*argv[:-1], "-2"], gfd_cluster())
        check(
            "R64",
            "CLI: a negative GPU count is BLOCKED invalid_estimate_request (exit 3)",
            rc4 == 3,
        )
        rc5, _, err5 = run_cli([("not-a-uuid" if a == exp else a) for a in argv], gfd_cluster())
        check(
            "R65",
            "CLI: a malformed experiment id is a usage error (exit 2)",
            rc5 == 2 and "USAGE_ERROR" in err5,
        )

        def refusing(organization_id, **ids):
            raise ValueError("training experiment refused: experiment_not_found")

        worker._stored_inputs_loader = lambda environ: refusing
        rc6, _, err6 = run_cli(argv, gfd_cluster())
        check(
            "R66",
            "CLI: an experiment the tenant cannot see is a usage error naming the code",
            rc6 == 2 and "experiment_not_found" in err6,
        )
        rc7, _, _ = run_cli([a for a in argv if a not in ("--gpu-count", "1")], gfd_cluster())
        check("R67", "CLI: --gpu-count is required", rc7 == 2)
    finally:
        worker._stored_inputs_loader = saved


# ------------------------------------------------------------------------------------------------
# S P3b: validate runs FTF-0805's read-only admission controls (P2 L2 advisory 1)
# ------------------------------------------------------------------------------------------------


def section_s() -> None:
    t0805 = _load_0805()
    c = Controls()
    v = provider(FakeK8s(), controls=c).validate_now()
    d = v.to_dict()
    check(
        "S1",
        "validate with every control held -> AVAILABLE, the read-only check reported",
        isinstance(v, bk.KubernetesClusterValidation)
        and d["admission_controls"]["checked"] == "read_only"
        and d["admission_controls"]["findings"] == []
        and len(d["admission_controls"]["evidence_sha256"]) == 64,
    )
    check(
        "S1b",
        "FTF-0804-F1: no storage declared -> validate states no workload identity requirement "
        "and no metadata allowance (nothing implicit)",
        "workload_identity_network" not in d["admission_controls"]
        and "cloud_metadata_egress" not in d["admission_controls"],
    )
    target, kubectl, pod, clock = c.calls[0]
    labels = pod["metadata"]["labels"]
    check(
        "S2",
        "the check sees the CPU job pod provision would build: tenant labels, the namespace, the SA",
        target.namespace == NS
        and target.service_account == SA
        and labels[bk.ORGANIZATION_LABEL] == ORG
        and labels[bk.PROJECT_LABEL] == PROJ
        and labels["app"] == "sovra-training-job"
        and target.job_labels == labels
        and target.read_only_root_filesystem is True
        and target.gpu_count == 0
        and pod["spec"]["containers"][0]["image"] == PROBE_IMG
        and "nvidia.com/gpu" not in str(pod["spec"]["containers"][0]["resources"])
        and kubectl is not None
        and clock is not None,
    )
    finding = psp.ControlFinding(
        "network_policy", "network_policy_egress_open", "violated", "allow-all"
    )
    k = FakeK8s()
    blocked = provider(k, controls=Controls(findings=(finding,))).validate_now()
    check(
        "S3",
        "a control finding -> BLOCKED admission_blocked with the findings, never AVAILABLE",
        is_blocked(blocked, "admission_blocked", "validate")
        and [f["code"] for f in blocked.findings] == ["network_policy_egress_open"]
        and blocked.evidence == {"namespace": {"uid": "ns-uid-1"}},
    )
    check(
        "S4",
        "no admission policy -> BLOCKED admission_not_configured (provision would refuse too)",
        is_blocked(
            provider(FakeK8s(), adm=None).validate_now(), "admission_not_configured", "validate"
        ),
    )
    for i, exc in enumerate((RuntimeError("x"), ValueError("y"), KeyError("z"))):
        r = provider(FakeK8s(), controls=Controls(raises=exc)).validate_now()
        check(
            "S5",
            f"a check that does not complete -> BLOCKED admission_blocked ({i})",
            is_blocked(r, "admission_blocked", "validate") and type(exc).__name__ in r.detail,
        )
    r = provider(FakeK8s(), controls=lambda *a, **kw: None).validate_now()
    check(
        "S6",
        "a check returning no result -> BLOCKED",
        is_blocked(r, "admission_blocked", "validate"),
    )
    k = FakeK8s()
    k.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = OTHER_ORG
    c = Controls()
    check(
        "S7",
        "another tenant's namespace is refused before any control check",
        is_refused(
            provider(k, controls=c).validate_now(), "namespace_not_assigned_to_tenant", "validate"
        )
        and c.calls == [],
    )
    e1 = provider(FakeK8s(), controls=Controls(evidence={"a": 1})).validate_now().to_dict()
    e2 = provider(FakeK8s(), controls=Controls(evidence={"a": 2})).validate_now().to_dict()
    check(
        "S8",
        "the evidence digest binds the controls' evidence",
        e1["admission_controls"]["evidence_sha256"] != e2["admission_controls"]["evidence_sha256"],
    )
    # The REAL validate_cluster_controls on FTF-0805's scripted cluster.
    fc = t0805.FakeCluster()
    real = bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=FakeK8s(),
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        admission=policy(),
        clock=Clock(),
        controls=lambda t, _k, **kw: psp.validate_cluster_controls(t, fc, **kw),
    ).validate_now()
    check(
        "S9",
        "the real read-only check on a compliant namespace -> AVAILABLE",
        isinstance(real, bk.KubernetesClusterValidation),
    )
    probes = (
        [a for a in fc.calls if "create" in a[0] and "--dry-run=server" not in a[0]]
        if hasattr(fc, "calls")
        else []
    )
    check("S10", "the read-only check creates no probe pod", probes == [])
    for tag, mutate, code in (
        (
            "S11",
            lambda f: f.namespace["metadata"]["labels"].update(
                {"pod-security.kubernetes.io/enforce": "privileged"}
            ),
            "psa_enforce_not_restricted",
        ),
    ):
        fc = t0805.FakeCluster()
        mutate(fc)
        r = bk.BYOCKubernetesProvider(
            job_leases=JobLeases(),
            identity_key=IDENTITY_KEY,
            kubectl=FakeK8s(),
            organization_id=ORG,
            project_id=PROJ,
            namespace=NS,
            admission=policy(),
            clock=Clock(),
            controls=lambda t, _k, fc=fc, **kw: psp.validate_cluster_controls(t, fc, **kw),
        ).validate_now()
        check(
            tag,
            f"the real check on a namespace admission would block -> BLOCKED ({code})",
            is_blocked(r, "admission_blocked", "validate")
            and code in {f["code"] for f in r.findings},
        )
    api = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml").read_text()
    )
    block = api["x-byoc-kubernetes"]
    check(
        "S12b",
        "08-interface declares the validate control check and the event kinds",
        block["validate_controls"].endswith("#validate_cluster_controls")
        and block["events"]["kinds"] == ["span", "log"]
        and block["events"]["span_name_prefix"] == bk.PROVIDER_KIND + "_"
        and block["events"]["module"].endswith("#emit_event"),
    )
    check(
        "S12",
        "the provider's default control check is FTF-0805's validate_cluster_controls",
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["controls"]
        is psp.validate_cluster_controls
        and worker.BYOC_CONTROLS is not None,
    )
    # P2 L2 advisory 2: a forbidden cluster-wide list is a permission gap, typed apart.
    for i, (key, err, code) in enumerate(
        (
            (
                "daemonsets",
                'Error from server (Forbidden): daemonsets.apps is forbidden: User "t" cannot list resource',
                "cluster_permission_denied",
            ),
            (
                "nodes",
                "Error from server (Forbidden): nodes is forbidden",
                "cluster_permission_denied",
            ),
            ("daemonsets", "Unable to connect to the server: dial tcp", "cluster_unreachable"),
            ("daemonsets", " Error from server (Forbidden): leading space", "cluster_unreachable"),
            ("daemonsets", "Error from server (Forbiddenish): x", "cluster_unreachable"),
            (
                "daemonsets",
                "Error from server (InternalError): forbidden word",
                "cluster_unreachable",
            ),
        )
    ):
        kk = gpu_cluster("2")
        kk.fail[key] = R(1, "", err)
        for op, r in (
            ("validate", provider(kk).validate_now()),
            ("provision", provider(kk).provision_now(request(gpu_count=1))),
        ):
            check(
                "S15",
                f"{op}: {key} answer {i} -> {code}",
                is_blocked(r, code, op) and not creates(kk),
            )
    kk = FakeK8s()
    kk.fail["namespace"] = R(1, "", "Error from server (Forbidden): namespaces is forbidden")
    check(
        "S16",
        "a forbidden namespace read stays cluster_unreachable (only the cluster-wide lists are typed)",
        is_blocked(provider(kk).validate_now(), "cluster_unreachable", "validate"),
    )

    # P2 L2 advisory 3: device-plugin readiness is per eligible node, from the plugin's own pods.
    def pool_case(nodes, dss, pods, gpus=1, ignore_selector=False):
        kk, aa = FakeK8s(), Admit()
        kk.nodes, kk.daemonsets, kk.plugin_pods = nodes, dss, pods
        kk.ignore_selector = ignore_selector
        return kk, aa, provider(kk, aa).provision_now(request(gpu_count=gpus))

    ds = plugin()
    for tag, desc, pods in (
        (
            "S17",
            "the DaemonSet counts a ready pod but the node's pod is not Ready",
            [plugin_pod("gpu-1", ds, ready="False")],
        ),
        (
            "S18",
            "the only Ready plugin pod is on another (cordoned) node",
            [plugin_pod("gpu-2", ds)],
        ),
        (
            "S19",
            "a Ready pod owned by another DaemonSet uid",
            [plugin_pod("gpu-1", ds, owner_uid="other")],
        ),
        ("S20", "a Ready pod owned by a ReplicaSet", [plugin_pod("gpu-1", ds, kind="ReplicaSet")]),
        (
            "S21",
            "a Ready pod whose owner is not its controller",
            [plugin_pod("gpu-1", ds, controller=False)],
        ),
        (
            "S22",
            "a Ready owned pod running a look-alike image",
            [plugin_pod("gpu-1", ds, image="evil/k8s-device-plugin:1")],
        ),
        ("S23", "no plugin pod at all", []),
    ):
        kk, aa, r = pool_case(
            [node("2", name="gpu-1"), node("2", name="gpu-2", unschedulable=True)], [ds], pods
        )
        check(
            tag,
            f"{desc} -> gpu_capacity_unavailable, no admission",
            is_blocked(r, "gpu_capacity_unavailable", "provision", external=True)
            and "no ready NVIDIA device plugin pod on an eligible GPU node" in r.detail
            and aa.calls == [],
        )
    pod = plugin_pod("gpu-1", ds)
    del pod["spec"]["nodeName"]
    kk, aa, r = pool_case([node("2", name="gpu-1")], [ds], [pod])
    check("S24", "a Ready pod with no node -> not counted", r.code == "gpu_capacity_unavailable")
    kk, aa, r = pool_case([node("2", name="gpu-1")], [ds], [plugin_pod("gpu-1", ds)])
    check(
        "S25",
        "the node's own Ready, owned plugin pod -> counted, submitted",
        isinstance(r, bk.KubernetesJobLease),
    )
    reads = [c[0] for c in kk.calls if "pods" in c[0] and "kube-system" in c[0]]
    check(
        "S26",
        "plugin pods are read in the DaemonSet's namespace with exactly its selector",
        reads
        == [("-n", "kube-system", "get", "pods", "-l", "name=nvidia-device-plugin", "-o", "json")],
    )
    small, big = node("1", name="gpu-small", taints=[GPU_TAINT]), node("4", name="gpu-big")
    kk, aa, r = pool_case([small, big], [ds], [plugin_pod("gpu-small", ds)], gpus=2)
    check(
        "S27",
        "2 GPUs: only the 1-GPU node runs the plugin -> blocked, naming the missing plugin pod",
        r.code == "gpu_capacity_unavailable"
        and "no eligible node with 2 nvidia.com/gpu runs a ready device plugin pod" in r.detail
        and "no eligible node advertises" not in r.detail
        and aa.calls == [],
    )
    kk, aa, r = pool_case([small, big], [ds], [plugin_pod("gpu-small", ds)], gpus=1)
    check(
        "S28",
        "1 GPU: the plugin-ready node takes it; its taint is tolerated, the other node's is not used",
        isinstance(r, bk.KubernetesJobLease)
        and aa.calls[0][2]["spec"]["tolerations"]
        == [
            {
                "key": "nvidia.com/gpu",
                "operator": "Equal",
                "value": "present",
                "effect": "NoSchedule",
            }
        ],
    )
    kk, aa, r = pool_case([small, big], [ds], [plugin_pod("gpu-big", ds)], gpus=1)
    check(
        "S29",
        "1 GPU: only the untainted big node runs the plugin -> no toleration for the small node's taint",
        isinstance(r, bk.KubernetesJobLease) and "tolerations" not in aa.calls[0][2]["spec"],
    )
    noselector = plugin()
    del noselector["spec"]["selector"]
    kk, aa, r = pool_case([node("2", name="gpu-1")], [noselector], [plugin_pod("gpu-1", ds)])
    check(
        "S30",
        "a plugin DaemonSet without a selector -> no pod is read, nothing counted",
        r.code == "gpu_capacity_unavailable"
        and not any("pods" in c[0] and "kube-system" in c[0] for c in kk.calls),
    )
    nouid = plugin()
    del nouid["metadata"]["uid"]
    kk, aa, r = pool_case(
        [node("2", name="gpu-1")], [nouid], [plugin_pod("gpu-1", ds, owner_uid="")]
    )
    check("S31", "a DaemonSet without a uid owns nothing", r.code == "gpu_capacity_unavailable")
    for tag, res, code in (
        (
            "S32",
            R(1, "", "Error from server (Forbidden): pods is forbidden"),
            "cluster_permission_denied",
        ),
        ("S33", R(1, "", "Unable to connect to the server"), "cluster_unreachable"),
        ("S34", R(0, "{}", ""), "cluster_unreachable"),
        ("S35", R(0, "not json", ""), "cluster_unreachable"),
    ):
        kk = gpu_cluster("2")

        def failing(args, *, stdin=None, timeout=60.0, kk=kk, res=res):
            if "pods" in args and "kube-system" in args:
                kk.calls.append((tuple(args), stdin, timeout))
                return res
            return FakeK8s.__call__(kk, args, stdin=stdin, timeout=timeout)

        p = provider(kk)
        p._kubectl = failing
        check(
            tag,
            f"a plugin pod list answer -> {code}, never a guess",
            is_blocked(p.validate_now(), code, "validate"),
        )
    bad = plugin()
    bad["spec"]["selector"]["matchLabels"] = {"name": 5}
    kk = FakeK8s()
    kk.daemonsets = [bad]
    check(
        "S36",
        "a non-string selector value is malformed -> cluster_unreachable",
        is_blocked(provider(kk).validate_now(), "cluster_unreachable", "validate"),
    )
    for i, mutate in enumerate(
        (
            lambda p: p.update(metadata="x"),
            lambda p: p["metadata"].update(ownerReferences="x"),
            lambda p: p["spec"].update(containers=["x"]),
            lambda p: p["status"].update(conditions=[1]),
        )
    ):
        pod = plugin_pod("gpu-1", ds)
        mutate(pod)
        kk, aa, r = pool_case([node("2", name="gpu-1")], [ds], [pod], ignore_selector=True)
        check(
            "S37",
            f"a malformed plugin pod -> cluster_unreachable, never ready ({i})",
            is_blocked(r, "cluster_unreachable", "provision"),
        )
    v = provider(gfd_cluster()).validate_now().to_dict()["gpu_pool"]
    check(
        "S38",
        "validate reports each node's own plugin readiness and each plugin's ready nodes",
        v["nodes"][0]["device_plugin_ready"] is True
        and v["device_plugins"][0]["ready_nodes"] == ["gpu-1"],
    )
    # P1 round-2 leftovers (P2 L2 advisory 4).
    k = FakeK8s()
    lease = submitted(k)
    add_pod(k, lease, "p", "2026-12-01T12:00:01Z")
    k.logs["p"] = "secret-free line\n"
    saved = bk.redact_text
    for i, exc in enumerate(
        (RuntimeError("x"), ValueError("y"), UnicodeError("z"), RecursionError())
    ):

        def raises(text, exc=exc):
            raise exc

        bk.redact_text = raises
        try:
            r = provider(k).get_logs_now(lease.lease_id)
        finally:
            bk.redact_text = saved
        check(
            "S39",
            f"a redactor raising {type(exc).__name__} -> BLOCKED log_redaction_failed, no text ({i})",
            is_blocked(r, "log_redaction_failed", "get_logs")
            and type(exc).__name__ in r.detail
            and "secret-free" not in json.dumps(r.to_dict()),
        )
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp) / "kubectl"
        fake.write_bytes(
            b"#!/bin/sh\nprintf 'ok \\377\\376 bytes\\n'\nprintf 'err \\377\\n' >&2\nexit 0\n"
        )
        fake.chmod(0o755)
        out = psp.SubprocessKubectl("ctx", binary=str(fake))(("logs", "x"))
        check(
            "S40",
            "SubprocessKubectl: invalid UTF-8 output is a typed result with U+FFFD, the rest kept",
            out.returncode == 0 and out.stdout == "ok �� bytes\n" and out.stderr == "err �\n",
        )
    k = FakeK8s()
    lease = submitted(k)
    add_pod(k, lease, "p", "2026-12-01T12:00:01Z")
    k.logs["p"] = "a � line password=hunter2secret\n"
    r = provider(k).get_logs_now(lease.lease_id)
    check(
        "S41",
        "a log with replacement characters is still redacted and returned",
        isinstance(r, bk.KubernetesJobLogs) and "�" in r.text and "hunter2secret" not in r.text,
    )
    # Mutation-gate pins (P3b).
    kk = FakeK8s()
    kk.nodes = [node("2", name="gpu-1")]
    kk.daemonsets = [plugin(), plugin(image="example.com/evil/k8s-device-plugin:1", name="evil")]
    names = [d["name"] for d in provider(kk).validate_now().to_dict()["gpu_pool"]["device_plugins"]]
    check(
        "S42",
        "a look-alike DaemonSet is not reported as a device plugin",
        names == ["nvidia-device-plugin"],
    )
    upper = plugin()
    upper["metadata"]["uid"] = "DS-UID-Upper"
    kk, aa, r = pool_case(
        [node("2", name="gpu-1")], [upper], [plugin_pod("gpu-1", upper, owner_uid="ds-uid-upper")]
    )
    check(
        "S43",
        "ownership compares the DaemonSet uid exactly (case matters)",
        r.code == "gpu_capacity_unavailable",
    )
    kk, aa, r = pool_case([node("2", name="GPU-1")], [ds], [plugin_pod("gpu-1", ds)])
    check(
        "S44",
        "a plugin pod counts only on the node of exactly that name",
        r.code == "gpu_capacity_unavailable",
    )
    for i, body in enumerate(("[]", '"x"', "5", "null")):
        kk = FakeK8s()
        kk.fail["namespace"] = R(0, body, "")
        check(
            "S45",
            f"a JSON answer that is not an object -> cluster_unreachable ({i})",
            is_blocked(provider(kk).provision_now(request()), "cluster_unreachable", "provision")
            and not creates(kk),
        )
    # P3a L2 advisory: the memory label has a plausibility ceiling and every device fact its provenance.
    t6 = _load_0806()
    import workers.training.compute_estimation as ce

    defs = json.loads(
        (ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json").read_text()
    )["$defs"]
    forged = str(95 * 10**15 // MIB)
    r = provider(gfd_cluster(memory=forged)).estimate_now(1, t6.request(device_uuid="")).to_dict()
    check(
        "S46",
        "a forged ~95 PB memory label is implausible: memory unknown, never 'fits'",
        r["memory_fit"]["status"] == "unknown"
        and r["memory_fit"]["unknown_reason"] == "device_memory_unavailable"
        and r["device"]["memory_per_device_bytes"] is None
        and r["device"]["memory_provenance"] == "implausible",
    )
    for tag, label, mib, prov in (
        ("S47", str(bk.MAX_GPU_MEMORY_MIB), bk.MAX_GPU_MEMORY_MIB, "node_label"),
        ("S48", str(bk.MAX_GPU_MEMORY_MIB + 1), None, "implausible"),
        ("S49", "0", None, "implausible"),
        ("S50", "81920", 81920, "node_label"),
        ("S51", "80GB", None, "unreadable"),
        ("S52", "", None, "unreadable"),
        ("S53", None, None, "absent"),
    ):
        n = provider(gfd_cluster(memory=label)).validate_now().to_dict()["gpu_pool"]["nodes"][0]
        check(
            tag,
            f"memory label {label!r} -> {mib} MiB, provenance {prov}",
            n["memory_mib"] == mib and n["memory_provenance"] == prov,
        )
    check(
        "S54",
        "the ceiling is 1 TiB per device",
        bk.MAX_GPU_MEMORY_MIB == 1024 * 1024 and bk.MAX_GPU_MEMORY_MIB * MIB == 2**40,
    )
    e = provider(gfd_cluster(product=None)).estimate_now(1, t6.request(device_uuid="")).to_dict()
    check(
        "S55",
        "a product without a label is provenance 'absent'; a labelled one 'node_label'",
        e["device"]["product_provenance"] == "absent"
        and provider(gfd_cluster())
        .estimate_now(1, t6.request(device_uuid=""))
        .to_dict()["device"]["product_provenance"]
        == "node_label",
    )
    check(
        "S56",
        "08-domain declares the provenance values the module uses",
        defs["ByocComputeEstimate"]["properties"]["device"]["properties"]["memory_provenance"][
            "enum"
        ]
        == list(bk.FACT_PROVENANCE)
        and "memory_provenance" in defs["ByocComputeEstimate"]["properties"]["device"]["required"],
    )
    for i, prov in enumerate(("guessed", "", None)):
        bad = copy.deepcopy(e)
        bad["device"]["memory_provenance"] = prov
        check(
            "S57",
            f"a tampered provenance is refused by 08-domain ({i})",
            not t6.t3.validate(defs["EstimateResult"], defs, bad),
        )
    check(
        "S58",
        "real BYOC estimates with each provenance validate",
        all(
            t6.t3.validate(
                defs["EstimateResult"],
                defs,
                provider(gfd_cluster(memory=m))
                .estimate_now(1, t6.request(device_uuid=""))
                .to_dict(),
            )
            for m in ("81920", forged, "x", None)
        )
        and ce.ESTIMATE_PROVIDERS,
    )
    rc, out, err = run_cli(["byoc-kubernetes", "validate", *scope()], FakeK8s())
    check("S13", "CLI validate without the admission policy is a usage error (exit 2)", rc == 2)
    c = Controls(findings=(finding,))
    rc, out, _ = run_cli(["byoc-kubernetes", "validate", *scope(), *policy_args()], FakeK8s(), c)
    check(
        "S14",
        "CLI validate on a namespace admission would block -> exit 3, admission_blocked",
        rc == 3 and out["code"] == "admission_blocked" and len(c.calls) == 1,
    )


# ------------------------------------------------------------------------------------------------
# T P3b: content-free FTF-0903 events per operation
# ------------------------------------------------------------------------------------------------


class Timer:
    def __init__(self, *values: float) -> None:
        self.values = list(values)

    def __call__(self) -> float:
        return self.values.pop(0)


def observed(k: FakeK8s, timer=None, **kw):
    seen: list = []
    p = bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=k,
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        admission=policy(),
        clock=Clock(),
        admit=kw.get("admit") or Admit(),
        controls=Controls(),
        events=seen.append,
        timer=timer or Timer(*[float(i) for i in range(100)]),
    )
    return p, seen


def section_t() -> None:
    from packages.security import content_free_telemetry as cft

    k = FakeK8s()
    p, seen = observed(k, Timer(10.0, 10.25))
    lease = p.provision_now(request())
    span, log = seen
    check(
        "T1",
        "a submit -> one span (name, ok, measured duration) and one log (info, submitted, job id)",
        len(seen) == 2
        and span.kind == "span"
        and dict(span.fields)
        == {
            "span_id": span.fields["span_id"],
            "name": "byoc_kubernetes_provision",
            "duration_ms": 250.0,
            "status": "ok",
        }
        and log.kind == "log"
        and dict(log.fields)
        == {
            "request_id": span.fields["span_id"],
            "job_id": lease.lease_id,
            "level": "info",
            "message_code": "submitted",
        },
    )
    check("T2", "the span and log share one fresh request id", len(span.fields["span_id"]) == 36)
    p, seen = observed(k)
    r = p.get_status_now(lease.lease_id)
    check(
        "T3",
        "status -> the job's real state is the message code, the job id from the request",
        seen[1].fields["message_code"] == r.state == "pending"
        and seen[1].fields["job_id"] == lease.lease_id
        and seen[0].fields["name"] == "byoc_kubernetes_get_status",
    )
    kk = FakeK8s()
    kk.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = OTHER_ORG
    p, seen = observed(kk)
    p.provision_now(request())
    check(
        "T4",
        "a refusal -> span error with the code, log warning with the code, no job id",
        dict(seen[0].fields)["status"] == "error"
        and seen[0].fields["error_code"] == "namespace_not_assigned_to_tenant"
        and seen[1].fields["level"] == "warning"
        and seen[1].fields["message_code"] == "namespace_not_assigned_to_tenant"
        and "job_id" not in seen[1].fields,
    )
    p, seen = observed(FakeK8s(), adm=None)
    p._admission = None
    p.provision_now(request())
    check(
        "T5",
        "a BLOCKED result -> log level error with the typed code",
        seen[1].fields["level"] == "error"
        and seen[1].fields["message_code"] == "admission_not_configured"
        and seen[0].fields["error_code"] == "admission_not_configured",
    )
    p, seen = observed(FakeK8s())
    p.get_logs_now("not-a-uuid")
    check("T6", "a malformed lease id is never echoed as a job id", "job_id" not in seen[1].fields)
    p, seen = observed(FakeK8s())
    other = "33333333-3333-4333-8333-333333333334"
    p.terminate_now(other)
    check(
        "T7",
        "a well-formed id the tenant cannot see is the job id of the refused request",
        seen[1].fields["job_id"] == other and seen[1].fields["message_code"] == "job_not_found",
    )
    t6 = _load_0806()
    for tag, call, name in (
        ("T8", lambda p: p.validate_now(), "byoc_kubernetes_validate"),
        ("T9", lambda p: p.estimate_now(1, t6.request(device_uuid="")), "byoc_kubernetes_estimate"),
        (
            "T10",
            lambda p: p.get_logs_now(lease.lease_id, limit_bytes=10),
            "byoc_kubernetes_get_logs",
        ),
        ("T11", lambda p: p.terminate_now(lease.lease_id), "byoc_kubernetes_terminate"),
        ("T12", lambda p: asyncio.run(p.get_status(lease.lease_id)), "byoc_kubernetes_get_status"),
    ):
        p, seen = observed(gfd_cluster() if tag == "T9" else k)
        call(p)
        check(
            tag,
            f"{name} emits exactly one span and one log",
            [e.kind for e in seen] == ["span", "log"] and seen[0].fields["name"] == name,
        )
    p, seen = observed(gfd_cluster())
    p.estimate_now(1, t6.request(device_uuid=""))
    p.estimate_now(0, t6.request(device_uuid=""))
    check(
        "T14",
        "estimate events: estimated, then cpu_estimate_unsupported as an error",
        seen[1].fields["message_code"] == "estimated"
        and seen[3].fields["message_code"] == "cpu_estimate_unsupported"
        and seen[2].fields["status"] == "error",
    )
    kk = FakeK8s()
    secret_ns_label = "TOPSECRET-hunter2"
    kk.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = secret_ns_label
    lk = FakeK8s()
    ll = submitted(lk)
    add_pod(lk, ll, "p", "2026-12-01T12:00:01Z")
    lk.logs["p"] = "password=hunter2secret and more text\n"
    every = []
    for prov_k, call in (
        (kk, lambda p: p.provision_now(request(holder_ref="holder-with-secret-ish-name"))),
        (lk, lambda p: p.get_logs_now(ll.lease_id)),
        (kk, lambda p: p.validate_now()),
    ):
        p, seen = observed(prov_k)
        call(p)
        every += seen
    text = json.dumps([dict(e.fields) for e in every], default=str)
    check(
        "T15",
        "events never carry details, log text, holder refs, namespaces or cluster labels",
        all(
            x not in text
            for x in ("hunter2", "TOPSECRET", "holder-with", NS, "password", "admission policy")
        ),
    )
    check(
        "T16",
        "every event re-validates against FTF-0903's closed schemas",
        all(cft.emit_event(e.kind, dict(e.fields)) == e for e in every),
    )
    p, seen = observed(FakeK8s())
    p.validate_now()
    p.validate_now()
    check(
        "T17",
        "each call has its own request id",
        seen[0].fields["span_id"] != seen[2].fields["span_id"],
    )
    p = provider(FakeK8s())
    check(
        "T18",
        "no sink -> no events and the same result",
        p.validate_now().to_dict() == observed(FakeK8s())[0].validate_now().to_dict(),
    )
    p, seen = observed(FakeK8s(), Timer(5.0, 4.0))
    p.validate_now()
    check(
        "T19",
        "a clock that steps back gives duration 0, never negative",
        seen[0].fields["duration_ms"] == 0.0,
    )
    rc, out, err = run_cli(["byoc-kubernetes", "validate", *scope(), *policy_args()], FakeK8s())
    lines = [json.loads(x) for x in err.splitlines() if x.startswith("{")]
    check(
        "T20",
        "CLI: the result on stdout, its two content-free events as JSON lines on stderr",
        rc == 0
        and out["status"] == "AVAILABLE"
        and [x["event"] for x in lines] == ["span", "log"]
        and lines[0]["name"] == "byoc_kubernetes_validate"
        and lines[1]["message_code"] == "available",
    )

    def broken_sink(event):
        raise OSError("stderr closed")

    k2 = FakeK8s()
    p2 = bk.BYOCKubernetesProvider(
        job_leases=JobLeases(),
        identity_key=IDENTITY_KEY,
        kubectl=k2,
        organization_id=ORG,
        project_id=PROJ,
        namespace=NS,
        admission=policy(),
        clock=Clock(),
        admit=Admit(),
        controls=Controls(),
        events=broken_sink,
    )
    r2 = p2.provision_now(request())
    check(
        "T22",
        "a failing event sink never changes the result: the created Job's lease is returned",
        isinstance(r2, bk.KubernetesJobLease) and len(k2.jobs) == 1,
    )
    check(
        "T21",
        "the provider's default sink discards events (they are opt-in by the caller)",
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["events"](None) is None
        and worker._event_to_stderr is not None,
    )


# ------------------------------------------------------------------------------------------------
# U P3c: durable job leases (FTF-0803-P2 table, byoc_kubernetes rows)
# ------------------------------------------------------------------------------------------------


def section_u() -> None:
    k = FakeK8s()
    store = leases_of(k)
    lease = provider(k).provision_now(request())
    job = k.jobs[lease.job_name]
    ann = job["metadata"]["annotations"]
    row = store.rows[lease.lease_record_id]
    check(
        "U1",
        "submit takes one durable lease on this Job before creating it; the Job carries record and epoch",
        isinstance(lease, bk.KubernetesJobLease)
        and store.calls[0] == ("acquire", request().holder_ref, lease.lease_id)
        and (row.holder_ref, row.resource_id, row.state)
        == (request().holder_ref, lease.lease_id, "active")
        and ann[bk.LEASE_RECORD_ANNOTATION] == lease.lease_record_id
        and ann[bk.EPOCH_ANNOTATION] == str(lease.fencing_epoch) == str(row.fencing_epoch)
        and lease.to_dict()["fencing_epoch"] == row.fencing_epoch,
    )
    again = provider(k).provision_now(request())
    check(
        "U2",
        "a replay returns the same lease record and epoch, no second lease",
        again.replayed is True
        and (again.lease_record_id, again.fencing_epoch)
        == (lease.lease_record_id, lease.fencing_epoch)
        and len(store.rows) == 1,
    )
    kk, aa = FakeK8s(), Admit()
    p = provider(kk, aa)
    p._job_leases = None
    r = p.provision_now(request())
    check(
        "U3",
        "no lease store -> BLOCKED lease_store_not_configured before admission, no Job",
        is_blocked(r, "lease_store_not_configured", "provision")
        and aa.calls == []
        and not creates(kk),
    )
    for i, exc in enumerate((RuntimeError("db down"), lp.LeaseStoreRefused("invalid_request"))):
        kk = FakeK8s()
        r = provider(kk, leases=JobLeases(fail=exc)).provision_now(request())
        check(
            "U4",
            f"a store fault or refusal -> BLOCKED lease_store_unavailable, no Job ({i})",
            is_blocked(r, "lease_store_unavailable", "provision") and not creates(kk),
        )
    kk = FakeK8s()
    st = leases_of(kk)
    st.acquire(request().holder_ref, str(uuid.uuid4()))
    r = provider(kk).provision_now(request())
    check(
        "U5",
        "the holder holds a lease on another job and no Job of it exists -> holder_conflict, no Job",
        is_refused(r, "holder_conflict", "provision") and not creates(kk),
    )

    class Racing(JobLeases):
        """The holder's other submission creates its Job while ours waits on the lease."""

        def __init__(self, kk, winner_job, winner_lease):
            super().__init__()
            self.kk, self.winner_job = kk, winner_job
            self.rows[winner_lease.lease_record_id] = bk.JobLeaseRow(
                winner_lease.lease_record_id,
                winner_lease.holder_ref,
                winner_lease.lease_id,
                "active",
                7,
                # FTF-0808-P2-F1: the winner's lease was written in this same cluster (0054).
                bk.scope_digest("byoc_kubernetes", "ks-uid", NS),
            )

        def acquire(self, holder_ref, resource_id, scope_digest=None):
            self.kk.jobs[self.winner_job["metadata"]["name"]] = self.winner_job
            return super().acquire(holder_ref, resource_id, scope_digest)

    kw = FakeK8s()
    wl = submitted(kw)
    kk = FakeK8s()
    r = provider(kk, leases=Racing(kk, copy.deepcopy(kw.jobs[wl.job_name]), wl)).provision_now(
        request()
    )
    check(
        "U6",
        "the holder's other submission won the lease and its Job exists -> replay of that Job",
        isinstance(r, bk.KubernetesJobLease)
        and r.replayed is True
        and r.lease_id == wl.lease_id
        and r.fencing_epoch == 7
        and not creates(kk),
    )

    class Wrong(JobLeases):
        def acquire(self, holder_ref, resource_id, scope_digest=None):
            row, replayed = super().acquire(holder_ref, resource_id, scope_digest)
            return dataclasses.replace(row, resource_id=str(uuid.uuid4())), replayed

    kk = FakeK8s()
    r = provider(kk, leases=Wrong()).provision_now(request())
    check(
        "U7",
        "a lease row for another job -> BLOCKED lease_store_unavailable, no Job",
        is_blocked(r, "lease_store_unavailable", "provision") and not creates(kk),
    )
    kk = FakeK8s()
    st = leases_of(kk)
    r = provider(kk).provision_now(request())
    order = [c[0] for c in st.calls if c[0] in ("acquire", "get")]
    check(
        "U7b",
        "FTF-0808-F1: provision re-reads its lease before the create and after the read-back "
        f"(acquire, then two fence reads) ({order})",
        isinstance(r, bk.KubernetesJobLease) and order == ["acquire", "get", "get"],
    )
    kk = FakeK8s()
    kk.fail["create"] = R(1, "", "Error from server (Forbidden): jobs.batch is forbidden")
    st = leases_of(kk)
    r = provider(kk).provision_now(request())
    check(
        "U8",
        "the create fails -> its lease is released, the result is the create failure",
        is_blocked(r, "job_create_failed", "provision") and st.active() == [] and len(st.rows) == 1,
    )
    kk = FakeK8s()
    kk.create_mutate = lambda job: job["spec"]["template"]["spec"].update(hostNetwork=True)
    st = leases_of(kk)
    r = provider(kk).provision_now(request())
    check(
        "U9",
        "a mutated Job is deleted and its lease released",
        is_blocked(r, "job_template_mutated", "provision") and st.active() == [] and not kk.jobs,
    )
    kk = FakeK8s()
    kk.fail["create"] = R(1, "", "Error from server (Forbidden): jobs.batch is forbidden")
    r = provider(kk, leases=JobLeases(release_fails=RuntimeError("db down"))).provision_now(
        request()
    )
    check(
        "U10",
        "the lease cannot be released after a failed create -> BLOCKED naming both",
        is_blocked(r, "lease_store_unavailable", "provision")
        and "job_create_failed" in r.detail
        and "RuntimeError" in r.detail,
    )
    k = FakeK8s()
    st = leases_of(k)
    lease = provider(k).provision_now(request())
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U11",
        "terminate deletes the Job, verifies it, then releases its lease",
        isinstance(t, bk.KubernetesJobCancelled)
        and t.lease_released is True
        and t.lease_record_id == lease.lease_record_id
        and st.rows[lease.lease_record_id].state == "released"
        and ("release", uuid.UUID(lease.lease_record_id)) in st.calls,
    )
    k = FakeK8s()
    st = leases_of(k)
    lease = provider(k).provision_now(request())
    st.release_fails = RuntimeError("db down")
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U12",
        "a release failure after a verified deletion -> BLOCKED lease_store_unavailable, the Job is gone",
        is_blocked(t, "lease_store_unavailable", "terminate")
        and not k.jobs
        and "deleted and verified" in t.detail,
    )
    from packages.component_contracts import job_identity as ji_u

    def resign(kk, ll, record):
        """Point the Job at `record` and re-sign its identity to match: what only a holder of
        the identity key could do."""
        ann = kk.jobs[ll.job_name]["metadata"]["annotations"]
        ann[bk.LEASE_RECORD_ANNOTATION] = record
        ann[bk.IDENTITY_ANNOTATION] = ji_u.sign_worker_job_identity(
            ji_u.mint_worker_job_identity(
                organization_id=uuid.UUID(ORG),
                project_id=uuid.UUID(PROJ),
                job_id=uuid.UUID(ll.lease_id),
                component_key=bk.IDENTITY_COMPONENT,
                policy_version=bk.IDENTITY_POLICY_VERSION,
                allowed_object_refs=frozenset({bk.LEASE_REF_PREFIX + record}),
                issued_at=datetime(2026, 12, 1, 11, 59, tzinfo=UTC),
                ttl_seconds=7200,
                fencing_epoch=ll.fencing_epoch,
            ),
            signing_key=IDENTITY_KEY,
        )

    k = FakeK8s()
    st = leases_of(k)
    lease = provider(k).provision_now(request())
    other = st.acquire("other-holder", str(uuid.uuid4()))[0]
    k.jobs[lease.job_name]["metadata"]["annotations"][bk.LEASE_RECORD_ANNOTATION] = (
        other.lease_record_id
    )
    before = len(st.calls)
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U13",
        "a Job whose record annotation is swapped for another lease: the signed identity no "
        "longer holds -> job_not_found, the Job untouched, no store call",
        is_refused(t, "job_not_found", "terminate")
        and lease.job_name in k.jobs
        and st.rows[other.lease_record_id].state == "active"
        and len(st.calls) == before,
    )
    k = FakeK8s()
    st = leases_of(k)
    lease = provider(k).provision_now(request())
    other = st.acquire("other-holder", str(uuid.uuid4()))[0]
    resign(k, lease, other.lease_record_id)
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U13b",
        "even a validly signed record of another job's lease: deleted, that lease is NOT released",
        is_blocked(t, "lease_store_unavailable", "terminate")
        and st.rows[other.lease_record_id].state == "active"
        and not k.jobs,
    )
    k = FakeK8s()
    st = leases_of(k)
    lease = provider(k).provision_now(request())
    del k.jobs[lease.job_name]["metadata"]["annotations"][bk.LEASE_RECORD_ANNOTATION]
    before = len(st.calls)
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U14",
        "a Job with no lease record annotation -> job_not_found, the Job untouched, no store call",
        is_refused(t, "job_not_found", "terminate")
        and lease.job_name in k.jobs
        and len(st.calls) == before,
    )
    k = FakeK8s()
    lease = provider(k).provision_now(request())
    p = provider(k)
    p._job_leases = None
    t = p.terminate_now(lease.lease_id)
    check(
        "U15",
        "terminate without a store still deletes the Job, then reports the lease not released",
        is_blocked(t, "lease_store_not_configured", "terminate") and not k.jobs,
    )
    k = FakeK8s()
    lease = provider(k).provision_now(request())
    k.jobs[lease.job_name]["metadata"]["annotations"][bk.LEASE_RECORD_ANNOTATION] = "not-a-uuid"
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U16",
        "a malformed, unsigned lease record -> job_not_found, the Job untouched",
        is_refused(t, "job_not_found", "terminate") and lease.job_name in k.jobs,
    )
    k = FakeK8s()
    lease = provider(k).provision_now(request())
    resign(k, lease, "not-a-uuid")
    t = provider(k).terminate_now(lease.lease_id)
    check(
        "U16b",
        "a malformed record even when signed -> BLOCKED after the deletion",
        is_blocked(t, "lease_store_unavailable", "terminate") and not k.jobs,
    )
    import inspect

    check(
        "U17",
        "the provider never supplies a fencing epoch: acquire takes only holder, Job and (FTF-0808-"
        "P2-F1, 0054) the scope digest",
        list(inspect.signature(bk.JobLeaseStore.acquire).parameters)
        == ["self", "holder_ref", "resource_id", "scope_digest"],
    )
    if str(ROOT / "apps" / "api") not in sys.path:
        sys.path.insert(0, str(ROOT / "apps" / "api"))
    import workers.training.device_lease_binding as binding_mod

    import app.compute.device_lease_store as lease_store_mod

    check(
        "U17b",
        "no epoch can be supplied anywhere down the BYOC acquire path: store and binding take "
        "only holder and Job",
        list(inspect.signature(lease_store_mod.acquire_job_lease).parameters)
        # FTF-0808-P2-F1 (0054) adds only the scope digest, FTF-0802-F1 (0058) the lease's own
        # first-beat window; still no epoch parameter.
        == [
            "session",
            "context",
            "actor",
            "holder_ref",
            "resource_id",
            "scope_digest",
            "first_beat_seconds",
        ]
        and list(inspect.signature(binding_mod.SqlJobLeaseStore.acquire).parameters)
        == ["self", "holder_ref", "resource_id", "scope_digest"],
    )
    k = FakeK8s()
    st = leases_of(k)
    a = provider(k).provision_now(request(holder_ref="h-a"))
    b = provider(k).provision_now(request(holder_ref="h-b"))
    check(
        "U18", "each new lease carries a strictly larger epoch", b.fencing_epoch > a.fencing_epoch
    )
    kk = FakeK8s()
    saved_admit = bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"]
    bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = Admit()
    try:
        rc, out, _ = run_cli(submit_argv(), kk)
    finally:
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
    check(
        "U19",
        "CLI submit records a lease (exit 0, epoch in the result)",
        rc == 0 and out["fencing_epoch"] > 0 and len(leases_of(kk).rows) == 1,
    )
    saved = worker.BYOC_JOB_LEASES
    try:
        worker.BYOC_JOB_LEASES = lambda environ, org: None
        worker.KUBECTL_FACTORY = lambda context: kk
        worker.BYOC_CONTROLS = Controls()
        out_io, err_io = io.StringIO(), io.StringIO()
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = Admit()
        with redirect_stdout(out_io), redirect_stderr(err_io):
            rc = worker.main(submit_argv(**{"--holder-ref": "cli-nolease"}), env={})
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
        check(
            "U20",
            "CLI submit without a database -> exit 3, lease_store_not_configured",
            rc == 3 and json.loads(out_io.getvalue())["code"] == "lease_store_not_configured",
        )
    finally:
        worker.BYOC_JOB_LEASES = saved
    check(
        "U21",
        "the worker's job lease store is the database one, absent without SOVRA_DATABASE_URL",
        ORIGINAL_JOB_LEASES is worker._sql_job_lease_store
        and worker._sql_job_lease_store({}, uuid.UUID(ORG)) is None,
    )


# ------------------------------------------------------------------------------------------------
# V P3c: signed resource identity (FTF-R002 job_identity envelope)
# ------------------------------------------------------------------------------------------------


def section_v() -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from packages.component_contracts import job_identity as ji

    k = FakeK8s()
    lease = provider(k).provision_now(request())
    ann = k.jobs[lease.job_name]["metadata"]["annotations"]
    ident = ji.verify_worker_job_identity(
        ann[bk.IDENTITY_ANNOTATION],
        signing_key=IDENTITY_KEY,
        now=dt(2026, 12, 1, 12, 0, tzinfo=UTC),
    )
    check(
        "V1",
        "the Job carries an identity signed with the key, naming exactly its org, project, lease, epoch",
        (ident.organization_id, ident.project_id, ident.job_id, ident.fencing_epoch)
        == (uuid.UUID(ORG), uuid.UUID(PROJ), uuid.UUID(lease.lease_id), lease.fencing_epoch)
        and (ident.component_key, ident.policy_version)
        == (bk.IDENTITY_COMPONENT, bk.IDENTITY_POLICY_VERSION)
        and ident.allowed_object_refs == frozenset({"compute-lease:" + lease.lease_record_id})
        and (ident.expires_at - ident.issued_at).total_seconds()
        == request().active_deadline_seconds + 3600,
    )
    p = provider(k)
    check(
        "V2",
        "status, logs and cancel work on a Job whose identity verifies",
        isinstance(p.get_status_now(lease.lease_id), bk.KubernetesJobStatus)
        and not is_refused(p.get_logs_now(lease.lease_id), "job_not_found", "get_logs"),
    )

    def forged(ll, **over):
        """An envelope for the Job under test, signed with the test key unless `key` says
        otherwise, with exactly the given fields forged."""
        values = {
            "organization_id": uuid.UUID(ORG),
            "project_id": uuid.UUID(PROJ),
            "job_id": uuid.UUID(ll.lease_id),
            "component_key": bk.IDENTITY_COMPONENT,
            "policy_version": bk.IDENTITY_POLICY_VERSION,
            "allowed_object_refs": frozenset({bk.LEASE_REF_PREFIX + ll.lease_record_id}),
            "issued_at": dt(2026, 12, 1, 11, 59, tzinfo=UTC),
            "ttl_seconds": 7200,
            "fencing_epoch": ll.fencing_epoch,
        }
        key = over.pop("key", IDENTITY_KEY)
        values.update(over)
        return ji.sign_worker_job_identity(ji.mint_worker_job_identity(**values), signing_key=key)

    early = dt(2026, 12, 1, 10, 0, tzinfo=UTC)
    for tag, desc, token_for in (
        ("V3", "no identity", lambda ll: None),
        ("V4", "an unsigned or garbage token", lambda ll: "not-a-token"),
        ("V5", "signed with another key", lambda ll: forged(ll, key=b"x" * 32)),
        (
            "V6a",
            "signed for another organization",
            lambda ll: forged(ll, organization_id=uuid.UUID(OTHER_ORG)),
        ),
        ("V6b", "signed for another project", lambda ll: forged(ll, project_id=uuid.uuid4())),
        ("V6c", "signed for no project", lambda ll: forged(ll, project_id=None)),
        ("V6d", "signed for another lease", lambda ll: forged(ll, job_id=uuid.uuid4())),
        (
            "V6e",
            "signed for another fencing epoch",
            lambda ll: forged(ll, fencing_epoch=ll.fencing_epoch + 1),
        ),
        ("V6f", "signed for another component", lambda ll: forged(ll, component_key="vllm")),
        ("V6g", "signed under another policy version", lambda ll: forged(ll, policy_version="v0")),
        (
            "V6h",
            "signed for another lease record",
            lambda ll: forged(
                ll, allowed_object_refs=frozenset({bk.LEASE_REF_PREFIX + str(uuid.uuid4())})
            ),
        ),
        (
            "V6i",
            "signing an extra object ref beside the record",
            lambda ll: forged(
                ll,
                allowed_object_refs=frozenset(
                    {bk.LEASE_REF_PREFIX + ll.lease_record_id, "bucket:x"}
                ),
            ),
        ),
        (
            "V7",
            "already expired when the Job was created",
            lambda ll: forged(ll, issued_at=early, ttl_seconds=60),
        ),
        ("V7b", "the control: a correct forged-by-us envelope verifies", lambda ll: forged(ll)),
    ):
        kk = FakeK8s()
        ll = provider(kk).provision_now(request())
        annotations = kk.jobs[ll.job_name]["metadata"]["annotations"]
        token = token_for(ll)
        if token is None:
            del annotations[bk.IDENTITY_ANNOTATION]
        else:
            annotations[bk.IDENTITY_ANNOTATION] = token
        pk = provider(kk)
        results = (
            pk.get_status_now(ll.lease_id),
            pk.get_logs_now(ll.lease_id),
            pk.terminate_now(ll.lease_id),
        )
        if tag == "V7b":
            check(
                tag,
                desc,
                isinstance(results[0], bk.KubernetesJobStatus)
                and isinstance(results[2], bk.KubernetesJobCancelled),
            )
            continue
        check(
            tag,
            f"{desc} -> job_not_found on status, logs and cancel; the Job is untouched",
            all(
                is_refused(r, "job_not_found", op)
                for r, op in zip(results, ("get_status", "get_logs", "terminate"), strict=True)
            )
            and ll.job_name in kk.jobs
            and not any("delete" in c[0] for c in kk.calls),
        )
    kk = FakeK8s()
    ll = provider(kk).provision_now(request())
    kk.jobs[ll.job_name]["metadata"]["annotations"][bk.EPOCH_ANNOTATION] = str(ll.fencing_epoch + 1)
    check(
        "V8",
        "an epoch annotation the identity does not name -> job_not_found",
        is_refused(provider(kk).get_status_now(ll.lease_id), "job_not_found", "get_status"),
    )
    for i, created in enumerate((None, "2026-12-01T12:00:00", "yesterday")):
        kk = FakeK8s()
        ll = provider(kk).provision_now(request())
        if created is None:
            del kk.jobs[ll.job_name]["metadata"]["creationTimestamp"]
        else:
            kk.jobs[ll.job_name]["metadata"]["creationTimestamp"] = created
        check(
            "V9",
            f"a missing, naive or malformed creation time -> job_not_found ({i})",
            is_refused(provider(kk).get_status_now(ll.lease_id), "job_not_found", "get_status"),
        )
    kk = FakeK8s()
    ll = provider(kk).provision_now(request())
    kk.jobs[ll.job_name]["metadata"]["creationTimestamp"] = "2026-12-01T12:00:00Z"
    late = provider(kk)
    late._clock = lambda: dt(2026, 12, 20, tzinfo=UTC)
    check(
        "V10",
        "a long Job stays reachable after its envelope's expiry (checked as of its creation)",
        isinstance(late.get_status_now(ll.lease_id), bk.KubernetesJobStatus),
    )
    kk, aa = FakeK8s(), Admit()
    pn = provider(kk, aa)
    pn._identity_key = None
    check(
        "V11",
        "no identity key -> submit BLOCKED identity_key_not_configured before admission, no Job",
        is_blocked(pn.provision_now(request()), "identity_key_not_configured", "provision")
        and aa.calls == []
        and not creates(kk),
    )
    kk = FakeK8s()
    ll = provider(kk).provision_now(request())
    pn = provider(kk)
    pn._identity_key = None
    check(
        "V12",
        "no identity key -> status, logs and cancel BLOCKED identity_key_not_configured, the Job untouched",
        all(
            is_blocked(r, "identity_key_not_configured", op)
            for r, op in (
                (pn.get_status_now(ll.lease_id), "get_status"),
                (pn.get_logs_now(ll.lease_id), "get_logs"),
                (pn.terminate_now(ll.lease_id), "terminate"),
            )
        )
        and ll.job_name in kk.jobs,
    )
    for i, key in enumerate((b"short", "x" * 40, bytearray(40))):
        try:
            bk.BYOCKubernetesProvider(
                kubectl=FakeK8s(),
                organization_id=ORG,
                project_id=PROJ,
                namespace=NS,
                identity_key=key,
            )
            ok = False
        except ValueError:
            ok = True
        check("V13", f"a key that is not at least 32 bytes is refused ({i})", ok)
    kk = FakeK8s()
    ll = provider(kk).provision_now(request())
    del kk.jobs[ll.job_name]["metadata"]["annotations"][bk.IDENTITY_ANNOTATION]
    check(
        "V14",
        "a replay onto a Job without a valid identity -> holder_conflict",
        is_refused(provider(kk).provision_now(request()), "holder_conflict", "provision"),
    )
    # CLI: the key comes from a secret REFERENCE through FTF-0202's resolver; never printed.
    import packages.litellm_client.secret_manager_integration as smi

    check(
        "V15",
        "the CLI's key resolver is the secret-reference one",
        ORIGINAL_IDENTITY_KEY is worker._resolve_identity_key,
    )
    check("V16", "no reference -> no key", worker._resolve_identity_key({}) is None)
    err = io.StringIO()
    with redirect_stderr(err):
        none = worker._resolve_identity_key(
            {"SOVRA_JOB_IDENTITY_KEY_REF": "openbao://kv/sovra/job-identity/key"}
        )
    check(
        "V17",
        "a reference without a reachable secret manager -> no key, the failure class only",
        none is None and "SecretManagerConfigurationError" in err.getvalue(),
    )
    saved = smi.resolve_secret_ref
    # A fake key generated per run: the stubbed resolver needs no fixed value.
    secret = "fake-identity-key-" + secrets.token_urlsafe(24)
    try:
        smi.resolve_secret_ref = lambda ref, *, config, now=None: secret
        env = {
            "SOVRA_JOB_IDENTITY_KEY_REF": "openbao://kv/sovra/job-identity/key",
            "SOVRA_OPENBAO_ADDR": "https://bao.example",
            "SOVRA_OPENBAO_TOKEN": "t",
        }
        got, said = silent_resolve(env)
        check(
            "V18",
            "a resolved reference -> its value is the key, never printed or logged",
            got == secret.encode() and secret not in said,
        )
        smi.resolve_secret_ref = lambda ref, *, config, now=None: "too-short-key"
        got, said = silent_resolve(env)
        check(
            "V19",
            "a resolved key shorter than 32 bytes -> no key, never printed or logged",
            got is None and "too-short-key" not in said,
        )

        def boom(ref, *, config, now=None):
            raise smi.SecretNotFoundError(f"field missing for {secret}")

        smi.resolve_secret_ref = boom
        err = io.StringIO()
        with redirect_stderr(err):
            r = worker._resolve_identity_key(env)
        check(
            "V20",
            "a failed resolution never echoes the error text (which could carry a value)",
            r is None and secret not in err.getvalue() and "SecretNotFoundError" in err.getvalue(),
        )
    finally:
        smi.resolve_secret_ref = saved
    kk = FakeK8s()
    saved_admit = bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"]
    bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = Admit()
    try:
        rc, out, err_text = run_cli(submit_argv(), kk)
    finally:
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
    check(
        "V21",
        "the key never appears in the CLI's result, events or evidence",
        rc == 0
        and IDENTITY_KEY.hex() not in json.dumps(out) + err_text
        and str(IDENTITY_KEY) not in json.dumps(out) + err_text,
    )


# ------------------------------------------------------------------------------------------------
# W/X/Y/Z P3c: the job lease store (real SQLite, FTF-0803-P2's harness), its binding, the
# migration's reviewed SQL, and the worker's lease/identity factories
# ------------------------------------------------------------------------------------------------


def _load_0803_p2():
    sys.path.insert(0, str(ROOT / "apps" / "api"))
    spec = importlib.util.spec_from_file_location(
        "t0803p2", ROOT / "tests" / "tasks" / "test_ftf_0803_p2.py"
    )
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    # FTF-TESTXMOD-F1: not in sys.modules, so hand it to the guard (its checks count).
    return collectors_guard.track(mod)


@contextlib.contextmanager
def job_world(t2):
    """FTF-0803-P2's SQLite world plus the BYOC exclusivity index, reported as psycopg would."""
    original = t2.pg_name

    def pg_name(message):
        if "compute_device_leases.resource_id" in message:
            return "uq_compute_device_leases_active_resource"
        return original(message)

    t2.pg_name = pg_name
    try:
        with t2.sqlite_world() as w:
            w.session.execute(
                t2.text(
                    "CREATE UNIQUE INDEX uq_compute_device_leases_active_resource ON compute_device_leases "
                    "(organization_id, provider, resource_id) WHERE state = 'active' AND resource_id IS NOT NULL"
                )
            )
            w.session.commit()
            yield w
    finally:
        t2.pg_name = original


def section_w() -> None:
    t2 = _load_0803_p2()
    store = t2.store
    actor = store.DeviceLeaseActor("worker", "training-worker", "req-w")
    res = str(uuid.uuid4())

    def code(fn):
        try:
            fn()
        except store.DeviceLeaseError as exc:
            return exc.code
        return None

    with job_world(t2) as w:
        got = store.acquire_job_lease(w.session, w.ctx1, actor, holder_ref="job-w", resource_id=res)
        rows = w.rows()
        check(
            "W1",
            "a job lease: one byoc_kubernetes row, the resource id, no device columns, a sequence epoch",
            got.replayed is False
            and len(rows) == 1
            and (
                rows[0]["provider"],
                rows[0]["resource_id"],
                rows[0]["holder_ref"],
                rows[0]["state"],
            )
            == ("byoc_kubernetes", res, "job-w", "active")
            and all(
                rows[0][c] is None
                for c in (
                    "device_uuid",
                    "device_index",
                    "device_name",
                    "device_memory_total_bytes",
                    "min_vram_bytes",
                )
            )
            and rows[0]["fencing_epoch"] == got.lease.fencing_epoch > 0
            and rows[0]["created_by"] == "training-worker",
        )
        ev = w.audit.events
        check(
            "W2",
            "one content-free audit event: compute_job_lease.acquire with provider and epoch only",
            len(ev) == 1
            and ev[0]["action"] == "compute_job_lease.acquire"
            and ev[0]["details"]
            == {"provider": "byoc_kubernetes", "fencing_epoch": got.lease.fencing_epoch}
            and ev[0]["resource_id"] == str(got.lease.id)
            and ev[0]["request_id"] == "req-w",
        )
        savepoints = w.session.savepoints
        again = store.acquire_job_lease(
            w.session, w.ctx1, actor, holder_ref="job-w", resource_id=res
        )
        check(
            "W3",
            "the same holder and Job replay: same row, no second row or audit, no write attempted",
            again.replayed is True
            and again.lease.id == got.lease.id
            and len(w.rows()) == 1
            and len(w.audit.events) == 1
            and w.session.savepoints == savepoints,
        )
        check(
            "W4",
            "the holder on another Job -> holder_conflict",
            code(
                lambda: store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="job-w", resource_id=str(uuid.uuid4())
                )
            )
            == "holder_conflict",
        )
        check(
            "W5",
            "another holder on this Job -> holder_conflict (the resource index)",
            code(
                lambda: store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="job-w2", resource_id=res
                )
            )
            == "holder_conflict",
        )
        w.session.rollback()
        other = store.acquire_job_lease(
            w.session, w.ctx2, actor, holder_ref="job-w", resource_id=res
        )
        check(
            "W6",
            "another organization leases the same id in its own scope",
            other.replayed is False and other.lease.organization_id == t2.ORG2,
        )
        local = store.acquire_device_lease(
            w.session, w.ctx1, actor, holder_ref="local-w", min_vram_bytes=1, candidates=t2.ONE
        )
        check(
            "W7",
            "a holder with a local device lease cannot take a job lease -> holder_conflict",
            code(
                lambda: store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="local-w", resource_id=str(uuid.uuid4())
                )
            )
            == "holder_conflict",
        )
        check(
            "W8",
            "each provider's reads see only its own rows",
            code(lambda: store.get_job_lease(w.session, w.ctx1, local.lease.id))
            == "lease_not_found"
            and code(lambda: store.get_device_lease(w.session, w.ctx1, got.lease.id))
            == "lease_not_found"
            and code(
                lambda: store.release_device_lease(
                    w.session,
                    w.ctx1,
                    actor,
                    got.lease.id,
                    holder_ref=got.lease.holder_ref,
                    fencing_epoch=got.lease.fencing_epoch,
                )
            )
            == "lease_not_found"
            and code(
                lambda: store.release_job_lease(
                    w.session,
                    w.ctx1,
                    actor,
                    local.lease.id,
                    holder_ref=local.lease.holder_ref,
                    fencing_epoch=local.lease.fencing_epoch,
                )
            )
            == "lease_not_found"
            and store.get_job_lease(w.session, w.ctx1, got.lease.id).id == got.lease.id
            and code(lambda: store.get_job_lease(w.session, w.ctx2, got.lease.id))
            == "lease_not_found",
        )
        before = len(w.audit.events)
        bound = dict(holder_ref=got.lease.holder_ref, fencing_epoch=got.lease.fencing_epoch)
        released = store.release_job_lease(w.session, w.ctx1, actor, got.lease.id, **bound)
        again_rel = store.release_job_lease(w.session, w.ctx1, actor, got.lease.id, **bound)
        rel_ev = w.audit.events[before:]
        check(
            "W9",
            "release is one-way with one compute_job_lease.release audit; a second release is a replay",
            released.already_released is False
            and again_rel.already_released is True
            and released.lease.state == "released"
            and [e["action"] for e in rel_ev] == ["compute_job_lease.release"]
            and rel_ev[0]["details"]
            == {"provider": "byoc_kubernetes", "fencing_epoch": got.lease.fencing_epoch},
        )
        before = len(w.audit.events)
        store.release_device_lease(
            w.session,
            w.ctx1,
            actor,
            local.lease.id,
            holder_ref=local.lease.holder_ref,
            fencing_epoch=local.lease.fencing_epoch,
        )
        check(
            "W10",
            "a local release audits exactly as FTF-0803-P2 did (provider, device index, epoch)",
            w.audit.events[before]["action"] == "compute_device_lease.release"
            and w.audit.events[before]["details"]
            == {
                "provider": "local_nvidia",
                "device_index": 0,
                "fencing_epoch": local.lease.fencing_epoch,
            },
        )
        for i, (holder, resource) in enumerate(
            (
                ("", res),
                ("h h", res),
                ("h\n", res),
                ("h" * 129, res),
                (5, res),
                (None, res),
                ("ok", ""),
                ("ok", "r r"),
                ("ok", "r" * 129),
                ("ok", 7),
                ("ok", None),
                ("ok", "r\t"),
            )
        ):
            n = len(w.rows())
            check(
                "W11",
                f"a malformed holder or Job id is invalid_request and writes nothing ({i})",
                code(
                    lambda h=holder, r=resource: store.acquire_job_lease(
                        w.session, w.ctx1, actor, holder_ref=h, resource_id=r
                    )
                )
                == "invalid_request"
                and len(w.rows()) == n,
            )
        check(
            "W12",
            "128-character holder and Job ids are accepted",
            store.acquire_job_lease(
                w.session, w.ctx1, actor, holder_ref="h" * 128, resource_id="r" * 128
            ).replayed
            is False,
        )
    with job_world(t2) as w:
        # Races: the competitor commits between the store's read and its insert.
        r1 = str(uuid.uuid4())
        w.session.rivals.append(
            lambda s: (
                s.execute(
                    t2.text(
                        "INSERT INTO compute_device_leases (id, organization_id, provider, holder_ref, resource_id, state, created_by) VALUES (:i, :o, 'byoc_kubernetes', 'job-r', :r, 'active', 'rival')"
                    ),
                    {"i": uuid.uuid4().hex, "o": t2.ORG1.hex, "r": r1},
                ),
                s.commit(),
            )
        )
        raced = store.acquire_job_lease(
            w.session, w.ctx1, actor, holder_ref="job-r", resource_id=r1
        )
        check(
            "W13",
            "the same holder won the race for the same Job -> a replay",
            raced.replayed is True and len(w.rows()) == 1,
        )
        r2 = str(uuid.uuid4())
        w.session.rivals.append(
            lambda s: (
                s.execute(
                    t2.text(
                        "INSERT INTO compute_device_leases (id, organization_id, provider, holder_ref, resource_id, state, created_by) VALUES (:i, :o, 'byoc_kubernetes', 'job-r2', :r, 'active', 'rival')"
                    ),
                    {"i": uuid.uuid4().hex, "o": t2.ORG1.hex, "r": r2},
                ),
                s.commit(),
            )
        )
        check(
            "W14",
            "another holder won the race for the Job -> holder_conflict",
            code(
                lambda: store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="job-r3", resource_id=r2
                )
            )
            == "holder_conflict",
        )
        w.session.rollback()
        r4 = str(uuid.uuid4())
        w.session.rivals.append(
            lambda s: (
                s.execute(
                    t2.text(
                        "INSERT INTO compute_device_leases (id, organization_id, provider, holder_ref, resource_id, state, created_by) VALUES (:i, :o, 'byoc_kubernetes', 'job-r4', :r, 'active', 'rival')"
                    ),
                    {"i": uuid.uuid4().hex, "o": t2.ORG1.hex, "r": str(uuid.uuid4())},
                ),
                s.commit(),
            )
        )
        check(
            "W15",
            "the holder won a race for another Job -> holder_conflict",
            code(
                lambda: store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="job-r4", resource_id=r4
                )
            )
            == "holder_conflict",
        )
        w.session.rollback()
        saved_flush = t2.PgLikeSession.flush

        once = []

        def unrelated(self, objects=None):
            # Only the store's insert fails (the first flush with a pending row); every other
            # flush, such as a read's autoflush, is real.
            if self.new and not once:
                once.append(1)
                raise t2.IntegrityError("INSERT", {}, t2.PgOrig("ck_compute_device_leases_shape"))
            return saved_flush(self, objects)

        t2.PgLikeSession.flush = unrelated
        try:
            try:
                store.acquire_job_lease(
                    w.session, w.ctx1, actor, holder_ref="job-u", resource_id=str(uuid.uuid4())
                )
                propagated = False
            except t2.IntegrityError:
                propagated = True
        finally:
            t2.PgLikeSession.flush = saved_flush
        check("W16", "an unrelated integrity error propagates, never a refusal", propagated)


def section_x() -> None:
    t2 = _load_0803_p2()
    binding, lp2 = t2.binding, t2.lp
    with job_world(t2) as w:

        @contextlib.contextmanager
        def scoped(factory, ctx):
            scoped.seen.append(ctx)
            try:
                yield w.session
                w.session.commit()
            except BaseException:
                w.session.rollback()
                raise

        scoped.seen = []
        saved = binding.tenant_scoped_session_for
        binding.tenant_scoped_session_for = scoped
        try:
            sql = binding.SqlJobLeaseStore(lambda: w.session, t2.ORG1, request_id="req-x")
            res = str(uuid.uuid4())
            row, replayed = sql.acquire("holder-x", res)
            stored = w.rows()[0]
            check(
                "X1",
                "acquire returns a JobLeaseRow mirroring the stored row field for field",
                row
                == bk.JobLeaseRow(
                    str(uuid.UUID(stored["id"])), "holder-x", res, "active", stored["fencing_epoch"]
                )
                and replayed is False
                and scoped.seen[-1].organization_id == t2.ORG1
                and w.audit.events[-1]["request_id"] == "req-x",
            )
            check("X2", "a replay through the binding", sql.acquire("holder-x", res) == (row, True))
            check("X3", "get returns the same row", sql.get(uuid.UUID(row.lease_record_id)) == row)
            xb = dict(holder_ref=row.holder_ref, fencing_epoch=row.fencing_epoch)
            rel, already = sql.release(uuid.UUID(row.lease_record_id), **xb)
            check(
                "X4",
                "release returns the released row",
                rel == dataclasses.replace(row, state="released") and already is False,
            )
            check(
                "X5",
                "a second release is a replay",
                sql.release(uuid.UUID(row.lease_record_id), **xb)[1] is True,
            )
            for tag, fn, code_ in (
                ("X6", lambda: sql.acquire("holder-x", "bad id"), "invalid_request"),
                ("X7", lambda: sql.get(uuid.uuid4()), "lease_not_found"),
                ("X8", lambda: sql.release(uuid.uuid4(), **xb), "lease_not_found"),
            ):
                try:
                    fn()
                    got = None
                except lp2.LeaseStoreRefused as exc:
                    got = exc.code
                check(tag, f"a store refusal becomes LeaseStoreRefused({code_})", got == code_)
            for tag, fn in (
                ("X8b", lambda: sql.get("not-a-uuid")),
                ("X8c", lambda: sql.release("not-a-uuid", **xb)),
            ):
                try:
                    fn()
                    got = None
                except lp2.LeaseStoreRefused as exc:
                    got = exc.code
                check(
                    tag,
                    "a lease record id that is not a UUID -> invalid_request",
                    got == "invalid_request",
                )
            # Requalification of FTF-0803-P2's local mapping (`_row`, now via `_present`): the
            # local binding still mirrors the stored row field for field, before and after release.
            local = binding.SqlLeaseStore(lambda: w.session, t2.ORG1, request_id="req-xl")
            gib = 1024**3
            device = lp2.InventoryDevice(
                3, "NVIDIA TEST-3", "GPU-x-0003", "535", 80 * gib, 79 * gib, (8, 0), True
            )
            lrow, _ = local.acquire("holder-xl", 10 * gib, (device,))
            lstored = next(r for r in w.rows() if r["holder_ref"] == "holder-xl")
            check(
                "X8d",
                "a local lease still maps field for field (0803-P2 requalified)",
                (
                    lrow.lease_id,
                    lrow.holder_ref,
                    lrow.state,
                    lrow.device_index,
                    lrow.device_uuid,
                    lrow.device_name,
                    lrow.device_memory_total_bytes,
                    lrow.min_vram_bytes,
                    lrow.fencing_epoch,
                    lrow.released_at,
                )
                == (
                    str(uuid.UUID(lstored["id"])),
                    "holder-xl",
                    "active",
                    3,
                    "GPU-x-0003",
                    "NVIDIA TEST-3",
                    80 * gib,
                    10 * gib,
                    lstored["fencing_epoch"],
                    None,
                )
                and isinstance(lrow.acquired_at, str)
                and datetime.fromisoformat(lrow.acquired_at).year >= 2026,
            )
            lrel, _ = local.release(
                uuid.UUID(lrow.lease_id),
                holder_ref=lrow.holder_ref,
                fencing_epoch=lrow.fencing_epoch,
            )
            check(
                "X8e",
                "a released local lease maps its release time",
                lrel.state == "released"
                and isinstance(lrel.released_at, str)
                and datetime.fromisoformat(lrel.released_at)
                >= datetime.fromisoformat(lrow.acquired_at),
            )
            try:
                binding.SqlJobLeaseStore.from_environment({}, t2.ORG1, request_id="r")
                refused = False
            except ValueError as exc:
                refused = "SOVRA_DATABASE_URL" in str(exc)
            check("X9", "from_environment refuses a missing database URL", refused)
            built = binding.SqlJobLeaseStore.from_environment(
                {"SOVRA_DATABASE_URL": "sqlite://"}, t2.ORG2, request_id="req-env"
            )
            check(
                "X10",
                "from_environment binds the organization and request id",
                built._context.organization_id == t2.ORG2
                and built._actor.request_id == "req-env"
                and built._actor.actor_id == "training-worker",
            )
            try:
                binding._present(None)
                missing = False
            except TypeError:
                missing = True
            check(
                "X11",
                "a local row missing a device column is refused, never mapped",
                missing and binding._present(0) == 0,
            )
        finally:
            binding.tenant_scoped_session_for = saved


EXPECTED_P3C_UP = (
    "ALTER TABLE compute_device_leases ADD COLUMN resource_id VARCHAR(128);",
    "ALTER TABLE compute_device_leases DROP CONSTRAINT ck_compute_device_leases_provider;",
    "ALTER TABLE compute_device_leases ADD CONSTRAINT ck_compute_device_leases_provider CHECK (provider IN ('local_nvidia', 'byoc_kubernetes'));",
    "ALTER TABLE compute_device_leases ADD CONSTRAINT ck_compute_device_leases_shape CHECK ((provider = 'local_nvidia' AND device_uuid IS NOT NULL AND device_index IS NOT NULL AND device_name IS NOT NULL AND device_memory_total_bytes IS NOT NULL AND min_vram_bytes IS NOT NULL AND resource_id IS NULL) OR (provider = 'byoc_kubernetes' AND device_uuid IS NULL AND device_index IS NULL AND device_name IS NULL AND device_memory_total_bytes IS NULL AND min_vram_bytes IS NULL AND resource_id IS NOT NULL AND length(resource_id) > 0));",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_uuid DROP NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_index DROP NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_name DROP NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_memory_total_bytes DROP NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN min_vram_bytes DROP NOT NULL;",
    "CREATE UNIQUE INDEX uq_compute_device_leases_active_resource ON compute_device_leases (organization_id, provider, resource_id) WHERE state = 'active' AND resource_id IS NOT NULL;",
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN IF OLD.state <> 'active' OR NEW.state <> 'released' OR NEW.id IS DISTINCT FROM OLD.id OR NEW.organization_id IS DISTINCT FROM OLD.organization_id OR NEW.provider IS DISTINCT FROM OLD.provider OR NEW.device_uuid IS DISTINCT FROM OLD.device_uuid OR NEW.device_index IS DISTINCT FROM OLD.device_index OR NEW.device_name IS DISTINCT FROM OLD.device_name OR NEW.device_memory_total_bytes IS DISTINCT FROM OLD.device_memory_total_bytes OR NEW.holder_ref IS DISTINCT FROM OLD.holder_ref OR NEW.min_vram_bytes IS DISTINCT FROM OLD.min_vram_bytes OR NEW.resource_id IS DISTINCT FROM OLD.resource_id OR NEW.fencing_epoch IS DISTINCT FROM OLD.fencing_epoch OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
)
EXPECTED_P3C_DOWN = (
    "CREATE OR REPLACE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN IF OLD.state <> 'active' OR NEW.state <> 'released' OR NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id OR NEW.provider <> OLD.provider OR NEW.device_uuid <> OLD.device_uuid OR NEW.device_index <> OLD.device_index OR NEW.device_name <> OLD.device_name OR NEW.device_memory_total_bytes <> OLD.device_memory_total_bytes OR NEW.holder_ref <> OLD.holder_ref OR NEW.min_vram_bytes <> OLD.min_vram_bytes OR NEW.fencing_epoch <> OLD.fencing_epoch OR NEW.acquired_at <> OLD.acquired_at OR NEW.created_by <> OLD.created_by THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "DROP INDEX uq_compute_device_leases_active_resource;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_uuid SET NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_index SET NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_name SET NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN device_memory_total_bytes SET NOT NULL;",
    "ALTER TABLE compute_device_leases ALTER COLUMN min_vram_bytes SET NOT NULL;",
    "ALTER TABLE compute_device_leases DROP CONSTRAINT ck_compute_device_leases_shape;",
    "ALTER TABLE compute_device_leases DROP CONSTRAINT ck_compute_device_leases_provider;",
    "ALTER TABLE compute_device_leases ADD CONSTRAINT ck_compute_device_leases_provider CHECK (provider = 'local_nvidia');",
    "ALTER TABLE compute_device_leases DROP COLUMN resource_id;",
)
P3C_REVISION = "0051_byoc_job_leases"


def section_y() -> None:
    t2 = _load_0803_p2()
    up = t2.rendered("upgrade", f"0050_dataset_source_ingestions:{P3C_REVISION}")
    down = t2.rendered("downgrade", f"{P3C_REVISION}:0050_dataset_source_ingestions")
    check(
        "Y1",
        f"upgrade renders exactly the reviewed statements ({len(up)})",
        tuple(up[:-1]) == EXPECTED_P3C_UP,
    )
    check(
        "Y2",
        f"downgrade renders exactly the reviewed statements ({len(down)})",
        tuple(down[:-1]) == EXPECTED_P3C_DOWN,
    )
    check(
        "Y3",
        "the chain is 0049 -> the P3c revision",
        f"'{P3C_REVISION}' WHERE alembic_version.version_num = '0050_dataset_source_ingestions'"
        in up[-1],
    )
    flat = " ".join(up)
    check(
        "Y4",
        "row-level security, the tenant policy and every grant are untouched (no policy, grant or RLS statement)",
        not re.search(r"\b(POLICY|GRANT|REVOKE|ROW LEVEL SECURITY)\b", flat),
    )
    check(
        "Y5",
        "the downgrade restores FTF-0803-P2's one-way trigger text exactly",
        EXPECTED_P3C_DOWN[0].replace("CREATE OR REPLACE FUNCTION", "CREATE FUNCTION")
        in t2.EXPECTED_UP,
    )
    text = (ROOT / "apps" / "api" / "alembic" / "versions" / f"{P3C_REVISION}.py").read_text()
    check("Y6", "no DATA-EXPOSURE-REVIEWED escape marker", "DATA-EXPOSURE-REVIEWED" not in text)


def section_z() -> None:
    import packages.litellm_client.secret_manager_integration as smi

    calls = []
    saved = smi.resolve_secret_ref
    try:
        smi.resolve_secret_ref = lambda ref, *, config, now=None: calls.append(ref) or "k" * 32
        check(
            "Z1",
            "an empty reference never reaches the secret manager",
            worker._resolve_identity_key(
                {
                    "SOVRA_JOB_IDENTITY_KEY_REF": "",
                    "SOVRA_OPENBAO_ADDR": "https://bao.example",
                    "SOVRA_OPENBAO_TOKEN": "t",
                }
            )
            is None
            and calls == [],
        )
        env = {
            "SOVRA_JOB_IDENTITY_KEY_REF": "openbao://secret/sovra/job-identity/key",
            "SOVRA_OPENBAO_ADDR": "https://bao.example",
            "SOVRA_OPENBAO_TOKEN": "t",
        }
        got, said = silent_resolve(env)
        check(
            "Z2",
            "a 32-byte key is accepted (the bound is inclusive), never printed or logged",
            got == b"k" * 32
            and "k" * 32 not in said
            and calls == [env["SOVRA_JOB_IDENTITY_KEY_REF"]],
        )
        smi.resolve_secret_ref = lambda ref, *, config, now=None: "k" * 31
        check("Z3", "a 31-byte key is refused", worker._resolve_identity_key(env) is None)
        seen = {}

        def plain(ref, *, config, now=None):
            seen["config"] = config
            return "k" * 40

        smi.resolve_secret_ref = plain
        worker._resolve_identity_key({**env, "SOVRA_OPENBAO_ADDR": "http://bao.example"})
        check("Z4", "a plain-HTTP secret manager is refused (TLS required)", "config" not in seen)
    finally:
        smi.resolve_secret_ref = saved
    import workers.training.device_lease_binding as binding

    built = worker._sql_job_lease_store({"SOVRA_DATABASE_URL": "sqlite://"}, uuid.UUID(ORG))
    check(
        "Z5",
        "with a database the worker builds SqlJobLeaseStore for its organization with a fresh request id",
        isinstance(built, binding.SqlJobLeaseStore)
        and built._context.organization_id == uuid.UUID(ORG)
        and built._actor.request_id.startswith("byoc-job-lease-")
        and len(built._actor.request_id) == len("byoc-job-lease-") + 36,
    )
    # Provider paths around the lease (mutation pins).
    kw = FakeK8s()
    wl = submitted(kw)
    kk = FakeK8s()
    kk.jobs[wl.job_name] = copy.deepcopy(kw.jobs[wl.job_name])
    kk.uid = 50
    st = JobLeases()
    st.acquire(request().holder_ref, str(uuid.uuid4()))
    check(
        "Z6",
        "a replay whose lease the store refuses -> holder_conflict, never a lease",
        is_refused(
            provider(kk, leases=st).provision_now(request()), "holder_conflict", "provision"
        ),
    )
    kk = FakeK8s()
    kk.race = copy.deepcopy(kw.jobs[wl.job_name])
    z7 = JobLeases(release_fails=RuntimeError("db down"))
    r = provider(kk, leases=z7).provision_now(request())
    check(
        "Z7",
        "a create race whose own lease cannot be released -> BLOCKED, no second lease attempt",
        is_blocked(r, "lease_store_unavailable", "provision")
        and [c[0] for c in z7.calls].count("acquire") == 1,
    )
    kk = FakeK8s()
    kk.race = copy.deepcopy(kw.jobs[wl.job_name])
    st = JobLeases()
    r = provider(kk, leases=st).provision_now(request())
    check(
        "Z8",
        "a create race won by a Job outside any lease: ours is released, the replay leases that Job",
        isinstance(r, bk.KubernetesJobLease)
        and r.replayed is True
        and r.lease_id == wl.lease_id
        and [x.resource_id for x in st.active()] == [wl.lease_id],
    )


def silent_resolve(env):
    """Resolve the identity key while capturing stdout, stderr and every log record; returns the
    key and everything said."""
    import logging

    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    handler, root = Grab(level=logging.DEBUG), logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            got = worker._resolve_identity_key(env)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    return got, out.getvalue() + err.getvalue() + "\n".join(records)


def section_p4() -> None:
    """FTF-0804-P4 (provider half; the full proof is tests/tasks/test_ftf_0804_p4.py): the CLI's
    storage declaration reaches admission bound to this organisation and project, validate's
    control check sees it too, and no flag means no storage."""
    store = {
        "--storage-endpoint": "10.0.0.5:8080",
        "--storage-identity": "secret_reference",
        "--storage-secret": "tenant-store",
    }
    bucket, prefix = bk.storage_location(ORG, PROJ)
    expected = psp.ObjectStorage(
        endpoint=psp.Endpoint("10.0.0.5", 8080),
        bucket=bucket,
        prefix=prefix,
        mode="secret_reference",
        secret_name="tenant-store",
    )
    saved_admit = bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"]
    for tag, extra, want in (("P4-1", store, expected), ("P4-2", {}, None)):
        admit = Admit()
        bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = admit
        try:
            rc, out, _ = run_cli(submit_argv(**extra), FakeK8s())
        finally:
            bk.BYOCKubernetesProvider.__init__.__kwdefaults__["admit"] = saved_admit
        seen = admit.calls[0][0].storage if admit.calls else "no call"
        check(
            tag,
            f"CLI submit hands admission {'the bound storage' if want else 'no storage'}",
            rc == 0 and seen == want,
        )
    controls = Controls()
    flags = [a for key, value in store.items() for a in (key, value)]
    rc, out, _ = run_cli(
        ["byoc-kubernetes", "validate", *scope(), *policy_args(), *flags], FakeK8s(), controls
    )
    seen = controls.calls[0][0].storage if controls.calls else "no call"
    check(
        "P4-3", "CLI validate's control check sees the bound storage", rc == 0 and seen == expected
    )
    rc, out, err = run_cli(submit_argv(**{"--storage-endpoint": "10.0.0.5:8080"}), FakeK8s())
    check("P4-4", "a partial storage declaration is a usage error", rc == 2 and out == {})


def main() -> None:
    # FTF-TESTXMOD-F1: sections W, X and Y drive test_ftf_0803_p2 helpers, whose checks record
    # into that module's collector; the guard fails this run on any of them.
    guard = collectors_guard.start(__file__)
    os.environ.pop("KUBECONFIG", None)
    for section in (
        section_a,
        section_b,
        section_c,
        section_d,
        section_e,
        section_f,
        section_g,
        section_h,
        section_i,
        section_j,
        section_k,
        section_l,
        section_p,
        section_q,
        section_r,
        section_s,
        section_t,
        section_u,
        section_v,
        section_w,
        section_x,
        section_y,
        section_z,
        section_p4,
    ):
        section()
    foreign = guard.foreign_failures()
    print(f"\n{_count - len(_failures)}/{_count} checks passed")
    if _failures or foreign:
        for f in _failures + foreign:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == "__main__":
    main()
