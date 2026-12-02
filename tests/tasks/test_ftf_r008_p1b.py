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
               token; a JSON-shaped value of any other shape is refused without echoing it.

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


def main() -> int:
    stub = Stub()
    test_header(stub)
    test_refusals(stub)
    test_redaction(stub)
    test_binding(stub)
    stub.server.shutdown()
    if _failures:
        print(f"\nFTF-R008-P1b MLflow client: {len(_failures)} FAILED")
        return 1
    print("\nFTF-R008-P1b MLflow client tests: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
