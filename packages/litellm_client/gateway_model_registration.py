"""Model registration in the organization's existing LiteLLM gateway (FTF-1006-P3a).

The Factory never deploys or replaces the gateway (CLAUDE.md: LiteLLM is reused as is). It asks
the gateway's own model-management API, with the connection's MANAGEMENT key (a proxy_admin
user's key, FTF-1201-F1), to route an alias to one served deployment:

    POST /model/new    {"model_name": <alias>,
                        "litellm_params": {"model": "openai/<served model name>",
                                           "api_base": <engine api base>, "api_key": <engine key>},
                        "model_info": {"id": <gateway model id>}}
    GET  /model/info?litellm_model_id=<gateway model id>   -- the registration is read back
    POST /model/delete {"id": <gateway model id>}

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
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

from packages.litellm_client.gateway_transport import gateway_fetch
from packages.security.outbound_guard import OutboundGuardError, OutboundPolicyError
from packages.security.url_policy import ConnectionPolicy

__all__ = [
    "GatewayAnswer",
    "register_model",
    "registration_body",
    "unregister_model",
]

_NEW: Final = "/model/new"
_INFO: Final = "/model/info"
_DELETE: Final = "/model/delete"
_TIMEOUT_S: Final = 15.0

# typed outcome codes (the binding's failure_code)
MANAGEMENT_KEY_REFUSED: Final = "management_key_refused"
GATEWAY_UNAVAILABLE: Final = "gateway_unavailable"
GATEWAY_DESTINATION_DENIED: Final = "gateway_destination_denied"
REGISTRATION_FAILED: Final = "gateway_registration_failed"
REGISTRATION_UNVERIFIED: Final = "gateway_registration_unverified"
UNREGISTER_FAILED: Final = "gateway_unregister_failed"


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
        status, _ = _call(base_url, _NEW, policy, management_key, body)
    except OutboundPolicyError:
        return GatewayAnswer("blocked", GATEWAY_DESTINATION_DENIED)
    except OutboundGuardError:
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
    except OutboundGuardError:
        answer = GatewayAnswer("blocked", GATEWAY_UNAVAILABLE)
    # the gateway accepted the model but did not read it back as given: remove it again (best
    # effort), so no unconfirmed route stays behind the alias
    unregister_model(
        base_url=base_url,
        management_key=management_key,
        policy=policy,
        gateway_model_id=gateway_model_id,
    )
    return answer


def unregister_model(
    *, base_url: str, management_key: str, policy: ConnectionPolicy, gateway_model_id: str
) -> GatewayAnswer:
    try:
        status, _ = _call(base_url, _DELETE, policy, management_key, {"id": gateway_model_id})
    except (OutboundPolicyError, OutboundGuardError):
        return GatewayAnswer("failed", UNREGISTER_FAILED)
    if status == 200:
        return GatewayAnswer("unregistered")
    return GatewayAnswer("failed", UNREGISTER_FAILED)
