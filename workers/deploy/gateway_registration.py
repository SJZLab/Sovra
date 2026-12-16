"""`serving register` / `serving unregister`: a ready deployment as a candidate alias in the
organization's LiteLLM gateway (FTF-1006-P3a).

Registration is a separate step after `serving start` reports ready (the rollout flow calls it in
FTF-1006-F3). A gateway outage never fails serving: registration only ever writes its own binding
row, and every outcome is typed and recorded -- `registered` only when the gateway itself reads the
registration back; otherwise `blocked` or `failed` with a code, never success.

Order of a registration, each refusal recorded on the binding row:
1. the deployment is `ready`, and the connection is active (refused without a row otherwise:
   there is nothing to bind);
2. a `registering` binding is written for the deployment's RECORDED endpoint (the only engine
   endpoint ever registered; an unspecified bind address is `engine_endpoint_not_routable`);
3. the deployment is local (a BYOC engine key lives in the operator's cluster Secret, which the
   controller cannot read: `engine_key_not_readable_by_controller`, follow-up FTF-1006-F2) and has
   its own engine key (`engine_key_not_per_deployment`);
4. the connection has a management binding (`management_binding_missing`) and the gateway reports
   that key MANAGEMENT_CAPABLE (FTF-1201's check, before any write: an inference-only key is
   refused here, `management_key_not_capable`);
5. the engine answers its model list with the deployment's key (the served model's name);
6. `POST /model/new` with the engine key, then `GET /model/info` reads it back
   (`packages.litellm_client.gateway_model_registration`).

The engine key and the management key are resolved from OpenBao for the call and dropped: they
are never printed, logged, stored on a row or returned. Unregister (`serving unregister`, and
`serving stop` best effort) deletes the gateway's model for each live binding and records
`unregistered` or `unregister_failed`.

Gateway to engine is plain http on the operator's network (threat notes:
packages/litellm_client/README.md).
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

__all__ = ["RegistrationOutcome", "register", "served_model_name", "unregister"]

LOCAL_PROVIDER: Final = "local_nvidia"
_CAPABILITY_CODES: Final = {
    "inference_only": "management_key_not_capable",
    "malformed_response": "management_key_not_capable",
    "forbidden": "management_key_refused",
    "unavailable": "gateway_unavailable",
}


@dataclass(frozen=True)
class RegistrationOutcome:
    """The command's answer: never a key, never an endpoint credential."""

    status: str  # REGISTERED | UNREGISTERED | BLOCKED | FAILED
    code: str | None = None
    binding_id: str | None = None
    alias: str | None = None
    gateway_model_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("REGISTERED", "UNREGISTERED")

    def to_dict(self) -> dict[str, object]:
        body: dict[str, object] = {"status": self.status}
        for name in ("code", "binding_id", "alias", "gateway_model_id"):
            value = getattr(self, name)
            if value is not None:
                body[name] = value
        return body


class RegistrationStore(Protocol):
    def deployment(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Any: ...

    def connection(self, connection_id: uuid.UUID) -> Any: ...

    def begin(self, **fields: Any) -> uuid.UUID: ...

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None: ...

    def live(self, deployment_id: uuid.UUID) -> list[Any]: ...


def _routable(endpoint: str) -> bool:
    host = endpoint.rsplit(":", 1)[0].strip("[]")
    try:
        return not ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return bool(host)


def served_model_name(endpoint: str, engine_key: str) -> str | None:
    """The base model the engine serves (`GET /v1/models` with the deployment's key, on its
    recorded endpoint; the engine's own answer, never configuration text). Uses the serving
    controller's own engine transport (the readiness probe's)."""
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import _http, _json

    status, body = _http(
        "GET", f"http://{endpoint}/v1/models", headers={"Authorization": f"Bearer {engine_key}"}
    )
    document = _json(body) if status == 200 else None
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, list):
        return None
    bases = [
        entry.get("id")
        for entry in data
        if isinstance(entry, dict) and entry.get("parent") is None and type(entry.get("id")) is str
    ]
    return bases[0] if len(bases) == 1 else None


def register(
    *,
    store: RegistrationStore,
    resolve: Callable[[str], str],
    detect: Callable[[str, str], str],
    gateway_register: Callable[..., Any],
    engine_models: Callable[[str, str], str | None] = served_model_name,
    project_id: uuid.UUID,
    deployment_id: uuid.UUID,
    connection_id: uuid.UUID,
    alias: str,
) -> RegistrationOutcome:
    """`detect(base_url, management_ref)` is the FTF-1201 state's value; `gateway_register` is
    `register_model`'s keyword signature without the policy (bound by the caller)."""
    deployment = store.deployment(project_id, deployment_id)
    if deployment.state != "ready":
        return RegistrationOutcome("BLOCKED", "deployment_not_ready")
    connection = store.connection(connection_id)
    if connection.status != "active":
        return RegistrationOutcome("BLOCKED", "connection_not_active")
    binding = store.begin(
        project_id=project_id,
        deployment_id=deployment_id,
        connection_id=connection_id,
        alias=alias,
        engine_endpoint=deployment.endpoint,
    )
    model_id = f"sovra-{binding}"

    def refused(status: str, code: str) -> RegistrationOutcome:
        store.finish(binding, observed="registering", state=status.lower(), failure_code=code)
        return RegistrationOutcome(status, code, str(binding), alias)

    if deployment.serving_provider != LOCAL_PROVIDER:
        return refused("BLOCKED", "engine_key_not_readable_by_controller")
    if not deployment.engine_key_ref:
        return refused("BLOCKED", "engine_key_not_per_deployment")
    if not _routable(deployment.endpoint):
        return refused("BLOCKED", "engine_endpoint_not_routable")
    if not connection.management_secret_ref:
        return refused("BLOCKED", "management_binding_missing")
    capability = detect(connection.base_url, connection.management_secret_ref)
    if capability != "management_capable":
        return refused("BLOCKED", _CAPABILITY_CODES.get(capability, "management_key_unavailable"))
    try:
        engine_key = resolve(deployment.engine_key_ref)
        management_key = resolve(connection.management_secret_ref)
    except Exception:  # noqa: BLE001 -- a secret backend failure is typed, never shown
        return refused("BLOCKED", "secret_unavailable")
    served = engine_models(deployment.endpoint, engine_key)
    if served is None:
        return refused("BLOCKED", "engine_unreachable")
    answer = gateway_register(
        base_url=connection.base_url,
        management_key=management_key,
        alias=alias,
        gateway_model_id=model_id,
        served_model_name=served,
        api_base=f"http://{deployment.endpoint}/v1",
        engine_key=engine_key,
    )
    del engine_key, management_key
    if answer.state != "registered":
        # only the gateway client's typed answers are recorded as given; anything else is a
        # failure with a code, never a state taken from the answer
        if answer.state == "blocked" and answer.code:
            return refused("BLOCKED", answer.code)
        return refused("FAILED", answer.code or "gateway_registration_failed")
    store.finish(binding, observed="registering", state="registered", gateway_model_id=model_id)
    return RegistrationOutcome("REGISTERED", None, str(binding), alias, model_id)


def unregister(
    *,
    store: RegistrationStore,
    resolve: Callable[[str], str],
    gateway_unregister: Callable[..., Any],
    deployment_id: uuid.UUID,
) -> list[RegistrationOutcome]:
    """Best effort: every live binding of the deployment is deleted from its gateway and its
    outcome recorded; a failure never stops the others."""
    outcomes = []
    for binding in store.live(deployment_id):
        connection = store.connection(binding.connection_id)
        answer: Any = None
        if connection.management_secret_ref:
            try:
                management_key = resolve(connection.management_secret_ref)
            except Exception:  # noqa: BLE001 -- recorded as unregister_failed
                management_key = None
            if management_key is not None:
                answer = gateway_unregister(
                    base_url=connection.base_url,
                    management_key=management_key,
                    gateway_model_id=binding.gateway_model_id,
                )
                del management_key
        if answer is not None and answer.state == "unregistered":
            store.finish(binding.id, observed=binding.state, state="unregistered")
            outcomes.append(RegistrationOutcome("UNREGISTERED", None, str(binding.id)))
        else:
            code = answer.code if answer is not None else "gateway_unregister_failed"
            store.finish(
                binding.id, observed=binding.state, state="unregister_failed", failure_code=code
            )
            outcomes.append(RegistrationOutcome("FAILED", code, str(binding.id)))
    return outcomes
