#!/usr/bin/env python3
"""FTF-0101 -- OIDC login.

Proves `apps/api/app/auth/oidc_login.py`'s real authorization-code + PKCE
flow, ID-token validation, secure session cookie, server-side refresh and
CSRF enforcement -- this is the first task in this repository with a live
FastAPI app (`apps/api/app/main.py`), so every negative case here runs
against the real, running app over a real local socket (uvicorn in a
background thread), not an in-process function call or a mocked request
object.

Two real local HTTP servers are used together for the full-flow test:
  1. a real uvicorn server hosting the actual `app.main` router
     (`build_oidc_login_router`) -- the system under test;
  2. a bespoke stdlib `ThreadingHTTPServer` standing in for the OIDC
     provider's `/jwks` and `/token` endpoints.

Server (2) is test infrastructure for isolated fault/unit tests only
(Section 84.4 permits test doubles for exactly this), proving this
module's *own* validation/session/CSRF logic against a real request over
a real socket. It does NOT satisfy this task's own acceptance clause 1
("Real OIDC provider login/refresh/logout") -- Section 65.3 requires
exercising "a real local OIDC provider". That clause is proven separately,
against a real, owner-approved local `idpyoidc` OpenID Provider (resolved
2026-09-19, see QUEUE.md "Blocked" history), in
`tests/integration/test_oidc_login_real_provider.py` -- this file's own
fake stand-in was never meant to, and still does not, stand in for that.

"Revoked membership... denied" (this task's own negative_acceptance) is
proven here via an injected fake `membership_lookup` -- no `Membership`
table exists anywhere in this repository yet (FTF-0102 delivered only
Organization/Workspace; Membership is FTF-0103/FTF-0105's concern per
spec/tasks.json) -- see `default_membership_lookup`'s own docstring and
`test_default_membership_lookup_is_unknown`/
`test_unwired_membership_lookup_denies_login_by_default` below for the
disclosed, fail-closed proof of that gap.

Run directly: python3 tests/tasks/test_ftf_0101.py
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import pathlib
import socket
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import uvicorn
from authlib.jose import JsonWebKey
from authlib.jose import jwt as jose_jwt
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.auth.oidc_login import (  # noqa: E402
    MembershipStatus,
    MembershipStatusLookup,
    TokenValidationError,
    build_oidc_login_router,
    default_membership_lookup,
    generate_pkce_pair,
    read_session_cookie,
    validate_id_token,
)
from app.auth.oidc_settings import OidcConfigurationError, OidcSettings  # noqa: E402

FAILURES: list[str] = []


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# --- Real RSA keypair + real signed JWTs (authlib.jose, no hand-rolled crypto) ---

KID = "test-key-1"
_RSA_KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True)
PRIVATE_JWK = _RSA_KEY.as_dict(is_private=True)
PRIVATE_JWK["kid"] = KID
PUBLIC_JWK = _RSA_KEY.as_dict(is_private=False)
PUBLIC_JWK["kid"] = KID
JWKS = {"keys": [PUBLIC_JWK]}

_OTHER_RSA_KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True)
OTHER_PRIVATE_JWK = _OTHER_RSA_KEY.as_dict(is_private=True)
OTHER_PRIVATE_JWK["kid"] = KID  # attacker claims our real kid, signs with a different key


def make_id_token(
    *,
    iss: str,
    aud: str,
    sub: str = "user-123",
    nonce: str = "nonce-abc",
    exp_delta: int = 300,
    alg: str = "RS256",
    kid: str | None = KID,
    email: str | None = "a@b.example",
    key: dict | None = None,
    omit_sub: bool = False,
) -> str:
    # authlib.jose derives the JWS header's real `kid` from the *signing
    # key's own* `kid` field, not from an explicit header dict value -- so
    # the desired kid is set on a private copy of the key, not the header.
    header: dict = {"alg": alg}
    signing_key = dict(key or PRIVATE_JWK)
    if kid is not None:
        signing_key["kid"] = kid
    else:
        signing_key.pop("kid", None)
    now = int(time.time())
    payload: dict = {
        "iss": iss,
        "aud": aud,
        "exp": now + exp_delta,
        "iat": now,
        "nonce": nonce,
    }
    if not omit_sub:
        payload["sub"] = sub
    if email is not None:
        payload["email"] = email
    return jose_jwt.encode(header, payload, signing_key).decode("ascii")


def make_alg_none_token(
    *, iss: str, aud: str, sub: str = "user-123", nonce: str = "nonce-abc"
) -> str:
    def b64url(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    now = int(time.time())
    header = b64url(json.dumps({"alg": "none"}).encode())
    payload = b64url(
        json.dumps(
            {"iss": iss, "aud": aud, "sub": sub, "exp": now + 300, "iat": now, "nonce": nonce}
        ).encode()
    )
    return f"{header}.{payload}."


# --- Module-level validate_id_token evidence (no server needed) ---

ISSUER = "https://issuer.example"
CLIENT_ID = "test-client"
NONCE = "nonce-abc"


def test_valid_id_token_accepted() -> None:
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE)
    claims = validate_id_token(
        token, jwks=JWKS, expected_issuer=ISSUER, expected_audience=CLIENT_ID, expected_nonce=NONCE
    )
    check("FTF-0101", "a genuinely valid id_token is accepted", claims.subject == "user-123")
    check("FTF-0101", "accepted claims carry the real issuer", claims.issuer == ISSUER)


def test_forged_issuer_rejected() -> None:
    token = make_id_token(iss="https://evil.example", aud=CLIENT_ID, nonce=NONCE)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "a forged issuer is denied", False)
    except TokenValidationError as exc:
        check("FTF-0101", "a forged issuer is denied", exc.reason == "invalid_token")


def test_forged_audience_rejected() -> None:
    token = make_id_token(iss=ISSUER, aud="some-other-client", nonce=NONCE)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "a forged audience is denied", False)
    except TokenValidationError as exc:
        check("FTF-0101", "a forged audience is denied", exc.reason == "invalid_token")


def test_expired_token_rejected() -> None:
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE, exp_delta=-30)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "an expired token is denied", False)
    except TokenValidationError as exc:
        check("FTF-0101", "an expired token is denied", exc.reason == "invalid_token")


def test_nonce_mismatch_rejected() -> None:
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce="the-real-nonce")
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce="a-different-nonce",
        )
        check("FTF-0101", "a nonce mismatch is denied", False)
    except TokenValidationError as exc:
        check("FTF-0101", "a nonce mismatch is denied", exc.reason == "nonce_mismatch")


def test_alg_none_rejected() -> None:
    token = make_alg_none_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "an unsigned alg=none token is denied before any signature check", False)
    except TokenValidationError as exc:
        check(
            "FTF-0101",
            "an unsigned alg=none token is denied before any signature check",
            exc.reason == "unsupported_algorithm",
        )


def test_forged_signature_with_correct_kid_rejected() -> None:
    """Proves the signature is actually cryptographically verified against
    the real JWKS public key -- not merely that a matching `kid` exists."""
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE, key=OTHER_PRIVATE_JWK)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "a token signed by the wrong key (same kid) is denied", False)
    except TokenValidationError as exc:
        check(
            "FTF-0101",
            "a token signed by the wrong key (same kid) is denied",
            exc.reason == "invalid_token",
        )


def test_missing_subject_rejected() -> None:
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE, omit_sub=True)
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "an id_token with no subject is denied", False)
    except TokenValidationError:
        check("FTF-0101", "an id_token with no subject is denied", True)


def test_unknown_kid_rejected() -> None:
    token = make_id_token(iss=ISSUER, aud=CLIENT_ID, nonce=NONCE, kid="not-in-jwks")
    try:
        validate_id_token(
            token,
            jwks=JWKS,
            expected_issuer=ISSUER,
            expected_audience=CLIENT_ID,
            expected_nonce=NONCE,
        )
        check("FTF-0101", "an id_token referencing an unknown kid is denied", False)
    except TokenValidationError as exc:
        check(
            "FTF-0101",
            "an id_token referencing an unknown kid is denied",
            exc.reason == "unknown_signing_key",
        )


def test_pkce_challenge_matches_verifier() -> None:
    import hashlib

    verifier, challenge = generate_pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(
        b"="
    )
    check(
        "FTF-0101",
        "the PKCE code_challenge is a real S256 hash of the code_verifier",
        challenge == expected.decode("ascii"),
    )
    check(
        "FTF-0101",
        "a fresh PKCE pair is not reused across calls",
        generate_pkce_pair()[0] != verifier,
    )


def test_default_membership_lookup_is_unknown() -> None:
    check(
        "FTF-0101",
        "the default membership lookup fails closed (UNKNOWN, not ACTIVE) absent real persistence",
        default_membership_lookup(ISSUER, "user-123") is MembershipStatus.UNKNOWN,
    )


def test_oidc_settings_rejects_inline_secret() -> None:
    env = _base_settings_env(free_port(), free_port())
    env["SOVRA_OIDC_CLIENT_SECRET_REF"] = "hunter2-not-a-reference"
    try:
        OidcSettings.from_env(env, production=False)
        check("FTF-0101", "an inline (non-reference) OIDC client secret is rejected", False)
    except OidcConfigurationError:
        check("FTF-0101", "an inline (non-reference) OIDC client secret is rejected", True)


def test_oidc_settings_rejects_open_redirect_path() -> None:
    env = _base_settings_env(free_port(), free_port())
    env["SOVRA_OIDC_POST_LOGIN_REDIRECT_PATH"] = "//evil.example/steal"
    try:
        OidcSettings.from_env(env, production=False)
        check("FTF-0101", "an open-redirect-shaped post-login path is rejected", False)
    except OidcConfigurationError:
        check("FTF-0101", "an open-redirect-shaped post-login path is rejected", True)


def test_oidc_settings_requires_https_in_production() -> None:
    env = _base_settings_env(free_port(), free_port())
    try:
        OidcSettings.from_env(env, production=True)
        check("FTF-0101", "a plain-http issuer is rejected in production", False)
    except OidcConfigurationError:
        check("FTF-0101", "a plain-http issuer is rejected in production", True)


# --- Real local fake OIDC provider (test infrastructure only -- see module docstring) ---


@dataclass
class _ProviderState:
    token_responses: dict[str, dict]
    refresh_responses: dict[str, dict]


class _FakeProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _write_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/jwks":
            self._write_json(200, JWKS)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/token":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        form = urllib.parse.parse_qs(raw.decode("ascii"))
        state: _ProviderState = self.server.state  # type: ignore[attr-defined]
        grant_type = (form.get("grant_type") or [""])[0]
        if grant_type == "refresh_token":
            refresh_token = (form.get("refresh_token") or [""])[0]
            response = state.refresh_responses.get(refresh_token)
        else:
            code = (form.get("code") or [""])[0]
            response = state.token_responses.get(code)
        if response is None:
            self._write_json(400, {"error": "invalid_grant"})
            return
        self._write_json(200, response)


class _FakeProviderServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: _ProviderState) -> None:
        super().__init__(address, _FakeProviderHandler)
        self.state = state


@contextlib.contextmanager
def _run_fake_provider() -> Iterator[tuple[str, _ProviderState]]:
    port = free_port()
    state = _ProviderState(token_responses={}, refresh_responses={})
    server = _FakeProviderServer(("127.0.0.1", port), state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _base_settings_env(provider_port: int, api_port: int) -> dict[str, str]:
    return {
        "SOVRA_OIDC_ISSUER": f"http://127.0.0.1:{provider_port}",
        "SOVRA_OIDC_CLIENT_ID": CLIENT_ID,
        "SOVRA_OIDC_CLIENT_SECRET_REF": "secret://oidc/client-secret",
        "SOVRA_OIDC_REDIRECT_URI": f"http://127.0.0.1:{api_port}/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": f"http://127.0.0.1:{provider_port}/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": f"http://127.0.0.1:{provider_port}/token",
        "SOVRA_OIDC_JWKS_URI": f"http://127.0.0.1:{provider_port}/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "secret://session/signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "http://localhost:3000",
    }


SIGNING_KEY = b"test-only-signing-key-not-a-real-secret"
CLIENT_SECRET = "test-only-client-secret"


@contextlib.contextmanager
def _run_api_app(
    settings: OidcSettings, *, membership_lookup: MembershipStatusLookup | None = None
) -> Iterator[str]:
    app = FastAPI()
    if membership_lookup is not None:
        router = build_oidc_login_router(
            settings,
            client_secret=CLIENT_SECRET,
            signing_key=SIGNING_KEY,
            membership_lookup=membership_lookup,
        )
    else:
        router = build_oidc_login_router(
            settings, client_secret=CLIENT_SECRET, signing_key=SIGNING_KEY
        )
    app.include_router(router)

    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@dataclass
class _HttpResult:
    status: int
    headers: http.client.HTTPMessage
    body: bytes

    def location(self) -> str:
        return self.headers.get("Location", "")

    def set_cookies(self) -> list[str]:
        return self.headers.get_all("Set-Cookie") or []

    def json(self) -> dict:
        return json.loads(self.body)


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> _HttpResult:
    """A real request over a real socket via `http.client` -- deliberately
    not `urllib.request` (which auto-follows 302s, defeating the point of
    inspecting this module's own redirect/cookie behavior)."""
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        raw_body = response.read()
        return _HttpResult(status=response.status, headers=response.headers, body=raw_body)
    finally:
        conn.close()


def _cookie_header(*set_cookie_values: str) -> str:
    pairs = [value.split(";", 1)[0] for value in set_cookie_values]
    return "; ".join(pairs)


def test_full_login_flow_succeeds_against_a_real_local_http_server() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        env = _base_settings_env(provider_port, api_port)
        settings = OidcSettings.from_env(env, production=False)

        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            # 1. GET /auth/login: expect a 302 to the authorization endpoint + a txn cookie.
            login_resp = _request(api_base, "GET", "/auth/login")
            check(
                "FTF-0101",
                "login() redirects to the authorization endpoint",
                login_resp.status == 302,
            )
            query = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.location()).query)
            check(
                "FTF-0101",
                "the authorization redirect carries PKCE S256 + state + nonce",
                {"code_challenge_method"} <= query.keys()
                and query["code_challenge_method"] == ["S256"],
            )
            txn_cookies = login_resp.set_cookies()
            check("FTF-0101", "login() sets a signed transaction cookie", len(txn_cookies) == 1)
            check(
                "FTF-0101",
                "the transaction cookie is HttpOnly and Secure",
                "HttpOnly" in txn_cookies[0] and "Secure" in txn_cookies[0],
            )
            state_value = query["state"][0]
            nonce_value = query["nonce"][0]

            # 2. Provider "issues" a code; register what /token should return for it.
            code = "authz-code-1"
            id_token = make_id_token(
                iss=settings.issuer, aud=settings.client_id, nonce=nonce_value, sub="user-42"
            )
            state.token_responses[code] = {
                "id_token": id_token,
                "access_token": "opaque-access-token",
                "token_type": "Bearer",
            }

            # 3. GET /auth/callback with the real txn cookie + matching state.
            callback_resp = _request(
                api_base,
                "GET",
                f"/auth/callback?code={code}&state={state_value}",
                headers={"Cookie": _cookie_header(*txn_cookies)},
            )
            check(
                "FTF-0101",
                "a genuinely valid callback redirects to the post-login path on the web origin "
                "(FTF-LOOP-2-T-F3: the API serves /auth/* and has no '/')",
                callback_resp.status == 302
                and callback_resp.location() == "http://localhost:3000/",
            )
            callback_cookies = callback_resp.set_cookies()
            session_cookie = next(
                (c for c in callback_cookies if c.startswith("sovra_session=")), None
            )
            check(
                "FTF-0101", "a real session cookie is issued on success", session_cookie is not None
            )
            check(
                "FTF-0101",
                "the session cookie is HttpOnly, Secure and SameSite",
                session_cookie is not None
                and "HttpOnly" in session_cookie
                and "Secure" in session_cookie
                and "samesite=lax" in session_cookie.lower(),
            )
            check(
                "FTF-0101",
                "no refresh token is ever set as a browser-visible cookie",
                all("refresh" not in c.lower() for c in callback_cookies),
            )
            assert session_cookie is not None

            # 4. GET /auth/session with the real session cookie proves the identity round-trips.
            session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": _cookie_header(session_cookie)}
            )
            check(
                "FTF-0101",
                "the established session reflects the real validated subject",
                session_resp.status == 200 and session_resp.json()["sub"] == "user-42",
            )


def test_callback_without_txn_cookie_is_denied() -> None:
    with _run_fake_provider() as (provider_base, _state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(settings) as api_base:
            resp = _request(api_base, "GET", "/auth/callback?code=x&state=y")
            check(
                "FTF-0101",
                "a callback with no login transaction cookie is denied (replay/direct-hit)",
                resp.status == 400
                and resp.json()["error"] == "invalid_or_expired_login_transaction",
            )


def test_callback_state_mismatch_is_denied() -> None:
    with _run_fake_provider() as (provider_base, _state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(settings) as api_base:
            login_resp = _request(api_base, "GET", "/auth/login")
            txn_cookies = login_resp.set_cookies()

            resp = _request(
                api_base,
                "GET",
                "/auth/callback?code=x&state=an-attacker-supplied-state",
                headers={"Cookie": _cookie_header(*txn_cookies)},
            )
            check(
                "FTF-0101",
                "a callback whose state does not match the login transaction is denied (CSRF)",
                resp.status == 400 and resp.json()["error"] == "state_mismatch",
            )


def test_callback_membership_revoked_is_denied() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )

        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.REVOKED
        ) as api_base:
            login_resp = _request(api_base, "GET", "/auth/login")
            txn_cookies = login_resp.set_cookies()
            query = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.location()).query)
            state_value, nonce_value = query["state"][0], query["nonce"][0]

            code = "authz-code-revoked"
            state.token_responses[code] = {
                "id_token": make_id_token(
                    iss=settings.issuer, aud=settings.client_id, nonce=nonce_value
                )
            }
            resp = _request(
                api_base,
                "GET",
                f"/auth/callback?code={code}&state={state_value}",
                headers={"Cookie": _cookie_header(*txn_cookies)},
            )
            check(
                "FTF-0101",
                "a revoked membership denies login even with an otherwise-valid token",
                resp.status == 403 and resp.json()["error"] == "membership_not_active",
            )


def test_unwired_membership_lookup_denies_login_by_default() -> None:
    """No membership_lookup override -> the real, shipped default is used,
    proving the fail-closed default actually denies real logins today."""
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )

        with _run_api_app(settings) as api_base:  # no membership_lookup override
            login_resp = _request(api_base, "GET", "/auth/login")
            txn_cookies = login_resp.set_cookies()
            query = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.location()).query)
            state_value, nonce_value = query["state"][0], query["nonce"][0]

            code = "authz-code-default"
            state.token_responses[code] = {
                "id_token": make_id_token(
                    iss=settings.issuer, aud=settings.client_id, nonce=nonce_value
                )
            }
            resp = _request(
                api_base,
                "GET",
                f"/auth/callback?code={code}&state={state_value}",
                headers={"Cookie": _cookie_header(*txn_cookies)},
            )
            check(
                "FTF-0101",
                "the real, unmodified default denies login absent a wired Membership lookup",
                resp.status == 403 and resp.json()["error"] == "membership_not_active",
            )


def _establish_session(api_base: str, settings: OidcSettings, state: _ProviderState) -> str:
    login_resp = _request(api_base, "GET", "/auth/login")
    txn_cookies = login_resp.set_cookies()
    query = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.location()).query)
    state_value, nonce_value = query["state"][0], query["nonce"][0]
    code = "authz-code-session"
    state.token_responses[code] = {
        "id_token": make_id_token(iss=settings.issuer, aud=settings.client_id, nonce=nonce_value)
    }
    resp = _request(
        api_base,
        "GET",
        f"/auth/callback?code={code}&state={state_value}",
        headers={"Cookie": _cookie_header(*txn_cookies)},
    )
    session_cookie = next((c for c in resp.set_cookies() if c.startswith("sovra_session=")), None)
    assert session_cookie is not None
    return _cookie_header(session_cookie)


def _establish_session_with_refresh_token(
    api_base: str,
    settings: OidcSettings,
    state: _ProviderState,
    *,
    subject: str = "user-refreshable",
    refresh_token: str = "real-refresh-token-1",
) -> tuple[str, str]:
    """Same real login flow as `_establish_session`, but the provider also
    returns a `refresh_token` in the token response -- proving what
    `callback()` does with one when a real provider actually issues it.
    Returns (session-cookie-header, csrf-token) -- the csrf token read the
    same way a real double-submit frontend would have to (see
    `test_logout_with_valid_csrf_succeeds`'s own note on that disclosed
    gap)."""
    login_resp = _request(api_base, "GET", "/auth/login")
    txn_cookies = login_resp.set_cookies()
    query = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.location()).query)
    state_value, nonce_value = query["state"][0], query["nonce"][0]
    code = f"authz-code-refreshable-{subject}"
    state.token_responses[code] = {
        "id_token": make_id_token(
            iss=settings.issuer, aud=settings.client_id, nonce=nonce_value, sub=subject
        ),
        "refresh_token": refresh_token,
    }
    resp = _request(
        api_base,
        "GET",
        f"/auth/callback?code={code}&state={state_value}",
        headers={"Cookie": _cookie_header(*txn_cookies)},
    )
    session_cookie = next((c for c in resp.set_cookies() if c.startswith("sovra_session=")), None)
    assert session_cookie is not None
    cookie_value = session_cookie.split(";", 1)[0].split("=", 1)[1]
    data = read_session_cookie(SIGNING_KEY, cookie_value, max_age=settings.session_ttl_seconds)
    assert data is not None
    return _cookie_header(session_cookie), data["csrf"]


def test_logout_without_csrf_header_is_denied() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header = _establish_session(api_base, settings, state)

            resp = _request(
                api_base,
                "POST",
                "/auth/logout",
                headers={"Cookie": session_cookie_header, "Origin": "http://localhost:3000"},
                body=b"",
            )
            check(
                "FTF-0101",
                "logout without a CSRF token header is denied",
                resp.status == 403 and resp.json()["error"] == "csrf_token_mismatch",
            )


def test_logout_wrong_origin_is_denied() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header = _establish_session(api_base, settings, state)

            resp = _request(
                api_base,
                "POST",
                "/auth/logout",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "https://attacker.example",
                    "X-CSRF-Token": "irrelevant-wrong-origin-checked-first",
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "logout from an unapproved Origin is denied even with a token header present",
                resp.status == 403 and resp.json()["error"] == "csrf_origin_mismatch",
            )


def test_logout_with_valid_csrf_succeeds() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header = _establish_session(api_base, settings, state)
            # Read the session's real csrf token the way a legitimate frontend
            # would have to: it is never exposed over HTTP by this API surface
            # today (no GET /auth/csrf-token route exists), so this test opens
            # the signed cookie the same way `read_session_cookie` would, to
            # obtain the value a real double-submit frontend needs. This gap
            # (no route to hand the SPA its own CSRF token) is disclosed in
            # docs/certifications/queue.md, not hidden.
            cookie_value = session_cookie_header.split("=", 1)[1]
            data = read_session_cookie(
                SIGNING_KEY, cookie_value, max_age=settings.session_ttl_seconds
            )
            assert data is not None
            csrf_token = data["csrf"]

            resp = _request(
                api_base,
                "POST",
                "/auth/logout",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": csrf_token,
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "logout with the correct Origin and CSRF token succeeds",
                resp.status == 200 and resp.json()["status"] == "logged_out",
            )
            check(
                "FTF-0101",
                "the session cookie is actually cleared after logout",
                any("Max-Age=0" in c for c in resp.set_cookies()),
            )

            session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": session_cookie_header}
            )
            check(
                "FTF-0101",
                "the identity cannot use the terminated session afterwards",
                session_resp.status == 401,
            )


def test_refresh_without_a_stored_refresh_token_is_denied() -> None:
    """A session established without the provider ever returning a
    refresh_token (`_establish_session`, unchanged from before this
    module's own refresh support) has nothing for `/auth/refresh` to
    exchange -- denied, not silently treated as still-valid forever."""
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header = _establish_session(api_base, settings, state)
            cookie_value = session_cookie_header.split("=", 1)[1]
            data = read_session_cookie(
                SIGNING_KEY, cookie_value, max_age=settings.session_ttl_seconds
            )
            assert data is not None

            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": data["csrf"],
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "refresh with no stored refresh_token is denied",
                resp.status == 401 and resp.json()["error"] == "no_refresh_token",
            )


def test_refresh_without_csrf_token_is_denied() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header, _csrf_token = _establish_session_with_refresh_token(
                api_base, settings, state
            )
            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={"Cookie": session_cookie_header, "Origin": "http://localhost:3000"},
                body=b"",
            )
            check(
                "FTF-0101",
                "refresh without a CSRF token header is denied",
                resp.status == 403 and resp.json()["error"] == "csrf_token_mismatch",
            )


def test_refresh_wrong_origin_is_denied() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header, csrf_token = _establish_session_with_refresh_token(
                api_base, settings, state
            )
            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "https://attacker.example",
                    "X-CSRF-Token": csrf_token,
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "refresh from an unapproved Origin is denied even with a valid CSRF token",
                resp.status == 403 and resp.json()["error"] == "csrf_origin_mismatch",
            )


def test_refresh_with_valid_csrf_succeeds_and_rotates_the_session() -> None:
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header, csrf_token = _establish_session_with_refresh_token(
                api_base, settings, state, subject="user-77", refresh_token="rt-happy-path"
            )
            state.refresh_responses["rt-happy-path"] = {
                "id_token": make_id_token(
                    iss=settings.issuer,
                    aud=settings.client_id,
                    sub="user-77",
                    nonce="unused-on-refresh",
                ),
                "refresh_token": "rt-rotated",
            }

            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": csrf_token,
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "refresh with a valid session and CSRF token succeeds",
                resp.status == 200 and resp.json()["status"] == "refreshed",
            )
            new_cookies = resp.set_cookies()
            new_session_cookie = next(
                (c for c in new_cookies if c.startswith("sovra_session=")), None
            )
            check(
                "FTF-0101",
                "refresh issues a brand-new session cookie",
                new_session_cookie is not None,
            )
            check(
                "FTF-0101",
                "no refresh token is ever set as a browser-visible cookie by /auth/refresh",
                all("refresh" not in c.lower() for c in new_cookies),
            )
            assert new_session_cookie is not None
            new_session_cookie_header = _cookie_header(new_session_cookie)
            check(
                "FTF-0101",
                "the refreshed session cookie differs from the pre-refresh one",
                new_session_cookie_header != session_cookie_header,
            )

            new_session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": new_session_cookie_header}
            )
            check(
                "FTF-0101",
                "the refreshed session still reflects the same real subject",
                new_session_resp.status == 200 and new_session_resp.json()["sub"] == "user-77",
            )

            old_session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": session_cookie_header}
            )
            check(
                "FTF-0101",
                "the pre-refresh session id is revoked (rotation), not reusable afterwards",
                old_session_resp.status == 401,
            )


def test_refresh_identity_mismatch_is_denied() -> None:
    """A real provider should never swap subjects mid-refresh for the same
    refresh_token -- if it somehow did, this app must fail closed and end
    the session rather than silently accept the new identity."""
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header, csrf_token = _establish_session_with_refresh_token(
                api_base, settings, state, subject="user-original", refresh_token="rt-mismatch"
            )
            state.refresh_responses["rt-mismatch"] = {
                "id_token": make_id_token(
                    iss=settings.issuer,
                    aud=settings.client_id,
                    sub="user-DIFFERENT",
                    nonce="unused-on-refresh",
                )
            }

            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": csrf_token,
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "a refresh that would swap the session's subject is denied",
                resp.status == 401 and resp.json()["error"] == "refresh_identity_mismatch",
            )

            old_session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": session_cookie_header}
            )
            check(
                "FTF-0101",
                "the session is ended, not left usable, after a denied identity-mismatch refresh",
                old_session_resp.status == 401,
            )


def test_refresh_rejected_by_provider_ends_the_session() -> None:
    """The provider's own /token endpoint rejecting the refresh_token grant
    (expired/revoked refresh_token) must end this app's session too --
    never silently keep the old session alive with no way to renew it."""
    with _run_fake_provider() as (provider_base, state):
        provider_port = int(provider_base.rsplit(":", 1)[1])
        api_port = free_port()
        settings = OidcSettings.from_env(
            _base_settings_env(provider_port, api_port), production=False
        )
        with _run_api_app(
            settings, membership_lookup=lambda iss, sub: MembershipStatus.ACTIVE
        ) as api_base:
            session_cookie_header, csrf_token = _establish_session_with_refresh_token(
                api_base, settings, state, subject="user-x", refresh_token="rt-will-be-rejected"
            )
            # Deliberately never registered in state.refresh_responses ->
            # the fake provider's /token endpoint returns a real 400
            # invalid_grant, exactly like a real provider would for an
            # expired/revoked refresh_token.

            resp = _request(
                api_base,
                "POST",
                "/auth/refresh",
                headers={
                    "Cookie": session_cookie_header,
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": csrf_token,
                },
                body=b"",
            )
            check(
                "FTF-0101",
                "a refresh_token rejected by the provider is denied",
                resp.status == 401 and resp.json()["error"] == "refresh_failed",
            )

            old_session_resp = _request(
                api_base, "GET", "/auth/session", headers={"Cookie": session_cookie_header}
            )
            check(
                "FTF-0101",
                "the session is ended, not left usable, after the provider rejects refresh",
                old_session_resp.status == 401,
            )


class _TokenEndpointHandler(BaseHTTPRequestHandler):
    """A real token / JWKS endpoint answering 400 on /bad and a JSON object with no
    id_token on /no-id-token."""

    def _answer(self) -> None:
        if self.path == "/bad":
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"access_token": "a"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _token_error(fn: object) -> tuple[type[BaseException] | None, str | None]:
    try:
        fn()  # type: ignore[operator]
    except TokenValidationError as exc:
        return TokenValidationError, exc.reason
    except Exception as exc:  # noqa: BLE001 - the type is the assertion
        return type(exc), None
    return None, None


def test_identity_provider_failures_keep_their_own_codes() -> None:
    """The default opener (plain urllib with no private boundary configured): a token
    endpoint error status, a response with no id_token and an unreachable endpoint
    each keep their own outcome; none is swallowed or re-labelled (FTF-H027-P4b
    requalification of the identity transport)."""
    import urllib.error

    from app.auth.oidc_login import (
        exchange_code_for_tokens,
        exchange_refresh_token,
        fetch_jwks,
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _TokenEndpointHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    closed = f"http://127.0.0.1:{free_port()}"
    try:

        def settings(token_endpoint: str) -> OidcSettings:
            env = _base_settings_env(server.server_address[1], 8000)
            env["SOVRA_OIDC_TOKEN_ENDPOINT"] = token_endpoint
            return OidcSettings.from_env(env, production=False)

        def exchange(endpoint: str) -> object:
            return exchange_code_for_tokens(
                settings(endpoint), code="c", code_verifier="v", client_secret=CLIENT_SECRET
            )

        def refresh(endpoint: str) -> object:
            return exchange_refresh_token(
                settings(endpoint), refresh_token="r", client_secret=CLIENT_SECRET
            )

        cases = [
            (
                "exchange: error status",
                lambda: exchange(f"{base}/bad"),
                (TokenValidationError, "token_exchange_failed"),
            ),
            (
                "exchange: no id_token",
                lambda: exchange(f"{base}/no-id-token"),
                (TokenValidationError, "token_exchange_failed"),
            ),
            (
                "exchange: unreachable",
                lambda: exchange(f"{closed}/token"),
                (urllib.error.URLError, None),
            ),
            (
                "refresh: error status",
                lambda: refresh(f"{base}/bad"),
                (TokenValidationError, "refresh_failed"),
            ),
            (
                "refresh: no id_token",
                lambda: refresh(f"{base}/no-id-token"),
                (TokenValidationError, "refresh_failed"),
            ),
            (
                "refresh: unreachable",
                lambda: refresh(f"{closed}/token"),
                (urllib.error.URLError, None),
            ),
            (
                "jwks: unreachable",
                lambda: fetch_jwks(f"{closed}/jwks"),
                (urllib.error.URLError, None),
            ),
        ]
        for label, fn, expected in cases:
            got = _token_error(fn)
            check("FTF-0101", f"{label} -> {expected[0].__name__} {expected[1]}", got == expected)
    finally:
        server.shutdown()
        server.server_close()


def main() -> None:
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()

    if FAILURES:
        print(f"FTF-0101 OIDC login: {len(FAILURES)} check(s) failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)

    print("FTF-0101 OIDC login: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
