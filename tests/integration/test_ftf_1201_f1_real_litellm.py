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

The secret backend is an OpenBao-shaped stand-in in this process (the keys are resolved through
the real `resolve_secret_ref`); the gateway is the real one.

Needs SOVRA_DATABASE_URL (a role that may create a database: the proxy keeps its models in its
own database on the same server) and SOVRA_LITELLM_PROXY_IMAGE or SOVRA_LITELLM_PROXY_BIN.
Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1201_f1_real_litellm.py
"""

from __future__ import annotations

import atexit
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


def main() -> None:
    admin_dsn = os.environ.get("SOVRA_DATABASE_URL", "")
    if not admin_dsn:
        print("SOVRA_DATABASE_URL is not set")
        sys.exit(2)
    backend = ThreadingHTTPServer(("127.0.0.1", 0), _SecretBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    atexit.register(backend.shutdown)
    secrets_config = OpenBaoConfig(
        address=f"http://127.0.0.1:{backend.server_address[1]}", token=TOKEN
    )
    work = Path(tempfile.mkdtemp(prefix="ftf1201f1-"))
    try:
        with harness.running_proxy(work, admin_dsn) as proxy:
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
            harness.call(proxy, "POST", "/key/delete", proxy.master_key, {"keys": [internal]})
            result = detect("revoked", internal)
            check(
                f"a deleted key -> forbidden ({getattr(result, 'state', None)})",
                getattr(result, "state", None) in (RegistrationCapabilityState.FORBIDDEN,),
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
    except Exception as exc:  # noqa: BLE001 -- the proof reports, with the proxy's log
        check(f"the proof ran to the end ({type(exc).__name__}: {exc})", False)
        print(harness.log_tail(work))
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
