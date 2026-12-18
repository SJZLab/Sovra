#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr,arg-type,assignment"
# ruff: noqa: E501
"""FTF-1003-P4 -- BYOC serving, the parts that need no cluster.

1. Manifests (workers/deploy/byoc_serving_manifests.py): ClusterIP-only Service and its exposure
   re-check, the isolation + declared-client ingress NetworkPolicies and their re-check, the pod
   re-check (host networking/ports, the declared read-only claim, the key by secretKeyRef).
2. Plan/compile parity (serving_config_compiler.plan_serving_inputs): the controller's planned
   `serving_config_sha256` equals the pod's verified compile on the same files; plan refusals.
3. The PRODUCTION pod runner (workers/deploy/serving_pod.run_pod) through the TEST-ONLY entry
   tests/tasks/ftf_1003_pod_stand_in.py (stand-in engine): ready through the front, a stop, an
   engine exit, a plan the files do not reproduce, a missing key -- each typed. The production
   `serving pod` command's identity refusal is in the kind proof (an image without the engine).
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import inspect
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf1003p1_for_p4", ROOT / "tests/tasks/test_ftf_1003_p1.py"
)
assert _spec is not None and _spec.loader is not None
p1: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf1003p1_for_p4"] = p1
_spec.loader.exec_module(p1)

from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy import byoc_serving_manifests as bm  # noqa: E402
from workers.deploy import serving_pod as sp  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

CID = "FTF-1003-P4"
FAILURES: list[str] = []
ORG = "1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e"
PROJECT = "3a3a3a3a-4b4b-4c4c-8d4d-7e7e7e7e7e7e"
VERSION = "5a5a5a5a-6b6b-4c4c-8d4d-9e9e9e9e9e9e"
DEPLOYMENT = "7a7a7a7a-8b8b-4c4c-8d4d-0e0e0e0e0e0e"
K8S_REF = "kubernetes-secret://serving-key/api-key"
ENTRY = ROOT / "tests" / "tasks" / "ftf_1003_pod_stand_in.py"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)
        if mutant_exit.mutant_run():
            # the mutation gate's marker (set only for a mutant run, never a baseline): the
            # first failed check already kills the mutant; stop here, ending every process this
            # proof started so none keeps the gate's output pipe open
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


def refused(label: str, action: Any, code: str, reason: str | None = None) -> None:
    try:
        action()
    except sc.VllmServingConfigError as exc:
        check(
            f"{label}: {code}/{reason} (got {exc.code}/{exc.reason})",
            exc.code == code and (reason is None or exc.reason == reason),
        )
        return
    check(f"{label}: expected refusal {code}, got success", False)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


DECLARATION = bm.ServingPodDeclaration(
    weights_claim="sovra-weights",
    weights_mount="/weights",
    api_key_secret="serving-key",
    api_key_secret_key="api-key",
    front_port=8100,
    client=bm.ClientSelector({"kubernetes.io/metadata.name": "agents"}, {"app": "support-agent"}),
)


# -- 1. manifests --------------------------------------------------------------------------------


def manifest_suite() -> None:
    service = bm.build_service(
        name="sovra-serve-x",
        namespace="tenant-a",
        labels={"sovra.io/lease-id": "L"},
        selector={"sovra.io/lease-id": "L"},
        port=8100,
    )
    check(
        "service: ClusterIP, selector and the front port only",
        service["spec"]
        == {
            "type": "ClusterIP",
            "selector": {"sovra.io/lease-id": "L"},
            "ports": [{"name": "serving", "port": 8100, "targetPort": 8100, "protocol": "TCP"}],
        },
    )
    check("service: built clean", bm.service_exposure(service) == [])
    admitted = json.loads(json.dumps(service))
    admitted["spec"].update(
        {
            "clusterIP": "10.96.0.12",
            "clusterIPs": ["10.96.0.12"],
            "sessionAffinity": "None",
            "internalTrafficPolicy": "Cluster",
            "ipFamilies": ["IPv4"],
        }
    )
    check(
        "service: a server's ClusterIP defaults are not exposure",
        bm.service_exposure(admitted) == [],
    )
    for label, change, finding in (
        ("NodePort type", {"type": "NodePort"}, ["type"]),
        ("LoadBalancer type", {"type": "LoadBalancer"}, ["type"]),
        (
            "ExternalName type",
            {"type": "ExternalName", "externalName": "x.example"},
            ["type", "externalName"],
        ),
        ("externalIPs", {"externalIPs": ["203.0.113.7"]}, ["externalIPs"]),
        ("externalTrafficPolicy", {"externalTrafficPolicy": "Local"}, ["externalTrafficPolicy"]),
        ("loadBalancerIP", {"loadBalancerIP": "203.0.113.8"}, ["loadBalancerIP"]),
        (
            "loadBalancerSourceRanges",
            {"loadBalancerSourceRanges": ["0.0.0.0/0"]},
            ["loadBalancerSourceRanges"],
        ),
        ("nodePort on a port", {"ports": [{"port": 8100, "nodePort": 30080}]}, ["nodePort"]),
    ):
        exposed = json.loads(json.dumps(service))
        exposed["spec"].update(change)
        check(
            f"service: {label} -> {finding} ({bm.service_exposure(exposed)})",
            bm.service_exposure(exposed) == finding,
        )

    isolation, ingress = bm.build_network_policies(
        name="sovra-serve-x",
        namespace="tenant-a",
        organization_id=ORG,
        project_id=PROJECT,
        selector={"sovra.io/lease-id": "L"},
        declaration=DECLARATION,
    )
    check(
        "policy: isolation denies all ingress and egress (no DNS)",
        isolation["spec"]
        == {
            "podSelector": {"matchLabels": {"sovra.io/lease-id": "L"}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
    )
    check(
        "policy: ingress admits only the declared client to the front port",
        ingress["spec"]
        == {
            "podSelector": {"matchLabels": {"sovra.io/lease-id": "L"}},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "agents"}
                            },
                            "podSelector": {"matchLabels": {"app": "support-agent"}},
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": 8100}],
                }
            ],
        },
    )
    check("policy: built clean", bm.ingress_exposure(ingress, DECLARATION) == [])
    for label, mutate, finding in (
        ("open peer", lambda r: r["from"].__setitem__(0, {}), "ingress_from"),
        ("empty selector", lambda r: r["from"].__setitem__(0, {"podSelector": {}}), "ingress_from"),
        (
            "ipBlock",
            lambda r: r["from"].__setitem__(0, {"ipBlock": {"cidr": "0.0.0.0/0"}}),
            "ingress_from",
        ),
        (
            "two peers",
            lambda r: r["from"].append({"podSelector": {"matchLabels": {"a": "b"}}}),
            "ingress_from",
        ),
        ("no ports (all)", lambda r: r.pop("ports"), "ingress_ports"),
        (
            "another port",
            lambda r: r.__setitem__("ports", [{"protocol": "TCP", "port": 22}]),
            "ingress_ports",
        ),
    ):
        broken = json.loads(json.dumps(ingress))
        mutate(broken["spec"]["ingress"][0])
        check(f"policy: {label} -> {finding}", finding in bm.ingress_exposure(broken, DECLARATION))
    broken = json.loads(json.dumps(ingress))
    broken["spec"]["policyTypes"] = ["Ingress", "Egress"]
    check(
        "policy: an egress type on the allowance",
        "policyTypes" in bm.ingress_exposure(broken, DECLARATION),
    )
    broken["spec"]["ingress"] = []
    check("policy: no rule", "ingress_rules" in bm.ingress_exposure(broken, DECLARATION))
    broken = json.loads(json.dumps(ingress))
    broken["spec"]["ingress"].append({})  # a second rule: every peer, every port
    check(
        "policy: a second rule beside the declared one -> ingress_rules",
        "ingress_rules" in bm.ingress_exposure(broken, DECLARATION),
    )
    peer_ns = bm.ServingPodDeclaration(
        "w", "/w", "k", "k", 8100, bm.ClientSelector({"team": "a"}, {})
    )
    _iso, only_ns = bm.build_network_policies(
        name="n",
        namespace="t",
        organization_id=ORG,
        project_id=PROJECT,
        selector={"s": "x"},
        declaration=peer_ns,
    )
    check(
        "policy: a namespace-only client",
        only_ns["spec"]["ingress"][0]["from"]
        == [{"namespaceSelector": {"matchLabels": {"team": "a"}}}],
    )

    additions = bm.serving_container_additions(DECLARATION)
    pod = {
        "spec": {
            "containers": [
                {
                    "name": "job",
                    "ports": additions["ports"],
                    "env": additions["env"],
                    "readinessProbe": additions["readinessProbe"],
                    "terminationMessagePath": additions["terminationMessagePath"],
                    "terminationMessagePolicy": additions["terminationMessagePolicy"],
                    "volumeMounts": [
                        {"name": "scratch", "mountPath": "/tmp"},
                        additions["volumeMount"],
                    ],
                }
            ],
            "volumes": [{"name": "scratch", "emptyDir": {}}, additions["volume"]],
        }
    }
    check("pod: built clean", bm.pod_exposure(pod, DECLARATION) == [])
    check(
        "pod: the key is a secretKeyRef, never a value",
        additions["env"]
        == [
            {
                "name": bm.API_KEY_ENV,
                "valueFrom": {"secretKeyRef": {"name": "serving-key", "key": "api-key"}},
            }
        ],
    )
    check(
        "pod: the final answer is the container's termination message, from the file",
        (additions["terminationMessagePath"], additions["terminationMessagePolicy"])
        == ("/dev/termination-log", "File"),
    )
    for label, mutate, finding in (
        (
            "termination message from the log",
            lambda p: p["spec"]["containers"][0].__setitem__(
                "terminationMessagePolicy", "FallbackToLogsOnError"
            ),
            "termination_message",
        ),
        (
            "termination message elsewhere",
            lambda p: p["spec"]["containers"][0].__setitem__(
                "terminationMessagePath", "/tmp/answer"
            ),
            "termination_message",
        ),
        (
            "no termination message policy",
            lambda p: p["spec"]["containers"][0].pop("terminationMessagePolicy"),
            "termination_message",
        ),
        (
            "no container serves a port (so none carries the message)",
            lambda p: p["spec"]["containers"][0].pop("ports"),
            "termination_message",
        ),
        ("hostNetwork", lambda p: p["spec"].__setitem__("hostNetwork", True), "hostNetwork"),
        (
            "hostPort",
            lambda p: p["spec"]["containers"][0]["ports"][0].__setitem__("hostPort", 8100),
            "hostPort",
        ),
        (
            "hostIP",
            lambda p: p["spec"]["containers"][0]["ports"][0].__setitem__("hostIP", "0.0.0.0"),
            "hostPort",
        ),
        (
            "another claim",
            lambda p: p["spec"]["volumes"][1]["persistentVolumeClaim"].__setitem__(
                "claimName", "other"
            ),
            "weights_claim",
        ),
        (
            "claim writable",
            lambda p: p["spec"]["volumes"][1]["persistentVolumeClaim"].__setitem__(
                "readOnly", False
            ),
            "weights_claim",
        ),
        (
            "second claim",
            lambda p: p["spec"]["volumes"].append(
                {
                    "name": "x",
                    "persistentVolumeClaim": {"claimName": "sovra-weights", "readOnly": True},
                }
            ),
            "weights_claim",
        ),
        (
            "mount writable",
            lambda p: p["spec"]["containers"][0]["volumeMounts"][1].__setitem__("readOnly", False),
            "weights_mount_writable",
        ),
        (
            "mount missing",
            lambda p: p["spec"]["containers"][0]["volumeMounts"].pop(1),
            "weights_mount_writable",
        ),
        (
            "key from another Secret",
            lambda p: p["spec"]["containers"][0]["env"][0]["valueFrom"]["secretKeyRef"].__setitem__(
                "name", "other"
            ),
            "api_key_source",
        ),
        (
            "key inline",
            lambda p: p["spec"]["containers"][0]["env"].__setitem__(
                0, {"name": bm.API_KEY_ENV, "value": "sk-x"}
            ),
            "api_key_inline",
        ),
        (
            "key twice",
            lambda p: p["spec"]["containers"][0]["env"].append(
                dict(p["spec"]["containers"][0]["env"][0])
            ),
            "api_key_source",
        ),
    ):
        broken = json.loads(json.dumps(pod))
        mutate(broken)
        check(
            f"pod: {label} -> {finding} ({bm.pod_exposure(broken, DECLARATION)})",
            finding in bm.pod_exposure(broken, DECLARATION),
        )
    for label, kwargs in (
        ("claim not a DNS name", {"weights_claim": "Bad_Claim"}),
        ("mount relative", {"weights_mount": "weights"}),
        ("mount with ..", {"weights_mount": "/w/../etc"}),
        ("secret not a DNS name", {"api_key_secret": "Bad"}),
        ("secret key invalid", {"api_key_secret_key": "a b"}),
        ("port below 1024", {"front_port": 80}),
        ("port above 65535", {"front_port": 70000}),
        ("port not an int", {"front_port": "8100"}),
        ("no client labels", {"client": bm.ClientSelector({}, {})}),
        ("bad client label", {"client": bm.ClientSelector({}, {"a b": "c"})}),
        ("bad client value", {"client": bm.ClientSelector({}, {"app": "has space"})}),
        ("too many labels", {"client": bm.ClientSelector({}, {f"k{i}": "v" for i in range(17)})}),
    ):
        fields = {
            "weights_claim": "w",
            "weights_mount": "/w",
            "api_key_secret": "s",
            "api_key_secret_key": "k",
            "front_port": 8100,
            "client": bm.ClientSelector({}, {"app": "a"}),
            **kwargs,
        }
        try:
            bm.ServingPodDeclaration(**fields)
            check(f"declaration: {label} refused", False)
        except ValueError:
            pass
    check(
        "declaration: boundary ports accepted",
        all(
            bm.ServingPodDeclaration("w", "/w", "s", "k", p, bm.ClientSelector({}, {"a": "b"}))
            for p in (1024, 65535)
        ),
    )


# -- 2. plan / compile parity --------------------------------------------------------------------


class Pod:
    """The pod's view: the weights on an approved mount, UUID identities, the engine on loopback."""

    def __init__(self, fx: Any) -> None:
        self.fx = fx
        self.engine_port, self.front_port = free_port(), free_port()
        self.artifact = sc.VerifiedArtifactRef(
            organization_id=ORG,
            project_id=PROJECT,
            model_version_id=VERSION,
            approved_root=fx.root,
            source_uri=fx.model_uri,
            registry_weights_digest=fx.artifact.registry_weights_digest,
        )
        self.declaration = sp.pod_declaration(K8S_REF, self.engine_port, fx.root)

    def request(self, **over: Any) -> dict[str, Any]:
        doc = fx_request = self.fx.request(
            organization_id=ORG, project_id=PROJECT, model_version_id=VERSION, port=self.engine_port
        )
        del fx_request
        doc.update(over)
        return doc

    def plan(self, request: dict[str, Any] | None = None, sha: str | None = None) -> sp.PodPlan:
        request = request or self.request()
        planned = sc.plan_serving_inputs(
            request, declaration=self.declaration, artifact=self.artifact
        )
        return sp.PodPlan(
            request=request,
            artifact=self.artifact,
            declaration=self.declaration,
            serving_config_sha256=sha or planned.serving_config_sha256,
            front_port=self.front_port,
            engine_port=self.engine_port,
            deployment_id=DEPLOYMENT,
        )


def plan_suite(fx: Any) -> None:
    pod = Pod(fx)
    request = pod.request()
    planned = sc.plan_serving_inputs(request, declaration=pod.declaration, artifact=pod.artifact)
    compiled = sc.compile_serving_inputs(
        request, declaration=pod.declaration, artifact=pod.artifact
    )
    check(
        "plan: the controller's planned identity equals the pod's verified compile",
        planned.serving_config_sha256 == compiled.serving_config_sha256
        and planned.argv == compiled.argv
        and planned.model_path == compiled.model_path
        and dict(planned.front_limits) == dict(compiled.front_limits),
    )
    check(
        "plan: the Kubernetes Secret reference is accepted", planned.api_key_secret_ref == K8S_REF
    )
    other = sc.plan_serving_inputs(
        pod.request(max_output_tokens=256), declaration=pod.declaration, artifact=pod.artifact
    )
    check(
        "plan: a different front limit is a different identity",
        other.serving_config_sha256 != planned.serving_config_sha256,
    )
    for ref in (
        "kubernetes-secret://Bad/key",
        "kubernetes-secret://serving-key",
        "kubernetes-secret://serving-key/",
        "kubernetes-secret://serving-key/a b",
        "kubernetes-secret:///key",
        "kubernetes-secret://serving-key/key\n",
        "k8s://serving-key/key",
    ):
        refused(
            f"plan: key reference {ref!r}",
            lambda r=ref: sc.plan_serving_inputs(
                request,
                declaration=sp.pod_declaration(r, pod.engine_port, fx.root),
                artifact=pod.artifact,
            ),
            "authentication_required",
        )
    refused(
        "plan: adapters are FTF-1004's",
        lambda: sc.plan_serving_inputs(
            pod.request(adapters=["tone"], max_lora_rank=16),
            declaration=pod.declaration,
            artifact=pod.artifact,
        ),
        "adapter_not_approved",
        "adapters_not_planned_for_this_provider",
    )
    import dataclasses

    for label, change, code, reason in (
        (
            "root not declared",
            {"approved_root": Path("/elsewhere")},
            "path_not_approved",
            "root_not_declared_for_serving",
        ),
        (
            "digest malformed",
            {"registry_weights_digest": "sha256:xyz"},
            "artifact_digest_mismatch",
            "registry_digest_malformed",
        ),
        (
            "source absolute",
            {"source_uri": "/etc/passwd"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        (
            "source with ..",
            {"source_uri": "models/../../etc"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        (
            "source with .",
            {"source_uri": "models/./x"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        (
            "source with //",
            {"source_uri": "models//x"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        (
            "source trailing /",
            {"source_uri": "models/x/"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        (
            "source with space",
            {"source_uri": "models/a b"},
            "path_not_approved",
            "artifact_path_refused",
        ),
        ("source not a string", {"source_uri": 7}, "path_not_approved", "artifact_path_refused"),
        (
            "another project",
            {"project_id": "4a4a4a4a-4b4b-4c4c-8d4d-7e7e7e7e7e7e"},
            "artifact_not_found",
            None,
        ),
    ):
        refused(
            f"plan: {label}",
            lambda c=change: sc.plan_serving_inputs(
                request,
                declaration=pod.declaration,
                artifact=dataclasses.replace(pod.artifact, **c),
            ),
            code,
            reason,
        )
    deep = sc.plan_serving_inputs(
        request,
        declaration=pod.declaration,
        artifact=dataclasses.replace(pod.artifact, source_uri="a/b-c_d.e"),
    )
    check("plan: a nested safe source", deep.model_path == fx.root / "a/b-c_d.e")
    refused(
        "plan: an unsafe mount path",
        lambda: sc.plan_serving_inputs(
            request,
            declaration=sp.pod_declaration(K8S_REF, pod.engine_port, Path("/we ird")),
            artifact=dataclasses.replace(pod.artifact, approved_root=Path("/we ird")),
        ),
        "path_not_approved",
        "artifact_is_not_a_safe_directory",
    )

    text = pod.plan().to_json()
    parsed = sp.parse_plan(text)
    arguments = sp.plan_arguments(pod.plan())
    check(
        "plan arguments: chunks within the Job's 1024-character bound that rejoin exactly",
        len(text) > sp.PLAN_PART_CHARS
        and arguments[0::2] == ["--plan-part"] * (len(arguments) // 2)
        and all(len(a) <= sp.PLAN_PART_CHARS for a in arguments[1::2])
        and "".join(arguments[1::2]) == text,
    )
    check("plan json: round trip", parsed == pod.plan() and parsed.to_json() == text)
    import dataclasses

    request = dict(pod.plan().request)
    reordered = dataclasses.replace(pod.plan(), request=dict(reversed(list(request.items()))))
    check(
        f"plan json: one canonical text whatever the request's key order ({len(request)} keys)",
        len(request) > 1
        and list(reordered.request) != list(request)
        and reordered.to_json() == text,
    )
    document = json.loads(text)
    for label, change in (
        ("unknown key", {"extra": 1}),
        ("organization not a UUID", {"organization_id": "org"}),
        ("deployment not a UUID", {"deployment_id": DEPLOYMENT.upper()}),
        ("sha malformed", {"serving_config_sha256": "z" * 64}),
        ("same ports", {"front_port": document["engine_port"]}),
        ("low port", {"front_port": 80}),
        ("port above 65535", {"front_port": 65536}),
        ("port a string", {"engine_port": "8000"}),
        ("request not an object", {"request": []}),
        ("mount relative", {"weights_mount": "weights"}),
        ("empty source", {"source_uri": ""}),
    ):
        try:
            sp.parse_plan(json.dumps({**document, **change}))
            check(f"plan json: {label} refused", False)
        except ValueError:
            pass
    for port in (1024, 65535):
        try:
            edge = sp.parse_plan(json.dumps({**document, "front_port": port}))
            check(f"plan json: front port {port} accepted", edge.front_port == port)
        except ValueError as exc:
            check(f"plan json: front port {port} accepted ({exc})", False)
    missing = dict(document)
    missing.pop("source_uri")
    try:
        sp.parse_plan(json.dumps(missing))
        check("plan json: a missing key refused", False)
    except ValueError:
        pass
    for bad in ("[]", "1"):
        try:
            sp.parse_plan(bad)
            check(f"plan json: {bad} refused", False)
        except ValueError:
            pass
    # FTF-1006-P2b-A2-F1: the controller's absolute startup deadline, carried in the plan
    check(
        "plan json: a plan without a startup deadline carries no key and parses to None",
        "startup_deadline_utc" not in document and parsed.startup_deadline_utc is None,
    )
    for value in (1577836800, 1800000000.25, 4102444800):
        timed = dataclasses.replace(pod.plan(), startup_deadline_utc=float(value))
        try:
            back = sp.parse_plan(timed.to_json())
            check(
                f"plan json: startup deadline {value} round-trips",
                back == timed
                and back.startup_deadline_utc == float(value)
                and type(back.startup_deadline_utc) is float
                and json.loads(timed.to_json())["startup_deadline_utc"] == float(value),
            )
        except ValueError as exc:
            check(f"plan json: startup deadline {value} accepted ({exc})", False)
    for label, value in (
        ("before 2020", 1577836799.5),
        ("after 2099", 4102444800.5),
        ("a relative timeout", 750),
        ("zero", 0),
        ("negative", -1),
        ("text", "1800000000"),
        ("true", True),
        ("null", None),
        ("a list", [1800000000]),
    ):
        try:
            sp.parse_plan(json.dumps({**document, "startup_deadline_utc": value}))
            check(f"plan json: startup deadline {label} refused", False)
        except ValueError:
            pass
    for label, raw in (("NaN", "NaN"), ("infinity", "Infinity")):
        try:
            sp.parse_plan(text[:-1] + f',"startup_deadline_utc":{raw}}}')
            check(f"plan json: startup deadline {label} refused", False)
        except ValueError:
            pass


# -- 3. the production pod runner through the test-only entry ------------------------------------


def run_entry(
    pod: Pod,
    plan: sp.PodPlan,
    *,
    mode: str = "serve",
    key: str | None = "sk-pod-key",
    termination_log: Path | None = None,
) -> subprocess.Popen[str]:
    env = {
        "PATH": os.environ["PATH"],
        "TMPDIR": str(Path(pod.fx.base) / f"tmp-{uuid.uuid4().hex[:6]}"),
    }
    Path(env["TMPDIR"]).mkdir()
    if termination_log is None:
        termination_log = Path(env["TMPDIR"]) / "termination-log"
    if key is not None:
        env[bm.API_KEY_ENV] = key
    return subprocess.Popen(
        [
            sys.executable,
            str(ENTRY),
            *sp.plan_arguments(plan),
            "--mode",
            mode,
            "--termination-log",
            str(termination_log),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def get(port: int, path: str, key: str | None = None) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            request, timeout=5
        ) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except OSError:
        return 0, b""


def wait_ready(port: int, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if get(port, "/health/ready")[0] == 200:
            return True
        time.sleep(0.1)
    return False


def finish(process: subprocess.Popen[str]) -> tuple[int, list[dict[str, Any]], str]:
    try:
        out, err = process.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        # a pod that should have ended on its own did not: fail the check, never hang
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=60)
        return -1, [{"status": "STILL_RUNNING"}], err
    return (
        process.returncode,
        [json.loads(line) for line in out.splitlines() if line.startswith("{")],
        err,
    )


def pod_suite(fx: Any) -> None:
    pod = Pod(fx)
    plan = pod.plan()
    process = run_entry(pod, plan)
    try:
        ready = wait_ready(pod.front_port)
        check("pod: ready through the front (engine /health + key check + inference probe)", ready)
        status, body = get(pod.front_port, "/health/ready")
        check(
            f"pod: /health/ready is unauthenticated and a status only ({status} {body!r})",
            status == 200 and json.loads(body or b"{}") == {"status": "ok"},
        )
        check(
            "pod: /v1/models without the key -> the engine's 401",
            get(pod.front_port, "/v1/models")[0] == 401,
        )
        status, body = get(pod.front_port, "/v1/models", "sk-pod-key")
        check(f"pod: /v1/models with the secretKeyRef key ({status})", status == 200)
        check(
            "pod: an engine admin path is refused at the front",
            get(pod.front_port, "/v1/load_lora_adapter")[0] == 404,
        )
    finally:
        process.send_signal(signal.SIGTERM)
    rc, out, err = finish(process)
    check(
        f"pod: SIGTERM (a deletion or the Job deadline) -> TERMINATED, exit 0 ({rc} {out})",
        rc == sp.EXIT_STOPPED
        and out[-1] == {"status": "TERMINATED", "deployment_id": DEPLOYMENT}
        and out[0]["status"] == "STARTING",
    )
    check("pod: the key never reaches stdout or stderr", "sk-pod-key" not in json.dumps(out) + err)
    check(
        "pod: the front port is closed after the pod ends",
        get(pod.front_port, "/health/live")[0] == 0,
    )

    pod = Pod(fx)
    rc, out, err = finish(run_entry(pod, pod.plan(), mode="exit"))
    check(
        f"pod: the engine exits -> FAILED engine_exited, exit 4 ({rc} {out})",
        rc == sp.EXIT_FAILED and out[-1]["code"] == "engine_exited",
    )

    pod = Pod(fx)
    rc, out, err = finish(run_entry(pod, pod.plan(sha="0" * 64)))
    check(
        f"pod: files that do not reproduce the recorded plan -> REFUSED serving_config_mismatch, nothing launched ({rc} {out})",
        rc == sp.EXIT_REFUSED
        and out
        == [
            {
                "status": "REFUSED",
                "code": "serving_config_mismatch",
                "outcome": "serving_config_mismatch",
                "deployment_id": DEPLOYMENT,
            }
        ],
    )
    pod = Pod(fx)
    request = pod.request()
    bad_digest = sp.PodPlan(
        request=request,
        artifact=__import__("dataclasses").replace(
            pod.artifact, registry_weights_digest="sha256:" + "0" * 64
        ),
        declaration=pod.declaration,
        serving_config_sha256=pod.plan().serving_config_sha256,
        front_port=pod.front_port,
        engine_port=pod.engine_port,
        deployment_id=DEPLOYMENT,
    )
    rc, out, err = finish(run_entry(pod, bad_digest))
    check(
        f"pod: mounted weights not matching the registry -> REFUSED artifact_digest_mismatch ({rc} {out})",
        rc == sp.EXIT_REFUSED and out[-1]["code"] == "artifact_digest_mismatch",
    )
    pod = Pod(fx)
    rc, out, err = finish(run_entry(pod, pod.plan(), key=None))
    check(
        f"pod: no key from the Secret -> REFUSED authentication_required ({rc} {out})",
        rc == sp.EXIT_REFUSED and out[-1]["code"] == "authentication_required",
    )
    pod = Pod(fx)
    written = Path(fx.base) / f"termination-{uuid.uuid4().hex[:6]}"
    rc, out, err = finish(run_entry(pod, pod.plan(), mode="no_auth", termination_log=written))
    check(
        f"pod: an engine that serves without the key -> FAILED authentication_not_enforced ({rc} {out})",
        rc == sp.EXIT_FAILED and out[-1]["code"] == "authentication_not_enforced",
    )
    check(
        "pod: the process leaves its printed final answer as the termination message",
        written.exists() and json.loads(written.read_text()) == out[-1],
    )

    # the stand-in is unreachable from production: no production source names it or imports
    # anything from tests/, and the production command has no mode / launcher selector at all
    tracked = subprocess.run(
        ["git", "ls-files", "workers", "apps", "packages"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    production = [
        name
        for name in tracked
        if name.endswith(".py")
        and re.search(
            r"stand_in|ftf_1003_pod|^\s*(from|import)\s+tests\b",
            (ROOT / name).read_text(encoding="utf-8"),
            re.M,
        )
    ]
    check(
        f"production: no tracked source names the stand-in or imports tests/ ({production})",
        bool(tracked) and production == [],
    )
    errors = __import__("io").StringIO()
    with (
        contextlib.redirect_stdout(__import__("io").StringIO()),
        contextlib.redirect_stderr(errors),
    ):
        try:
            rc = cli.main(
                ["serving", "pod", *sp.plan_arguments(Pod(fx).plan()), "--mode", "serve"], {}
            )
        except SystemExit as exc:
            rc = int(exc.code or 0)
    check(
        f"cli: the production serving pod has no --mode selector -> usage ({rc} {errors.getvalue()[-120:]!r})",
        rc == cli.EXIT_USAGE and "unrecognized arguments: --mode serve" in errors.getvalue(),
    )

    # the production command writes its final answer as the termination message: a refusal it
    # reaches with no key (before any engine) is recorded through the production writer
    finals: list[dict[str, Any]] = []
    with (
        mock.patch.object(
            sp, "write_termination_message", lambda document: finals.append(dict(document))
        ),
        contextlib.redirect_stdout(__import__("io").StringIO()) as printed,
    ):
        rc = cli.main(["serving", "pod", *sp.plan_arguments(Pod(fx).plan())], {})
    answers = [json.loads(line) for line in printed.getvalue().splitlines() if line.startswith("{")]
    check(
        f"cli: the production pod writes its final answer as the termination message ({finals})",
        rc == sp.EXIT_REFUSED
        and finals == answers[-1:]
        and finals[0]["code"] == "authentication_required",
    )

    # the production command's own usage refusal (its identity refusal runs in the kind proof)
    with contextlib.redirect_stdout(__import__("io").StringIO()) as captured:
        rc = cli.main(["serving", "pod", "--plan-part", "{", "--plan-part", "}"], {})
    check(
        f"cli: serving pod with a malformed plan -> usage ({rc})",
        rc == cli.EXIT_USAGE and "USAGE_ERROR" in captured.getvalue(),
    )


def health_burst(fx: Any) -> None:
    """A burst of /health/ready calls is answered from the last bounded-cadence probe: no engine
    request of any kind beyond the probe's own cadence; stale answers turn not-ready."""
    entry = _load_entry()
    pod = Pod(fx)
    plan = pod.plan()
    engine_requests: list[str] = []

    def counted(method: str, url: str, **kwargs: Any) -> tuple[int, bytes]:
        engine_requests.append(url)
        return vc._http(method, url, **kwargs)

    stop = threading.Event()
    run_dir = Path(pod.fx.base) / f"burst-{uuid.uuid4().hex[:6]}"
    result: list[int] = []
    runner = threading.Thread(
        target=lambda: result.append(
            sp.run_pod(
                plan,
                api_key="sk-pod-key",
                validate=lambda compiled: None,
                launch=entry.stand_in_launcher("serve"),
                probe=vc.HttpEngineProbe(counted),
                stop=stop,
                run_dir=run_dir,
                events=lambda event: None,
                emit=lambda document: None,
                final=lambda document: None,
                probe_interval_s=4.0,
                startup_timeout_s=30.0,
                stop_grace_s=2.0,
            )
        ),
        daemon=True,
    )
    runner.start()
    try:
        ready = wait_ready(pod.front_port)
        check("burst: the pod is ready", ready)
        before = len(engine_requests)
        began = time.monotonic()
        answers = [get(pod.front_port, "/health/ready") for _ in range(300)]
        elapsed = time.monotonic() - began
        after = len(engine_requests)
        per_probe = 5  # engine /health, /v1/models x2, one inference, its own check
        cadence = per_probe * (int(elapsed / 4.0) + 1)
        check(
            f"burst: 300 /health/ready answers, all 200 status-only ({set(answers)})",
            all(a == (200, b'{"status": "ok"}') for a in answers),
        )
        check(
            f"burst: no engine request beyond the probe's own cadence ({after - before} in {elapsed:.1f}s, cadence bound {cadence})",
            after - before <= cadence,
        )
    finally:
        stop.set()
        runner.join(30)
    check(f"burst: the pod stopped cleanly ({result})", result == [sp.EXIT_STOPPED])


def pod_boundaries(fx: Any) -> None:
    """The production launcher, the argv re-check, and the two clock boundaries, each pinned."""
    import types

    # (a) launch_pinned_engine: the pinned command with the compiled argv, the given environment
    # and directory, stdin never inherited, its own session/process group, the log in cwd
    run_dir = Path(fx.base) / f"launch-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir()
    script = (
        "import json, os, sys; print(json.dumps({'argv': sys.argv[1:], "
        "'devnull': os.path.samestat(os.fstat(0), os.stat(os.devnull)), "
        "'session': os.getsid(0) == os.getpid(), 'group': os.getpgrp() == os.getpid(), "
        "'cwd': os.getcwd(), 'marker': os.environ.get('SOVRA_LAUNCH_MARKER'), "
        "'home': os.environ.get('HOME')}))"
    )
    saved_stdin = os.dup(0)
    read_end, write_end = os.pipe()
    os.dup2(read_end, 0)  # a stdin the launcher must NOT pass on to the engine
    try:
        with (
            mock.patch.object(sp, "ENGINE_PYTHON", Path(sys.executable)),
            mock.patch.object(sp, "ENGINE_MODULE", ("-c", script)),
        ):
            process = sp.launch_pinned_engine(
                ("--port", "8000"), {"SOVRA_LAUNCH_MARKER": "m1"}, run_dir
            )
    finally:
        os.dup2(saved_stdin, 0)
        for fd in (saved_stdin, read_end, write_end):
            os.close(fd)
    launched = isinstance(process, subprocess.Popen)
    if launched:
        process.wait(30)
    try:
        record = json.loads((run_dir / "engine.log").read_text())
    except (OSError, ValueError):
        record = {}
    check(
        f"launcher: a Popen of the pinned command, stdin /dev/null, its own session and group, the given env/cwd, output in engine.log ({process!r} {record})",
        launched
        and record
        == {
            "argv": ["--port", "8000"],
            "devnull": True,
            "session": True,
            "group": True,
            "cwd": str(run_dir),
            "marker": "m1",
            "home": None,
        },
    )

    # (b) the verified compile's argv is re-checked after the identity check, before any launch
    pod = Pod(fx)
    checked: list[Any] = []

    def refusing(argv: Any, declaration: Any) -> None:
        checked.append((argv, declaration))
        raise sc.VllmServingConfigError("serving_value_invalid", "test_argv", state=sc.STATE_FAILED)

    launches: list[Any] = []
    documents: list[Any] = []

    def never(argv: Any, env: Any, cwd: Path) -> Any:
        launches.append(argv)
        raise OSError("an argv the re-check refuses is never launched")

    with mock.patch.object(sp, "check_vllm_arguments", refusing):
        rc = sp.run_pod(
            pod.plan(),
            api_key="sk-pod-key",
            validate=lambda compiled: None,
            final=lambda document: None,
            launch=never,
            probe=ScriptedProbe(),
            stop=threading.Event(),
            run_dir=Path(pod.fx.base) / f"argv-{uuid.uuid4().hex[:6]}",
            events=lambda event: None,
            emit=documents.append,
        )
    last = documents[-1] if documents else {}
    check(
        f"pod: the argv re-check refuses -> REFUSED serving_value_invalid, nothing launched ({rc} {last} {len(checked)} {launches})",
        rc == sp.EXIT_REFUSED
        and (last.get("status"), last.get("code")) == ("REFUSED", "serving_value_invalid")
        and len(checked) == 1
        and checked[0][1] == pod.plan().declaration
        and launches == [],
    )

    # (c) _supervise: still starting exactly AT the startup timeout, timed out just past it
    ticks = iter([0.0, 30.0, 30.5])
    probes: list[str] = []

    class NotReady:
        def probe(self, endpoint: str, served: str, key: str, engine: str | None = None) -> Any:
            probes.append(endpoint)
            if len(probes) > 8:
                raise StopIteration  # a supervisor that never reads the clock: fail, never hang
            return vc.ProbeResult(False, "engine_health_unavailable")

    never_stopped = types.SimpleNamespace(is_set=lambda: False, wait=lambda seconds: False)
    try:
        code = sp._supervise(
            pod.plan(),
            types.SimpleNamespace(poll=lambda: None),
            "served",
            "sk-pod-key",
            NotReady(),
            sp._State(),
            never_stopped,
            lambda: next(ticks),
            30.0,
            1.0,
        )
    except StopIteration:
        code = "clock_exhausted"
    check(
        f"supervise: not timed out at exactly startup_timeout_s, timed out past it ({code} after {len(probes)} probes)",
        code == "startup_timeout" and len(probes) == 2,
    )

    # (d) /health/ready: fresh up to and including the readiness window, stale past it
    entry = _load_entry()
    pod = Pod(fx)
    interval = 1000.0  # one probe, then the supervisor waits on `stop`
    window = vc.readiness_window_s(interval)
    base = 64.0
    now: list[float | None] = [base]
    stop = threading.Event()
    result: list[int] = []
    runner = threading.Thread(
        target=lambda: result.append(
            sp.run_pod(
                pod.plan(),
                api_key="sk-pod-key",
                validate=lambda compiled: None,
                launch=entry.stand_in_launcher("serve"),
                probe=ScriptedProbe(),
                stop=stop,
                run_dir=Path(pod.fx.base) / f"window-{uuid.uuid4().hex[:6]}",
                events=lambda event: None,
                emit=lambda document: None,
                final=lambda document: None,
                clock=lambda: time.monotonic() if now[0] is None else now[0],
                probe_interval_s=interval,
                startup_timeout_s=30.0,
                stop_grace_s=2.0,
            )
        ),
        daemon=True,
    )
    runner.start()
    try:
        ready = wait_ready(pod.front_port)
        now[0] = base + window
        at_window = get(pod.front_port, "/health/ready")[0]
        now[0] = base + window + 0.5
        past_window = get(pod.front_port, "/health/ready")[0]
        check(
            f"health window: ready, still 200 at exactly the window, 503 past it ({ready} {at_window} {past_window})",
            ready and (base + window) - base == window and (at_window, past_window) == (200, 503),
        )
    finally:
        now[0] = None
        stop.set()
        runner.join(30)
    check(f"health window: the pod stopped cleanly ({result})", result == [sp.EXIT_STOPPED])

    # (e) FTF-1006-P2b-A2-F1: the supervisor's budget is what is left of the plan's absolute
    # deadline on the pod's UTC clock; the runner's own relative timeout only without one; less
    # than the floor left (or a deadline already past) ends the pod before any engine launch
    wall = 1_800_000_000.0
    floor = sp.POD_STARTUP_FLOOR_S
    for label, planned, want, code in (
        ("the rest of the plan's deadline", wall + 45.5, 45.5, None),
        ("exactly the floor left", wall + floor, floor, None),
        ("no planned deadline: the runner's own", None, 30.0, None),
        ("less than the floor left", wall + floor - 0.5, None, "startup_deadline_exhausted"),
        ("a deadline already past", wall - 10.0, None, "startup_deadline_exhausted"),
    ):
        seen: list[float] = []
        answers: list[Any] = []
        engine_starts: list[Any] = []

        def supervised(*args: Any, _seen: list[float] = seen) -> None:
            _seen.append(args[8])
            return None  # stopped

        def launching(argv: Any, env: Any, cwd: Path, _l: list[Any] = engine_starts) -> Any:
            _l.append(argv)
            return entry.stand_in_launcher("serve")(argv, env, cwd)

        with mock.patch.object(sp, "_supervise", supervised):
            rc = sp.run_pod(
                dataclasses.replace(Pod(fx).plan(), startup_deadline_utc=planned),
                api_key="sk-pod-key",
                validate=lambda compiled: None,
                launch=launching,
                probe=ScriptedProbe(),
                stop=threading.Event(),
                run_dir=Path(pod.fx.base) / f"deadline-{uuid.uuid4().hex[:6]}",
                events=lambda event: None,
                emit=answers.append,
                final=lambda document: None,
                startup_timeout_s=30.0,
                stop_grace_s=2.0,
                wall_clock=lambda: wall,
            )
        last = answers[-1] if answers else {}
        if code is None:
            check(
                f"supervise: {label} ({seen} {rc})",
                seen == [want] and rc == sp.EXIT_STOPPED and len(engine_starts) == 1,
            )
        else:
            check(
                f"pod: {label} -> FAILED {code}, no engine engine_starts ({rc} {last} {engine_starts})",
                rc == sp.EXIT_FAILED
                and (last.get("status"), last.get("code")) == ("FAILED", code)
                and engine_starts == []
                and seen == [],
            )
    check(
        "pod outcome: startup_deadline_exhausted is a code the controller accepts from a pod",
        "startup_deadline_exhausted" in sp.POD_OUTCOME_CODES,
    )
    check(
        "pod runner: its probe interval and stop grace defaults are the constants the controller "
        "derives the pod's deadline from",
        inspect.signature(sp.run_pod).parameters["probe_interval_s"].default
        == sp.POD_PROBE_INTERVAL_S
        == 5.0
        and inspect.signature(sp.run_pod).parameters["stop_grace_s"].default
        == sp.POD_STOP_GRACE_S
        == 30.0,
    )


class ScriptedProbe:
    """The pod's authenticated probe, scripted: `ok`, `fail`, or `stall` (blocks until released)."""

    def __init__(self, delay: float = 0.0) -> None:
        self.mode = "ok"
        self.delay = delay  # a slow but healthy probe
        self.release = threading.Event()
        self.stalled = threading.Event()
        self.answered = threading.Event()

    def probe(self, endpoint: str, served: str, key: str, engine: str | None = None) -> Any:
        time.sleep(self.delay)
        if self.mode == "stall":
            self.stalled.set()
            self.release.wait(30)
        result = (
            vc.ProbeResult(False, "engine_health_unavailable")
            if self.mode == "fail"
            else vc.ProbeResult(True, "ready")
        )
        self.answered.set()
        return result


def run_in_thread(
    fx: Any, probe: Any, interval: float, mode: str = "serve"
) -> tuple[Any, threading.Thread, list, list]:
    entry = _load_entry()
    pod = Pod(fx)
    launched: list = []
    launch = entry.stand_in_launcher(mode)

    def recording(argv: Any, env: Any, cwd: Path) -> Any:
        launched.append(launch(argv, env, cwd))
        return launched[-1]

    stop, result = threading.Event(), []
    documents: list[Any] = []
    run_dir = Path(pod.fx.base) / f"track-{uuid.uuid4().hex[:6]}"
    runner = threading.Thread(
        target=lambda: result.append(
            sp.run_pod(
                pod.plan(),
                api_key="sk-pod-key",
                validate=lambda compiled: None,
                launch=recording,
                probe=probe,
                stop=stop,
                run_dir=run_dir,
                events=lambda event: None,
                emit=documents.append,
                final=lambda document: None,
                probe_interval_s=interval,
                startup_timeout_s=30.0,
                stop_grace_s=2.0,
            )
        ),
        daemon=True,
    )
    runner.stop = stop  # type: ignore[attr-defined]
    runner.run_dir = run_dir  # type: ignore[attr-defined]
    runner.documents = documents  # type: ignore[attr-defined]
    runner.start()
    return pod, runner, launched, result


def until(predicate: Any, timeout: float) -> float | None:
    began = time.monotonic()
    while time.monotonic() - began < timeout:
        if predicate():
            return time.monotonic() - began
        time.sleep(0.05)
    return None


def readiness_tracking(fx: Any) -> None:
    """/health/ready stays fresh for one whole probe round (`readiness_window_s`: the interval
    plus the probe's own bound) -- a slow but healthy probe never lapses it -- and leaves 200 when
    the probe fails (within one interval), when the probe stalls past the window, and at once
    when the engine process dies. The per-request bound is patched to 1 s so the window is short
    enough to measure (2 s + 4 x 1 s = 6 s; 0.5 s + 4 s = 4.5 s for the slow probe)."""

    with mock.patch.object(vc, "_PROBE_TIMEOUT_S", 1.0):
        # a healthy probe that takes 3 x the interval: ready on every read (the old 2 x interval
        # window lapsed between probes)
        probe = ScriptedProbe(delay=1.5)
        pod, runner, launched, result = run_in_thread(fx, probe, 0.5)
        try:
            check("slow probe: ready", wait_ready(pod.front_port, timeout=60))
            reads = []
            for _ in range(40):  # 4 s: two probe rounds of 2 s (0.5 s wait + 1.5 s probe)
                reads.append(get(pod.front_port, "/health/ready")[0])
                time.sleep(0.1)
            check(
                f"slow probe: a healthy engine whose probe takes 3 x the interval stays ready on every read ({reads.count(503)} of {len(reads)} not ready)",
                reads.count(200) == len(reads),
            )
        finally:
            runner.stop.set()  # type: ignore[attr-defined]
            runner.join(30)

        probe = ScriptedProbe()
        # interval 2 s, window 6 s: a failed probe answers within one interval (<= 3.2 s with
        # slack), freshness alone only after the window (6 s), so the two are told apart
        pod, runner, launched, result = run_in_thread(fx, probe, 2.0)
        try:
            check("tracking: ready", wait_ready(pod.front_port))
            # switch just after a passing answer: the failing probe then comes one interval later
            probe.answered.clear()
            probe.answered.wait(10)
            probe.mode = "fail"
            took = until(lambda: get(pod.front_port, "/health/ready")[0] == 503, 9)
            check(
                f"tracking: a failing probe -> 503 within one interval ({took})",
                took is not None and took <= 3.2,
            )
            probe.mode = "ok"
            took = until(lambda: get(pod.front_port, "/health/ready")[0] == 200, 9)
            check(f"tracking: the probe passes again -> 200 ({took})", took is not None)
            probe.mode = "stall"
            check("tracking: the probe is stalled", probe.stalled.wait(5))
            took = until(lambda: get(pod.front_port, "/health/ready")[0] == 503, 12)
            check(
                f"tracking: a stalled probe -> 503 once its last answer is older than the window ({took}), the probe still blocked",
                took is not None and took <= 5.5 and not probe.release.is_set(),
            )
            probe.mode = "ok"
            probe.release.set()
        finally:
            probe.release.set()
            runner.stop.set()  # type: ignore[attr-defined]
            runner.join(30)
        check(f"tracking: stopped cleanly ({result})", result == [sp.EXIT_STOPPED])

    probe = ScriptedProbe()
    # interval 10 s: the supervisor only notices the exit at its next loop; /health must not wait
    pod, runner, launched, result = run_in_thread(fx, probe, 10.0)
    try:
        check("engine death: ready", wait_ready(pod.front_port))
        launched[-1].kill()
        took = until(lambda: get(pod.front_port, "/health/ready")[0] == 503, 2)
        check(
            f"engine death: /health/ready 503 at once, before the next probe ({took})",
            took is not None and took < 3.0,
        )
        runner.join(20)  # the supervisor notices the exit at its next loop and ends the pod
    finally:
        runner.stop.set()  # type: ignore[attr-defined]
        runner.join(30)
    check(f"engine death: the pod ends FAILED ({result})", result == [sp.EXIT_FAILED])


def pod_group_termination(fx: Any) -> None:
    """The pod ends its engine's WHOLE process group (FTF-1003-P2-F1's rule, shared
    `stop_process_group`): a same-group worker that outlives its leader, or ignores TERM, is
    ended before the pod reports the engine gone."""

    def workers_of(runner: Any) -> list[int]:
        record = Path(runner.run_dir) / "stand-in-record.json"
        for _ in range(100):
            try:
                found = json.loads(record.read_text()).get("workers")
            except (OSError, ValueError):
                found = None
            if found:
                return list(found)
            time.sleep(0.05)
        return []

    def running(pid: int) -> bool:
        return vc.process_start_time(pid) is not None

    for mode, label, expected in (
        ("orphan_exit", "the leader exits, a same-group worker runs", sp.EXIT_FAILED),
        ("worker_ignores_term", "a stop, a same-group worker ignores TERM", sp.EXIT_STOPPED),
    ):
        probe = ScriptedProbe()
        pod, runner, launched, result = run_in_thread(fx, probe, 0.2, mode=mode)
        workers = workers_of(runner)
        if mode == "worker_ignores_term":
            check(f"pod group: {label}: ready", wait_ready(pod.front_port))
            runner.stop.set()  # type: ignore[attr-defined]
        runner.join(40)
        time.sleep(0.2)
        alive = [w for w in workers if running(w)]
        check(
            f"pod group: {label} -> the worker is ended before the pod finishes ({result} workers={workers} alive={alive})",
            result == [expected] and bool(workers) and not alive,
        )
        for pid in alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def pod_fail_closed(fx: Any) -> None:
    """The pod's two fail-closed branches, pinned without a cluster: (a) the installed engine's
    identity check refuses -> the typed BLOCKED / REFUSED outcome, nothing launched; (b) the
    engine's group cannot be verified gone after a stop -> FAILED termination_unverified, never
    TERMINATED with exit 0."""

    for state, status in (
        (sc.STATE_BLOCKED, "BLOCKED"),
        (sc.STATE_FAILED, "REFUSED"),
        (sc.STATE_BLOCKED.title() + " ", "REFUSED"),  # only the exact blocked state is BLOCKED
    ):
        pod = Pod(fx)
        launched: list[Any] = []
        documents: list[Any] = []
        logged: list[Any] = []

        def refuse(compiled: Any, state: str = state) -> None:
            raise sc.VllmServingConfigError("vllm_engine_not_installed", "test", state=state)

        def never(argv: Any, env: Any, cwd: Path, launched: list[Any] = launched) -> Any:
            launched.append(argv)
            raise OSError("a refused engine is never launched")

        finals: list[Any] = []
        rc = sp.run_pod(
            pod.plan(),
            api_key="sk-pod-key",
            validate=refuse,
            final=finals.append,
            launch=never,
            probe=ScriptedProbe(),
            stop=threading.Event(),
            run_dir=Path(pod.fx.base) / f"refuse-{uuid.uuid4().hex[:6]}",
            events=logged.append,
            emit=documents.append,
        )
        last = documents[-1] if documents else {}
        check(
            f"pod: the refusal is logged once, as an error with its code ({[e.fields for e in logged]})",
            [(e.kind, e.fields.get("level"), e.fields.get("message_code")) for e in logged]
            == [("log", "error", "vllm_engine_not_installed")],
        )
        check(
            f"pod: the engine identity check refuses ({state}) -> {status} vllm_engine_not_installed, nothing launched ({rc} {last} {launched})",
            rc == sp.EXIT_REFUSED
            and last.get("status") == status
            and last.get("code") == "vllm_engine_not_installed"
            and launched == [],
        )
        check(
            f"pod: the termination message is exactly the printed final answer, content-free ({finals})",
            finals == [last]
            and set(last) == {"status", "deployment_id", "code", "outcome"}
            and "sk-pod-key" not in json.dumps(finals),
        )

    # the engine's own start time cannot be read: its group could never be verified -> killed
    pod = Pod(fx)
    started: list[Any] = []
    documents = []
    launch = _load_entry().stand_in_launcher("serve")

    def recording(argv: Any, env: Any, cwd: Path) -> Any:
        started.append(launch(argv, env, cwd))
        return started[-1]

    bounded = threading.Event()
    limit = threading.Timer(20.0, bounded.set)  # a pod that serves instead: fail, never hang
    limit.daemon = True
    limit.start()
    with mock.patch.object(sp, "process_start_time", lambda pid: None):
        rc = sp.run_pod(
            pod.plan(),
            api_key="sk-pod-key",
            validate=lambda compiled: None,
            final=lambda document: None,
            launch=recording,
            probe=ScriptedProbe(),
            stop=bounded,
            run_dir=Path(pod.fx.base) / f"nostart-{uuid.uuid4().hex[:6]}",
            events=lambda event: None,
            emit=documents.append,
        )
    last = documents[-1] if documents else {}
    check(
        f"pod: an engine whose start time cannot be read -> FAILED engine_exited, the engine killed ({rc} {last})",
        rc == sp.EXIT_FAILED
        and (last.get("status"), last.get("code")) == ("FAILED", "engine_exited")
        and len(started) == 1
        and started[0].poll() is not None,
    )
    limit.cancel()
    for process in started:
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)

    # the production launcher keeps the engine's stderr in the engine log (the log head is the
    # controller's fallback for why a pod ended)
    log_dir = Path(fx.base) / f"launch-{uuid.uuid4().hex[:6]}"
    log_dir.mkdir()
    with (
        mock.patch.object(sp, "ENGINE_PYTHON", Path(sys.executable)),
        mock.patch.object(sp, "ENGINE_MODULE", ("-c",)),
    ):
        engine = sp.launch_pinned_engine(
            ["import sys; sys.stdout.write('on-out '); sys.stderr.write('on-err')"], {}, log_dir
        )
        engine.wait(30)
    written = (log_dir / "engine.log").read_text()
    check(
        f"pod: the production launcher writes the engine's stdout AND stderr to engine.log ({written!r})",
        "on-out" in written and "on-err" in written,
    )

    probe = ScriptedProbe()
    with mock.patch.object(sp, "stop_process_group", lambda *a, **k: False):
        pod, runner, launched, result = run_in_thread(fx, probe, 0.2)
        try:
            check("pod: unverifiable stop: ready", wait_ready(pod.front_port))
            runner.stop.set()  # type: ignore[attr-defined]
            runner.join(40)
            last = runner.documents[-1] if runner.documents else {}  # type: ignore[attr-defined]
            check(
                f"pod: an engine group not verified gone after a stop -> FAILED termination_unverified ({result} {last})",
                result == [sp.EXIT_FAILED]
                and last.get("status") == "FAILED"
                and last.get("code") == "termination_unverified",
            )
        finally:
            for process in launched:
                with contextlib.suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)


def termination_message_writer(fx: Any) -> None:
    """The production writer: the final answer as JSON at the termination-message path; never
    more than Kubernetes keeps (4096 bytes), never an exception out of the pod's last step."""
    target = Path(fx.base) / f"termination-{uuid.uuid4().hex[:6]}"
    answer = {"status": "FAILED", "deployment_id": "d", "code": "x", "outcome": "x"}
    sp.write_termination_message(answer, str(target))
    check(
        "termination message: the answer as JSON at the path",
        json.loads(target.read_text()) == answer,
    )
    # '{"status": "' + n characters + '"}' is n + 14 bytes: 4096 is kept, 4097 is not
    at_limit = Path(fx.base) / f"termination-4096-{uuid.uuid4().hex[:6]}"
    sp.write_termination_message({"status": "x" * 4082}, str(at_limit))
    check(
        "termination message: exactly 4096 bytes is written",
        at_limit.exists() and len(at_limit.read_bytes()) == 4096,
    )
    oversized = Path(fx.base) / f"termination-big-{uuid.uuid4().hex[:6]}"
    sp.write_termination_message({"status": "x" * 4083}, str(oversized))
    check("termination message: over 4096 bytes is never written", not oversized.exists())
    sp.write_termination_message(answer, str(Path(fx.base) / "missing-dir" / "t"))
    check(
        "termination message: the default path is Kubernetes' own",
        sp.TERMINATION_MESSAGE_PATH == "/dev/termination-log"
        and sp.TERMINATION_MESSAGE_MAX_BYTES == 4096,
    )
    check(
        "termination message: every literal code the pod ends with is in the closed set",
        {
            "authentication_required",
            "serving_config_mismatch",
            "engine_launch_failed",
            "engine_exited",
            "termination_unverified",
            "startup_timeout",
            "authentication_not_enforced",
        }
        <= sp.POD_OUTCOME_CODES
        and "TERMINATED" not in sp.POD_OUTCOME_CODES
        and "ready" not in sp.POD_OUTCOME_CODES,
    )


def pod_codes_closed() -> None:
    """Every literal code the pod can end with -- run_pod's own endings, _supervise's returns and
    the engine probe's unsafe failures, the only ones that end it -- is in the closed set the controller accepts, so
    a new ending is never silently read as engine_exited."""
    pod_source = Path(sp.__file__).read_text(encoding="utf-8")
    probe_source = Path(vc.__file__).read_text(encoding="utf-8")
    ended = (
        set(re.findall(r'end\(\s*"[A-Z]+",\s*"([a-z_]+)"', pod_source))
        | set(re.findall(r'return "([a-z_]+)"', pod_source))
        | set(re.findall(r'ProbeResult\(\s*False,\s*"([a-z_]+)",\s*unsafe=True', probe_source))
    )
    # FTF-1006-P2b-A2 (Law 15): a startup that never gets ready ends with
    # `startup_failure_code(probe)` -- `startup_timeout`, or a tool deployment's round-trip code
    if "return startup_failure_code(probe)" in pod_source:
        from workers.deploy.adapters.vllm_adapter import tool_call_compatibility_validation as tcv

        ended |= {"startup_timeout"} | set(tcv.READINESS_CODES)
    check(
        f"termination message: every code the pod ends with is in the closed set ({sorted(ended)})",
        {"startup_timeout", "authentication_not_enforced", "termination_unverified"} <= ended
        and ended <= sp.POD_OUTCOME_CODES,
    )


def _load_entry() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("ftf1003_pod_entry_for_burst", ENTRY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    manifest_suite()
    fx = p1.Fixture()
    try:
        plan_suite(fx)
        pod_suite(fx)
        health_burst(fx)
        readiness_tracking(fx)
        pod_group_termination(fx)
        pod_fail_closed(fx)
        pod_boundaries(fx)
        termination_message_writer(fx)
        pod_codes_closed()
    finally:
        fx.close()
    failures = FAILURES + p1.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
