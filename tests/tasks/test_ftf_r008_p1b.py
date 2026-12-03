#!/usr/bin/env python3
# ruff: noqa: E501 -- one check per line
"""FTF-R008-P1b -- the Factory's MLflow client reaches the placement's MLflow (HTTP Basic).

Control-plane ruling (2026-12-02): the Factory owns the adapter, so it follows what the pinned
MLflow really supports. The built-in auth app accepts only HTTP Basic, so the client gains a
deployment-selected Basic mode next to its Bearer mode; credentials come from the secret store
by reference and never reach a file, a log or an error. No auth-translating proxy.

B1 header      Basic sends exactly `Basic base64(username:password)`; Bearer is unchanged; no
               credential sends no Authorization header.
B2 refusals    token and basic together, a username with a colon, a control character in either
               part, and an empty part are refused before any request is made.
B3 redaction   a server or transport error that echoes the password, the encoded header value or
               the token is scrubbed.
B4 binding     `client_from_binding` selects Basic only for a secret that is exactly
               {"auth": "basic", "username", "password"}; any other plain value is a Bearer
               token; a JSON-shaped value of any other shape (a BOM, a duplicated key included)
               is refused without echoing it.
B5 CORS        (front-door ruling (A), condition 2) the real API grants CORS, with credentials,
               to exactly the web front door's origin; another port, a trailing slash, `null`
               and a foreign origin get no grant; a wildcard stops the API at start.

B7 boundary    (FTF-H027-P4c-B) through an enforced boundary that declares MLflow on `registry`,
               Basic reaches the server; one that does not declare it refuses before any request;
               no credential in the refusal or any log record; no boundary: Basic directly.
B6 requalify   the certified FTF-R005 MLflow proofs (test_ftf_r005.py, test_ftf_r005_r2.py) are
               re-run on this tree (Law 15).

Live evidence against the real MLflow of infra/internal/compose.yaml (the Factory's own client,
Basic answered, Bearer refused) is P04 of tests/integration/test_internal_placement.py.

Run directly: python3 tests/tasks/test_ftf_r008_p1b.py
"""

from __future__ import annotations

import base64
import ipaddress
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (ROOT, ROOT / "apps/api"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from packages.integrations.mlflow.client import (  # noqa: E402
    MlflowClient,
    TrackingRejectedError,
    TrackingUnavailableError,
)
from packages.integrations.mlflow.durable_outbox import client_from_binding  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

_failures: list[str] = []


def check(tag: str, label: str, ok: object, detail: object = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {detail}"))
    if not ok:
        _failures.append(f"{tag}: {label}")


class Stub:
    def __init__(self) -> None:
        self.seen: list[str | None] = []
        self.reply: tuple[int, bytes] = (
            200,
            b'{"experiment": {"experiment_id": "1", "lifecycle_stage": "active"}}',
        )
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                stub.seen.append(self.headers.get("Authorization"))
                status, body = stub.reply
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _serve

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def policy(self) -> ConnectionPolicy:
        return ConnectionPolicy(
            name="stub",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({self.port}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
        )


def _err(fn: Any) -> BaseException | None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 -- the test inspects the exact class
        return exc
    return None


USER = "factory-tracker"
PASSWORD = "pw-" + "q" * 20 + "-Z9"
ENCODED = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


def test_header(stub: Stub) -> None:
    stub.seen.clear()
    MlflowClient(stub.url, stub.policy(), basic=(USER, PASSWORD)).get_or_create_experiment("e")
    check(
        "B1",
        "Basic sends exactly base64(username:password)",
        stub.seen == [f"Basic {ENCODED}"],
        stub.seen,
    )
    stub.seen.clear()
    MlflowClient(stub.url, stub.policy(), token="tok-123").get_or_create_experiment("e")
    check("B1", "Bearer is unchanged", stub.seen == ["Bearer tok-123"], stub.seen)
    stub.seen.clear()
    MlflowClient(stub.url, stub.policy()).get_or_create_experiment("e")
    check("B1", "no credential sends no Authorization header", stub.seen == [None], stub.seen)


def test_refusals(stub: Stub) -> None:
    stub.seen.clear()
    cases = {
        "token and basic together": {"token": "t", "basic": (USER, PASSWORD)},
        "a username with a colon": {"basic": ("a:b", PASSWORD)},
        "a CR/LF in the password": {"basic": (USER, "x\r\nX-Evil: 1")},
        "a control character in the username": {"basic": ("u\x00", PASSWORD)},
        "an empty password": {"basic": (USER, "")},
        "an empty username": {"basic": ("", PASSWORD)},
        "a non-pair": {"basic": cast(Any, (USER,))},
    }
    for label, kw in cases.items():
        exc = _err(
            lambda kw=kw: MlflowClient(stub.url, stub.policy(), **kw).get_or_create_experiment("e")
        )
        check(
            "B2",
            f"{label} is refused before any request",
            type(exc) is ValueError and PASSWORD not in str(exc) and not stub.seen,
            (type(exc), str(exc)[:80]),
        )


def test_redaction(stub: Stub) -> None:
    echo = json.dumps(
        {"error_code": "PERMISSION_DENIED", "message": f"bad {PASSWORD} {ENCODED}"}
    ).encode()
    stub.reply = (403, echo)
    exc = _err(
        lambda: MlflowClient(
            stub.url, stub.policy(), basic=(USER, PASSWORD)
        ).get_or_create_experiment("e")
    )
    text = str(exc)
    check(
        "B3",
        "a server refusal that echoes the password and the encoded value leaks neither",
        isinstance(exc, TrackingRejectedError) and PASSWORD not in text and ENCODED not in text,
        text[:200],
    )
    stub.reply = (500, json.dumps({"message": f"boom {PASSWORD}"}).encode())
    exc = _err(
        lambda: MlflowClient(
            stub.url, stub.policy(), basic=(USER, PASSWORD)
        ).get_or_create_experiment("e")
    )
    check(
        "B3",
        "a server outage echoing the password is scrubbed and stays an outage",
        isinstance(exc, TrackingUnavailableError) and PASSWORD not in str(exc),
        str(exc)[:200],
    )
    scrubbed = MlflowClient(stub.url, stub.policy(), basic=(USER, PASSWORD))._scrub(
        f"transport said {PASSWORD} and {ENCODED}"
    )
    check(
        "B3",
        "the client's scrubber redacts both the password and the encoded header value",
        scrubbed == "transport said [redacted] and [redacted]",
        scrubbed,
    )
    stub.reply = (403, json.dumps({"message": "bad tok-SECRET-1"}).encode())
    exc = _err(
        lambda: MlflowClient(
            stub.url, stub.policy(), token="tok-SECRET-1"
        ).get_or_create_experiment("e")
    )
    check(
        "B3", "the Bearer token is still scrubbed", "tok-SECRET-1" not in str(exc), str(exc)[:200]
    )
    stub.reply = (200, b'{"experiment": {"experiment_id": "1", "lifecycle_stage": "active"}}')


def _binding(stub: Stub) -> Any:
    return cast(
        Any,
        SimpleNamespace(
            component_key="mlflow",
            deployment_mode="internal_service",
            approved_endpoint=stub.url,
            secret_reference="openbao://sovra/mlflow-tracker",
        ),
    )


def test_binding(stub: Stub) -> None:
    basic_secret = json.dumps({"auth": "basic", "username": USER, "password": PASSWORD})
    stub.seen.clear()
    client_from_binding(
        _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: basic_secret
    ).get_or_create_experiment("e")
    check("B4", "a basic secret selects HTTP Basic", stub.seen == [f"Basic {ENCODED}"], stub.seen)
    stub.seen.clear()
    client_from_binding(
        _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: " \n" + basic_secret
    ).get_or_create_experiment("e")
    check(
        "B4",
        "a basic secret after leading whitespace is still HTTP Basic, never a Bearer token",
        stub.seen == [f"Basic {ENCODED}"],
        stub.seen,
    )
    stub.seen.clear()
    client_from_binding(
        _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: "plain-token-1"
    ).get_or_create_experiment("e")
    check(
        "B4",
        "a plain secret stays a Bearer token",
        stub.seen == ["Bearer plain-token-1"],
        stub.seen,
    )
    bad = {
        "an extra key": {"auth": "basic", "username": USER, "password": PASSWORD, "role": "admin"},
        "a missing password": {"auth": "basic", "username": USER},
        "another auth kind": {"auth": "digest", "username": USER, "password": PASSWORD},
        "a non-string password": {"auth": "basic", "username": USER, "password": 7},
        "an empty username": {"auth": "basic", "username": "", "password": PASSWORD},
    }
    for label, value in bad.items():
        stub.seen.clear()
        exc = _err(
            lambda value=value: client_from_binding(
                _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: json.dumps(value)
            )
        )
        check(
            "B4",
            f"a JSON secret with {label} is refused without echo",
            isinstance(exc, TrackingRejectedError) and PASSWORD not in str(exc) and not stub.seen,
            str(exc)[:120],
        )
    raw_cases = {
        "a byte-order mark before the JSON": "\ufeff"
        + json.dumps({"auth": "basic", "username": USER, "password": PASSWORD}),
        "a duplicated auth key": '{"auth": "bearer", "auth": "basic", "username": '
        + json.dumps(USER)
        + ', "password": '
        + json.dumps(PASSWORD)
        + "}",
        # P1-F1 (A5): any JSON-shaped value is a structured credential, never a Bearer token
        "a JSON array": json.dumps([USER, PASSWORD]),
        "a JSON array after whitespace": "  " + json.dumps([USER, PASSWORD]),
        "a JSON string": json.dumps(PASSWORD),
        "a JSON array after a byte-order mark": "\ufeff" + json.dumps([USER, PASSWORD]),
        "a basic object after a zero-width space": "\u200b"
        + json.dumps({"auth": "basic", "username": USER, "password": PASSWORD}),
        "a JSON array after a word joiner": "\u2060" + json.dumps([USER, PASSWORD]),
    }
    for label, raw in raw_cases.items():
        stub.seen.clear()
        exc = _err(
            lambda raw=raw: client_from_binding(
                _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: raw
            )
        )
        check(
            "B4",
            f"a secret with {label} is refused without echo, never sent as Bearer",
            isinstance(exc, TrackingRejectedError) and PASSWORD not in str(exc) and not stub.seen,
            (type(exc), str(exc)[:120]),
        )
    exc = _err(
        lambda: client_from_binding(
            _binding(stub), policy=stub.policy(), resolve_secret=lambda ref: "{not json " + PASSWORD
        )
    )
    check(
        "B4",
        "a value that starts as JSON but does not parse is refused without echo",
        isinstance(exc, TrackingRejectedError) and PASSWORD not in str(exc),
        str(exc)[:120],
    )


WEB_ORIGIN = "http://127.0.0.1:3000"


def _app_env() -> dict[str, str]:
    return {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app@127.0.0.1:1/factory",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/factory-db",
        "SOVRA_LITELLM_GATEWAY_URL": "http://litellm.invalid:4000",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "openbao://sovra/litellm",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "100",
        "SOVRA_OIDC_ISSUER": "http://idp.invalid",
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "openbao://sovra/oidc-client",
        "SOVRA_OIDC_REDIRECT_URI": "http://127.0.0.1:8080/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.invalid/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "http://idp.invalid/token",
        "SOVRA_OIDC_JWKS_URI": "http://idp.invalid/jwks",
        "SOVRA_OIDC_ALLOWED_ORIGIN": WEB_ORIGIN,
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "openbao://sovra/session-signing",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "client-secret-for-test",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": "signing-key-for-test-" + "k" * 32,
    }


def test_cors() -> None:
    """B5 (Control-plane ruling, front door (A), condition 2): the real API grants CORS to exactly
    the web front door's origin, with credentials, and to no other origin."""
    import os

    from fastapi.testclient import TestClient

    saved = {k: os.environ.get(k) for k in _app_env()}
    os.environ.update(_app_env())
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    try:
        from app.main import create_app

        app = create_app()
        # The installed configuration itself: exactly one CORS middleware, granting exactly the
        # web front door's origin, no regex and no wildcard (a black-box probe cannot enumerate
        # every extra origin a widened list would admit).
        cors = [
            m for m in app.user_middleware if getattr(m.cls, "__name__", "") == "CORSMiddleware"
        ]
        kwargs = dict(cors[0].kwargs) if len(cors) == 1 else {}
        check(
            "B5",
            "the API installs exactly one CORS middleware whose only origin is the web front door's",
            len(cors) == 1
            and kwargs.get("allow_origins") == [WEB_ORIGIN]
            and not kwargs.get("allow_origin_regex")
            and kwargs.get("allow_credentials") is True,
            [(getattr(m.cls, "__name__", m.cls), m.kwargs) for m in app.user_middleware],
        )
        client = TestClient(app)
        pre = {
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        }
        ok = client.options("/openapi.json", headers={"Origin": WEB_ORIGIN, **pre})
        check(
            "B5",
            "a preflight from the web front door is granted, with credentials",
            ok.headers.get("access-control-allow-origin") == WEB_ORIGIN
            and ok.headers.get("access-control-allow-credentials") == "true",
            dict(ok.headers),
        )
        for other in ("http://evil.example", "http://127.0.0.1:3001", "null", WEB_ORIGIN + "/"):
            bad = client.options("/openapi.json", headers={"Origin": other, **pre})
            simple = client.get("/openapi.json", headers={"Origin": other})
            check(
                "B5",
                f"origin {other!r} gets no CORS grant (preflight or simple request)",
                "access-control-allow-origin" not in bad.headers
                and "access-control-allow-origin" not in simple.headers,
                (dict(bad.headers), dict(simple.headers)),
            )
        simple = client.get("/openapi.json", headers={"Origin": WEB_ORIGIN})
        check(
            "B5",
            "a credentialed read from the web front door is granted to that origin only",
            simple.headers.get("access-control-allow-origin") == WEB_ORIGIN,
            dict(simple.headers),
        )
        # The CORS pin sits next to the start-time identity check (FTF-H027-P4c) in create_app;
        # that check must still stop the API under an enforced boundary that does not declare
        # the identity provider (the committed manifest declares none). Fresh process: the
        # boundary is loaded once per process.
        import subprocess

        boundary = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps/api')!r}]\n"
                "from app.main import create_app\n"
                "try:\n    create_app()\nexcept Exception as e:\n    print(type(e).__name__)\n"
                "else:\n    print('started')",
            ],
            env={
                **os.environ,
                "SOVRA_PRIVATE_BOUNDARY": str(ROOT / "infra/policies/private_data_plane.yaml"),
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        check(
            "B5",
            "under an enforced boundary without the identity provider the API still refuses to start",
            boundary.stdout.strip().splitlines()[-1:] == ["IdentityProviderNotPermittedError"],
            (boundary.stdout[-300:], boundary.stderr[-300:]),
        )
        os.environ["SOVRA_OIDC_ALLOWED_ORIGIN"] = "*"
        exc = _err(create_app)
        check(
            "B5",
            "a wildcard allowed origin stops the API at start",
            exc is not None and not isinstance(exc, SystemExit),
            exc,
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_boundary(stub: Stub) -> None:
    """B7 (FTF-H027-P4c-B, merged first): the client's one transport is the private boundary's
    `registry` surface when a boundary is enforced. HTTP Basic travels through it unchanged; a
    boundary that does not declare MLflow refuses before any request; and neither the refusal nor
    any log record carries the password or the encoded header value."""
    import logging
    import os

    import packages.security.privacy_boundary as pb

    def boundary(registry: list[dict[str, Any]]) -> Any:
        surfaces: dict[str, list[dict[str, Any]]] = {name: [] for name in pb.BOUNDARY_SURFACES}
        surfaces["registry"] = registry
        return pb.parse_private_boundary(
            {
                "schema_version": 1,
                "boundary_id": "r008-p1b",
                "profile": "zero_egress",
                "deployment": {
                    "account": "a",
                    "cluster": "none",
                    "network": "lo",
                    "storage": "s",
                    "region": "r",
                    "operator_identities": ["op"],
                },
                "threat_model_exclusions": [
                    "authorized_operator_access",
                    "model_memorization",
                    "privileged_host_compromise",
                    "ciphertext_only_capture",
                ],
                "surfaces": surfaces,
            }
        )

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage() + " " + str(record.args or ""))

    handler = Capture(level=logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    declared = {
        "name": "mlflow",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": stub.port,
        "network": "127.0.0.1/32",
    }
    try:
        for label, registry in (("declared", [declared]), ("undeclared", [])):
            os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
            pb._RUNTIME["boundary"] = boundary(registry)
            stub.seen.clear()
            exc = _err(
                lambda: MlflowClient(
                    stub.url, stub.policy(), basic=(USER, PASSWORD)
                ).get_or_create_experiment("e")
            )
            text = str(exc) + repr(exc) + " ".join(records)
            if label == "declared":
                check(
                    "B7",
                    "under an enforced boundary that declares MLflow, HTTP Basic reaches the server through it",
                    exc is None and stub.seen == [f"Basic {ENCODED}"],
                    (exc, stub.seen),
                )
            else:
                check(
                    "B7",
                    "a boundary that does not declare MLflow refuses before any request (TrackingRejectedError)",
                    isinstance(exc, TrackingRejectedError) and not stub.seen,
                    (type(exc), stub.seen),
                )
            check(
                "B7",
                f"no credential in the refusal or any log record ({label})",
                PASSWORD not in text and ENCODED not in text,
                text[:200],
            )
    finally:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()
        root.removeHandler(handler)
        root.setLevel(old_level)
    stub.seen.clear()
    MlflowClient(stub.url, stub.policy(), basic=(USER, PASSWORD)).get_or_create_experiment("e")
    check(
        "B7",
        "with no boundary the same client still sends HTTP Basic directly",
        stub.seen == [f"Basic {ENCODED}"],
        stub.seen,
    )


def test_requalification() -> None:
    """B6 (Law 15): the client and binding changed, so the certified FTF-R005 MLflow proofs are
    re-run here, on this tree, as part of this task's proof."""
    import subprocess

    for name in ("test_ftf_r005.py", "test_ftf_r005_r2.py"):
        run = subprocess.run(
            [sys.executable, str(ROOT / "tests/tasks" / name)],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        check(
            "B6",
            f"FTF-R005 requalification: {name} passes on this tree",
            run.returncode == 0,
            (run.stdout[-300:], run.stderr[-300:]),
        )


def main() -> int:
    stub = Stub()
    test_header(stub)
    test_refusals(stub)
    test_redaction(stub)
    test_binding(stub)
    test_boundary(stub)
    stub.server.shutdown()
    test_cors()
    test_requalification()
    if _failures:
        print(f"\nFTF-R008-P1b MLflow client: {len(_failures)} FAILED")
        return 1
    print("\nFTF-R008-P1b MLflow client tests: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
