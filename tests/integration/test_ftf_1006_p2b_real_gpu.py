#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,no-untyped-call"
# ruff: noqa: E501
"""FTF-1006-P2b owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine
started by the REAL controller entry on a REAL NVIDIA GPU with a tool-capable chat model, its
tool-call parser taken from the model version's record.

What only this run can show (the CI proofs use a stand-in engine that speaks the tool protocol
but parses nothing):
  * the pinned vLLM 0.34.0, launched with the recorded `--tool-call-parser`, really turns the
    model's own output for an AUTO tool call into a structured `tool_calls` entry with the
    advertised name and schema-exact arguments (a forced call is built by the engine without
    the parser: vllm/parser/abstract_parser.py, named tool choice; only the auto call shows
    that the parser fits the model's template);
  * the model's real chat template renders a tool result and the model answers it;
  * therefore the deployment reads `ready` through the real readiness probe, and a client's own
    auto tool request through the serving address gets a structured call.
A wrong parser cannot be launched through the product (a record the verified template does not
derive is refused before any launch), so "a wrong parser is never ready" stays stand-in evidence.
NOT shown here: the LiteLLM half of FTF-1006.

Run on the GPU host (no host double, no stand-in engine):
  uv sync --all-packages && uv sync --project workers/deploy/vllm_engine --frozen
  SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... \\
  SOVRA_FTF1003_MODEL_DIR=/approved/models/<small tool-capable chat model> \\
  SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=... SOVRA_SERVING_API_KEY_REF=openbao://... \\
  uv run --no-sync python3 tests/integration/test_ftf_1006_p2b_real_gpu.py

The model's chat template must read `tools` and carry the call markup of exactly one row of the
Factory table (app/model_versions/tool_call_parser.py); otherwise this run is BLOCKED_EXTERNAL.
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

    import test_ftf_1006_p2b_tool_serving as live
    from sqlalchemy.orm import Session

    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    p2i = live.p2i
    model = Path(os.environ["SOVRA_FTF1003_MODEL_DIR"]).resolve()
    root = model.parent.parent
    uri = str(model.relative_to(root))
    parser = live.sc.derive_tool_call_parser(model)
    if parser is None:
        blocked("the model's chat template derives no pinned tool-call parser")
    digest = "sha256:" + resolve_local_artifact(root, uri).manifest_sha256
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
        model_uri=uri,
        base=run_dir,
        artifact=SimpleNamespace(registry_weights_digest=digest),
    )
    ids = p2i.seed(owner, real)
    with Session(owner) as session:
        # the record import validation writes for this template (FTF-1006-P2a)
        live.add_version(session, ids, "tools", uri, digest, parser)
        session.commit()
    config = run_dir / "ftf1006-real-gpu.json"
    config.write_text(
        json.dumps({**p2i.SERVING, "max_model_len": 4096, "gpu_memory_utilization": 0.8})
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
            str(ids["tools"]),
            "--deployment-key",
            "real-gpu-tools",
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
        f"the pinned engine, launched with the recorded parser {parser}, reached ready: its own parser issued a structured auto tool call and the model consumed the tool result (the real readiness probe)",
        ready and start.poll() is None,
    )
    if ready and start.poll() is None:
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
        live.BASE = str(p2i.SERVING["served_model_name"])
        status, call = live.client_tool_call(port)
        arguments = call.get("function", {}).get("arguments")
        live.check(
            f"a client's auto tool request through the serving address gets a structured call with the advertised name and arguments that parse to an object ({status})",
            status == 200
            and call.get("function", {}).get("name") == live.tcv.TOOL_NAME
            and isinstance(arguments, str)
            and isinstance(json.loads(arguments), dict),
        )
        args = [*scope, "--deployment-id", str(deployment_id)]
        rc, out = p2i.run_cli(["serving", "status", *args], env)
        live.check(
            f"status ready, tool_calls served ({out[-1:]})",
            rc == 0 and out[-1].get("tool_calls") == "served",
        )
        rc, out = p2i.run_cli(["serving", "stop", *args], env)
        live.check(f"stop -> TERMINATED ({out})", rc == 0 and out[-1]["status"] == "TERMINATED")
    start.wait(180)
    if live.FAILURES:
        print("\n".join(live.FAILURES))
        sys.exit(1)
    print(
        f"FTF-1006-P2b real GPU: the pinned engine parsed the model's tool calls with the recorded parser {parser}"
    )


if __name__ == "__main__":
    main()
