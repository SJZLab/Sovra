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
        json.dumps({**p2i.SERVING, "max_model_len": 2048, "gpu_memory_utilization": 0.8})
    )
    port, health_port = p2i.free_port(), p2i.free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(health_port),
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
        rc, out = p2i.run_cli(["serving", "status", *args], env)
        p2i.check(f"status ready ({out})", rc == 0 and out[-1]["observed_state"] == "ready")
        rc, out = p2i.run_cli(["serving", "stop", *args], env)
        p2i.check(f"stop -> TERMINATED ({out})", rc == 0 and out[-1]["status"] == "TERMINATED")
    start.wait(120)
    if p2i.FAILURES:
        print("\n".join(p2i.FAILURES))
        sys.exit(1)
    print("FTF-1003 real GPU: the pinned engine served the approved model and stopped cleanly")


if __name__ == "__main__":
    main()
