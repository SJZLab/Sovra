#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr,arg-type,assignment,no-untyped-def,no-untyped-call"
# ruff: noqa: E501
"""FTF-1003-P4 -- BYOC serving on a REAL kind + Calico cluster.

Built like FTF-0804's integration (FTF-0902's Calico bootstrap, FTF-0805's restricted namespace,
FTF-0804's backends: Postgres migrated to head and an OpenBao dev server holding the job identity
key), plus a local registry so the test image is referenced by digest as admission requires.

The test image holds this repository's worker code, the fixture weights (copied onto a
ReadWriteOnce claim by a writer pod) and two entries:
  * the PRODUCTION `python -m workers.deploy serving pod` -- it has no pinned engine in this image,
    so it must refuse (the identity check's typed code): the Job fails, the record ends failed with that
    code, never ready;
  * the TEST-ONLY tests/tasks/ftf_1003_pod_stand_in.py -- the production pod runner with the
    stand-in engine injected -- passed to the controller as its `pod_entry` by this test only.

  serve      the controller (real provider, real store, real kubectl) starts the Job behind
             admission; the record becomes ready only once the kubelet's probe of the pod's own
             /health/ready passes; ClusterIP Service, isolation + declared-client policies exist
  network    from the declared client pod: /health/ready 200, /v1/models 401 without the key and
             200 with it, an engine admin path 404; from an undeclared pod: no connection
  stop       Job, pods, Service, policies verified gone; the lease released in Postgres
  deadline   max serving duration 60 s: Kubernetes fails the Job; the record ends failed
             serving_duration_elapsed, then terminated; objects gone; lease released
  identity   the production entry through the CLI (`serving start`, SOVRA_SERVING_PROVIDER=
             byoc_kubernetes): FAILED with the identity check's typed refusal (this image has no
             engine lock: component_lock_mismatch), record never ready, lease released

Requires Docker, kind, kubectl, the OpenBao binary (as FTF-0804's job) and SOVRA_DATABASE_URL /
SOVRA_APP_DB_PASSWORD. Run: `uv run python3 tests/integration/test_ftf_1003_p4_byoc_serving.py`
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


npt = _load("ftf0902_for_1003p4", "tests/integration/test_ftf_0902_network_policy_enforcement.py")
psi = _load("ftf0805_for_1003p4", "tests/integration/test_ftf_0805_provisioning_security.py")
b804 = _load("ftf0804_for_1003p4i", "tests/integration/test_ftf_0804_byoc_kubernetes.py")
p2i = _load("ftf1003p2i_for_p4", "tests/integration/test_ftf_1003_p2_serving.py")
p1 = _load("ftf1003p1_for_p4i", "tests/tasks/test_ftf_1003_p1.py")

CLUSTER = "sovra-serving"
CONTEXT = f"kind-{CLUSTER}"
NS = psi.NS
CLIENT_NS = "agents"
REGISTRY = "sovra-kind-registry"
REGISTRY_IMAGE = "registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
BASE_IMAGE = "python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
# the default environment's locked versions (uv.lock) of the one package the pod code imports
SQLALCHEMY = ("sqlalchemy==2.0.54", "greenlet==3.5.6", "typing-extensions==4.16.0")
KEY = "sk-byoc-" + secrets.token_hex(12)
STAND_IN_ENTRY = ("python", "tests/tasks/ftf_1003_pod_stand_in.py")
# the installed-engine identity check's refusals: this image carries neither the engine's lock nor
# its environment, so the production entry stops at the first of them (component_lock_mismatch)
IDENTITY_REFUSALS = (
    "component_lock_mismatch",
    "vllm_engine_not_installed",
    "vllm_version_mismatch",
)
FAILURES: list[str] = []


def check(case: str, description: str, ok: object, detail: object = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {case}: {description}", flush=True)
    if not ok:
        FAILURES.append(f"{case}: {description} {str(detail)[:500]}")


def sh(
    *args: str, check_rc: bool = True, timeout: float = 600, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, input=stdin)
    if check_rc and done.returncode != 0:
        raise RuntimeError(f"{' '.join(args)[:200]}: {done.stderr[-1500:]}")
    return done


def k(
    *args: str, check_rc: bool = True, timeout: float = 300, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return sh(
        "kubectl", "--context", CONTEXT, *args, check_rc=check_rc, timeout=timeout, stdin=stdin
    )


# -- the cluster, with a local registry ----------------------------------------------------------


def create_cluster() -> None:
    sh("docker", "rm", "-f", REGISTRY, check_rc=False)
    sh(
        "docker",
        "run",
        "-d",
        "--restart=always",
        "-p",
        "127.0.0.1:5001:5000",
        "--name",
        REGISTRY,
        REGISTRY_IMAGE,
    )
    config = Path(tempfile.mkdtemp()) / "kind.yaml"
    config.write_text(
        npt.kind_cluster_config(node_image=npt.NODE_IMAGE_ENFORCING, disable_default_cni=True)
        + 'containerdConfigPatches:\n- |-\n  [plugins."io.containerd.grpc.v1.cri".registry]\n    config_path = "/etc/containerd/certs.d"\n'
    )
    sh("kind", "create", "cluster", "--name", CLUSTER, "--config", str(config), timeout=600)
    for node in sh("kind", "get", "nodes", "--name", CLUSTER).stdout.split():
        sh("docker", "exec", node, "mkdir", "-p", "/etc/containerd/certs.d/localhost:5001")
        sh(
            "docker",
            "exec",
            "-i",
            node,
            "sh",
            "-c",
            "cat > /etc/containerd/certs.d/localhost:5001/hosts.toml",
            stdin=f'[host."http://{REGISTRY}:5000"]\n',
        )
    sh("docker", "network", "connect", "kind", REGISTRY, check_rc=False)
    npt.kubectl(CLUSTER, "apply", "-f", npt.CALICO_MANIFEST_URL, timeout=120)
    npt.wait_for_rollout(CLUSTER, "kube-system", "daemonset/calico-node", timeout=300)
    npt.wait_for_node_ready(CLUSTER, timeout=180)
    npt.wait_for_rollout(CLUSTER, "kube-system", "deployment/coredns", timeout=120)


def build_image(fx: Any) -> str:
    """The test image in a clean build context (no virtualenvs), pushed; its digest reference."""
    context = Path(tempfile.mkdtemp(prefix="ftf1003p4-image-"))
    skip = shutil.ignore_patterns(".venv", "__pycache__", "*.pyc", "vllm_engine")
    shutil.copytree(ROOT / "workers", context / "workers", ignore=skip)
    shutil.copytree(ROOT / "packages", context / "packages", ignore=skip)
    shutil.copytree(ROOT / "apps" / "api" / "app", context / "apps" / "api" / "app", ignore=skip)
    (context / "tests" / "tasks").mkdir(parents=True)
    for name in ("ftf_1003_stand_in_engine.py", "ftf_1003_pod_stand_in.py"):
        shutil.copy(ROOT / "tests" / "tasks" / name, context / "tests" / "tasks" / name)
    shutil.copytree(fx.root, context / "fixture")
    # the image's one third-party package, as wheels fetched here for its Python and platform, then
    # installed offline in the build (no network inside the build, the exact locked version)
    sh(
        "uvx",
        "pip",
        "download",
        "--quiet",
        "--only-binary=:all:",
        "--python-version",
        "3.13",
        "--platform",
        "manylinux_2_28_x86_64",
        "--platform",
        "manylinux_2_17_x86_64",
        "--implementation",
        "cp",
        "-d",
        str(context / "wheels"),
        *SQLALCHEMY,
        timeout=600,
    )
    (context / "Dockerfile").write_text(
        f"FROM {BASE_IMAGE}\n"
        "COPY wheels /wheels\n"
        f"RUN pip install --no-cache-dir --no-index --find-links /wheels {' '.join(SQLALCHEMY)} && rm -rf /wheels\n"
        "WORKDIR /app\n"
        "COPY workers /app/workers\nCOPY packages /app/packages\nCOPY apps /app/apps\nCOPY tests /app/tests\n"
        "COPY fixture /fixture\n"
        "ENV PYTHONPATH=/app:/app/apps/api PYTHONDONTWRITEBYTECODE=1\n"
        "USER 65534\n"
    )
    tag = "localhost:5001/sovra-serving-test:ftf1003"
    sh("docker", "build", "-t", tag, str(context), timeout=900)
    sh("docker", "push", tag, timeout=300)
    digest = sh("docker", "inspect", "--format", "{{index .RepoDigests 0}}", tag).stdout.strip()
    check(
        "image", f"the test image is referenced by digest ({digest})", "@sha256:" in digest, digest
    )
    return digest


RESTRICTED = {
    "runAsNonRoot": True,
    "runAsUser": 65534,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}
SMALL = {
    "requests": {"cpu": "100m", "memory": "64Mi"},
    "limits": {"cpu": "200m", "memory": "128Mi"},
}


def prepare(image: str) -> tuple[str, str]:
    allowed_ip, denied_ip = psi.setup_namespace(CLUSTER)
    k(
        "label",
        "namespace",
        NS,
        f"sovra.io/organization-id={ORG}",
        f"sovra.io/project-id={PROJECT}",
        "--overwrite",
    )
    k("-n", NS, "create", "secret", "generic", "serving-key", f"--from-literal=api-key={KEY}")
    manifests = [
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "sovra-weights", "namespace": NS},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "1Gi"}},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "weights-writer", "namespace": NS},
            "spec": {
                "restartPolicy": "Never",
                "automountServiceAccountToken": False,
                "containers": [
                    {
                        "name": "w",
                        "image": image,
                        "command": [
                            "python",
                            "-c",
                            "import shutil; shutil.copytree('/fixture/models', '/weights/models')",
                        ],
                        "securityContext": RESTRICTED,
                        "resources": SMALL,
                        "volumeMounts": [{"name": "w", "mountPath": "/weights"}],
                    }
                ],
                "volumes": [{"name": "w", "persistentVolumeClaim": {"claimName": "sovra-weights"}}],
            },
        },
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": CLIENT_NS}},
    ]
    for manifest in manifests:
        k("apply", "-f", "-", stdin=json.dumps(manifest))
    for name, labels in (("client", {"app": "support-agent"}), ("intruder", {"app": "other"})):
        k(
            "apply",
            "-f",
            "-",
            stdin=json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "metadata": {"name": name, "namespace": CLIENT_NS, "labels": labels},
                    "spec": {
                        "containers": [
                            {
                                "name": "c",
                                "image": image,
                                "command": ["python", "-c", "import time; time.sleep(100000)"],
                                "resources": SMALL,
                            }
                        ]
                    },
                }
            ),
        )
    k(
        "-n",
        NS,
        "wait",
        "--for=jsonpath={.status.phase}=Succeeded",
        "pod/weights-writer",
        "--timeout=300s",
        timeout=330,
    )
    k("-n", NS, "delete", "pod", "weights-writer", "--wait=true")
    for name in ("client", "intruder"):
        k(
            "-n",
            CLIENT_NS,
            "wait",
            "--for=condition=Ready",
            f"pod/{name}",
            "--timeout=300s",
            timeout=330,
        )
    return f"{allowed_ip}:8080", f"{denied_ip}:8080"


def call_from(pod: str, url: str, key: str | None = None) -> tuple[int, str]:
    code = (
        "import sys, urllib.request, urllib.error\n"
        f"r = urllib.request.Request({url!r})\n"
        + (f"r.add_header('Authorization', 'Bearer {key}')\n" if key else "")
        + "try:\n  print(urllib.request.urlopen(r, timeout=5).status)\n"
        "except urllib.error.HTTPError as e:\n  print(e.code)\n"
        "except Exception as e:\n  print(0)\n"
    )
    done = k("-n", CLIENT_NS, "exec", pod, "--", "python", "-c", code, check_rc=False, timeout=60)
    try:
        return int(done.stdout.strip().splitlines()[-1]), done.stderr
    except (ValueError, IndexError):
        return -1, done.stderr


# -- the deployment ------------------------------------------------------------------------------

ORG = PROJECT = VERSION = ""


def settings(image: str, max_seconds: int = 3600) -> Any:
    from workers.deploy.byoc_serving import ByocServingSettings
    from workers.deploy.byoc_serving_manifests import ClientSelector, ServingPodDeclaration

    return ByocServingSettings(
        image=image,
        engine_port=8000,
        serving=ServingPodDeclaration(
            weights_claim="sovra-weights",
            weights_mount="/weights",
            api_key_secret="serving-key",
            api_key_secret_key="api-key",
            front_port=8100,
            client=ClientSelector(
                {"kubernetes.io/metadata.name": CLIENT_NS}, {"app": "support-agent"}
            ),
        ),
        cpu_millicores=500,
        memory_mib=256,
        ephemeral_storage_mib=256,
        gpu_count=0,
        max_serving_seconds=max_seconds,
        startup_timeout_s=300.0,
        poll_interval_s=3.0,
    )


def controller(env: dict[str, str], cfg: Any, allowed: str, denied: str) -> Any:
    from workers.deploy.byoc_serving import ByocServingController, ServingKubernetesProvider
    from workers.deploy.serving_store_binding import SqlServingStore
    from workers.training import __main__ as training
    from workers.training.byoc_kubernetes_provider import AdmissionPolicy
    from workers.training.device_lease_binding import SqlJobLeaseStore
    from workers.training.provisioning_security_policies import SubprocessKubectl

    org = uuid.UUID(ORG)
    provider = ServingKubernetesProvider(
        serving=cfg.serving,
        kubectl=SubprocessKubectl(CONTEXT),
        organization_id=ORG,
        project_id=PROJECT,
        namespace=NS,
        admission=AdmissionPolicy(
            service_account=psi.SA,
            job_labels=dict(psi.JOB_LABELS),
            probe_image=psi.IMAGE,
            allowed_egress=training._endpoint(allowed),
            denied_egress=training._endpoint(denied),
        ),
        job_leases=SqlJobLeaseStore.from_environment(env, org, request_id="ftf1003p4"),
        identity_key=training._resolve_identity_key(env),
    )
    return ByocServingController(
        organization_id=org,
        settings=cfg,
        store=SqlServingStore.from_environment(env, org, request_id="ftf1003p4"),
        provider=provider,
        namespace=NS,
        pod_entry=STAND_IN_ENTRY,
        emit=lambda event: print(json.dumps(event), flush=True),
    )


def objects_for(lease: str) -> list[str]:
    out = k(
        "-n",
        NS,
        "get",
        "jobs,pods,services,networkpolicies",
        "-l",
        f"sovra.io/lease-id={lease}",
        "-o",
        "name",
        check_rc=False,
    )
    return out.stdout.split()


def lease_released(owner: Any, lease: str) -> bool:
    from sqlalchemy import text

    with owner.connect() as conn:
        state = conn.execute(
            text(
                "SELECT state FROM compute_device_leases WHERE provider = 'byoc_kubernetes' AND resource_id = :r"
            ),
            {"r": lease},
        ).scalar()
    return state == "released"


def serve_and_stop(owner: Any, env: dict[str, str], image: str, allowed: str, denied: str) -> None:
    c = controller(env, settings(image), allowed, denied)
    result = c.start(
        project_id=uuid.UUID(PROJECT),
        model_version_id=uuid.UUID(VERSION),
        deployment_key="byoc-serve",
        serving=dict(p2i.SERVING),
    )
    check(
        "serve",
        f"STARTED once the pod's own /health/ready passes the kubelet probe ({result.to_dict()})",
        result.status == "STARTED",
        result.to_dict(),
    )
    if result.status != "STARTED":
        print(k("-n", NS, "get", "jobs,pods", "-o", "wide", check_rc=False).stdout)
        print(
            k(
                "-n", NS, "logs", "-l", "sovra.io/organization-id", "--tail=50", check_rc=False
            ).stdout
        )
        return
    row = result.deployment
    lease = row.provider_ref
    name = row.endpoint.split(".")[0]
    service = json.loads(k("-n", NS, "get", "service", name, "-o", "json").stdout)
    check(
        "serve",
        "the Service is ClusterIP with no external exposure",
        service["spec"]["type"] == "ClusterIP" and not service["spec"].get("externalIPs"),
        service["spec"],
    )
    policies = k(
        "-n", NS, "get", "networkpolicies", "-l", f"sovra.io/lease-id={lease}", "-o", "name"
    ).stdout.split()
    check("serve", f"isolation and ingress policies exist ({policies})", len(policies) == 2)
    url = f"http://{name}.{NS}.svc:8100"
    status, err = call_from("client", f"{url}/health/ready")
    check("network", f"declared client: /health/ready 200 ({status} {err[-200:]})", status == 200)
    status, _ = call_from("client", f"{url}/v1/models")
    check(
        "network", f"declared client: /v1/models without the key -> 401 ({status})", status == 401
    )
    status, _ = call_from("client", f"{url}/v1/models", KEY)
    check(
        "network",
        f"declared client: /v1/models with the Secret's key -> 200 ({status})",
        status == 200,
    )
    status, _ = call_from("client", f"{url}/v1/load_lora_adapter", KEY)
    check(
        "network",
        f"declared client: an engine admin path -> 404 at the front ({status})",
        status == 404,
    )
    status, _ = call_from("intruder", f"{url}/health/ready")
    check("network", f"an undeclared pod cannot connect (policy) ({status})", status == 0)
    observed = c.status(uuid.UUID(PROJECT), uuid.UUID(row.id))
    check("serve", f"status: ready ({observed.to_dict()})", observed.observed_state == "ready")
    stopped = c.stop(uuid.UUID(PROJECT), uuid.UUID(row.id))
    check("stop", f"TERMINATED ({stopped.to_dict()})", stopped.status == "TERMINATED")
    check(
        "stop",
        f"Job, pods, Service and policies gone ({objects_for(lease)})",
        objects_for(lease) == [],
    )
    check("stop", "the lease is released in Postgres", lease_released(owner, lease))


def deadline(owner: Any, env: dict[str, str], image: str, allowed: str, denied: str) -> None:
    c = controller(env, settings(image, max_seconds=60), allowed, denied)
    began = time.monotonic()
    result = c.start(
        project_id=uuid.UUID(PROJECT),
        model_version_id=uuid.UUID(VERSION),
        deployment_key="byoc-deadline",
        serving=dict(p2i.SERVING),
    )
    row = result.deployment
    check("deadline", f"started ({result.to_dict()})", row is not None)
    if row is None:
        return
    final = None
    while time.monotonic() - began < 240:
        observed = c.status(uuid.UUID(PROJECT), uuid.UUID(row.id))
        state = getattr(observed, "deployment", row).state
        if state in ("terminated", "failed"):
            final = observed
            break
        time.sleep(5)
    record = c._store.get(uuid.UUID(PROJECT), uuid.UUID(row.id))
    check(
        "deadline",
        f"the Job was ended at the declared maximum: failed serving_duration_elapsed, then terminated ({record})",
        final is not None
        and record.state == "terminated"
        and record.failure_code == "serving_duration_elapsed",
    )
    check(
        "deadline",
        f"objects gone ({objects_for(row.provider_ref)})",
        objects_for(row.provider_ref) == [],
    )
    check("deadline", "the lease is released", lease_released(owner, row.provider_ref))


def identity_refused(
    owner: Any, env: dict[str, str], image: str, allowed: str, denied: str
) -> None:
    config = Path(tempfile.mkdtemp()) / "serving.json"
    config.write_text(json.dumps(p2i.SERVING))
    cli_env = {
        **env,
        "SOVRA_SERVING_PROVIDER": "byoc_kubernetes",
        "SOVRA_SERVING_BYOC_IMAGE": image,
        "SOVRA_SERVING_ENGINE_PORT": "8000",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
        "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
        "SOVRA_SERVING_BYOC_CLIENT_NAMESPACE_LABELS": f"kubernetes.io/metadata.name={CLIENT_NS}",
        "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
        "SOVRA_SERVING_BYOC_NAMESPACE": NS,
        "SOVRA_SERVING_BYOC_CONTEXT": CONTEXT,
        "SOVRA_SERVING_BYOC_SERVICE_ACCOUNT": psi.SA,
        "SOVRA_SERVING_BYOC_JOB_LABELS": ",".join(f"{k_}={v}" for k_, v in psi.JOB_LABELS.items()),
        "SOVRA_SERVING_BYOC_PROBE_IMAGE": psi.IMAGE,
        "SOVRA_SERVING_BYOC_ALLOWED_EGRESS": allowed,
        "SOVRA_SERVING_BYOC_DENIED_EGRESS": denied,
        "SOVRA_SERVING_BYOC_CPU_MILLICORES": "500",
        "SOVRA_SERVING_BYOC_MEMORY_MIB": "256",
        "SOVRA_SERVING_BYOC_EPHEMERAL_MIB": "256",
        "SOVRA_SERVING_BYOC_GPU_COUNT": "0",
        "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        "SOVRA_SERVING_PROBE_INTERVAL_S": "3",
    }
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.deploy",
            "serving",
            "start",
            "--organization-id",
            ORG,
            "--project-id",
            PROJECT,
            "--model-version-id",
            VERSION,
            "--deployment-key",
            "byoc-production",
            "--config",
            str(config),
        ],
        cwd=ROOT,
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    answer = lines[-1] if lines else {}
    print(done.stdout[-2000:], done.stderr[-1500:])
    check(
        "identity",
        f"the production pod entry refuses an image without the pinned engine: FAILED with an identity refusal ({done.returncode} {answer})",
        answer.get("code") in IDENTITY_REFUSALS
        and answer.get("deployment", {}).get("state") in ("terminated", "failed"),
    )
    check(
        "identity", "the record was never ready", not any(e.get("event") == "ready" for e in lines)
    )
    lease = answer.get("deployment", {}).get("provider_ref", "")
    if lease:
        check(
            "identity",
            "objects gone and the lease released",
            objects_for(lease) == [] and lease_released(owner, lease),
        )


def main() -> int:
    global ORG, PROJECT, VERSION
    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    fx = p1.Fixture()
    owner, bao = b804.start_backends(Path(tempfile.mkdtemp(prefix="ftf1003p4-")))
    env = {**os.environ, **b804.BACKEND_ENV}
    try:
        digest = "sha256:" + resolve_local_artifact(fx.root, fx.model_uri).manifest_sha256
        fixture = type(
            "F",
            (),
            {
                "root": fx.root,
                "model_uri": fx.model_uri,
                "base": fx.base,
                "artifact": type("A", (), {"registry_weights_digest": digest})(),
            },
        )()
        ids = p2i.seed(owner, fixture)
        ORG, PROJECT, VERSION = str(ids["org1"]), str(ids["p1"]), str(ids["approved"])
        create_cluster()
        image = build_image(fx)
        allowed, denied = prepare(image)
        serve_and_stop(owner, env, image, allowed, denied)
        deadline(owner, env, image, allowed, denied)
        identity_refused(owner, env, image, allowed, denied)
    finally:
        npt.delete_cluster(CLUSTER)
        sh("docker", "rm", "-f", REGISTRY, check_rc=False)
        bao.terminate()
        bao.wait(timeout=30)
        fx.close()
    failures = FAILURES + list(b804._failures) + list(p2i.FAILURES)
    if failures:
        print(f"\nFTF-1003-P4 BYOC integration: {len(failures)} FAILED")
        for failure in failures:
            print("  -", failure)
        return 1
    print("\nFTF-1003-P4 BYOC integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
