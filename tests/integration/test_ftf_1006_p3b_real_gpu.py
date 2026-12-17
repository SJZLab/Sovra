#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,no-untyped-call,arg-type,union-attr,call-overload"
# ruff: noqa: E501
"""FTF-1006-P3b owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine,
started by the REAL controller entry on a REAL NVIDIA GPU with a tool-capable chat model, its
tool-call parser taken from the model version's record, registered in a REAL LiteLLM gateway, and
reached through it.

What only this run can show (tests/integration/test_ftf_1006_p3b_tool_call_litellm.py uses the
stand-in engine, which speaks the tool protocol but parses nothing, on the simulated GPU host):
  * `serving register` records `tool_calls: verified`: the registration probe's AUTO call, forced
    call and tool result went THROUGH the gateway to the pinned engine, whose own parser turned the
    model's real output into a structured call, and the model consumed the tool result;
  * a client's `tool_choice` auto request through the gateway on the ALIAS gets a structured call
    with the advertised name and arguments valid against the advertised schema.

Run on the GPU host (no host double, no stand-in engine, no harness):
  uv sync --all-packages && uv sync --project workers/deploy/vllm_engine --frozen
  SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... \\
  SOVRA_FTF1003_MODEL_DIR=/approved/models/<small tool-capable chat model> \\
  SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=... SOVRA_SERVING_API_KEY_REF=openbao://... \\
  SOVRA_LITELLM_PROXY_IMAGE=<the pinned image, as CI's litellm-real-proxy-integration job> \\
    (or SOVRA_LITELLM_PROXY_BIN=<the `litellm` of litellm[proxy]==1.81.12>) \\
  uv run --no-sync python3 tests/integration/test_ftf_1006_p3b_real_gpu.py

The OpenBao token must be allowed to create, read and delete under the host reference's
`deployments/` path (packages/litellm_client/README.md): the deployment's own engine key is minted
there, and this run also keeps the gateway's two test keys there for its duration
(`deployments/proof-<run>-mgmt` and `-inference`; a store that refuses is BLOCKED_EXTERNAL) and
deletes them at the end. The migration role needs CREATEDB: the gateway is the LiteLLM test
service of tests/integration/litellm_proxy_harness.py (the real proxy on its own database on the
same server, and a per-run CA), as in CI. `serving start`, `status` and `stop` run as their own
processes (`python -m workers.deploy`); `serving register` and `unregister` call the same entry
function in this process with a connection policy that admits the proxy's loopback address (the
default policy refuses private addresses). The model's chat template must read `tools` and carry the call markup of exactly
one row of the Factory table (app/model_versions/tool_call_parser.py); otherwise this run is
BLOCKED_EXTERNAL.
Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no GPU or a missing input); never skipped.
"""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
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
PROXY_INPUTS = ("SOVRA_LITELLM_PROXY_IMAGE", "SOVRA_LITELLM_PROXY_BIN")
ALIAS = "acme/real-gpu-tools"


def blocked(reason: str) -> None:
    print(f"BLOCKED_EXTERNAL: {reason}")
    sys.exit(2)


def main() -> None:  # noqa: PLR0915 -- one proof, in order
    if (
        shutil.which("nvidia-smi") is None
        or subprocess.run(["nvidia-smi", "-L"], capture_output=True).returncode != 0
    ):
        blocked("no NVIDIA GPU on this host")
    for name in INPUTS:
        if not os.environ.get(name):
            blocked(f"{name} is not set")
    if not any(os.environ.get(name) for name in PROXY_INPUTS):
        blocked(f"neither {PROXY_INPUTS[0]} nor {PROXY_INPUTS[1]} is set (the LiteLLM gateway)")
    # imported only after the GPU and input checks: a host without the proofs' dependencies
    # still reports BLOCKED_EXTERNAL rather than crashing on import
    sys.path[:0] = [
        str(ROOT),
        str(ROOT / "apps" / "api"),
        str(ROOT / "tests" / "integration"),
        str(ROOT / "tests" / "tasks"),
    ]
    from types import SimpleNamespace

    import litellm_proxy_harness as harness
    import test_ftf_1006_p2b_tool_serving as live
    from packages.litellm_client import secret_manager_integration as smi
    from packages.security.url_policy import ConnectionPolicy
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from workers.deploy import __main__ as cli

    from app.artifacts.local_artifact_resolver import resolve_local_artifact
    from app.litellm.connection_schema import LiteLLMConnection

    p2i, tcv = live.p2i, live.tcv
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
    bao = smi.OpenBaoConfig.from_env(os.environ)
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
    config = run_dir / "ftf1006-p3b-real-gpu.json"
    config.write_text(
        json.dumps({**p2i.SERVING, "max_model_len": 4096, "gpu_memory_utilization": 0.8})
    )
    work = Path(tempfile.mkdtemp(prefix="ftf1006p3b-gpu-"))
    with harness.running_proxy(work / "proxy", migration_url) as proxy:
        # this run's proxy CA next to whatever the operator's OpenBao needs
        bundle = work / "bundle.pem"
        operator_bundle = os.environ.get("SSL_CERT_FILE")
        bundle.write_bytes(
            proxy.ca_bundle.read_bytes()
            + (b"\n" + Path(operator_bundle).read_bytes() if operator_bundle else b"")
        )
        os.environ["SSL_CERT_FILE"] = str(bundle)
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
        # the organization's gateway connection with its management binding (the proxy_admin
        # user's key, in OpenBao)
        admin_key = harness.user_key(proxy, "sovra-gpu-mgmt", "proxy_admin")
        client_key = harness.user_key(proxy, "sovra-gpu-client", "internal_user")
        suffix = uuid.uuid4().hex[:8]
        # under the host reference's own `deployments/` path, which the documented token may
        # write; a store that refuses is BLOCKED_EXTERNAL, never a crash
        host = smi.parse_secret_ref(os.environ["SOVRA_SERVING_API_KEY_REF"])
        proof_refs: list[str] = []
        try:
            for name, value in (("mgmt", admin_key), ("inference", client_key)):
                proof_refs.append(
                    smi.store_secret_ref(
                        config=bao,
                        mount=host.mount,
                        path=f"{host.path}/deployments/proof-{suffix}-{name}",
                        field="key",
                        value=value,
                    )
                )
        except smi.SecretManagerError as exc:
            blocked(
                f"the gateway's test keys could not be stored in OpenBao ({type(exc).__name__})"
            )
        mgmt_ref, inference_ref = proof_refs
        with Session(owner) as session:
            connection = LiteLLMConnection(
                organization_id=ids["org1"],
                name=f"gw-gpu-{suffix}",
                base_url=proxy.base_url,
                secret_ref=inference_ref,
                management_secret_ref=mgmt_ref,
                status="active",
            )
            session.add(connection)
            session.commit()
            connection_id = str(connection.id)
        policy = ConnectionPolicy(
            name="ftf1006p3b-real-gpu",
            allowed_schemes=frozenset({"https"}),
            allowed_ports=frozenset({proxy.port}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
        )
        scope = ["--organization-id", str(ids["org1"]), "--project-id", str(ids["p1"])]
        # the REAL entry: `python -m workers.deploy serving start` (no harness, no stand-in)
        start = subprocess.Popen(
            [sys.executable, "-m", "workers.deploy", "serving", "start", *scope,
             "--model-version-id", str(ids["tools"]), "--deployment-key", "real-gpu-gateway",
             "--config", str(config)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )  # fmt: skip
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
            f"the pinned engine, launched with the recorded parser {parser}, reached ready (the real readiness probe)",
            ready and start.poll() is None,
        )

        def gateway(argv: list[str]) -> tuple[int, dict[str, Any]]:
            """`serving register` / `unregister`: the production entry function in this process,
            with the loopback-admitting connection policy."""
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(
                    ["serving", argv[0], *scope, *argv[1:]],
                    env=env,
                    gateway_options={"policy": policy},
                )
            lines = [line for line in out.getvalue().splitlines() if line.strip()]
            return code, json.loads(lines[-1]) if lines else {}

        if ready and start.poll() is None:
            code, answer = gateway(
                ["register", "--deployment-id", str(deployment_id), "--connection-id",
                 connection_id, "--alias", ALIAS]
            )  # fmt: skip
            print(json.dumps(answer))
            live.check(
                f"`serving register` through the real LiteLLM gateway -> REGISTERED, tool_calls verified: the probe's auto call, forced call and tool result went through the gateway to the pinned engine's own parser ({code}, {answer})",
                code == 0
                and answer.get("status") == "REGISTERED"
                and answer.get("tool_calls") == "verified",
            )
            status, reply = harness.call(
                proxy,
                "POST",
                "/v1/chat/completions",
                client_key,
                {
                    "model": ALIAS,
                    "messages": [
                        {
                            "role": "user",
                            "content": "What is the status of order A-17? Include its history.",
                        }
                    ],
                    "tools": tcv._tools(),
                    "tool_choice": "auto",
                    "max_tokens": 128,
                },
            )
            choice = ((reply or {}).get("choices") or [{}])[0] if isinstance(reply, dict) else {}
            calls = (choice.get("message") or {}).get("tool_calls") or [{}]
            function = calls[0].get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "null")
            except ValueError:
                arguments = None
            schema = tcv.TOOL_ARGUMENTS_SCHEMA
            valid = (
                isinstance(arguments, dict)
                and set(arguments) == set(schema["required"])
                and isinstance(arguments.get("order_id"), str)
                and type(arguments.get("include_history")) is bool
            )
            live.check(
                f"a client's tool_choice auto request through the gateway on the alias gets ONE structured call, finish tool_calls: the advertised name and arguments valid against the advertised schema, naming the order the prompt asks about ({status}, {choice.get('finish_reason')}, {function.get('name')}, {arguments})",
                status == 200
                and len((choice.get("message") or {}).get("tool_calls") or []) == 1
                and choice.get("finish_reason") == "tool_calls"
                and function.get("name") == tcv.TOOL_NAME
                and valid
                and arguments.get("order_id") == "A-17",
            )
            code, removed = gateway(["unregister", "--deployment-id", str(deployment_id)])
            live.check(
                f"`serving unregister` removes the alias from the gateway ({code}, {removed})",
                code == 0
                and [b.get("status") for b in removed.get("bindings", [])] == ["UNREGISTERED"],
            )
            args = [*scope, "--deployment-id", str(deployment_id)]
            rc, done = p2i.run_cli(["serving", "stop", *args], env)
            live.check(
                f"stop -> TERMINATED ({done[-1:]})",
                rc == 0 and done and done[-1]["status"] == "TERMINATED",
            )
            with owner.connect() as conn:
                key_ref = conn.execute(
                    text(f"SELECT engine_key_ref FROM {p2i.TABLE} WHERE id = :d"),
                    {"d": str(deployment_id)},
                ).scalar()
            gone = False
            if key_ref:
                try:
                    smi.resolve_secret_ref(key_ref, config=bao)
                except smi.SecretNotFoundError:
                    gone = True
                except smi.SecretManagerError:
                    gone = False  # an outage or a refusal says nothing about the key
            live.check(
                f"after the stop, the deployment's own engine key is not found at its recorded reference (recorded: {key_ref is not None})",
                gone,
            )
        start.wait(180)
        for ref in proof_refs:  # the run's own test keys
            with contextlib.suppress(smi.SecretManagerError):
                smi.delete_secret_ref(ref, config=bao)
    if live.FAILURES:
        print("\n".join(live.FAILURES))
        sys.exit(1)
    print(
        f"FTF-1006-P3b real GPU: the pinned engine's parser {parser} issued structured tool calls through the LiteLLM gateway"
    )


if __name__ == "__main__":
    main()
