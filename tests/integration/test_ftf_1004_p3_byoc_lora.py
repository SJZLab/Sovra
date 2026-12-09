#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment"
# ruff: noqa: E501
"""FTF-1004-P3 real proof: LoRA adapters served by the BYOC serving pod on a real kind + Calico
cluster, started by the real `python -m workers.deploy serving start` on real PostgreSQL.

Needs docker, kind, kubectl, the OpenBao binary and Postgres (the `byoc-lora-serving-integration`
job; the same pinned tools as FTF-1003-P4's kind proof, whose cluster, image and namespace helpers
are imported unchanged). Run as CI does:
  uv run python3 tests/integration/test_ftf_1004_p3_byoc_lora.py

- positive, through the REAL command and the REAL store (tests/tasks/ftf_1004_byoc_harness.py:
  the entry's own `main` with only the pod's command replaced, because the test image holds no
  pinned engine): `serving start` with two approved adapters is admitted by the real FTF-0805
  admission (unchanged: the adapters lie on the one declared read-only claim), the pod verifies
  the base and both adapters from the mount and reaches Ready through the adapter probe; from the
  declared client the Service lists the base and both adapters under it and each route answers
  as its own files; the pod cannot write to an adapter directory; `serving status` is ready;
  `serving stop` leaves no object and releases the lease;
- negative, through the same command: a guessed id, another organization's adapter and a revoked
  adapter are REFUSED `adapter_not_approved` with no Job, no record and no lease; wrong rank,
  wrong template and an adapter whose files on the claim differ from the approved digest end
  FAILED with the pod's typed code, never Ready, objects gone; an engine that does not apply the
  adapters never reads Ready.

The engine in the pod is the STAND-IN (it routes each adapter name to its directory and applies
no weights). Only the pinned vLLM on a GPU node can show adapters loaded onto the base (owed:
tests/integration/test_ftf_1004_p3_real_gpu_byoc.py). NOT proven anywhere: that a route's output
equals an approved reference output (FTF-1004-F1).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p4i = _load("ftf1003p4i_for_1004p3", "tests/integration/test_ftf_1003_p4_byoc_serving.py")
live = _load("ftf1004p2i_for_p3", "tests/integration/test_ftf_1004_p2_lora_serving.py")

HARNESS = ROOT / "tests" / "tasks" / "ftf_1004_byoc_harness.py"
BASE = "support-agent-v7"
FAILURES: list[str] = []
# the whole approved root onto the claim (models and adapters), then one adapter changed there:
# its files no longer reproduce the digest the registry recorded
COPY_ALL = (
    "import shutil; shutil.copytree('/fixture/models', '/weights/models'); "
    "shutil.copytree('/fixture/adapters', '/weights/adapters'); "
    "f = open('/weights/adapters/drift/adapter_model.safetensors', 'ab'); f.write(b'x'); f.close()"
)


def check(case: str, description: str, ok: object) -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {case}: {description}", flush=True)
    if not ok:
        FAILURES.append(f"{case}: {description}")


def seed_adapters(owner: Any, fx: Any, ids: dict[str, Any]) -> None:
    files = live.t1004.Fixture.adapter_files
    live.adapter_files(fx, "adapters/tone", 8)
    live.adapter_files(fx, "adapters/billing", 16)
    live.adapter_files(fx, "adapters/drift", 8, config={"lora_alpha": 4})
    live.adapter_files(fx, "adapters/org2-tone", 8, config={"lora_alpha": 2})
    fx.write(
        "adapters/rank",
        {**files(8), "adapter_model.safetensors": live.t1004.lora_weights(16)},
    )
    live.adapter_files(
        fx,
        "adapters/template",
        8,
        **{"tokenizer_config.json": json.dumps({"chat_template": "{{ other }}"})},
    )
    with Session(owner) as s:

        def add(name: str, uri: str, **kw: Any) -> None:
            live.add_adapter(s, ids, name, uri, fx.digest(uri), **kw)

        add("tone", "adapters/tone")
        add("billing", "adapters/billing")
        add("rank", "adapters/rank")
        add("template", "adapters/template")
        add("drifted", "adapters/drift")
        add("revoked", "adapters/tone")
        add(
            "org2_adapter",
            "adapters/org2-tone",
            org=ids["org2"],
            project=ids["p2"],
            parent=ids["org2_version"],
        )
        s.execute(
            text(
                "UPDATE model_role_assignments SET revoked_at = now(), revoked_by = 'seed', "
                "revoke_reason_code = 'superseded' WHERE model_version_id = :v"
            ),
            {"v": str(ids["revoked"])},
        )
        s.commit()


def cli_env(env: dict[str, str], image: str, allowed: str, denied: str) -> dict[str, str]:
    return {
        **env,
        "SOVRA_SERVING_PROVIDER": "byoc_kubernetes",
        "SOVRA_SERVING_BYOC_IMAGE": image,
        "SOVRA_SERVING_ENGINE_PORT": "8000",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
        "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
        "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
        "SOVRA_SERVING_BYOC_CLIENT_NAMESPACE_LABELS": f"kubernetes.io/metadata.name={p4i.CLIENT_NS}",
        "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
        "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
        "SOVRA_SERVING_BYOC_NAMESPACE": p4i.NS,
        "SOVRA_SERVING_BYOC_CONTEXT": p4i.CONTEXT,
        "SOVRA_SERVING_BYOC_SERVICE_ACCOUNT": p4i.psi.SA,
        "SOVRA_SERVING_BYOC_JOB_LABELS": ",".join(
            f"{k}={v}" for k, v in p4i.psi.JOB_LABELS.items()
        ),
        "SOVRA_SERVING_BYOC_PROBE_IMAGE": p4i.psi.IMAGE,
        "SOVRA_SERVING_BYOC_ALLOWED_EGRESS": allowed,
        "SOVRA_SERVING_BYOC_DENIED_EGRESS": denied,
        "SOVRA_SERVING_BYOC_CPU_MILLICORES": "500",
        "SOVRA_SERVING_BYOC_MEMORY_MIB": "256",
        "SOVRA_SERVING_BYOC_EPHEMERAL_MIB": "256",
        "SOVRA_SERVING_BYOC_GPU_COUNT": "0",
        "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        "SOVRA_SERVING_PROBE_INTERVAL_S": "3",
    }


def command(
    args: list[str], env: dict[str, str], mode: str = "serve"
) -> tuple[int, dict[str, Any], list]:
    """One run of the real entry (through the harness): (exit code, last answer, every line)."""
    done = subprocess.run(
        [sys.executable, str(HARNESS), "serving", *args],
        cwd=ROOT,
        env={**env, "FTF1004_POD_MODE": mode},
        capture_output=True,
        text=True,
        timeout=900,
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    answers = [d for d in lines if "status" in d]
    if not answers:
        print(done.stdout[-2000:], done.stderr[-2000:])
    return done.returncode, (answers[-1] if answers else {}), lines


def start(
    env: dict[str, str], key: str, versions: dict[str, Any], mode: str = "serve"
) -> tuple[int, dict[str, Any], list]:
    config = Path(tempfile.mkdtemp()) / "serving.json"
    config.write_text(
        json.dumps(
            {
                **p4i.p2i.SERVING,
                "adapters": list(versions),
                "max_lora_rank": 16,
                "adapter_versions": {name: str(v) for name, v in versions.items()},
            }
        )
    )
    return command(
        [
            "start",
            "--organization-id",
            p4i.ORG,
            "--project-id",
            p4i.PROJECT,
            "--model-version-id",
            p4i.VERSION,
            "--deployment-key",
            key,
            "--config",
            str(config),
        ],
        env,
        mode,
    )


def from_client(script: str) -> Any:
    """Run python in the declared client pod (the script, which carries the key, on stdin); its
    last stdout line parsed as JSON."""
    done = p4i.k(
        "-n",
        p4i.CLIENT_NS,
        "exec",
        "-i",
        "client",
        "--",
        "python",
        "-",
        check_rc=False,
        timeout=120,
        stdin=script,
    )
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": done.stderr[-300:]}


def routes(url: str) -> dict[str, Any]:
    """The listing and one answer per route, read from the declared client."""
    return from_client(
        "import json, urllib.request\n"
        f"key = {p4i.KEY!r}\n"
        f"url = {url!r}\n"
        "def call(path, body=None):\n"
        "    r = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode())\n"
        "    r.add_header('Authorization', 'Bearer ' + key)\n"
        "    r.add_header('Content-Type', 'application/json')\n"
        "    return json.loads(urllib.request.urlopen(r, timeout=20).read())\n"
        "listing = call('/v1/models')\n"
        "listed = {m['id']: m.get('parent') for m in listing['data']}\n"
        "answers = {}\n"
        "for route in listed:\n"
        "    body = {'model': route, 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 8, 'temperature': 0}\n"
        "    answers[route] = call('/v1/chat/completions', body)['choices'][0]['message']['content']\n"
        "print(json.dumps({'listed': listed, 'answers': answers}))\n"
    )


def rows(owner: Any, key: str) -> int:
    with owner.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM serving_deployments WHERE deployment_key = :k"),
                {"k": key},
            ).scalar()
            or 0
        )


def jobs() -> list[str]:
    return p4i.k("-n", p4i.NS, "get", "jobs", "-o", "name", check_rc=False).stdout.split()


def positive(owner: Any, env: dict[str, str], ids: dict[str, Any]) -> None:
    rc, answer, _lines = start(env, "byoc-lora", {"tone": ids["tone"], "billing": ids["billing"]})
    check(
        "serve",
        f"the real command starts a deployment with two adapters: STARTED, exit 0 ({rc} {answer.get('status')} {answer.get('code')})",
        rc == 0 and answer.get("status") == "STARTED",
    )
    row = answer.get("deployment") or {}
    if answer.get("status") != "STARTED":
        print(p4i.k("-n", p4i.NS, "get", "jobs,pods", "-o", "wide", check_rc=False).stdout)
        print(
            p4i.k(
                "-n", p4i.NS, "logs", "-l", "sovra.io/organization-id", "--tail=80", check_rc=False
            ).stdout
        )
        return
    lease = row["provider_ref"]
    name = row["endpoint"].split(".")[0]
    seen = routes(f"http://{name}.{p4i.NS}.svc:8100")
    check(
        "serve",
        f"from the declared client the Service lists the base and both adapters under it ({seen.get('listed', seen)})",
        seen.get("listed") == {BASE: None, "tone": BASE, "billing": BASE},
    )
    answers = seen.get("answers", {})
    check(
        "serve",
        f"each route answers as its own files, all three differently ({answers})",
        len(answers) == 3 and len(set(answers.values())) == 3,
    )
    pod = p4i.pod_of(lease)
    spec = json.loads(p4i.k("-n", p4i.NS, "get", "pod", pod, "-o", "json").stdout)["spec"]
    claims = [v for v in spec["volumes"] if "persistentVolumeClaim" in v]
    check(
        "serve",
        f"the admitted pod carries the one declared claim, read-only, and nothing else for the adapters ({claims})",
        claims
        == [
            {
                "name": "weights",
                "persistentVolumeClaim": {"claimName": "sovra-weights", "readOnly": True},
            }
        ],
    )
    wrote = p4i.k(
        "-n",
        p4i.NS,
        "exec",
        pod,
        "--",
        "python",
        "-c",
        "import pathlib; pathlib.Path('/weights/adapters/tone/adapter_model.safetensors').write_bytes(b'x')",
        check_rc=False,
    )
    check(
        "serve",
        f"the pod cannot write to an adapter directory ({wrote.returncode} {wrote.stderr[-120:]})",
        wrote.returncode != 0 and "Read-only file system" in wrote.stderr,
    )
    scope = [
        "--organization-id",
        p4i.ORG,
        "--project-id",
        p4i.PROJECT,
        "--deployment-id",
        row["id"],
    ]
    rc, answer, _lines = command(["status", *scope], env)
    check(
        "serve",
        f"the real command: status ready ({rc} {answer.get('observed_state')})",
        rc == 0 and answer.get("observed_state") == "ready",
    )
    rc, answer, _lines = command(["stop", *scope], env)
    check(
        "serve",
        f"the real command: stop -> TERMINATED, no object left, lease released ({rc} {answer.get('status')})",
        rc == 0
        and answer.get("status") == "TERMINATED"
        and p4i.objects_for(lease) == []
        and p4i.lease_released(owner, lease),
    )


def negative(owner: Any, env: dict[str, str], ids: dict[str, Any]) -> None:
    before = jobs()
    for key, versions in (
        ("n-guess", {"tone": uuid.uuid4()}),
        ("n-tenant", {"tone": ids["org2_adapter"]}),
        ("n-revoked", {"tone": ids["revoked"]}),
        ("n-alias", {"tone": ids["tone"], "tone2": ids["tone"]}),
    ):
        rc, answer, _lines = start(env, key, versions)
        check(
            "refused",
            f"{key}: REFUSED adapter_not_approved, exit 3, no Job, no record ({rc} {answer.get('status')} {answer.get('code')})",
            rc == 3
            and (answer.get("status"), answer.get("code")) == ("REFUSED", "adapter_not_approved")
            and jobs() == before
            and rows(owner, key) == 0,
        )
    for key, version, code in (
        ("n-rank", ids["rank"], "adapter_rank_mismatch"),
        ("n-template", ids["template"], "adapter_template_mismatch"),
        ("n-drift", ids["drifted"], "artifact_digest_mismatch"),
    ):
        rc, answer, lines = start(env, key, {"tone": version})
        deployment = answer.get("deployment") or {}
        lease = deployment.get("provider_ref", "")
        check(
            "pod-refused",
            f"{key}: the pod refuses with its typed code {code}: FAILED, never ready ({rc} {answer.get('status')} {answer.get('code')})",
            rc != 0
            and (answer.get("status"), answer.get("code")) == ("FAILED", code)
            and not any(e.get("event") == "ready" for e in lines),
        )
        if lease:
            check(
                "pod-refused",
                f"{key}: objects gone and the lease released",
                p4i.objects_for(lease) == [] and p4i.lease_released(owner, lease),
            )
    rc, answer, lines = start(
        env, "n-ignored", {"tone": ids["tone"], "billing": ids["billing"]}, mode="lora_ignored"
    )
    lease = (answer.get("deployment") or {}).get("provider_ref", "")
    check(
        "not-applied",
        f"an engine that does not apply the adapters never reads Ready: FAILED startup_timeout ({rc} {answer.get('status')} {answer.get('code')})",
        rc != 0
        and (answer.get("status"), answer.get("code")) == ("FAILED", "startup_timeout")
        and not any(e.get("event") == "ready" for e in lines),
    )
    if lease:
        check(
            "not-applied",
            "objects gone and the lease released",
            p4i.objects_for(lease) == [] and p4i.lease_released(owner, lease),
        )


def main() -> int:
    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    fx = p4i.p1.Fixture()
    owner, bao = p4i.b804.start_backends(Path(tempfile.mkdtemp(prefix="ftf1004p3-")))
    env = {**os.environ, **p4i.b804.BACKEND_ENV}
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
        ids = p4i.p2i.seed(owner, fixture)
        seed_adapters(owner, fx, ids)
        p4i.ORG, p4i.PROJECT, p4i.VERSION = str(ids["org1"]), str(ids["p1"]), str(ids["approved"])
        p4i.WEIGHT_CLAIMS = {"sovra-weights": COPY_ALL}
        p4i.create_cluster()
        image = p4i.build_image(fx)
        allowed, denied = p4i.prepare(image)
        real = cli_env(env, image, allowed, denied)
        positive(owner, real, ids)
        negative(owner, real, ids)
    finally:
        p4i.npt.delete_cluster(p4i.CLUSTER)
        p4i.sh("docker", "rm", "-f", p4i.REGISTRY, check_rc=False)
        bao.terminate()
        bao.wait(timeout=30)
        fx.close()
    failures = FAILURES + list(p4i.FAILURES) + list(p4i.b804._failures) + list(p4i.p2i.FAILURES)
    if failures:
        print(f"\nFTF-1004-P3 BYOC LoRA integration: {len(failures)} FAILED")
        for failure in failures:
            print("  -", failure)
        return 1
    print("\nFTF-1004-P3 BYOC LoRA integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
