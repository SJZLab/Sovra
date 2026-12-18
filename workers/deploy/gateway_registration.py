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
   (`packages.litellm_client.gateway_model_registration`);
7. FTF-1006-P3b: when the deployment serves tool calls (`tool_calls_of`, read before any write;
   FTF-1006-P2b-A1: from the parser the deployment was compiled with, never its version's record;
   anything but exactly `not_served` is probed), one tool-call round trip
   THROUGH THE GATEWAY must pass (`ToolCallCompatibility.check_gateway`: an AUTO call, a forced
   call and the tool result, tagged as the registration probe). It is addressed to the gateway
   model id just registered, not to the alias: the gateway balances an alias over every model that
   shares it, so a probe on the alias could be answered by another model. The probe sends no
   `max_tokens`: the deployment's serving front injects its own output cap, which holds for every
   configuration (a fixed value above a lower cap would be refused). A probe that cannot run
   at all is a failed probe (`tool_call_probe_error`). Otherwise the gateway model is removed
   again and the removal verified against the gateway's own model list: `failed`
   `gateway_tool_call_unverified` (the probe's code is the outcome's `cause`), or `failed`
   `gateway_model_residue` with the gateway model id kept on the row when the model could not be
   shown gone. A deployment compiled without tool calls is registered without the probe and says
   `tool_calls: not_served`.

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
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Final, Protocol

__all__ = [
    "RECONCILE_GRACE_S",
    "RegistrationOutcome",
    "reconcile",
    "register",
    "served_model_name",
    "unregister",
]

LOCAL_PROVIDER: Final = "local_nvidia"
_CAPABILITY_CODES: Final = {
    "inference_only": "management_key_not_capable",
    "malformed_response": "management_key_not_capable",
    "forbidden": "management_key_refused",
    "unavailable": "gateway_unavailable",
}
TOOL_CALL_UNVERIFIED: Final = "gateway_tool_call_unverified"
MODEL_RESIDUE: Final = "gateway_model_residue"
NOT_SERVED: Final = "not_served"
# FTF-1006-P3a-F1: `serving reconcile` leaves a `registering` binding younger than this alone (by
# the database clock), so it can never race a registration still running. FTF-1006-P3a-F2: the
# margin over `worst_case_register_s()` is pinned by a test (at least 300 s), and a reconcile that
# does meet a late registration claims the row first, so the registration backs out its own model.
RECONCILE_GRACE_S: Final = 900.0
INTERRUPTED: Final = "gateway_registration_interrupted"
# A registration's bounded steps: the gateway's probe requests (each PROBE_TIMEOUT_S) and its other
# HTTP calls (each the gateway client's per-call timeout): the capability check, the engine's model
# list, the alias list, the write, the read-back, the list re-read, and on a failed probe the
# removal and its verifying list read.
REGISTER_PROBE_REQUESTS: Final = 3
REGISTER_OTHER_CALLS: Final = 8
RESIDUE_REMAINS: Final = "gateway_alias_binding.residue_remains"
RESIDUE_CLEARED: Final = "gateway_alias_binding.residue_cleared"
# FTF-1006-P3a-F2 (row lock): a reconcile holds the binding row's lock from its gateway list to its
# residue audit; a registration's `residue_remains` takes the same lock first, so the two audits
# never land out of order. The holder's gateway calls (the list, the delete and the verifying list)
# are each bounded by the client's per-call timeout; the server ends a holder idle longer than
# `reconcile_hold_s()`, and a waiter waits `lock_wait_s()`, always longer than any hold.
RECONCILE_GATEWAY_CALLS: Final = 3
HOLD_MARGIN_S: Final = 15.0
WAIT_MARGIN_S: Final = 30.0


def worst_case_register_s() -> float:
    """The longest a registration can run, from the gateway client's own timeouts."""
    from packages.litellm_client.gateway_model_registration import (
        _TIMEOUT_S,
        PROBE_TIMEOUT_S,
    )

    return REGISTER_PROBE_REQUESTS * PROBE_TIMEOUT_S + REGISTER_OTHER_CALLS * _TIMEOUT_S


def reconcile_hold_s() -> float:
    """The longest a reconcile may hold the binding row's lock (its gateway calls, plus margin)."""
    from packages.litellm_client.gateway_model_registration import _TIMEOUT_S

    return RECONCILE_GATEWAY_CALLS * _TIMEOUT_S + HOLD_MARGIN_S


def lock_wait_s() -> float:
    """How long a writer waits for the binding row's lock: longer than any holder may keep it, so a
    registration's `residue_remains` is never refused while a reconcile is still deciding."""
    return reconcile_hold_s() + WAIT_MARGIN_S


def _held(store: Any, binding_id: uuid.UUID) -> AbstractContextManager[Any]:
    return store.locked(binding_id, wait_s=lock_wait_s(), hold_s=reconcile_hold_s())


def _lost_race(exc: Exception) -> bool:
    """The store's conditional finish found the row already moved by another process."""
    return getattr(exc, "code", None) == "state_changed"


@dataclass(frozen=True)
class RegistrationOutcome:
    """The command's answer: never a key, never an endpoint credential."""

    status: str  # REGISTERED | UNREGISTERED | BLOCKED | FAILED | RECONCILED | CLEARED
    code: str | None = None
    binding_id: str | None = None
    alias: str | None = None
    gateway_model_id: str | None = None
    tool_calls: str | None = None  # "verified" | "not_served" (FTF-1006-P3b)
    cause: str | None = None  # the failed probe's code (content-free)

    @property
    def ok(self) -> bool:
        return self.status in ("REGISTERED", "UNREGISTERED", "RECONCILED", "CLEARED")

    def to_dict(self) -> dict[str, object]:
        body: dict[str, object] = {"status": self.status}
        for name in ("code", "binding_id", "alias", "gateway_model_id", "tool_calls", "cause"):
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

    def tool_calls(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> str: ...

    def residues(self, deployment_id: uuid.UUID) -> list[uuid.UUID]: ...

    def binding(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> Any: ...

    def audit(self, binding_id: uuid.UUID, action: str) -> None: ...

    def locked(
        self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float
    ) -> AbstractContextManager[Any]: ...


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
    gateway_probe: Callable[[str, str, str], Any],
    gateway_remove: Callable[..., Any],
    engine_models: Callable[[str, str], str | None] = served_model_name,
    project_id: uuid.UUID,
    deployment_id: uuid.UUID,
    connection_id: uuid.UUID,
    alias: str,
) -> RegistrationOutcome:
    """`detect(base_url, management_ref)` is the FTF-1201 state's value; `gateway_register` and
    `gateway_remove` are `register_model`'s and `remove_model`'s keyword signatures without the
    policy, `gateway_probe(base_url, alias, management_key)` is `check_gateway` over the
    connection's policy (all bound by the caller)."""
    deployment = store.deployment(project_id, deployment_id)
    if deployment.state != "ready":
        return RegistrationOutcome("BLOCKED", "deployment_not_ready")
    connection = store.connection(connection_id)
    if connection.status != "active":
        return RegistrationOutcome("BLOCKED", "connection_not_active")
    # read before any write: a store that cannot answer leaves no row and no gateway model
    # FTF-1006-P2b-A1: the deployment's own compiled parser, never its version's record
    tool_calls = store.tool_calls(project_id, deployment_id)
    binding = store.begin(
        project_id=project_id,
        deployment_id=deployment_id,
        connection_id=connection_id,
        alias=alias,
        engine_endpoint=deployment.endpoint,
    )
    model_id = f"sovra-{binding}"

    def refused(status: str, code: str, cause: str | None = None) -> RegistrationOutcome:
        try:
            if code == MODEL_RESIDUE:
                # the gateway may still hold the model: the row keeps its id
                store.finish(
                    binding,
                    observed="registering",
                    state="failed",
                    failure_code=code,
                    gateway_model_id=model_id,
                )
                return RegistrationOutcome(
                    "FAILED", code, str(binding), alias, model_id, cause=cause
                )
            store.finish(binding, observed="registering", state=status.lower(), failure_code=code)
        except Exception as exc:
            if not _lost_race(exc):
                raise
            # FTF-1006-P3a-F2: a reconcile claimed the row (interrupted); the row stays pending
            # until a removal shows its model gone. A known residue keeps its code and model id,
            # and is audited as remaining: the reconcile may already have shown the row cleared
            # (it listed before this registration wrote its model), and a model left behind must
            # stay pending so unregister, stop and reconcile retry it (Law 17).
            if code == MODEL_RESIDUE:
                with _held(store, binding) as held:
                    held.audit(RESIDUE_REMAINS)
                return RegistrationOutcome(
                    "FAILED", MODEL_RESIDUE, str(binding), alias, model_id, cause=cause
                )
            return RegistrationOutcome("FAILED", INTERRUPTED, str(binding), alias, cause=cause)
        return RegistrationOutcome(status, code, str(binding), alias, cause=cause)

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
    del engine_key
    if answer.state != "registered":
        del management_key
        # only the gateway client's typed answers are recorded as given; anything else is a
        # failure with a code, never a state taken from the answer
        if answer.state == "blocked" and answer.code:
            return refused("BLOCKED", answer.code)
        return refused("FAILED", answer.code or "gateway_registration_failed")
    if tool_calls != NOT_SERVED:
        # the probe is addressed to the gateway model just registered, never to the alias: the
        # gateway balances an alias over every model that shares it, so only the model id is
        # sure to reach this deployment
        try:
            report = gateway_probe(connection.base_url, model_id, management_key)
            ok, cause = report.ok is True, str(report.code)
        except Exception:  # noqa: BLE001 -- a probe that cannot run is a failed probe
            ok, cause = False, "tool_call_probe_error"
        if not ok:
            removed = gateway_remove(
                base_url=connection.base_url,
                management_key=management_key,
                gateway_model_id=model_id,
            )
            del management_key
            code = TOOL_CALL_UNVERIFIED if removed.state == "unregistered" else MODEL_RESIDUE
            return refused("FAILED", code, cause=cause)
    lost = False
    try:
        store.finish(binding, observed="registering", state="registered", gateway_model_id=model_id)
    except Exception as exc:
        if not _lost_race(exc):
            raise
        lost = True
    if lost:
        # FTF-1006-P3a-F2: a reconcile claimed this row while the registration ran past the grace
        # period. The row is no longer this registration's, so its model must not stay behind.
        removed = gateway_remove(
            base_url=connection.base_url,
            management_key=management_key,
            gateway_model_id=model_id,
        )
        del management_key
        if removed.state == "unregistered":
            return RegistrationOutcome("FAILED", INTERRUPTED, str(binding), alias, model_id)
        # The claim may have come from a reconcile that listed the gateway before this model was
        # written and already recorded `residue_cleared`. The model is live, so the row must be
        # pending again: a later `residue_remains` makes unregister, stop and reconcile retry it
        # instead of leaving a hidden residue (Law 17). It is written under the row lock and
        # stamped by the clock at the write (FTF-1006-P3a-F3), so it sorts after the audit of any
        # reconcile that held the row first, even one whose transaction began later.
        with _held(store, binding) as held:
            held.audit(RESIDUE_REMAINS)
        return RegistrationOutcome("FAILED", MODEL_RESIDUE, str(binding), alias, model_id)
    del management_key
    return RegistrationOutcome(
        "REGISTERED",
        None,
        str(binding),
        alias,
        model_id,
        tool_calls=NOT_SERVED if tool_calls == NOT_SERVED else "verified",
    )


def unregister(
    *,
    store: RegistrationStore,
    resolve: Callable[[str], str],
    gateway_unregister: Callable[..., Any],
    gateway_remove: Callable[..., Any],
    gateway_listed: Callable[..., bool | None],
    deployment_id: uuid.UUID,
) -> list[RegistrationOutcome]:
    """Best effort: every live binding of the deployment is deleted from its gateway and its
    outcome recorded; a failure never stops the others. FTF-1006-P3a-F1: each residue binding (a
    gateway model that could not be shown gone) is then retried as `reconcile` does (audit only;
    CLEARED once the gateway's list no longer holds it)."""
    outcomes = []
    for binding in store.live(deployment_id):
        connection = store.connection(binding.connection_id)
        answer: Any = None
        absent = False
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
                if answer.state != "unregistered":
                    # FTF-1006-P3a-F2 (ADV-1): a concurrent unregister (stop and the ending start)
                    # may have deleted it first. Only a list the gateway answered and that parsed
                    # (False) shows it gone; an error or an unreadable list (None) stays unknown.
                    absent = (
                        gateway_listed(
                            base_url=connection.base_url,
                            management_key=management_key,
                            gateway_model_id=binding.gateway_model_id,
                        )
                        is False
                    )
                del management_key
        gone = answer is not None and (answer.state == "unregistered" or absent)
        code = None if gone else (answer.code if answer is not None else None)
        code = code or (None if gone else "gateway_unregister_failed")
        try:
            if gone:
                store.finish(binding.id, observed=binding.state, state="unregistered")
            else:
                store.finish(
                    binding.id, observed=binding.state, state="unregister_failed", failure_code=code
                )
        except Exception as exc:
            if not _lost_race(exc):
                raise
            # another process finished the row first: report what the row now says
            now = store.binding(deployment_id, binding.id)
            if now is not None and now.state == "unregistered":
                outcomes.append(RegistrationOutcome("UNREGISTERED", None, str(binding.id)))
            else:
                outcomes.append(
                    RegistrationOutcome("FAILED", "binding_state_changed", str(binding.id))
                )
            continue
        if gone:
            outcomes.append(RegistrationOutcome("UNREGISTERED", None, str(binding.id)))
        else:
            outcomes.append(RegistrationOutcome("FAILED", code, str(binding.id)))
    for residue in store.residues(deployment_id):
        outcomes.append(
            reconcile(
                store=store,
                resolve=resolve,
                gateway_remove=gateway_remove,
                gateway_listed=gateway_listed,
                deployment_id=deployment_id,
                binding_id=residue,
            )
        )
    return outcomes


def reconcile(
    *,
    store: Any,
    resolve: Callable[[str], str],
    gateway_remove: Callable[..., Any],
    gateway_listed: Callable[..., bool | None],
    deployment_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> RegistrationOutcome:
    """`serving reconcile` (FTF-1006-P3a-F1): one binding of the deployment, by its recorded state.

    - `registering` younger than RECONCILE_GRACE_S: BLOCKED `binding_within_grace`, nothing touched.
    - `registering` older: the registration was interrupted (its process ended, or it outlived the
      grace period). FTF-1006-P3a-F2: the row is claimed first (`failed`
      `gateway_registration_interrupted`, conditional; a registration that finished meanwhile wins
      and the answer is BLOCKED `binding_not_pending`), then its gateway model (`sovra-<binding>`)
      is removed with the verified removal: RECONCILED when shown gone, FAILED residue with a
      `residue_remains` audit when not; either way it is shown gone only with a `residue_cleared`
      audit.
    - a pending residue (`failed` `gateway_model_residue` or interrupted, until a `residue_cleared`
      audit; `failed` is final, so audit only): when the gateway lists
      the model it is removed again; CLEARED once the gateway's list no longer holds it (a model
      already gone is not deleted again), with a `residue_cleared` audit, after which the residue
      is no longer pending; FAILED residue while it is held or the list cannot be read.
    - a residue already cleared: CLEARED; an interrupted row already cleared: RECONCILED; nothing
      touched. A claimed row whose reconcile failed before its model was shown gone is still
      pending, so the next run retries it.
    - any other state: BLOCKED `binding_not_pending`.
    A second run on a finished binding gives the same answer and changes nothing.
    """
    binding = store.binding(deployment_id, binding_id)
    if binding is None:
        return RegistrationOutcome("BLOCKED", "binding_not_found")
    model_id = f"sovra-{binding.id}"
    gateway_model_id = binding.gateway_model_id or model_id
    failed = binding.state == "failed" and binding.failure_code in (INTERRUPTED, MODEL_RESIDUE)
    # FTF-1006-P3a-F2 (ADV-3): a residue is pending until a `residue_cleared` audit follows it
    residue = failed and binding.id in store.residues(deployment_id)
    if failed and not residue:
        # already settled: `failed` holds exactly one of the two codes, so a table, not a match
        settled = {
            INTERRUPTED: RegistrationOutcome("RECONCILED", INTERRUPTED, str(binding.id)),
            MODEL_RESIDUE: RegistrationOutcome(
                "CLEARED", MODEL_RESIDUE, str(binding.id), None, gateway_model_id
            ),
        }
        return settled[binding.failure_code]
    if not residue and binding.state != "registering":
        return RegistrationOutcome("BLOCKED", "binding_not_pending", str(binding.id))
    if not residue and binding.age_s < RECONCILE_GRACE_S:
        return RegistrationOutcome("BLOCKED", "binding_within_grace", str(binding.id))
    if not residue:
        # FTF-1006-P3a-F2 (ADV-2): claim the row before touching the gateway. A registration that
        # finished meanwhile wins, and nothing of it is removed; one still running loses its own
        # conditional finish and backs out its model itself.
        try:
            store.finish(
                binding.id, observed="registering", state="failed", failure_code=INTERRUPTED
            )
        except Exception as exc:
            if not _lost_race(exc):
                raise
            return RegistrationOutcome("BLOCKED", "binding_not_pending", str(binding.id))
    connection = store.connection(binding.connection_id)
    management_key = None
    if connection.management_secret_ref:
        try:
            management_key = resolve(connection.management_secret_ref)
        except Exception:  # noqa: BLE001 -- no key: the model cannot be shown gone
            management_key = None
    # The row lock is held from the gateway list to the audit: a registration that loses its
    # finish and keeps its model writes `residue_remains` under the same lock. Residue audits are
    # stamped by the clock when written, after the lock (FTF-1006-P3a-F3), not by their
    # transaction's start, so the later lock holder's audit always sorts later and this run's
    # `residue_cleared` can never hide it. An error (or the hold bound) inside the block commits no
    # audit, and the row stays pending.
    with _held(store, binding.id) as held:
        gone = False
        if management_key is not None:
            listed = gateway_listed(
                base_url=connection.base_url,
                management_key=management_key,
                gateway_model_id=gateway_model_id,
            )
            if listed is False:
                gone = True
            elif listed is True:
                removed = gateway_remove(
                    base_url=connection.base_url,
                    management_key=management_key,
                    gateway_model_id=gateway_model_id,
                )
                gone = removed.state == "unregistered"
            del management_key
        # shown gone: the claim (or residue) is cleared and never re-checked (ADV-3). Until this
        # audit exists the claimed row stays pending, so a reconcile that failed after its claim
        # is retried instead of answering RECONCILED with the model still in the gateway. Not
        # shown gone: the row is final (`failed`), so the residue is an audit row, retried by
        # unregister, stop and reconcile until a removal shows it gone.
        held.audit(RESIDUE_CLEARED if gone else RESIDUE_REMAINS)
    if gone:
        if binding.failure_code == MODEL_RESIDUE:
            return RegistrationOutcome(
                "CLEARED", MODEL_RESIDUE, str(binding.id), None, gateway_model_id
            )
        return RegistrationOutcome("RECONCILED", INTERRUPTED, str(binding.id))
    return RegistrationOutcome("FAILED", MODEL_RESIDUE, str(binding.id), None, gateway_model_id)
