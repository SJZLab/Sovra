"""FTF-1006-P3a -- a ready deployment as a candidate alias in the organization's LiteLLM gateway
(FINE_TUNING_FACTORY_RELEASE_1.md Sections 36, 38, 77.3, 77.5, 81).

Proven here without a database or a network gateway, each on the real code:

  * `packages.litellm_client.gateway_model_registration`: the exact `/model/new` body; the
    management key only in the Authorization header and the engine key only in the body;
    `registered` only after `/model/info` reads back this alias, id, model and api base; a refused
    management key is `blocked` before any read-back; an outage or a policy refusal is `blocked`;
    every other answer is `failed`; unregister deletes by id and is `unregistered` only on 200;
  * `workers.deploy.gateway_registration.register`: the refusal order and codes (not ready and
    not active are refused without a row; then a `registering` row for the RECORDED endpoint;
    BYOC, no per-deployment key, an unspecified bind address, no management binding, a key the
    gateway does not report management-capable -- all BLOCKED before any key is resolved or any
    gateway write); the served model comes from the engine's own model list; the outcome is
    recorded on the row, never success unless the gateway confirmed it;
  * `unregister`: every live binding is attempted and recorded, a failure never stops the others;
  * `served_model_name`: the engine's single base model, asked with the deployment's key;
  * the `serving register` / `serving unregister` commands and `stop`'s best-effort unregister:
    one JSON answer each, exit 0 only when confirmed, and no key ever in an answer.

The real LiteLLM proxy and Postgres proof is tests/integration/test_ftf_1006_p3a_real_litellm.py.
"""

# mypy: disable-error-code="no-untyped-call,no-any-return,attr-defined,arg-type,union-attr,index,var-annotated,func-returns-value,exit-return,return-value,assignment,no-redef,list-item,misc"
# ruff: noqa: E501
from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from packages.litellm_client import gateway_model_registration as gmr  # noqa: E402
from packages.security.outbound_guard import (  # noqa: E402
    GuardedResponse,
    OutboundGuardError,
    OutboundPolicyError,
)
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy import gateway_registration as gr  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-1006-P3a"
ENGINE_KEY = "ek-" + "e" * 40
MGMT_KEY = "mk-" + "m" * 40
POLICY = ConnectionPolicy(name="p3a", allowed_schemes=frozenset({"https"}))


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- the gateway client against a scripted gateway_fetch ----------------------------------------


class Gateway:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []
        # FTF-1006-P3b: registration first reads the gateway's model list (the alias must be
        # free). These P3a checks script what follows; that first read answers FREE unless a check
        # sets `pre_list` to None and scripts it (tests/tasks/test_ftf_1006_p3b.py does).
        self.pre_list: Any = FREE
        self.list_calls: list[dict[str, Any]] = []

    def __call__(self, url: str, policy: ConnectionPolicy, **kw: Any) -> GuardedResponse:
        if (
            self.pre_list is not None
            and not self.calls
            and not self.list_calls
            and url.endswith("/model/info")
            and kw.get("method") == "GET"
        ):
            self.list_calls.append({"url": url, "policy": policy, **kw})
            status, body = self.pre_list
            return GuardedResponse(
                status=status, headers={}, body=json.dumps(body).encode(), final_url=url
            )
        self.calls.append({"url": url, "policy": policy, **kw})
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return GuardedResponse(status=status, headers={}, body=raw, final_url=url)


REG = {
    "alias": "acme/candidate-1",
    "gateway_model_id": "sovra-abc",
    "served_model_name": "served-base",
    "api_base": "http://10.0.0.5:8000/v1",
}


# FTF-1006-P3b: the gateway's model list without the id (a removal verified)
GONE = (200, {"data": [{"model_name": "other", "model_info": {"id": "sovra-other"}}]})
# FTF-1006-P3b: the gateway's model list before a registration, the alias free
FREE = (200, {"data": [{"model_name": "other-alias", "model_info": {"id": "sovra-other"}}]})


def info(**over: Any) -> dict[str, Any]:
    entry = {
        "model_name": REG["alias"],
        "litellm_params": {"model": "openai/served-base", "api_base": REG["api_base"]},
        "model_info": {"id": REG["gateway_model_id"]},
    }
    for key, value in over.items():
        if key in ("model", "api_base"):
            entry["litellm_params"][key] = value
        elif key == "id":
            entry["model_info"]["id"] = value
        else:
            entry[key] = value
    return {"data": [entry]}


@contextlib.contextmanager
def scripted(gateway: Gateway):
    original = gmr.gateway_fetch
    gmr.gateway_fetch = gateway
    try:
        yield gateway
    finally:
        gmr.gateway_fetch = original


def do_register(gateway: Gateway) -> gmr.GatewayAnswer:
    with scripted(gateway):
        return gmr.register_model(
            base_url="https://gw.example/",
            management_key=MGMT_KEY,
            policy=POLICY,
            engine_key=ENGINE_KEY,
            **REG,
        )


def test_registration_body() -> None:
    body = gmr.registration_body(engine_key=ENGINE_KEY, **REG)
    check(
        "the /model/new body routes the alias to the served model at the engine's api base with the engine key",
        body
        == {
            "model_name": "acme/candidate-1",
            "litellm_params": {
                "model": "openai/served-base",
                "api_base": "http://10.0.0.5:8000/v1",
                "api_key": ENGINE_KEY,
            },
            "model_info": {"id": "sovra-abc"},
        },
    )


def test_register_confirmed() -> None:
    gateway = Gateway((200, {"model_id": "x"}), (200, info()))
    answer = do_register(gateway)
    check(
        "a registration the gateway reads back is registered",
        answer == gmr.GatewayAnswer("registered"),
    )
    new, read = gateway.calls
    check(
        "POST /model/new then GET /model/info for exactly this id, under the caller's policy",
        new["url"] == "https://gw.example/model/new"
        and new["method"] == "POST"
        and read["url"] == "https://gw.example/model/info?litellm_model_id=sovra-abc"
        and read["method"] == "GET"
        and read["body"] is None
        and new["policy"] is POLICY
        and read["policy"] is POLICY,
    )
    check(
        "the management key travels only as the bearer header; the engine key only in the body",
        all(c["headers"]["Authorization"] == f"Bearer {MGMT_KEY}" for c in gateway.calls)
        and ENGINE_KEY in new["body"].decode()
        and MGMT_KEY not in new["body"].decode()
        and all(ENGINE_KEY not in c["url"] and MGMT_KEY not in c["url"] for c in gateway.calls)
        and json.loads(new["body"]) == gmr.registration_body(engine_key=ENGINE_KEY, **REG),
    )


def test_register_read_back_is_exact() -> None:
    """The read-back compares the id and api base exactly as given (no case folding)."""
    reg = {
        **REG,
        "alias": "Acme/Candidate",
        "gateway_model_id": "Sovra-ABC",
        "api_base": "http://Engine.Internal:8000/v1",
    }
    entry = {
        "model_name": reg["alias"],
        "litellm_params": {"model": "openai/served-base", "api_base": reg["api_base"]},
        "model_info": {"id": reg["gateway_model_id"]},
    }
    gateway = Gateway((200, {}), (200, {"data": [entry]}))
    with scripted(gateway):
        answer = gmr.register_model(
            base_url="https://gw.example",
            management_key=MGMT_KEY,
            policy=POLICY,
            engine_key=ENGINE_KEY,
            **reg,
        )
    check(
        "a mixed-case id and api base read back exactly are registered",
        answer == gmr.GatewayAnswer("registered"),
    )
    for label, change in (
        ("the id in another case", {"model_info": {"id": "sovra-abc"}}),
        (
            "the api base in another case",
            {
                "litellm_params": {
                    "model": "openai/served-base",
                    "api_base": "http://engine.internal:8000/v1",
                }
            },
        ),
    ):
        gateway = Gateway((200, {}), (200, {"data": [{**entry, **change}]}), (200, {}), GONE)
        with scripted(gateway):
            answer = gmr.register_model(
                base_url="https://gw.example",
                management_key=MGMT_KEY,
                policy=POLICY,
                engine_key=ENGINE_KEY,
                **reg,
            )
        check(
            f"a read-back with {label} is unverified",
            answer == gmr.GatewayAnswer("failed", "gateway_registration_unverified"),
        )


def test_register_refusals() -> None:
    for status in (401, 403):
        gateway = Gateway((status, {}))
        answer = do_register(gateway)
        check(
            f"a management key the gateway refuses ({status}) is blocked management_key_refused, never read back",
            answer == gmr.GatewayAnswer("blocked", "management_key_refused")
            and len(gateway.calls) == 1,
        )
    for status in (400, 404, 500, 302):
        gateway = Gateway((status, {}))
        answer = do_register(gateway)
        check(
            f"any other /model/new answer ({status}) is failed gateway_registration_failed, nothing read back or deleted",
            answer == gmr.GatewayAnswer("failed", "gateway_registration_failed")
            and len(gateway.calls) == 1,
        )
    for label, second in (
        ("another alias", (200, info(model_name="other"))),
        ("another id", (200, info(id="sovra-other"))),
        ("another api base", (200, info(api_base="http://10.0.0.6:8000/v1"))),
        ("another model", (200, info(model="openai/other"))),
        ("two entries", (200, {"data": [info()["data"][0], info()["data"][0]]})),
        ("no entries", (200, {"data": []})),
        ("not JSON", (200, b"<html>")),
        ("a 404 read-back", (404, info())),
        ("params not an object", (200, {"data": [{**info()["data"][0], "litellm_params": "x"}]})),
        ("model_info not an object", (200, {"data": [{**info()["data"][0], "model_info": "x"}]})),
        ("an entry not an object", (200, {"data": ["x"]})),
    ):
        gateway = Gateway((200, {}), second, (200, {}), GONE)
        answer = do_register(gateway)
        check(
            f"a read-back with {label} is failed gateway_registration_unverified, never registered, and the unconfirmed model is deleted again (verified gone)",
            answer == gmr.GatewayAnswer("failed", "gateway_registration_unverified")
            and len(gateway.calls) == 4
            and gateway.calls[2]["url"] == "https://gw.example/model/delete"
            and json.loads(gateway.calls[2]["body"]) == {"id": "sovra-abc"}
            and gateway.calls[3]["url"] == "https://gw.example/model/info",
        )
    for exc, code in (
        (OutboundPolicyError("denied"), "gateway_destination_denied"),
        (OutboundGuardError("down"), "gateway_unavailable"),
    ):
        check(
            f"a {type(exc).__name__} on /model/new is blocked {code}",
            do_register(Gateway(exc)) == gmr.GatewayAnswer("blocked", code),
        )
        gateway = Gateway((200, {}), exc, (200, {}), GONE)
        check(
            f"a {type(exc).__name__} on the read-back is blocked {code}, and the model is deleted again (verified gone)",
            do_register(gateway) == gmr.GatewayAnswer("blocked", code)
            and len(gateway.calls) == 4
            and gateway.calls[2]["url"] == "https://gw.example/model/delete",
        )
        gateway = Gateway(exc)
        do_register(gateway)
        check(f"a {type(exc).__name__} on /model/new deletes nothing", len(gateway.calls) == 1)


def test_unregister() -> None:
    def run(*answers: Any) -> tuple[gmr.GatewayAnswer, Gateway]:
        gateway = Gateway(*answers)
        with scripted(gateway):
            return (
                gmr.unregister_model(
                    base_url="https://gw.example",
                    management_key=MGMT_KEY,
                    policy=POLICY,
                    gateway_model_id="sovra-abc",
                ),
                gateway,
            )

    answer, gateway = run((200, {}))
    call = gateway.calls[0]
    check(
        "unregister POSTs /model/delete {id} with the management key and is unregistered on 200",
        answer == gmr.GatewayAnswer("unregistered")
        and call["url"] == "https://gw.example/model/delete"
        and call["method"] == "POST"
        and json.loads(call["body"]) == {"id": "sovra-abc"}
        and call["headers"]["Authorization"] == f"Bearer {MGMT_KEY}"
        and call["policy"] is POLICY,
    )
    for label, answers in (
        ("404", ((404, {}),)),
        ("500", ((500, {}),)),
        ("an outage", (OutboundGuardError("x"),)),
        ("a policy refusal", (OutboundPolicyError("x"),)),
    ):
        check(
            f"unregister answered with {label} is failed gateway_unregister_failed",
            run(*answers)[0] == gmr.GatewayAnswer("failed", "gateway_unregister_failed"),
        )


# -- the orchestration against an in-memory store ------------------------------------------------


@dataclass
class Deployment:
    state: str = "ready"
    serving_provider: str = "local_nvidia"
    engine_key_ref: str | None = "openbao://kv/serving/deployments/d/key"
    endpoint: str = "10.0.0.5:8000"
    model_version_id: str = "6f1c1b7e-6f0e-4a57-9d2a-0a6c1d0e9b11"


@dataclass
class Connection:
    status: str = "active"
    base_url: str = "https://gw.example"
    management_secret_ref: str | None = "openbao://kv/litellm/mgmt/key"


@dataclass
class Store:
    deployment_row: Deployment = field(default_factory=Deployment)
    connection_row: Connection = field(default_factory=Connection)
    begun: list[dict[str, Any]] = field(default_factory=list)
    finished: list[tuple[uuid.UUID, dict[str, Any]]] = field(default_factory=list)
    live_rows: list[Any] = field(default_factory=list)
    binding: uuid.UUID = field(default_factory=uuid.uuid4)
    connections: dict[Any, Connection] = field(default_factory=dict)
    # FTF-1006-P3b: the version's tool calls (P3a's checks: a version without tool calls)
    tool_calls_value: str = "not_served"
    tool_call_lookups: list[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=list)

    def deployment(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Deployment:
        return self.deployment_row

    def connection(self, connection_id: Any) -> Connection:
        return self.connections.get(connection_id, self.connection_row)

    def begin(self, **fields: Any) -> uuid.UUID:
        self.begun.append(fields)
        return self.binding

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        self.finished.append((binding_id, fields))

    def live(self, deployment_id: uuid.UUID) -> list[Any]:
        return self.live_rows

    def tool_calls(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> str:
        self.tool_call_lookups.append((project_id, model_version_id))
        return self.tool_calls_value

    def residues(self, deployment_id: uuid.UUID) -> list[uuid.UUID]:
        # FTF-1006-P3a-F1: no residue binding unless a check sets one
        return []


@dataclass
class Calls:
    capability: str = "management_capable"
    gateway_answer: gmr.GatewayAnswer = gmr.GatewayAnswer("registered")
    served: str | None = "served-base"
    secret_error: bool = False
    # FTF-1006-P3b: the gateway probe's report and the verified removal's answer
    probe_report: Any = None
    remove_answer: gmr.GatewayAnswer = gmr.GatewayAnswer("unregistered")
    log: list[tuple[str, Any]] = field(default_factory=list)

    def resolve(self, reference: str) -> str:
        self.log.append(("resolve", reference))
        if self.secret_error:
            raise RuntimeError("backend down")
        return ENGINE_KEY if "deployments" in reference else MGMT_KEY

    def detect(self, base_url: str, reference: str) -> str:
        self.log.append(("detect", (base_url, reference)))
        return self.capability

    def gateway_register(self, **fields: Any) -> gmr.GatewayAnswer:
        self.log.append(("register", fields))
        return self.gateway_answer

    def engine_models(self, endpoint: str, key: str) -> str | None:
        self.log.append(("models", (endpoint, key)))
        return self.served

    def gateway_probe(self, base_url: str, alias: str, key: str) -> Any:
        self.log.append(("probe", (base_url, alias, key)))
        return self.probe_report

    def gateway_remove(self, **fields: Any) -> gmr.GatewayAnswer:
        self.log.append(("remove", fields))
        return self.remove_answer


PROJECT, DEPLOYMENT, CONNECTION = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def run_register(
    store: Store, calls: Calls, alias: str = "acme/candidate-1"
) -> gr.RegistrationOutcome:
    return gr.register(
        store=store,
        resolve=calls.resolve,
        detect=calls.detect,
        gateway_register=calls.gateway_register,
        gateway_probe=calls.gateway_probe,
        gateway_remove=calls.gateway_remove,
        engine_models=calls.engine_models,
        project_id=PROJECT,
        deployment_id=DEPLOYMENT,
        connection_id=CONNECTION,
        alias=alias,
    )


def test_register_happy_path() -> None:
    store, calls = Store(), Calls()
    outcome = run_register(store, calls)
    model_id = f"sovra-{store.binding}"
    check(
        "a ready local deployment with a capable management key is REGISTERED with its binding and model id",
        outcome
        == gr.RegistrationOutcome(
            "REGISTERED",
            None,
            str(store.binding),
            "acme/candidate-1",
            model_id,
            tool_calls="not_served",
        )
        and outcome.ok,
    )
    check(
        "the binding is begun for the deployment's RECORDED endpoint",
        store.begun
        == [
            {
                "project_id": PROJECT,
                "deployment_id": DEPLOYMENT,
                "connection_id": CONNECTION,
                "alias": "acme/candidate-1",
                "engine_endpoint": "10.0.0.5:8000",
            }
        ],
    )
    check(
        "the binding is finished registered with the gateway model id, from registering",
        store.finished
        == [
            (
                store.binding,
                {"observed": "registering", "state": "registered", "gateway_model_id": model_id},
            )
        ],
    )
    register_call = [v for k, v in calls.log if k == "register"]
    check(
        "the gateway gets the management key, the engine key, the engine's own served name and http://<recorded endpoint>/v1",
        register_call
        == [
            {
                "base_url": "https://gw.example",
                "management_key": MGMT_KEY,
                "alias": "acme/candidate-1",
                "gateway_model_id": model_id,
                "served_model_name": "served-base",
                "api_base": "http://10.0.0.5:8000/v1",
                "engine_key": ENGINE_KEY,
            }
        ],
    )
    check(
        "the capability check runs on the connection's management reference before anything is resolved or written",
        [k for k, _ in calls.log] == ["detect", "resolve", "resolve", "models", "register"]
        and calls.log[0][1] == ("https://gw.example", "openbao://kv/litellm/mgmt/key")
        and calls.log[3][1] == ("10.0.0.5:8000", ENGINE_KEY),
    )
    text = json.dumps(outcome.to_dict())
    check(
        "the answer names the binding, alias and model id and holds no key",
        outcome.to_dict()
        == {
            "status": "REGISTERED",
            "binding_id": str(store.binding),
            "alias": "acme/candidate-1",
            "gateway_model_id": model_id,
            "tool_calls": "not_served",
        }
        and ENGINE_KEY not in text
        and MGMT_KEY not in text
        and ENGINE_KEY not in repr(store.finished) + repr(store.begun),
    )


def test_refused_without_a_row() -> None:
    for label, store, code in (
        (
            "a deployment that is not ready",
            Store(deployment_row=Deployment(state="starting")),
            "deployment_not_ready",
        ),
        (
            "a revoked connection",
            Store(connection_row=Connection(status="revoked")),
            "connection_not_active",
        ),
    ):
        calls = Calls()
        outcome = run_register(store, calls)
        check(
            f"{label} is BLOCKED {code} with no binding row and no gateway contact",
            outcome == gr.RegistrationOutcome("BLOCKED", code)
            and not outcome.ok
            and store.begun == []
            and store.finished == []
            and calls.log == [],
        )


def test_refused_and_recorded() -> None:
    cases = (
        (
            "a BYOC deployment",
            Store(deployment_row=Deployment(serving_provider="byoc_kubernetes")),
            Calls(),
            "engine_key_not_readable_by_controller",
            [],
        ),
        (
            "a deployment without its own engine key",
            Store(deployment_row=Deployment(engine_key_ref=None)),
            Calls(),
            "engine_key_not_per_deployment",
            [],
        ),
        (
            "a deployment with an empty engine key reference",
            Store(deployment_row=Deployment(engine_key_ref="")),
            Calls(),
            "engine_key_not_per_deployment",
            [],
        ),
        (
            "an engine bound to 0.0.0.0",
            Store(deployment_row=Deployment(endpoint="0.0.0.0:8000")),
            Calls(),
            "engine_endpoint_not_routable",
            [],
        ),  # noqa: S104
        (
            "an engine bound to [::]",
            Store(deployment_row=Deployment(endpoint="[::]:8000")),
            Calls(),
            "engine_endpoint_not_routable",
            [],
        ),
        (
            "a connection without a management binding",
            Store(connection_row=Connection(management_secret_ref=None)),
            Calls(),
            "management_binding_missing",
            [],
        ),
        (
            "an inference-only management key",
            Store(),
            Calls(capability="inference_only"),
            "management_key_not_capable",
            ["detect"],
        ),
        (
            "a management key with no user role",
            Store(),
            Calls(capability="malformed_response"),
            "management_key_not_capable",
            ["detect"],
        ),
        (
            "a management key the gateway refuses",
            Store(),
            Calls(capability="forbidden"),
            "management_key_refused",
            ["detect"],
        ),
        (
            "a gateway that is down at the check",
            Store(),
            Calls(capability="unavailable"),
            "gateway_unavailable",
            ["detect"],
        ),
        (
            "a management reference the secret backend cannot find",
            Store(),
            Calls(capability="secret_not_found"),
            "management_key_unavailable",
            ["detect"],
        ),
        (
            "a secret backend that fails",
            Store(),
            Calls(secret_error=True),
            "secret_unavailable",
            ["detect", "resolve"],
        ),
        (
            "an engine that does not answer its model list",
            Store(),
            Calls(served=None),
            "engine_unreachable",
            ["detect", "resolve", "resolve", "models"],
        ),
    )
    for label, store, calls, code, steps in cases:
        outcome = run_register(store, calls)
        check(
            f"{label} is BLOCKED {code}, recorded on its row, before any gateway write ({[k for k, _ in calls.log]})",
            outcome
            == gr.RegistrationOutcome("BLOCKED", code, str(store.binding), "acme/candidate-1")
            and len(store.begun) == 1
            and store.finished
            == [
                (
                    store.binding,
                    {"observed": "registering", "state": "blocked", "failure_code": code},
                )
            ]
            and [k for k, _ in calls.log] == steps,
        )
    for answer in (
        gmr.GatewayAnswer("blocked", "management_key_refused"),
        gmr.GatewayAnswer("failed", "gateway_registration_unverified"),
    ):
        store, calls = Store(), Calls(gateway_answer=answer)
        outcome = run_register(store, calls)
        check(
            f"a gateway answer {answer.state} {answer.code} is recorded as such, never registered",
            outcome
            == gr.RegistrationOutcome(
                answer.state.upper(), answer.code, str(store.binding), "acme/candidate-1"
            )
            and store.finished
            == [
                (
                    store.binding,
                    {"observed": "registering", "state": answer.state, "failure_code": answer.code},
                )
            ],
        )
    check(
        "a host name endpoint is routable",
        gr._routable("engine.internal:8000") and gr._routable("[fd00::5]:8000"),
    )


@dataclass
class Live:
    id: uuid.UUID
    connection_id: Any
    gateway_model_id: str
    state: str = "registered"


def test_unregister_best_effort() -> None:
    first, second, third = (
        Live(uuid.uuid4(), "c1", "sovra-1"),
        Live(uuid.uuid4(), "c2", "sovra-2", "unregister_failed"),
        Live(uuid.uuid4(), "c3", "sovra-3"),
    )
    store = Store(live_rows=[first, second, third])
    store.connections = {
        "c1": Connection(),
        "c2": Connection(base_url="https://gw2.example"),
        "c3": Connection(management_secret_ref=None),
    }
    seen: list[dict[str, Any]] = []

    def gateway_unregister(**fields: Any) -> gmr.GatewayAnswer:
        seen.append(fields)
        if fields["gateway_model_id"] == "sovra-1":
            return gmr.GatewayAnswer("failed", "gateway_unregister_failed")
        return gmr.GatewayAnswer("unregistered")

    calls = Calls()
    outcomes = gr.unregister(
        store=store,
        resolve=calls.resolve,
        gateway_unregister=gateway_unregister,
        gateway_remove=lambda **_: gmr.GatewayAnswer("unregistered"),
        gateway_listed=lambda **_: None,  # the list unreadable: unknown, never gone
        deployment_id=DEPLOYMENT,
    )
    check(
        "every live binding is attempted; a failure never stops the others; each outcome is recorded from its observed state",
        [o.to_dict() for o in outcomes]
        == [
            {"status": "FAILED", "code": "gateway_unregister_failed", "binding_id": str(first.id)},
            {"status": "UNREGISTERED", "binding_id": str(second.id)},
            {"status": "FAILED", "code": "gateway_unregister_failed", "binding_id": str(third.id)},
        ]
        and store.finished
        == [
            (
                first.id,
                {
                    "observed": "registered",
                    "state": "unregister_failed",
                    "failure_code": "gateway_unregister_failed",
                },
            ),
            (second.id, {"observed": "unregister_failed", "state": "unregistered"}),
            (
                third.id,
                {
                    "observed": "registered",
                    "state": "unregister_failed",
                    "failure_code": "gateway_unregister_failed",
                },
            ),
        ],
    )
    check(
        "each gateway call uses its own connection's base url and management key; no management binding -> no call",
        seen
        == [
            {
                "base_url": "https://gw.example",
                "management_key": MGMT_KEY,
                "gateway_model_id": "sovra-1",
            },
            {
                "base_url": "https://gw2.example",
                "management_key": MGMT_KEY,
                "gateway_model_id": "sovra-2",
            },
        ],
    )
    store = Store(live_rows=[Live(uuid.uuid4(), "c1", "sovra-9")])
    outcomes = gr.unregister(
        store=store,
        resolve=Calls(secret_error=True).resolve,
        gateway_unregister=gateway_unregister,
        gateway_remove=lambda **_: gmr.GatewayAnswer("unregistered"),
        gateway_listed=lambda **_: None,  # the list unreadable: unknown, never gone
        deployment_id=DEPLOYMENT,
    )
    check(
        "a management key the secret backend cannot give is unregister_failed, recorded",
        [o.status for o in outcomes] == ["FAILED"]
        and store.finished[0][1]["state"] == "unregister_failed",
    )


# -- the engine's model list ------------------------------------------------------------------------


def engine(status: int, body: bytes, seen: list[str]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            seen.append(f"{self.path} {self.headers.get('Authorization')}")
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_served_model_name() -> None:
    def models(*entries: dict[str, Any]) -> bytes:
        return json.dumps({"object": "list", "data": list(entries)}).encode()

    base = {"id": "served-base", "parent": None}
    for label, status, body, expected in (
        ("one base model", 200, models(base), "served-base"),
        (
            "a base model and its adapters",
            200,
            models(base, {"id": "lora-a", "parent": "served-base"}),
            "served-base",
        ),
        ("two base models", 200, models(base, {"id": "other", "parent": None}), None),
        ("no model", 200, models(), None),
        ("a refused key", 401, b'{"error":"unauthorized"}', None),
        ("not JSON", 200, b"<html>", None),
        ("no data list", 200, b'{"data": {}}', None),
        ("a numeric id", 200, models({"id": 5, "parent": None}), None),
    ):
        seen: list[str] = []
        server = engine(status, body, seen)
        try:
            name = gr.served_model_name(f"127.0.0.1:{server.server_address[1]}", ENGINE_KEY)
        finally:
            server.shutdown()
        check(
            f"the engine's model list with {label} gives {expected!r} (asked with the deployment's key)",
            name == expected and seen == [f"/v1/models Bearer {ENGINE_KEY}"],
        )
    check(
        "an engine that is not there gives None",
        gr.served_model_name("127.0.0.1:9", ENGINE_KEY) is None,
    )


# -- the commands ------------------------------------------------------------------------------


def run_cli(argv: list[str], options: dict[str, Any]) -> tuple[int, list[dict[str, Any]], str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, env={}, gateway_options=options)
    text = out.getvalue()
    return code, [json.loads(line) for line in text.splitlines() if line.strip()], text


def ids(*extra: str) -> list[str]:
    return [
        "--organization-id",
        str(uuid.uuid4()),
        "--project-id",
        str(PROJECT),
        "--deployment-id",
        str(DEPLOYMENT),
        *extra,
    ]


def test_commands() -> None:
    store, calls = Store(), Calls()
    options = {
        "store": store,
        "resolve": calls.resolve,
        "detect": calls.detect,
        "gateway_register": calls.gateway_register,
        "engine_models": calls.engine_models,
    }
    code, answers, text = run_cli(
        [
            "serving",
            "register",
            *ids("--connection-id", str(CONNECTION), "--alias", "acme/candidate-1"),
        ],
        options,
    )
    check(
        "`serving register` answers REGISTERED once, exit 0, with no key in its output",
        code == 0
        and len(answers) == 1
        and answers[0]["status"] == "REGISTERED"
        and ENGINE_KEY not in text
        and MGMT_KEY not in text,
    )
    calls = Calls(capability="inference_only")
    code, answers, _ = run_cli(
        [
            "serving",
            "register",
            *ids("--connection-id", str(CONNECTION), "--alias", "acme/candidate-1"),
        ],
        {
            **options,
            "store": Store(),
            "detect": calls.detect,
            "gateway_register": calls.gateway_register,
        },
    )
    check(
        "an inference-only management key: `serving register` answers BLOCKED management_key_not_capable, exit 3, no gateway write",
        code == 3
        and answers[0]["status"] == "BLOCKED"
        and answers[0]["code"] == "management_key_not_capable"
        and calls.log == [("detect", ("https://gw.example", "openbao://kv/litellm/mgmt/key"))],
    )
    code, answers, _ = run_cli(
        ["serving", "register", *ids("--connection-id", "not-a-uuid", "--alias", "a")], options
    )
    check(
        "a malformed connection id is a usage error (exit 2)",
        code == 2 and answers[0]["status"] == "USAGE_ERROR",
    )
    code, answers, _ = run_cli(["serving", "register", *ids("--alias", "a")], options)
    check("`serving register` without --connection-id is a usage error (exit 2)", code == 2)

    from app.serving.gateway_alias_binding_store import GatewayAliasBindingError
    from app.serving.serving_deployment_store import ServingDeploymentError

    class Refusing(Store):
        def __init__(self, exc: Exception) -> None:
            super().__init__()
            self.exc = exc

        def deployment(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Deployment:
            raise self.exc

    for exc, expected in (
        (ServingDeploymentError("deployment_not_found"), "deployment_not_found"),
        (GatewayAliasBindingError("binding_in_use"), "binding_in_use"),
    ):
        code, answers, _ = run_cli(
            ["serving", "register", *ids("--connection-id", str(CONNECTION), "--alias", "a")],
            {**options, "store": Refusing(exc)},
        )
        check(
            f"a store refusal is BLOCKED {expected}, exit 3",
            code == 3 and answers == [{"status": "BLOCKED", "code": expected}],
        )

    from app.litellm.connection_crud import ConnectionNotFoundError

    class NoConnection(Store):
        def connection(self, connection_id: Any) -> Connection:
            raise ConnectionNotFoundError("missing")

    code, answers, _ = run_cli(
        ["serving", "register", *ids("--connection-id", str(CONNECTION), "--alias", "a")],
        {**options, "store": NoConnection()},
    )
    check(
        "another organization's or a missing connection is BLOCKED connection_not_found",
        code == 3 and answers == [{"status": "BLOCKED", "code": "connection_not_found"}],
    )

    live = Live(uuid.uuid4(), "c1", "sovra-1")
    unregistered: list[dict[str, Any]] = []

    def gateway_unregister(**fields: Any) -> gmr.GatewayAnswer:
        unregistered.append(fields)
        return gmr.GatewayAnswer("unregistered")

    code, answers, text = run_cli(
        ["serving", "unregister", *ids()],
        {
            "store": Store(live_rows=[live]),
            "resolve": calls.resolve,
            "gateway_unregister": gateway_unregister,
        },
    )
    check(
        "`serving unregister` deletes each live binding's model and answers UNREGISTERED, exit 0, no key in output",
        code == 0
        and answers
        == [
            {
                "status": "UNREGISTERED",
                "bindings": [{"status": "UNREGISTERED", "binding_id": str(live.id)}],
            }
        ]
        and unregistered
        == [
            {
                "base_url": "https://gw.example",
                "management_key": MGMT_KEY,
                "gateway_model_id": "sovra-1",
            }
        ]
        and MGMT_KEY not in text,
    )
    code, answers, _ = run_cli(
        ["serving", "unregister", *ids()],
        {
            "store": Store(live_rows=[live]),
            "resolve": calls.resolve,
            "gateway_unregister": lambda **_: gmr.GatewayAnswer(
                "failed", "gateway_unregister_failed"
            ),
        },
    )
    check(
        "an unregister the gateway does not confirm exits 3",
        code == 3 and answers[0]["bindings"][0]["status"] == "FAILED",
    )
    code, answers, _ = run_cli(
        ["serving", "unregister", *ids()],
        {
            "store": Refusing(ServingDeploymentError("deployment_not_found")),
            "resolve": calls.resolve,
        },
    )
    check(
        "unregister of another project's deployment is BLOCKED deployment_not_found",
        code == 3 and answers == [{"status": "BLOCKED", "code": "deployment_not_found"}],
    )


def test_stop_unregisters_best_effort() -> None:
    live = Live(uuid.uuid4(), "c1", "sovra-1")
    answers = cli._unregister_after_stop(
        {},
        uuid.uuid4(),
        DEPLOYMENT,
        {
            "store": Store(live_rows=[live]),
            "resolve": Calls().resolve,
            "gateway_unregister": lambda **_: gmr.GatewayAnswer("unregistered"),
        },
    )
    check(
        "after a stop, each live binding is unregistered and reported",
        answers == [{"status": "UNREGISTERED", "binding_id": str(live.id)}],
    )

    class Broken(Store):
        def live(self, deployment_id: uuid.UUID) -> list[Any]:
            raise RuntimeError("database gone")

    answers = cli._unregister_after_stop(
        {}, uuid.uuid4(), DEPLOYMENT, {"store": Broken(), "resolve": Calls().resolve}
    )
    check(
        "a store failure after a stop is reported, never raised into the stop",
        answers == [{"status": "FAILED", "code": "gateway_unregister_failed"}],
    )


def test_record_names_its_own_key() -> None:
    """The deployment record takes only a reference to ITS OWN key (`create_deployment` refuses
    anything else before touching the database)."""
    from app.serving.serving_deployment_store import ServingDeploymentError, create_deployment

    class Untouched:
        def __getattr__(self, name: str) -> Any:
            raise LookupError("the database was reached")

    deployment = uuid.uuid4()
    fields = {
        "project_id": uuid.uuid4(),
        "model_version_id": uuid.uuid4(),
        "deployment_key": "d-1",
        "serving_provider": "local_nvidia",
        "serving_config_sha256": "0" * 64,
        "weights_digest": "sha256:" + "0" * 64,
        "vllm_version": "0.34.0",
        "endpoint": "127.0.0.1:8000",
        "health_endpoint": "127.0.0.1:8001",
        "provider_ref": "lease",
        "deployment_id": deployment,
    }

    def outcome(ref: object) -> str:
        try:
            create_deployment(Untouched(), Untouched(), Untouched(), engine_key_ref=ref, **fields)
        except ServingDeploymentError as exc:
            return str(exc)
        except LookupError:
            return "accepted"
        return "accepted"

    own = f"openbao://secret/sovra/serving/deployments/{deployment}/api-key"
    for label, ref, expected in (
        ("its own key's reference", own, "accepted"),
        ("no reference (BYOC, older rows)", None, "accepted"),
        (
            "another deployment's key",
            f"openbao://secret/sovra/serving/deployments/{uuid.uuid4()}/api-key",
            "invalid_request",
        ),
        ("the host key's reference", "openbao://secret/sovra/serving/api-key", "invalid_request"),
        ("a key VALUE", "sk-abcdef0123456789", "invalid_request"),
        (
            "a reference of another scheme",
            f"vault://secret/deployments/{deployment}/api-key",
            "invalid_request",
        ),
        (
            "an upper-case id",
            own.replace(str(deployment), str(deployment).upper()),
            "invalid_request",
        ),
        ("a reference with a trailing segment", own + "/x", "invalid_request"),
        ("a reference that is not text", 5, "invalid_request"),
    ):
        check(f"the record with {label}: {expected}", outcome(ref) == expected)


# -- the management binding on the connection (model, edits, route) ---------------------------


def test_management_reference_edit() -> None:
    from app.litellm.connection_crud import apply_edits
    from app.litellm.connection_schema import LiteLLMConnection, LiteLLMConnectionValidationError

    connection = LiteLLMConnection(
        name="gw",
        base_url="https://gw.example",
        secret_ref="openbao://kv/litellm/inf/key",
        status="active",
    )
    check("a new connection has no management binding", connection.management_secret_ref is None)
    changed = apply_edits(
        connection,
        name=None,
        base_url=None,
        secret_ref=None,
        management_secret_ref="openbao://kv/litellm/mgmt/key",
    )
    check(
        "a management reference alone is an edit, set as given; the inference reference is untouched",
        changed is True
        and connection.management_secret_ref == "openbao://kv/litellm/mgmt/key"
        and connection.secret_ref == "openbao://kv/litellm/inf/key",
    )
    for bad in ("sk-live-0123456789abcdef", "", "https://vault/x"):
        try:
            apply_edits(
                connection, name=None, base_url=None, secret_ref=None, management_secret_ref=bad
            )
            refused = False
        except LiteLLMConnectionValidationError:
            refused = True
        check(f"a management reference {bad!r} that is not a secret reference is refused", refused)
    check(
        "a refused reference leaves the stored one",
        connection.management_secret_ref == "openbao://kv/litellm/mgmt/key",
    )
    try:
        LiteLLMConnection(
            name="gw2",
            base_url="https://gw.example",
            secret_ref="openbao://kv/a/key",
            management_secret_ref="sk-live-0123456789abcdef",
        )
        built = True
    except LiteLLMConnectionValidationError:
        built = False
    check("a connection cannot be built with a raw key as its management reference", not built)
    ok = LiteLLMConnection(
        name="gw3",
        base_url="https://gw.example",
        secret_ref="openbao://kv/a/key",
        management_secret_ref="openbao://kv/litellm/mgmt/key",
    )
    check(
        "a connection is built with a valid management reference",
        ok.management_secret_ref == "openbao://kv/litellm/mgmt/key",
    )


def test_management_reference_route() -> None:
    import contextlib as _contextlib
    import datetime as _dt

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.litellm import connection_routes as routes
    from app.litellm.connection_schema import LiteLLMConnectionValidationError

    org = uuid.uuid4()
    admin = AuthenticatedPrincipal(issuer="https://issuer", subject="admin")
    viewer = AuthenticatedPrincipal(issuer="https://issuer", subject="viewer")

    def principal(request: Any) -> Any:
        return {"admin": admin, "viewer": viewer}.get(request.headers.get("x-p", ""))

    def role(issuer: str, subject: str, organization_id: uuid.UUID) -> Any:
        if organization_id != org:
            return None
        return Role.ORGANIZATION_ADMIN if subject == "admin" else Role.VIEWER

    calls: list[dict[str, Any]] = []
    now = _dt.datetime.now(_dt.UTC)

    class Row:
        id, organization_id, name, base_url, status = (
            uuid.uuid4(),
            org,
            "gw",
            "https://gw.example",
            "active",
        )
        created_at = updated_at = now
        revoked_at = None
        secret_ref = "openbao://kv/litellm/inf/key"
        management_secret_ref = "openbao://kv/litellm/mgmt/key"

    def update_connection(session: Any, context: Any, connection_id: Any, **fields: Any) -> Any:
        calls.append(fields)
        if fields.get("management_secret_ref") == "bad":
            raise LiteLLMConnectionValidationError("management_secret_ref must be a reference")
        return Row()

    @_contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        yield object()

    saved = (routes.update_connection, routes.tenant_scoped_session_for)
    routes.update_connection, routes.tenant_scoped_session_for = update_connection, session_for
    try:
        app = FastAPI()
        app.include_router(
            routes.build_litellm_connection_router(
                lambda: None, principal_resolver=principal, role_lookup=role
            )
        )
        client = TestClient(app)
        path = f"/api/v1/organizations/{org}/connections/litellm/{uuid.uuid4()}"
        r = client.patch(
            path,
            json={"management_secret_ref": "openbao://kv/litellm/mgmt/key"},
            headers={"x-p": "admin"},
        )
        check(
            f"PATCH management_secret_ref as organization_admin: 200, passed to the audited update, never echoed ({r.status_code})",
            r.status_code == 200
            and calls[-1].get("management_secret_ref") == "openbao://kv/litellm/mgmt/key"
            and "management_secret_ref" not in r.text
            and "mgmt" not in r.text,
        )
        r = client.patch(path, json={"management_secret_ref": "bad"}, headers={"x-p": "admin"})
        check(f"an invalid management reference is 400 ({r.status_code})", r.status_code == 400)
        r = client.patch(path, json={"management_secret_ref": 5}, headers={"x-p": "admin"})
        check(
            f"a management reference that is not a string is 400 ({r.status_code})",
            r.status_code == 400,
        )
        count = len(calls)
        r = client.patch(
            path, json={"management_secret_ref": "openbao://kv/x/key"}, headers={"x-p": "viewer"}
        )
        check(
            f"a viewer cannot set it (403), and nothing is updated ({r.status_code})",
            r.status_code == 403 and len(calls) == count,
        )
    finally:
        routes.update_connection, routes.tenant_scoped_session_for = saved


# -- the binding store over a scripted session -----------------------------------------------


class _Nested:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return False


class _Session:
    def __init__(self, flush_error: Exception | None = None) -> None:
        self.added: list[Any] = []
        self.flush_error = flush_error

    def begin_nested(self) -> _Nested:
        return _Nested()

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        if self.flush_error is not None:
            raise self.flush_error


def _binding_store() -> Any:
    from app.serving import gateway_alias_binding_store as bs

    return bs


@contextlib.contextmanager
def _scripted_store(result: Any = None, error: Exception | None = None):
    bs = _binding_store()
    seen: dict[str, Any] = {"audits": [], "statements": []}

    def execute(session: Any, org: uuid.UUID, statement: Any) -> Any:
        seen["statements"].append((org, statement))
        if error is not None:
            raise error
        return result

    def audit(session: Any, **fields: Any) -> None:
        seen["audits"].append(fields)

    saved = (bs.execute_tenant_scoped, bs.write_audit_event)
    bs.execute_tenant_scoped, bs.write_audit_event = execute, audit
    try:
        yield bs, seen
    finally:
        bs.execute_tenant_scoped, bs.write_audit_event = saved


def test_binding_store() -> None:
    from sqlalchemy.exc import DBAPIError, IntegrityError

    from app.db.tenant_context import TenantContext
    from app.serving.serving_deployment_store import ServingDeploymentActor

    org = uuid.uuid4()
    context = TenantContext(organization_id=org)
    actor = ServingDeploymentActor(
        actor_type="worker", actor_id="gateway-registration", request_id="r-1"
    )
    fields = {
        "project_id": PROJECT,
        "deployment_id": DEPLOYMENT,
        "connection_id": CONNECTION,
        "engine_endpoint": "10.0.0.5:8000",
    }

    def error_of(fn: Any) -> str | None:
        try:
            fn()
        except _binding_store().GatewayAliasBindingError as exc:
            return exc.code
        return None

    with _scripted_store() as (bs, seen):
        session = _Session()
        binding = bs.begin_binding(session, context, actor, alias="acme/candidate-1", **fields)
        row = session.added[0] if session.added else None
        check(
            "begin: one registering row for this organization, deployment, connection, alias and RECORDED endpoint, by this actor",
            row is not None
            and row.state == "registering"
            and row.organization_id == org
            and (row.project_id, row.deployment_id, row.connection_id)
            == (PROJECT, DEPLOYMENT, CONNECTION)
            and row.alias == "acme/candidate-1"
            and row.engine_endpoint == "10.0.0.5:8000"
            and row.created_by == "worker:gateway-registration"
            and row.gateway_model_id is None
            and binding is row,
        )
        check(
            "begin is audited content-free",
            seen["audits"]
            == [
                {
                    "organization_id": org,
                    "actor_type": "worker",
                    "actor_id": "gateway-registration",
                    "action": "gateway_alias_binding.begin",
                    "resource_type": "gateway_alias_binding",
                    "resource_id": str(row.id),
                    "request_id": "r-1",
                }
            ],
        )
        for alias in ("Acme/x", "-x", "", "a" * 129, "a b", 5):
            session = _Session()
            code = error_of(
                lambda a=alias, s=session: bs.begin_binding(s, context, actor, alias=a, **fields)
            )
            check(
                f"begin refuses alias {alias!r} before any row (invalid_alias)",
                code == "invalid_alias" and session.added == [],
            )
        check(
            "an alias of 128 characters is accepted",
            error_of(
                lambda: bs.begin_binding(_Session(), context, actor, alias="a" * 128, **fields)
            )
            is None,
        )

        class Orig(Exception):
            pass

        for index in (
            "uq_gateway_alias_bindings_live_deployment",
            "uq_gateway_alias_bindings_live_alias",
        ):
            clash = IntegrityError(
                "insert", {}, Orig(f'duplicate key value violates unique constraint "{index}"')
            )
            check(
                f"a live-binding clash on {index} is binding_in_use",
                error_of(
                    lambda c=clash: bs.begin_binding(
                        _Session(c), context, actor, alias="a", **fields
                    )
                )
                == "binding_in_use",
            )
        other = IntegrityError(
            "insert",
            {},
            Orig('violates foreign key constraint "fk_gateway_alias_bindings_connection"'),
        )
        try:
            bs.begin_binding(_Session(other), context, actor, alias="a", **fields)
            passed = "no error"
        except IntegrityError:
            passed = "itself"
        except Exception as exc:  # noqa: BLE001 -- reported
            passed = type(exc).__name__
        check(f"any other integrity error propagates as itself ({passed})", passed == "itself")

    class Result:
        def __init__(self, rowcount: int) -> None:
            self.rowcount = rowcount

    binding = uuid.uuid4()
    for observed, state, code, ok in (
        ("registering", "registered", None, True),
        ("registering", "failed", "gateway_registration_failed", True),
        ("registering", "blocked", "management_key_not_capable", True),
        ("registered", "unregistered", None, True),
        ("registered", "unregister_failed", "gateway_unregister_failed", True),
        ("unregister_failed", "unregistered", None, True),
        ("unregister_failed", "unregister_failed", "gateway_unregister_failed", True),
        ("registering", "registered", "x_code", False),
        ("registering", "blocked", None, False),
        ("registering", "unregistered", None, False),
        ("registered", "blocked", "x", False),
        ("unregistered", "registered", None, False),
        ("failed", "registered", None, False),
        ("registering", "blocked", "Bad-Code", False),
        ("registering", "blocked", "a" * 65, False),
    ):
        with _scripted_store(Result(1)) as (bs, seen):
            got = error_of(
                lambda o=observed, st=state, c=code: bs.finish_binding(
                    _Session(),
                    context,
                    actor,
                    binding_id=binding,
                    observed=o,
                    state=st,
                    failure_code=c,
                    gateway_model_id="sovra-1" if st == "registered" else None,
                )
            )
            expected = None if ok else "invalid_request"
            check(
                f"finish {observed} -> {state} with code {code!r}: {expected or 'done'}",
                got == expected and (len(seen["statements"]) == 1) is ok,
            )
            if ok:
                org_used, statement = seen["statements"][0]
                params = statement.compile().params
                check(
                    f"finish {observed} -> {state}: one conditional UPDATE in this organization from the observed state, audited",
                    org_used == org
                    and params.get("organization_id_1") == org
                    and params.get("id_1") == binding
                    and params.get("state_1") == observed
                    and params.get("state") == state
                    and params.get("failure_code") == code
                    and (state != "registered" or params.get("gateway_model_id") == "sovra-1")
                    and seen["audits"][0]["action"] == f"gateway_alias_binding.{state}",
                )
    with _scripted_store(Result(0)) as (bs, seen):
        check(
            "a lost race (no row in the observed state) is state_changed",
            error_of(
                lambda: bs.finish_binding(
                    _Session(),
                    context,
                    actor,
                    binding_id=binding,
                    observed="registering",
                    state="registered",
                    gateway_model_id="m",
                )
            )
            == "state_changed"
            and seen["audits"] == [],
        )

    class Orig(Exception):
        pass

    with _scripted_store(
        error=DBAPIError("update", {}, Orig("gateway_alias_binding_transition_refused"))
    ) as (bs, seen):
        check(
            "the trigger's refusal is transition_refused",
            error_of(
                lambda: bs.finish_binding(
                    _Session(),
                    context,
                    actor,
                    binding_id=binding,
                    observed="registering",
                    state="registered",
                    gateway_model_id="m",
                )
            )
            == "transition_refused",
        )
    with _scripted_store(error=DBAPIError("update", {}, Orig("deadlock detected"))) as (bs, seen):
        try:
            bs.finish_binding(
                _Session(),
                context,
                actor,
                binding_id=binding,
                observed="registering",
                state="registered",
                gateway_model_id="m",
            )
            passed = "no error"
        except DBAPIError:
            passed = "itself"
        check("any other database error propagates as itself", passed == "itself")

    class Scalars:
        def scalars(self) -> list[str]:
            return ["b1", "b2"]

    with _scripted_store(Scalars()) as (bs, seen):
        rows = bs.live_bindings(_Session(), context, DEPLOYMENT)
        org_used, statement = seen["statements"][0]
        params = statement.compile().params
        check(
            "live bindings: this organization's registered / unregister_failed bindings of this deployment",
            rows == ["b1", "b2"]
            and org_used == org
            and params.get("organization_id_1") == org
            and params.get("deployment_id_1") == DEPLOYMENT
            and sorted(params.get("state_1") or []) == ["registered", "unregister_failed"]
            and "gateway_alias_bindings.organization_id = " in str(statement)
            and "gateway_alias_bindings.deployment_id = " in str(statement)
            and "!=" not in str(statement),
        )


def test_sql_registration_store() -> None:
    from sqlalchemy.exc import OperationalError
    from workers.deploy import gateway_registration_binding as gb
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import StoreUnavailable

    org = uuid.uuid4()
    opened: list[Any] = []
    log: list[tuple[str, Any]] = []

    @contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        opened.append((factory, context.organization_id))
        yield "session"

    class Conn:
        id, base_url, status, management_secret_ref = (
            CONNECTION,
            "https://gw.example",
            "active",
            "openbao://kv/m/key",
        )
        secret_ref = "openbao://kv/i/key"

    class Binding:
        def __init__(self, i: int) -> None:
            self.id, self.connection_id, self.gateway_model_id, self.state = (
                uuid.UUID(int=i),
                CONNECTION,
                f"sovra-{i}",
                "registered",
            )

    names = (
        "tenant_scoped_session_for",
        "get_deployment",
        "get_connection",
        "begin_binding",
        "finish_binding",
        "live_bindings",
        "_row",
    )
    saved = {n: getattr(gb, n) for n in names}
    gb.tenant_scoped_session_for = session_for
    gb.get_deployment = (
        lambda s, c, p, d: log.append(("deployment", (s, c.organization_id, p, d))) or "row"
    )
    gb._row = lambda row: f"value-of-{row}"
    gb.get_connection = (
        lambda s, c, i: log.append(("connection", (s, c.organization_id, i))) or Conn()
    )
    gb.begin_binding = lambda s, c, a, **f: log.append(("begin", (s, a.actor_id, f))) or Binding(7)
    gb.finish_binding = lambda s, c, a, **f: log.append(("finish", (s, a.actor_id, f)))
    gb.live_bindings = lambda s, c, d: [Binding(1), Binding(2)]
    try:
        store = gb.SqlRegistrationStore("factory", org, request_id="r-9")
        check(
            "a deployment is read in its own tenant session as a plain value",
            store.deployment(PROJECT, DEPLOYMENT) == "value-of-row"
            and log[-1] == ("deployment", ("session", org, PROJECT, DEPLOYMENT)),
        )
        value = store.connection(CONNECTION)
        check(
            "a connection leaves the session as references only (never the inference reference)",
            value
            == gb.ConnectionValue(
                str(CONNECTION), "https://gw.example", "active", "openbao://kv/m/key"
            )
            and "secret_ref"
            not in [
                f for f in gb.ConnectionValue.__dataclass_fields__ if f != "management_secret_ref"
            ],
        )
        check(
            "begin returns the new binding's id, as the gateway-registration actor",
            store.begin(alias="a") == uuid.UUID(int=7)
            and log[-1] == ("begin", ("session", "gateway-registration", {"alias": "a"})),
        )
        store.finish(uuid.UUID(int=7), observed="registering", state="registered")
        check(
            "finish passes the binding id and fields through",
            log[-1]
            == (
                "finish",
                (
                    "session",
                    "gateway-registration",
                    {
                        "binding_id": uuid.UUID(int=7),
                        "observed": "registering",
                        "state": "registered",
                    },
                ),
            ),
        )
        check(
            "live bindings leave the session as plain values",
            store.live(DEPLOYMENT)
            == [
                gb.LiveBinding(uuid.UUID(int=1), CONNECTION, "sovra-1", "registered"),
                gb.LiveBinding(uuid.UUID(int=2), CONNECTION, "sovra-2", "registered"),
            ],
        )
        check(
            "every call opens one session for this organization",
            opened and all(o == ("factory", org) for o in opened) and len(opened) == 5,
        )

        @contextlib.contextmanager
        def down(factory: Any, context: Any) -> Any:
            raise OperationalError("connect", {}, Exception("refused"))
            yield

        gb.tenant_scoped_session_for = down
        try:
            store.deployment(PROJECT, DEPLOYMENT)
            got = "no error"
        except StoreUnavailable:
            got = "StoreUnavailable"
        check("a database that cannot be reached is StoreUnavailable", got == "StoreUnavailable")
    finally:
        for n, v in saved.items():
            setattr(gb, n, v)
    try:
        gb.SqlRegistrationStore.from_environment({}, org, request_id="r")
        refused = False
    except ValueError:
        refused = True
    check("no database URL: the store refuses to build", refused)


# -- the per-deployment key in the secret source and controller --------------------------------


def test_openbao_deployment_key() -> None:
    from packages.litellm_client import secret_manager_integration as smi

    env = {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"}
    log: list[tuple[str, Any]] = []
    stored: dict[str, str] = {}

    def resolve(ref: str, *, config: Any) -> str:
        log.append(("resolve", ref))
        if "missing" in ref:
            raise smi.SecretNotFoundError("no such field")
        return "host-key"

    def store_ref(*, config: Any, mount: str, path: str, field: str, value: str) -> str:
        log.append(("store", (mount, path, field)))
        ref = f"openbao://{mount}/{path}/{field}"
        stored[ref] = value
        return ref

    def delete_ref(ref: str, *, config: Any) -> None:
        log.append(("delete", ref))

    saved = (smi.resolve_secret_ref, smi.store_secret_ref, smi.delete_secret_ref)
    smi.resolve_secret_ref, smi.store_secret_ref, smi.delete_secret_ref = (
        resolve,
        store_ref,
        delete_ref,
    )
    try:
        source = cli.OpenBaoSecretSource(env)
        deployment = str(uuid.uuid4())
        ref, key = source.deployment_key("openbao://secret/sovra/serving/api-key", deployment)
        ref2, key2 = source.deployment_key(
            "openbao://secret/sovra/serving/api-key", str(uuid.uuid4())
        )
        check(
            "the host reference is read first, then a fresh key is stored at <host path>/deployments/<id> (same mount and field)",
            log[:2]
            == [
                ("resolve", "openbao://secret/sovra/serving/api-key"),
                ("store", ("secret", f"sovra/serving/deployments/{deployment}", "api-key")),
            ]
            and ref == f"openbao://secret/sovra/serving/deployments/{deployment}/api-key",
        )
        check(
            "the key is the one stored, never the host key, and fresh for each deployment",
            stored[ref] == key
            and key != "host-key"
            and len(key) >= 40
            and key != key2
            and ref != ref2,
        )
        log.clear()
        try:
            source.deployment_key("openbao://secret/sovra/serving/missing", deployment)
            got = "minted"
        except smi.SecretNotFoundError:
            got = "refused"
        check(
            "a host reference OpenBao does not hold: nothing is minted or stored",
            got == "refused" and [k for k, _ in log] == ["resolve"],
        )
        try:
            source.deployment_key("openbao://secret/sovra/serving/api-key", "not-a-uuid")
            got = "minted"
        except ValueError:
            got = "refused"
        check("a deployment id that is not a UUID is refused", got == "refused")
        source.delete(ref)
        check("delete removes exactly that reference", log[-1] == ("delete", ref))
    finally:
        smi.resolve_secret_ref, smi.store_secret_ref, smi.delete_secret_ref = saved


def test_delete_secret_ref() -> None:
    from packages.litellm_client import secret_manager_integration as smi

    config = smi.OpenBaoConfig(address="https://bao.example", token="t")
    calls: list[tuple[str, str]] = []

    def request(cfg: Any, method: str, path: str, **kw: Any) -> Any:
        calls.append((method, path))
        if "gone" in path:
            raise smi.SecretNotFoundError("gone")
        if "denied" in path:
            raise smi.SecretManagerError("permission denied")
        return {}

    saved = smi._request
    smi._request = request
    try:
        smi.delete_secret_ref("openbao://secret/sovra/serving/deployments/x/api-key", config=config)
        check(
            "delete removes the path's metadata (every version)",
            calls == [("DELETE", "/v1/secret/metadata/sovra/serving/deployments/x")],
        )
        smi.delete_secret_ref("openbao://secret/gone/api-key", config=config)
        check(
            "a path that is already gone is not an error",
            calls[-1] == ("DELETE", "/v1/secret/metadata/gone"),
        )
        try:
            smi.delete_secret_ref("openbao://secret/denied/api-key", config=config)
            got = "swallowed"
        except smi.SecretManagerError:
            got = "raised"
        check("any other secret-store failure is raised (the caller records it)", got == "raised")
    finally:
        smi._request = saved


def test_controller_key_deletion() -> None:
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import ServingController

    class Fake:
        def __init__(self, fail: bool = False) -> None:
            self.deleted: list[str] = []
            self.logs: list[tuple[str, str, Any]] = []
            self.fail = fail
            self._secrets = self

        def delete(self, reference: str) -> None:
            if reference is None:
                raise AssertionError("delete(None)")
            if self.fail:
                raise RuntimeError("bao down")
            self.deleted.append(reference)

        def _log(self, level: str, event: str, deployment: Any) -> None:
            self.logs.append((level, event, deployment))

    fake = Fake()
    ServingController._delete_engine_key(fake, None, "d1")
    check(
        "no key reference: nothing to delete, nothing logged",
        fake.deleted == [] and fake.logs == [],
    )
    ServingController._delete_engine_key(fake, "openbao://s/p/deployments/d/k", "d1")
    check(
        "a key reference is deleted and logged by code only",
        fake.deleted == ["openbao://s/p/deployments/d/k"]
        and fake.logs == [("info", "engine_key_deleted", "d1")],
    )
    failing = Fake(fail=True)
    ServingController._delete_engine_key(failing, "openbao://s/p/deployments/d/k", "d1")
    check(
        "a failed delete is best effort: logged, never raised",
        failing.logs == [("warning", "engine_key_delete_failed", "d1")],
    )


def test_stop_closes_bindings_only_when_terminated() -> None:
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import ServingOutcome

    @dataclass
    class Row:
        state: str

    for label, result, expected in (
        ("a clean stop (TERMINATED)", ServingOutcome("TERMINATED", None, Row("terminated")), True),
        (
            "a record state that is not exactly terminated",
            ServingOutcome("TERMINATED", None, Row("Terminated")),
            False,
        ),
        (
            "a lost controller's stop (FAILED controller_lost, record terminated)",
            ServingOutcome("FAILED", "controller_lost", Row("terminated")),
            True,
        ),
        (
            "a stop that could not confirm (record still ready)",
            ServingOutcome("BLOCKED", "stop_unconfirmed", Row("ready")),
            False,
        ),
        ("a stop with no record", ServingOutcome("BLOCKED", "deployment_not_found", None), False),
        ("not a stop outcome", object(), False),
    ):
        check(
            f"{label}: gateway bindings unregistered = {expected}",
            cli._closed_by_stop(result) is expected,
        )


# -- migration 0068, as alembic renders it offline ---------------------------------------------


def _alembic_sql(action: str, revisions: str) -> str:
    import os
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check(
        f"alembic {action} {revisions} --sql renders ({result.stderr[-200:]})",
        result.returncode == 0,
    )
    return result.stdout


def test_migration_0068_offline() -> None:
    up = _alembic_sql("upgrade", "0067_training_metric_attempts:0068_gateway_alias_bindings")
    down = _alembic_sql("downgrade", "0068_gateway_alias_bindings:0067_training_metric_attempts")
    check(
        "0068 adds the deployment's engine key reference and makes it immutable in the lifecycle trigger",
        "ALTER TABLE serving_deployments ADD COLUMN engine_key_ref VARCHAR(512);" in up
        and "OR NEW.engine_key_ref IS DISTINCT FROM OLD.engine_key_ref OR NOT ((OLD.state = NEW.state"
        in up,
    )
    check(
        "0068 adds the nullable management reference and the (organization_id, id) key the bindings point at",
        "ALTER TABLE litellm_connections ADD COLUMN management_secret_ref VARCHAR(512);" in up
        and "ADD CONSTRAINT uq_litellm_connections_org_id UNIQUE (organization_id, id)" in up,
    )
    check(
        "the binding table: composite foreign keys to the deployment and connection of the SAME organization",
        "CREATE TABLE gateway_alias_bindings" in up
        and "FOREIGN KEY(organization_id, deployment_id) REFERENCES serving_deployments (organization_id, id) ON DELETE RESTRICT"
        in up
        and "FOREIGN KEY(organization_id, connection_id) REFERENCES litellm_connections (organization_id, id) ON DELETE RESTRICT"
        in up,
    )
    check(
        "the binding table's states, alias form and failure-code rule",
        "state IN ('registering', 'registered', 'failed', 'blocked', 'unregistered', 'unregister_failed')"
        in up
        and "alias ~ '^[a-z0-9][a-z0-9._/-]{0,127}$'" in up
        and "(state IN ('failed', 'blocked', 'unregister_failed')) = (failure_code IS NOT NULL)"
        in up,
    )
    check(
        "at most one live binding per deployment and connection, and per alias and connection",
        "CREATE UNIQUE INDEX uq_gateway_alias_bindings_live_deployment ON gateway_alias_bindings (deployment_id, connection_id) WHERE state IN ('registering', 'registered')"
        in up
        and "CREATE UNIQUE INDEX uq_gateway_alias_bindings_live_alias ON gateway_alias_bindings (connection_id, alias) WHERE state IN ('registering', 'registered')"
        in up,
    )
    check(
        "the guard trigger: no delete, identity immutable, only the allowed transitions, registered needs its model id",
        "CREATE TRIGGER gateway_alias_bindings_guard BEFORE UPDATE OR DELETE ON gateway_alias_bindings"
        in up
        and "RAISE EXCEPTION 'gateway_alias_binding_immutable'" in up
        and "OR (NEW.state = 'registered' AND NEW.gateway_model_id IS NULL)" in up
        and "(OLD.state = 'registering' AND NEW.state IN ('registered', 'failed', 'blocked'))"
        in up,
    )
    check(
        "Law 18: ENABLE + FORCE row-level security and the tenant_isolation policy",
        "ALTER TABLE gateway_alias_bindings ENABLE ROW LEVEL SECURITY;" in up
        and "ALTER TABLE gateway_alias_bindings FORCE ROW LEVEL SECURITY;" in up
        and "CREATE POLICY tenant_isolation ON gateway_alias_bindings FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);"
        in up,
    )
    check(
        "the app role may read, insert and update only the outcome columns, never delete",
        'GRANT SELECT, INSERT ON gateway_alias_bindings TO "sovra_app";' in up
        and 'GRANT UPDATE (state, failure_code, gateway_model_id, updated_at) ON gateway_alias_bindings TO "sovra_app";'
        in up
        and "DELETE" not in up.split("GRANT", 1)[1].split(";")[0],
    )
    check(
        "downgrade refuses while a binding is live, then removes everything and restores 0055's lifecycle",
        "RAISE EXCEPTION 'gateway_alias_bindings_live'" in down
        and "DROP TABLE gateway_alias_bindings;" in down
        and "ALTER TABLE litellm_connections DROP CONSTRAINT uq_litellm_connections_org_id;" in down
        and "ALTER TABLE litellm_connections DROP COLUMN management_secret_ref;" in down
        and "ALTER TABLE serving_deployments DROP COLUMN engine_key_ref;" in down
        and "engine_key_ref IS DISTINCT FROM" not in down
        and "CREATE OR REPLACE FUNCTION serving_deployments_lifecycle()" in down
        and down.index("RAISE EXCEPTION 'gateway_alias_bindings_live'")
        < down.index("DROP TABLE gateway_alias_bindings;"),
    )


def test_connection_edits_more() -> None:
    from app.litellm import connection_crud as crud
    from app.litellm.connection_schema import LiteLLMConnection, LiteLLMConnectionValidationError

    try:
        LiteLLMConnection(name="", base_url="https://gw.example", secret_ref="openbao://kv/a/key")
        built = True
    except (LiteLLMConnectionValidationError, ValueError):
        built = False
    check("a connection is never built with an empty name", not built)
    odd = LiteLLMConnection(
        name="gw", base_url="https://gw.example", secret_ref="openbao://kv/a/key", status="active"
    )
    odd.status = "REVOKED"
    try:
        crud.apply_edits(
            odd,
            name=None,
            base_url=None,
            secret_ref=None,
            management_secret_ref="openbao://kv/m/key",
        )
        edited = True
    except crud.ConnectionStateError:
        edited = False
    check("only the exact revoked state closes a connection to edits", edited)

    row = LiteLLMConnection(
        name="gw", base_url="https://gw.example", secret_ref="openbao://kv/a/key", status="active"
    )
    audits: list[dict[str, Any]] = []
    saved = (crud._fetch_or_raise, crud.write_audit_event)
    crud._fetch_or_raise = lambda session, context, connection_id: row
    crud.write_audit_event = lambda session, **f: audits.append(f)
    try:
        from app.db.tenant_context import TenantContext

        org = uuid.uuid4()
        actor = crud.ActorInfo(actor_type="user", actor_id="u-1", request_id="r-1")
        got = crud.update_connection(
            "s",
            TenantContext(organization_id=org),
            CONNECTION,
            management_secret_ref="openbao://kv/m/key",
            actor=actor,
        )
        check(
            "update_connection sets the management reference on the row it returns, audited as an update",
            got is row
            and row.management_secret_ref == "openbao://kv/m/key"
            and [a["action"] for a in audits] == ["litellm_connection.update"]
            and audits[0]["resource_id"] == str(row.id),
        )
    finally:
        crud._fetch_or_raise, crud.write_audit_event = saved


def test_route_refusals() -> None:
    import contextlib as _contextlib
    import datetime as _dt

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.litellm import connection_routes as routes
    from app.litellm.connection_crud import ConnectionNotFoundError, ConnectionStateError

    org = uuid.uuid4()
    admin = AuthenticatedPrincipal(issuer="https://issuer", subject="admin")
    now = _dt.datetime.now(_dt.UTC)

    class Row:
        id, organization_id, name, base_url, status = (
            uuid.uuid4(),
            org,
            "gw",
            "https://gw.example",
            "active",
        )
        created_at = updated_at = now
        revoked_at = None

    outcome: list[Any] = [Row()]

    def update_connection(session: Any, context: Any, connection_id: Any, **fields: Any) -> Any:
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]

    @_contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        yield object()

    saved = (routes.update_connection, routes.tenant_scoped_session_for)
    routes.update_connection, routes.tenant_scoped_session_for = update_connection, session_for
    try:
        app = FastAPI()
        app.include_router(
            routes.build_litellm_connection_router(
                lambda: None,
                principal_resolver=lambda r: admin,
                role_lookup=lambda i, s, o: Role.ORGANIZATION_ADMIN if o == org else None,
            )
        )
        client = TestClient(app)
        path = f"/api/v1/organizations/{org}/connections/litellm/{uuid.uuid4()}"
        body = {"management_secret_ref": "openbao://kv/m/key"}
        r = client.patch(path, json=body)
        doc = r.json() if r.status_code == 200 else {}
        check(
            f"a successful PATCH answers the connection document (200, no secret reference) ({r.status_code})",
            r.status_code == 200
            and doc.get("id") == str(Row.id)
            and doc.get("name") == "gw"
            and doc.get("status") == "active",
        )
        for exc, status in (
            (ConnectionNotFoundError("x"), 404),
            (ConnectionStateError("revoked"), 409),
        ):
            outcome[0] = exc
            r = client.patch(path, json=body)
            check(
                f"{type(exc).__name__} on PATCH is {status} ({r.status_code})",
                r.status_code == status,
            )
    finally:
        routes.update_connection, routes.tenant_scoped_session_for = saved


def test_gateway_ports() -> None:
    from packages.litellm_client import gateway_model_registration as gmr_mod
    from packages.litellm_client import litellm_registration_capability_detection as det

    seen: list[tuple[str, Any]] = []

    class State:
        value = "management_capable"

    class Result:
        state = State()

    saved = (det.detect_registration_capability, gmr_mod.register_model, gmr_mod.unregister_model)
    det.detect_registration_capability = lambda **kw: seen.append(("detect", kw)) or Result()
    gmr_mod.register_model = lambda **kw: seen.append(("register", kw)) or "registered-answer"
    gmr_mod.unregister_model = lambda **kw: seen.append(("unregister", kw)) or "unregistered-answer"
    try:
        env = {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"}
        given = ConnectionPolicy(name="given", allowed_schemes=frozenset({"https"}))
        store, resolve, detect, register, unregister, probe, remove, listed = cli._gateway_ports(
            env, uuid.uuid4(), "the-store", given
        )
        check("the injected store is used", store == "the-store")
        check(
            "detect answers the capability state's value",
            detect("https://gw.example", "openbao://kv/m/key") == "management_capable",
        )
        check(
            "detect asks FTF-1201's check with the connection's base url, the management reference and the given policy",
            seen[-1][0] == "detect"
            and seen[-1][1]["base_url"] == "https://gw.example"
            and seen[-1][1]["secret_ref"] == "openbao://kv/m/key"
            and seen[-1][1]["policy"] is given,
        )
        check(
            "register passes everything through under the given policy",
            register(alias="a") == "registered-answer"
            and seen[-1] == ("register", {"policy": given, "alias": "a"}),
        )
        check(
            "unregister passes everything through under the given policy",
            unregister(gateway_model_id="m") == "unregistered-answer"
            and seen[-1] == ("unregister", {"policy": given, "gateway_model_id": "m"}),
        )
        _, _, _, register, _, _, _, _ = cli._gateway_ports(env, uuid.uuid4(), "the-store", None)
        register(alias="a")
        policy = seen[-1][1]["policy"]
        check(
            "without a given policy: the https-only registration policy, no private allowlist",
            policy.name == "litellm-model-registration"
            and policy.allowed_schemes == frozenset({"https"})
            and not policy.explicit_private_allowlist,
        )
    finally:
        det.detect_registration_capability, gmr_mod.register_model, gmr_mod.unregister_model = saved


def test_states_compared_exactly() -> None:
    """Every state the registration reads is compared exactly as recorded: a variant in case or
    spacing is not the expected state, so it never opens a path."""
    for label, store, calls, code in (
        (
            "a deployment state READY",
            Store(deployment_row=Deployment(state="READY")),
            Calls(),
            "deployment_not_ready",
        ),
        (
            "a connection status ACTIVE",
            Store(connection_row=Connection(status="ACTIVE")),
            Calls(),
            "connection_not_active",
        ),
        (
            "a provider LOCAL_NVIDIA",
            Store(deployment_row=Deployment(serving_provider="LOCAL_NVIDIA")),
            Calls(),
            "engine_key_not_readable_by_controller",
        ),
        (
            "a capability MANAGEMENT_CAPABLE",
            Store(),
            Calls(capability="MANAGEMENT_CAPABLE"),
            "management_key_unavailable",
        ),
    ):
        outcome = run_register(store, calls)
        check(
            f"{label} is not the expected state: BLOCKED {code}",
            outcome.status == "BLOCKED" and outcome.code == code and not outcome.ok,
        )
    store, calls = Store(), Calls(gateway_answer=gmr.GatewayAnswer("REGISTERED"))
    outcome = run_register(store, calls)
    check(
        "a gateway answer REGISTERED (not exactly registered) is never recorded as registered",
        not outcome.ok and all(f.get("state") != "registered" for _, f in store.finished),
    )
    for answer, expected in (
        (gmr.GatewayAnswer("REGISTERED"), ("FAILED", "gateway_registration_failed")),
        (gmr.GatewayAnswer("blocked"), ("FAILED", "gateway_registration_failed")),
        (gmr.GatewayAnswer("failed"), ("FAILED", "gateway_registration_failed")),
        (gmr.GatewayAnswer("weird", "gateway_unavailable"), ("FAILED", "gateway_unavailable")),
        (gmr.GatewayAnswer("BLOCKED", "gateway_unavailable"), ("FAILED", "gateway_unavailable")),
        (gmr.GatewayAnswer(" blocked", "gateway_unavailable"), ("FAILED", "gateway_unavailable")),
    ):
        store = Store()
        outcome = run_register(store, Calls(gateway_answer=answer))
        check(
            f"an untyped gateway answer {answer} is recorded {expected}, never a state taken from it",
            (outcome.status, outcome.code) == expected
            and store.finished[-1][1]
            == {"observed": "registering", "state": "failed", "failure_code": expected[1]},
        )
    live = Live(uuid.uuid4(), "c1", "sovra-1")
    store = Store(live_rows=[live])
    outcomes = gr.unregister(
        store=store,
        resolve=Calls().resolve,
        gateway_unregister=lambda **_: gmr.GatewayAnswer("UNREGISTERED"),
        gateway_remove=lambda **_: gmr.GatewayAnswer("unregistered"),
        gateway_listed=lambda **_: None,  # the list unreadable: unknown, never gone
        deployment_id=DEPLOYMENT,
    )
    check(
        "an unregister answer UNREGISTERED (not exactly unregistered) is recorded unregister_failed",
        [o.status for o in outcomes] == ["FAILED"]
        and store.finished[0][1]["state"] == "unregister_failed",
    )


def test_registration_store_from_environment() -> None:
    from workers.deploy import gateway_registration_binding as gb

    built: list[Any] = []
    saved = (gb.create_platform_engine, gb.install_tenant_pool_reset_guard)
    gb.create_platform_engine = lambda url: built.append(url) or "engine"
    gb.install_tenant_pool_reset_guard = lambda engine: built.append(("guard", engine))
    try:
        org = uuid.uuid4()
        store = gb.SqlRegistrationStore.from_environment(
            {"SOVRA_DATABASE_URL": "postgresql+psycopg://app@db/x"}, org, request_id="req-42"
        )
        check(
            "from the environment: the app-role URL, the tenant pool guard, this organization and request id",
            built == ["postgresql+psycopg://app@db/x", ("guard", "engine")]
            and store._context.organization_id == org
            and store._actor.request_id == "req-42"
            and store._actor.actor_id == "gateway-registration",
        )
    finally:
        gb.create_platform_engine, gb.install_tenant_pool_reset_guard = saved


def test_sql_row_carries_its_key_reference() -> None:
    """The SQL store hands the controller the deployment's key REFERENCE as recorded (stop and the
    lost-controller path delete exactly that key; registration resolves exactly that key)."""
    from workers.deploy import serving_store_binding as binding

    from app.serving.serving_deployment_store import ServingDeployment

    deployment = uuid.uuid4()
    ref = f"openbao://secret/sovra/serving/deployments/{deployment}/api-key"
    for recorded in (ref, None):
        row = binding._row(
            ServingDeployment(
                id=deployment,
                project_id=uuid.uuid4(),
                model_version_id=uuid.uuid4(),
                deployment_key="d-1",
                serving_provider="local_nvidia",
                serving_config_sha256="0" * 64,
                weights_digest="sha256:" + "0" * 64,
                vllm_version="0.34.0",
                endpoint="127.0.0.1:8000",
                health_endpoint="127.0.0.1:8001",
                provider_ref="lease",
                state="ready",
                failure_code=None,
                engine_key_ref=recorded,
            )
        )
        check(
            f"the SQL store's row carries the recorded key reference {recorded!r}",
            row.engine_key_ref == recorded and row.id == str(deployment),
        )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
