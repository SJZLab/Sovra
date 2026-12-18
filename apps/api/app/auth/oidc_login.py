"""OIDC login (FTF-0101): authorization-code + PKCE, real signature/claim
validation, secure server-side session, real server-side refresh, CSRF
protection on mutations.

Section 45/65.3 requirements this module implements directly:
  - authorization code + PKCE (S256), requesting the `offline_access` scope
    and `prompt=consent` (required by the OIDC spec and by real providers,
    including the `idpyoidc` OP this repo tests against, before a
    refresh_token is ever minted)
  - secure HTTP-only, SameSite session cookie with a short TTL
  - refresh handled server-side: POST /auth/refresh exchanges the session's
    real, server-stored `refresh_token` for a new access/id token against
    the real provider's own token endpoint (`exchange_refresh_token`
    below), validates the new id_token exactly like `callback()` does,
    confirms the refreshed subject/issuer still match the session being
    refreshed, then rotates the session: the old session id (`jti`) is
    revoked and a brand-new signed session cookie is issued. No refresh
    token is ever sent to, or readable by, the browser -- it lives only in
    the server-side `_RefreshTokenStore` below, keyed by session `jti`.
    CSRF-protected the same double-submit way as logout (Origin + the
    session's own `csrf` claim), since it mutates session state.
  - CSRF protection on mutating routes (POST /auth/logout, POST /auth/refresh)
  - issuer + audience + subject + signature + expiry validated on every
    ID token before a session is issued or refreshed
  - forged issuer/audience, expired token, state/nonce mismatch and CSRF are
    denied (see tests/tasks/test_ftf_0101.py for the negative-acceptance
    evidence proving each one for real)

Disclosed, not hidden, gaps (see docs/certifications/queue.md /
docs/spec-matrix.yaml for the full record):
  - "revoked membership... denied" (this task's own negative_acceptance):
    no `Membership` table exists anywhere in this repository yet (FTF-0102
    delivered only Organization/Workspace; Membership is FTF-0103/0105's
    concern per spec/tasks.json). `default_membership_lookup` below is a
    real, fail-closed enforcement point -- it denies every login until a
    real DB-backed lookup replaces it -- proven by injecting a fake lookup
    in tests, not by skipping the check.
  - real-OIDC-provider integration evidence (this task's own acceptance
    clause 1, all three of login/refresh/logout): proven in
    tests/integration/test_oidc_login_real_provider.py against a real,
    owner-approved local `idpyoidc` OpenID Provider (Section 65.3, resolved
    2026-09-19 -- see QUEUE.md "Blocked" history). tests/tasks/test_ftf_0101.py's
    own stdlib HTTP stand-in remains in place for isolated unit/
    fault-injection coverage of this module's own validation/session/CSRF/
    refresh logic (Section 84.4 permits test doubles for exactly that); it
    is the separate real-provider test, not this one, that satisfies
    acceptance clause 1 itself.
  - `_RefreshTokenStore` (like `_SessionRevocationStore` beside it) is
    in-memory and scoped to one running process -- a multi-instance
    deployment needs a shared store instead (e.g. Redis). Real, tracked
    follow-up, not a database schema change (forbidden for this task).
  - this app does not call the provider's own token-revocation endpoint
    (RFC 7009) on logout -- it only forgets the refresh_token server-side,
    so this app's own `/auth/refresh` can never use it again, but the raw
    refresh_token remains valid at the provider itself until it naturally
    expires. Matches the same session-local scope already accepted for
    logout/session-revocation in Section 65.3's own review.
  - client_secret / session signing key: `OidcSettings` only carries
    *references* (`vault://`, ...); no secret-manager resolver exists
    anywhere in this repository yet (same disclosed gap as FTF-0005/
    FTF-R017). `apps/api/app/main.py` marks exactly where real resolution
    plugs in.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from authlib.jose import JsonWebKey, jwt
from authlib.jose.errors import JoseError
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.auth.oidc_settings import OidcSettings, is_internal_redirect_path
from app.db.database_busy import DATABASE_UNAVAILABLE, database_outage

_ALLOWED_ALGS = {"RS256", "ES256"}
_TXN_COOKIE_NAME = "sovra_oidc_txn"
_SESSION_COOKIE_NAME = "sovra_session"
# FTF-0103A: public name for the API's principal resolver (app.auth.session_principal).
SESSION_COOKIE_NAME = _SESSION_COOKIE_NAME
_TXN_TTL_SECONDS = 600
_TXN_SALT = "sovra-oidc-txn"
# FTF-LOOP-2-T-F3: where a sign-in that met a busy database lands, on the web front door. The
# callback is a top-level browser navigation, so a 503 JSON body would be a raw page; the front
# door reads this one closed `login` value and shows the shared busy text above sign-in.
LOGIN_DATABASE_BUSY_PATH = "/?login=database_busy"
# FTF-LOOP0-F2: the same for a database the API cannot reach (its own closed `login` value).
LOGIN_DATABASE_UNAVAILABLE_PATH = "/?login=database_unavailable"


def web_front_door_url(settings: OidcSettings, path: str) -> str:
    """FTF-LOOP-2-T-F3: the one address builder for every browser redirect the callback answers
    (a signed-in user, a sign-in that met a busy database). /auth/* is served by the API on its
    own origin, which has no "/", so a relative Location would leave the browser on the API's
    404: the target is the validated web origin (`allowed_origin`, a trailing slash not doubled)
    plus a same-origin path. A path that is not one (an absolute URL, "//host", a backslash, a
    control character) is refused here as well as in `OidcSettings.from_env`, so no caller can
    turn it into an open redirect."""
    if not is_internal_redirect_path(path):
        raise ValueError(f"not a same-origin redirect path: {path!r}")
    origin = settings.allowed_origin
    if origin.endswith("/"):
        origin = origin[:-1]
    return origin + path


_SESSION_SALT = "sovra-oidc-session"


class TokenValidationError(Exception):
    """A received ID token failed a real, named validation rule."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class MembershipStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"
    UNKNOWN = "unknown"


MembershipStatusLookup = Callable[[str, str], MembershipStatus]


def default_membership_lookup(issuer: str, subject: str) -> MembershipStatus:
    """Fail-closed: no live Membership table exists yet (see module docstring).

    Every real login is denied until a task that actually owns the
    Membership schema (FTF-0103/FTF-0105) supplies a DB-backed lookup here.
    This is a disclosed, intentional gap, not a silently-accepted bypass --
    proven fail-closed by `test_default_membership_lookup_is_unknown` and
    `test_unknown_membership_denies_login`.
    """
    return MembershipStatus.UNKNOWN


@dataclass(frozen=True)
class IdTokenClaims:
    issuer: str
    subject: str
    audience: str
    expires_at: int
    email: str | None
    name: str | None


def generate_pkce_pair() -> tuple[str, str]:
    """Returns (code_verifier, code_challenge) per RFC 7636 S256."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded)


def _peek_unverified_header(id_token: str) -> dict[str, Any]:
    try:
        header_segment = id_token.split(".", 1)[0]
        return json.loads(_b64url_decode(header_segment))
    except Exception as exc:  # noqa: BLE001 - any malformed input is the same outcome
        raise TokenValidationError("malformed_token", "id_token is not a well-formed JWS") from exc


def validate_id_token(
    id_token: str,
    *,
    jwks: dict[str, Any],
    expected_issuer: str,
    expected_audience: str,
    expected_nonce: str | None,
    now: int | None = None,
) -> IdTokenClaims:
    """Validates signature, issuer, audience, expiry, and nonce for real.

    `expected_nonce=None` skips the nonce check -- only valid for an
    id_token minted by a refresh_token grant, where OIDC Core 12.2
    explicitly permits the provider to omit `nonce` entirely (there is no
    fresh authentication transaction to bind it to). The original
    authorization-code callback path always passes a real string here.

    Never trusts an unverified claim: the header's `alg`/`kid` are read only
    to select which JWK to verify *with*; every claim used afterwards comes
    from `jwt.decode(...).validate()`'s own, post-signature-check result.
    """
    header = _peek_unverified_header(id_token)
    alg = header.get("alg")
    if alg not in _ALLOWED_ALGS:
        raise TokenValidationError(
            "unsupported_algorithm", f"id_token alg {alg!r} is not in {sorted(_ALLOWED_ALGS)}"
        )
    kid = header.get("kid")
    matching_jwks = [k for k in jwks.get("keys", []) if k.get("kid") == kid]
    if not matching_jwks:
        raise TokenValidationError("unknown_signing_key", f"no JWKS entry for kid={kid!r}")

    key = JsonWebKey.import_key(matching_jwks[0])
    claims_options = {
        "iss": {"essential": True, "value": expected_issuer},
        "aud": {"essential": True, "value": expected_audience},
        "exp": {"essential": True},
        "sub": {"essential": True},
    }
    try:
        claims = jwt.decode(id_token, key, claims_options=claims_options)
        claims.validate(now=now if now is not None else int(time.time()))
    except JoseError as exc:
        raise TokenValidationError("invalid_token", str(exc)) from exc

    if expected_nonce is not None and claims.get("nonce") != expected_nonce:
        raise TokenValidationError(
            "nonce_mismatch", "id_token nonce does not match the login transaction"
        )

    subject = claims.get("sub")
    if not subject:
        raise TokenValidationError("missing_subject", "id_token has no subject")

    return IdTokenClaims(
        issuer=claims["iss"],
        subject=subject,
        audience=claims["aud"],
        expires_at=claims["exp"],
        email=claims.get("email"),
        name=claims.get("name"),
    )


_IDP_TIMEOUT_SECONDS = 10.0
_OUTSIDE_BOUNDARY = "identity_provider_outside_boundary"
_BOUNDARY_MODULE = "packages.security.privacy_boundary"


def _is_boundary_refusal(exc: BaseException) -> bool:
    """A refusal by the declared private boundary (FTF-H027-P4b), never an outage.
    The boundary module is only consulted once something has imported it: a process
    that never routed through the boundary cannot have been refused by it, and its
    refusal set is then empty."""
    refusals = getattr(sys.modules.get(_BOUNDARY_MODULE), "BOUNDARY_REFUSALS", ())
    return isinstance(exc, refusals)


def identity_provider_opener(request: urllib.request.Request) -> Any:
    """The default transport for every identity-provider call (token exchange,
    refresh, JWKS): plain urllib with no private boundary configured, through the
    declared boundary on the `identity` surface when `SOVRA_PRIVATE_BOUNDARY` is set.
    The identity provider must then be named exactly in the manifest; any other host
    is refused before a connection opens and the login fails closed with
    `identity_provider_outside_boundary`.

    Whether the boundary applies is decided by `runtime_private_boundary()` alone (its
    cached, process-wide answer), so every transport agrees even if the variable changes
    after start (FTF-H027-P4c). The boundary module is imported only when it may apply:
    already loaded, or the variable is present."""
    if _BOUNDARY_MODULE not in sys.modules and "SOVRA_PRIVATE_BOUNDARY" not in os.environ:
        return urllib.request.urlopen(request)  # noqa: S310 -- exactly the previous default
    from packages.security.privacy_boundary import runtime_private_boundary, urlopen_in_boundary

    return urlopen_in_boundary(
        request,
        boundary=runtime_private_boundary(),
        surface="identity",
        timeout=_IDP_TIMEOUT_SECONDS,
    )


class IdentityProviderNotPermittedError(RuntimeError):
    """FTF-H027-P4c (Control-plane ruling, 2026-12-02): with a private boundary enforced,
    the identity provider's server-side endpoints (token and JWKS) must be declared on
    the boundary's `identity` surface. A public provider (Okta, Entra ID) is an external
    destination a zero-egress boundary cannot declare, so the API refuses to start rather
    than fail every login later. There is no bypass. Content-free: no URL is echoed."""

    code = "identity_provider_not_permitted"

    def __init__(self) -> None:
        super().__init__(
            "identity provider host is not permitted by the private boundary: a zero-egress "
            "deployment needs an identity provider inside the boundary, declared on its "
            "identity surface"
        )


def require_identity_provider_in_boundary(settings: Any, boundary: Any) -> None:
    """Raise `IdentityProviderNotPermittedError` unless every server-side identity
    endpoint of `settings` is a declared `identity` endpoint of `boundary`. `boundary`
    None (no boundary configured) checks nothing: the not-enforced state is reported
    elsewhere and never as qualified. The browser-side authorization endpoint is a
    redirect the user's browser follows, not a call this process makes."""
    if boundary is None:
        return
    from packages.security.privacy_boundary import classify_destination

    for url in (settings.token_endpoint, settings.jwks_uri):
        if classify_destination(boundary, "identity", url).endpoint is None:
            raise IdentityProviderNotPermittedError() from None


def _outside_boundary() -> TokenValidationError:
    return TokenValidationError(
        _OUTSIDE_BOUNDARY, "the identity provider is not a declared identity endpoint"
    )


def exchange_code_for_tokens(
    settings: OidcSettings,
    *,
    code: str,
    code_verifier: str,
    client_secret: str,
    http_opener: Callable[[urllib.request.Request], Any] = identity_provider_opener,
) -> dict[str, Any]:
    """Real form-encoded POST to the token endpoint (stdlib only -- no extra
    HTTP-client dependency beyond the owner-approved authlib/itsdangerous)."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "client_id": settings.client_id,
            "client_secret": client_secret,
            "code_verifier": code_verifier,
        }
    ).encode("ascii")
    request = urllib.request.Request(
        settings.token_endpoint,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with http_opener(request) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise TokenValidationError(
            "token_exchange_failed", f"token endpoint returned {exc.code}"
        ) from exc
    except Exception as exc:
        if _is_boundary_refusal(exc):
            raise _outside_boundary() from None
        raise
    if "id_token" not in payload:
        raise TokenValidationError(
            "token_exchange_failed", "token endpoint response has no id_token"
        )
    return payload


def exchange_refresh_token(
    settings: OidcSettings,
    *,
    refresh_token: str,
    client_secret: str,
    http_opener: Callable[[urllib.request.Request], Any] = identity_provider_opener,
) -> dict[str, Any]:
    """Real form-encoded POST to the token endpoint's refresh_token grant --
    same shape as `exchange_code_for_tokens`, no extra HTTP-client
    dependency. `refresh_token` is a value this app already holds
    server-side (`_RefreshTokenStore`); it is never received from a
    request the browser can influence."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.client_id,
            "client_secret": client_secret,
        }
    ).encode("ascii")
    request = urllib.request.Request(
        settings.token_endpoint,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with http_opener(request) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise TokenValidationError(
            "refresh_failed", f"token endpoint returned {exc.code} for refresh_token grant"
        ) from exc
    except Exception as exc:
        if _is_boundary_refusal(exc):
            raise _outside_boundary() from None
        raise
    if "id_token" not in payload:
        raise TokenValidationError("refresh_failed", "refresh_token grant response has no id_token")
    return payload


def fetch_jwks(
    jwks_uri: str,
    *,
    http_opener: Callable[[urllib.request.Request], Any] = identity_provider_opener,
) -> dict[str, Any]:
    request = urllib.request.Request(jwks_uri, method="GET")
    try:
        with http_opener(request) as response:
            result: dict[str, Any] = json.loads(response.read())
            return result
    except Exception as exc:
        if _is_boundary_refusal(exc):
            raise _outside_boundary() from None
        raise


def build_authorization_redirect_url(
    settings: OidcSettings, *, state: str, nonce: str, code_challenge: str
) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": settings.client_id,
            "redirect_uri": settings.redirect_uri,
            # "offline_access" + "prompt=consent" are required by the OIDC
            # spec (and enforced for real by the idpyoidc OP this repo tests
            # against) before a provider will ever mint a refresh_token --
            # without both, `callback()` below never receives one and
            # `/auth/refresh` has nothing to exchange.
            "scope": "openid email profile offline_access",
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "consent",
        }
    )
    return f"{settings.authorization_endpoint}?{query}"


def _serializer(signing_key: bytes, salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(signing_key, salt=salt)


def _issue_txn_cookie(signing_key: bytes, *, state: str, nonce: str, code_verifier: str) -> str:
    return _serializer(signing_key, _TXN_SALT).dumps(
        {"state": state, "nonce": nonce, "code_verifier": code_verifier}
    )


def _read_txn_cookie(signing_key: bytes, token: str) -> dict[str, str] | None:
    try:
        data: dict[str, str] = _serializer(signing_key, _TXN_SALT).loads(
            token, max_age=_TXN_TTL_SECONDS
        )
        return data
    except (BadSignature, SignatureExpired):
        return None


def _issue_session_cookie(
    signing_key: bytes, *, subject: str, issuer: str, email: str | None
) -> tuple[str, str, str]:
    csrf_token = secrets.token_urlsafe(32)
    jti = secrets.token_urlsafe(16)
    token = _serializer(signing_key, _SESSION_SALT).dumps(
        {"sub": subject, "iss": issuer, "email": email, "csrf": csrf_token, "jti": jti}
    )
    return token, csrf_token, jti


def read_session_cookie(signing_key: bytes, token: str, *, max_age: int) -> dict[str, Any] | None:
    try:
        data: dict[str, Any] = _serializer(signing_key, _SESSION_SALT).loads(token, max_age=max_age)
        return data
    except (BadSignature, SignatureExpired):
        return None


class _SessionRevocationStore:
    """Real, working logout revocation for a single running process.

    Section 45/65.3 require "logout/session revocation", not merely
    clearing a browser cookie -- a copied signed session cookie must stop
    working the moment its owner logs out, not merely once its TTL
    expires. Disclosed limitation: this store is in-memory and scoped to
    one `build_oidc_login_router()` call (one running process); a
    multi-instance deployment needs a shared store (e.g. Redis) instead.
    That is a real, tracked follow-up -- not a database schema change
    (forbidden for this task), so it does not belong to FTF-0101 itself.
    """

    def __init__(self) -> None:
        self._revoked: set[str] = set()
        self._lock = threading.Lock()

    def revoke(self, jti: str) -> None:
        with self._lock:
            self._revoked.add(jti)

    def is_revoked(self, jti: str) -> bool:
        with self._lock:
            return jti in self._revoked


# FTF-0103A: the same store `app.auth.session_principal` consults, so a logout
# through this router revokes the session for the API's principal resolver too.
SessionRevocationStore = _SessionRevocationStore


class _RefreshTokenStore:
    """Server-side-only storage of each session's real provider
    refresh_token, keyed by that session's own `jti` -- the browser is
    never handed this value under any circumstance (see module docstring).
    Same disclosed in-memory/single-process limitation as
    `_SessionRevocationStore` above."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}
        self._lock = threading.Lock()

    def set(self, jti: str, refresh_token: str) -> None:
        with self._lock:
            self._tokens[jti] = refresh_token

    def pop(self, jti: str) -> str | None:
        with self._lock:
            return self._tokens.pop(jti, None)


def build_oidc_login_router(
    settings: OidcSettings,
    *,
    client_secret: str,
    signing_key: bytes,
    membership_lookup: MembershipStatusLookup = default_membership_lookup,
    http_opener: Callable[[urllib.request.Request], Any] = identity_provider_opener,
    revocations: SessionRevocationStore | None = None,
) -> APIRouter:
    """Real FastAPI router for the /auth/* OIDC login surface (FTF-0101).

    `client_secret`/`signing_key` are the already-resolved secret bytes/str
    -- resolving `settings.client_secret_ref`/`session_signing_key_secret_ref`
    to these values is `main.py`'s job (see module docstring: no
    secret-manager integration exists in this repo yet)."""
    router = APIRouter()
    revoked_jtis = revocations if revocations is not None else SessionRevocationStore()
    refresh_tokens = _RefreshTokenStore()

    @router.get("/auth/login")
    def login() -> RedirectResponse:
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier, code_challenge = generate_pkce_pair()
        redirect_url = build_authorization_redirect_url(
            settings, state=state, nonce=nonce, code_challenge=code_challenge
        )
        response = RedirectResponse(redirect_url, status_code=302)
        response.set_cookie(
            _TXN_COOKIE_NAME,
            _issue_txn_cookie(signing_key, state=state, nonce=nonce, code_verifier=code_verifier),
            max_age=_TXN_TTL_SECONDS,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response

    @router.get("/auth/callback")
    def callback(request: Request, code: str, state: str) -> Response:
        txn_token = request.cookies.get(_TXN_COOKIE_NAME)
        txn = _read_txn_cookie(signing_key, txn_token) if txn_token else None
        if txn is None:
            return JSONResponse({"error": "invalid_or_expired_login_transaction"}, status_code=400)
        if not secrets.compare_digest(txn["state"], state):
            return JSONResponse({"error": "state_mismatch"}, status_code=400)

        try:
            token_response = exchange_code_for_tokens(
                settings,
                code=code,
                code_verifier=txn["code_verifier"],
                client_secret=client_secret,
                http_opener=http_opener,
            )
            jwks = fetch_jwks(settings.jwks_uri, http_opener=http_opener)
            claims = validate_id_token(
                token_response["id_token"],
                jwks=jwks,
                expected_issuer=settings.issuer,
                expected_audience=settings.client_id,
                expected_nonce=txn["nonce"],
            )
        except TokenValidationError as exc:
            return JSONResponse({"error": exc.reason, "detail": str(exc)}, status_code=401)

        try:
            membership = membership_lookup(claims.issuer, claims.subject)
        except (PoolTimeoutError, DBAPIError) as exc:
            # FTF-LOOP-2-T-F3: a busy database (no free pooled connection, a lock wait or a
            # statement past its bound) sends the browser back to the web front door with the shared
            # busy notice, never a raw 503 JSON page; FTF-LOOP0-F2: so does a database the API
            # cannot reach (the same outage classification as the role guards), with its own
            # notice. The login transaction is spent (its code was exchanged), so its cookie goes;
            # signing in again starts a fresh one. Any other database error still reaches the
            # app's handlers unchanged.
            outage = database_outage(exc)
            if outage is None:
                raise
            path = (
                LOGIN_DATABASE_UNAVAILABLE_PATH
                if outage.detail == DATABASE_UNAVAILABLE
                else LOGIN_DATABASE_BUSY_PATH
            )
            busy = RedirectResponse(web_front_door_url(settings, path), status_code=303)
            busy.delete_cookie(_TXN_COOKIE_NAME, secure=True, httponly=True, samesite="lax")
            return busy
        if membership is not MembershipStatus.ACTIVE:
            return JSONResponse(
                {"error": "membership_not_active", "status": membership.value}, status_code=403
            )

        session_token, _csrf_token, jti = _issue_session_cookie(
            signing_key, subject=claims.subject, issuer=claims.issuer, email=claims.email
        )
        refresh_token = token_response.get("refresh_token")
        if refresh_token:
            refresh_tokens.set(jti, refresh_token)
        response = RedirectResponse(
            web_front_door_url(settings, settings.post_login_redirect_path), status_code=302
        )
        response.delete_cookie(_TXN_COOKIE_NAME)
        response.set_cookie(
            _SESSION_COOKIE_NAME,
            session_token,
            max_age=settings.session_ttl_seconds,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response

    def _read_active_session(request: Request) -> dict[str, Any] | None:
        token = request.cookies.get(_SESSION_COOKIE_NAME)
        if not token:
            return None
        data = read_session_cookie(signing_key, token, max_age=settings.session_ttl_seconds)
        if data is None or revoked_jtis.is_revoked(data["jti"]):
            return None
        return data

    @router.get("/auth/session")
    def session(request: Request) -> JSONResponse:
        data = _read_active_session(request)
        if data is None:
            return JSONResponse({"error": "not_authenticated"}, status_code=401)
        return JSONResponse({"sub": data["sub"], "iss": data["iss"], "email": data.get("email")})

    def _csrf_error(request: Request, data: dict[str, Any]) -> JSONResponse | None:
        origin = request.headers.get("origin")
        csrf_header = request.headers.get("x-csrf-token")
        if origin != settings.allowed_origin:
            return JSONResponse({"error": "csrf_origin_mismatch"}, status_code=403)
        if not csrf_header or not secrets.compare_digest(csrf_header, data["csrf"]):
            return JSONResponse({"error": "csrf_token_mismatch"}, status_code=403)
        return None

    @router.post("/auth/logout")
    def logout(request: Request) -> JSONResponse:
        data = _read_active_session(request)
        if data is None:
            return JSONResponse({"error": "not_authenticated"}, status_code=401)

        csrf_error = _csrf_error(request, data)
        if csrf_error is not None:
            return csrf_error

        revoked_jtis.revoke(data["jti"])
        refresh_tokens.pop(data["jti"])
        response = JSONResponse({"status": "logged_out"})
        response.delete_cookie(_SESSION_COOKIE_NAME)
        return response

    @router.post("/auth/refresh")
    def refresh(request: Request) -> JSONResponse:
        data = _read_active_session(request)
        if data is None:
            return JSONResponse({"error": "not_authenticated"}, status_code=401)

        csrf_error = _csrf_error(request, data)
        if csrf_error is not None:
            return csrf_error

        stored_refresh_token = refresh_tokens.pop(data["jti"])
        if stored_refresh_token is None:
            return JSONResponse({"error": "no_refresh_token"}, status_code=401)

        try:
            token_response = exchange_refresh_token(
                settings,
                refresh_token=stored_refresh_token,
                client_secret=client_secret,
                http_opener=http_opener,
            )
            jwks = fetch_jwks(settings.jwks_uri, http_opener=http_opener)
            claims = validate_id_token(
                token_response["id_token"],
                jwks=jwks,
                expected_issuer=settings.issuer,
                expected_audience=settings.client_id,
                expected_nonce=None,
            )
        except TokenValidationError as exc:
            # The old session id is done either way: a refresh grant is
            # single-shot from this app's own point of view -- retrying
            # with the same (now-discarded) refresh_token would fail at
            # the real provider regardless, and holding a session cookie
            # alive with no way to actually refresh it would defeat the
            # short-TTL design.
            revoked_jtis.revoke(data["jti"])
            return JSONResponse({"error": exc.reason, "detail": str(exc)}, status_code=401)

        if claims.subject != data["sub"] or claims.issuer != data["iss"]:
            # A real provider should never do this for a refresh_token tied
            # to one subject -- fail closed and end the session rather than
            # silently swap identity underneath it.
            revoked_jtis.revoke(data["jti"])
            return JSONResponse({"error": "refresh_identity_mismatch"}, status_code=401)

        # Rotate: the old session id can never be replayed once refreshed.
        revoked_jtis.revoke(data["jti"])
        new_session_token, _new_csrf_token, new_jti = _issue_session_cookie(
            signing_key, subject=claims.subject, issuer=claims.issuer, email=claims.email
        )
        new_refresh_token = token_response.get("refresh_token", stored_refresh_token)
        refresh_tokens.set(new_jti, new_refresh_token)

        response = JSONResponse({"status": "refreshed"})
        response.set_cookie(
            _SESSION_COOKIE_NAME,
            new_session_token,
            max_age=settings.session_ttl_seconds,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response

    return router
