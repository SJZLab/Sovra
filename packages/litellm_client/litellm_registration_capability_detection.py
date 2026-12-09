"""LiteLLM registration capability detection (FTF-1201, Section 3/38/66/77/81).

Section 38 ("LiteLLM Registration and Target-Product Adoption") requires
registering a new candidate alias "via the pinned gateway management API
under a scoped management identity" before any target-product adoption can
proceed. Nothing in this repository yet tells whether the credential stored
on a given `LiteLLMConnection` genuinely holds that management/admin
capability, as distinct from an ordinary least-privilege inference key
(Section 3.1: "Discovery uses a least-privilege inference key, not a
master/management key"). This task's own negative_acceptance is explicit:
"No assumption every virtual key can register routes; lack of bootstrap
permission is explicit blocker" -- so this module never defaults to
"capable" on any ambiguous, denied, or malformed signal.

Detection probe (disclosed, version-pinned assumption): this module calls
the gateway's own real, documented `GET /user/info` endpoint (no `user_id`
query parameter, i.e. a self-lookup of the calling credential's own user
record) and reads the `user_role` value LiteLLM's proxy RBAC model returns
for the caller -- the same signal LiteLLM's own bundled Admin UI uses to
decide whether to show admin-only screens. Only `proxy_admin` is treated as
registration-capable; every other real, documented role in that same
enum (`proxy_admin_viewer`, `internal_user`, `internal_user_viewer`,
`team`, `customer`) is explicitly `INFERENCE_ONLY`, never capable --
`proxy_admin_viewer` in particular is LiteLLM's own read-only admin role
and must never be treated as able to register a route. This sandbox's
outbound network policy blocks `docs.litellm.ai` (`EGRESS_BLOCKED`,
confirmed this shift via a direct fetch attempt), so this exact field/enum
shape could not be freshly re-verified against the live docs site this
shift; it is cited from the gateway's long-stable, versioned public proxy
RBAC surface, in the same evidentiary posture this repository's own
already-CERTIFIED FTF-0210 (`x-litellm-model-id` response header) and
FTF-H005 (`"cache": {"no-cache": true}` request field) submissions already
established for citing real LiteLLM API surface without a live fetch in
this shift. Critically, the negative_acceptance clause is met regardless
of whether this exact field name is ever wrong in some future gateway
version: an unrecognized/missing role field is `MALFORMED_RESPONSE`, and a
non-`proxy_admin` role is `INFERENCE_ONLY` -- neither path can ever produce
a false `MANAGEMENT_CAPABLE`; the only way this module reports capable is
a genuine `proxy_admin` value actually present on a real response.

FTF-1201-F1 (verified against a real LiteLLM 1.81 proxy, the release the CI test service
pins): a self-lookup by a `proxy_admin` user's key -- and by the master key -- answers
`{"user_id": null, "user_info": null, ...}`, with no role anywhere, so the paragraph above did not
hold for a real gateway, and this module answered MALFORMED_RESPONSE for every real management
key. When the self-lookup names no user, the module now reads the calling key's own user
(`GET /key/info` -> `info.user_id`) and then exactly that user's record
(`GET /user/info?user_id=...`, whose `user_info.user_id` must be the same id). The
classification is unchanged: only `proxy_admin` is capable. The master key has no key record
(404), so it stays MALFORMED_RESPONSE and can never be a management binding (README).

Never mutates gateway state: `GET /user/info` and `GET /key/info` are read-only introspection
calls. This module deliberately does not probe `POST /model/new` (the real
registration endpoint) directly, since dry-running it would either require
inventing a nonexistent "dry run" flag or genuinely registering a
throwaway model -- neither is a safe, side-effect-free capability probe,
and Section 38's own flow already performs the real registration attempt
later, at actual adoption time, with a real rollback path (Section 38.8).

No independent schema change (this task's own `database_changes` clause,
matching FTF-0203/FTF-0204 precedent): capability is computed fresh on
every call from the connection's own stored `secret_ref`, never persisted
on `LiteLLMConnection`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from http.client import HTTPException
from typing import Final
from urllib.parse import urlencode

from packages.litellm_client.gateway_transport import gateway_fetch
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretAccessDeniedError,
    SecretBackendError,
    SecretExpiredError,
    SecretNotFoundError,
    SecretRefFormatError,
    resolve_secret_ref,
)
from packages.security.outbound_guard import OutboundGuardError
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError

__all__ = [
    "RegistrationCapabilityResult",
    "RegistrationCapabilityState",
    "default_capability_detection_policy",
    "detect_registration_capability",
]

_USER_INFO_PATH = "/user/info"
_KEY_INFO_PATH = "/key/info"
_DEFAULT_TIMEOUT_SECONDS = 10.0

# The only role LiteLLM's own documented proxy RBAC model grants
# registration/management authority to. `proxy_admin_viewer` is that same
# model's own explicitly read-only admin role and must never be folded in
# here -- a viewer cannot register a route, whatever else it can see.
_MANAGEMENT_CAPABLE_ROLES = frozenset({"proxy_admin"})

# Matches `connection_validation.py`'s own `_SUPPORTED_SECRET_REF_PREFIX`:
# the only backend FTF-0202 actually resolves today.
_SUPPORTED_SECRET_REF_PREFIX = "openbao://"


# FTF-H027-P4c (Control-plane ruling): a refusal by the connection policy or the declared
# private boundary is its own typed outcome inside this module. The frozen FTF-1201 contract
# (packages/contracts/jsonschema/12-domain.schema.json) has no value for it yet, so it is
# mapped to `unavailable` only at the contract edge, always with exactly this detail, which
# no outage ever carries. Never retried; feeds no outage counter. Follow-up FTF-H027-F1 adds
# `destination_denied` to the contract at its next revision.
REFUSED_BY_POLICY_DETAIL: Final = "gateway destination is not authorized by policy"


class _InternalOutcome(str, Enum):
    DESTINATION_DENIED = "destination_denied"


def _at_contract_edge(outcome: _InternalOutcome) -> RegistrationCapabilityState:
    """The frozen contract's value for an internal outcome."""
    return {_InternalOutcome.DESTINATION_DENIED: RegistrationCapabilityState.UNAVAILABLE}[outcome]


class RegistrationCapabilityState(str, Enum):
    """Never defaults to capable (this task's own negative_acceptance).
    `MANAGEMENT_CAPABLE` is reported only when a genuine `proxy_admin`
    role is actually observed on a real response."""

    MANAGEMENT_CAPABLE = "management_capable"
    INFERENCE_ONLY = "inference_only"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"
    MALFORMED_RESPONSE = "malformed_response"
    SECRET_NOT_FOUND = "secret_not_found"
    SECRET_ACCESS_DENIED = "secret_access_denied"
    SECRET_EXPIRED = "secret_expired"
    SECRET_BACKEND_ERROR = "secret_backend_error"
    SECRET_BACKEND_UNSUPPORTED = "secret_backend_unsupported"


@dataclass(frozen=True)
class RegistrationCapabilityResult:
    state: RegistrationCapabilityState
    observed_role: str | None
    detail: str
    checked_at: datetime


def default_capability_detection_policy(
    *, name: str = "litellm-registration-capability-detection"
) -> ConnectionPolicy:
    """`https`-only, no private/loopback allowlist by default -- same
    convention `connection_validation.py::default_connection_validation_policy`
    already established, for the same reason (a real production LiteLLM
    gateway is never reached over an implicitly-allowed private address;
    an organization-specific network policy is FTF-0902, still unclaimed)."""
    return ConnectionPolicy(name=name, allowed_schemes=frozenset({"https"}))


def _resolve_key(
    secret_ref: str, *, secret_config: OpenBaoConfig | None, now: datetime
) -> tuple[str, None, str] | tuple[None, RegistrationCapabilityState, str]:
    if not secret_ref.startswith(_SUPPORTED_SECRET_REF_PREFIX):
        return (
            None,
            RegistrationCapabilityState.SECRET_BACKEND_UNSUPPORTED,
            "no secret backend is configured for this reference's scheme",
        )
    if secret_config is None:
        return (
            None,
            RegistrationCapabilityState.SECRET_BACKEND_ERROR,
            "secret backend is not configured in this environment",
        )
    try:
        key = resolve_secret_ref(secret_ref, config=secret_config, now=now)
    except SecretNotFoundError:
        return (
            None,
            RegistrationCapabilityState.SECRET_NOT_FOUND,
            "secret reference has no live data",
        )
    except SecretAccessDeniedError:
        return (
            None,
            RegistrationCapabilityState.SECRET_ACCESS_DENIED,
            "secret backend denied access to this reference",
        )
    except SecretExpiredError:
        return None, RegistrationCapabilityState.SECRET_EXPIRED, "secret reference has expired"
    except SecretRefFormatError:
        return (
            None,
            RegistrationCapabilityState.SECRET_BACKEND_UNSUPPORTED,
            "secret reference is not a supported backend format",
        )
    except SecretBackendError:
        return (
            None,
            RegistrationCapabilityState.SECRET_BACKEND_ERROR,
            "secret backend request failed",
        )
    return key, None, ""


def _extract_observed_role(payload: object) -> str | None:
    """Reads `user_role` from any of the response shapes LiteLLM's own
    `/user/info` has used (a bare top-level field, or nested under
    `user_info`/`data`) -- accepting more than one shape is a defensive
    hedge against exact-shape drift, never a hedge that widens *which*
    values count as capable: only the literal string is ever returned,
    classified against `_MANAGEMENT_CAPABLE_ROLES` by the caller."""
    if not isinstance(payload, dict):
        return None
    direct = payload.get("user_role")
    if isinstance(direct, str):
        return direct
    for nested_key in ("user_info", "data"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            role = nested.get("user_role")
            if isinstance(role, str):
                return role
    return None


def _names_no_user(payload: object) -> bool:
    """The real self-lookup answer for a key the gateway does not resolve to a user record in
    place: `user_info` present and null."""
    return isinstance(payload, dict) and "user_info" in payload and payload["user_info"] is None


def _get_json(
    url: str, policy: ConnectionPolicy, *, headers: dict[str, str], timeout: float
) -> tuple[int, object]:
    """(status, parsed JSON body or None). A connection failure or a policy refusal raises
    exactly as `gateway_fetch` does."""
    try:
        response = gateway_fetch(url, policy, headers=headers, timeout=timeout)
    except HTTPException as exc:
        # FTF-1201-F1b: the guard passes a broken HTTP exchange through as itself (a gateway that
        # drops the connection mid-answer): here it is a connection failure like any other
        raise OutboundGuardError("gateway connection failed") from exc
    try:
        return response.status, json.loads(response.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response.status, None


def _destination_denied(checked_at: datetime) -> RegistrationCapabilityResult:
    """The policy refusal of a follow-up lookup: the same typed edge and constant."""
    return RegistrationCapabilityResult(
        _at_contract_edge(_InternalOutcome.DESTINATION_DENIED),
        None,
        REFUSED_BY_POLICY_DETAIL,
        checked_at,
    )


# FTF-1201-F1b: a key may itself be restricted to some routes (`allowed_routes` on its record,
# enforced by the proxy before any role check: "Virtual key is not allowed to call this route").
# Registration needs both of these routes.
_REGISTRATION_ROUTES: Final = ("/model/new", "/model/delete")
# The named route groups of the pinned release (LiteLLM 1.81.12, `LiteLLMRoutes`) that contain
# both registration routes. Any other group name is not trusted to reach them.
_GROUPS_WITH_REGISTRATION: Final = frozenset(
    {"management_routes", "self_managed_routes", "org_admin_allowed_routes"}
)


def _entry_reaches(entry: object, route: str) -> bool:
    """The proxy's own matching of one `allowed_routes` entry (route_checks.py): the exact route,
    a path prefix ending at a `/`, a trailing `*` wildcard, or a known route group."""
    if type(entry) is not str or not entry:
        return False
    if entry in _GROUPS_WITH_REGISTRATION:
        return True
    if entry.endswith("*"):
        return route.startswith(entry[:-1])
    return route == entry or route.startswith(entry + "/")


def _key_reaches_registration(
    base_url: str,
    policy: ConnectionPolicy,
    *,
    headers: dict[str, str],
    timeout: float,
    checked_at: datetime,
    observed_role: str,
) -> RegistrationCapabilityResult | None:
    """None when the calling key's own record lets it call every registration route, else the
    typed result: a key restricted away from them is INFERENCE_ONLY (its user's role kept as
    observed), and a record that cannot be read is never capable."""
    try:
        status, key_info = _get_json(
            f"{base_url.removesuffix('/')}{_KEY_INFO_PATH}",
            policy,
            headers=headers,
            timeout=timeout,
        )
    except OutboundGuardError:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE, None, "gateway connection failed", checked_at
        )
    except OutboundPolicyError:
        return _destination_denied(checked_at)
    if status in (401, 403):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.FORBIDDEN,
            None,
            "gateway denied the key lookup of the capability-detection probe",
            checked_at,
        )
    if status != 200:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE,
            None,
            f"gateway returned unexpected status {status} to the key lookup",
            checked_at,
        )
    info = key_info.get("info") if isinstance(key_info, dict) else None
    if not isinstance(info, dict):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.MALFORMED_RESPONSE,
            None,
            "gateway key record carried no info",
            checked_at,
        )
    allowed = info.get("allowed_routes")
    if allowed is None or allowed == []:
        return None
    if type(allowed) is not list:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.MALFORMED_RESPONSE,
            None,
            "gateway key record carried unreadable allowed_routes",
            checked_at,
        )
    if all(
        any(_entry_reaches(entry, route) for entry in allowed) for route in _REGISTRATION_ROUTES
    ):
        return None
    return RegistrationCapabilityResult(
        RegistrationCapabilityState.INFERENCE_ONLY,
        observed_role,
        "the key's allowed_routes do not reach model registration",
        checked_at,
    )


def _expired(body: bytes) -> bool:
    """LiteLLM's answer to an expired key: 400 with `error.type` `expired_key`."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(error, dict) and error.get("type") == "expired_key"


def _role_of_calling_user(
    base_url: str,
    policy: ConnectionPolicy,
    *,
    headers: dict[str, str],
    timeout: float,
    checked_at: datetime,
) -> str | None | RegistrationCapabilityResult:
    """The `user_role` of the user the calling key belongs to, or None when the gateway names
    none (then MALFORMED_RESPONSE, as before), or a finished typed result. The master key and
    a key the gateway does not know as a user key never become capable here."""
    base = base_url.removesuffix("/")
    try:
        status, key_info = _get_json(
            f"{base}{_KEY_INFO_PATH}", policy, headers=headers, timeout=timeout
        )
        info = key_info.get("info") if isinstance(key_info, dict) else None
        user_id = info.get("user_id") if isinstance(info, dict) else None
        if status in (401, 403):
            return RegistrationCapabilityResult(
                RegistrationCapabilityState.FORBIDDEN,
                None,
                "gateway denied the key lookup of the capability-detection probe",
                checked_at,
            )
        if status == 404 or (status == 200 and (type(user_id) is not str or not user_id)):
            # the master key (no key record) or a key with no user: no role can be read
            return None
        if status != 200:
            return RegistrationCapabilityResult(
                RegistrationCapabilityState.UNAVAILABLE,
                None,
                f"gateway returned unexpected status {status} to the key lookup",
                checked_at,
            )
        status, user = _get_json(
            f"{base}{_USER_INFO_PATH}?{urlencode({'user_id': user_id})}",
            policy,
            headers=headers,
            timeout=timeout,
        )
    except OutboundGuardError:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE,
            None,
            "gateway connection failed",
            checked_at,
        )
    except OutboundPolicyError:
        return _destination_denied(checked_at)
    if status in (401, 403):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.FORBIDDEN,
            None,
            "gateway denied the user lookup of the capability-detection probe",
            checked_at,
        )
    if status not in (200, 404):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE,
            None,
            f"gateway returned unexpected status {status} to the user lookup",
            checked_at,
        )
    record = user.get("user_info") if isinstance(user, dict) else None
    if status != 200 or not isinstance(record, dict) or record.get("user_id") != user_id:
        # only the record of exactly the calling key's user counts
        return None
    role = record.get("user_role")
    return role if isinstance(role, str) else None


def detect_registration_capability(
    *,
    base_url: str,
    secret_ref: str,
    secret_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> RegistrationCapabilityResult:
    """Detects whether `secret_ref`'s resolved credential genuinely holds
    gateway management/registration authority, separately from whether it
    is a working inference credential (that dimension is FTF-0203's own
    `validate_connection`, not duplicated here). Never raises for an
    ordinary connectivity/authorization/secret failure -- every such case
    is a real, distinct, sanitized state in the returned result, never a
    fabricated `MANAGEMENT_CAPABLE` (this task's own negative_acceptance)."""
    checked_at = now if now is not None else datetime.now(UTC)

    key, failure_state, detail = _resolve_key(
        secret_ref, secret_config=secret_config, now=checked_at
    )
    if failure_state is not None:
        return RegistrationCapabilityResult(failure_state, None, detail, checked_at)

    headers = {"Authorization": f"Bearer {key}"}
    try:
        response = gateway_fetch(
            f"{base_url.rstrip('/')}{_USER_INFO_PATH}", policy, headers=headers, timeout=timeout
        )
    except (OutboundGuardError, HTTPException):
        # Unlike `connection_validation.py`, this module does not need the
        # fine-grained DNS/TLS/timeout/refused distinction -- FTF-0203
        # already owns that classification for the same connection, and
        # duplicating its enum here would let the two dimensions drift.
        # Every connection-level failure here is uniformly UNAVAILABLE.
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE,
            None,
            "gateway connection failed",
            checked_at,
        )
    except OutboundPolicyError:
        return RegistrationCapabilityResult(
            _at_contract_edge(_InternalOutcome.DESTINATION_DENIED),
            None,
            REFUSED_BY_POLICY_DETAIL,
            checked_at,
        )

    if response.status in (401, 403) or (response.status == 400 and _expired(response.body)):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.FORBIDDEN,
            None,
            "gateway denied the capability-detection probe",
            checked_at,
        )
    if response.status != 200:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.UNAVAILABLE,
            None,
            f"gateway returned unexpected status {response.status}",
            checked_at,
        )

    try:
        payload = json.loads(response.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.MALFORMED_RESPONSE,
            None,
            "gateway response was not valid JSON",
            checked_at,
        )

    observed_role = _extract_observed_role(payload)
    if observed_role is None and _names_no_user(payload):
        # FTF-1201-F1: a real LiteLLM (1.81) answers a self-lookup by an admin user's key with
        # `user_info: null` (it would list every user instead): read the calling key's own user
        # (`/key/info`) and then that user's record (`/user/info?user_id=`)
        looked_up = _role_of_calling_user(
            base_url, policy, headers=headers, timeout=timeout, checked_at=checked_at
        )
        if isinstance(looked_up, RegistrationCapabilityResult):
            return looked_up
        observed_role = looked_up
    if observed_role is None:
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.MALFORMED_RESPONSE,
            None,
            "gateway response carried no recognizable user_role",
            checked_at,
        )

    if observed_role in _MANAGEMENT_CAPABLE_ROLES:
        restricted = _key_reaches_registration(
            base_url,
            policy,
            headers=headers,
            timeout=timeout,
            checked_at=checked_at,
            observed_role=observed_role,
        )
        if restricted is not None:
            return restricted
        return RegistrationCapabilityResult(
            RegistrationCapabilityState.MANAGEMENT_CAPABLE,
            observed_role,
            "credential holds gateway management/registration authority",
            checked_at,
        )
    return RegistrationCapabilityResult(
        RegistrationCapabilityState.INFERENCE_ONLY,
        observed_role,
        "credential is not a proxy_admin identity; no registration authority assumed",
        checked_at,
    )
