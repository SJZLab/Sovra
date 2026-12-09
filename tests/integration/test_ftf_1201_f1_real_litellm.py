#!/usr/bin/env python3
# mypy: disable-error-code="no-untyped-call,dict-item,arg-type"
# ruff: noqa: E501
"""FTF-1201-F1 real proof: registration capability detection against a REAL LiteLLM proxy.

The certified FTF-1201 proof used a hand-written gateway that answered a self-lookup with a
`user_role`. A real LiteLLM (1.81, the pinned test release) does not: for a `proxy_admin` user's
key, `GET /user/info` returns `{"user_id": null, "user_info": null, ...}`. Since it was
certified, FTF-1201 therefore answered MALFORMED_RESPONSE for every real management key.
FTF-1201-F1 reads the calling key's own user (`GET /key/info` -> `user_id`, then
`GET /user/info?user_id=`). This proof drives `detect_registration_capability` against the real
proxy (tests/integration/litellm_proxy_harness.py: the pinned image in CI, the same release
from PyPI elsewhere), over TLS with a per-run CA trusted through `SSL_CERT_FILE`:

- a `proxy_admin` user's key       -> MANAGEMENT_CAPABLE (and that key can really register a
                                      model: `POST /model/new` 200, deleted again);
- an `internal_user` user's key     -> INFERENCE_ONLY (and the real proxy refuses it a
                                      registration: 403);
- a `proxy_admin_viewer` user's key -> INFERENCE_ONLY (never capable);
- the master key                    -> MALFORMED_RESPONSE (no user: never the management
                                      binding);
- a revoked key                     -> FORBIDDEN;
- the proxy stopped                 -> UNAVAILABLE.

The certified FTF-1201 route proof is then re-run against the same real proxy: the live
`GET .../registration-capability` route (`build_litellm_connection_router`, real Postgres read
through the restricted app role, a real uvicorn server, two organizations) reports each of those
states for a connection holding that key, refuses an unauthenticated call (401), denies another
organization's connection identically to a missing one (404) and refuses a revoked connection
(409). The route proof's own helpers are reused (tests/integration/
test_ftf_1201_registration_capability.py); only the gateway is now the real one.

The secret backend is an OpenBao-shaped stand-in in this process (the keys are resolved through
the real `resolve_secret_ref`); the gateway is the real one.

Needs SOVRA_DATABASE_URL (the migration owner, a role that may also create a database: the proxy
keeps its models in its own database on the same server), SOVRA_APP_DB_PASSWORD, and
SOVRA_LITELLM_PROXY_IMAGE or SOVRA_LITELLM_PROXY_BIN.
Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1201_f1_real_litellm.py
"""

from __future__ import annotations

import atexit
import contextlib
import ipaddress
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "integration")]

import litellm_proxy_harness as harness  # noqa: E402
from packages.litellm_client.litellm_registration_capability_detection import (  # noqa: E402
    RegistrationCapabilityState,
    detect_registration_capability,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

CID = "FTF-1201-F1-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
TOKEN = "bao-token-ftf1201f1"
KEYS: dict[str, str] = {}  # path -> the key value held by the stand-in secret backend


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


class _SecretBackend(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.removeprefix("/v1/kv/data/")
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


class _Route:
    """The certified FTF-1201 route, served for real, its gateway policy pointed at the proxy."""

    def __init__(self, admin_dsn: str, app_password: str, secrets_config: OpenBaoConfig) -> None:
        import test_ftf_1201_registration_capability as route_proof
        from fastapi import FastAPI
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session, sessionmaker

        from app.auth.organization_workspace_schema import Organization
        from app.auth.rbac_middleware import Role
        from app.litellm.connection_routes import build_litellm_connection_router

        migrated = route_proof._run_migration(admin_dsn)
        if migrated.returncode != 0:
            raise RuntimeError(f"alembic upgrade head failed: {migrated.stderr[-400:]}")
        with Session(create_engine(admin_dsn)) as session:
            tag = os.urandom(4).hex()
            org1 = Organization(name="Acme 1201-F1", slug=f"acme-1201f1-{tag}")
            org2 = Organization(name="Globex 1201-F1", slug=f"globex-1201f1-{tag}")
            session.add_all([org1, org2])
            session.commit()
            self.org1, self.org2 = org1.id, org2.id
        fixture = route_proof._Fixture({"org1": self.org1, "org2": self.org2})
        self.admin1 = fixture.header_for("org1", Role.ORGANIZATION_ADMIN)
        self.admin2 = fixture.header_for("org2", Role.ORGANIZATION_ADMIN)
        self.port = [0]
        app = FastAPI()
        app.include_router(
            build_litellm_connection_router(
                sessionmaker(
                    bind=create_engine(route_proof._app_role_url(admin_dsn, app_password))
                ),
                principal_resolver=fixture.principal_resolver,
                role_lookup=fixture.role_lookup,
                secret_manager_config_factory=lambda: secrets_config,
                capability_policy_factory=lambda: ConnectionPolicy(
                    name="ftf1201f1-real-litellm",
                    allowed_schemes=frozenset({"https"}),
                    allowed_ports=frozenset({self.port[0]}),
                    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
                ),
            )
        )
        self.app, self.proof = app, route_proof
        self.base = ""

    def path(self, org: object, connection: object = None, capability: bool = False) -> str:
        path = f"/api/v1/organizations/{org}/connections/litellm"
        if connection is not None:
            path += f"/{connection}"
        return path + ("/registration-capability" if capability else "")

    def connect(self, gateway: str, name: str, key: str) -> object:
        KEYS[f"litellm/{name}"] = key
        r = self.proof._request(
            self.base,
            "POST",
            self.path(self.org1),
            principal=self.admin1,
            payload={
                "name": f"real-{name}",
                "base_url": gateway,
                "secret_ref": f"openbao://kv/litellm/{name}/key",
            },
        )
        check(
            f"route: the connection for the {name} key is created (201, got {r.status})",
            r.status == 201,
        )
        return r.json().get("id") if r.status == 201 else None

    def capability(
        self, connection: object, org: object = None, principal: object = ""
    ) -> tuple[int, dict]:
        r = self.proof._request(
            self.base,
            "GET",
            self.path(org or self.org1, connection, capability=True),
            principal=self.admin1 if principal == "" else principal,
        )
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status, body if isinstance(body, dict) else {}

    def expect(self, label: str, connection: object, state: str, role: object = "any") -> None:
        status, body = self.capability(connection)
        check(
            f"route: {label} -> 200 {state} (got {status} {body.get('state')}, {body.get('observed_role')})",
            status == 200
            and body.get("state") == state
            and (role == "any" or body.get("observed_role") == role),
        )


def main() -> None:
    admin_dsn = os.environ.get("SOVRA_DATABASE_URL", "")
    app_password = os.environ.get("SOVRA_APP_DB_PASSWORD", "")
    if not admin_dsn or not app_password:
        print("SOVRA_DATABASE_URL and SOVRA_APP_DB_PASSWORD must be set")
        sys.exit(2)
    backend = ThreadingHTTPServer(("127.0.0.1", 0), _SecretBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    atexit.register(backend.shutdown)
    secrets_config = OpenBaoConfig(
        address=f"http://127.0.0.1:{backend.server_address[1]}", token=TOKEN
    )
    work = Path(tempfile.mkdtemp(prefix="ftf1201f1-"))
    served = contextlib.ExitStack()
    try:
        route = _Route(admin_dsn, app_password, secrets_config)
        # the route is served for the whole proof, so it also sees the stopped proxy
        route.base = served.enter_context(route.proof._running_app(route.app))
        with harness.running_proxy(work, admin_dsn) as proxy:
            route.port[0] = proxy.port
            # the product trusts this run's CA the normal way
            os.environ["SSL_CERT_FILE"] = str(proxy.ca_bundle)
            policy = ConnectionPolicy(
                name="ftf1201f1-real-litellm",
                allowed_schemes=frozenset({"https"}),
                allowed_ports=frozenset({proxy.port}),
                explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
            )

            def detect(name: str, key: str) -> object:
                KEYS[f"litellm/{name}"] = key
                return detect_registration_capability(
                    base_url=proxy.base_url,
                    secret_ref=f"openbao://kv/litellm/{name}/key",
                    secret_config=secrets_config,
                    policy=policy,
                )

            admin = harness.user_key(proxy, "sovra-mgmt", "proxy_admin")
            internal = harness.user_key(proxy, "sovra-inference", "internal_user")
            viewer = harness.user_key(proxy, "sovra-viewer", "proxy_admin_viewer")

            status, raw = harness.call(proxy, "GET", "/user/info", admin)
            check(
                f"the real proxy's self-lookup by an admin user's key names no user (the shape FTF-1201 never saw): {json.dumps(raw)[:120]}",
                status == 200 and isinstance(raw, dict) and raw.get("user_info") is None,
            )
            result = detect("admin", admin)
            check(
                f"a proxy_admin user's key -> management_capable ({getattr(result, 'state', None)}, {getattr(result, 'observed_role', None)})",
                getattr(result, "state", None) == RegistrationCapabilityState.MANAGEMENT_CAPABLE
                and getattr(result, "observed_role", None) == "proxy_admin",
            )
            body = {
                "model_name": "ftf1201f1-probe",
                "litellm_params": {
                    "model": "openai/probe",
                    "api_base": "http://127.0.0.1:9/v1",
                    "api_key": "sk-not-a-real-upstream",
                },
                "model_info": {"id": "ftf1201f1-probe"},
            }
            created, _ = harness.call(proxy, "POST", "/model/new", admin, body)
            deleted, _ = harness.call(
                proxy, "POST", "/model/delete", admin, {"id": "ftf1201f1-probe"}
            )
            check(
                f"... and that key really may register a model with the real proxy ({created}, deleted {deleted})",
                created == 200 and deleted == 200,
            )
            result = detect("internal", internal)
            refused, _ = harness.call(proxy, "POST", "/model/new", internal, body)
            check(
                f"an internal_user user's key -> inference_only, and the real proxy refuses it a registration ({getattr(result, 'state', None)}, {refused})",
                getattr(result, "state", None) == RegistrationCapabilityState.INFERENCE_ONLY
                and refused in (401, 403),
            )
            result = detect("viewer", viewer)
            check(
                f"a proxy_admin_viewer user's key -> inference_only, never capable ({getattr(result, 'state', None)})",
                getattr(result, "state", None) == RegistrationCapabilityState.INFERENCE_ONLY,
            )
            result = detect("master", proxy.master_key)
            check(
                f"the master key -> malformed_response: it has no user, so it is never the management binding ({getattr(result, 'state', None)})",
                getattr(result, "state", None) == RegistrationCapabilityState.MALFORMED_RESPONSE,
            )

            # -- the certified FTF-1201 route, re-run against the real proxy --
            gateway = proxy.base_url
            ids = {
                name: route.connect(gateway, name, key)
                for name, key in (
                    ("route-admin", admin),
                    ("route-internal", internal),
                    ("route-viewer", viewer),
                    ("route-master", proxy.master_key),
                    ("route-revoked", internal),
                    ("route-down", admin),
                )
            }
            status, _ = route.capability(ids["route-admin"], principal=None)
            check(f"route: an unauthenticated call is denied (401, got {status})", status == 401)
            route.expect(
                "a proxy_admin user's key", ids["route-admin"], "management_capable", "proxy_admin"
            )
            route.expect(
                "an internal_user user's key",
                ids["route-internal"],
                "inference_only",
                "internal_user",
            )
            route.expect(
                "a proxy_admin_viewer user's key",
                ids["route-viewer"],
                "inference_only",
                "proxy_admin_viewer",
            )
            route.expect("the master key", ids["route-master"], "malformed_response")
            status, _ = route.capability(ids["route-admin"], org=route.org2, principal=route.admin2)
            check(
                f"route: another organization's connection is denied like a missing one (404, got {status})",
                status == 404,
            )
            revoked = route.proof._request(
                route.base,
                "DELETE",
                route.path(route.org1, ids["route-viewer"]),
                principal=route.admin1,
            )
            status, _ = route.capability(ids["route-viewer"])
            check(
                f"route: a revoked connection is refused, never dialed (revoke {revoked.status}, then 409, got {status})",
                revoked.status == 200 and status == 409,
            )
            harness.call(proxy, "POST", "/key/delete", proxy.master_key, {"keys": [internal]})
            route.expect("a deleted key", ids["route-revoked"], "forbidden")
            result = detect("revoked", internal)
            check(
                f"a deleted key -> forbidden ({getattr(result, 'state', None)})",
                getattr(result, "state", None) in (RegistrationCapabilityState.FORBIDDEN,),
            )

            # -- FTF-1201-F1b: a proxy_admin user's key restricted by its own allowed_routes --
            def restricted_key(**fields: object) -> str:
                status, made = harness.call(
                    proxy,
                    "POST",
                    "/key/generate",
                    proxy.master_key,
                    {"user_id": "sovra-mgmt", **fields},
                )
                if status != 200 or not isinstance(made, dict) or type(made.get("key")) is not str:
                    raise RuntimeError(f"the proxy did not generate the key ({status})")
                return str(made["key"])

            probe_id = [0]

            def registers(key: str) -> int:
                probe_id[0] += 1
                model = f"ftf1201f1b-probe-{probe_id[0]}"
                status, _ = harness.call(
                    proxy, "POST", "/model/new", key, {**body, "model_info": {"id": model}}
                )
                if status == 200:
                    harness.call(proxy, "POST", "/model/delete", proxy.master_key, {"id": model})
                return status

            for label, routes, expected in (
                ("info_routes", ["info_routes"], (RegistrationCapabilityState.INFERENCE_ONLY,)),
                (
                    "an explicit route list",
                    ["/chat/completions", "/user/info", "/key/info"],
                    (RegistrationCapabilityState.INFERENCE_ONLY,),
                ),
                (
                    "llm_api_routes",
                    ["llm_api_routes"],
                    # its own lookups are refused too: a typed blocker, never capable
                    (
                        RegistrationCapabilityState.FORBIDDEN,
                        RegistrationCapabilityState.INFERENCE_ONLY,
                    ),
                ),
            ):
                key = restricted_key(allowed_routes=routes)
                result = detect(f"f1b-{probe_id[0]}-{label.replace(' ', '-')}", key)
                refused = registers(key)
                check(
                    f"F1b: a proxy_admin user's key limited to {label} -> {getattr(result, 'state', None)}, never capable, and the real proxy refuses it a registration ({refused})",
                    getattr(result, "state", None) in expected and refused == 403,
                )
            for label, routes in (
                ("management_routes", ["management_routes"]),
                (
                    "an explicit list with both registration routes",
                    ["/user/info", "/key/info", "/model/new", "/model/delete"],
                ),
            ):
                key = restricted_key(allowed_routes=routes)
                result = detect(f"f1b-ok-{label.replace(' ', '-')}", key)
                allowed = registers(key)
                check(
                    f"F1b: a proxy_admin user's key allowed {label} -> {getattr(result, 'state', None)}, and the real proxy lets it register ({allowed})",
                    getattr(result, "state", None) == RegistrationCapabilityState.MANAGEMENT_CAPABLE
                    and allowed == 200,
                )
            expiring = restricted_key(duration="1s")
            import time

            time.sleep(3)
            status, raw = harness.call(proxy, "GET", "/user/info", expiring)
            result = detect("f1b-expired", expiring)
            check(
                f"F1b: an expired key -> forbidden (the proxy answers {status} {json.dumps(raw)[:80]}; got {getattr(result, 'state', None)})",
                getattr(result, "state", None) == RegistrationCapabilityState.FORBIDDEN,
            )
            KEYS["litellm/after"] = admin
        # the proxy is stopped now
        result = detect_registration_capability(
            base_url=proxy.base_url,
            secret_ref="openbao://kv/litellm/after/key",
            secret_config=secrets_config,
            policy=policy,
        )
        check(
            f"the proxy stopped -> unavailable, never capable ({getattr(result, 'state', None)})",
            getattr(result, "state", None) == RegistrationCapabilityState.UNAVAILABLE,
        )
        route.expect("the proxy stopped", ids["route-down"], "unavailable")
    except Exception as exc:  # noqa: BLE001 -- the proof reports, with the proxy's log
        check(f"the proof ran to the end ({type(exc).__name__}: {exc})", False)
        print(harness.log_tail(work))
    finally:
        served.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
