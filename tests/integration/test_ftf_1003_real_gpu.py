#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc"
# ruff: noqa: E501
"""FTF-1003 owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine
started by the REAL controller entry on a REAL NVIDIA GPU, serving an approved, digest-verified
local model behind authentication, then stopped with the lease released.

Run on the GPU host (no host double, no stand-in engine):
  uv sync --all-packages && uv sync --project workers/deploy/vllm_engine --frozen
  SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... SOVRA_FTF1003_MODEL_DIR=/approved/models/<small chat model> \\
  SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=... SOVRA_SERVING_API_KEY_REF=openbao://... \\
  uv run --no-sync python3 tests/integration/test_ftf_1003_real_gpu.py

SOVRA_FTF1003_MODEL_DIR is a small chat model in safetensors form (config.json, tokenizer files,
*.safetensors, no *.py) under an approved root; its parent directory is the approved serving root.
Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no GPU or a missing input); never skipped.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location(
    "ftf1003p2i", ROOT / "tests/integration/test_ftf_1003_p2_serving.py"
)
assert _spec is not None and _spec.loader is not None
p2i: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf1003p2i"] = p2i
_spec.loader.exec_module(p2i)


def blocked(reason: str) -> None:
    print(f"BLOCKED_EXTERNAL: {reason}")
    sys.exit(2)


def _chat(port: int, key: str, body: dict[str, Any]) -> tuple[int, float]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    began = time.monotonic()
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            request, timeout=600
        ) as r:
            r.read()
            return r.status, time.monotonic() - began
    except urllib.error.HTTPError as exc:
        return exc.code, time.monotonic() - began


def front_under_load(
    port: int, key: str, run_dir: Path, deployment_id: str, engine_port: int
) -> None:
    """Owed rows (docs/certifications/gpu-owed.md): the bounded front under load on the real
    engine, the engine's own queue bound answering 503, and a client disconnect aborting the
    request inside the engine."""
    from concurrent.futures import ThreadPoolExecutor

    if not key:
        p2i.check("the deployment's own engine key could be read from OpenBao", False)
        return
    long = {
        "model": p2i.SERVING["served_model_name"],
        "messages": [{"role": "user", "content": "Count from one to two hundred in words."}],
        "max_tokens": 256,
        "temperature": 0,
    }
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda _: _chat(port, key, long), range(12)))
    statuses = sorted(status for status, _ in results)
    p2i.check(
        f"load: 12 concurrent requests through the front -> served or its typed 503 front_queue_full ({statuses})",
        set(statuses) <= {200, 503} and 200 in statuses and 503 in statuses,
    )
    # the engine's OWN admission bound (--max-num-queued-reqs 4), reached directly on loopback:
    # the front admits at most that many in flight, so only a direct flood shows the engine's 503
    with ThreadPoolExecutor(max_workers=12) as pool:
        direct = list(pool.map(lambda _: _chat(engine_port, key, long), range(12)))
    engine_statuses = sorted(status for status, _ in direct)
    p2i.check(
        f"engine queue bound: the pinned engine itself answers 503 past max_num_queued_reqs ({engine_statuses})",
        set(engine_statuses) <= {200, 503} and 503 in engine_statuses,
    )
    served = sorted(t for status, t in results if status == 200)
    print(
        json.dumps(
            {
                "front_load": {
                    "served": len(served),
                    "refused_503": statuses.count(503),
                    "latency_s_p50": served[len(served) // 2] if served else None,
                }
            }
        )
    )
    over, _ = _chat(port, key, {**long, "max_tokens": 257})
    p2i.check(f"load: max_tokens above the cap -> 400 at the front ({over})", over == 400)
    import socket as _socket

    body = json.dumps({**long, "stream": True}).encode()
    conn = _socket.create_connection(("127.0.0.1", port), timeout=60)
    conn.sendall(
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
        + key.encode()
        + b"\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )
    while b"data:" not in conn.recv(65536):
        pass
    conn.close()
    time.sleep(3)
    log = (run_dir / deployment_id / "engine.log").read_text(errors="replace").lower()
    p2i.check("disconnect: the engine aborted the streamed request", "abort" in log)


def main() -> None:
    if (
        shutil.which("nvidia-smi") is None
        or subprocess.run(["nvidia-smi", "-L"], capture_output=True).returncode != 0
    ):
        blocked("no NVIDIA GPU on this host")
    for name in (
        "SOVRA_DATABASE_URL",
        "SOVRA_APP_DB_PASSWORD",
        "SOVRA_FTF1003_MODEL_DIR",
        "SOVRA_SERVING_API_KEY_REF",
        "SOVRA_OPENBAO_ADDR",
        "SOVRA_OPENBAO_TOKEN",
    ):
        if not os.environ.get(name):
            blocked(f"{name} is not set")
    model = Path(os.environ["SOVRA_FTF1003_MODEL_DIR"]).resolve()
    migration_url = os.environ["SOVRA_DATABASE_URL"]
    owner = p2i.create_engine(migration_url)
    p2i.migration_and_catalog(migration_url, owner)
    app_url = p2i._app_role_url(migration_url, os.environ["SOVRA_APP_DB_PASSWORD"])

    from types import SimpleNamespace

    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    digest = "sha256:" + resolve_local_artifact(model.parent, model.name).manifest_sha256
    real = SimpleNamespace(
        root=model.parent,
        model_uri=model.name,
        base=Path(os.environ.get("SOVRA_SERVING_RUN_DIR", "/var/lib/sovra/serving")),
        artifact=SimpleNamespace(registry_weights_digest=digest),
    )
    ids = p2i.seed(owner, real)
    run_dir = real.base
    run_dir.mkdir(parents=True, exist_ok=True)
    config = run_dir / "ftf1003-real-gpu.json"
    config.write_text(
        json.dumps(
            {
                **p2i.SERVING,
                "max_model_len": 2048,
                "gpu_memory_utilization": 0.8,
                # small bounds so the real engine's queue and the front's cap are reached
                "max_num_seqs": 2,
                "max_num_queued_reqs": 4,
                "max_output_tokens": 256,
            }
        )
    )
    port, health_port = p2i.free_port(), p2i.free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(health_port),
        "SOVRA_SERVING_ENGINE_PORT": str(p2i.free_port()),
        "SOVRA_SERVING_APPROVED_ROOTS": str(model.parent),
        "SOVRA_SERVING_RUN_DIR": str(run_dir),
        "SOVRA_SERVING_MIN_VRAM_GB": "4",
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(run_dir),
    }
    start = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "workers.deploy",
            "serving",
            "start",
            "--organization-id",
            str(ids["org1"]),
            "--project-id",
            str(ids["p1"]),
            "--model-version-id",
            str(ids["approved"]),
            "--deployment-key",
            "real-gpu",
            "--config",
            str(config),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 1200
    deployment_id = None
    while time.monotonic() < deadline and start.poll() is None:
        line = start.stdout.readline() if start.stdout else ""
        if line.startswith("{"):
            doc = json.loads(line)
            print(line.strip())
            deployment_id = doc.get("deployment", {}).get("id", deployment_id)
            if doc.get("event") == "ready":
                break
    p2i.check(
        "the engine reached ready on the real GPU",
        deployment_id is not None and start.poll() is None,
    )
    if deployment_id is not None and start.poll() is None:
        # since FTF-1006-P3a the engine serves the deployment's OWN key, minted at start under the
        # host reference's `deployments/` path: the client rows read it through the recorded
        # reference (the host key no longer opens the endpoint)
        from packages.litellm_client.secret_manager_integration import (
            OpenBaoConfig,
            resolve_secret_ref,
        )

        with p2i.create_engine(os.environ["SOVRA_DATABASE_URL"]).connect() as conn:
            key_ref = conn.execute(
                p2i.text(f"SELECT engine_key_ref FROM {p2i.TABLE} WHERE id = :d"),
                {"d": str(deployment_id)},
            ).scalar()
        try:
            key = resolve_secret_ref(key_ref, config=OpenBaoConfig.from_env(os.environ))
        except Exception:  # noqa: BLE001 -- reported by the checks that need the key
            key = ""
        args = [
            "--organization-id",
            str(ids["org1"]),
            "--project-id",
            str(ids["p1"]),
            "--deployment-id",
            deployment_id,
        ]
        rc, out = p2i.run_cli(["serving", "health", *args], env)
        p2i.check(
            f"controller health live and ready ({out})",
            rc == 0 and out[-1]["live"] and out[-1]["ready"],
        )
        # FTF-1005's row: one fresh probe round against the real engine (a new probe, so the
        # native health discrimination runs): ready, nothing unsafe, every step taken
        from workers.deploy.adapters.vllm_adapter.serving_health_checks import (
            ServingHealthChecks,
        )

        report = ServingHealthChecks().check(
            f"127.0.0.1:{port}",
            str(p2i.SERVING["served_model_name"]),
            key,
            engine=f"127.0.0.1:{env['SOVRA_SERVING_ENGINE_PORT']}",
        )
        # imported only here, after the GPU and input checks: a host without the task doubles'
        # dependencies still reports BLOCKED_EXTERNAL rather than crashing on import
        sys.path.insert(0, str(ROOT / "tests" / "tasks"))
        import ftf_1003_serving_harness as harness

        problems = harness.ftf_1005_problems(report)
        p2i.check(
            f"FTF-1005 on the real engine: one fresh probe round is ready with every step ({problems} {report.to_dict()})",
            problems == [],
        )
        rc, out = p2i.run_cli(["serving", "status", *args], env)
        p2i.check(f"status ready ({out})", rc == 0 and out[-1]["observed_state"] == "ready")
        front_under_load(
            port,
            key,
            real.base,
            deployment_id,
            int(env["SOVRA_SERVING_ENGINE_PORT"]),
        )
        rc, out = p2i.run_cli(["serving", "stop", *args], env)
        p2i.check(f"stop -> TERMINATED ({out})", rc == 0 and out[-1]["status"] == "TERMINATED")
    start.wait(120)
    if p2i.FAILURES:
        print("\n".join(p2i.FAILURES))
        sys.exit(1)
    print("FTF-1003 real GPU: the pinned engine served the approved model and stopped cleanly")


if __name__ == "__main__":
    main()
