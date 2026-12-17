"""Model registration in the organization's existing LiteLLM gateway (FTF-1006-P3a).

The Factory never deploys or replaces the gateway (CLAUDE.md: LiteLLM is reused as is). It asks
the gateway's own model-management API, with the connection's MANAGEMENT key (a proxy_admin
user's key, FTF-1201-F1), to route an alias to one served deployment:

    GET  /model/info                                       -- FTF-1006-P3b: before any write,
                                                              the alias must be in no entry
    POST /model/new    {"model_name": <alias>,
                        "litellm_params": {"model": "openai/<served model name>",
                                           "api_base": <engine api base>, "api_key": <engine key>},
                        "model_info": {"id": <gateway model id>}}
    GET  /model/info?litellm_model_id=<gateway model id>   -- the registration is read back
    POST /model/delete {"id": <gateway model id>}
    GET  /model/info                                       -- a removal is verified: the id is
                                                              in no entry of the gateway's list

FTF-1006-P3b: registration first reads the gateway's model list and refuses an alias the gateway
already serves (`blocked` `gateway_alias_in_use`, nothing written): the gateway balances an alias
over every model that shares it, so a second model would take a share of another's traffic. A list
that cannot be read is never taken as free (`failed` `gateway_alias_unverified`). Two
registrations of one alias racing between the read and the write are not excluded here (the
binding table's live-alias index excludes them per connection only).

`remove_model` is the verified removal used whenever registration takes back a
model it added (an unconfirmed read-back, a failed tool-call probe): `unregistered` only when the
gateway's own model list no longer holds the id; a refused or unreachable delete, or an id still
listed, is `failed` `gateway_model_residue` (Law 17: a model left behind is recorded, never
reported clean). `gateway_http` is the probe's transport: the same `gateway_fetch` under the
connection's policy, shaped as the tool-call check's `http` callable.

Every call goes through `gateway_fetch` under the caller's `ConnectionPolicy` (no redirects, a
bounded body). The engine key travels only in the registration body, the management key only in
the Authorization header; neither is logged, returned or part of any detail. Each answer is a
typed `GatewayAnswer`: `registered` only after the gateway itself reports the alias, the id and
the api base it was given; a gateway that refuses the management key is `blocked`, one that cannot
be reached or is not allowed by policy is `blocked`, and anything else is `failed` -- never
success (Law 17).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from typing import Final
from urllib.parse import urlencode

from packages.litellm_client.gateway_transport import gateway_fetch
from packages.security.outbound_guard import OutboundGuardError, OutboundPolicyError
from packages.security.url_policy import ConnectionPolicy

__all__ = [
    "GatewayAnswer",
    "gateway_http",
    "model_listed",
    "register_model",
    "registration_body",
    "remove_model",
    "unregister_model",
]

_NEW: Final = "/model/new"
_INFO: Final = "/model/info"
_DELETE: Final = "/model/delete"
_TIMEOUT_S: Final = 15.0
# one probe request goes through the gateway to the engine and back (a model generates)
PROBE_TIMEOUT_S: Final = 120.0

# typed outcome codes (the binding's failure_code)
MANAGEMENT_KEY_REFUSED: Final = "management_key_refused"
GATEWAY_UNAVAILABLE: Final = "gateway_unavailable"
GATEWAY_DESTINATION_DENIED: Final = "gateway_destination_denied"
REGISTRATION_FAILED: Final = "gateway_registration_failed"
REGISTRATION_UNVERIFIED: Final = "gateway_registration_unverified"
UNREGISTER_FAILED: Final = "gateway_unregister_failed"
MODEL_RESIDUE: Final = "gateway_model_residue"
ALIAS_IN_USE: Final = "gateway_alias_in_use"
ALIAS_UNVERIFIED: Final = "gateway_alias_unverified"


@dataclass(frozen=True)
class GatewayAnswer:
    """`state` is `registered` / `unregistered` (the gateway confirmed it), `blocked` or
    `failed`; `code` is set exactly when it is not confirmed."""

    state: str
    code: str | None = None


def registration_body(
    *, alias: str, gateway_model_id: str, served_model_name: str, api_base: str, engine_key: str
) -> dict[str, object]:
    return {
        "model_name": alias,
        "litellm_params": {
            "model": f"openai/{served_model_name}",
            "api_base": api_base,
            "api_key": engine_key,
        },
        "model_info": {"id": gateway_model_id},
    }


def _call(
    base_url: str,
    path: str,
    policy: ConnectionPolicy,
    management_key: str,
    body: dict[str, object] | None = None,
) -> tuple[int, object]:
    response = gateway_fetch(
        f"{base_url.removesuffix('/')}{path}",
        policy,
        method="GET" if body is None else "POST",
        headers={
            "Authorization": f"Bearer {management_key}",
            "Content-Type": "application/json",
        },
        body=None if body is None else json.dumps(body).encode("utf-8"),
        timeout=_TIMEOUT_S,
    )
    try:
        parsed: object = json.loads(response.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = None
    return response.status, parsed


def _confirmed(
    info: object, *, alias: str, gateway_model_id: str, served_model_name: str, api_base: str
) -> bool:
    """The gateway's own record of this id names this alias, model and api base."""
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return False
    entry = data[0]
    params = entry.get("litellm_params")
    model_info = entry.get("model_info")
    return (
        entry.get("model_name") == alias
        and isinstance(model_info, dict)
        and model_info.get("id") == gateway_model_id
        and isinstance(params, dict)
        and params.get("model") == f"openai/{served_model_name}"
        and params.get("api_base") == api_base
    )


def register_model(
    *,
    base_url: str,
    management_key: str,
    policy: ConnectionPolicy,
    alias: str,
    gateway_model_id: str,
    served_model_name: str,
    api_base: str,
    engine_key: str,
) -> GatewayAnswer:
    body = registration_body(
        alias=alias,
        gateway_model_id=gateway_model_id,
        served_model_name=served_model_name,
        api_base=api_base,
        engine_key=engine_key,
    )
    try:
        status, listing = _call(base_url, _INFO, policy, management_key)
    except OutboundPolicyError:
        return GatewayAnswer("blocked", GATEWAY_DESTINATION_DENIED)
    except (OutboundGuardError, HTTPException):
        return GatewayAnswer("blocked", GATEWAY_UNAVAILABLE)
    if status in (401, 403):
        return GatewayAnswer("blocked", MANAGEMENT_KEY_REFUSED)
    served = _aliases(listing) if status == 200 else None
    if served is None:
        return GatewayAnswer("failed", ALIAS_UNVERIFIED)
    if alias in served:
        return GatewayAnswer("blocked", ALIAS_IN_USE)
    try:
        status, _ = _call(base_url, _NEW, policy, management_key, body)
    except OutboundPolicyError:
        return GatewayAnswer("blocked", GATEWAY_DESTINATION_DENIED)
    except (OutboundGuardError, HTTPException):  # a dropped connection is an outage
        return GatewayAnswer("blocked", GATEWAY_UNAVAILABLE)
    if status in (401, 403):
        return GatewayAnswer("blocked", MANAGEMENT_KEY_REFUSED)
    if status != 200:
        return GatewayAnswer("failed", REGISTRATION_FAILED)
    answer = GatewayAnswer("failed", REGISTRATION_UNVERIFIED)
    try:
        query = urlencode({"litellm_model_id": gateway_model_id})
        status, info = _call(base_url, f"{_INFO}?{query}", policy, management_key)
        if status == 200 and _confirmed(
            info,
            alias=alias,
            gateway_model_id=gateway_model_id,
            served_model_name=served_model_name,
            api_base=api_base,
        ):
            return GatewayAnswer("registered")
    except OutboundPolicyError:
        answer = GatewayAnswer("blocked", GATEWAY_DESTINATION_DENIED)
    except (OutboundGuardError, HTTPException):
        answer = GatewayAnswer("blocked", GATEWAY_UNAVAILABLE)
    # the gateway accepted the model but did not read it back as given: remove it again, so no
    # unconfirmed route stays behind the alias; a removal that is not verified is the residue
    removed = remove_model(
        base_url=base_url,
        management_key=management_key,
        policy=policy,
        gateway_model_id=gateway_model_id,
    )
    return answer if removed.state == "unregistered" else removed


def _aliases(info: object) -> set[str] | None:
    """The model names (aliases) of the gateway's model list; None when it is not a list of
    entries that each name one."""
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, list):
        return None
    names = set()
    for entry in data:
        name = entry.get("model_name") if isinstance(entry, dict) else None
        if not isinstance(name, str):
            return None
        names.add(name)
    return names


def _listed(info: object, gateway_model_id: str) -> bool | None:
    """Whether the gateway's model list holds this id; None when the answer is not a list."""
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, list):
        return None
    for entry in data:
        model_info = entry.get("model_info") if isinstance(entry, dict) else None
        if not isinstance(model_info, dict):
            return None
        if model_info.get("id") == gateway_model_id:
            return True
    return False


def remove_model(
    *, base_url: str, management_key: str, policy: ConnectionPolicy, gateway_model_id: str
) -> GatewayAnswer:
    """Delete the gateway model, then read the gateway's model list: `unregistered` only when the
    id is gone; anything else is `failed` `gateway_model_residue`."""
    deleted = unregister_model(
        base_url=base_url,
        management_key=management_key,
        policy=policy,
        gateway_model_id=gateway_model_id,
    )
    if deleted.state != "unregistered":
        return GatewayAnswer("failed", MODEL_RESIDUE)
    try:
        status, info = _call(base_url, _INFO, policy, management_key)
    except (OutboundPolicyError, OutboundGuardError, HTTPException):
        return GatewayAnswer("failed", MODEL_RESIDUE)
    if status == 200 and _listed(info, gateway_model_id) is False:
        return GatewayAnswer("unregistered")
    return GatewayAnswer("failed", MODEL_RESIDUE)


def model_listed(
    *, base_url: str, management_key: str, policy: ConnectionPolicy, gateway_model_id: str
) -> bool | None:
    """FTF-1006-P3a-F1: whether the gateway's own model list holds this id (`GET /model/info`);
    None when the list cannot be read. Read-only: `serving reconcile` asks before it deletes, so a
    second run on a removed model deletes nothing."""
    try:
        status, info = _call(base_url, _INFO, policy, management_key)
    except (OutboundPolicyError, OutboundGuardError, HTTPException):
        return None
    return _listed(info, gateway_model_id) if status == 200 else None


def gateway_http(policy: ConnectionPolicy) -> Callable[..., tuple[int, bytes]]:
    """The tool-call check's `http(method, url, headers=, body=)` over `gateway_fetch` under
    `policy`. A call that cannot be made answers status 0 (the check's request then fails)."""

    def http(
        method: str, url: str, *, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, bytes]:
        try:
            response = gateway_fetch(
                url, policy, method=method, headers=headers, body=body, timeout=PROBE_TIMEOUT_S
            )
        except (OutboundPolicyError, OutboundGuardError, HTTPException):
            return 0, b""
        return response.status, response.body

    return http


def unregister_model(
    *, base_url: str, management_key: str, policy: ConnectionPolicy, gateway_model_id: str
) -> GatewayAnswer:
    try:
        status, _ = _call(base_url, _DELETE, policy, management_key, {"id": gateway_model_id})
    except (OutboundPolicyError, OutboundGuardError, HTTPException):
        return GatewayAnswer("failed", UNREGISTER_FAILED)
    if status == 200:
        return GatewayAnswer("unregistered")
    return GatewayAnswer("failed", UNREGISTER_FAILED)
