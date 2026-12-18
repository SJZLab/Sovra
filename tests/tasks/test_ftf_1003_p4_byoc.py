#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr,arg-type,assignment,no-untyped-def,no-untyped-call,name-defined,valid-type,func-returns-value,has-type"
# ruff: noqa: E501
"""FTF-1003-P4 -- the BYOC serving controller against FTF-0804's scripted kubectl.

The record is the REAL store module on SQLite (FTF-1003-P2's harness); the provider is the REAL
FTF-0804 provider subclass (`ServingKubernetesProvider`) with FTF-0804's own admission, lease and
controls doubles; kubectl is FTF-0804's `FakeK8s`, extended here with server dry runs and the
Service / NetworkPolicy objects. The same flows run against a real kind + Calico cluster in
tests/integration/test_ftf_1003_p4_byoc_serving.py.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2 = _load("ftf1003p2_for_p4byoc", "tests/tasks/test_ftf_1003_p2.py")
t804 = _load("ftf0804_for_1003p4", "tests/tasks/test_ftf_0804.py")

from packages.component_contracts.job_identity import verify_worker_job_identity  # noqa: E402
from workers.deploy import byoc_serving as bs  # noqa: E402
from workers.deploy import byoc_serving_manifests as bm  # noqa: E402
from workers.deploy import serving_pod as sp  # noqa: E402
from workers.training import byoc_kubernetes_provider as bk  # noqa: E402
from workers.training import provisioning_security_policies as psp  # noqa: E402

CID = "FTF-1003-P4-BYOC"
FAILURES: list[str] = []
ORG, PROJECT, VERSION = str(p2.ORG), str(p2.PROJECT), str(p2.VERSION)
NS = t804.NS
IMAGE = "registry.local/sovra/serving@sha256:" + "c" * 64
R = t804.R


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)
        if mutant_exit.mutant_run():
            # the mutation gate's marker (set only for a mutant run, never a baseline): the
            # first failed check already kills the mutant; stop here, ending every process this
            # proof started so none keeps the gate's output pipe open
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


class ServingK8s(t804.FakeK8s):
    """FakeK8s plus what serving adds: server dry runs (with an optional admission mutation per
    kind), Services and NetworkPolicies (create, get, list by label, delete by label)."""

    def __init__(self) -> None:
        super().__init__()
        assert self.namespace is not None
        self.namespace["metadata"]["labels"].update(
            {bk.ORGANIZATION_LABEL: ORG, bk.PROJECT_LABEL: PROJECT}
        )
        self.objects: dict[tuple[str, str], dict] = {}
        self.dry_mutate: dict[str, Any] = {}
        self.create_mutate_kind: dict[str, Any] = {}
        self.dry_runs: list[str] = []
        # kinds whose server dry run answers non-zero: "refused" with nothing on stdout, or
        # "json" with the object printed all the same (the exit status alone must refuse it)
        self.dry_fail_kind: dict[str, str] = {}
        # kinds whose (non-dry-run) create the API server refuses
        self.create_fail_kind: set[str] = set()
        # kinds whose objects a (finalizer-held) delete leaves in place while answering success
        self.survive_delete: set[str] = set()
        # the answer of the Service / policy delete when the API server refuses it
        self.delete_result: Any = None

    def __call__(self, args, *, stdin=None, timeout=60.0):
        args = list(args)
        if "create" in args and stdin is not None:
            manifest = json.loads(stdin)
            kind = manifest.get("kind")
            if not manifest.get("apiVersion"):
                # like the API server's client-side validation: no group/version, no object
                self.calls.append((tuple(args), stdin, timeout))
                return R(1, "", 'error: error validating "STDIN": apiVersion not set')
            if "--dry-run=server" in args:
                self.calls.append((tuple(args), stdin, timeout))
                self.dry_runs.append(kind)
                admitted = copy.deepcopy(manifest)
                if kind == "Service":
                    admitted["spec"].update(
                        {
                            "clusterIP": "10.96.0.40",
                            "clusterIPs": ["10.96.0.40"],
                            "sessionAffinity": "None",
                        }
                    )
                if kind in self.dry_mutate:
                    self.dry_mutate[kind](admitted)
                if kind in self.dry_fail_kind:
                    printed = json.dumps(admitted) if self.dry_fail_kind[kind] == "json" else ""
                    return R(1, printed, "Error from server (Forbidden): dry run refused")
                return R(0, json.dumps(admitted), "")
            if kind in ("Service", "NetworkPolicy"):
                self.calls.append((tuple(args), stdin, timeout))
                if kind in self.create_fail_kind:
                    return R(1, "", f"Error from server (Forbidden): {kind} create refused")
                stored = copy.deepcopy(manifest)
                if kind in self.create_mutate_kind:
                    self.create_mutate_kind[kind](stored)
                self.objects[(kind.lower(), manifest["metadata"]["name"])] = stored
                return R(0, json.dumps(stored), "")
        if "get" in args:
            what = args[args.index("get") + 1]
            if what in ("service", "networkpolicy"):
                self.calls.append((tuple(args), stdin, timeout))
                name = args[args.index(what) + 1]
                obj = self.objects.get((what, name))
                if obj is None:
                    return R(1, "", f'Error from server (NotFound): {what} "{name}" not found')
                return R(0, json.dumps(obj), "")
            if what in ("services", "networkpolicies"):
                self.calls.append((tuple(args), stdin, timeout))
                if what in self.fail:
                    return self.fail[what]
                kind = {"services": "service", "networkpolicies": "networkpolicy"}[what]
                selector = args[args.index("-l") + 1]
                items = [o for (k, _n), o in self.objects.items() if k == kind]
                return self._items(items, selector)
        if "delete" in args and "service,networkpolicy" in args:
            self.calls.append((tuple(args), stdin, timeout))
            if self.delete_result is not None:
                return self.delete_result
            selector = args[args.index("-l") + 1]
            gone = [
                key
                for key, o in self.objects.items()
                if t804._selector_match(selector, o["metadata"].get("labels", {}))
                and key[0] not in self.survive_delete
            ]
            for key in gone:
                del self.objects[key]
            return R(0, "deleted", "")
        return super().__call__(args, stdin=stdin, timeout=timeout)

    def job(self) -> dict:
        (job,) = self.jobs.values()
        return job

    def set_job(self, *, pod_ready: bool | None = None, **status: Any) -> None:
        """The Job's status and, like the Job controller + kubelet, its pod: owned by the Job,
        carrying the template's labels, Ready while the Job counts it ready (unless overridden)."""
        for name, job in self.jobs.items():
            job["status"] = {"conditions": [], **status}
            ready = status.get("ready", 0) >= 1 if pod_ready is None else pod_ready
            self.pods = [p for p in self.pods if p["metadata"]["name"] != f"{name}-pod"]
            self.pods.append(
                {
                    "metadata": {
                        "name": f"{name}-pod",
                        "creationTimestamp": "2026-12-01T12:00:01Z",
                        "labels": dict(job["spec"]["template"]["metadata"]["labels"]),
                        "ownerReferences": [
                            {"kind": "Job", "uid": job["metadata"]["uid"], "controller": True}
                        ],
                    },
                    "status": {
                        "phase": "Running",
                        "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                    },
                }
            )


DECLARATION = bm.ServingPodDeclaration(
    weights_claim="sovra-weights",
    weights_mount="/weights",
    api_key_secret="serving-key",
    api_key_secret_key="api-key",
    front_port=8100,
    client=bm.ClientSelector({"kubernetes.io/metadata.name": "agents"}, {"app": "support-agent"}),
)
SETTINGS = bs.ByocServingSettings(
    image=IMAGE,
    engine_port=8000,
    serving=DECLARATION,
    cpu_millicores=1000,
    memory_mib=1024,
    ephemeral_storage_mib=512,
    gpu_count=0,
    max_serving_seconds=3600,
    # FTF-1006-P2b-A2-F1 (Law 15: 30 s before): the pod's deadline is set ahead of this close by
    # 30 buffer + 55 probe round + 30 stop grace + 1 poll = 116 s, leaving more than its 30 s floor
    startup_timeout_s=200.0,
    poll_interval_s=1.0,
)


WALL_AT_START = 1_800_000_000.0  # FTF-1006-P2b-A2-F1: the controller's UTC clock at virtual 0 s
SLEEPS_TO_TIMEOUT = 201  # polls at 0..200 s wait on; the poll at 201 s ends the start
SLEEP_BOUND = 500  # far above any wait here (startup_timeout_s 200 at poll_interval_s 1)


class World:
    def __init__(
        self,
        factory: Any,
        k: ServingK8s | None = None,
        settings: bs.ByocServingSettings = SETTINGS,
        admit: Any = None,
        admission: Any = None,
    ) -> None:
        self.k = k or ServingK8s()
        self.leases = t804.leases_of(self.k)
        self.admit = admit or t804.Admit()
        self.provider = bs.ServingKubernetesProvider(
            serving=settings.serving,
            kubectl=self.k,
            organization_id=ORG,
            project_id=PROJECT,
            namespace=NS,
            admission=admission or t804.policy(),
            clock=t804.Clock(),
            admit=self.admit,
            controls=t804.Controls(),
            job_leases=self.leases,
            identity_key=t804.IDENTITY_KEY,
        )
        self.store = p2.MemoryStore(factory)
        self.now = [0.0]
        self.on_sleep: list[Any] = []
        self.events: list[dict] = []
        self.sleeps = 0

        def sleep(seconds: float) -> None:
            # the controller's waits run on this virtual clock, and are bounded: a wait that
            # never ends (e.g. a startup timeout that never fires) fails here at once
            self.sleeps += 1
            if self.sleeps > SLEEP_BOUND:
                check(f"the controller's wait ends within {SLEEP_BOUND} polls", False)
                raise RuntimeError("unbounded controller wait")
            self.now[0] += seconds
            if self.on_sleep:
                self.on_sleep.pop(0)()

        self.controller = bs.ByocServingController(
            organization_id=p2.ORG,
            settings=settings,
            store=self.store,
            provider=self.provider,
            namespace=NS,
            pod_entry=bs.POD_ENTRY,
            clock=lambda: self.now[0],
            sleep=sleep,
            emit=self.events.append,
            wall_clock=lambda: WALL_AT_START + self.now[0],
        )

    def start(self, key: str = "support-prod", serving: dict | None = None) -> Any:
        return self.controller.start(
            project_id=p2.PROJECT,
            model_version_id=p2.VERSION,
            deployment_key=key,
            serving=serving if serving is not None else dict(p2.SERVING),
        )

    def ready_on_first_poll(self) -> None:
        self.on_sleep.append(lambda: self.k.set_job(active=1, ready=1))

    def active_leases(self) -> list:
        return self.leases.active()


def starting_stays_starting(factory: Any) -> None:
    """While the Job runs and its pod is not Ready yet, a starting record stays starting (it
    never reads as unknown before it was ever ready)."""
    w = World(factory)
    seen: list[str] = []

    def first_poll() -> None:
        ids = [e["deployment"]["id"] for e in w.events if e.get("event") == "starting"]
        row = w.store.get(p2.PROJECT, uuid.UUID(ids[0])) if ids else None
        seen.append(row.state if row is not None else "none")
        w.k.set_job(active=1, ready=1)

    w.k.set_job(active=1, ready=0)
    w.on_sleep.append(first_poll)
    w.start(key="starts-slowly")
    check(
        f"status: a running Job whose pod is not Ready keeps a starting record starting ({seen})",
        seen[:1] == ["starting"],
    )


def happy(factory: Any) -> None:
    w = World(factory)
    w.ready_on_first_poll()
    result = w.start()
    check(
        f"start: STARTED once the Job reports a Ready pod ({result})",
        result.status == "STARTED" and result.deployment.state == "ready",
    )
    row = result.deployment
    job = w.k.job()
    lease_id = job["metadata"]["labels"][bk.LEASE_LABEL]
    name = w.provider.service_name(lease_id)
    check(
        "record: byoc_kubernetes, the ClusterIP address, the lease",
        row.serving_provider == "byoc_kubernetes"
        and row.endpoint == f"{name}.{NS}.svc:8100"
        and row.health_endpoint == f"{name}.{NS}.svc:8100/health"
        and row.provider_ref == lease_id,
    )
    spec = job["spec"]
    pod = spec["template"]["spec"]
    container = pod["containers"][0]
    check(
        "job: restartPolicy Never, backoffLimit 0, the declared maximum serving duration",
        pod["restartPolicy"] == "Never"
        and spec["backoffLimit"] == 0
        and spec["activeDeadlineSeconds"] == 3600,
    )
    check(
        "job pod: the front port (no hostPort), the key by secretKeyRef, the declared claim read-only",
        container["ports"] == [{"name": "serving", "containerPort": 8100, "protocol": "TCP"}]
        and container["env"]
        == [
            {
                "name": bm.API_KEY_ENV,
                "valueFrom": {"secretKeyRef": {"name": "serving-key", "key": "api-key"}},
            }
        ]
        and {"name": "weights", "mountPath": "/weights", "readOnly": True}
        in container["volumeMounts"]
        and {
            "name": "weights",
            "persistentVolumeClaim": {"claimName": "sovra-weights", "readOnly": True},
        }
        in pod["volumes"]
        and bm.pod_exposure(spec["template"], DECLARATION) == [],
    )
    check(
        "job pod: readiness is the kubelet's probe of the pod's own /health/ready",
        container["readinessProbe"]["httpGet"] == {"path": "/health/ready", "port": 8100},
    )
    command = container["command"]
    check(
        "job pod: the production serving pod entry",
        command[:5] == ["python", "-m", "workers.deploy", "serving", "pod"],
    )
    plan = sp.parse_plan("".join(command[6::2]))
    check(
        "job pod: the plan names this record, the recorded identity and the claim",
        plan.deployment_id == row.id
        and plan.serving_config_sha256 == row.serving_config_sha256
        and plan.artifact.approved_root == Path("/weights")
        and plan.declaration.api_key_secret_ref == "kubernetes-secret://serving-key/api-key"
        and command[5::2] == ["--plan-part"] * (len(command) // 2 - 2)
        and all(len(a) <= 1024 for a in command),
    )
    check(
        "job pod: the plan carries the pod's absolute deadline: the controller's UTC clock when it "
        f"planned plus its timeout less the margin ({plan.startup_deadline_utc})",
        SETTINGS.pod_deadline_margin_s == 30.0 + 55.0 + 30.0 + 1.0
        and plan.startup_deadline_utc == WALL_AT_START + 200.0 - 116.0,
    )
    check("job pod: the key value is nowhere in the Job", "sk-" not in json.dumps(job))
    service = w.k.objects[("service", name)]
    check(
        "service: ClusterIP on the front port, selecting this lease's pods",
        service["spec"]
        == {
            "type": "ClusterIP",
            "selector": {bk.LEASE_LABEL: lease_id},
            "ports": [{"name": "serving", "port": 8100, "targetPort": 8100, "protocol": "TCP"}],
        },
    )
    isolation = w.k.objects[("networkpolicy", f"{name}-isolation")]
    ingress = w.k.objects[("networkpolicy", f"{name}-ingress")]
    check(
        "policies: isolation denies everything; ingress admits only the declared client on 8100",
        isolation["spec"]["ingress"] == []
        and isolation["spec"]["egress"] == []
        and ingress["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8100}]
        and bm.ingress_exposure(ingress, DECLARATION) == [],
    )
    check(
        "every serving object carries the tenant and lease labels",
        all(
            o["metadata"]["labels"].get(bk.LEASE_LABEL) == lease_id
            and o["metadata"]["labels"].get(bk.ORGANIZATION_LABEL) == ORG
            for o in w.k.objects.values()
        ),
    )
    check(
        "the serving pod was dry-run on the server before anything was created",
        w.k.dry_runs[0] == "Pod",
    )

    # readiness follows the pod's own probe; unknown stays unknown
    w.k.set_job(active=1, ready=0)
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: a Ready pod lost -> unknown ({status})",
        status.observed_state == "unknown" and status.deployment.state == "unknown",
    )
    w.k.set_job(active=1, ready=1)
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        "status: ready again",
        status.observed_state == "ready" and status.deployment.state == "ready",
    )
    # an unchanged reading writes nothing: no transition, no event
    before = len(w.events)
    again = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: ready read again -> no transition, no event ({w.events[before:]})",
        again.observed_state == "ready" and w.events[before:] == [],
    )
    for label, change in (
        (
            "the Job counts ready but its pod's Ready condition is False",
            lambda pod: pod["status"]["conditions"][0].__setitem__("status", "False"),
        ),
        (
            "the Ready pod is owned by another Job",
            lambda pod: pod["metadata"]["ownerReferences"][0].__setitem__("uid", "job-uid-999"),
        ),
        (
            "the Ready pod is not the controller's",
            lambda pod: pod["metadata"]["ownerReferences"][0].__setitem__("controller", False),
        ),
        (
            "the Ready pod lacks the lease label",
            lambda pod: pod["metadata"]["labels"].pop(bk.LEASE_LABEL),
        ),
        ("no pod at all", None),
    ):
        w.k.set_job(active=1, ready=1)
        if change is None:
            w.k.pods.clear()
        else:
            change(w.k.pods[-1])
        status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"status: {label} -> never ready ({status.observed_state})",
            status.observed_state == "unknown",
        )
    w.k.set_job(active=1, ready=1)
    check(
        "status: the verified Job's own Ready pod -> ready",
        w.controller.status(p2.PROJECT, uuid.UUID(row.id)).observed_state == "ready",
    )
    w.k.set_job(active=1, ready=1, conditions=[{"type": "Complete", "status": "Unknown"}])
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: an unknown Job condition is unknown, never ready ({status})",
        status.observed_state == "unknown" and status.deployment.state == "ready",
    )
    w.k.set_job(active=1, ready=1)
    w.k.fail["pods"] = t804.R(1, "", "Error from server (Forbidden): pods is forbidden")
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: a pod list the cluster refuses is unknown, never ready ({status.observed_state})",
        status.observed_state == "unknown",
    )
    del w.k.fail["pods"]

    # scoping
    other = w.controller.status(uuid.uuid4(), uuid.UUID(row.id))
    check("status: another project = deployment_not_found", other.code == "deployment_not_found")
    stopped_other = w.controller.stop(uuid.uuid4(), uuid.UUID(row.id))
    check(
        "stop: another project = deployment_not_found, nothing deleted",
        stopped_other.code == "deployment_not_found" and len(w.k.objects) == 3 and w.k.jobs,
    )

    # a second start with the same key never touches the live one
    again = w.start()
    check(
        f"start: the same key while live -> REFUSED deployment_key_in_use ({again})",
        again.status == "REFUSED" and again.code == "deployment_key_in_use",
    )
    check(
        "start: the live Job, Service, policies and lease are untouched",
        len(w.k.jobs) == 1 and len(w.k.objects) == 3 and len(w.active_leases()) == 1,
    )

    # a replayed submission (the provider found this holder's Job) is refused and never terminated
    import dataclasses

    replayed = dataclasses.replace(
        bk.KubernetesJobLease(
            "byoc_kubernetes",
            "SUBMITTED",
            lease_id,
            "serving:x",
            ORG,
            PROJECT,
            NS,
            job["metadata"]["name"],
            "u",
            IMAGE,
            0,
            "f" * 64,
            "d" * 64,
            "t",
            False,
        ),
        replayed=True,
    )
    real_provision, real_terminate, terminated = (
        w.provider.provision_now,
        w.provider.terminate_now,
        [],
    )
    w.provider.provision_now = lambda request: replayed
    w.provider.terminate_now = lambda lease: terminated.append(lease) or real_terminate(lease)
    again = w.start(key="replayed-key")
    w.provider.provision_now, w.provider.terminate_now = real_provision, real_terminate
    check(
        f"start: a replayed Job -> REFUSED deployment_key_in_use, nothing terminated ({again})",
        again.status == "REFUSED"
        and again.code == "deployment_key_in_use"
        and terminated == []
        and len(w.k.jobs) == 1,
    )

    stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"stop: TERMINATED ({stopped})",
        stopped.status == "TERMINATED"
        and stopped.deployment.state == "terminated"
        and stopped.code is None,
    )
    check(
        "stop: Job, pods, Service and policies verified gone; lease released",
        not w.k.jobs and not w.k.objects and not w.active_leases(),
    )
    again = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    check("stop: a closed record answers from the record", again.status == "TERMINATED")


def lifetimes(factory: Any) -> None:
    for label, status, code in (
        (
            "the declared maximum serving duration elapsed",
            {
                "failed": 1,
                "conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}],
            },
            "serving_duration_elapsed",
        ),
        (
            "the engine failed the pod",
            {
                "failed": 1,
                "conditions": [
                    {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
                ],
            },
            "engine_exited",
        ),
        (
            "the pod completed (a serving pod never should)",
            {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]},
            "engine_exited",
        ),
    ):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"life-{code[:6]}-{len(label)}").deployment
        w.k.set_job(**status)
        observed = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"{label}: never ready on a dead pod; failed {code}, then terminated ({observed} {final})",
            observed.observed_state == "terminated"
            and observed.observation == code
            and final.state == "terminated"
            and final.failure_code == code,
        )
        check(
            f"{label}: Job, Service and policies gone, lease released",
            not w.k.jobs and not w.k.objects and not w.active_leases(),
        )

    for label, log, code in (
        (
            "the pod refused its engine identity",
            'starting\n{"code": "vllm_engine_not_installed", "outcome": "vllm_engine_not_installed", "status": "BLOCKED"}\n',
            "vllm_engine_not_installed",
        ),
        (
            "the mounted files do not reproduce the plan",
            '{"code": "serving_config_mismatch", "outcome": "serving_config_mismatch", "status": "REFUSED"}',
            "serving_config_mismatch",
        ),
        (
            "the pod's real order: its answer, then its log event",
            '{"code": "artifact_digest_mismatch", "outcome": "artifact_digest_mismatch", '
            '"status": "REFUSED", "deployment_id": "d"}\n'
            '{"event": "log", "job_id": "d", "level": "error", '
            '"message_code": "artifact_digest_mismatch"}\n',
            "artifact_digest_mismatch",
        ),
        (
            "an older answer, then the final one",
            '{"outcome": "serving_config_mismatch"}\nnoise\n'
            '{"outcome": "vllm_engine_not_installed"}\n{"event": "log"}\n',
            "vllm_engine_not_installed",
        ),
        ("a last line that is not JSON", "Traceback: boom", "engine_exited"),
        ("a code of the wrong shape", '{"outcome": "Not A Code!"}', "engine_exited"),
        ("no log at all", "", "engine_exited"),
    ):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"pod-{abs(hash(label)) % 100000}").deployment
        lease_id = row.provider_ref
        w.k.pods.append(
            {
                "metadata": {
                    "name": f"pod-{lease_id[:8]}",
                    "creationTimestamp": "2026-12-01T12:00:05Z",
                    "labels": {
                        bk.ORGANIZATION_LABEL: ORG,
                        bk.PROJECT_LABEL: PROJECT,
                        bk.LEASE_LABEL: lease_id,
                    },
                },
                "status": {"phase": "Failed"},
            }
        )
        w.k.logs[f"pod-{lease_id[:8]}"] = log
        w.k.set_job(
            failed=1,
            conditions=[{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}],
        )
        w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"{label}: the record keeps the pod's own code {code} ({final.failure_code})",
            final.state == "terminated" and final.failure_code == code,
        )

    def job_owner(world: Any) -> dict[str, Any]:
        (job,) = world.k.jobs.values()
        return {"kind": "Job", "uid": job["metadata"]["uid"], "controller": True}

    # The pod's final answer as its container's termination message (Control plane route (a)):
    # read first, accepted only as a KNOWN code; then the log head; then engine_exited.
    answer = json.dumps(
        {
            "status": "FAILED",
            "deployment_id": "d",
            "code": "authentication_not_enforced",
            "outcome": "authentication_not_enforced",
        },
        sort_keys=True,
    )
    event = '{"event": "log", "job_id": "d", "level": "warning", "message_code": "front_saturated"}'
    long_log = (event + "\n") * (70 * 1024 // (len(event) + 1)) + answer + "\n"
    for label, log, message, where, own, code in (
        (
            "the answer behind a 70 KiB log",
            long_log,
            answer,
            "state",
            True,
            "authentication_not_enforced",
        ),
        (
            "the same log with no message: the head loses it",
            long_log,
            None,
            "state",
            True,
            "engine_exited",
        ),
        (
            "a restarted container: the message in lastState",
            "",
            answer,
            "lastState",
            True,
            "authentication_not_enforced",
        ),
        (
            "a malformed message falls back to the log",
            '{"outcome": "serving_config_mismatch"}',
            "{not json",
            "state",
            True,
            "serving_config_mismatch",
        ),
        (
            "an unknown code in the message falls back to the log's code",
            '{"outcome": "serving_config_mismatch"}',
            '{"outcome": "all_good"}',
            "state",
            True,
            "serving_config_mismatch",
        ),
        (
            "a known code padded and in another case is not that code: the log's code",
            '{"outcome": "serving_config_mismatch"}',
            '{"outcome": " Authentication_Not_Enforced "}',
            "state",
            True,
            "serving_config_mismatch",
        ),
        (
            "a message that is JSON but not an object falls back to the log",
            '{"outcome": "serving_config_mismatch"}',
            "[1]",
            "state",
            True,
            "serving_config_mismatch",
        ),
        (
            "a message nested 4000 deep falls back to the log",
            '{"outcome": "serving_config_mismatch"}',
            "[" * 4000,
            "state",
            True,
            "serving_config_mismatch",
        ),
        (
            "an unknown code is never accepted",
            "",
            '{"outcome": "all_good"}',
            "state",
            True,
            "engine_exited",
        ),
        (
            "a pod cannot write itself a success",
            "",
            '{"status": "TERMINATED", "outcome": "terminated"}',
            "state",
            True,
            "engine_exited",
        ),
        (
            "a message past 4096 bytes is cut, then not accepted",
            "",
            json.dumps({"outcome": "authentication_not_enforced", "pad": "x" * 5000}),
            "state",
            True,
            "engine_exited",
        ),
        ("another lease's pod is never read", "", answer, "state", False, "engine_exited"),
        (
            "a log line with an unknown code is never accepted",
            '{"outcome": "all_good"}',
            None,
            "state",
            True,
            "engine_exited",
        ),
    ):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"tm-{abs(hash(label)) % 100000}").deployment
        lease_id = row.provider_ref
        pod_status: dict[str, Any] = {"phase": "Failed"}
        if message is not None:
            pod_status["containerStatuses"] = [
                {"name": "job", where: {"terminated": {"exitCode": 4, "message": message}}}
            ]
        w.k.pods.append(
            {
                "metadata": {
                    "name": f"pod-{lease_id[:8]}",
                    "creationTimestamp": "2026-12-01T12:00:05Z",
                    "ownerReferences": [job_owner(w)],
                    "labels": {
                        bk.ORGANIZATION_LABEL: ORG,
                        bk.PROJECT_LABEL: PROJECT,
                        bk.LEASE_LABEL: lease_id if own else "lease-of-someone-else",
                    },
                },
                "status": pod_status,
            }
        )
        w.k.logs[f"pod-{lease_id[:8]}"] = log
        w.k.set_job(
            failed=1,
            conditions=[{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}],
        )
        w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"termination message: {label} -> {code} ({final.failure_code})",
            final.state == "terminated" and final.failure_code == code,
        )

    # The provider's read itself: newest owned pod first, malformed entries skipped, an empty
    # message is no message, the cut is exactly 4096 bytes, an unreadable cluster is None.
    w = World(factory)
    w.ready_on_first_poll()
    lease_id = w.start(key="tm-read").deployment.provider_ref

    def pod(
        name: str,
        created: str,
        statuses: list[Any],
        lease: str = lease_id,
        owner: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "metadata": {
                "name": name,
                "creationTimestamp": created,
                "ownerReferences": [owner or job_owner(w)],
                "labels": {
                    bk.ORGANIZATION_LABEL: ORG,
                    bk.PROJECT_LABEL: PROJECT,
                    bk.LEASE_LABEL: lease,
                },
            },
            "status": {"phase": "Failed", "containerStatuses": statuses},
        }

    def ended(message: str, where: str = "state") -> dict[str, Any]:
        return {"name": "job", where: {"terminated": {"message": message}}}

    w.k.pods[:] = [
        pod("newer", "2026-12-01T12:00:09Z", ["junk", ended(""), ended("new", "lastState")]),
        pod("older", "2026-12-01T12:00:01Z", [ended("old")]),
        pod("foreign", "2026-12-01T12:00:30Z", [ended("theirs")], lease="lease-of-someone-else"),
    ]
    check(
        "termination message: the newest owned pod, past junk and empty entries",
        w.provider.termination_message(lease_id) == "new",
    )
    w.k.ignore_selector = True  # a cluster that answers past the label selector
    check(
        "termination message: another lease's newer pod is never read, even unselected",
        w.provider.termination_message(lease_id) == "new",
    )
    w.k.ignore_selector = False
    planted = {**job_owner(w), "uid": "uid-of-another-job"}
    w.k.pods.append(pod("planted", "2026-12-01T12:00:40Z", [ended("planted")], owner=planted))
    check(
        "termination message: a pod labelled alike that the lease's Job does not control is never read",
        w.provider.termination_message(lease_id) == "new",
    )
    (job,) = w.k.jobs.values()
    uid = job["metadata"].pop("uid")
    unowned = {"kind": "Job", "uid": None, "controller": True}
    w.k.pods[:] = [pod("no-uid", "2026-12-01T12:00:01Z", [ended("x")], owner=unowned)]
    check(
        "termination message: a Job without a uid controls no pod, not even one naming none",
        w.provider.termination_message(lease_id) is None,
    )
    job["metadata"]["uid"] = uid
    w.k.pods[:] = [
        pod("both", "2026-12-01T12:00:01Z", [{**ended("now"), **ended("before", "lastState")}])
    ]
    check(
        "termination message: the current state's message before the last state's",
        w.provider.termination_message(lease_id) == "now",
    )
    w.k.pods[:] = [pod("only", "2026-12-01T12:00:01Z", [ended("a" * 5000)])]
    check(
        "termination message: an ASCII message is cut to exactly 4096 bytes",
        w.provider.termination_message(lease_id) == "a" * 4096,
    )
    w.k.pods[:] = [pod("only", "2026-12-01T12:00:01Z", [ended("é" * 3000)])]
    cut = w.provider.termination_message(lease_id) or ""
    check(
        "termination message: cut to exactly 4096 bytes",
        len(cut.encode("utf-8")) == 4096 and cut == "é" * 2048,
    )
    # 1 + 2 * 2047 = 4095 bytes, then half a character at the cut: dropped, never an exception
    w.k.pods[:] = [pod("only", "2026-12-01T12:00:01Z", [ended("a" + "é" * 3000)])]
    check(
        "termination message: a cut inside a character drops that character",
        w.provider.termination_message(lease_id) == "a" + "é" * 2047,
    )
    w.k.pods[:] = [pod("none", "2026-12-01T12:00:01Z", [{"name": "job", "state": {}}])]
    check(
        "termination message: none written -> None",
        w.provider.termination_message(lease_id) is None,
    )
    w.k.pods[:] = [pod("only", "2026-12-01T12:00:01Z", [ended("x")])]
    w.k.fail["pods"] = t804.R(1, "", "Error from server (Forbidden): pods is forbidden")
    check(
        "termination message: an unreadable cluster -> None",
        w.provider.termination_message(lease_id) is None,
    )
    del w.k.fail["pods"]

    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="vanishes").deployment
    w.k.jobs.clear()
    observed = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"a Job deleted outside the controller: failed serving_job_missing, NOT terminated (the lease waits for reconciliation) ({observed})",
        final.state == "failed"
        and final.failure_code == "serving_job_missing"
        and len(w.active_leases()) == 1
        # the answer carries the record as it now is, not the row read before the Job was missed
        and (observed.observed_state, observed.deployment.state) == ("failed", "failed"),
    )

    # stop on a Job that vanished: BLOCKED serving_job_missing, never TERMINATED (Law 17)
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="vanishes-on-stop").deployment
    w.k.jobs.clear()
    stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"stop on a vanished Job: BLOCKED serving_job_missing, record failed, lease kept ({stopped.to_dict()} {final.state})",
        (stopped.status, stopped.code) == ("BLOCKED", "serving_job_missing")
        and final.state == "failed"
        and final.failure_code == "serving_job_missing"
        and len(w.active_leases()) == 1,
    )

    # the record cannot be created after the Job, Service and policies exist: all of it is
    # taken down and the lease released -- never a live pod with no record
    w = World(factory)
    w.store.create_error = "deployment_key_in_use"
    refused = w.start(key="no-record")
    check(
        f"store refuses the record after the cluster objects exist: REFUSED, Job/Service/policies gone, lease released ({refused.to_dict()} {len(w.k.jobs)} {len(w.k.objects)} {w.active_leases()})",
        (refused.status, refused.code) == ("REFUSED", "deployment_key_in_use")
        and not w.k.jobs
        and not w.k.objects
        and not w.active_leases(),
    )

    w = World(factory)  # never ready
    result = w.start(key="never-ready")
    check(
        f"startup timeout: FAILED startup_timeout, everything removed ({result})",
        result.status == "TERMINATED"
        and result.code == "startup_timeout"
        and result.deployment.state == "terminated"
        # startup_timeout_s 200 at poll_interval_s 1: the poll AT 200 s is not yet a timeout
        and w.sleeps == SLEEPS_TO_TIMEOUT
        and not w.k.jobs
        and not w.k.objects
        and not w.active_leases(),
    )


def refusals(factory: Any) -> None:
    w = World(factory)
    w.k.dry_mutate["Pod"] = lambda pod: pod["spec"]["containers"][0]["ports"][0].__setitem__(
        "hostPort", 8100
    )
    result = w.start(key="host-port")
    check(
        f"preflight: an admitted pod with a hostPort -> REFUSED serving_pod_exposed ({result})",
        result.status == "REFUSED" and result.code == "serving_pod_exposed",
    )
    check(
        "preflight: nothing created, no lease taken",
        not w.k.jobs and not w.k.objects and not w.leases.calls,
    )

    w = World(factory)
    w.k.dry_mutate["Pod"] = lambda pod: pod["spec"].__setitem__("hostNetwork", True)
    check(
        "preflight: hostNetwork -> REFUSED serving_pod_exposed",
        w.start(key="host-net").code == "serving_pod_exposed",
    )

    def container(pod: dict) -> dict:
        return pod["spec"]["containers"][0]

    probe_cases = (
        (
            "a livenessProbe",
            lambda p: container(p).__setitem__(
                "livenessProbe", {"httpGet": {"path": "/health/ready", "port": 8100}}
            ),
        ),
        (
            "a startupProbe",
            lambda p: container(p).__setitem__("startupProbe", {"tcpSocket": {"port": 8100}}),
        ),
        (
            "an exec readiness handler",
            lambda p: container(p)["readinessProbe"].__setitem__("exec", {"command": ["true"]}),
        ),
        (
            "a tcpSocket readiness probe",
            lambda p: container(p).__setitem__("readinessProbe", {"tcpSocket": {"port": 8100}}),
        ),
        (
            "a grpc readiness probe",
            lambda p: container(p).__setitem__("readinessProbe", {"grpc": {"port": 8100}}),
        ),
        (
            "readiness on the engine port",
            lambda p: container(p)["readinessProbe"]["httpGet"].__setitem__("port", 8000),
        ),
        (
            "readiness on another path",
            lambda p: container(p)["readinessProbe"]["httpGet"].__setitem__("path", "/health"),
        ),
        (
            "readiness to another host",
            lambda p: container(p)["readinessProbe"]["httpGet"].__setitem__("host", "10.0.0.9"),
        ),
        (
            "readiness with headers",
            lambda p: container(p)["readinessProbe"]["httpGet"].__setitem__(
                "httpHeaders", [{"name": "Authorization", "value": "x"}]
            ),
        ),
        (
            "readiness over HTTPS",
            lambda p: container(p)["readinessProbe"]["httpGet"].__setitem__("scheme", "HTTPS"),
        ),
        ("no readiness probe", lambda p: container(p).pop("readinessProbe")),
        (
            "a second container's readiness probe",
            lambda p: p["spec"]["containers"].append(
                {"name": "side", "readinessProbe": container(p)["readinessProbe"]}
            ),
        ),
    )
    for index, (label, mutate) in enumerate(probe_cases):
        w = World(factory)
        w.k.dry_mutate["Pod"] = mutate
        result = w.start(key=f"probe-dry-{index}")
        check(
            f"preflight (dry-run re-check): {label} -> REFUSED serving_pod_exposed, nothing created ({result})",
            result.status == "REFUSED"
            and result.code == "serving_pod_exposed"
            and not w.k.jobs
            and not w.leases.calls,
        )
    admitted_default = {"path": "/health/ready", "port": 8100, "scheme": "HTTP"}
    probe = {"httpGet": admitted_default, "periodSeconds": 5, "successThreshold": 1}
    check(
        "probe shape: the API server's defaulted scheme HTTP is the declared probe",
        bm.probe_findings([{"readinessProbe": probe}], DECLARATION) == [],
    )
    original = bs.pod_exposure
    for index, (label, mutate) in enumerate(probe_cases[:3]):

        def built_with(pod: dict, declaration: Any, mutate: Any = mutate) -> list[str]:
            changed = copy.deepcopy(pod)
            mutate(changed)
            return original(changed, declaration)

        w = World(factory)
        bs.pod_exposure = built_with
        try:
            result = w.start(key=f"probe-built-{index}")
        finally:
            bs.pod_exposure = original
        check(
            f"builder: {label} in the built pod -> REFUSED before any dry run ({result})",
            result.status == "REFUSED"
            and result.code == "serving_pod_exposed"
            and "Pod" not in w.k.dry_runs
            and not w.k.jobs,
        )

    for kind, mutate, label in (
        (
            "NetworkPolicy",
            lambda p: p["metadata"]["name"].endswith("-ingress")
            and p["spec"].__setitem__("podSelector", {}),
            "an ingress allowance selecting every pod",
        ),
        ("Service", lambda s: s["spec"].__setitem__("type", "NodePort"), "a NodePort Service"),
        (
            "Service",
            lambda s: s["spec"].__setitem__("externalIPs", ["203.0.113.9"]),
            "an externalIP",
        ),
        ("Service", lambda s: s["spec"]["ports"][0].__setitem__("nodePort", 30100), "a nodePort"),
        (
            "Service",
            lambda s: s["spec"].__setitem__("loadBalancerIP", "203.0.113.10"),
            "a loadBalancerIP",
        ),
        (
            "NetworkPolicy",
            lambda p: p["spec"].get("ingress")
            and p["spec"]["ingress"][0]["from"].__setitem__(0, {}),
            "an open ingress peer",
        ),
        (
            "NetworkPolicy",
            lambda p: p["spec"].get("ingress")
            and p["spec"]["ingress"][0]["from"].append({"ipBlock": {"cidr": "0.0.0.0/0"}}),
            "an ipBlock ingress peer",
        ),
        (
            "NetworkPolicy",
            lambda p: p["spec"].get("ingress") and p["spec"]["ingress"].append({}),
            "a second ingress rule admitting every peer",
        ),
        (
            "NetworkPolicy",
            lambda p: p["spec"].get("ingress")
            and p["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"].__setitem__(
                "app", "other"
            ),
            "a different client's pod labels",
        ),
        (
            "NetworkPolicy",
            lambda p: p["spec"].get("ingress")
            and p["spec"]["ingress"][0]["from"][0].pop("namespaceSelector"),
            "the client's namespace selector dropped (any namespace)",
        ),
        (
            "NetworkPolicy",
            lambda p: p["metadata"]["name"].endswith("-isolation")
            and p["spec"].__setitem__("ingress", [{}]),
            "an isolation policy admitting all ingress",
        ),
        (
            "NetworkPolicy",
            lambda p: p["metadata"]["name"].endswith("-isolation")
            and p["spec"].__setitem__("egress", [{}]),
            "an isolation policy admitting all egress",
        ),
        (
            "NetworkPolicy",
            lambda p: p["metadata"]["name"].endswith("-isolation")
            and p["spec"].__setitem__("policyTypes", ["Ingress"]),
            "an isolation policy without Egress",
        ),
        (
            "NetworkPolicy",
            lambda p: p["metadata"]["name"].endswith("-isolation")
            and p["spec"].__setitem__("podSelector", {}),
            "an isolation policy selecting every pod",
        ),
    ):
        for stage in ("dry", "create"):
            w = World(factory)
            w.ready_on_first_poll()
            (w.k.dry_mutate if stage == "dry" else w.k.create_mutate_kind)[kind] = mutate
            result = w.start(key=f"x-{stage}-{abs(hash(label)) % 10000}")
            check(
                f"{label} at {stage}: BLOCKED serving_exposure_refused, Job and objects removed, lease released, no record ({result})",
                result.status == "BLOCKED"
                and result.code == "serving_exposure_refused"
                and not w.k.jobs
                and not w.k.objects
                and not w.active_leases(),
            )

    w = World(factory)
    check(
        "serving config: identity keys are the controller's",
        w.start(serving={**p2.SERVING, "port": 9}).code == "serving_flag_not_allowed",
    )
    check(
        "serving config: refused by the plan (output cap)",
        w.start(serving={**p2.SERVING, "max_output_tokens": 999999}).code
        == "serving_value_invalid",
    )
    check("key: invalid", w.start(key="Bad Key").code == "invalid_request")
    check("refusals: nothing reached the cluster", not w.k.jobs and not w.leases.calls)

    w = World(factory)
    w.provider._admission = None
    result = w.start(key="no-admission")
    check(
        f"no admission policy: BLOCKED, external ({result})",
        result.status == "BLOCKED" and result.blocked_external is True and not w.k.jobs,
    )

    for label, kwargs in (
        ("image by tag", {"image": "registry.local/sovra/serving:latest"}),
        ("engine port = front port", {"engine_port": 8100}),
        ("engine port low", {"engine_port": 80}),
        ("duration too short", {"max_serving_seconds": 59}),
        ("duration too long", {"max_serving_seconds": 7 * 24 * 3600 + 1}),
    ):
        try:
            bs.ByocServingSettings(**{**SETTINGS.__dict__, **kwargs})
            check(f"settings: {label} refused", False)
        except ValueError:
            pass
    env = {
        "SOVRA_SERVING_BYOC_IMAGE": IMAGE,
        "SOVRA_SERVING_ENGINE_PORT": "8000",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
        "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
        "SOVRA_SERVING_BYOC_CLIENT_NAMESPACE_LABELS": "kubernetes.io/metadata.name=agents",
        "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
    }
    check(
        "settings: an explicit mapping is read, not the process environment",
        bs.settings_from_environment(env) == bs.ByocServingSettings.from_environment(env),
    )
    parsed = bs.ByocServingSettings.from_environment(env)
    check(
        "settings from the environment",
        parsed.serving == DECLARATION
        and parsed.image == IMAGE
        and parsed.max_serving_seconds == 3600
        and parsed.key_reference == "kubernetes-secret://serving-key/api-key",
    )
    for name in (
        "SOVRA_SERVING_BYOC_IMAGE",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS",
    ):
        try:
            bs.ByocServingSettings.from_environment({k: v for k, v in env.items() if k != name})
            check(f"settings: {name} required", False)
        except ValueError:
            pass
    try:
        bs.ByocServingSettings.from_environment(
            {**env, "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "nolabel"}
        )
        check("settings: a label without = refused", False)
    except ValueError as exc:
        check(
            f"settings: a label without = is refused by name ({exc})",
            str(exc) == "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS must be key=value pairs",
        )


def cli_suite(factory: Any) -> None:
    import contextlib
    import io

    from workers.deploy import __main__ as cli
    from workers.training import __main__ as training

    k = ServingK8s()
    saved = (training.KUBECTL_FACTORY, training.BYOC_JOB_LEASES, training.BYOC_IDENTITY_KEY)
    training.KUBECTL_FACTORY = lambda context: k
    training.BYOC_JOB_LEASES = lambda environ, org: t804.leases_of(k)
    training.BYOC_IDENTITY_KEY = lambda environ: t804.IDENTITY_KEY
    env = {
        "SOVRA_SERVING_PROVIDER": "byoc_kubernetes",
        "SOVRA_SERVING_BYOC_IMAGE": IMAGE,
        "SOVRA_SERVING_ENGINE_PORT": "8000",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
        "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
        "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
        "SOVRA_SERVING_BYOC_NAMESPACE": NS,
        "SOVRA_SERVING_BYOC_CONTEXT": "kind-test",
        "SOVRA_SERVING_BYOC_SERVICE_ACCOUNT": t804.SA,
        "SOVRA_SERVING_BYOC_JOB_LABELS": "app=sovra-training-job",
        "SOVRA_SERVING_BYOC_PROBE_IMAGE": t804.PROBE_IMG,
        "SOVRA_SERVING_BYOC_ALLOWED_EGRESS": "10.0.0.5:8080",
        "SOVRA_SERVING_BYOC_DENIED_EGRESS": "10.0.0.6:8080",
    }
    scope = ["--organization-id", ORG, "--project-id", PROJECT]
    try:
        for command, expected_rc, expected in (
            (
                ["serving", "status", *scope, "--deployment-id", str(uuid.uuid4())],
                cli.EXIT_BLOCKED,
                {
                    "code": "deployment_not_found",
                    "provider": "byoc_kubernetes",
                    "status": "REFUSED",
                },
            ),
            (
                ["serving", "stop", *scope, "--deployment-id", str(uuid.uuid4())],
                cli.EXIT_BLOCKED,
                {
                    "code": "deployment_not_found",
                    "provider": "byoc_kubernetes",
                    "status": "REFUSED",
                },
            ),
            (
                ["serving", "health", *scope, "--deployment-id", str(uuid.uuid4())],
                cli.EXIT_USAGE,
                {"detail": "command_not_offered_for_provider", "status": "USAGE_ERROR"},
            ),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(command, env, store=p2.MemoryStore(factory))
            answer = json.loads(out.getvalue().splitlines()[-1])
            check(
                f"cli byoc {command[1]}: {expected_rc} {expected} (got {rc} {answer})",
                rc == expected_rc and answer == expected,
            )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(
                ["serving", "status", *scope, "--deployment-id", str(uuid.uuid4())],
                {k: v for k, v in env.items() if k != "SOVRA_SERVING_BYOC_NAMESPACE"},
                store=p2.MemoryStore(factory),
            )
        check(f"cli byoc: a missing declaration is a usage error ({rc})", rc == cli.EXIT_USAGE)
        for name in (
            "SOVRA_SERVING_BYOC_SERVICE_ACCOUNT",
            "SOVRA_SERVING_BYOC_PROBE_IMAGE",
            "SOVRA_SERVING_BYOC_ALLOWED_EGRESS",
            "SOVRA_SERVING_BYOC_DENIED_EGRESS",
            "SOVRA_SERVING_BYOC_NAMESPACE",
            "SOVRA_SERVING_BYOC_CONTEXT",
        ):
            for missing in ({k: v for k, v in env.items() if k != name}, {**env, name: ""}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(
                        ["serving", "status", *scope, "--deployment-id", str(uuid.uuid4())],
                        missing,
                        store=p2.MemoryStore(factory),
                    )
                answer = json.loads(out.getvalue().splitlines()[-1])
                check(
                    f"cli byoc: {name} unset or empty -> USAGE_ERROR naming it ({rc} {answer})",
                    rc == cli.EXIT_USAGE
                    and answer == {"status": "USAGE_ERROR", "detail": f"{name.lower()}_not_set"},
                )
        import tempfile

        def start(config: object, key: str, extra: dict | None = None) -> tuple[int, dict]:
            path = Path(tempfile.mkdtemp()) / "serving.json"
            path.write_text(json.dumps(config))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(
                    [
                        "serving",
                        "start",
                        *scope,
                        "--model-version-id",
                        str(p2.VERSION),
                        "--deployment-key",
                        key,
                        "--config",
                        str(path),
                    ],
                    {**env, **(extra or {})},
                    store=p2.MemoryStore(factory),
                )
            return rc, json.loads(out.getvalue().splitlines()[-1])

        for index, config in enumerate(([p2.SERVING], 5, "serving", None)):
            rc, answer = start(config, f"cli-not-object-{index}")
            check(
                f"cli byoc start: a config file holding {type(config).__name__} (not a JSON object) -> usage ({rc} {answer})",
                rc == cli.EXIT_USAGE
                and answer == {"status": "USAGE_ERROR", "detail": "ValueError"},
            )
        check("cli byoc: nothing reached the cluster", not k.jobs and not k.objects)
        # status and stop on a live deployment (started by the controller on this same cluster)
        w = World(factory, k=k)
        w.ready_on_first_poll()
        live = w.start(key="cli-live").deployment
        for action, expected_status in (("status", "ready"), ("stop", "TERMINATED")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(
                    ["serving", action, *scope, "--deployment-id", live.id],
                    env,
                    store=p2.MemoryStore(factory),
                )
            answer = json.loads(out.getvalue().splitlines()[-1])
            observed = answer.get("observed_state") or answer.get("status")
            check(
                f"cli byoc {action} on a live deployment -> {expected_status} ({rc} {observed})",
                rc == cli.EXIT_OK and observed == expected_status,
            )
        check("cli byoc stop: the Job and its objects are gone", not k.jobs and not k.objects)

        # a JSON-object config reaches the controller: a typed controller answer (here the real
        # admission check against this scripted cluster blocks), never a usage error
        rc, answer = start(dict(p2.SERVING), "cli-object", {"SOVRA_SERVING_BYOC_GPU_COUNT": "0"})
        check(
            f"cli byoc start: a JSON-object config reaches the controller -> its typed answer ({rc} {answer.get('status')} {answer.get('code')})",
            rc == cli.EXIT_BLOCKED
            and (answer.get("status"), answer.get("code")) == ("BLOCKED", "admission_blocked")
            and not k.jobs
            and not k.objects,
        )
    finally:
        training.KUBECTL_FACTORY, training.BYOC_JOB_LEASES, training.BYOC_IDENTITY_KEY = saved


def gpu_tolerations(factory: Any) -> None:
    """On a tainted GPU pool the pod carries tolerations; they are signed with the template, so the
    Job verifies and serves, and a Job whose tolerations then differ does not."""
    import dataclasses

    k = ServingK8s()
    k.nodes = [t804.node("1", name="gpu-1", taints=[t804.GPU_TAINT])]
    k.daemonsets = [t804.plugin()]
    settings = dataclasses.replace(SETTINGS, gpu_count=1)
    w = World(factory, k=k, settings=settings)
    w.ready_on_first_poll()
    result = w.start(key="gpu-tolerated")
    template = w.k.job()["spec"]["template"]["spec"] if w.k.jobs else {}
    check(
        f"gpu pool: the serving pod tolerates the node's taint, the Job verifies and is ready ({result.status} {template.get('tolerations')})",
        result.status == "STARTED"
        and bool(template.get("tolerations"))
        and w.controller.status(p2.PROJECT, uuid.UUID(result.deployment.id)).observed_state
        == "ready",
    )
    if result.status == "STARTED":
        template["tolerations"] = [*template["tolerations"], {"operator": "Exists"}]
        observed = w.controller.status(p2.PROJECT, uuid.UUID(result.deployment.id))
        check(
            f"gpu pool: a toleration added afterwards -> the Job does not verify ({observed.observation})",
            observed.observation == "serving_job_missing",
        )


def withdrawal(factory: Any) -> None:
    """A delete that answers success but leaves a Service / policy in place is never verified."""
    for reason, verified in (("Forbidden", False), ("NotFound", True)):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"withdraw-{reason.lower()}").deployment
        # nothing is listed afterwards either way: only the delete's own answer differs
        w.k.objects.clear()
        w.k.delete_result = R(1, "", f"Error from server ({reason}): the delete answered {reason}")
        stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"stop when the Service / policy delete answers {reason}: "
            f"{'TERMINATED (already gone)' if verified else 'BLOCKED termination_unverified'} ({stopped})",
            (stopped.status, stopped.code)
            == (("TERMINATED", None) if verified else ("BLOCKED", "termination_unverified")),
        )
    w = World(factory)
    check(
        "pod_ready of a lease with no verified Job is False, never an error",
        w.provider.pod_ready("lease-that-was-never-provisioned") is False,
    )
    for kind in ("service", "networkpolicy"):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"withdraw-{kind}").deployment
        w.k.survive_delete = {kind}
        stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"stop with a {kind} left after its delete: BLOCKED termination_unverified, record failed ({stopped})",
            stopped.status == "BLOCKED"
            and stopped.code == "termination_unverified"
            and final.state == "failed",
        )
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"withdraw-missing-{kind}").deployment
        w.k.job()["spec"]["backoffLimit"] = 6
        w.k.survive_delete = {kind}
        w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"an unverified Job whose {kind} survives the withdrawal: the event says so",
            any(e.get("event") == "exposure_withdrawal_unverified" for e in w.events),
        )
    for what in ("services", "networkpolicies"):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"withdraw-unreadable-{what}").deployment
        w.k.survive_delete = {"service", "networkpolicy"}
        w.k.fail[what] = t804.R(1, "", f"Error from server (Forbidden): {what} is forbidden")
        stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"stop with the {what} list unreadable after the delete: BLOCKED termination_unverified, record failed, lease kept, objects still there ({stopped})",
            stopped.status == "BLOCKED"
            and stopped.code == "termination_unverified"
            and final.state == "failed"
            and len(w.active_leases()) == 1
            and len(w.k.objects) == 3,
        )
    w = World(factory)
    w.on_sleep.append(
        lambda: w.k.fail.__setitem__(
            "jobs", t804.R(1, "", "Unable to connect to the server: dial tcp: i/o timeout")
        )
    )
    started = w.start(key="start-unreadable")
    check(
        f"start while the cluster cannot be read: never STARTED -- BLOCKED termination_unverified, record failed ({started})",
        started.status == "BLOCKED"
        and started.code == "termination_unverified"
        and started.deployment.state == "failed",
    )
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="withdraw-clean").deployment
    w.k.job()["spec"]["backoffLimit"] = 6
    w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        "an unverified Job whose objects all go: no withdrawal event",
        not any(e.get("event") == "exposure_withdrawal_unverified" for e in w.events)
        and not w.k.objects,
    )


def plan_binding(factory: Any) -> None:
    """The plan travels in `--plan-part` chunks; the digest of the admitted pod template's
    compared fields (command, image, args, env, mounts, probe, ...) is signed into the Job's
    identity envelope, so a Job carrying any other template never verifies."""
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="plan-bound").deployment
    job = w.k.job()
    identity = verify_worker_job_identity(
        job["metadata"]["annotations"][bk.IDENTITY_ANNOTATION],
        signing_key=t804.IDENTITY_KEY,
        now=datetime.fromisoformat(job["metadata"]["creationTimestamp"]),
    )
    template = job["spec"]["template"]["spec"]
    projection = {
        **{f: template.get(f) for f in bk._TEMPLATE_FIELDS},
        "tolerations": template.get("tolerations"),
        "backoffLimit": 0,
        "activeDeadlineSeconds": 3600,
    }
    digest = hashlib.sha256(
        json.dumps(projection, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    record = job["metadata"]["annotations"][bk.LEASE_RECORD_ANNOTATION]
    check(
        f"identity: signs the lease record and the digest of the admitted template ({identity.allowed_object_refs})",
        identity.allowed_object_refs
        == frozenset({bk.LEASE_REF_PREFIX + record, bs.TEMPLATE_REF_PREFIX + digest}),
    )
    observed = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(f"untouched template: the Job verifies ({observed})", observed.observed_state == "ready")

    def container(job: dict) -> dict:
        return job["spec"]["template"]["spec"]["containers"][0]

    def swap_part(job: dict) -> None:
        cmd = container(job)["command"]
        plan = json.loads("".join(cmd[6::2]))
        plan["serving_config_sha256"] = "0" * 64
        cmd[5:] = sp.plan_arguments(sp.parse_plan(json.dumps(plan)))

    tampers = (
        ("a different plan in the chunks", swap_part),
        ("one chunk dropped", lambda j: container(j)["command"].__delitem__(slice(-2, None))),
        ("a different entry", lambda j: container(j)["command"].__setitem__(4, "train")),
        (
            "a different image",
            lambda j: container(j).__setitem__("image", "registry.example/x@sha256:" + "1" * 64),
        ),
        ("added args", lambda j: container(j).__setitem__("args", ["--mode", "serve"])),
        (
            "an exec readiness probe",
            lambda j: container(j).__setitem__("readinessProbe", {"exec": {"command": ["true"]}}),
        ),
        ("an extra env var", lambda j: container(j)["env"].append({"name": "X", "value": "1"})),
        ("no maximum serving duration", lambda j: j["spec"].pop("activeDeadlineSeconds")),
        (
            "a longer maximum serving duration",
            lambda j: j["spec"].__setitem__("activeDeadlineSeconds", 86400),
        ),
        ("retries allowed", lambda j: j["spec"].__setitem__("backoffLimit", 6)),
        (
            "a tolerate-everything toleration",
            lambda j: j["spec"]["template"]["spec"].__setitem__(
                "tolerations", [{"operator": "Exists"}]
            ),
        ),
    )
    for index, (label, tamper) in enumerate(tampers):
        w = World(factory)
        w.ready_on_first_poll()
        row = w.start(key=f"plan-tamper-{index}").deployment
        tamper(w.k.job())
        exposed = len(w.k.objects)
        observed = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        final = w.store.get(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"{label}: the Job does not verify -> failed serving_job_missing, never ready ({observed} {final})",
            observed.observation == "serving_job_missing"
            and final.state == "failed"
            and final.failure_code == "serving_job_missing",
        )
        check(
            f"{label}: the endpoint is withdrawn (Service and policies deleted: {exposed} -> {len(w.k.objects)})",
            exposed == 3 and not w.k.objects,
        )


def exposed_by(w: World) -> list[tuple[str | None, list]]:
    """Record what `expose` answered and which serving objects existed when it answered."""
    real, seen = w.provider.expose, []

    def recording(lease_id: str) -> str | None:
        problem = real(lease_id)
        seen.append((problem, sorted(w.k.objects)))
        return problem

    w.provider.expose = recording
    return seen


class OddStore:
    """The real store with `get` answering a non-canonical row (fields overridden) and
    `transition` recorded instead of applied (the overridden row never reaches the database)."""

    def __init__(self, inner: Any, **override: Any) -> None:
        self.inner, self.override = inner, override
        self.transitions: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def get(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Any:
        import dataclasses

        return dataclasses.replace(self.inner.get(project_id, deployment_id), **self.override)

    def transition(self, project_id: Any, deployment_id: Any, **kw: Any) -> Any:
        import dataclasses

        self.transitions.append(kw)
        row = self.inner.get(project_id, deployment_id)
        return dataclasses.replace(
            row, state=kw["state"], failure_code=kw.get("failure_code", row.failure_code)
        )


def boundaries(factory: Any) -> None:
    """Each stage, guard and boundary of the controller and provider, pinned by its typed answer."""
    import dataclasses

    # expose: every manifest is dry-run BEFORE it is created; each stage's finding is its own
    lease_of_service = lambda s: s["metadata"]["labels"].pop(bk.LEASE_LABEL)  # noqa: E731
    for label, setup, problem, objects in (
        (
            "a NodePort at the dry run",
            lambda k: k.dry_mutate.__setitem__(
                "Service", lambda s: s["spec"].__setitem__("type", "NodePort")
            ),
            "dry_run_exposed:type",
            2,  # the two policies; the Service itself was never created
        ),
        (
            "a NodePort once created",
            lambda k: k.create_mutate_kind.__setitem__(
                "Service", lambda s: s["spec"].__setitem__("type", "NodePort")
            ),
            "created_exposed:type",
            3,
        ),
        (
            "a Service whose create the API server refuses",
            lambda k: k.create_fail_kind.add("Service"),
            "create_refused",
            2,
        ),
        (
            "a dry-run Service without the lease label",
            lambda k: k.dry_mutate.__setitem__("Service", lease_of_service),
            "dry_run_exposed:labels",
            2,
        ),
        (
            "a created Service without the lease label",
            lambda k: k.create_mutate_kind.__setitem__("Service", lease_of_service),
            "created_exposed:labels",
            3,
        ),
    ):
        w = World(factory)
        w.ready_on_first_poll()
        setup(w.k)
        seen = exposed_by(w)
        result = w.start(key=f"stage-{abs(hash(label)) % 100000}")
        check(
            f"expose: {label} -> {problem} with {objects} object(s) created, BLOCKED serving_exposure_refused ({seen} {result})",
            len(seen) == 1
            and seen[0][0] == problem
            and len(seen[0][1]) == objects
            and (result.status, result.code) == ("BLOCKED", "serving_exposure_refused")
            and not w.k.jobs,
        )
    w = World(factory)
    w.ready_on_first_poll()
    seen = exposed_by(w)
    w.start(key="stage-order")
    order = [
        ("dry" if "--dry-run=server" in args else "create", json.loads(stdin)["metadata"]["name"])
        for args, stdin, _t in w.k.calls
        if "create" in args
        and stdin is not None
        and json.loads(stdin)["kind"] != "Pod"
        and json.loads(stdin)["kind"] != "Job"
    ]
    names = list(dict.fromkeys(name for _stage, name in order))
    check(
        f"expose: each object dry-run, then created, in turn ({order})",
        seen == [(None, seen[0][1])]
        and len(names) == 3
        and order == [(stage, name) for name in names for stage in ("dry", "create")],
    )

    # a Job failing while the controller waits for readiness: FAILED with its code, at once
    w = World(factory)
    w.on_sleep.append(
        lambda: w.k.set_job(
            failed=1,
            conditions=[{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}],
        )
    )
    result = w.start(key="fails-starting")
    check(
        f"startup: a Job failing before ready -> FAILED serving_duration_elapsed, record terminated, after one poll ({result} {w.sleeps})",
        (result.status, result.code) == ("FAILED", "serving_duration_elapsed")
        and result.deployment.state == "terminated"
        and w.sleeps == 1
        and not w.k.jobs
        and not w.active_leases(),
    )

    # status / stop answer only records of this provider, by its exact name
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="provider-name").deployment
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: answered as byoc_kubernetes ({status.to_dict().get('provider')})",
        status.provider == "byoc_kubernetes" and status.to_dict()["provider"] == "byoc_kubernetes",
    )
    real_store = w.controller._store
    for provider in ("BYOC_KUBERNETES", " byoc_kubernetes", "local_nvidia"):
        w.controller._store = OddStore(real_store, serving_provider=provider)
        status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
        stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
        check(
            f"status/stop: a record of provider {provider!r} -> REFUSED deployment_not_found, nothing deleted ({status} {stopped})",
            (getattr(status, "status", None), getattr(status, "code", None))
            == ("REFUSED", "deployment_not_found")
            and (stopped.status, stopped.code) == ("REFUSED", "deployment_not_found")
            and w.controller._store.transitions == []
            and len(w.k.jobs) == 1
            and len(w.k.objects) == 3,
        )
    w.controller._store = real_store

    # a Job state is read exactly: a non-canonical "running" is never ready
    real_status = w.provider.get_status_now
    w.provider.get_status_now = lambda lease: dataclasses.replace(
        real_status(lease), state="Running "
    )
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    w.provider.get_status_now = real_status
    check(
        f"status: a Job state 'Running ' is not running -> unknown, never ready ({status})",
        status.observed_state == "unknown" and status.deployment.state == "unknown",
    )

    w.provider.get_status_now = lambda lease: dataclasses.replace(
        real_status(lease), state="Failed "
    )
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    w.provider.get_status_now = real_status
    check(
        f"status: a Job state 'Failed ' is not failed -> unknown, nothing ended ({status})",
        status.observed_state == "unknown"
        and status.deployment.state == "unknown"
        and len(w.k.jobs) == 1
        and len(w.k.objects) == 3,
    )

    # a closed record is answered from the record: no cluster read
    w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    calls = len(w.k.calls)
    status = w.controller.status(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"status: a terminated record -> recorded, the cluster untouched ({status} {len(w.k.calls) - calls})",
        (status.observed_state, status.observation, status.deployment.state)
        == ("terminated", "recorded", "terminated")
        and len(w.k.calls) == calls,
    )

    # _end: a state is "failed" only by its exact name
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="odd-failed").deployment
    w.k.jobs.clear()
    w.controller._store = odd = OddStore(w.controller._store, state="Failed ")
    stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"stop on a vanished Job, record state 'Failed ' (not 'failed'): recorded failed serving_job_missing ({stopped} {odd.transitions})",
        (stopped.status, stopped.code) == ("BLOCKED", "serving_job_missing")
        and odd.transitions
        == [{"observed": "Failed ", "state": "failed", "failure_code": "serving_job_missing"}],
    )
    w = World(factory)
    w.ready_on_first_poll()
    row = w.start(key="odd-failed-unverified").deployment
    w.k.survive_delete = {"service"}
    w.controller._store = odd = OddStore(w.controller._store, state="Failed ")
    stopped = w.controller.stop(p2.PROJECT, uuid.UUID(row.id))
    check(
        f"stop not verified, record state 'Failed ' (not 'failed'): recorded failed termination_unverified ({stopped} {odd.transitions})",
        (stopped.status, stopped.code) == ("BLOCKED", "termination_unverified")
        and odd.transitions
        == [{"observed": "Failed ", "state": "failed", "failure_code": "termination_unverified"}],
    )

    # the provider's reads on a lease with no verified Job: nothing, never an error
    w = World(factory)
    w.ready_on_first_poll()
    lease_id = w.start(key="no-job-reads").deployment.provider_ref
    w.k.jobs.clear()
    check(
        "termination message / deadline: no verified Job -> None / False",
        w.provider.termination_message(lease_id) is None
        and w.provider.deadline_elapsed(lease_id) is False,
    )

    # settings: the inclusive bounds and the environment's defaults and values
    for label, kwargs in (
        ("the highest engine port", {"engine_port": 65535}),
        ("the lowest engine port", {"engine_port": 1024}),
        ("the shortest duration", {"max_serving_seconds": 60}),
        ("the longest duration", {"max_serving_seconds": 7 * 24 * 3600}),
    ):
        try:
            accepted = bs.ByocServingSettings(**{**SETTINGS.__dict__, **kwargs})
            check(
                f"settings: {label} accepted",
                all(getattr(accepted, k) == v for k, v in kwargs.items()),
            )
        except ValueError as exc:
            check(f"settings: {label} accepted ({exc})", False)
    for label, kwargs in (
        ("engine port above 65535", {"engine_port": 65536}),
        ("engine port below 1024", {"engine_port": 1023}),
    ):
        try:
            bs.ByocServingSettings(**{**SETTINGS.__dict__, **kwargs})
            check(f"settings: {label} refused", False)
        except ValueError:
            pass
    env = {
        "SOVRA_SERVING_BYOC_IMAGE": IMAGE,
        "SOVRA_SERVING_ENGINE_PORT": "8000",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
        "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
        "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
    }
    defaults = bs.ByocServingSettings.from_environment(env)
    check(
        "settings: the environment's defaults",
        (
            defaults.gpu_count,
            defaults.poll_interval_s,
            defaults.startup_timeout_s,
            defaults.cpu_millicores,
            defaults.memory_mib,
            defaults.ephemeral_storage_mib,
        )
        == (1, 5.0, 900.0, 4000, 32768, 20480),
    )
    # FTF-1006-P2b-A2-F1: the pod's deadline margin at the defaults: 30 (buffer) + 55 (one probe
    # round at the pod's 5 s interval) + 30 (its stop grace) + 5 (this poll interval)
    check(
        f"settings: the pod's deadline margin at the defaults ({defaults.pod_deadline_buffer_s} "
        f"{defaults.pod_deadline_margin_s})",
        (defaults.pod_deadline_buffer_s, defaults.pod_deadline_margin_s) == (30.0, 120.0),
    )
    buffered = bs.ByocServingSettings.from_environment(
        {
            **env,
            "SOVRA_SERVING_POD_DEADLINE_BUFFER_S": "90.5",
            "SOVRA_SERVING_PROBE_INTERVAL_S": "2",
        }
    )
    check(
        f"settings: a declared pod deadline buffer ({buffered.pod_deadline_margin_s})",
        (buffered.pod_deadline_buffer_s, buffered.pod_deadline_margin_s)
        == (90.5, 90.5 + 55.0 + 30.0 + 2.0),
    )
    floor = sp.POD_STARTUP_FLOOR_S
    edge = 30.0 + 55.0 + 30.0 + 1.0 + floor  # the smallest timeout leaving a pod its floor
    for label, kwargs, accepted in (
        ("a timeout leaving the pod exactly its floor", {"startup_timeout_s": edge}, True),
        ("a timeout leaving the pod less", {"startup_timeout_s": edge - 0.5}, False),
        ("no buffer", {"pod_deadline_buffer_s": 0.0}, True),
        ("the largest buffer", {"pod_deadline_buffer_s": 600.0, "startup_timeout_s": 900.0}, True),
        (
            "a buffer past 600 s",
            {"pod_deadline_buffer_s": 600.5, "startup_timeout_s": 900.0},
            False,
        ),
        ("a negative buffer", {"pod_deadline_buffer_s": -1.0}, False),
        ("a NaN buffer", {"pod_deadline_buffer_s": float("nan")}, False),
        ("a NaN startup timeout", {"startup_timeout_s": float("nan")}, False),
        ("a buffer eating the timeout", {"pod_deadline_buffer_s": 120.0}, False),
    ):
        try:
            made = bs.ByocServingSettings(**{**SETTINGS.__dict__, **kwargs})
            check(
                f"settings: {label} accepted ({made.pod_deadline_margin_s})",
                accepted and made.startup_timeout_s - made.pod_deadline_margin_s >= floor,
            )
        except ValueError:
            check(f"settings: {label} refused", not accepted)
    given = bs.ByocServingSettings.from_environment(
        {
            **env,
            "SOVRA_SERVING_BYOC_GPU_COUNT": "2",
            "SOVRA_SERVING_PROBE_INTERVAL_S": "2.5",
            "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        }
    )
    check(
        "settings: the environment's values",
        (given.gpu_count, given.poll_interval_s, given.startup_timeout_s) == (2, 2.5, 300.0),
    )
    for name in (
        "SOVRA_SERVING_BYOC_IMAGE",
        "SOVRA_SERVING_ENGINE_PORT",
        "SOVRA_SERVING_PORT",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM",
        "SOVRA_SERVING_BYOC_KEY_SECRET",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS",
    ):
        for missing in ({k: v for k, v in env.items() if k != name}, {**env, name: ""}):
            try:
                bs.ByocServingSettings.from_environment(missing)
                check(f"settings: {name} required", False)
            except ValueError as exc:
                check(
                    f"settings: {name} unset or empty -> named ({exc})",
                    str(exc) == f"{name} is not set",
                )

    # manifests: the selector's 16-label bound, readiness keys compared exactly
    for count, ok in ((16, True), (17, False)):
        try:
            bm.ClientSelector({}, {f"k{i}": "v" for i in range(count)})
            dataclasses.replace(
                DECLARATION, client=bm.ClientSelector({}, {f"k{i}": "v" for i in range(count)})
            )
            check(f"selector: {count} labels {'accepted' if ok else 'refused'}", ok)
        except ValueError:
            check(f"selector: {count} labels {'accepted' if ok else 'refused'}", not ok)
    target = {"path": "/health/ready", "port": 8100}
    for label, probe, expected in (
        (
            "a tcpSocket handler beside the httpGet",
            {"httpGet": target, "tcpSocket": {"port": 8100}},
            ["readiness_probe_handler"],
        ),
        (
            "a grpc handler beside the httpGet",
            {"httpGet": target, "grpc": {"port": 8100}},
            ["readiness_probe_handler"],
        ),
        ("a 'Scheme' key", {"httpGet": {**target, "Scheme": "HTTPS"}}, ["readiness_probe_target"]),
        (
            "a 'Path' key",
            {"httpGet": {"Path": "/health/ready", "port": 8100}},
            ["readiness_probe_target"],
        ),
        ("the declared probe", {"httpGet": target}, []),
    ):
        found = bm.probe_findings([{"readinessProbe": probe}], DECLARATION)
        check(f"probe: {label} -> {expected} ({found})", found == expected)
    service = bm.build_service(name="s", namespace=NS, labels={}, selector={"a": "b"}, port=8100)
    check(
        "service: a complete v1 Service manifest",
        (service["apiVersion"], service["kind"]) == ("v1", "Service"),
    )


class GoneStore:
    """The real store, except the record cannot be read back (deleted under the controller)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def get(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Any:
        raise p2.store.ServingDeploymentError("deployment_not_found")


def start_edges(factory: Any) -> None:
    """Start's fail-closed edges: a refused server dry run, a lease refusal read exactly, a
    record that cannot be read back while the start waits."""
    import types

    for how in ("refused", "json"):
        w = World(factory)
        w.ready_on_first_poll()
        w.k.dry_fail_kind["Pod"] = how
        result = w.start(key=f"dry-{how}")
        check(
            f"the pod's server dry run exits non-zero ({how}): BLOCKED serving_preflight_failed, nothing created ({result})",
            (result.status, result.code) == ("BLOCKED", "serving_preflight_failed")
            and result.to_dict().get("blocked_external") is True
            and not w.k.jobs
            and not w.k.objects
            and not w.active_leases(),
        )

    w = World(factory)
    w.provider.provision_now = lambda job: cast(Any, types.SimpleNamespace)(
        status="BLOCKED", code="Holder_Conflict ", blocked_external=False
    )
    result = w.start(key="odd-refusal")
    check(
        f"a lease refusal is read exactly: 'Holder_Conflict ' is not holder_conflict ({result})",
        (result.status, result.code) == ("BLOCKED", "Holder_Conflict ")
        and result.to_dict().get("blocked_external") is not True,
    )
    w = World(factory)
    w.provider.provision_now = lambda job: cast(Any, types.SimpleNamespace)(
        status="BLOCKED", code="cluster_unreachable", blocked_external=True
    )
    result = w.start(key="external-refusal")
    check(
        f"a lease refusal that is the cluster's keeps blocked_external ({result})",
        (result.status, result.code) == ("BLOCKED", "cluster_unreachable")
        and result.to_dict().get("blocked_external") is True,
    )

    w = World(factory)
    w.ready_on_first_poll()
    w.controller._store = GoneStore(w.controller._store)
    result = w.start(key="record-gone")
    check(
        f"the record cannot be read back while the start waits: REFUSED deployment_not_found, never STARTED ({result})",
        (result.status, result.code) == ("REFUSED", "deployment_not_found"),
    )

    for odd in ("Ready ", "Failed "):
        w = World(factory)
        w.ready_on_first_poll()
        store = w.controller._store = OddStore(w.controller._store, state=odd)
        result = w.start(key=f"odd-state-{odd.strip().lower()}")
        check(
            f"a recorded state {odd!r} is read exactly (not ready, not failed): the start times out, "
            f"records startup_timeout and removes everything ({result} {store.transitions})",
            result.status == "TERMINATED"
            and not w.k.jobs
            and not w.k.objects
            and any(
                (t.get("state"), t.get("failure_code")) == ("failed", "startup_timeout")
                for t in store.transitions
            ),
        )


ALLOWANCE = SETTINGS.serving.allowance()
INJECTED = "storage_injection_unexpected"
WEIGHTS_REFUSED = (INJECTED, f"volume:{psp.SERVING_WEIGHTS_VOLUME}")
KEY_REFUSED = (INJECTED, f"env:{psp.SERVING_KEY_ENV}")


def admission_suite(factory: Any) -> None:
    """FTF-0805's REAL admission (`admit_provisioning`, no double) on the real serving pod: the
    declared claim and Secret key are admitted for a serving target, by exact equality, and
    nothing else is -- every other volume, mount, env source or container stays refused, and
    the declaration on any other target is itself a finding."""
    t0805 = t804._load_0805()
    seen: list[tuple[Any, dict]] = []

    def real(cluster: Any) -> Any:
        def admit(target: Any, _kubectl: Any, **kw: Any) -> Any:
            seen.append((target, copy.deepcopy(kw["job_manifest"])))
            return psp.admit_provisioning(target, cluster, **kw)

        return admit

    # end to end: the controller's own start, through the real admission, to STARTED
    w = World(factory, admit=real(t0805.FakeCluster()), admission=t804.policy(serving=ALLOWANCE))
    w.ready_on_first_poll()
    result = w.start(key="real-admission")
    check(
        f"the REAL admit_provisioning admits the controller's serving pod and the start is STARTED ({result})",
        result.status == "STARTED" and len(seen) == 1,
    )
    target, pod = seen[0]
    spec = pod["spec"]
    check(
        f"the admitted target is a serving target carrying the declaration; the pod carries exactly the declared parts ({target.workload})",
        (target.workload, target.serving) == ("serving", ALLOWANCE)
        and ALLOWANCE.volume() in spec["volumes"]
        and ALLOWANCE.mount() in spec["containers"][0]["volumeMounts"]
        and ALLOWANCE.env() in spec["containers"][0]["env"]
        and (psp.SERVING_WEIGHTS_VOLUME, psp.SERVING_KEY_ENV)
        == (bm.WEIGHTS_VOLUME, bm.API_KEY_ENV),
    )

    # default deny: no declaration -> the serving pod is refused, as before this allowance
    seen.clear()
    w = World(factory, admit=real(t0805.FakeCluster()), admission=t804.policy())
    w.ready_on_first_poll()
    result = w.start(key="no-declaration")
    check(
        f"no serving declaration: the start is BLOCKED admission_blocked, no Job, no lease ({result})",
        (result.status, result.code) == ("BLOCKED", "admission_blocked")
        and not w.k.jobs
        and not w.active_leases(),
    )

    def judged(
        mutate: Any = None, target: Any = target, pod: dict = pod
    ) -> tuple[str, list[tuple[str, str]]]:
        cluster = t0805.FakeCluster()
        cluster.mutate = mutate
        answer = psp.admit_provisioning(target, cluster, job_manifest=pod, clock=t804.Clock())
        return answer.status, sorted({(f.code, f.detail) for f in getattr(answer, "findings", ())})

    import dataclasses

    check(
        f"the same pod with no declaration: exactly the two findings of the claim and the key ({judged(target=dataclasses.replace(target, serving=None))})",
        judged(target=dataclasses.replace(target, serving=None))
        == ("BLOCKED", sorted([WEIGHTS_REFUSED, KEY_REFUSED])),
    )
    as_training = dataclasses.replace(target, workload="training")
    check(
        f"the declaration on a training target: its own finding, and no allowance ({judged(target=as_training)})",
        judged(target=as_training)
        == (
            "BLOCKED",
            sorted(
                [
                    ("serving_declaration_on_training_target", "training"),
                    WEIGHTS_REFUSED,
                    KEY_REFUSED,
                ]
            ),
        ),
    )
    training = bk.BYOCKubernetesProvider(
        job_leases=t804.JobLeases(),
        identity_key=t804.IDENTITY_KEY,
        kubectl=t804.FakeK8s(),
        organization_id=t804.ORG,
        project_id=t804.PROJ,
        namespace=NS,
        admission=t804.policy(serving=ALLOWANCE),
        clock=t804.Clock(),
        admit=real(t0805.FakeCluster()),
    )
    refused = training.provision_now(t804.request(gpu_count=0))
    check(
        f"a TRAINING provider whose policy carries the declaration: BLOCKED with that finding ({getattr(refused, 'code', refused)})",
        getattr(refused, "code", None) == "admission_blocked"
        and "serving_declaration_on_training_target"
        in {f["code"] for f in getattr(refused, "findings", ())},
    )
    built = bk.build_job_pod_manifest

    def labelled(target: Any, name: str) -> dict:
        made = built(target, name)
        made["metadata"]["labels"] = {**made["metadata"]["labels"], "set-by-the-builder": "kept"}
        return made

    from unittest import mock

    with mock.patch.object(bk, "build_job_pod_manifest", labelled):
        _target, training_pod = training._pod_manifest(
            t804.policy(), t804.request(gpu_count=0), "sovra-job-x", str(uuid.uuid4()), None
        )
    check(
        f"the provider keeps the labels the pod builder set beside its own ({training_pod['metadata']['labels']})",
        training_pod["metadata"]["labels"].get("set-by-the-builder") == "kept"
        and bk.LEASE_LABEL in training_pod["metadata"]["labels"],
    )
    for label, over in (
        ("another claim", {"weights_claim": "other-claim"}),
        ("a claim the declared name is a prefix of", {"weights_claim": "sovra-weights-2"}),
        ("another mount path", {"weights_mount": "/elsewhere"}),
        ("another Secret", {"api_key_secret": "other-secret"}),
        ("another Secret key", {"api_key_secret_key": "other-key"}),
    ):
        other = dataclasses.replace(target, serving=dataclasses.replace(ALLOWANCE, **over))
        status, found = judged(target=other)
        expected = KEY_REFUSED if "Secret" in label else WEIGHTS_REFUSED
        check(
            f"a declaration naming {label} than the pod carries: refused ({found})",
            status == "BLOCKED" and expected in found,
        )
    for label, bad in (
        ("workload", lambda: dataclasses.replace(target, workload="Serving")),
        ("serving", lambda: dataclasses.replace(target, serving=SETTINGS.serving)),
        ("claim", lambda: dataclasses.replace(ALLOWANCE, weights_claim="Not_A_Name")),
        ("claim (not a string)", lambda: dataclasses.replace(ALLOWANCE, weights_claim=5)),
        ("mount (not a string)", lambda: dataclasses.replace(ALLOWANCE, weights_mount=5)),
        ("secret (not a string)", lambda: dataclasses.replace(ALLOWANCE, api_key_secret=5)),
        ("key (not a string)", lambda: dataclasses.replace(ALLOWANCE, api_key_secret_key=5)),
        ("mount", lambda: dataclasses.replace(ALLOWANCE, weights_mount="/weights/../etc")),
        ("mount", lambda: dataclasses.replace(ALLOWANCE, weights_mount="weights")),
        ("secret", lambda: dataclasses.replace(ALLOWANCE, api_key_secret="")),
        ("key", lambda: dataclasses.replace(ALLOWANCE, api_key_secret_key="a/b")),
        ("policy", lambda: t804.policy(serving=SETTINGS.serving)),
    ):
        try:
            bad()
            raised = False
        except ValueError:
            raised = True
        check(f"an invalid {label} in the declaration is refused at construction", raised)

    def main_of(admitted: dict) -> dict:
        return admitted["spec"]["containers"][0]

    def volume(admitted: dict) -> dict:
        return next(
            v for v in admitted["spec"]["volumes"] if v["name"] == psp.SERVING_WEIGHTS_VOLUME
        )

    def mount(admitted: dict) -> dict:
        return next(
            m for m in main_of(admitted)["volumeMounts"] if m["name"] == psp.SERVING_WEIGHTS_VOLUME
        )

    def key(admitted: dict) -> dict:
        return next(e for e in main_of(admitted)["env"] if e["name"] == psp.SERVING_KEY_ENV)

    def add_volume(source: dict, name: str = "extra") -> Any:
        return lambda a: a["spec"]["volumes"].append({"name": name, **source})

    def second_container(a: dict, where: str = "containers", **parts: Any) -> None:
        sidecar = {**copy.deepcopy(main_of(a)), "name": "sidecar", "env": [], "volumeMounts": []}
        sidecar.pop("ports", None)
        sidecar.pop("readinessProbe", None)
        sidecar.update(parts)
        a["spec"].setdefault(where, []).append(sidecar)

    claim = {"claimName": ALLOWANCE.weights_claim, "readOnly": True}
    weights_cases: list[tuple[str, Any, tuple[str, str]]] = [
        (
            "a second claim",
            add_volume({"persistentVolumeClaim": {"claimName": "other", "readOnly": True}}),
            (INJECTED, "volume:extra"),
        ),
        (
            "the declared claim a second time under another volume name",
            add_volume({"persistentVolumeClaim": dict(claim)}),
            (INJECTED, "volume:extra"),
        ),
        (
            "the declared claim read-write (readOnly false on the source)",
            lambda a: volume(a)["persistentVolumeClaim"].update(readOnly=False),
            WEIGHTS_REFUSED,
        ),
        (
            "the declared claim read-write (readOnly absent on the source)",
            lambda a: volume(a)["persistentVolumeClaim"].pop("readOnly"),
            WEIGHTS_REFUSED,
        ),
        (
            "another claim under the weights volume",
            lambda a: volume(a)["persistentVolumeClaim"].update(claimName="other"),
            WEIGHTS_REFUSED,
        ),
        (
            "a claim whose name the declared one is a prefix of",
            lambda a: volume(a)["persistentVolumeClaim"].update(
                claimName=ALLOWANCE.weights_claim + "-2"
            ),
            WEIGHTS_REFUSED,
        ),
        (
            "an extra field on the claim source",
            lambda a: volume(a).update(emptyDir={}),
            WEIGHTS_REFUSED,
        ),
        ("the mount read-write", lambda a: mount(a).update(readOnly=False), WEIGHTS_REFUSED),
        ("the mount without readOnly", lambda a: mount(a).pop("readOnly"), WEIGHTS_REFUSED),
        ("the mount with a subPath", lambda a: mount(a).update(subPath="models"), WEIGHTS_REFUSED),
        (
            "the mount with a subPathExpr",
            lambda a: mount(a).update(subPathExpr="$(POD_NAME)"),
            WEIGHTS_REFUSED,
        ),
        (
            "the mount at another path",
            lambda a: mount(a).update(mountPath="/elsewhere"),
            WEIGHTS_REFUSED,
        ),
        (
            "the mount below the declared path",
            lambda a: mount(a).update(mountPath=ALLOWANCE.weights_mount + "/sub"),
            WEIGHTS_REFUSED,
        ),
        (
            "a second mount of the claim in the container",
            lambda a: main_of(a)["volumeMounts"].append(
                {"name": psp.SERVING_WEIGHTS_VOLUME, "mountPath": "/again", "readOnly": True}
            ),
            WEIGHTS_REFUSED,
        ),
        (
            "the same mount twice",
            lambda a: main_of(a)["volumeMounts"].append(ALLOWANCE.mount()),
            WEIGHTS_REFUSED,
        ),
        (
            "no mount of the claim",
            lambda a: main_of(a)["volumeMounts"].remove(ALLOWANCE.mount()),
            WEIGHTS_REFUSED,
        ),
        (
            "no claim volume",
            lambda a: a["spec"]["volumes"].remove(ALLOWANCE.volume()),
            WEIGHTS_REFUSED,
        ),
        (
            "the claim as a raw block device",
            lambda a: main_of(a).update(
                volumeDevices=[{"name": psp.SERVING_WEIGHTS_VOLUME, "devicePath": "/dev/xvda"}]
            ),
            WEIGHTS_REFUSED,
        ),
        (
            "a second container (nothing mounted)",
            lambda a: second_container(a),
            WEIGHTS_REFUSED,
        ),
        (
            "a second container that mounts the claim",
            lambda a: second_container(a, volumeMounts=[ALLOWANCE.mount()]),
            WEIGHTS_REFUSED,
        ),
        (
            "an init container that mounts the claim",
            lambda a: second_container(a, "initContainers", volumeMounts=[ALLOWANCE.mount()]),
            WEIGHTS_REFUSED,
        ),
        (
            "an ephemeral container that mounts the claim",
            lambda a: second_container(a, "ephemeralContainers", volumeMounts=[ALLOWANCE.mount()]),
            WEIGHTS_REFUSED,
        ),
        (
            "an init container (nothing mounted)",
            lambda a: second_container(a, "initContainers"),
            WEIGHTS_REFUSED,
        ),
        (
            "an init container (nothing mounted): no key allowance either",
            lambda a: second_container(a, "initContainers"),
            KEY_REFUSED,
        ),
        (
            "readOnly: 1 (not true) on the claim source",
            lambda a: volume(a)["persistentVolumeClaim"].update(readOnly=1),
            WEIGHTS_REFUSED,
        ),
        (
            "readOnly: 1 (not true) on the mount",
            lambda a: mount(a).update(readOnly=1),
            WEIGHTS_REFUSED,
        ),
        (
            "a second volume named like the weights volume",
            add_volume({"emptyDir": {}}, psp.SERVING_WEIGHTS_VOLUME),
            WEIGHTS_REFUSED,
        ),
        (
            "an ephemeral container (nothing mounted)",
            lambda a: second_container(a, "ephemeralContainers"),
            WEIGHTS_REFUSED,
        ),
        (
            "a configMap volume",
            add_volume({"configMap": {"name": "c"}}),
            (INJECTED, "volume:extra"),
        ),
        (
            "the declared Secret as a volume",
            add_volume({"secret": {"secretName": ALLOWANCE.api_key_secret}}),
            (INJECTED, "volume:extra"),
        ),
        (
            "a CSI volume",
            add_volume({"csi": {"driver": "secrets-store.csi.k8s.io"}}),
            (INJECTED, "volume:extra"),
        ),
        (
            "an undeclared projected volume",
            add_volume({"projected": {"sources": [{"secret": {"name": "s"}}]}}),
            (INJECTED, "volume:extra"),
        ),
        (
            "a hostPath volume",
            add_volume({"hostPath": {"path": "/"}}),
            ("host_path_volume", "extra"),
        ),
    ]
    ref = {"name": ALLOWANCE.api_key_secret, "key": ALLOWANCE.api_key_secret_key}

    def add_env(entry: dict) -> Any:
        return lambda a: main_of(a)["env"].append(entry)

    def set_key(source: dict) -> Any:
        return lambda a: key(a).update(valueFrom=source)

    def rename(a: dict) -> None:
        key(a)["name"] = "OTHER_NAME"

    key_cases: list[tuple[str, Any, tuple[str, str]]] = [
        (
            "the key optional",
            set_key({"secretKeyRef": {**ref, "optional": True}}),
            KEY_REFUSED,
        ),
        (
            "an unknown field beside `optional: false` on the key",
            set_key({"secretKeyRef": {**ref, "optional": False, "Optional ": True}}),
            KEY_REFUSED,
        ),
        (
            "the key from another Secret",
            set_key({"secretKeyRef": {**ref, "name": "other-secret"}}),
            KEY_REFUSED,
        ),
        (
            "the key from a Secret whose name the declared one is a prefix of",
            set_key({"secretKeyRef": {**ref, "name": ALLOWANCE.api_key_secret + "-2"}}),
            KEY_REFUSED,
        ),
        (
            "another key of the declared Secret",
            set_key({"secretKeyRef": {**ref, "key": "other"}}),
            KEY_REFUSED,
        ),
        (
            "the key from a configMapKeyRef",
            set_key({"configMapKeyRef": {"name": "c", "key": "k"}}),
            KEY_REFUSED,
        ),
        (
            "the key from a fieldRef",
            set_key({"fieldRef": {"fieldPath": "metadata.name"}}),
            KEY_REFUSED,
        ),
        (
            "the key from a resourceFieldRef",
            set_key({"resourceFieldRef": {"resource": "limits.cpu"}}),
            KEY_REFUSED,
        ),
        (
            "the key as a literal",
            lambda a: (key(a).pop("valueFrom"), key(a).update(value="sk-literal")),
            KEY_REFUSED,
        ),
        (
            "the key with a literal beside its source",
            lambda a: key(a).update(value="sk-literal"),
            KEY_REFUSED,
        ),
        ("the key under another env name", rename, (INJECTED, "env:OTHER_NAME")),
        ("the key under another env name (so: no key)", rename, KEY_REFUSED),
        (
            "the declared Secret key under a second env name",
            add_env({"name": "SECOND", "valueFrom": {"secretKeyRef": dict(ref)}}),
            (INJECTED, "env:SECOND"),
        ),
        (
            "another secretKeyRef",
            add_env({"name": "SECOND", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}),
            (INJECTED, "env:SECOND"),
        ),
        ("the key twice", add_env(ALLOWANCE.env()), KEY_REFUSED),
        (
            "no key",
            lambda a: main_of(a)["env"].remove(ALLOWANCE.env()),
            KEY_REFUSED,
        ),
        (
            "the key in a second container too",
            lambda a: second_container(a, env=[ALLOWANCE.env()]),
            KEY_REFUSED,
        ),
        (
            "the key only in a second container",
            lambda a: (
                main_of(a)["env"].remove(ALLOWANCE.env()),
                second_container(a, env=[ALLOWANCE.env()]),
            ),
            KEY_REFUSED,
        ),
        (
            "the key in an init container",
            lambda a: second_container(a, "initContainers", env=[ALLOWANCE.env()]),
            KEY_REFUSED,
        ),
        (
            "an envFrom",
            lambda a: main_of(a).update(
                envFrom=[{"secretRef": {"name": ALLOWANCE.api_key_secret}}]
            ),
            ("storage_secret_literal", "envFrom"),
        ),
    ]
    for label, mutate, expected in (*weights_cases, *key_cases):
        status, found = judged(mutate)
        check(
            f"admission refuses a serving pod with {label}: {expected} ({found})",
            status == "BLOCKED" and expected in found,
        )
    status, found = judged(set_key({"secretKeyRef": {**ref, "optional": False}}))
    check(
        f"`optional: false` spelled out on the key is the same entry: admitted ({found})",
        (status, found) == ("ADMITTED", []),
    )
    found_controls, _evidence = psp.validate_cluster_controls(
        target, t0805.FakeCluster(), job_manifest=pod, clock=t804.Clock()
    )
    refused_controls, _evidence = psp.validate_cluster_controls(
        dataclasses.replace(target, serving=None),
        t0805.FakeCluster(),
        job_manifest=pod,
        clock=t804.Clock(),
    )
    check(
        f"the read-only control check (validate) judges the serving pod the same way ({found_controls})",
        found_controls == ()
        and sorted((f.code, f.detail) for f in refused_controls)
        == sorted([WEIGHTS_REFUSED, KEY_REFUSED]),
    )
    from workers.deploy import __main__ as deploy_cli

    check(
        "serving start --help names what the operator pre-provisions and that admission admits exactly those",
        all(
            part in deploy_cli.SERVING_START_HELP
            for part in (
                "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM",
                "SOVRA_SERVING_BYOC_KEY_SECRET_KEY",
                "admits exactly those two",
                "creates neither",
                "read-only",
            )
        ),
    )

    def scratch(a: dict) -> None:
        a["spec"]["volumes"].append({"name": "WEIGHTS", "emptyDir": {}})
        main_of(a)["volumeMounts"].append({"name": "WEIGHTS", "mountPath": "/scratch2"})

    check(
        f"an emptyDir scratch volume is still only scratch, whatever its name: admitted ({judged(scratch)})",
        judged(scratch) == ("ADMITTED", []),
    )
    check(
        f"the unchanged serving pod is admitted with no finding ({judged()})",
        judged() == ("ADMITTED", []),
    )


def main() -> None:
    with p2.sqlite_world() as (factory, _audit, gate):
        gate.artifact.source_uri = "models/support-agent-v7"
        happy(factory)
        starting_stays_starting(factory)
        lifetimes(factory)
        plan_binding(factory)
        withdrawal(factory)
        gpu_tolerations(factory)
        refusals(factory)
        boundaries(factory)
        cli_suite(factory)
        start_edges(factory)
        admission_suite(factory)
    failures = FAILURES + p2.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
