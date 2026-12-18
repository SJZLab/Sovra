#!/usr/bin/env python3
"""FTF-H027-P4c-1 -- hardening of the transports P4a/P4b already routed, and the
identity-provider startup refusal (Control-plane rulings of 2026-12-02).

Criterion ids:
  FTF-H027-P4C1-I  under an enforced boundary the API refuses to start unless the OIDC
                   token and JWKS endpoints are declared identity endpoints (typed, named
                   reason, no URL echoed, no bypass); no boundary checks nothing
  FTF-H027-P4C1-M  a caller `max_bytes` bounds the read on both paths (plain H006
                   `guarded_fetch` and the in-boundary read): exactly max_bytes passes,
                   one more byte is `ResponseTooLargeError` (an `OutboundGuardError`)
  FTF-H027-P4C1-A  the caller's own H006 allowlist is applied to the address the boundary
                   pinned: the boundary narrows a call, never widens it
  FTF-H027-P4C1-R  the private S3 resolver passes its known size as `max_bytes` and names
                   an oversized body as the size mismatch it is (`PartialUploadError`)
  FTF-H027-P4C1-L  a connection-policy or boundary refusal while loading a base artifact
                   (manifest, listing or file) is the coded `artifact_location_denied`
                   refusal (state failed), never a raw exception or an outage
  FTF-H027-P4C1-C  a malformed Content-Length on the storage stream is an `S3Error`

Every guarantee is pinned by a self-injected fault (FAULTS) that turns this suite RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c1.py
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ipaddress  # noqa: E402

import packages.security.privacy_boundary as pb  # noqa: E402
import test_ftf_0706 as t6  # noqa: E402
from packages.security.outbound_guard import (  # noqa: E402
    GuardedResponse,
    OutboundGuardError,
    ResponseTooLargeError,
    guarded_fetch,
    read_capped,
)
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    guarded_fetch_in_boundary,
    parse_private_boundary,
)
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402

from app.artifacts import private_s3_artifact_resolver as s3_resolver  # noqa: E402
from app.auth import oidc_login  # noqa: E402
from app.auth.oidc_settings import OidcSettings  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    S3Client,
    S3Credentials,
    S3Endpoint,
    S3Error,
)

FAILURES: list[str] = []
# `scripts/mutation_gate.py` edits the real modules in place and re-runs this file once per
# mutant; the self-injected faults below would race that and only repeat its work, so they
# step aside there (the FTF-0616-F1 / FTF-0617 precedent).
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")
BODY = bytes(range(64))


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _err(fn: Any) -> BaseException | None:
    try:
        result = fn()
        if hasattr(result, "__next__"):
            list(result)
    except BaseException as exc:  # noqa: BLE001 - the type is the assertion
        return exc
    return None


class _State:
    mode = "ok"
    requests = 0


def _server() -> tuple[int, _State]:
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state.requests += 1
            if self.path in ("/redirect-to-object", "/redirect-loop"):
                target = "/bucket/object" if self.path == "/redirect-to-object" else self.path
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                self.close_connection = True
                return
            if state.mode == "bigerr":
                big = b"e" * (200 * 1024)
                self.send_response(404)
                self.send_header("Content-Length", str(len(big)))
                self.end_headers()
                self.wfile.write(big)
                self.close_connection = True
                return
            if state.mode == "status300":
                self.send_response(300)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                self.close_connection = True
                return
            self.send_response(200)
            if state.mode == "badlen":
                self.send_header("Content-Length", "64x")
            elif state.mode == "truncate":
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(BODY[:50])
                self.close_connection = True
                return
            else:
                self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
            self.close_connection = True

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *_a: None  # type: ignore[method-assign]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT, STATE = _server()
URL = f"http://127.0.0.1:{PORT}/bucket/object"
LOOPBACK = ConnectionPolicy(
    name="t",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
)


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c1-test",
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


def _ep(port: int, host: str = "127.0.0.1", scheme: str = "http") -> dict[str, Any]:
    return {"name": "ep", "scheme": scheme, "host": host, "port": port, "network": f"{host}/32"}


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


def _oidc_settings(idp: str) -> Any:
    return OidcSettings.from_env(
        {
            "SOVRA_OIDC_ISSUER": idp,
            "SOVRA_OIDC_CLIENT_ID": "c",
            "SOVRA_OIDC_CLIENT_SECRET_REF": "secret://oidc/client-secret",
            "SOVRA_OIDC_REDIRECT_URI": "http://127.0.0.1:8080/auth/callback",
            "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": f"{idp}/authorize",
            "SOVRA_OIDC_TOKEN_ENDPOINT": f"{idp}/token",
            "SOVRA_OIDC_JWKS_URI": f"{idp}/jwks",
            "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "secret://session/signing-key",
            "SOVRA_OIDC_ALLOWED_ORIGIN": "http://127.0.0.1:3000",
        },
        production=False,
    )


def test_identity_startup() -> None:
    idp = "http://127.0.0.1:9443"
    settings = _oidc_settings(idp)
    declared = _boundary(identity=[_ep(9443)])
    check(
        "FTF-H027-P4C1-I",
        "a declared identity provider passes the startup check",
        _err(lambda: oidc_login.require_identity_provider_in_boundary(settings, declared)) is None,
    )
    check(
        "FTF-H027-P4C1-I",
        "no boundary configured checks nothing",
        _err(lambda: oidc_login.require_identity_provider_in_boundary(settings, None)) is None,
    )
    for label, boundary in (
        ("nothing declared on identity", _boundary()),
        ("the provider declared only on data, not identity", _boundary(data=[_ep(9443)])),
        ("another port on the provider's host", _boundary(identity=[_ep(9444)])),
    ):
        exc = _err(lambda b=boundary: oidc_login.require_identity_provider_in_boundary(settings, b))
        check(
            "FTF-H027-P4C1-I",
            f"startup refuses with the typed reason: {label}",
            type(exc) is oidc_login.IdentityProviderNotPermittedError
            and getattr(exc, "code", None) == "identity_provider_not_permitted"
            and "identity provider host is not permitted by the private boundary" in str(exc)
            and "9443" not in str(exc)
            and exc.__cause__ is None,
        )
    jwks_only = _oidc_settings(idp)
    object.__setattr__(jwks_only, "jwks_uri", "http://127.0.0.1:9555/jwks")
    check(
        "FTF-H027-P4C1-I",
        "the JWKS endpoint is checked too, not only the token endpoint",
        type(_err(lambda: oidc_login.require_identity_provider_in_boundary(jwks_only, declared)))
        is oidc_login.IdentityProviderNotPermittedError,
    )
    token_only = _oidc_settings(idp)
    object.__setattr__(token_only, "token_endpoint", "http://127.0.0.1:9555/token")
    check(
        "FTF-H027-P4C1-I",
        "the token endpoint is checked",
        type(_err(lambda: oidc_login.require_identity_provider_in_boundary(token_only, declared)))
        is oidc_login.IdentityProviderNotPermittedError,
    )
    browser_only = _oidc_settings(idp)
    object.__setattr__(browser_only, "authorization_endpoint", "https://public.example/authorize")
    check(
        "FTF-H027-P4C1-I",
        "the browser-side authorization endpoint is not a server call and is not checked",
        _err(lambda: oidc_login.require_identity_provider_in_boundary(browser_only, declared))
        is None,
    )
    main_source = (ROOT / "apps" / "api" / "app" / "main.py").read_text(encoding="utf-8")
    check(
        "FTF-H027-P4C1-I",
        "create_app runs the check on the loaded boundary, right after the OIDC settings",
        "require_identity_provider_in_boundary(settings, boundary)" in main_source
        and main_source.index("settings = OidcSettings.from_env")
        < main_source.index("require_identity_provider_in_boundary(settings, boundary)")
        < main_source.index("app_settings = Settings.from_env()"),
    )


def test_identity_opener_gate() -> None:
    """Both halves of the identity opener's lazy gate, each in a fresh process (the boundary
    module not yet loaded): with SOVRA_PRIVATE_BOUNDARY naming the committed manifest
    (identity: []) the call is refused with no request; with no variable it is plain urllib
    and never imports the boundary module."""
    import json

    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/jwks"
    script = (
        "import json, sys, urllib.request\n"
        f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps' / 'api')!r}]\n"
        "from app.auth import oidc_login\n"
        "before = 'packages.security.privacy_boundary' in sys.modules\n"
        "try:\n"
        f"    oidc_login.identity_provider_opener(urllib.request.Request({url!r})).close()\n"
        "    outcome = 'answered'\n"
        "except Exception as exc:  # noqa: BLE001\n"
        "    outcome = type(exc).__name__\n"
        "after = 'packages.security.privacy_boundary' in sys.modules\n"
        "print(json.dumps({'before': before, 'after': after, 'outcome': outcome}))\n"
    )
    base_env = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
    manifest = ROOT / "infra" / "policies" / "private_data_plane.yaml"
    try:
        for label, env, expect_answer in (
            ("variable set", {**base_env, "SOVRA_PRIVATE_BOUNDARY": str(manifest)}, False),
            ("no variable", base_env, True),
        ):
            before = len(hits)
            proc = subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120
            )
            lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
            result = json.loads(lines[-1]) if lines else {}
            ok = result.get("before") is False and (
                (result.get("outcome") == "answered" and len(hits) == before + 1
                 and result.get("after") is False)
                if expect_answer
                else (result.get("outcome") not in (None, "answered") and len(hits) == before)
            )  # fmt: skip
            want = (
                "plain urllib, boundary never imported" if expect_answer else "refused, no request"
            )
            check(
                "FTF-H027-P4C1-I",
                f"identity opener, {label}, boundary module not loaded: {want} "
                f"({result or proc.stderr[-300:]})",
                ok,
            )
    finally:
        server.shutdown()


def test_worker_gates() -> None:
    """The variable half of the judge's and the object-store probe's lazy gates, each in a
    fresh process with the boundary module not yet loaded: with SOVRA_PRIVATE_BOUNDARY naming
    the committed manifest (neither declares this stand-in) the call is refused with no
    request (FTF-H027-P4c-A mutation gate)."""
    import json

    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = _answer  # noqa: N815
        do_POST = _answer  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    calls = {
        "judge": (
            "from workers.evaluation import llm_judge_grader as m\n"
            "import ipaddress\n"
            "from packages.security.url_policy import ConnectionPolicy\n"
            f"policy = ConnectionPolicy(name='j', allowed_schemes=frozenset({{'http'}}), "
            f"allowed_ports=frozenset({{{port}}}), "
            "explicit_private_allowlist=(ipaddress.ip_network('127.0.0.1/32'),))\n"
            f"call = lambda: m._judge_fetch('http://127.0.0.1:{port}/v1/chat', policy)\n"
        ),
        "object-store probe": (
            "import urllib.request\n"
            "from workers.training import object_store_probe as m\n"
            f"call = lambda: m._open(urllib.request.Request('http://127.0.0.1:{port}/b'), 5.0)\n"
        ),
    }
    manifest = ROOT / "infra" / "policies" / "private_data_plane.yaml"
    env = {
        **{k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"},
        "SOVRA_PRIVATE_BOUNDARY": str(manifest),
    }
    try:
        for label, code in calls.items():
            script = (
                "import json, sys\n"
                f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps' / 'api')!r}]\n"
                + code
                + "before = 'packages.security.privacy_boundary' in sys.modules\n"
                "try:\n    call()\n    outcome = 'answered'\n"
                "except Exception as exc:  # noqa: BLE001\n    outcome = type(exc).__name__\n"
                "print(json.dumps({'before': before, 'outcome': outcome}))\n"
            )
            before = len(hits)
            proc = subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120
            )
            lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
            result = json.loads(lines[-1]) if lines else {}
            check(
                "FTF-H027-P4C1-G",
                f"{label}: only SOVRA_PRIVATE_BOUNDARY set, boundary module not loaded, an "
                f"undeclared destination is refused with no request "
                f"({result or proc.stderr[-300:]})",
                result.get("before") is False
                and result.get("outcome") not in (None, "answered")
                and len(hits) == before,
            )
    finally:
        server.shutdown()


def test_max_bytes() -> None:
    STATE.mode = "ok"
    check(
        "FTF-H027-P4C1-M",
        "read_capped without a limit reads everything",
        read_capped(lambda *a: BODY, None) == BODY,
    )
    exact = guarded_fetch(URL, LOOPBACK, max_bytes=len(BODY))
    check("FTF-H027-P4C1-M", "plain path: exactly max_bytes is accepted", exact.body == BODY)
    over = _err(lambda: guarded_fetch(URL, LOOPBACK, max_bytes=len(BODY) - 1))
    check(
        "FTF-H027-P4C1-M",
        "plain path: one byte over is ResponseTooLargeError, an OutboundGuardError",
        type(over) is ResponseTooLargeError and isinstance(over, OutboundGuardError),
    )
    check(
        "FTF-H027-P4C1-M",
        "plain path: no limit reads the whole body",
        guarded_fetch(URL, LOOPBACK).body == BODY,
    )
    for bad in (-1, 1.5, "64", True):
        check(
            "FTF-H027-P4C1-M",
            f"an invalid max_bytes ({bad!r}) is refused",
            type(_err(lambda b=bad: read_capped(lambda *a: BODY, b))) is ValueError,
        )
    zero = _err(lambda: read_capped(lambda n: BODY[:n], 0))
    check(
        "FTF-H027-P4C1-M",
        "max_bytes=0 refuses a non-empty body",
        type(zero) is ResponseTooLargeError,
    )
    check(
        "FTF-H027-P4C1-M", "max_bytes=0 accepts an empty body", read_capped(lambda n: b"", 0) == b""
    )
    with _ProcessBoundary(_boundary(registry=[_ep(PORT)])):
        inside = guarded_fetch_in_boundary(URL, LOOPBACK, surface="registry", max_bytes=len(BODY))
        check(
            "FTF-H027-P4C1-M", "boundary path: exactly max_bytes is accepted", inside.body == BODY
        )
        over_b = _err(
            lambda: guarded_fetch_in_boundary(
                URL, LOOPBACK, surface="registry", max_bytes=len(BODY) - 1
            )
        )
        check(
            "FTF-H027-P4C1-M",
            "boundary path: one byte over is ResponseTooLargeError",
            type(over_b) is ResponseTooLargeError,
        )
        whole = guarded_fetch_in_boundary(URL, LOOPBACK, surface="registry")
        check("FTF-H027-P4C1-M", "boundary path: no limit reads the whole body", whole.body == BODY)


def test_redirects_with_max_bytes() -> None:
    """FTF-H027-P4c requalification of FTF-H006 `guarded_fetch` on the code this PR changed:
    a redirect is returned as-is by default (with its own headers), followed and re-dialled
    when the policy allows it (with the same timeout and the caller's max_bytes on the next
    hop), and a redirect loop is bounded by policy.max_redirects."""
    redirecting = ConnectionPolicy(
        name="t-redirect",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({PORT}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
        allow_redirects=True,
        max_redirects=3,
    )
    base = f"http://127.0.0.1:{PORT}"
    plain = guarded_fetch(f"{base}/redirect-to-object", LOOPBACK)
    check(
        "FTF-H027-P4C1-M",
        "a redirect is returned as-is when the policy does not allow following it, with its "
        "own Location header",
        plain.status == 302 and plain.headers.get("Location") == "/bucket/object",
    )
    followed = guarded_fetch(f"{base}/redirect-to-object", redirecting, timeout=5.0)
    check(
        "FTF-H027-P4C1-M",
        "an allowed redirect is followed and the target's body returned",
        followed.status == 200 and followed.body == BODY,
    )
    too_large = _err(
        lambda: guarded_fetch(f"{base}/redirect-to-object", redirecting, max_bytes=len(BODY) - 1)
    )
    check(
        "FTF-H027-P4C1-M",
        f"the caller's max_bytes applies to the redirected hop too ({too_large!r})",
        isinstance(too_large, ResponseTooLargeError),
    )
    loop = _err(lambda: guarded_fetch(f"{base}/redirect-loop", redirecting))
    check(
        "FTF-H027-P4C1-M",
        f"a redirect loop is bounded by max_redirects, as a policy refusal ({loop!r})",
        isinstance(loop, OutboundPolicyError),
    )
    for bad in (-1, True, 1.5):
        exc = _err(lambda b=bad: guarded_fetch(URL, LOOPBACK, max_bytes=b))
        check(
            "FTF-H027-P4C1-M",
            f"max_bytes={bad!r} is refused before any socket ({exc!r})",
            isinstance(exc, ValueError),
        )


def test_truncation_with_max_bytes() -> None:
    """Review B1: a body cut off mid-way is a transport failure on every read path,
    whatever max_bytes the caller passed -- never a complete body, never "too large"."""
    STATE.mode = "truncate"
    try:
        for limit in (None, 100, 1000):
            exc = _err(lambda m=limit: guarded_fetch(URL, LOOPBACK, max_bytes=m))
            check(
                "FTF-H027-P4C1-T",
                f"plain path, max_bytes={limit}: a cut-off body is http.client's own "
                "IncompleteRead, the same with or without a limit (FTF-0303's contract)",
                type(exc) is http.client.IncompleteRead,
            )
        with _ProcessBoundary(_boundary(registry=[_ep(PORT)])):
            for limit in (None, 100, 1000):
                exc = _err(
                    lambda m=limit: guarded_fetch_in_boundary(
                        URL, LOOPBACK, surface="registry", max_bytes=m
                    )
                )
                check(
                    "FTF-H027-P4C1-T",
                    f"boundary path, max_bytes={limit}: a cut-off body is OutboundGuardError",
                    type(exc) is OutboundGuardError,
                )
        connection = s3_resolver.PrivateS3ConnectionConfig(
            endpoint=S3Endpoint("http", "127.0.0.1", PORT),
            credentials=t6.CONNECTION.credentials,
            expected_bucket=t6.BUCKET,
            tenant_key_prefix=t6.CONNECTION.tenant_key_prefix,
        )
        uri = f"s3://{t6.BUCKET}/{t6.PREFIX}model.safetensors"
        with _ProcessBoundary(_boundary(registry=[_ep(PORT)], training=[_ep(PORT)])):
            exc = _err(
                lambda: s3_resolver.resolve_private_s3_object(
                    uri,
                    "v1",
                    connection=connection,
                    expected_size_bytes=100,
                    policy=LOOPBACK,
                )
            )
            check(
                "FTF-H027-P4C1-T",
                "through the boundary, the resolver reports a cut-off object as unreachable, "
                "never a size mismatch",
                type(exc) is s3_resolver.PrivateS3ResolutionError,
            )
            exc = _err(
                lambda: bal._fetch_object(
                    uri,
                    "v1",
                    connection=connection,
                    expected_size=100,
                    policy=LOOPBACK,
                    fetch=bal._fetch_in_boundary,
                    missing_code="artifact_file_missing",
                )
            )
        check(
            "FTF-H027-P4C1-T",
            "base artifact loading: a cut-off file is blocked/object_store_unavailable, "
            "never artifact_file_size_mismatch",
            isinstance(exc, bal.BaseArtifactLoadError)
            and exc.code == "object_store_unavailable"
            and exc.state == bal.STATE_BLOCKED,
        )
    finally:
        STATE.mode = "ok"
    before = STATE.requests
    plain = _err(lambda: guarded_fetch(URL, LOOPBACK, max_bytes=-1))
    with _ProcessBoundary(_boundary(registry=[_ep(PORT)])):
        inside = _err(
            lambda: guarded_fetch_in_boundary(URL, LOOPBACK, surface="registry", max_bytes=-1)
        )
    check(
        "FTF-H027-P4C1-T",
        "an invalid max_bytes is refused before any request, on both paths",
        type(plain) is ValueError and type(inside) is ValueError and STATE.requests == before,
    )


def test_gateway_family() -> None:
    """P4c-A: the judge call goes through the boundary on `judge`; a refusal is H006's
    OutboundPolicyError, which the grader labels DESTINATION_DENIED (never an outage)."""
    import ast
    import urllib.request

    from workers.evaluation import llm_judge_grader as judge
    from workers.training import object_store_probe as probe

    STATE.mode = "ok"
    with _ProcessBoundary(_boundary(judge=[_ep(PORT)])):
        before = STATE.requests
        routed = judge._judge_fetch(URL, LOOPBACK)
        check(
            "FTF-H027-P4C1-J",
            "a declared judge endpoint is reached through the boundary",
            routed.status == 200 and STATE.requests == before + 1,
        )
    with _ProcessBoundary(_boundary(data=[_ep(PORT)])):
        before = STATE.requests
        refused = _err(lambda: judge._judge_fetch(URL, LOOPBACK))
        check(
            "FTF-H027-P4C1-J",
            "an endpoint declared only on data is refused for the judge, before any request",
            type(refused) is OutboundPolicyError and STATE.requests == before,
        )
    check(
        "FTF-H027-P4C1-J",
        "no boundary: the judge transport is plain FTF-H006 guarded_fetch",
        judge._judge_fetch(URL, LOOPBACK).status == 200,
    )
    source = (ROOT / "workers" / "evaluation" / "llm_judge_grader.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    check(
        "FTF-H027-P4C1-J",
        "the grader's only network call is the boundary-aware judge transport",
        "_judge_fetch" in called and source.count("guarded_fetch(") == 1,
    )
    check(
        "FTF-H027-P4C1-J",
        "the grader labels an H006/boundary refusal DESTINATION_DENIED",
        "except OutboundPolicyError:\n        return make(\n"
        "            LlmJudgeState.DESTINATION_DENIED" in source,
    )

    # Control-plane advisory: enforcement is decided by runtime_private_boundary() alone.
    # A boundary the process already loaded stays in force even if the variable is gone.
    boundary = _boundary()
    pb._RUNTIME["boundary"] = boundary
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    try:
        before = STATE.requests
        opener = _err(lambda: oidc_login.identity_provider_opener(urllib.request.Request(URL)))
        probe_exc = _err(lambda: probe._open(urllib.request.Request(URL), 5))
        judge_exc = _err(lambda: judge._judge_fetch(URL, LOOPBACK))
        check(
            "FTF-H027-P4C1-G",
            "with the boundary loaded, a missing variable does not switch the transports off "
            "(opener, probe and judge all refuse an undeclared endpoint, no request)",
            isinstance(opener, pb.PrivacyBoundaryError | pb.SecurityProfileEnforcementError)
            and type(probe_exc) is probe.S3ProbeRefused
            and type(judge_exc) is OutboundPolicyError
            and STATE.requests == before,
        )
    finally:
        pb._RUNTIME.clear()
    os.environ["SOVRA_PRIVATE_BOUNDARY"] = "set-later"
    pb._RUNTIME["boundary"] = None
    try:
        check(
            "FTF-H027-P4C1-G",
            "a process that loaded no boundary keeps the plain path when the variable appears "
            "later (one cached decision for every transport)",
            judge._judge_fetch(URL, LOOPBACK).status == 200,
        )
    finally:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


_INSPECT_COMPOSITION = """
import os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path[:0] = [{root!r}, {api!r}]
import ipaddress
import packages.security.privacy_boundary as pb
from packages.security.url_policy import ConnectionPolicy
from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb
hits = []
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(1); self.send_response(200); self.send_header("Content-Length", "2")
        self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
surfaces = {{s: [] for s in pb.BOUNDARY_SURFACES}}
surfaces["judge"] = [{{"name": "ep", "scheme": "http", "host": "127.0.0.1", "port": port,
                      "network": "127.0.0.1/32"}}]
pb._RUNTIME["boundary"] = pb.parse_private_boundary({{
    "schema_version": 1, "boundary_id": "inspect-compose", "profile": "zero_egress",
    "deployment": {{"account": "a", "cluster": "none", "network": "lo", "storage": "s",
                   "region": "r", "operator_identities": ["op"]}},
    "threat_model_exclusions": ["authorized_operator_access", "model_memorization",
                                "privileged_host_compromise", "ciphertext_only_capture"],
    "surfaces": surfaces}})
os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed"
policy = ConnectionPolicy(name="t", allowed_schemes=frozenset({{"http"}}),
                          allowed_ports=frozenset({{port}}),
                          explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),))
url = f"http://127.0.0.1:{{port}}/x"
outside = pb.guarded_fetch_in_boundary(url, policy, surface="judge").status
inside = "no-exception"
with rb._NetworkGuard() as guard:
    try:
        pb.guarded_fetch_in_boundary(url, policy, surface="judge")
        inside = "returned"
    except BaseException as exc:
        inside = type(exc).__name__
print(outside, inside, len(hits), guard.attempts > 0)
"""


def test_inspect_composition() -> None:
    """The Inspect runtime_bridge keeps its own network guard: inside a bridged run even a
    call the boundary declares is refused and recorded (no request reaches the endpoint),
    outside it the same call goes through. The two compose by intersection; neither
    widens the other. Run in a subprocess: the guard's audit hook cannot be uninstalled."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _INSPECT_COMPOSITION.format(root=str(ROOT), api=str(ROOT / "apps" / "api")),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    fields = proc.stdout.strip().split()
    check(
        "FTF-H027-P4C1-N",
        "a boundary-declared call goes through outside the Inspect guard and is refused and "
        f"recorded inside it, one request only ({proc.stdout.strip()!r} {proc.stderr[-160:]!r})",
        proc.returncode == 0
        and len(fields) == 4
        and fields[0] == "200"
        and fields[1] not in ("returned", "no-exception")
        and fields[2] == "1"
        and fields[3] == "True",
    )


def test_error_body_bound() -> None:
    import urllib.error
    import urllib.request

    STATE.mode = "bigerr"
    try:
        exc = _err(
            lambda: pb.urlopen_in_boundary(
                urllib.request.Request(URL),
                boundary=_boundary(data=[_ep(PORT)]),
                surface="data",
                timeout=5,
            )
        )
    finally:
        STATE.mode = "ok"
    body = exc.read() if isinstance(exc, urllib.error.HTTPError) else None
    check(
        "FTF-H027-P4C1-M",
        "a non-2xx answer through the boundary keeps at most 64 KiB of its body",
        body is not None and 0 < len(body) <= 64 * 1024,
    )


def test_boundary_transport_edges() -> None:
    """FTF-H027-P4c-A mutation gate on the boundary transport: a 300 is an error answer
    (no redirect is followed off a declared endpoint), a refusal with an empty or
    non-string code is recorded as profile_refused, and closing a guarded stream twice
    closes the underlying stream once."""
    import urllib.error
    import urllib.request

    STATE.mode = "status300"
    try:
        exc = _err(
            lambda: pb.urlopen_in_boundary(
                urllib.request.Request(URL),
                boundary=_boundary(data=[_ep(PORT)]),
                surface="data",
                timeout=5,
            )
        )
    finally:
        STATE.mode = "ok"
    check(
        "FTF-H027-P4C1-M",
        f"a 300 through the boundary is an HTTPError, never a response ({exc!r})",
        isinstance(exc, urllib.error.HTTPError) and exc.code == 300,
    )

    class _Coded(Exception):
        def __init__(self, code: object) -> None:
            super().__init__("x")
            self.code = code

    for code in ("", 5, None):
        before = len(pb.refusal_events())
        pb._record_refusal("data", _Coded(code))
        events = pb.refusal_events()[before:]
        check(
            "FTF-H027-P4C1-E",
            f"a refusal coded {code!r} is recorded as profile_refused ({events})",
            events == (("data", "profile_refused"),),
        )

    class _Underlying:
        status = 200
        headers: dict[str, str] = {}
        _conn = None
        _response = None
        closes = 0

        def close(self) -> None:
            _Underlying.closes += 1

    stream = pb.BoundaryGuardedStream(_Underlying(), URL)  # type: ignore[arg-type]
    stream.close()
    stream.close()
    check(
        "FTF-H027-P4C1-E",
        f"closing a guarded stream twice closes the underlying stream once "
        f"({_Underlying.closes})",
        _Underlying.closes == 1,
    )


def test_resolver_refusal_coded() -> None:
    connection = s3_resolver.PrivateS3ConnectionConfig(
        endpoint=S3Endpoint("http", "127.0.0.1", PORT),
        credentials=t6.CONNECTION.credentials,
        expected_bucket=t6.BUCKET,
        tenant_key_prefix=t6.CONNECTION.tenant_key_prefix,
    )
    uri = f"s3://{t6.BUCKET}/{t6.PREFIX}model.safetensors"
    with _ProcessBoundary(_boundary(data=[_ep(PORT)])):
        exc = _err(
            lambda: s3_resolver.resolve_private_s3_object(
                uri, "v1", connection=connection, policy=LOOPBACK
            )
        )
    check(
        "FTF-H027-P4C1-R",
        "a boundary refusal is the resolver's own coded DestinationRefusedError, still an "
        "FTF-H006 OutboundPolicyError, raised without its cause",
        type(exc) is s3_resolver.DestinationRefusedError
        and isinstance(exc, OutboundPolicyError)
        and isinstance(exc, s3_resolver.PrivateS3ResolutionError)
        and getattr(exc, "code", None) == "destination_refused"
        and exc.__cause__ is None,
    )


def test_acquisition_stage() -> None:
    """Control-plane ruling: the GitHub, Hugging Face and base-model digest resolvers are
    acquisition-stage calls outside the boundary, on condition that (a) they fetch by
    reference and never send tenant data outbound, and (b) they stay behind the FTF-H006
    guard. (c), refusal under a zero-egress profile, does not hold today and is reported
    for a new ruling (PR body)."""
    import ast
    import dataclasses
    import importlib
    import inspect

    modules = (
        "app.artifacts.hugging_face_artifact_resolver",
        "app.target_connectors.github_source_snapshot_resolver",
        "app.target_connectors.github_branch_ref_resolver",
        "app.target_connectors.github_accessible_repository_listing",
        "app.target_connectors.github_app_token_read_only_secret_integration",
    )
    for name in modules:
        module = importlib.import_module(name)
        path = Path(module.__file__ or "")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "fetch"
        ]
        bodyless = all(
            not any(k.arg in ("body", "data") for k in call.keywords) and len(call.args) <= 2
            for call in calls
        )
        methods_ok = all(
            all(
                k.arg != "method"
                or (isinstance(k.value, ast.Name) and k.value.id == "_HTTP_METHOD")
                for k in call.keywords
            )
            for call in calls
        )
        check(
            "FTF-H027-P4C1-Q",
            f"(a) {name}: every request is a body-less read by reference",
            bool(calls)
            and bodyless
            and methods_ok
            and getattr(module, "_HTTP_METHOD", "GET") == "GET",
        )
        defaults = [
            p.default
            for fn in vars(module).values()
            if inspect.isfunction(fn) and fn.__module__ == module.__name__
            for p in inspect.signature(fn).parameters.values()
            if p.name == "fetch" and p.default is not inspect.Parameter.empty
        ]
        check(
            "FTF-H027-P4C1-Q",
            f"(b) {name}: the default transport is the FTF-H006 guard",
            bool(defaults) and all(d is guarded_fetch for d in defaults),
        )
    from app.artifacts import base_model_revision_digest_resolver as digest

    hf_default = {f.name: f.default for f in dataclasses.fields(digest.HuggingFaceResolutionInputs)}
    check(
        "FTF-H027-P4C1-Q",
        "(b) the base-model digest resolver's Hugging Face inputs name no transport of their own: "
        "the Hugging Face resolver's own H006 default applies, behind FTF-H027-P4c-C's "
        "profile check",
        hf_default["fetch"] is None,
    )


def test_caller_allowlist() -> None:
    STATE.mode = "ok"
    elsewhere = ConnectionPolicy(
        name="elsewhere",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({PORT}),
        explicit_private_allowlist=(ipaddress.ip_network("10.0.0.0/8"),),
    )
    with _ProcessBoundary(_boundary(registry=[_ep(PORT)])):
        before = STATE.requests
        exc = _err(lambda: guarded_fetch_in_boundary(URL, elsewhere, surface="registry"))
        check(
            "FTF-H027-P4C1-A",
            "a declared endpoint the caller's allowlist excludes is refused before any request",
            type(exc) is OutboundPolicyError and STATE.requests == before,
        )
        check(
            "FTF-H027-P4C1-A",
            "a declared endpoint inside the caller's allowlist goes through",
            guarded_fetch_in_boundary(URL, LOOPBACK, surface="registry").status == 200,
        )
    boundary = _boundary(registry=[_ep(PORT)])
    refused = _err(
        lambda: pb.open_boundary_stream(
            boundary, "registry", URL, caller_policy=elsewhere, **pb.boundary_profiles(boundary)
        )
    )
    check(
        "FTF-H027-P4C1-A",
        "open_boundary_stream applies a caller policy as a coded boundary refusal",
        type(refused) is pb.ResolvedOutsideBoundaryError,
    )
    bad = _err(
        lambda: pb.open_boundary_stream(
            boundary,
            "registry",
            URL,
            caller_policy={"x": 1},  # type: ignore[arg-type]
            **pb.boundary_profiles(boundary),
        )
    )
    check(
        "FTF-H027-P4C1-A",
        "a caller_policy that is not a ConnectionPolicy is refused",
        type(bad) is pb.InvalidBoundaryRequestError,
    )
    with pb.open_boundary_stream(
        boundary, "registry", URL, **pb.boundary_profiles(boundary)
    ) as stream:
        check(
            "FTF-H027-P4C1-A",
            "no caller policy keeps the boundary's own check",
            stream.read() == BODY,
        )


def test_resolver_size() -> None:
    seen: list[dict[str, Any]] = []

    def fetch(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
        seen.append(kwargs)
        if kwargs.get("max_bytes") is not None and kwargs["max_bytes"] < 10:
            raise ResponseTooLargeError("too large")
        return GuardedResponse(status=200, headers={"ETag": '"e"'}, body=b"x" * 10, final_url=url)

    connection = t6.CONNECTION
    uri = f"s3://{t6.BUCKET}/{t6.PREFIX}model.safetensors"
    s3_resolver.resolve_private_s3_object(
        uri, "v1", connection=connection, expected_size_bytes=10, fetch=fetch
    )
    check(
        "FTF-H027-P4C1-R",
        "a known size is passed down as max_bytes",
        seen[-1].get("max_bytes") == 10,
    )
    s3_resolver.resolve_private_s3_object(uri, "v1", connection=connection, fetch=fetch)
    check(
        "FTF-H027-P4C1-R",
        "no known size passes no max_bytes (an injected fetch keeps its old signature)",
        "max_bytes" not in seen[-1],
    )
    exc = _err(
        lambda: s3_resolver.resolve_private_s3_object(
            uri, "v1", connection=connection, expected_size_bytes=4, fetch=fetch
        )
    )
    check(
        "FTF-H027-P4C1-R",
        "an oversized body is the size mismatch (PartialUploadError), not an unreachable store",
        type(exc) is s3_resolver.PartialUploadError and exc.__cause__ is None,
    )


def test_resolver_contract() -> None:
    """The resolver's whole contract on the routed path (FTF-H027-P4c changed this function,
    so every branch is re-pinned here): refusals before any request, each transport and
    response outcome typed, and the verified result's fields."""
    calls: list[str] = []

    def answering(
        status: int, body: bytes = b"abc", etag: str = '"0123456789abcdef0123456789abcdef"'
    ):  # noqa: ANN202, E501
        def fetch(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
            calls.append(url)
            return GuardedResponse(status=status, headers={"ETag": etag}, body=body, final_url=url)

        return fetch

    def raising(exc: BaseException):  # noqa: ANN202
        def fetch(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
            calls.append(url)
            raise exc

        return fetch

    connection = t6.CONNECTION
    good = f"s3://{t6.BUCKET}/{t6.PREFIX}model.safetensors"
    resolve = s3_resolver.resolve_private_s3_object
    for label, uri, version, expected in (
        ("another bucket", f"s3://other/{t6.PREFIX}m", "v1", s3_resolver.BucketMismatchError),
        ("another tenant's key", f"s3://{t6.BUCKET}/org-x/models/m", "v1",
         s3_resolver.CrossTenantPrefixError),
        ("a blank version", good, "  ", s3_resolver.ObjectVersionUnavailableError),
        ("an empty version", good, "", s3_resolver.ObjectVersionUnavailableError),
    ):  # fmt: skip
        calls.clear()
        exc = _err(
            lambda u=uri, v=version: resolve(u, v, connection=connection, fetch=answering(200))
        )
        check(
            "FTF-H027-P4C1-R",
            f"{label} is refused before any request ({exc!r})",
            type(exc) is expected and calls == [],
        )
    outcomes: tuple[tuple[str, Any, type[Exception]], ...] = (
        ("a 404", answering(404), s3_resolver.ObjectVersionUnavailableError),
        ("a 500", answering(500), s3_resolver.PrivateS3ResolutionError),
        ("a 206", answering(206), s3_resolver.PrivateS3ResolutionError),
        ("an unreachable store", raising(OutboundGuardError("down")),
         s3_resolver.PrivateS3ResolutionError),
        ("a refused destination", raising(OutboundPolicyError("no")),
         s3_resolver.DestinationRefusedError),
    )  # fmt: skip
    for label, fetch, outcome in outcomes:
        exc = _err(lambda f=fetch: resolve(good, "v1", connection=connection, fetch=f))
        check("FTF-H027-P4C1-R", f"{label} is {outcome.__name__} ({exc!r})", type(exc) is outcome)
    exc = _err(
        lambda: resolve(
            good, "v1", connection=connection, expected_size_bytes=4, fetch=answering(200)
        )
    )
    check(
        "FTF-H027-P4C1-R",
        f"a short body against a known size is PartialUploadError ({exc!r})",
        type(exc) is s3_resolver.PartialUploadError,
    )
    calls.clear()
    result = resolve(good, "v7", connection=connection, expected_size_bytes=3, fetch=answering(200))
    check(
        "FTF-H027-P4C1-R",
        f"a verified object reports its own fields, the digest from the body ({result})",
        len(calls) == 1
        and f"/{t6.BUCKET}/{t6.PREFIX}model.safetensors" in calls[0]
        and "versionId=v7" in calls[0]
        and result.bucket == t6.BUCKET
        and result.key == f"{t6.PREFIX}model.safetensors"
        and result.version_id == "v7"
        and result.size_bytes == 3
        and result.sha256_hex == hashlib.sha256(b"abc").hexdigest()
        and result.etag_raw == "0123456789abcdef0123456789abcdef"
        and result.etag_looks_like_content_hash is True,
    )
    multipart = resolve(good, "v7", connection=connection, fetch=answering(200, etag='"abc-2"'))
    bare = resolve(good, "v7", connection=connection, fetch=answering(200, etag=""))
    check(
        "FTF-H027-P4C1-R",
        "a multipart or missing ETag is never taken as a content hash",
        multipart.etag_looks_like_content_hash is False
        and bare.etag_raw == ""
        and bare.etag_looks_like_content_hash is False,
    )


def test_registry_digest_routing() -> None:
    import dataclasses

    from app.artifacts import base_model_revision_digest_resolver as digest

    fields = {f.name: f.default for f in dataclasses.fields(digest.PrivateS3ResolutionInputs)}
    check(
        "FTF-H027-P4C1-R",
        "the approved digest of a private_s3 artifact is computed through the boundary "
        "(registry surface) by default",
        fields["fetch"] is s3_resolver._fetch_in_boundary,
    )


def test_loader_refusals() -> None:
    def refuse_when(predicate: Any) -> Any:
        def fail(url: str) -> GuardedResponse | None:
            if predicate(url):
                raise OutboundPolicyError("refused")
            return None

        return fail

    for label, predicate in (
        ("the manifest", lambda url: bal.MANIFEST_NAME in url),
        ("the version listing", lambda url: "versions" in url),
        ("a model file", lambda url: "model.safetensors" in url),
    ):
        case = t6.build_case()
        case.store.fail = refuse_when(predicate)
        outcome = t6.run(case)
        error = outcome.error
        check(
            "FTF-H027-P4C1-L",
            f"a refusal fetching {label} is the coded artifact_location_denied (failed)",
            error is not None
            and error.code == "artifact_location_denied"
            and error.state == bal.STATE_FAILED
            and error.__cause__ is None
            and not outcome.job_dir_exists_after,
        )
    case = t6.build_case()
    check("FTF-H027-P4C1-L", "the same case with no refusal loads", t6.run(case).error is None)


def test_content_length() -> None:
    client = S3Client(
        S3Endpoint("http", "127.0.0.1", PORT),
        S3Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"),
        timeout_seconds=5,
        boundary=None,
    )
    STATE.mode = "badlen"
    try:
        exc = _err(lambda: client.stream_object("bucket", "object"))
    finally:
        STATE.mode = "ok"
    check(
        "FTF-H027-P4C1-C",
        "a malformed Content-Length is an S3Error, never a bare ValueError",
        type(exc) is S3Error and getattr(exc, "code", None) == "BadContentLength",
    )
    check(
        "FTF-H027-P4C1-C",
        "a well-formed length still streams the object",
        b"".join(client.stream_object("bucket", "object")) == BODY,
    )


TARGETS = {
    "oidc": ROOT / "apps" / "api" / "app" / "auth" / "oidc_login.py",
    "main": ROOT / "apps" / "api" / "app" / "main.py",
    "guard": ROOT / "packages" / "security" / "outbound_guard.py",
    "boundary": ROOT / "packages" / "security" / "privacy_boundary.py",
    "resolver": ROOT / "apps" / "api" / "app" / "artifacts" / "private_s3_artifact_resolver.py",
    "bal": ROOT / "workers" / "training" / "base_artifact_loading.py",
    "client": ROOT / "apps" / "api" / "app" / "services" / "storage_semantics_client.py",
    "digest": ROOT
    / "apps"
    / "api"
    / "app"
    / "artifacts"
    / "base_model_revision_digest_resolver.py",
    "judge": ROOT / "workers" / "evaluation" / "llm_judge_grader.py",
    "probe": ROOT / "workers" / "training" / "object_store_probe.py",
}

FAULTS: list[tuple[str, str, str, str]] = [
    (
        "judge",
        "the judge call bypasses the boundary",
        r"        response = _judge_fetch\(",
        "        response = guarded_fetch(",
    ),
    ("judge", "the judge call on the data surface", r'surface="judge"', 'surface="data"'),
    (
        "judge",
        "the judge transport decides by the variable alone",
        r"    if _BOUNDARY_MODULE not in sys\.modules and _BOUNDARY_ENV_VAR not in os\.environ:\n"
        r"        return guarded_fetch",
        "    if _BOUNDARY_ENV_VAR not in os.environ:\n        return guarded_fetch",
    ),
    (
        "oidc",
        "the identity opener decides by the variable alone",
        r"    if _BOUNDARY_MODULE not in sys\.modules and "
        r'"SOVRA_PRIVATE_BOUNDARY" not in os\.environ:',
        '    if "SOVRA_PRIVATE_BOUNDARY" not in os.environ:',
    ),
    (
        "probe",
        "the probe decides by the variable alone",
        r"    if _BOUNDARY_MODULE not in sys\.modules and _BOUNDARY_ENV_VAR not in os\.environ:",
        "    if _BOUNDARY_ENV_VAR not in os.environ:",
    ),
    (
        "boundary",
        "an error body read unbounded",
        r"            body = stream\.read\(_MAX_ERROR_BODY_BYTES\)",
        "            body = stream.read()",
    ),
    (
        "resolver",
        "a boundary refusal escapes uncoded from the resolver",
        r"    except OutboundPolicyError:\n        raise DestinationRefusedError\(",
        "    except KeyError:\n        raise DestinationRefusedError(",
    ),
    (
        "oidc",
        "an undeclared provider is accepted",
        r"        if classify_destination\(boundary, \"identity\", url\)\.endpoint is None:\n",
        "        if False:\n",
    ),
    (
        "oidc",
        "only the token endpoint is checked",
        r"    for url in \(settings\.token_endpoint, settings\.jwks_uri\):",
        "    for url in (settings.token_endpoint,):",
    ),
    (
        "oidc",
        "the identity provider checked on the data surface",
        r'classify_destination\(boundary, "identity", url\)',
        'classify_destination(boundary, "data", url)',
    ),
    (
        "main",
        "create_app skips the identity check",
        r"    require_identity_provider_in_boundary\(settings, boundary\)\n",
        "",
    ),
    (
        "guard",
        "the plain path ignores max_bytes",
        r"        raw_body = read_capped\(response\.read, max_bytes, lambda: response\.length\)",
        "        raw_body = response.read()",
    ),
    (
        "guard",
        "an oversized body accepted",
        r"    if len\(data\) > max_bytes:\n",
        "    if False:\n",
    ),
    (
        "guard",
        "an invalid max_bytes accepted",
        r"    if max_bytes is not None and \(type\(max_bytes\) is not int or max_bytes < 0\):\n",
        "    if False:\n",
    ),
    (
        "guard",
        "a cut-off capped body passes as complete (plain path)",
        r"    if remaining:\n",
        "    if False:\n",
    ),
    (
        "guard",
        "the plain path never asks how many bytes are owed",
        r"read_capped\(response\.read, max_bytes, lambda: response\.length\)",
        "read_capped(response.read, max_bytes)",
    ),
    (
        "guard",
        "max_bytes checked only after the request",
        r"    check_max_bytes\(max_bytes\)\n    conn, path, hostname",
        "    conn, path, hostname",
    ),
    (
        "boundary",
        "a cut-off sized read passes as complete (boundary path)",
        r" or \(amt is not None and len\(data\) < amt\)",
        "",
    ),
    (
        "boundary",
        "the boundary path checks max_bytes only after the request",
        r"    check_max_bytes\(max_bytes\)\n    boundary = runtime_private_boundary\(\)",
        "    boundary = runtime_private_boundary()",
    ),
    (
        "boundary",
        "the boundary path ignores max_bytes",
        r"            data = read_capped\(stream\.read, max_bytes\)",
        "            data = stream.read()",
    ),
    ("boundary", "the caller's policy not applied", r"            caller_policy=policy,\n", ""),
    (
        "boundary",
        "the caller's allowlist never checked",
        r"        if caller_policy is not None:\n            # FTF-H027-P4c",
        "        if False:\n            # FTF-H027-P4c",
    ),
    (
        "boundary",
        "a non-policy caller_policy accepted",
        r"    if caller_policy is not None and type\(caller_policy\) is not ConnectionPolicy:\n",
        "    if False:\n",
    ),
    (
        "resolver",
        "the known size not passed",
        r"    size_limit = \{\} if expected_size_bytes is None else "
        r'\{"max_bytes": expected_size_bytes\}',
        "    size_limit: dict = {}",
    ),
    (
        "resolver",
        "an oversized body reported as unreachable",
        r"    except ResponseTooLargeError:\n        raise PartialUploadError\(",
        "    except ValueError:\n        raise PartialUploadError(",
    ),
    (
        "bal",
        "a manifest refusal escapes raw",
        r"    except OutboundPolicyError:\n        # FTF-H027-P4c",
        "    except KeyError:\n        # FTF-H027-P4c",
    ),
    (
        "bal",
        "a file refusal escapes raw",
        r'"size_differs_from_manifest"\) from None\n    except OutboundPolicyError:',
        '"size_differs_from_manifest") from None\n    except KeyError:',
    ),
    (
        "bal",
        "a listing refusal reported as an outage",
        r"        except OutboundPolicyError:\n"
        r'            raise _fail\("artifact_location_denied", "outside_the_connection_policy"\)'
        r" from None\n        except OutboundGuardError:",
        "        except OutboundGuardError:",
    ),
    (
        "digest",
        "the private_s3 digest computed outside the boundary",
        r"    fetch: FetchFn = _fetch_in_boundary\n",
        "    fetch: FetchFn = guarded_fetch\n",
    ),
    (
        "client",
        "a malformed length accepted",
        r"    if not \(value\.isascii\(\) and value\.isdigit\(\)\):\n",
        "    if False:\n",
    ),
]


def run_faults() -> None:
    originals = {name: path.read_text(encoding="utf-8") for name, path in TARGETS.items()}
    try:
        for target, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(
                pattern, replacement.replace("\\", "\\\\"), originals[target], count=1
            )
            check("FTF-H027-P4C1-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            TARGETS[target].write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4C1_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                TARGETS[target].write_text(originals[target], encoding="utf-8")
            check(
                "FTF-H027-P4C1-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for name, text in originals.items():
            TARGETS[name].write_text(text, encoding="utf-8")
    for name, text in originals.items():
        check(
            "FTF-H027-P4C1-FAULT",
            f"restored byte-identical: {TARGETS[name].name}",
            TARGETS[name].read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    pb._RUNTIME.clear()
    test_identity_startup()
    test_identity_opener_gate()
    test_boundary_transport_edges()
    test_worker_gates()
    test_max_bytes()
    test_redirects_with_max_bytes()
    test_truncation_with_max_bytes()
    test_caller_allowlist()
    test_gateway_family()
    test_error_body_bound()
    test_resolver_refusal_coded()
    test_acquisition_stage()
    test_inspect_composition()
    test_resolver_size()
    test_resolver_contract()
    test_registry_digest_routing()
    test_loader_refusals()
    test_content_length()
    if (
        os.environ.get("FTFH027P4C1_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-1: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-1: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
