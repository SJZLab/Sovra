#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc"
# ruff: noqa: E501
"""FTF-1004-P2 owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine
started by the REAL controller entry on a REAL NVIDIA GPU with a base model and its LoRA adapters,
each adapter served on its own route.

What only this run can show (the CI proofs use a stand-in engine that applies no weights):
  * the pinned vLLM 0.34.0 loads the base and every adapter from the compiled `--lora-modules`;
  * `/v1/models` lists the base and each adapter as a child of it;
  * each adapter route's greedy answer to the fixed probe differs from the base's and from every
    other adapter's (the real `LoraEngineProbe` reaches ready), i.e. the adapters are applied.
Still NOT shown, here or anywhere: that a route's output equals an approved reference output
(nothing stores one; follow-up FTF-1004-F1).

Run on the GPU host (no host double, no stand-in engine):
  uv sync --all-packages && uv sync --project workers/deploy/vllm_engine --frozen
  SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... \\
  SOVRA_FTF1003_MODEL_DIR=/approved/models/<small chat model> \\
  SOVRA_FTF1004_ADAPTER_DIRS=/approved/adapters/<a>,/approved/adapters/<b> \\
  SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=... SOVRA_SERVING_API_KEY_REF=openbao://... \\
  uv run --no-sync python3 tests/integration/test_ftf_1004_p2_real_gpu.py

The model and the adapters lie under ONE approved root (the model directory's grandparent); each
adapter is a plain LoRA of that base (adapter_config.json + adapter_model.safetensors, rank <= 64).
Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no GPU or a missing input); never skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
INPUTS = (
    "SOVRA_DATABASE_URL",
    "SOVRA_APP_DB_PASSWORD",
    "SOVRA_FTF1003_MODEL_DIR",
    "SOVRA_FTF1004_ADAPTER_DIRS",
    "SOVRA_SERVING_API_KEY_REF",
    "SOVRA_OPENBAO_ADDR",
    "SOVRA_OPENBAO_TOKEN",
)


def blocked(reason: str) -> None:
    print(f"BLOCKED_EXTERNAL: {reason}")
    sys.exit(2)


def main() -> None:
    if (
        shutil.which("nvidia-smi") is None
        or subprocess.run(["nvidia-smi", "-L"], capture_output=True).returncode != 0
    ):
        blocked("no NVIDIA GPU on this host")
    for name in INPUTS:
        if not os.environ.get(name):
            blocked(f"{name} is not set")
    # imported only after the GPU and input checks: a host without the proofs' dependencies
    # still reports BLOCKED_EXTERNAL rather than crashing on import
    sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "integration")]
    from types import SimpleNamespace

    import test_ftf_1004_p2_lora_serving as live
    from sqlalchemy.orm import Session

    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    p2i = live.p2i
    model = Path(os.environ["SOVRA_FTF1003_MODEL_DIR"]).resolve()
    root = model.parent.parent
    adapters = [Path(d).resolve() for d in os.environ["SOVRA_FTF1004_ADAPTER_DIRS"].split(",")]
    if not adapters or any(root not in a.parents for a in adapters):
        blocked("every adapter directory must lie under the model's approved root")

    def digest(directory: Path) -> str:
        uri = str(directory.relative_to(root))
        return "sha256:" + resolve_local_artifact(root, uri).manifest_sha256

    migration_url = os.environ["SOVRA_DATABASE_URL"]
    owner = p2i.create_engine(migration_url)
    upgraded = p2i._alembic(["upgrade", "head"], migration_url)
    if upgraded.returncode != 0:
        blocked("the database could not be migrated to head")
    app_url = p2i._app_role_url(migration_url, os.environ["SOVRA_APP_DB_PASSWORD"])
    run_dir = Path(os.environ.get("SOVRA_SERVING_RUN_DIR", "/var/lib/sovra/serving"))
    run_dir.mkdir(parents=True, exist_ok=True)
    real = SimpleNamespace(
        root=root,
        model_uri=str(model.relative_to(root)),
        base=run_dir,
        artifact=SimpleNamespace(registry_weights_digest=digest(model)),
    )
    ids = p2i.seed(owner, real)
    names = [f"adapter-{index}" for index, _ in enumerate(adapters, start=1)]
    with Session(owner) as session:
        for name, directory in zip(names, adapters, strict=True):
            live.add_adapter(
                session, ids, name, str(directory.relative_to(root)), digest(directory)
            )
        session.commit()
    config = run_dir / "ftf1004-real-gpu.json"
    config.write_text(
        json.dumps(
            {
                **p2i.SERVING,
                "max_model_len": 2048,
                "gpu_memory_utilization": 0.8,
                "adapters": names,
                "max_lora_rank": 64,
                "adapter_versions": {name: str(ids[name]) for name in names},
            }
        )
    )
    port = p2i.free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(p2i.free_port()),
        "SOVRA_SERVING_ENGINE_PORT": str(p2i.free_port()),
        "SOVRA_SERVING_APPROVED_ROOTS": str(root),
        "SOVRA_SERVING_RUN_DIR": str(run_dir),
        "SOVRA_SERVING_MIN_VRAM_GB": "4",
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(run_dir),
    }
    scope = ["--organization-id", str(ids["org1"]), "--project-id", str(ids["p1"])]
    start = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "workers.deploy",
            "serving",
            "start",
            *scope,
            "--model-version-id",
            str(ids["approved"]),
            "--deployment-key",
            "real-gpu-lora",
            "--config",
            str(config),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 1800
    deployment_id: Any = None
    ready = False
    while time.monotonic() < deadline and start.poll() is None:
        line = start.stdout.readline() if start.stdout else ""
        if line.startswith("{"):
            doc = json.loads(line)
            print(line.strip())
            deployment_id = doc.get("deployment", {}).get("id", deployment_id)
            if doc.get("event") == "ready":
                ready = True
                break
    live.check(
        "the pinned engine reached ready with the base and every adapter (the real adapter probe)",
        ready and start.poll() is None,
    )
    if ready and start.poll() is None:
        base_name = str(p2i.SERVING["served_model_name"])
        # since FTF-1006-P3a the engine serves the deployment's OWN key, minted at start under the
        # host reference's `deployments/` path: the client reads it through the recorded reference
        from packages.litellm_client.secret_manager_integration import (
            OpenBaoConfig,
            resolve_secret_ref,
        )

        with owner.connect() as conn:
            key_ref = conn.execute(
                p2i.text(f"SELECT engine_key_ref FROM {p2i.TABLE} WHERE id = :d"),
                {"d": str(deployment_id)},
            ).scalar()
        try:
            live.KEY = resolve_secret_ref(key_ref, config=OpenBaoConfig.from_env(os.environ))
        except Exception:  # noqa: BLE001 -- reported; the stop below still runs
            live.KEY = ""
            live.check("the deployment's own engine key could be read from OpenBao", False)
        status, listing = live.call(port, "/v1/models")
        listed = {m["id"]: m.get("parent") for m in (listing or {}).get("data", [])}
        live.check(
            f"/v1/models lists the base and each adapter as its child ({listed})",
            status == 200 and listed == {base_name: None, **dict.fromkeys(names, base_name)},
        )
        answers = {route: live.chat(port, route) for route in (base_name, *names)}
        live.check(
            f"each adapter route answers, differently from the base and from each other ({answers})",
            all(s == 200 for s, _ in answers.values())
            and len({text for _, text in answers.values()}) == len(answers),
        )
        args = [*scope, "--deployment-id", str(deployment_id)]
        rc, out = p2i.run_cli(["serving", "stop", *args], env)
        live.check(f"stop -> TERMINATED ({out})", rc == 0 and out[-1]["status"] == "TERMINATED")
    start.wait(180)
    if live.FAILURES:
        print("\n".join(live.FAILURES))
        sys.exit(1)
    print(
        "FTF-1004-P2 real GPU: the pinned engine served the base and its adapters, each on its own route"
    )


if __name__ == "__main__":
    main()
