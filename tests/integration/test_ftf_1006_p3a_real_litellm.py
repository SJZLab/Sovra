#!/usr/bin/env python3
# mypy: disable-error-code="no-untyped-call,dict-item,arg-type,union-attr,index,attr-defined"
# ruff: noqa: E501
"""FTF-1006-P3a real proof: a ready deployment registered as a candidate alias in a REAL LiteLLM
proxy (the pinned test release; tests/integration/litellm_proxy_harness.py), with real Postgres
(migration 0064, read and written through the restricted `sovra_app` role).

Driven through the real entry points:

- the management binding is set through the live connection route (`PATCH .../connections/
  litellm/{id}` with `management_secret_ref`, organization_admin only, audited, never echoed);
- `python -m workers.deploy serving register` (`workers.deploy.__main__.main`) registers the
  deployment's alias with the connection's management key: the real proxy then lists the alias
  for the gateway model id at `http://<recorded endpoint>/v1`, and a chat call through the proxy
  reaches the engine with the deployment's OWN engine key;
- the refusals, each recorded on its binding row: an inference-only management key
  (`management_key_not_capable`, and the proxy holds no such model), a deleted management key
  (`management_key_refused`), no management binding, a BYOC deployment
  (`engine_key_not_readable_by_controller`), a deployment without its own key, a second live
  binding (`binding_in_use`), the proxy down (`gateway_unavailable`; the deployment stays ready);
- another organization cannot register the deployment or read its bindings (row-level security);
- `serving unregister` deletes the gateway's model and records `unregistered`;
- neither key is ever in a command's output or in any Factory table.

Stand-ins, disclosed: the secret backend is an OpenBao-shaped KV v2 server in this process
(HTTPS, this run's CA), and the engine is a minimal OpenAI-shaped server that answers its model
list and records the key a chat call carries (FTF-1006-P3b drives the real engine end to end).
The gateway, the database and every Factory module are the real ones.

Needs SOVRA_DATABASE_URL (the migration owner, which may also create the proxy's database),
SOVRA_APP_DB_PASSWORD, and SOVRA_LITELLM_PROXY_IMAGE or SOVRA_LITELLM_PROXY_BIN.
"""

from __future__ import annotations

import atexit
import contextlib
import io
import ipaddress
import json
import os
import secrets
import ssl
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "integration")]

import litellm_proxy_harness as harness  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

CID = "FTF-1006-P3a-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
TOKEN = "bao-token-" + secrets.token_hex(8)
KEYS: dict[str, str] = {}  # "<mount>/<path>" -> value held by the stand-in secret backend
ENGINE_KEY = "ek-" + secrets.token_urlsafe(24)
ENGINE_SEEN: list[str] = []


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


class _SecretBackend(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        mount, _, rest = self.path.removeprefix("/v1/").partition("/data/")
        path = f"{mount}/{rest}"
        if self.headers.get("X-Vault-Token") != TOKEN:
            status, body = 403, {"errors": ["permission denied"]}
        elif path in KEYS:
            status, body = 200, {"data": {"data": {"key": KEYS[path]}, "metadata": {"version": 1}}}
        else:
            status, body = 404, {"errors": []}
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _Engine(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _send(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("Authorization") != f"Bearer {ENGINE_KEY}":
            self._send(401, {"error": "unauthorized"})
        elif self.path == "/v1/models":
            self._send(
                200,
                {
                    "object": "list",
                    "data": [{"id": "served-base", "object": "model", "parent": None}],
                },
            )
        else:
            self._send(404, {})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        ENGINE_SEEN.append(
            f"{self.path} {self.headers.get('Authorization')} {request.get('model')}"
        )
        if self.headers.get("Authorization") != f"Bearer {ENGINE_KEY}":
            self._send(401, {"error": "unauthorized"})
            return
        self._send(
            200,
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": request.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


def _serve(handler: type[BaseHTTPRequestHandler], tls: dict[str, Path] | None = None) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    if tls is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tls["cert"]), str(tls["key"]))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    atexit.register(server.shutdown)
    return int(server.server_address[1])


def _seed(owner_dsn: str) -> dict[str, Any]:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from app.auth.organization_workspace_schema import Organization, Workspace
    from app.projects.project_schema import Project

    ids: dict[str, Any] = {}
    tag = secrets.token_hex(4)
    with Session(create_engine(owner_dsn)) as s:
        for label in ("org1", "org2"):
            org = Organization(name=f"{label} p3a {tag}", slug=f"{label}-p3a-{tag}")
            s.add(org)
            s.flush()
            ws = Workspace(organization_id=org.id, name="Main", slug="main")
            s.add(ws)
            s.flush()
            project = Project(
                organization_id=org.id,
                workspace_id=ws.id,
                name="p",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            s.add(project)
            s.flush()
            version = uuid.uuid4()
            s.execute(
                text(
                    "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
                    "created_by, adapter_only, external_provider_model_ref) "
                    "VALUES (:id, :o, :p, 1, 'endpoint', 'external_endpoint', 'seed', false, 'provider/model')"
                ),
                {"id": str(version), "o": str(org.id), "p": str(project.id)},
            )
            ids[label], ids[f"{label}_project"], ids[f"{label}_version"] = (
                org.id,
                project.id,
                version,
            )
        s.commit()
    return ids


def _deployment(
    owner_dsn: str,
    ids: dict[str, Any],
    *,
    endpoint: str,
    provider: str = "local_nvidia",
    with_key: bool = True,
) -> uuid.UUID:
    from sqlalchemy import create_engine, text

    deployment = uuid.uuid4()
    ref = f"openbao://kv/serving/deployments/{deployment}/key" if with_key else None
    if ref:
        KEYS[f"kv/serving/deployments/{deployment}"] = ENGINE_KEY
    with create_engine(owner_dsn).begin() as conn:
        conn.execute(
            text(
                "INSERT INTO serving_deployments (id, organization_id, project_id, model_version_id, deployment_key, "
                "serving_provider, serving_config_sha256, weights_digest, vllm_version, endpoint, health_endpoint, "
                "provider_ref, state, created_by, engine_key_ref) VALUES (:id, :o, :p, :v, :k, :prov, :sha, :wd, "
                "'0.11.0', :ep, :hep, 'proof', 'ready', 'seed', :ref)"
            ),
            {
                "id": str(deployment),
                "o": str(ids["org1"]),
                "p": str(ids["org1_project"]),
                "v": str(ids["org1_version"]),
                "k": f"d-{secrets.token_hex(4)}",
                "prov": provider,
                "sha": "0" * 64,
                "wd": "sha256:" + "0" * 64,
                "ep": endpoint,
                "hep": f"{endpoint}-health",
                "ref": ref,
            },
        )
    return deployment


def _spare_port() -> int:
    """A distinct endpoint per refused deployment (live endpoints are unique, and a rerun on the
    same database still holds the previous run's rows)."""
    return 20000 + secrets.randbelow(40000)


def _tenant_rows(app_dsn: str, org: uuid.UUID, sql: str, params: dict[str, Any]) -> list[Any]:
    """A read as `sovra_app` under the organization's tenant context (row-level security
    applies; the migration owner may bypass it)."""
    from sqlalchemy import create_engine, text

    with create_engine(app_dsn).begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org)}
        )
        return list(conn.execute(text(sql), params))


def _leaks(owner_dsn: str, orgs: list[uuid.UUID], values: list[str]) -> list[str]:
    """Every table of the Factory database, read by the migration owner (a superuser on the
    proof's server, so row-level security does not hide a row from it), under each organization's
    context and without one: the tables whose rows mention any of `values`."""
    from sqlalchemy import create_engine, text

    found = []
    with create_engine(owner_dsn).begin() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        ]
        for org in [None, *orgs]:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, true)"),
                {"o": "" if org is None else str(org)},
            )
            for table in tables:
                for value in values:
                    hit = conn.execute(
                        text(f'SELECT 1 FROM "{table}" t WHERE t::text LIKE :v LIMIT 1'),  # noqa: S608 -- catalog names
                        {"v": f"%{value}%"},
                    ).first()
                    if hit is not None:
                        found.append(table)
    return found


def main() -> None:  # noqa: PLR0915 -- one proof, in order
    owner_dsn = os.environ.get("SOVRA_DATABASE_URL", "")
    app_password = os.environ.get("SOVRA_APP_DB_PASSWORD", "")
    if not owner_dsn or not app_password:
        print("SOVRA_DATABASE_URL and SOVRA_APP_DB_PASSWORD must be set")
        sys.exit(2)
    import test_ftf_1201_registration_capability as route_proof
    from h012_tls_fixture import make_ca

    migrated = route_proof._run_migration(owner_dsn)
    check(f"alembic upgrade head (0064) runs ({migrated.returncode})", migrated.returncode == 0)
    if migrated.returncode != 0:
        print(migrated.stderr[-2000:])
        sys.exit(1)
    app_dsn = route_proof._app_role_url(owner_dsn, app_password)
    work = Path(tempfile.mkdtemp(prefix="ftf1006p3a-"))
    (work / "bao").mkdir()
    bao_tls = make_ca(work / "bao")
    bao_port = _serve(_SecretBackend, bao_tls)
    engine_port = _serve(_Engine)
    ids = _seed(owner_dsn)
    org1, org2 = ids["org1"], ids["org2"]

    from fastapi import FastAPI
    from packages.litellm_client.secret_manager_integration import OpenBaoConfig
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from workers.deploy import __main__ as cli

    from app.auth.rbac_middleware import Role
    from app.litellm.connection_routes import build_litellm_connection_router

    fixture = route_proof._Fixture({"org1": org1, "org2": org2})
    admin1 = fixture.header_for("org1", Role.ORGANIZATION_ADMIN)
    viewer1 = fixture.header_for("org1", Role.VIEWER)
    app = FastAPI()
    bao = OpenBaoConfig(address=f"https://127.0.0.1:{bao_port}", token=TOKEN)
    app.include_router(
        build_litellm_connection_router(
            sessionmaker(bind=create_engine(app_dsn)),
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: bao,
        )
    )
    env = {
        "SOVRA_DATABASE_URL": app_dsn,
        "SOVRA_OPENBAO_ADDR": f"https://127.0.0.1:{bao_port}",
        "SOVRA_OPENBAO_TOKEN": TOKEN,
    }
    outputs: list[str] = []

    def run(
        org: uuid.UUID, project: uuid.UUID, *argv: str, policy: Any
    ) -> tuple[int, dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                [
                    "serving",
                    *argv[:1],
                    "--organization-id",
                    str(org),
                    "--project-id",
                    str(project),
                    *argv[1:],
                ],
                env=env,
                gateway_options={"policy": policy},
            )
        outputs.append(out.getvalue() + err.getvalue())
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        return code, json.loads(lines[-1]) if lines else {}

    def binding_state(binding: str) -> tuple[Any, ...] | None:
        rows = _tenant_rows(
            app_dsn,
            org1,
            "SELECT state, failure_code, gateway_model_id, engine_endpoint FROM gateway_alias_bindings WHERE id = :b",
            {"b": binding},
        )
        return tuple(rows[0]) if rows else None

    with route_proof._running_app(app) as api:

        def connection(name: str, management_ref: str | None, gateway: str) -> str:
            KEYS[f"kv/litellm/{name}-inference"] = "unused-inference-key"
            r = route_proof._request(
                api,
                "POST",
                f"/api/v1/organizations/{org1}/connections/litellm",
                principal=admin1,
                payload={
                    "name": name,
                    "base_url": gateway,
                    "secret_ref": f"openbao://kv/litellm/{name}-inference/key",
                },
            )
            connection_id = r.json()["id"]
            if management_ref is not None:
                r = route_proof._request(
                    api,
                    "PATCH",
                    f"/api/v1/organizations/{org1}/connections/litellm/{connection_id}",
                    principal=admin1,
                    payload={"management_secret_ref": management_ref},
                )
                check(
                    f"the management binding of {name} is set through the live route (200) and never echoed",
                    r.status == 200
                    and "management_secret_ref" not in r.body.decode()
                    and management_ref not in r.body.decode(),
                )
            return connection_id

        try:
            with harness.running_proxy(work / "proxy", owner_dsn) as proxy:
                # this run's two CAs, trusted the product's normal way
                bundle = work / "bundle.pem"
                bundle.write_bytes(
                    proxy.ca_bundle.read_bytes() + b"\n" + bao_tls["ca"].read_bytes()
                )
                os.environ["SSL_CERT_FILE"] = str(bundle)
                policy = ConnectionPolicy(
                    name="ftf1006p3a-real-litellm",
                    allowed_schemes=frozenset({"https"}),
                    allowed_ports=frozenset({proxy.port}),
                    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
                )
                admin_key = harness.user_key(proxy, "sovra-mgmt", "proxy_admin")
                internal_key = harness.user_key(proxy, "sovra-inference", "internal_user")
                revoked_key = harness.user_key(proxy, "sovra-revoked", "proxy_admin")
                KEYS["kv/litellm/mgmt"] = admin_key
                KEYS["kv/litellm/internal"] = internal_key
                KEYS["kv/litellm/revoked"] = revoked_key
                gw = proxy.base_url
                c_admin = connection("gw-admin", "openbao://kv/litellm/mgmt/key", gw)
                c_internal = connection("gw-internal", "openbao://kv/litellm/internal/key", gw)
                c_revoked = connection("gw-revoked", "openbao://kv/litellm/revoked/key", gw)
                c_none = connection("gw-none", None, gw)
                r = route_proof._request(
                    api,
                    "PATCH",
                    f"/api/v1/organizations/{org1}/connections/litellm/{c_none}",
                    principal=viewer1,
                    payload={"management_secret_ref": "openbao://kv/litellm/mgmt/key"},
                )
                check(f"a viewer cannot set a management binding ({r.status})", r.status == 403)
                audits = _tenant_rows(
                    app_dsn,
                    org1,
                    "SELECT count(*) FROM audit_events WHERE action = 'litellm_connection.update' AND resource_id = :c",
                    {"c": c_admin},
                )
                check(
                    f"setting the management binding is audited ({audits[0][0]})", audits[0][0] == 1
                )

                endpoint = f"127.0.0.1:{engine_port}"
                ready = _deployment(owner_dsn, ids, endpoint=endpoint)
                p1 = ids["org1_project"]
                register = (
                    "register",
                    "--deployment-id",
                    str(ready),
                    "--connection-id",
                    c_admin,
                    "--alias",
                    "acme/candidate-1",
                )

                code, answer = run(org1, p1, *register, policy=policy)
                model_id = answer.get("gateway_model_id")
                check(
                    f"`serving register` with a proxy_admin management key: REGISTERED, exit 0 ({code}, {answer})",
                    code == 0 and answer.get("status") == "REGISTERED",
                )
                status, listed = harness.call(
                    proxy, "GET", f"/model/info?litellm_model_id={model_id}", proxy.master_key
                )
                entry = (listed or {}).get("data", [{}])[0] if isinstance(listed, dict) else {}
                check(
                    f"the real proxy holds the alias for that id at http://<recorded endpoint>/v1 ({status}, {entry.get('model_name')}, {entry.get('litellm_params', {}).get('api_base')})",
                    status == 200
                    and entry.get("model_name") == "acme/candidate-1"
                    and entry.get("litellm_params", {}).get("api_base") == f"http://{endpoint}/v1"
                    and entry.get("litellm_params", {}).get("model") == "openai/served-base",
                )
                check(
                    "the binding row is registered with that gateway model id and the recorded endpoint",
                    binding_state(answer.get("binding_id", ""))
                    == ("registered", None, model_id, endpoint),
                )
                status, _ = harness.call(
                    proxy,
                    "POST",
                    "/chat/completions",
                    admin_key,
                    {"model": "acme/candidate-1", "messages": [{"role": "user", "content": "hi"}]},
                )
                check(
                    f"a call through the proxy reaches the engine with the deployment's own engine key ({status}, {ENGINE_SEEN[-1:]})",
                    status == 200
                    and ENGINE_SEEN[-1:]
                    == [f"/v1/chat/completions Bearer {ENGINE_KEY} served-base"],
                )
                code, again = run(org1, p1, *register, policy=policy)
                check(
                    f"a second live binding of the deployment on the connection is BLOCKED binding_in_use ({again})",
                    code == 3 and again == {"status": "BLOCKED", "code": "binding_in_use"},
                )

                def refused(label: str, argv: tuple[str, ...], code_expected: str) -> None:
                    code, answer = run(org1, p1, *argv, policy=policy)
                    row = (
                        binding_state(answer.get("binding_id", ""))
                        if answer.get("binding_id")
                        else None
                    )
                    check(
                        f"{label}: BLOCKED {code_expected}, exit 3, recorded ({answer}, {row})",
                        code == 3
                        and answer.get("status") == "BLOCKED"
                        and answer.get("code") == code_expected
                        and row is not None
                        and row[:2] == ("blocked", code_expected)
                        and row[2] is None,
                    )

                other = _deployment(owner_dsn, ids, endpoint=f"127.0.0.1:{_spare_port()}")
                refused(
                    "an inference-only management key",
                    (
                        "register",
                        "--deployment-id",
                        str(other),
                        "--connection-id",
                        c_internal,
                        "--alias",
                        "acme/internal",
                    ),
                    "management_key_not_capable",
                )
                status, models = harness.call(proxy, "GET", "/model/info", proxy.master_key)
                names = (
                    [m.get("model_name") for m in (models or {}).get("data", [])]
                    if isinstance(models, dict)
                    else []
                )
                check(
                    f"... and the proxy holds no model for it ({names})",
                    "acme/internal" not in names,
                )
                harness.call(
                    proxy, "POST", "/key/delete", proxy.master_key, {"keys": [revoked_key]}
                )
                refused(
                    "a deleted management key",
                    (
                        "register",
                        "--deployment-id",
                        str(other),
                        "--connection-id",
                        c_revoked,
                        "--alias",
                        "acme/revoked",
                    ),
                    "management_key_refused",
                )
                refused(
                    "a connection without a management binding",
                    (
                        "register",
                        "--deployment-id",
                        str(other),
                        "--connection-id",
                        c_none,
                        "--alias",
                        "acme/none",
                    ),
                    "management_binding_missing",
                )
                byoc = _deployment(
                    owner_dsn,
                    ids,
                    endpoint=f"127.0.0.1:{_spare_port()}",
                    provider="byoc_kubernetes",
                    with_key=False,
                )
                refused(
                    "a BYOC deployment",
                    (
                        "register",
                        "--deployment-id",
                        str(byoc),
                        "--connection-id",
                        c_admin,
                        "--alias",
                        "acme/byoc",
                    ),
                    "engine_key_not_readable_by_controller",
                )
                nokey = _deployment(
                    owner_dsn, ids, endpoint=f"127.0.0.1:{_spare_port()}", with_key=False
                )
                refused(
                    "a deployment without its own engine key",
                    (
                        "register",
                        "--deployment-id",
                        str(nokey),
                        "--connection-id",
                        c_admin,
                        "--alias",
                        "acme/nokey",
                    ),
                    "engine_key_not_per_deployment",
                )

                code, foreign = run(org2, ids["org2_project"], *register, policy=policy)
                check(
                    f"another organization cannot register the deployment ({foreign})",
                    code == 3 and foreign == {"status": "BLOCKED", "code": "deployment_not_found"},
                )
                seen = _tenant_rows(
                    app_dsn, org2, "SELECT count(*) FROM gateway_alias_bindings", {}
                )
                own = _tenant_rows(app_dsn, org1, "SELECT count(*) FROM gateway_alias_bindings", {})
                check(
                    f"as sovra_app, another organization reads none of the bindings its owner reads ({seen[0][0]} vs {own[0][0]})",
                    seen[0][0] == 0 and own[0][0] >= 6,
                )

                code, gone = run(
                    org1, p1, "unregister", "--deployment-id", str(ready), policy=policy
                )
                status, after = harness.call(
                    proxy, "GET", f"/model/info?litellm_model_id={model_id}", proxy.master_key
                )
                remaining = (after or {}).get("data", []) if isinstance(after, dict) else []
                check(
                    f"`serving unregister` deletes the gateway's model and records unregistered ({code}, {gone}, {status}, {len(remaining)})",
                    code == 0
                    and gone.get("status") == "UNREGISTERED"
                    and [b.get("status") for b in gone.get("bindings", [])] == ["UNREGISTERED"]
                    and binding_state(answer["binding_id"])[0] == "unregistered"
                    and not any(m.get("model_info", {}).get("id") == model_id for m in remaining),
                )
            # the proxy is stopped: registration is blocked and recorded, serving is untouched
            code, down = run(org1, p1, *register, policy=policy)
            row = binding_state(down.get("binding_id", "")) if down.get("binding_id") else None
            state = _tenant_rows(
                app_dsn,
                org1,
                "SELECT state FROM serving_deployments WHERE id = :d",
                {"d": str(ready)},
            )
            check(
                f"the gateway down: BLOCKED gateway_unavailable, recorded, and the deployment stays ready ({down}, {row}, {state[0][0]})",
                code == 3
                and down.get("code") == "gateway_unavailable"
                and row is not None
                and row[:2] == ("blocked", "gateway_unavailable")
                and state[0][0] == "ready",
            )
            text = "\n".join(outputs)
            check(
                "no command output holds the engine key or a management key",
                ENGINE_KEY not in text
                and admin_key not in text
                and internal_key not in text
                and revoked_key not in text,
            )
            leaks = _leaks(owner_dsn, [org1, org2], [ENGINE_KEY, admin_key, internal_key])
            check(
                f"no Factory table holds the engine key or a management key ({leaks})", leaks == []
            )
        except Exception as exc:  # noqa: BLE001 -- the proof reports, with the proxy's log
            check(f"the proof ran to the end ({type(exc).__name__}: {exc})", False)
            print(harness.log_tail(work / "proxy"))
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
