#!/usr/bin/env python3
# mypy: disable-error-code="no-untyped-call,dict-item,arg-type,union-attr,index,attr-defined,misc"
# ruff: noqa: E501
"""FTF-1006-P3b real proof: a tool call goes through serving AND the organization's LiteLLM
gateway (FTF-1006 acceptance "Real tool-call parser/template outputs valid names/arguments through
serving and LiteLLM"; negative acceptance "Text JSON impersonating tool protocol, truncation or
wrong parser fails capability/qualification").

Real here: PostgreSQL 16 (migration head, the app role under row-level security), the REAL
LiteLLM proxy (the pinned test release; tests/integration/litellm_proxy_harness.py), a REAL
OpenBao dev server (the pinned commit; the deployment's own engine key is minted into it by
`serving start` and resolved from it by `serving register`), the live connection route (the
management binding set by an organization_admin through PATCH), and the entries
`python -m workers.deploy serving start|register|unregister|stop` (start and stop through
tests/tasks/ftf_1003_serving_harness.py: the simulated GPU host only, CLAUDE.md "GPU evidence
until release").

Stand-in, disclosed: the engine is tests/tasks/ftf_1003_stand_in_engine.py, which stands in for
the tool PROTOCOL only. What the pinned engine's real parser and template make of a real model's
output, through LiteLLM, is real-GPU evidence (owed, docs/certifications/gpu-owed.md).

1. A version with a recorded parser: `serving start` reaches ready (P2b's round trip through the
   serving address), `serving register` registers the alias and then runs the tool-call probe
   THROUGH THE PROXY: REGISTERED, `tool_calls: verified`. The engine received the probe's three
   requests (auto call, forced call, tool result) from the proxy with the deployment's own key,
   and without the probe tag (the proxy keeps `user`/`metadata` for its own logs).
2. Acceptance, live: a client's request with tool_choice AUTO through the proxy gets a structured
   call -- the advertised name, the arguments the prompt asks for, finish `tool_calls`.
3. `serving unregister` removes the alias; the proxy's model list no longer holds it.
4. Negative acceptance, live through the proxy (4b: an alias the gateway already serves for a
   foreign model is refused, `gateway_alias_in_use`, the foreign model untouched; a probe on that
   shared alias would be answered by the foreign model, which is why the probe is addressed to the
   registered model id; 5b: a gateway model that drops `tools`/`tool_choice` fails the probe). Mechanism, for every case: the engine's tool
   behaviour changes AFTER the readiness round trip passed (the stand-in's `tool_switch`: an
   engine restarted with another parser or template behind the same serving address, which the
   controller does not re-probe). The change applies to every caller alike -- the direct serving
   address answers the same way. Each case: `serving register` is FAILED
   `gateway_tool_call_unverified` with the probe's code as `cause`, the row is failed without a
   gateway model id, the proxy holds no model for that binding, and a client asking the proxy for
   that alias gets no structured call:
   - the wrong parser (the auto call comes back as `<tool_call>` markup)  -> tool_call_in_text
   - text JSON impersonating the protocol                                -> tool_call_in_text
   - truncation (finish `length`)                                        -> tool_call_truncated
   - arguments that violate the schema (a string for a boolean)          -> tool_arguments_invalid
   - another function's name                                             -> tool_name_invalid
5. Fault (Law 17): a failed probe whose removal does not happen (the removal answers residue; a
   gateway that refuses the delete) is FAILED `gateway_model_residue`, the row keeps the gateway
   model id, and the proxy really still holds that model -- the record is true, never "clean".
5c. FTF-1006-P3a-F1, `serving reconcile` on the real proxy and Postgres: the residue is removed
   (CLEARED, audited once, the row stays failed); an interrupted registration (a `registering` row
   past the grace period whose model is in the gateway) has its model removed and is finished
   `failed gateway_registration_interrupted`; a second run on either gives the same answer; a
   registration inside the grace period is refused and untouched.
5d. FTF-1006-P3a-F2 (ADV-3), on Postgres as the app role: a residue is pending until a
   `residue_cleared` audit follows it, an interrupted (claimed) binding too; another organization sees neither the residue nor the binding, and its
   audit cannot clear this organization's residue. A cleared residue is not retried by the stop.
5e. FTF-1006-P3a-F2 (row lock): a registration's residue_remains waits for the reconcile holding
   the binding row and lands after its residue_cleared (the binding pending again), past an
   engine's own shorter statement_timeout; tenant B cannot lock the row; a lock not granted in time
   writes nothing; a holder idle past its bound is ended and its residue_cleared never lands.
5f. FTF-1006-P3a-F3: a registration whose transaction began before the reconcile's still sorts
   its residue_remains after the reconcile's residue_cleared (stamped after the row lock, not at
   transaction start), so the binding stays pending.
6. A version without a recorded parser is REGISTERED without the probe (`tool_calls:
   not_served`; no tool request reached the engine); `serving unregister` removes it.
8. FTF-1006-P3a-F2 (ADV-4): a `serving start` ended by its signal unregisters its own deployment
   from the real proxy (binding `unregistered`, model no longer listed).
9. FTF-1008-P2, `python -m workers.deploy serving stage` / `serving unstage` on the same proxy,
   OpenBao and Postgres: a binding outside `sovra-staging/` is REFUSED
   (`alias_not_staging_namespace`), nothing written; a staging-namespace binding is QUALIFIED
   (`tool_calls: verified`) after ONE smoke chat call reached the engine through the proxy with the
   deployment's key, the row qualified with its evidence SHA-256; a second staging while one is
   live is `staging_in_use`; `unstage` withdraws it (again: `state_changed`; an unknown id:
   `not_found`); a later staging smokes the engine again (the gateway's cache never answers). The
   product's own `revoke_license` between the smoke and the commit leaves the staging FAILED with
   the gate's code (the commit re-reads it); a revoked licence or role (the product's
   `revoke_role`) is REFUSED before any write; an answer from another gateway entry is FAILED
   `smoke_wrong_model`, also with the binding's record intact; a gateway 5xx is BLOCKED
   `gateway_unavailable`; no role, tag or gateway model is written by any staging; a deployment
   no longer ready is REFUSED `deployment_not_ready`.
7. Neither the management key, the client key nor the minted engine key is in any command's
   output or any Factory table.

Needs SOVRA_DATABASE_URL (the migration owner), SOVRA_APP_DB_PASSWORD, SOVRA_LITELLM_PROXY_IMAGE or
SOVRA_LITELLM_PROXY_BIN, an OpenBao binary (`bao` on PATH or SOVRA_BAO_BINARY) and the pinned
engine environment (workers/deploy/vllm_engine; FTF1003_NO_ENGINE_IDENTITY=1 skips only the
engine identity check on a host without it, never in CI).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import ipaddress
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "apps" / "api"),
    str(ROOT / "tests" / "integration"),
    str(ROOT / "tests" / "tasks"),
]

import litellm_proxy_harness as harness  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

CID = "FTF-1006-P3b-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
QUESTION = "What is the status of order A-17? Include its history."


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2b = _load("ftf1006p2b_for_p3b", "tests/integration/test_ftf_1006_p2b_tool_serving.py")
p2f1 = _load("ftf1003p2f1_for_p3b", "tests/integration/test_ftf_1003_p2f1_openbao_key.py")
p3a = _load("ftf1006p3a_for_p3b", "tests/integration/test_ftf_1006_p3a_real_litellm.py")
p2i, p1 = p2b.p2i, p2b.p1
# the loaded proofs report into this proof
p2f1.check = p2b.check = check


def tool_message(answer: Any) -> tuple[dict[str, Any], str | None]:
    choice = ((answer or {}).get("choices") or [{}])[0] if isinstance(answer, dict) else {}
    return choice.get("message") or {}, choice.get("finish_reason")


def client_request(alias: str, choice: Any = "auto") -> dict[str, Any]:
    from workers.deploy.adapters.vllm_adapter import tool_call_compatibility_validation as tcv

    return {
        "model": alias,
        "messages": [{"role": "user", "content": QUESTION}],
        "tools": tcv._tools(),
        "tool_choice": choice,
    }


def main() -> None:  # noqa: PLR0915 -- one proof, in order
    import test_ftf_1201_registration_capability as route_proof
    from fastapi import FastAPI
    from packages.litellm_client import secret_manager_integration as smi
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from workers.deploy import __main__ as cli

    from app.auth.rbac_middleware import Role
    from app.litellm.connection_routes import build_litellm_connection_router

    migration_url = p2i._required_env("SOVRA_DATABASE_URL")
    app_url = p2i._app_role_url(migration_url, p2i._required_env("SOVRA_APP_DB_PASSWORD"))
    done = p2i._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({done.stderr[-300:]})", done.returncode == 0)
    if done.returncode != 0:
        sys.exit(1)
    owner = create_engine(migration_url)
    fx = p1.Fixture()
    work = Path(tempfile.mkdtemp(prefix="ftf1006p3b-"))
    bao, address, token, bao_ca = p2f1.start_openbao(work)
    procs: list[subprocess.Popen[str]] = []
    try:
        ids = p2i.seed(owner, fx)
        p2b.seed_tools(owner, fx, ids)
        org1, project = ids["org1"], ids["p1"]
        os.environ["SSL_CERT_FILE"] = bao_ca
        bao_config = smi.OpenBaoConfig.from_env(
            {"SOVRA_OPENBAO_ADDR": address, "SOVRA_OPENBAO_TOKEN": token}
        )
        host_ref = smi.store_secret_ref(
            config=bao_config,
            mount="secret",
            path="sovra/serving/p3b",
            field="api-key",
            value="sk-host-" + uuid.uuid4().hex,
        )
        fixture = route_proof._Fixture({"org1": org1})
        admin1 = fixture.header_for("org1", Role.ORGANIZATION_ADMIN)
        app = FastAPI()
        app.include_router(
            build_litellm_connection_router(
                sessionmaker(bind=create_engine(app_url)),
                principal_resolver=fixture.principal_resolver,
                role_lookup=fixture.role_lookup,
                secret_manager_config_factory=lambda: bao_config,
            )
        )
        with (
            route_proof._running_app(app) as api,
            harness.running_proxy(work / "proxy", migration_url) as proxy,
        ):
            # this run's two CAs (the proxy's and OpenBao's), trusted the product's normal way
            bundle = work / "bundle.pem"
            bundle.write_bytes(proxy.ca_bundle.read_bytes() + b"\n" + Path(bao_ca).read_bytes())
            os.environ["SSL_CERT_FILE"] = str(bundle)
            policy = ConnectionPolicy(
                name="ftf1006p3b-real-litellm",
                allowed_schemes=frozenset({"https"}),
                allowed_ports=frozenset({proxy.port}),
                explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
            )
            admin_key = harness.user_key(proxy, "sovra-p3b-mgmt", "proxy_admin")
            client_key = harness.user_key(proxy, "sovra-p3b-client", "internal_user")
            mgmt_ref = smi.store_secret_ref(
                config=bao_config,
                mount="secret",
                path="sovra/litellm/p3b-mgmt",
                field="key",
                value=admin_key,
            )
            inference_ref = smi.store_secret_ref(
                config=bao_config,
                mount="secret",
                path="sovra/litellm/p3b-inference",
                field="key",
                value="unused-" + uuid.uuid4().hex,
            )
            r = route_proof._request(
                api,
                "POST",
                f"/api/v1/organizations/{org1}/connections/litellm",
                principal=admin1,
                payload={"name": "gw-p3b", "base_url": proxy.base_url, "secret_ref": inference_ref},
            )
            connection_id = r.json()["id"]
            r = route_proof._request(
                api,
                "PATCH",
                f"/api/v1/organizations/{org1}/connections/litellm/{connection_id}",
                principal=admin1,
                payload={"management_secret_ref": mgmt_ref},
            )
            check(
                f"the management binding is set through the live route ({r.status})",
                r.status == 200,
            )

            run_dir = fx.base / "run"
            run_dir.mkdir()
            serving_config = fx.base / "serving.json"
            serving_config.write_text(json.dumps(p2i.SERVING))
            port = p2i.free_port()
            env = {k: v for k, v in os.environ.items() if k != "FTF1003_TEST_API_KEY"} | {
                "SOVRA_DATABASE_URL": app_url,
                "SOVRA_OPENBAO_ADDR": address,
                "SOVRA_OPENBAO_TOKEN": token,
                "SSL_CERT_FILE": str(bundle),
                "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
                "SOVRA_SERVING_PORT": str(port),
                "SOVRA_SERVING_ENGINE_PORT": str(p2i.free_port()),
                "SOVRA_SERVING_HEALTH_PORT": str(p2i.free_port()),
                "SOVRA_SERVING_API_KEY_REF": host_ref,
                "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
                "SOVRA_SERVING_RUN_DIR": str(run_dir),
                "SOVRA_SERVING_MIN_VRAM_GB": "8",
                "SOVRA_SERVING_PROBE_INTERVAL_S": "0.2",
                "SOVRA_SERVING_STOP_GRACE_S": "5",
                "SOVRA_SERVING_STARTUP_TIMEOUT_S": "180",
                "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
                "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'apps' / 'api'}",
            }
            scope = ["--organization-id", str(org1), "--project-id", str(project)]
            outputs: list[str] = []

            def start(
                key: str, version: Any, mode: str, extra: dict[str, str] | None = None
            ) -> subprocess.Popen[str]:
                proc = subprocess.Popen(
                    [sys.executable, str(p2i.HARNESS), "serving", "start", *scope,
                     "--model-version-id", str(version), "--deployment-key", key,
                     "--config", str(serving_config), "--min-free-storage-gb", "1"],
                    cwd=str(ROOT),
                    env={**env, **(extra or {}), "FTF1003_ENGINE_COMMAND": json.dumps([sys.executable, str(p2i.STAND_IN), mode])},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )  # fmt: skip
                procs.append(proc)
                return proc

            def ready_row(key: str) -> Any:
                deadline = time.monotonic() + 180
                while time.monotonic() < deadline:
                    with owner.connect() as conn:
                        row = conn.execute(
                            text(
                                f"SELECT id, state, engine_key_ref FROM {p2i.TABLE} WHERE deployment_key = :k AND state = 'ready'"
                            ),
                            {"k": key},
                        ).first()
                    if row is not None:
                        return row
                    time.sleep(0.3)
                return None

            def gateway(argv: list[str], **options: Any) -> tuple[int, dict[str, Any]]:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(
                        ["serving", argv[0], *scope, *argv[1:]],
                        env=env,
                        gateway_options={"policy": policy, **options},
                    )
                outputs.append(out.getvalue() + err.getvalue())
                lines = [line for line in out.getvalue().splitlines() if line.strip()]
                return code, json.loads(lines[-1]) if lines else {}

            def register(deployment: Any, alias: str, **options: Any) -> tuple[int, dict[str, Any]]:
                return gateway(
                    [
                        "register",
                        "--deployment-id",
                        str(deployment),
                        "--connection-id",
                        connection_id,
                        "--alias",
                        alias,
                    ],
                    **options,
                )

            def binding_row(binding: str) -> Any:
                if not binding:
                    return None
                rows = p3a._tenant_rows(
                    app_url, org1,
                    "SELECT state, failure_code, gateway_model_id FROM gateway_alias_bindings WHERE id = :b",
                    {"b": binding},
                )  # fmt: skip
                return tuple(rows[0]) if rows else None

            def gateway_ids() -> set[str] | None:
                status, listed = harness.call(proxy, "GET", "/model/info", proxy.master_key)
                if status != 200 or not isinstance(listed, dict):
                    return None
                return {
                    (e.get("model_info") or {}).get("id")
                    for e in listed.get("data", [])
                    if isinstance(e, dict)
                }

            def gone(model: Any) -> bool:
                listed = gateway_ids()
                return listed is not None and model not in listed

            def engine_record(row: Any) -> tuple[dict[str, Any], Path]:
                path = run_dir / str(row[0]) / "stand-in-record.json"
                record = json.loads(path.read_text())
                return record, Path(record["cwd"])

            def stop(row: Any, proc: subprocess.Popen[str]) -> dict[str, Any]:
                rc, out = p2i.run_cli(
                    ["serving", "stop", *scope, "--deployment-id", str(row[0])], env
                )
                proc.communicate(timeout=120)
                check(
                    f"stop -> TERMINATED ({rc} {out[-1:]})",
                    rc == 0 and out[-1].get("status") == "TERMINATED",
                )
                return out[-1]

            # 1. a version with a recorded parser, registered with the probe through the proxy
            proc = start("p3b-tools", ids["tools"], "tool_switch")
            row = ready_row("p3b-tools")
            check(
                "tools: the deployment reaches ready (P2b's round trip through the serving address)",
                row is not None,
            )
            if row is None:
                proc.kill()
                print(proc.communicate()[0][-3000:])
                return
            record, engine_cwd = engine_record(row)
            minted = smi.resolve_secret_ref(row[2], config=bao_config)
            before = len(record["requests"])
            alias = "acme/tools-1"
            code, answer = register(row[0], alias)
            model_id = answer.get("gateway_model_id")
            check(
                f"tools: `serving register` -> REGISTERED with tool_calls verified, exit 0 ({code}, {answer})",
                code == 0
                and answer.get("status") == "REGISTERED"
                and answer.get("tool_calls") == "verified",
            )
            check(
                "tools: the binding row is registered with the gateway model id",
                binding_row(answer.get("binding_id", "")) == ("registered", None, model_id),
            )
            record, _ = engine_record(row)
            probe = [
                r
                for r in record["requests"][before:]
                if r["method"] == "POST" and "tools" in r["body"]
            ]
            choices = [r["body"].get("tool_choice") for r in probe]
            check(
                f"tools: the engine received the probe from the PROXY -- auto call, forced call, tool result -- with the deployment's own key ({choices})",
                len(probe) == 3
                and choices[0] == "auto"
                and isinstance(choices[1], dict)
                and probe[2]["body"]["messages"][-1]["role"] == "tool"
                and all(r["auth"] for r in probe)
                and record["env"].get("VLLM_API_KEY") == minted,
            )
            check(
                "tools: the probe tag stayed at the proxy (no `user` or `metadata` reached the engine)",
                all("user" not in r["body"] and "metadata" not in r["body"] for r in probe),
            )
            # P3b advisory A4 (Control-plane ruling: no explicit max_tokens): the probe sends none,
            # and every probe request reached the engine bounded by the deployment's own front cap
            cap = p2i.SERVING["max_output_tokens"]
            check(
                f"tools: every probe request reached the engine bounded by the front's cap ({cap}), injected because the probe sends no max_tokens ({[r['body'].get('max_tokens') for r in probe]})",
                len(probe) == 3 and all(r["body"].get("max_tokens") == cap for r in probe),
            )
            check(
                f"tools: the proxy lists the gateway model ({model_id})",
                model_id in (gateway_ids() or set()),
            )

            # 2. acceptance: a client's AUTO tool request through the proxy gets a structured call
            seen = len(record["requests"])
            status, reply = harness.call(
                proxy, "POST", "/v1/chat/completions", client_key, client_request(alias)
            )
            message, finish = tool_message(reply)
            calls = message.get("tool_calls") or [{}]
            function = calls[0].get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "null")
            except ValueError:
                arguments = None
            check(
                f"acceptance: a client's tool_choice AUTO request through the proxy gets a structured call: the advertised name, the arguments the prompt asks for, finish tool_calls ({status}, {function.get('name')}, {arguments}, {finish})",
                status == 200
                and len(calls) == 1
                and function.get("name") == "lookup_order_status"
                and arguments == {"order_id": "A-17", "include_history": True}
                and finish == "tool_calls"
                and message.get("content") in (None, ""),
            )
            record, _ = engine_record(row)
            # only tool requests: the controller's periodic health checks also POST (FTF-1005 smoke)
            forwarded = [
                r
                for r in record["requests"][seen:]
                if r["method"] == "POST" and "tools" in r["body"]
            ]
            check(
                "acceptance: the engine got that request with tool_choice auto, through the proxy, with the deployment's key",
                len(forwarded) == 1
                and forwarded[0]["body"].get("tool_choice") == "auto"
                and forwarded[0]["auth"],
            )

            # FTF-1006-P3a-F1 (P3b advisory A1): the gateway's own spend log holds the probe's
            # requests under the probe tag (`end_user` and `request_tags`), so they are never a
            # tenant's usage. The proxy writes its spend logs in batches (this waits for them) and
            # keys each row on the backend's response id, which the stand-in engine repeats, so
            # its three requests land as one row here
            import psycopg

            tagged: list[Any] = []
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and not tagged:
                with contextlib.suppress(psycopg.Error), psycopg.connect(proxy.database) as pg:
                    tagged = pg.execute(
                        'SELECT end_user, request_tags::text FROM "LiteLLM_SpendLogs" '
                        "WHERE request_tags::text LIKE '%sovra-registration-probe%'"
                    ).fetchall()
                if not tagged:
                    time.sleep(3)
            check(
                f"spend log: the gateway recorded the registration probe under the probe tag (end_user and request_tags), never as a tenant's ({len(tagged)} row(s))",
                len(tagged) >= 1
                and all(
                    user == "sovra-registration-probe" and "sovra-registration-probe" in tags
                    for user, tags in tagged
                ),
            )

            # 3. unregister removes the alias
            code, answer = gateway(["unregister", "--deployment-id", str(row[0])])
            check(
                f"tools: `serving unregister` -> UNREGISTERED ({code}, {answer})",
                code == 0
                and [b.get("status") for b in answer.get("bindings", [])] == ["UNREGISTERED"],
            )
            check("tools: the proxy no longer lists the model", gone(model_id))

            # 9. FTF-1008-P2: `serving stage` / `serving unstage` on the real proxy, OpenBao and
            # Postgres. A staging writes only its own row: never a role, a tag, or a gateway alias
            from packages.litellm_client.gateway_model_registration import gateway_http
            from workers.deploy import staging_deployment as sd
            from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
                ToolCallCompatibility,
            )

            version = ids["tools"]
            from workers.deploy.staging_deployment_binding import gateway_http_with_headers

            real_http = gateway_http(policy)
            chat_http = gateway_http_with_headers(policy)

            def stage(binding: Any, **options: Any) -> tuple[int, dict[str, Any]]:
                return gateway(
                    ["stage", "--deployment-id", str(row[0]), "--binding-id", str(binding)],
                    **options,
                )

            def stagings() -> list[tuple[Any, ...]]:
                return [
                    tuple(r)
                    for r in p3a._tenant_rows(
                        app_url, org1,
                        "SELECT id::text, state, failure_code, smoke_evidence_sha256 "
                        "FROM deployment_stagings WHERE serving_deployment_id = :d ORDER BY created_at",
                        {"d": row[0]},
                    )
                ]  # fmt: skip

            def roles() -> list[tuple[str, ...]]:
                with owner.connect() as conn:
                    found = conn.execute(
                        text(
                            "SELECT id, role, model_version_id, revoked_at FROM model_role_assignments"
                        )
                    ).all()
                return sorted(tuple(map(str, r)) for r in found)

            artifact_sql = (
                "FROM trainable_artifacts WHERE id = "
                "(SELECT trainable_artifact_id FROM model_versions WHERE id = :v)"
            )
            with owner.connect() as conn:
                artifact_id, licence_by, licence_at = conn.execute(
                    text(f"SELECT id, license_accepted_by, license_accepted_at {artifact_sql}"),
                    {"v": version},
                ).one()

            def revoke_licence(lock_timeout: str | None = None) -> None:
                """The product's own revocation, as the app role (FTF-0305 `revoke_license`):
                the licence fields cleared and a ready artifact moved back to `registered`."""
                from app.artifacts.artifact_crud import ActorInfo, revoke_license
                from app.db.tenant_context import TenantContext, tenant_scoped_session_for

                with tenant_scoped_session_for(
                    sessionmaker(bind=create_engine(app_url)), TenantContext(organization_id=org1)
                ) as session:
                    if lock_timeout:
                        session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
                    revoke_license(
                        session, TenantContext(organization_id=org1), artifact_id,
                        actor=ActorInfo(actor_type="user", actor_id="p2-proof", request_id="p2"),
                    )  # fmt: skip

            def restore_licence() -> None:
                with owner.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE trainable_artifacts SET license_accepted_by = :by, "
                            "license_accepted_at = :at, status = 'ready' WHERE id = :a"
                        ),
                        {"by": licence_by, "at": licence_at, "a": artifact_id},
                    )

            def set_roles(active: bool, lock_timeout: str | None = None) -> None:
                """The product's own role surface, as the app role: `revoke_role` (a revoked
                assignment never changes) and `assign_role` (a new assignment)."""
                from app.db.tenant_context import TenantContext, tenant_scoped_session_for
                from app.model_versions.model_role_crud import assign_role, revoke_role
                from app.model_versions.model_version_crud import ActorInfo as VersionActor

                context = TenantContext(organization_id=org1)
                actor = VersionActor(actor_type="user", actor_id="p2-proof", request_id="p2")
                scope_ids = {
                    "project_id": project,
                    "model_version_id": version,
                    "role": "candidate",
                }
                with tenant_scoped_session_for(
                    sessionmaker(bind=create_engine(app_url)), context
                ) as session:
                    if lock_timeout:
                        session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
                    if active:
                        assign_role(
                            session, context, **scope_ids, actor=actor,
                            idempotency_key=f"p2-{uuid.uuid4().hex}",
                        )  # fmt: skip
                    else:
                        revoke_role(session, context, **scope_ids, actor=actor)

            def smokes(since: int) -> list[dict[str, Any]]:
                found, _ = engine_record(row)
                return [
                    r
                    for r in found["requests"][since:]
                    if r["method"] == "POST"
                    and "tools" not in r["body"]
                    and "Staging smoke" in json.dumps(r["body"])
                ]

            code, answer = register(row[0], "acme/tools-2")
            outside = answer.get("binding_id", "")
            roles_before = roles()
            listed_before = gateway_ids()
            code, answer = stage(outside)
            check(
                f"stage: a binding outside the staging namespace is REFUSED alias_not_staging_namespace, exit 3, nothing written ({code}, {answer})",
                code == 3
                and answer.get("status") == "REFUSED"
                and answer.get("code") == "alias_not_staging_namespace"
                and stagings() == [],
            )
            gateway(["unregister", "--deployment-id", str(row[0])])
            # FTF-1008-P2-F1 (A6): an alias that is only the namespace registers (the gateway's
            # alias rule admits it) but names nothing to stage
            code, answer = register(row[0], sd.STAGING_NAMESPACE)
            code, answer = stage(answer.get("binding_id", ""))
            check(
                f"stage: a binding whose alias is only `sovra-staging/` is REFUSED staging_alias_invalid, nothing written ({code}, {answer})",
                code == 3 and answer.get("code") == "staging_alias_invalid" and stagings() == [],
            )
            gateway(["unregister", "--deployment-id", str(row[0])])
            code, answer = register(row[0], f"{sd.STAGING_NAMESPACE}tools-1")
            staged_binding = answer.get("binding_id", "")
            staged_model = answer.get("gateway_model_id")
            check(
                f"stage: a binding in the staging namespace is REGISTERED ({code}, {answer})",
                code == 0 and answer.get("status") == "REGISTERED",
            )
            listed_before = gateway_ids()
            seen = len(engine_record(row)[0]["requests"])
            code, answer = stage(staged_binding)
            rows = stagings()
            check(
                f"stage: QUALIFIED with tool_calls verified, exit 0, on the binding's gateway model ({code}, {answer})",
                code == 0
                and answer.get("status") == "QUALIFIED"
                and answer.get("tool_calls") == "verified"
                and answer.get("gateway_model_id") == staged_model
                and answer.get("alias") == f"{sd.STAGING_NAMESPACE}tools-1",
            )
            check(
                f"stage: the row is qualified with a SHA-256 of the smoke's evidence ({rows})",
                len(rows) == 1
                and rows[0][1:3] == ("qualified", None)
                and len(rows[0][3] or "") == 64,
            )
            first = smokes(seen)
            check(
                f"stage: the engine received exactly one smoke chat call, from the proxy, with the deployment's key ({len(first)})",
                len(first) == 1 and first[0]["auth"] and first[0]["body"].get("model") == p2b.BASE,
            )
            check(
                "stage: no role, tag or gateway model was written (roles and the proxy's model list unchanged)",
                roles() == roles_before and gateway_ids() == listed_before,
            )
            code, answer = stage(staged_binding)
            check(
                f"stage: a second staging while one is qualified is BLOCKED staging_in_use ({code}, {answer})",
                code == 3 and answer.get("code") == "staging_in_use" and len(stagings()) == 1,
            )
            code, answer = gateway(["unstage", "--staging-id", rows[0][0]])
            check(
                f"unstage: WITHDRAWN, the row withdrawn, the binding left registered ({code}, {answer})",
                code == 0
                and answer.get("status") == "WITHDRAWN"
                and stagings()[0][1] == "withdrawn"
                and (binding_row(staged_binding) or ("",))[0] == "registered",
            )
            code, answer = gateway(["unstage", "--staging-id", rows[0][0]])
            check(
                f"unstage: a withdrawn staging cannot be withdrawn again (state_changed) ({code}, {answer})",
                code == 3 and answer.get("code") == "state_changed",
            )
            code, answer = gateway(["unstage", "--staging-id", str(uuid.uuid4())])
            check(
                f"unstage: an unknown staging id is not_found ({code}, {answer})",
                code == 3 and answer.get("code") == "not_found",
            )
            seen = len(engine_record(row)[0]["requests"])
            code, answer = stage(staged_binding)
            check(
                f"stage: a later staging smokes again -- the gateway's cache never answers for the engine ({code}, {len(smokes(seen))})",
                code == 0 and answer.get("status") == "QUALIFIED" and len(smokes(seen)) == 1,
            )
            gateway(["unstage", "--staging-id", str(answer.get("staging_id"))])

            # the binding's gateway model id routed to something other than the recorded version
            # (an adapter route loaded beside the base): refused before anything is written
            with owner.connect() as conn:
                endpoint = conn.execute(
                    text(f"SELECT endpoint FROM {p2i.TABLE} WHERE id = :d"), {"d": row[0]}
                ).scalar_one()

            def route_entry(served_route: str) -> None:
                harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": staged_model})
                harness.call(
                    proxy, "POST", "/model/new", proxy.master_key,
                    {"model_name": f"{sd.STAGING_NAMESPACE}tools-1", "model_info": {"id": staged_model},
                     "litellm_params": {"model": f"openai/{served_route}",
                                        "api_base": f"http://{endpoint}/v1", "api_key": minted}},
                )  # fmt: skip

            count = len(stagings())
            route_entry("acme-adapter-1")
            try:
                code, answer = stage(staged_binding)
            finally:
                route_entry(p2b.BASE)
            check(
                f"stage: a binding whose gateway model id routes to an adapter beside the base is REFUSED binding_not_recorded_version, nothing written ({code}, {answer})",
                code == 3
                and answer.get("status") == "REFUSED"
                and answer.get("code") == "binding_not_recorded_version"
                and len(stagings()) == count,
            )
            code, answer = stage(staged_binding)
            check(
                f"stage: the entry routed back to the recorded version qualifies again ({code}, {answer})",
                code == 0 and answer.get("status") == "QUALIFIED",
            )
            gateway(["unstage", "--staging-id", str(answer.get("staging_id"))])

            # FTF-1008-P2-F1 (N2, N3): the binding's OWN entry -- the deployment's engine -- answers
            # the smoke without a completion (the stand-in told so through its tool_switch file):
            # no choice, then a blank message. Never qualified
            smoke_switch = engine_cwd / "tool-mode"
            for smoke_mode, label in (
                ("smoke_empty", "no choice"),
                ("smoke_blank", "a blank message"),
            ):
                smoke_switch.write_text(smoke_mode)
                try:
                    code, answer = stage(staged_binding)
                finally:
                    smoke_switch.unlink()
                check(
                    f"stage: the binding's own entry answering the smoke with {label} is FAILED smoke_no_completion ({code}, {answer})",
                    code == 3
                    and answer.get("code") == "smoke_no_completion"
                    and answer.get("gateway_model_id") == staged_model
                    and stagings()[-1][1:4] == ("failed", "smoke_no_completion", None),
                )

            # FTF-1008-P2-F1 (A1): a stage interrupted mid-smoke (the operator's Ctrl-C: nothing
            # after it runs) leaves its row `staging`. `unstage` refuses it while it may still be
            # running, then ends it `failed stage_interrupted`, and the deployment stages again
            def interrupted(base_url: str, model: str, key: str, nonce: str) -> Any:
                raise KeyboardInterrupt

            try:
                stage(staged_binding, gateway_chat=interrupted)
                crashed = False
            except KeyboardInterrupt:
                crashed = True
            left_row = stagings()[-1]
            code, answer = stage(staged_binding)
            check(
                f"stage: an interrupted stage leaves its row staging, and the deployment cannot be staged again (staging_in_use) ({crashed}, {left_row[1:3]}, {answer})",
                crashed
                and left_row[1:3] == ("staging", None)
                and answer.get("code") == "staging_in_use",
            )
            code, answer = gateway(["unstage", "--staging-id", left_row[0]])
            check(
                f"unstage: a stuck staging younger than the bound is refused staging_in_progress, untouched ({code}, {answer})",
                code == 3
                and answer.get("code") == "staging_in_progress"
                and stagings()[-1][1] == "staging",
            )
            time.sleep(1.5)
            code, answer = gateway(
                ["unstage", "--staging-id", left_row[0]],
                staging_interrupt_after=timedelta(seconds=1),
            )
            check(
                f"unstage: past the bound (the database's clock) it is INTERRUPTED, the row failed stage_interrupted ({code}, {answer}, {stagings()[-1][1:3]})",
                code == 0
                and answer.get("status") == "INTERRUPTED"
                and stagings()[-1][1:4] == ("failed", "stage_interrupted", None),
            )
            code, answer = stage(staged_binding)
            check(
                f"stage: after the interruption the deployment stages again ({code}, {answer})",
                code == 0 and answer.get("status") == "QUALIFIED",
            )
            code, withdrawn_answer = gateway(
                ["unstage", "--staging-id", str(answer.get("staging_id"))],
                staging_interrupt_after=timedelta(seconds=1),
            )
            check(
                f"unstage: a qualified staging is withdrawn, never interrupted, whatever the bound ({code}, {withdrawn_answer})",
                code == 0 and withdrawn_answer.get("status") == "WITHDRAWN",
            )

            # the licence revoked between the smoke and the commit: the commit re-reads it
            def probe_then_revoke(base_url: str, model: str, key: str) -> Any:
                report = ToolCallCompatibility(http=real_http).check_gateway(
                    base_url=base_url, model=model, api_key=key
                )
                revoke_licence()
                return report

            try:
                code, answer = stage(staged_binding, gateway_probe=probe_then_revoke)
            finally:
                restore_licence()
            check(
                f"stage: a licence revoked between the smoke and the commit leaves the staging FAILED artifact_not_usable (the gate re-read at commit) ({code}, {answer}, {stagings()[-1][1:3]})",
                code == 3
                and answer.get("status") == "FAILED"
                and answer.get("code") == "artifact_not_usable"
                and stagings()[-1][1:4] == ("failed", "artifact_not_usable", None),
            )
            count = len(stagings())
            revoke_licence()
            try:
                code, answer = stage(staged_binding)
            finally:
                restore_licence()
            check(
                f"stage: a revoked licence is REFUSED artifact_not_usable before anything is written ({code}, {answer})",
                code == 3
                and answer.get("code") == "artifact_not_usable"
                and len(stagings()) == count,
            )
            check(
                "stage: the stagings so far wrote no role (the proof's own role change follows)",
                roles() == roles_before,
            )
            set_roles(False)
            try:
                code, answer = stage(staged_binding)
            finally:
                set_roles(True)
                roles_before = roles()
            check(
                f"stage: a revoked role is REFUSED model_version_not_approved before anything is written ({code}, {answer})",
                code == 3
                and answer.get("code") == "model_version_not_approved"
                and len(stagings()) == count,
            )

            # the commit's locks (lock_gate_rows, as the app role): while they are held, the
            # product's own revocations wait for that transaction -- they cannot land between the
            # gate's re-read and the commit -- and go through once it ends
            from sqlalchemy.exc import OperationalError
            from workers.deploy.staging_gate import lock_gate_rows

            from app.db.tenant_context import TenantContext, tenant_scoped_session_for

            def lock_waits(revoke: Any) -> bool:
                try:
                    revoke()
                except OperationalError as exc:
                    return getattr(exc.orig, "sqlstate", None) == "55P03"  # lock_not_available
                return False

            context1 = TenantContext(organization_id=org1)
            with tenant_scoped_session_for(
                sessionmaker(bind=create_engine(app_url)), context1
            ) as gate_locks:
                lock_gate_rows(gate_locks, context1, project, version)
                licence_waits = lock_waits(lambda: revoke_licence("700ms"))
                role_waits = lock_waits(lambda: set_roles(False, "700ms"))
            check(
                f"stage: while the commit's locks are held, revoke_license and revoke_role wait (lock_not_available under a short lock_timeout) ({licence_waits}, {role_waits})",
                licence_waits and role_waits,
            )
            try:
                revoke_licence("5s")
                set_roles(False, "5s")
                with owner.connect() as conn:
                    after = conn.execute(
                        text(
                            "SELECT (SELECT license_accepted_at IS NULL FROM trainable_artifacts WHERE id = :a), "
                            "(SELECT count(*) FROM model_role_assignments WHERE model_version_id = :v AND revoked_at IS NULL)"
                        ),
                        {"a": artifact_id, "v": version},
                    ).one()
            finally:
                restore_licence()
                set_roles(True)
                roles_before = roles()
            check(
                f"stage: once that transaction ends, both revocations go through ({tuple(after)})",
                tuple(after) == (True, 0),
            )

            # an answer from another gateway model (the foreign backend behind its own id) fails
            foreign_port = _correct_backend()
            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/foreign", "model_info": {"id": "foreign-1"},
                 "litellm_params": {"model": "openai/foreign-model",
                                    "api_base": f"http://127.0.0.1:{foreign_port}/v1", "api_key": "x"}},
            )  # fmt: skip

            def chat_to(model: str) -> Any:
                def chat(base_url: str, _model: str, key: str, nonce: str) -> Any:
                    return sd.gateway_chat(chat_http, base_url, model, key, nonce)

                return chat

            code, answer = stage(staged_binding, gateway_chat=chat_to("foreign-1"))
            check(
                f"stage: a smoke answered by another gateway model is FAILED smoke_wrong_model ({code}, {answer})",
                code == 3
                and answer.get("code") == "smoke_wrong_model"
                and stagings()[-1][1:3] == ("failed", "smoke_wrong_model"),
            )

            # the chat answered by another gateway entry while the gateway's record of the
            # binding's id is right: only the answer's own headers (the entry and backend that
            # answered) can tell, and they do
            def answered_by(other: str) -> Any:
                def http(method: str, url: str, *, headers: Any, body: Any = None) -> Any:
                    if method == "POST":
                        body = json.dumps({**json.loads(body), "model": other}).encode()
                    return chat_http(method, url, headers=headers, body=body)

                def chat(base_url: str, model: str, key: str, nonce: str) -> Any:
                    return sd.gateway_chat(http, base_url, model, key, nonce)

                return chat

            code, answer = stage(staged_binding, gateway_chat=answered_by("foreign-1"))
            check(
                f"stage: an answer from another gateway entry, the binding's record intact, is FAILED smoke_wrong_model ({code}, {answer})",
                code == 3
                and answer.get("code") == "smoke_wrong_model"
                and stagings()[-1][1:3] == ("failed", "smoke_wrong_model"),
            )
            # the gateway answers 5xx (its backend unreachable): blocked, never qualified (Law 17)
            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/dead", "model_info": {"id": "dead-1"},
                 "litellm_params": {"model": f"openai/{p2b.BASE}",
                                    "api_base": f"http://127.0.0.1:{p2i.free_port()}/v1", "api_key": "x"}},
            )  # fmt: skip
            status = sd.gateway_chat(chat_http, proxy.base_url, "dead-1", admin_key, "probe").status
            code, answer = stage(staged_binding, gateway_chat=chat_to("dead-1"))
            check(
                f"stage: a gateway answering 5xx ({status}) leaves the staging BLOCKED gateway_unavailable ({code}, {answer})",
                status >= 500
                and code == 3
                and answer.get("status") == "BLOCKED"
                and answer.get("code") == "gateway_unavailable"
                and stagings()[-1][1:3] == ("blocked", "gateway_unavailable"),
            )
            # a 200 that carries no completion (an empty `choices`, relayed by the proxy as 200
            # with this entry's headers): never a passed smoke (pre-review r1)
            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/empty", "model_info": {"id": "empty-1"},
                 "litellm_params": {"model": f"openai/{p2b.BASE}",
                                    "api_base": f"http://127.0.0.1:{_empty_backend()}/v1", "api_key": "x"}},
            )  # fmt: skip
            empty = sd.gateway_chat(chat_http, proxy.base_url, "empty-1", admin_key, "probe")
            code, answer = stage(staged_binding, gateway_chat=chat_to("empty-1"))
            check(
                f"stage: a 200 without a completion ({empty.status}, completed {empty.completed}) is FAILED smoke_no_completion ({code}, {answer})",
                empty.status == 200
                and empty.completed is False
                and code == 3
                and answer.get("code") == "smoke_no_completion"
                and stagings()[-1][1:3] == ("failed", "smoke_no_completion"),
            )
            harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": "empty-1"})
            harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": "foreign-1"})

            # FTF-1008-P2-F2 (R1): the gateway answers the smoke but 5xx on the tool-call round
            # trip (that round trip addressed to the unreachable entry): an outage, blocked --
            # never a tool-call verdict
            import packages.litellm_client.gateway_model_registration as registration_module

            real_gateway_http = registration_module.gateway_http

            def tool_round_trip_to(entry: str) -> Any:
                """The command's own gateway transport, its tool-call requests (and only those)
                addressed to `entry`: the command's default probe runs unchanged."""

                def transport(policy: Any) -> Any:
                    inner = real_gateway_http(policy)

                    def http(method: str, url: str, *, headers: Any, body: Any = None) -> Any:
                        if method == "POST" and body and b'"tools"' in body:
                            body = json.dumps({**json.loads(body), "model": entry}).encode()
                        return inner(method, url, headers=headers, body=body)

                    return http

                return transport

            registration_module.gateway_http = tool_round_trip_to("dead-1")
            try:
                code, answer = stage(staged_binding)
            finally:
                registration_module.gateway_http = real_gateway_http
            check(
                f"stage: a gateway that answers 5xx only on the tool-call round trip leaves the staging BLOCKED gateway_unavailable ({code}, {answer})",
                code == 3
                and answer.get("status") == "BLOCKED"
                and answer.get("code") == "gateway_unavailable"
                and answer.get("cause") == "tool_call_request_failed"
                and stagings()[-1][1:3] == ("blocked", "gateway_unavailable"),
            )
            harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": "dead-1"})
            check(
                "stage: the later stagings wrote no role, tag or gateway model either",
                roles() == roles_before and gateway_ids() == listed_before,
            )
            code, answer = gateway(["unregister", "--deployment-id", str(row[0])])
            check(
                f"stage: `serving unregister` removes the staging binding ({code}, {answer})",
                code == 0
                and [b.get("status") for b in answer.get("bindings", [])] == ["UNREGISTERED"]
                and gone(staged_model),
            )

            # FTF-1008-P2-F2 (R3): the binding unregistered while a stage runs. After the smoke
            # and before the commit, the commit's re-read refuses it (failed). Inside the commit,
            # after that re-read (the binding row is never locked: FTF-1006-P3a-F2), it
            # qualifies by design, and staging_still_valid then answers binding_not_registered
            from workers.deploy import staging_deployment_binding as staging_binding_module

            staging_binding: Any = staging_binding_module

            from app.db.tenant_context import TenantContext as StagingContext
            from app.db.tenant_context import tenant_scoped_session_for as staging_session
            from app.serving import deployment_staging_store as staging_store

            def unregister_all() -> list[Any]:
                code, answer = gateway(["unregister", "--deployment-id", str(row[0])])
                return [b.get("status") for b in answer.get("bindings", [])]

            code, answer = register(row[0], f"{sd.STAGING_NAMESPACE}tools-r3a")
            r3a = answer.get("binding_id", "")
            unregistered: list[Any] = []

            def probe_then_unregister(base_url: str, model: str, key: str) -> Any:
                report = sd.probe_gateway(ToolCallCompatibility, real_http, base_url, model, key)
                unregistered.extend(unregister_all())
                return report

            code, answer = stage(r3a, gateway_probe=probe_then_unregister)
            check(
                f"stage: a binding unregistered after the smoke, before the commit, is caught by the commit's re-read: FAILED binding_not_registered ({unregistered}, {code}, {answer})",
                unregistered == ["UNREGISTERED"]
                and code == 3
                and answer.get("code") == "binding_not_registered"
                and stagings()[-1][1:4] == ("failed", "binding_not_registered", None),
            )
            code, answer = register(row[0], f"{sd.STAGING_NAMESPACE}tools-r3b")
            r3b = answer.get("binding_id", "")
            real_gate = staging_binding.serving_gate
            in_window: list[Any] = []

            gate_calls: list[int] = []

            def gate_after_unregister(*args: Any) -> None:
                # the gate runs twice: before anything is written, then inside qualify_staging,
                # where the binding was just re-read and found registered. There the product's
                # own unregister lands, before the commit
                gate_calls.append(1)
                if len(gate_calls) == 2:
                    in_window.extend(unregister_all())
                real_gate(*args)

            staging_binding.serving_gate = gate_after_unregister
            try:
                code, answer = stage(r3b)
            finally:
                staging_binding.serving_gate = real_gate
            window_staging = answer.get("staging_id")
            window_answer = (code, answer)
            still: Any = None
            if window_staging:
                context1 = StagingContext(organization_id=org1)
                with staging_session(
                    sessionmaker(bind=create_engine(app_url)), context1
                ) as session:
                    still = staging_store.staging_still_valid(
                        session, context1, uuid.UUID(str(window_staging))
                    )
            check(
                f"stage: a binding unregistered inside the commit, after its re-read, QUALIFIES by design ({in_window}, {window_answer})",
                in_window == ["UNREGISTERED"]
                and len(gate_calls) == 2
                and window_answer[0] == 0
                and window_answer[1].get("status") == "QUALIFIED",
            )
            check(
                f"stage: staging_still_valid then answers (False, binding_not_registered) ({still})",
                still == (False, "binding_not_registered"),
            )
            code, answer = gateway(["unstage", "--staging-id", str(window_staging)])
            check(
                f"unstage: that staging is withdrawn ({code}, {answer})",
                code == 0 and answer.get("status") == "WITHDRAWN",
            )

            # 4. negative acceptance, live: the engine's tool behaviour changes after readiness
            switch = engine_cwd / "tool-mode"
            for mode, cause, label in (
                (
                    "tool_text_auto",
                    "tool_call_in_text",
                    "the wrong parser (markup in content on the auto call)",
                ),
                ("tool_json_text", "tool_call_in_text", "text JSON impersonating the protocol"),
                ("tool_truncated", "tool_call_truncated", "truncation"),
                ("tool_bad_args", "tool_arguments_invalid", "schema-violating arguments"),
                ("tool_wrong_name", "tool_name_invalid", "another function's name"),
            ):
                switch.write_text(mode)
                code, answer = register(row[0], f"acme/neg-{mode.replace('_', '-')}")
                binding = answer.get("binding_id", "")
                listed = gateway_ids()
                check(
                    f"negative {label}: FAILED gateway_tool_call_unverified, cause {cause}, exit 3 ({code}, {answer})",
                    code == 3
                    and answer.get("status") == "FAILED"
                    and answer.get("code") == "gateway_tool_call_unverified"
                    and answer.get("cause") == cause,
                )
                check(
                    f"negative {label}: the row is failed without a gateway model id, and the proxy holds no model for it",
                    binding_row(binding) == ("failed", "gateway_tool_call_unverified", None)
                    and listed is not None
                    and f"sovra-{binding}" not in listed,
                )
                status, reply = harness.call(
                    proxy,
                    "POST",
                    "/v1/chat/completions",
                    client_key,
                    client_request(f"acme/neg-{mode.replace('_', '-')}"),
                )
                check(
                    f"negative {label}: a client asking the proxy for that alias gets no structured call ({status})",
                    status != 200 and not tool_message(reply)[0].get("tool_calls"),
                )
            # the change is the engine's, for every caller: the serving address answers alike
            switch.write_text("tool_json_text")
            record, _ = engine_record(row)
            key_for_direct = record["env"].get("VLLM_API_KEY")
            status, reply = _direct(port, key_for_direct, client_request(p2b.BASE))
            message, _ = tool_message(reply)
            check(
                f"negative: the serving address itself answers the same text, whoever calls ({status})",
                status == 200
                and not message.get("tool_calls")
                and '"name"' in (message.get("content") or ""),
            )

            # 4b. an alias the gateway already serves for a model this registration does not own
            # (an operator's model, or another connection's registration): the gateway would
            # balance the alias over both, so registration refuses it and writes nothing
            correct_port = _correct_backend()
            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/shared", "model_info": {"id": "foreign-correct"},
                 "litellm_params": {"model": f"openai/{p2b.BASE}", "api_base": f"http://127.0.0.1:{correct_port}/v1", "api_key": "foreign"}},
            )  # fmt: skip
            before_ids = gateway_ids() or set()
            _, foreign_before = harness.call(
                proxy, "GET", "/model/info?litellm_model_id=foreign-correct", proxy.master_key
            )
            code, answer = register(row[0], "acme/shared")
            check(
                f"alias in use: an alias the gateway already serves -> BLOCKED gateway_alias_in_use, exit 3 ({code}, {answer})",
                code == 3
                and answer.get("status") == "BLOCKED"
                and answer.get("code") == "gateway_alias_in_use",
            )
            _, foreign_after = harness.call(
                proxy, "GET", "/model/info?litellm_model_id=foreign-correct", proxy.master_key
            )
            check(
                "alias in use: the foreign model is untouched and the gateway gained no model",
                foreign_after == foreign_before and (gateway_ids() or set()) == before_ids,
            )
            check(
                "alias in use: the row is blocked gateway_alias_in_use without a gateway model id",
                binding_row(answer.get("binding_id", ""))
                == ("blocked", "gateway_alias_in_use", None),
            )
            # the probe itself is addressed to the registered model id, never the alias: through
            # the real proxy, the foreign model answers its alias while the probe on the alias
            # cannot tell the two apart

            on_alias = ToolCallCompatibility(http=gateway_http(policy)).check_gateway(
                base_url=proxy.base_url, model="acme/shared", api_key=admin_key
            )
            check(
                f"alias in use: a probe on the shared alias is answered by the foreign model ({on_alias.code}) -- why the probe never uses the alias",
                on_alias.ok is True,
            )
            harness.call(
                proxy, "POST", "/model/delete", proxy.master_key, {"id": "foreign-correct"}
            )

            # 5. fault: a failed probe whose removal does not happen is the residue, recorded
            switch.write_text("tool_truncated")
            from packages.litellm_client.gateway_model_registration import GatewayAnswer

            code, answer = register(
                row[0],
                "acme/residue-1",
                gateway_remove=lambda **_: GatewayAnswer("failed", "gateway_model_residue"),
            )
            binding = answer.get("binding_id", "")
            residue_id = f"sovra-{binding}"
            check(
                f"fault: a removal that does not happen -> FAILED gateway_model_residue with the gateway model id ({code}, {answer})",
                code == 3
                and answer.get("code") == "gateway_model_residue"
                and answer.get("gateway_model_id") == residue_id
                and answer.get("cause") == "tool_call_truncated",
            )
            check(
                "fault: the row is failed gateway_model_residue and keeps the gateway model id; the proxy really still holds it",
                binding_row(binding) == ("failed", "gateway_model_residue", residue_id)
                and residue_id in (gateway_ids() or set()),
            )

            # FTF-1006-P3a-F1: `serving reconcile` clears the residue (audit only; `failed` is final)
            def reconcile(binding_id: str) -> tuple[int, dict[str, Any]]:
                return gateway(
                    ["reconcile", "--deployment-id", str(row[0]), "--binding-id", binding_id]
                )

            code, cleared = reconcile(binding)
            check(
                f"reconcile: the residue is removed from the real proxy -> CLEARED, the row unchanged ({code}, {cleared})",
                code == 0
                and cleared.get("status") == "CLEARED"
                and gone(residue_id)
                and binding_row(binding) == ("failed", "gateway_model_residue", residue_id),
            )
            code, again = reconcile(binding)
            check(
                f"reconcile: a second run on the cleared residue gives the same answer ({again})",
                (code, again) == (0, cleared),
            )
            audits = p3a._tenant_rows(
                app_url, org1,
                "SELECT action FROM audit_events WHERE resource_id = :b AND action LIKE 'gateway_alias_binding.residue%'",
                {"b": binding},
            )  # fmt: skip
            check(
                f"reconcile: the clearing is audited once ({[a[0] for a in audits]})",
                [a[0] for a in audits] == ["gateway_alias_binding.residue_cleared"],
            )

            # FTF-1006-P3a-F2 (ADV-3): the store's pending-residue rule over real rows and audit
            # rows, read as the tenant-scoped app role; another organization sees none of it
            from workers.deploy import gateway_registration as gr
            from workers.deploy.gateway_registration_binding import SqlRegistrationStore

            store1 = SqlRegistrationStore(
                sessionmaker(bind=create_engine(app_url)), org1, request_id="p3b-adv3"
            )
            store2 = SqlRegistrationStore(
                sessionmaker(bind=create_engine(app_url)), ids["org2"], request_id="p3b-adv3"
            )
            check(
                "ADV-3: the cleared residue is no longer pending for its organization",
                uuid.UUID(binding) not in store1.residues(row[0]),
            )

            def failed_row(code: str, alias_name: str) -> uuid.UUID:
                new = uuid.uuid4()
                with owner.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO gateway_alias_bindings (id, organization_id, project_id, deployment_id, connection_id, "
                            "alias, engine_endpoint, gateway_model_id, state, failure_code, created_by) VALUES (:i, :o, :p, :d, :c, "
                            ":a, :e, :g, 'failed', :f, 'worker:gateway-registration')"
                        ),
                        {"i": str(new), "o": str(org1), "p": str(project), "d": str(row[0]), "c": connection_id,
                         "a": alias_name, "e": f"127.0.0.1:{port}", "g": f"sovra-{new}", "f": code},
                    )  # fmt: skip
                return new

            pending = failed_row("gateway_model_residue", "acme/pending-residue")
            check(
                "ADV-3: an uncleared gateway_model_residue binding is pending for its own organization",
                pending in store1.residues(row[0]),
            )
            check(
                "ADV-3: tenant B (another organization's app-role store) sees neither the residue nor the binding",
                store2.residues(row[0]) == [] and store2.binding(row[0], pending) is None,
            )
            store2.audit(pending, gr.RESIDUE_CLEARED)
            check(
                "ADV-3: tenant B's residue_cleared audit about the binding does not clear tenant A's residue",
                pending in store1.residues(row[0]),
            )
            store1.audit(pending, gr.RESIDUE_REMAINS)
            check("ADV-3: residue_remains keeps it pending", pending in store1.residues(row[0]))
            store1.audit(pending, gr.RESIDUE_CLEARED)
            check(
                "ADV-3: the organization's own residue_cleared ends it: no longer pending",
                pending not in store1.residues(row[0]),
            )
            claimed = failed_row("gateway_registration_interrupted", "acme/claimed")
            check(
                "ADV-3: a claimed (interrupted) binding with no residue_cleared is pending: a reconcile that failed after its claim is retried, never taken as done",
                claimed in store1.residues(row[0]),
            )
            store1.audit(claimed, gr.RESIDUE_REMAINS)
            check(
                "ADV-3: residue_remains keeps the interrupted binding pending",
                claimed in store1.residues(row[0]),
            )
            store1.audit(claimed, gr.RESIDUE_CLEARED)
            check(
                "ADV-3: ... until a residue_cleared follows it",
                claimed not in store1.residues(row[0]) and store1.residues(row[0]) == [],
            )

            # 5e. FTF-1006-P3a-F2 (row lock), on Postgres as the app role: a reconcile holds the
            # binding row (SELECT ... FOR UPDATE) from its gateway list to its audit; a
            # registration's residue_remains takes the same lock, waits, and lands after.
            import threading

            from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
                StoreUnavailable,
            )

            # the engine's own statement_timeout is shorter than the lock wait: the lock's
            # transaction-local bounds must override it (a worker or API engine with a 1 s cap)
            capped = SqlRegistrationStore(
                sessionmaker(
                    bind=create_engine(
                        app_url, connect_args={"options": "-c statement_timeout=1000"}
                    )
                ),
                org1,
                request_id="p3b-lock",
            )
            locked_row = failed_row("gateway_registration_interrupted", "acme/locked")
            holding, release = threading.Event(), threading.Event()
            landed: dict[str, float] = {}

            def reconcile_holder() -> None:
                with store1.locked(locked_row, wait_s=10, hold_s=30) as held:
                    holding.set()
                    release.wait(15)
                    held.audit(gr.RESIDUE_CLEARED)

            def late_register() -> None:
                with capped.locked(locked_row, wait_s=20, hold_s=30) as held:
                    held.audit(gr.RESIDUE_REMAINS)
                landed["at"] = time.monotonic()

            holder = threading.Thread(target=reconcile_holder)
            holder.start()
            holding.wait(10)
            waiter = threading.Thread(target=late_register)
            waiter.start()
            time.sleep(2.5)
            check(
                "row lock: while the reconcile holds the row, the registration's residue_remains waits (past the engine's own 1 s statement_timeout)",
                waiter.is_alive() and "at" not in landed,
            )
            released = time.monotonic()
            release.set()
            holder.join(15)
            waiter.join(25)
            with owner.connect() as conn:
                actions = [
                    a
                    for (a,) in conn.execute(
                        text(
                            "SELECT action FROM audit_events WHERE resource_id = :r AND action IN "
                            "(:c, :m) ORDER BY created_at"
                        ),
                        {"r": str(locked_row), "c": gr.RESIDUE_CLEARED, "m": gr.RESIDUE_REMAINS},
                    )
                ]
            check(
                f"row lock: residue_remains lands after the reconcile's residue_cleared ({actions})",
                landed.get("at", 0) >= released
                and actions == [gr.RESIDUE_CLEARED, gr.RESIDUE_REMAINS],
            )
            check(
                "row lock: the binding is pending again (residue_bindings returns it)",
                locked_row in store1.residues(row[0]),
            )
            from app.serving.gateway_alias_binding_store import GatewayAliasBindingError

            def audit_count() -> int:
                with owner.connect() as conn:
                    return int(
                        conn.execute(
                            text("SELECT count(*) FROM audit_events WHERE resource_id = :r"),
                            {"r": str(locked_row)},
                        ).scalar()
                    )

            before = audit_count()
            invisible = False
            try:
                with store2.locked(locked_row, wait_s=1, hold_s=5) as held:
                    held.audit(gr.RESIDUE_CLEARED)
            except GatewayAliasBindingError as exc:
                invisible = exc.code == "not_found"
            check(
                "row lock: tenant B cannot take tenant A's row lock (the row is invisible to it), nothing written",
                invisible and audit_count() == before,
            )
            # a lock not granted in time is StoreUnavailable and writes nothing
            holding.clear()
            release.clear()
            holder = threading.Thread(target=reconcile_holder)
            holder.start()
            holding.wait(10)
            before = audit_count()
            refused_wait = False
            try:
                with capped.locked(locked_row, wait_s=1, hold_s=30) as held:
                    held.audit(gr.RESIDUE_CLEARED)
            except StoreUnavailable:
                refused_wait = True
            written_while_refused = audit_count() - before
            release.set()
            holder.join(15)
            check(
                "row lock: a lock not granted within its wait is StoreUnavailable, nothing written",
                refused_wait and written_while_refused == 0,
            )
            store1.audit(locked_row, gr.RESIDUE_REMAINS)
            # a holder idle past its bound is ended by the server: its residue_cleared never
            # commits, the row stays pending (retried), and the lock is free again
            hold_ended = False
            try:
                with store1.locked(locked_row, wait_s=5, hold_s=1) as held:
                    time.sleep(2.5)
                    held.audit(gr.RESIDUE_CLEARED)
            except StoreUnavailable:
                hold_ended = True
            check(
                "row lock: a reconcile idle past its hold bound is ended (StoreUnavailable) and its residue_cleared never lands: the binding stays pending",
                hold_ended and locked_row in store1.residues(row[0]),
            )
            started = time.monotonic()
            with capped.locked(locked_row, wait_s=5, hold_s=30) as held:
                held.audit(gr.RESIDUE_CLEARED)
            check(
                "row lock: ... and its lock was released with it (taken again at once)",
                time.monotonic() - started < 2 and locked_row not in store1.residues(row[0]),
            )

            # 5f. FTF-1006-P3a-F3: lock order, not transaction start, orders the residue audits.
            # The registration's transaction begins FIRST, then a reconcile takes the row lock and
            # records residue_cleared; the registration then takes the lock and records
            # residue_remains. Stamped by now() (its earlier transaction start) the remains row
            # would sort before the cleared row and hide a live residue; stamped after the lock it
            # sorts after, so the binding is pending.
            from app.db.tenant_context import TenantContext, tenant_scoped_session_for
            from app.serving.gateway_alias_binding_store import audit_binding, lock_binding
            from app.serving.serving_deployment_store import ServingDeploymentActor

            reversed_row = failed_row("gateway_registration_interrupted", "acme/reversed")
            store1.audit(reversed_row, gr.RESIDUE_REMAINS)
            actor = ServingDeploymentActor(
                actor_type="worker", actor_id="gateway-registration", request_id="p3b-f3"
            )
            late_factory = sessionmaker(bind=create_engine(app_url))
            with tenant_scoped_session_for(
                late_factory, TenantContext(organization_id=org1)
            ) as late:
                # the registration's transaction has begun (its tenant context is set)
                late.execute(text("SELECT 1"))
                time.sleep(1.2)

                def reconcile_first() -> None:
                    with store1.locked(reversed_row, wait_s=10, hold_s=30) as held:
                        held.audit(gr.RESIDUE_CLEARED)

                first_holder = threading.Thread(target=reconcile_first)
                first_holder.start()
                first_holder.join(15)
                lock_binding(
                    late,
                    TenantContext(organization_id=org1),
                    reversed_row,
                    wait_ms=10000,
                    hold_ms=30000,
                )
                audit_binding(
                    late,
                    TenantContext(organization_id=org1),
                    actor,
                    binding_id=reversed_row,
                    action=gr.RESIDUE_REMAINS,
                )
            with owner.connect() as conn:
                order = [
                    a
                    for (a,) in conn.execute(
                        text(
                            "SELECT action FROM audit_events WHERE resource_id = :r AND action IN "
                            "(:c, :m) ORDER BY created_at"
                        ),
                        {"r": str(reversed_row), "c": gr.RESIDUE_CLEARED, "m": gr.RESIDUE_REMAINS},
                    )
                ]
            check(
                f"lock order: a registration whose transaction began before the reconcile's still sorts its residue_remains after the reconcile's residue_cleared ({order[-2:]})",
                order[-2:] == [gr.RESIDUE_CLEARED, gr.RESIDUE_REMAINS],
            )
            check(
                "lock order: ... so the binding is pending (the live residue is not hidden)",
                reversed_row in store1.residues(row[0]),
            )
            # this proof's row holds no gateway model: clear it so the stop below has nothing to retry
            store1.audit(reversed_row, gr.RESIDUE_CLEARED)
            check(
                "lock order: a later residue_cleared ends it (stamped after the remains row)",
                reversed_row not in store1.residues(row[0]),
            )

            # an interrupted registration: its process ended after the gateway write, before the
            # row was finished (a binding left `registering`, past the grace period, its model in
            # the gateway)
            stuck = uuid.uuid4()
            with owner.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO gateway_alias_bindings (id, organization_id, project_id, deployment_id, connection_id, "
                        "alias, engine_endpoint, state, created_by, created_at, updated_at) VALUES (:i, :o, :p, :d, :c, "
                        "'acme/interrupted', :e, 'registering', 'worker:gateway-registration', now() - interval '20 minutes', "
                        "now() - interval '20 minutes')"
                    ),
                    {"i": str(stuck), "o": str(org1), "p": str(project), "d": str(row[0]), "c": connection_id, "e": f"127.0.0.1:{port}"},
                )  # fmt: skip
            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/interrupted", "model_info": {"id": f"sovra-{stuck}"},
                 "litellm_params": {"model": f"openai/{p2b.BASE}", "api_base": f"http://127.0.0.1:{port}/v1", "api_key": minted}},
            )  # fmt: skip
            code, done = reconcile(str(stuck))
            check(
                f"reconcile: an interrupted registration -> its model removed from the real proxy, RECONCILED gateway_registration_interrupted ({code}, {done})",
                code == 0
                and done.get("status") == "RECONCILED"
                and done.get("code") == "gateway_registration_interrupted"
                and gone(f"sovra-{stuck}")
                and binding_row(str(stuck)) == ("failed", "gateway_registration_interrupted", None),
            )
            code, again = reconcile(str(stuck))
            check(
                f"reconcile: a second run on the finished binding gives the same answer ({again})",
                (code, again) == (0, done),
            )
            fresh = uuid.uuid4()
            with owner.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO gateway_alias_bindings (id, organization_id, project_id, deployment_id, connection_id, "
                        "alias, engine_endpoint, state, created_by) VALUES (:i, :o, :p, :d, :c, 'acme/fresh', :e, "
                        "'registering', 'worker:gateway-registration')"
                    ),
                    {"i": str(fresh), "o": str(org1), "p": str(project), "d": str(row[0]), "c": connection_id, "e": f"127.0.0.1:{port}"},
                )  # fmt: skip
            code, refused = reconcile(str(fresh))
            check(
                f"reconcile: a registration still inside the grace period is refused binding_within_grace, untouched ({code}, {refused})",
                code == 3
                and refused.get("code") == "binding_within_grace"
                and binding_row(str(fresh)) == ("registering", None, None),
            )
            with owner.begin() as conn:  # rows are never deleted; close it (one live binding each)
                conn.execute(
                    text(
                        "UPDATE gateway_alias_bindings SET state = 'failed', failure_code = 'proof_cleanup' WHERE id = :i"
                    ),
                    {"i": str(fresh)},
                )
            switch.unlink()

            # 5b. a gateway that strips the tool fields (a model whose gateway parameters drop
            # `tools` and `tool_choice`) in front of a correct engine: the probe through it fails

            harness.call(
                proxy, "POST", "/model/new", proxy.master_key,
                {"model_name": "acme/mangled", "model_info": {"id": "mangled-1"},
                 "litellm_params": {"model": f"openai/{p2b.BASE}", "api_base": f"http://127.0.0.1:{port}/v1",
                                    "api_key": minted, "additional_drop_params": ["tools", "tool_choice"]}},
            )  # fmt: skip
            report = ToolCallCompatibility(http=gateway_http(policy)).check_gateway(
                base_url=proxy.base_url, model="mangled-1", api_key=admin_key
            )
            check(
                f"gateway mangling: a gateway model that drops tools/tool_choice fails the probe ({report.code})",
                report.ok is False
                and report.code in ("tool_call_not_issued", "tool_call_request_failed"),
            )
            control = ToolCallCompatibility(http=gateway_http(policy)).check_gateway(
                base_url=proxy.base_url, model=model_id_ok(proxy, port, minted), api_key=admin_key
            )
            check(
                f"gateway mangling: the same engine through an unmangled gateway model passes ({control.code})",
                control.ok is True,
            )
            harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": "mangled-1"})
            harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": "control-1"})
            final = stop(row, proc)
            # no live binding is left, and every residue of this deployment was cleared above:
            # FTF-1006-P3a-F2 (ADV-3) a cleared residue is never retried, so the stop has nothing
            # to answer for (before F2 it re-checked the cleared residue and, from this process's
            # default policy, answered it FAILED again)
            check(
                f"tools: the stop has no live binding and no pending residue left to retry ({final.get('gateway')})",
                final.get("gateway") == [],
            )

            # FTF-1008-P2-F1 (A3): a deployment that is not ready, its staging binding still
            # registered: the engine stops answering its health check (the stand-in's toggle), the
            # controller moves the deployment `ready -> unknown`, and the stage is refused for that
            # alone -- once the engine answers again, the same binding qualifies
            proc = start("p3b-toggle", ids["unrecorded"], "toggle")
            toggled = ready_row("p3b-toggle")
            check("not-ready: a toggle deployment reaches ready", toggled is not None)
            if toggled is not None:
                code, answer = register(toggled[0], f"{sd.STAGING_NAMESPACE}toggle-1")
                toggle_binding = answer.get("binding_id", "")
                down = engine_record(toggled)[1] / "engine-down"

                def deployment_state(want: str) -> bool:
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        with owner.connect() as conn:
                            found = conn.execute(
                                text(f"SELECT state FROM {p2i.TABLE} WHERE id = :d"),
                                {"d": toggled[0]},
                            ).scalar_one()
                        if found == want:
                            return True
                        time.sleep(0.2)
                    return False

                def stage_toggled() -> tuple[int, dict[str, Any]]:
                    return gateway(
                        [
                            "stage",
                            "--deployment-id",
                            str(toggled[0]),
                            "--binding-id",
                            str(toggle_binding),
                        ]
                    )

                def toggled_stagings() -> int:
                    return len(
                        p3a._tenant_rows(
                            app_url, org1,
                            "SELECT id FROM deployment_stagings WHERE serving_deployment_id = :d",
                            {"d": toggled[0]},
                        )
                    )  # fmt: skip

                down.touch()
                went_unknown = deployment_state("unknown")
                code, answer = stage_toggled()
                check(
                    f"stage: a deployment gone unknown, its staging binding still registered, is REFUSED deployment_not_ready, nothing written ({went_unknown}, {binding_row(toggle_binding)}, {code}, {answer})",
                    went_unknown
                    and (binding_row(toggle_binding) or ("",))[0] == "registered"
                    and code == 3
                    and answer.get("code") == "deployment_not_ready"
                    and toggled_stagings() == 0,
                )
                down.unlink()
                back = deployment_state("ready")
                code, answer = stage_toggled()
                check(
                    f"stage: the same binding qualifies once the deployment is ready again ({back}, {code}, {answer})",
                    back
                    and code == 0
                    and answer.get("status") == "QUALIFIED"
                    and toggled_stagings() == 1,
                )
                gateway(["unstage", "--staging-id", str(answer.get("staging_id"))])
                code, answer = gateway(["unregister", "--deployment-id", str(toggled[0])])
                check(
                    f"not-ready: the toggle deployment's staging binding is unregistered before its stop ({code}, {answer})",
                    code == 0
                    and [b.get("status") for b in answer.get("bindings", [])] == ["UNREGISTERED"],
                )
                stop(toggled, proc)
            else:
                proc.kill()

            # 6. a version without a recorded parser: registered without the probe
            proc = start("p3b-plain", ids["unrecorded"], "serve")
            row = ready_row("p3b-plain")
            check("plain: a version without a recorded parser reaches ready", row is not None)
            if row is not None:
                record, _ = engine_record(row)
                before = len(record["requests"])
                code, answer = register(row[0], "acme/plain-1")
                check(
                    f"plain: REGISTERED without the probe, tool_calls not_served ({code}, {answer})",
                    code == 0
                    and answer.get("status") == "REGISTERED"
                    and answer.get("tool_calls") == "not_served",
                )
                record, _ = engine_record(row)
                check(
                    "plain: no tool request reached the engine",
                    not [r for r in record["requests"][before:] if "tools" in r.get("body", {})],
                )
                plain_id = answer.get("gateway_model_id")
                check(
                    f"plain: the proxy lists the gateway model ({plain_id})",
                    plain_id in (gateway_ids() or set()),
                )
                code, answer = gateway(["unregister", "--deployment-id", str(row[0])])
                check(
                    f"plain: `serving unregister` -> UNREGISTERED, and the proxy no longer lists it ({code}, {answer})",
                    code == 0
                    and [b.get("status") for b in answer.get("bindings", [])] == ["UNREGISTERED"]
                    and gone(plain_id),
                )
                final = stop(row, proc)
                check(
                    f"plain: the stop has no live binding left ({final.get('gateway')})",
                    final.get("gateway") == [],
                )
            else:
                proc.kill()

            # 8. FTF-1006-P3a-F2 (ADV-4): a `serving start` that ends its own deployment (its signal)
            # unregisters it from the real proxy. The start's gateway calls get the loopback policy
            # from the TEST harness only (FTF1006_TEST_GATEWAY_PORT); production code is unchanged.
            proc = start(
                "p3b-ending",
                ids["unrecorded"],
                "serve",
                {"FTF1006_TEST_GATEWAY_PORT": str(proxy.port)},
            )
            row = ready_row("p3b-ending")
            check("ending: the deployment reaches ready", row is not None)
            if row is not None:
                code, answer = register(row[0], "acme/ending-1")
                ending_model = answer.get("gateway_model_id")
                ending_binding = answer.get("binding_id", "")
                check(
                    f"ending: REGISTERED and listed by the proxy ({code}, {answer})",
                    code == 0
                    and answer.get("status") == "REGISTERED"
                    and ending_model in (gateway_ids() or set()),
                )
                proc.send_signal(signal.SIGTERM)
                out = proc.communicate(timeout=180)[0]
                lines = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
                last = lines[-1] if lines else {}
                outputs.append(out)
                check(
                    f"ADV-4: the start ended by its signal says it unregistered its deployment ({last.get('status')}, {last.get('gateway')})",
                    [b.get("status") for b in last.get("gateway", [])] == ["UNREGISTERED"],
                )
                check(
                    f"ADV-4: the binding is unregistered and the real proxy no longer lists the model ({binding_row(ending_binding)})",
                    (binding_row(ending_binding) or ("",))[0] == "unregistered"
                    and gone(ending_model),
                )
            else:
                proc.kill()

            # 7. no key anywhere
            text_out = "\n".join(outputs)
            check(
                "no command output holds the management key, the client key or the minted engine key",
                admin_key not in text_out and client_key not in text_out and minted not in text_out,
            )
            leaks = p3a._leaks(migration_url, [org1, ids["org2"]], [admin_key, client_key, minted])
            check(f"no Factory table holds any of those keys ({leaks})", leaks == [])
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        bao.terminate()
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


def model_id_ok(proxy: Any, port: int, key: str) -> str:
    """A plain gateway model in front of the deployment (the control for the mangling case)."""
    harness.call(
        proxy, "POST", "/model/new", proxy.master_key,
        {"model_name": "acme/control", "model_info": {"id": "control-1"},
         "litellm_params": {"model": f"openai/{p2b.BASE}", "api_base": f"http://127.0.0.1:{port}/v1", "api_key": key}},
    )  # fmt: skip
    return "control-1"


def _correct_backend() -> int:
    """A second, correct OpenAI-shaped tool backend (the foreign model behind a shared alias):
    every request with tools gets the structured call the prompt asks for."""
    import re
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
            )
            messages = body.get("messages", [])
            if "tools" not in body:  # a plain chat call (the staging smoke): a plain answer
                message, finish = {"role": "assistant", "content": "ok"}, "stop"
            elif messages and messages[-1].get("role") == "tool":
                message, finish = {"role": "assistant", "content": "It shipped."}, "stop"
            else:
                user = next((m["content"] for m in messages if m.get("role") == "user"), "")
                order = re.search(r"order (\S+)\?", user)
                arguments = json.dumps(
                    {"order_id": order.group(1) if order else "", "include_history": True}
                )
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-foreign",
                            "type": "function",
                            "function": {"name": "lookup_order_status", "arguments": arguments},
                        }
                    ],
                }
                finish = "tool_calls"
            raw = json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model"),
                    "choices": [{"index": 0, "finish_reason": finish, "message": message}],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return int(server.server_address[1])


def _empty_backend() -> int:
    """An OpenAI-shaped backend that answers every chat call 200 with an empty `choices`."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            raw = json.dumps(
                {"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": [],
                 "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1}}
            ).encode()  # fmt: skip
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return int(server.server_address[1])


def _direct(port: int, key: str, body: dict[str, Any]) -> tuple[int, Any]:
    """A client of the serving address itself (no proxy), with the deployment's key."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as answer:
            return answer.status, json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except OSError:
        return 0, None


if __name__ == "__main__":
    main()
