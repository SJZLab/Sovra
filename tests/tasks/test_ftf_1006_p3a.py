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

# mypy: disable-error-code="no-untyped-call,no-any-return,attr-defined,arg-type,union-attr,index,var-annotated"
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

    def __call__(self, url: str, policy: ConnectionPolicy, **kw: Any) -> GuardedResponse:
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
        gateway = Gateway((200, {}), second, (200, {}))
        answer = do_register(gateway)
        check(
            f"a read-back with {label} is failed gateway_registration_unverified, never registered, and the unconfirmed model is deleted again",
            answer == gmr.GatewayAnswer("failed", "gateway_registration_unverified")
            and len(gateway.calls) == 3
            and gateway.calls[2]["url"] == "https://gw.example/model/delete"
            and json.loads(gateway.calls[2]["body"]) == {"id": "sovra-abc"},
        )
    for exc, code in (
        (OutboundPolicyError("denied"), "gateway_destination_denied"),
        (OutboundGuardError("down"), "gateway_unavailable"),
    ):
        check(
            f"a {type(exc).__name__} on /model/new is blocked {code}",
            do_register(Gateway(exc)) == gmr.GatewayAnswer("blocked", code),
        )
        gateway = Gateway((200, {}), exc, (200, {}))
        check(
            f"a {type(exc).__name__} on the read-back is blocked {code}, and the model is deleted again",
            do_register(gateway) == gmr.GatewayAnswer("blocked", code)
            and len(gateway.calls) == 3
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


@dataclass
class Calls:
    capability: str = "management_capable"
    gateway_answer: gmr.GatewayAnswer = gmr.GatewayAnswer("registered")
    served: str | None = "served-base"
    secret_error: bool = False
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


PROJECT, DEPLOYMENT, CONNECTION = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def run_register(
    store: Store, calls: Calls, alias: str = "acme/candidate-1"
) -> gr.RegistrationOutcome:
    return gr.register(
        store=store,
        resolve=calls.resolve,
        detect=calls.detect,
        gateway_register=calls.gateway_register,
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
            "REGISTERED", None, str(store.binding), "acme/candidate-1", model_id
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
