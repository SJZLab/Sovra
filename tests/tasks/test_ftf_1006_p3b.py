#!/usr/bin/env python3
# mypy: disable-error-code="no-untyped-call,no-any-return,attr-defined,arg-type,union-attr,index,var-annotated,func-returns-value,assignment,misc"
# ruff: noqa: E501
"""FTF-1006-P3b negative-test proof: a registered alias is `registered` only after a tool call went
through the organization's LiteLLM gateway (FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 68,
77, 81; the LiteLLM half of "Real tool-call parser/template outputs valid names/arguments through
serving and LiteLLM").

No DB or network: the gateway is a scripted `gateway_fetch`, the store and the ports are the
P3a task proof's fakes (tests/tasks/test_ftf_1006_p3a.py). The live path is proven against the
real proxy by tests/integration/test_ftf_1006_p3b_tool_call_litellm.py.

- `ToolCallCompatibility.check_gateway`: the alias, the management key, three steps (auto, forced,
  tool result) at <gateway>/v1/chat/completions, each request tagged as the registration probe
  (`user` and `metadata.tags`), no `max_tokens`; every malformed answer is refused with its code;
- `gateway_http`: the probe's transport is `gateway_fetch` under the connection's policy; a call
  that cannot be made is status 0, never an exception;
- `remove_model`: `unregistered` only when the gateway's own model list no longer holds the id;
  every other answer is `gateway_model_residue` (Law 17);
- `register`: the probe runs after the read-back for every version but exactly `not_served`; a
  failed probe removes the model and records `gateway_tool_call_unverified` (the probe's code as
  the cause), or `gateway_model_residue` with the gateway model id kept on the row; a passed probe
  is `registered` with `tool_calls: verified`; no key in any answer or row;
- a dropped connection (http.client) on any registration call is an outage, never a crash;
- the command's ports bind the probe and the removal to the connection's policy.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import test_ftf_1006_p3a as p3a  # noqa: E402
from packages.litellm_client import gateway_model_registration as gmr  # noqa: E402
from packages.security.outbound_guard import (  # noqa: E402
    OutboundGuardError,
    OutboundPolicyError,
)
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy import gateway_registration as gr  # noqa: E402
from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)

FAILURES: list[str] = []
CID = "FTF-1006-P3b"
ALIAS = "acme/candidate-1"
BASE = "https://gw.example"
KEY = p3a.MGMT_KEY


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- check_gateway against a scripted chat endpoint ----------------------------------------------


def nonce_of(body: dict[str, Any]) -> str:
    text = next(m["content"] for m in body["messages"] if m["role"] == "user")
    return text.split("order ", 1)[1].split("?", 1)[0]


def good_call(body: dict[str, Any]) -> dict[str, Any]:
    arguments = json.dumps({"order_id": nonce_of(body), "include_history": True})
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": tcv.TOOL_NAME, "arguments": arguments},
            }
        ],
    }


def answer(message: dict[str, Any], finish: str, model: str = ALIAS) -> dict[str, Any]:
    return {
        "model": model,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14},
    }


class Chat:
    """A gateway alias: `fault(step, body)` may replace the answer of a step."""

    def __init__(self, fault: Any = None) -> None:
        self.fault = fault
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, *, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, bytes]:
        document = json.loads(body or b"{}")
        self.requests.append({"method": method, "url": url, "headers": headers, "body": document})
        if document["messages"][-1]["role"] == "tool":
            step = "tool_result"
            reply = answer({"role": "assistant", "content": "It shipped."}, "stop")
        else:
            step = "tool_call_auto" if document.get("tool_choice") == "auto" else "tool_call"
            reply = answer(good_call(document), "tool_calls")
        if self.fault is not None:
            replaced = self.fault(step, document, reply)
            if replaced is not None:
                return replaced
        return 200, json.dumps(reply).encode()


def probe(chat: Chat, base: str = BASE) -> tcv.TargetReport:
    return tcv.ToolCallCompatibility(http=chat).check_gateway(
        base_url=base, model=ALIAS, api_key=KEY
    )


def test_check_gateway_requests() -> None:
    chat = Chat()
    report = probe(chat, BASE + "/")
    check(
        "a gateway alias that answers every step correctly is compatible, target litellm",
        report.ok is True and report.code == "compatible" and report.target == "litellm",
    )
    check(
        "three steps, in order: the AUTO call, the forced call, the tool result",
        [name for name, _ in report.steps] == ["tool_call_auto", "tool_call", "tool_result"]
        and len(chat.requests) == 3,
    )
    check(
        "every request is a POST to <gateway>/v1/chat/completions with the management key",
        all(
            r["method"] == "POST"
            and r["url"] == "https://gw.example/v1/chat/completions"
            and r["headers"]
            == {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
            for r in chat.requests
        ),
    )
    bodies = [r["body"] for r in chat.requests]
    check(
        "every request names the ALIAS and carries the probe tag as `user` and `metadata.tags`",
        all(
            b["model"] == ALIAS
            and b["user"] == "sovra-registration-probe"
            and b["metadata"] == {"tags": ["sovra-registration-probe"]}
            for b in bodies
        )
        and tcv.PROBE_TAG == "sovra-registration-probe",
    )
    check(
        "no request carries max_tokens (the serving front injects the deployment's own cap)",
        all("max_tokens" not in b for b in bodies),
    )
    check(
        "the first call is tool_choice auto, the second forces the probe function, the third returns the tool result",
        bodies[0]["tool_choice"] == "auto"
        and bodies[1]["tool_choice"]
        == {"type": "function", "function": {"name": "lookup_order_status"}}
        and bodies[2]["messages"][-1]["role"] == "tool"
        and "tool_choice" not in bodies[2],
    )
    check(
        "every request advertises the one fixed probe tool",
        all(b["tools"] == tcv._tools() for b in bodies),
    )
    serving = Chat()
    tcv.ToolCallCompatibility(http=serving).check_serving(
        serving_endpoint="10.0.0.5:8000", served_model_name=ALIAS, serving_api_key="k"
    )
    check(
        "the serving check is unchanged: no probe tag, max_tokens bounded",
        all(
            "user" not in r["body"]
            and "metadata" not in r["body"]
            and r["body"]["max_tokens"] == 256
            for r in serving.requests
        ),
    )


def on(step: str, replace: Any) -> Any:
    def fault(name: str, body: dict[str, Any], reply: dict[str, Any]) -> Any:
        return replace(body, reply) if name == step else None

    return fault


def with_message(message: Any, finish: str = "tool_calls") -> Any:
    def replace(body: dict[str, Any], reply: dict[str, Any]) -> Any:
        built = message(body) if callable(message) else message
        return 200, json.dumps(answer(built, finish)).encode()

    return replace


def call_with(**function: Any) -> Any:
    def build(body: dict[str, Any]) -> dict[str, Any]:
        message = good_call(body)
        message["tool_calls"][0]["function"].update(function)
        return message

    return build


def test_check_gateway_refusals() -> None:
    text_json = lambda b: {  # noqa: E731
        "role": "assistant",
        "content": json.dumps(
            {"name": tcv.TOOL_NAME, "arguments": {"order_id": nonce_of(b), "include_history": True}}
        ),
    }
    markup = lambda b: {  # noqa: E731
        "role": "assistant",
        "content": "<tool_call>" + json.dumps({"name": tcv.TOOL_NAME}) + "</tool_call>",
    }
    cases = (
        ("text JSON impersonating the call (AUTO)", on("tool_call_auto", with_message(text_json, "stop")), "tool_call_in_text"),
        ("tool-call markup in content (a wrong parser, AUTO)", on("tool_call_auto", with_message(markup, "stop")), "tool_call_in_text"),
        ("text JSON on the forced call", on("tool_call", with_message(text_json, "stop")), "tool_call_in_text"),
        ("plain text, no call", on("tool_call_auto", with_message({"role": "assistant", "content": "ok"}, "stop")), "tool_call_not_issued"),
        ("a call cut short (finish length)", on("tool_call_auto", with_message(good_call, "length")), "tool_call_truncated"),
        ("another function's name", on("tool_call_auto", with_message(call_with(name="other"))), "tool_name_invalid"),
        ("arguments violating the schema (a string for a boolean)", on("tool_call", with_message(lambda b: call_with(arguments=json.dumps({"order_id": nonce_of(b), "include_history": "yes"}))(b))), "tool_arguments_invalid"),
        ("arguments with an extra key", on("tool_call_auto", with_message(lambda b: call_with(arguments=json.dumps({"order_id": nonce_of(b), "include_history": True, "x": 1}))(b))), "tool_arguments_invalid"),
        ("arguments without the prompt's nonce", on("tool_call_auto", with_message(call_with(arguments=json.dumps({"order_id": "other", "include_history": True})))), "tool_arguments_invalid"),
        ("arguments not a JSON string", on("tool_call_auto", with_message(call_with(arguments={"order_id": "x"}))), "tool_arguments_invalid"),
        ("two calls", on("tool_call_auto", with_message(lambda b: {**good_call(b), "tool_calls": good_call(b)["tool_calls"] * 2})), "tool_call_invalid"),
        ("the answer names another model (not the alias)", on("tool_call_auto", lambda b, r: (200, json.dumps({**r, "model": "served-base"}).encode())), "tool_call_response_invalid"),
        ("no usage", on("tool_call_auto", lambda b, r: (200, json.dumps({k: v for k, v in r.items() if k != "usage"}).encode())), "tool_call_usage_invalid"),
        ("a gateway error (500)", on("tool_call_auto", lambda b, r: (500, b"{}")), "tool_call_request_failed"),
        ("a request the transport could not make (status 0)", on("tool_call", lambda b, r: (0, b"")), "tool_call_request_failed"),
        ("a body that is not JSON", on("tool_call_auto", lambda b, r: (200, b"<html>")), "tool_call_response_invalid"),
        ("the tool result answered with another call", on("tool_result", with_message(good_call, "tool_calls")), "tool_result_not_consumed"),
        ("the tool result cut short", on("tool_result", with_message({"role": "assistant", "content": "It"}, "length")), "tool_result_not_consumed"),
    )  # fmt: skip
    for label, fault, code in cases:
        report = probe(Chat(fault))
        check(
            f"{label}: refused {code}, never compatible",
            report.ok is False and report.code == code and report.target == "litellm",
        )
    for base in ("gw.example", "https://user:<pw>@gw.example", "ftp://gw.example"):
        chat = Chat()
        report = probe(chat, base)
        check(
            f"a gateway base {base!r} is refused before any request",
            report.code == "target_url_invalid" and chat.requests == [],
        )


# -- gateway_http and remove_model against a scripted gateway_fetch ------------------------------


def test_gateway_http() -> None:
    policy = ConnectionPolicy(name="conn", allowed_schemes=frozenset({"https"}))
    gateway = p3a.Gateway((201, b"raw-body"))
    with p3a.scripted(gateway):
        result = gmr.gateway_http(policy)(
            "POST", "https://gw.example/v1/chat/completions", headers={"A": "b"}, body=b"{}"
        )
    sent = gateway.calls[0]
    check(
        "the probe transport is gateway_fetch under the connection's policy, the probe timeout, and answers (status, body)",
        result == (201, b"raw-body")
        and sent["url"] == "https://gw.example/v1/chat/completions"
        and sent["policy"] is policy
        and sent["method"] == "POST"
        and sent["headers"] == {"A": "b"}
        and sent["body"] == b"{}"
        and sent["timeout"] == gmr.PROBE_TIMEOUT_S == 120.0,
    )
    for exc in (
        OutboundPolicyError("denied"),
        OutboundGuardError("down"),
        http.client.RemoteDisconnected("dropped"),
    ):
        with p3a.scripted(p3a.Gateway(exc)):
            result = gmr.gateway_http(policy)("POST", "https://gw.example/x", headers={})
        check(f"a {type(exc).__name__} is status 0, never raised", result == (0, b""))


def removal(*answers: Any) -> tuple[gmr.GatewayAnswer, p3a.Gateway]:
    gateway = p3a.Gateway(*answers)
    with p3a.scripted(gateway):
        return (
            gmr.remove_model(
                base_url="https://gw.example/",
                management_key=KEY,
                policy=p3a.POLICY,
                gateway_model_id="sovra-abc",
            ),
            gateway,
        )


def listing(*ids: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"data": [{"model_name": "m", "model_info": {"id": i}} for i in ids]}


def test_remove_model() -> None:
    got, gateway = removal((200, {}), listing("sovra-other", "sovra-abcd"))
    check(
        "a delete the gateway's own model list confirms (the id in no entry) is unregistered",
        got == gmr.GatewayAnswer("unregistered")
        and [c["url"] for c in gateway.calls]
        == ["https://gw.example/model/delete", "https://gw.example/model/info"]
        and json.loads(gateway.calls[0]["body"]) == {"id": "sovra-abc"}
        and gateway.calls[1]["method"] == "GET"
        and gateway.calls[1]["headers"]["Authorization"] == f"Bearer {KEY}",
    )
    got, _ = removal((200, {}), listing())
    check("an empty model list confirms the removal", got == gmr.GatewayAnswer("unregistered"))
    residue = gmr.GatewayAnswer("failed", "gateway_model_residue")
    for label, answers, calls in (
        ("the delete refused (500)", ((500, {}),), 1),
        ("the delete refused (403)", ((403, {}),), 1),
        ("the delete unreachable", (OutboundGuardError("down"),), 1),
        ("the delete dropped mid-answer", (http.client.RemoteDisconnected("x"),), 1),
        ("the id still listed", ((200, {}), listing("sovra-other", "sovra-abc")), 2),
        ("the list refused (400)", ((200, {}), (400, {"data": []})), 2),
        ("the list not JSON", ((200, {}), (200, b"<html>")), 2),
        ("the list without data", ((200, {}), (200, {"models": []})), 2),
        ("an entry without model_info", ((200, {}), (200, {"data": [{"model_name": "m"}]})), 2),
        ("an entry not an object", ((200, {}), (200, {"data": ["sovra-abc"]})), 2),
        ("the list unreachable", ((200, {}), OutboundGuardError("down")), 2),
        ("the list denied by policy", ((200, {}), OutboundPolicyError("denied")), 2),
        ("the list dropped mid-answer", ((200, {}), http.client.RemoteDisconnected("x")), 2),
    ):
        got, gateway = removal(*answers)
        check(
            f"{label}: failed gateway_model_residue, never unregistered",
            got == residue and len(gateway.calls) == calls,
        )


def test_register_model_residue_and_drops() -> None:
    reg = dict(
        base_url="https://gw.example/",
        management_key=KEY,
        policy=p3a.POLICY,
        engine_key=p3a.ENGINE_KEY,
        **p3a.REG,
    )
    residue = gmr.GatewayAnswer("failed", "gateway_model_residue")
    for label, tail in (
        ("the cleanup delete refused", ((500, {}),)),
        ("the model still listed after the delete", ((200, {}), listing("sovra-abc"))),
    ):
        gateway = p3a.Gateway((200, {}), (200, {"data": []}), *tail)
        with p3a.scripted(gateway):
            got = gmr.register_model(**reg)
        check(
            f"an unconfirmed read-back whose removal is not verified ({label}) is the residue, never clean",
            got == residue,
        )
    drop = http.client.RemoteDisconnected("dropped")
    with p3a.scripted(p3a.Gateway(drop)):
        got = gmr.register_model(**reg)
    check(
        "a dropped connection on /model/new is blocked gateway_unavailable",
        got == gmr.GatewayAnswer("blocked", "gateway_unavailable"),
    )
    gateway = p3a.Gateway((200, {}), drop, (200, {}), p3a.GONE)
    with p3a.scripted(gateway):
        got = gmr.register_model(**reg)
    check(
        "a dropped connection on the read-back is blocked gateway_unavailable and the model is removed (verified)",
        got == gmr.GatewayAnswer("blocked", "gateway_unavailable") and len(gateway.calls) == 4,
    )
    with p3a.scripted(p3a.Gateway(drop)):
        got = gmr.unregister_model(
            base_url="https://gw.example",
            management_key=KEY,
            policy=p3a.POLICY,
            gateway_model_id="m",
        )
    check(
        "a dropped connection on /model/delete is failed gateway_unregister_failed",
        got == gmr.GatewayAnswer("failed", "gateway_unregister_failed"),
    )


# -- register: the probe in the orchestration ----------------------------------------------------


class Report:
    def __init__(self, ok: object, code: str = "compatible") -> None:
        self.ok, self.code = ok, code


def served(**calls: Any) -> tuple[p3a.Store, p3a.Calls]:
    return p3a.Store(tool_calls_value="served"), p3a.Calls(**calls)


def test_register_probe_passes() -> None:
    store, calls = served(probe_report=Report(True))
    outcome = p3a.run_register(store, calls)
    model_id = f"sovra-{store.binding}"
    check(
        "a version that serves tool calls is REGISTERED only after the probe passed: tool_calls verified",
        outcome
        == gr.RegistrationOutcome(
            "REGISTERED", None, str(store.binding), ALIAS, model_id, tool_calls="verified"
        )
        and outcome.to_dict()["tool_calls"] == "verified",
    )
    check(
        "order: capability, keys, engine models, gateway registration, then the probe through the gateway",
        [k for k, _ in calls.log]
        == ["detect", "resolve", "resolve", "models", "register", "probe"],
    )
    check(
        "the probe goes to the connection's gateway, on the gateway MODEL ID just registered (never the shared alias), with the management key",
        calls.log[-1] == ("probe", (BASE, model_id, KEY)),
    )
    check(
        # FTF-1006-P2b-A1 (Law 15: by the deployment's model version before): the deployment's
        # own compiled parser, read by the deployment's id
        "the tool calls are read for the deployment itself (its compiled parser)",
        store.tool_call_lookups == [(p3a.PROJECT, p3a.DEPLOYMENT)],
    )
    check(
        "registered once, from registering, with the gateway model id; nothing removed",
        store.finished
        == [
            (
                store.binding,
                {"observed": "registering", "state": "registered", "gateway_model_id": model_id},
            )
        ]
        and "remove" not in [k for k, _ in calls.log],
    )


def test_register_probe_fails() -> None:
    for code in ("tool_call_in_text", "tool_call_truncated", "tool_arguments_invalid"):
        store, calls = served(probe_report=Report(False, code))
        outcome = p3a.run_register(store, calls)
        model_id = f"sovra-{store.binding}"
        check(
            f"a probe refused {code}: FAILED gateway_tool_call_unverified, the probe's code as the cause",
            outcome
            == gr.RegistrationOutcome(
                "FAILED",
                "gateway_tool_call_unverified",
                str(store.binding),
                ALIAS,
                cause=code,
            )
            and not outcome.ok,
        )
        check(
            f"({code}) the model is removed with the management key, then the row is failed without a model id",
            calls.log[-1]
            == ("remove", {"base_url": BASE, "management_key": KEY, "gateway_model_id": model_id})
            and store.finished
            == [
                (
                    store.binding,
                    {
                        "observed": "registering",
                        "state": "failed",
                        "failure_code": "gateway_tool_call_unverified",
                    },
                )
            ],
        )
    store, calls = served(
        probe_report=Report(False, "tool_name_invalid"),
        remove_answer=gmr.GatewayAnswer("failed", "gateway_model_residue"),
    )
    outcome = p3a.run_register(store, calls)
    model_id = f"sovra-{store.binding}"
    check(
        "a failed probe whose removal is not verified: FAILED gateway_model_residue, the model id in the answer",
        outcome
        == gr.RegistrationOutcome(
            "FAILED",
            "gateway_model_residue",
            str(store.binding),
            ALIAS,
            model_id,
            cause="tool_name_invalid",
        ),
    )
    check(
        "the residue row is failed with its code AND the gateway model id it may still hold",
        store.finished
        == [
            (
                store.binding,
                {
                    "observed": "registering",
                    "state": "failed",
                    "failure_code": "gateway_model_residue",
                    "gateway_model_id": model_id,
                },
            )
        ],
    )
    for label, remove in (
        ("UNREGISTERED (not exactly unregistered)", gmr.GatewayAnswer("UNREGISTERED")),
        ("blocked", gmr.GatewayAnswer("blocked", "gateway_unavailable")),
    ):
        store, calls = served(probe_report=Report(False, "x"), remove_answer=remove)
        check(
            f"a removal answered {label} is the residue",
            p3a.run_register(store, calls).code == "gateway_model_residue",
        )
    for ok in ("yes", 1, None):
        store, calls = served(probe_report=Report(ok, "compatible"))
        outcome = p3a.run_register(store, calls)
        check(
            f"a probe report whose ok is {ok!r} (not exactly True) is never registered",
            outcome.code == "gateway_tool_call_unverified"
            and all(f.get("state") != "registered" for _, f in store.finished),
        )


def test_register_which_versions_are_probed() -> None:
    for value in ("served", "SERVED", "unknown", "", "NOT_SERVED", " not_served", "not_served "):
        store = p3a.Store(tool_calls_value=value)
        calls = p3a.Calls(probe_report=Report(True))
        p3a.run_register(store, calls)
        outcome = p3a.run_register(
            p3a.Store(tool_calls_value=value), p3a.Calls(probe_report=Report(True))
        )
        check(
            f"a version whose tool calls read {value!r} is probed (only exactly not_served skips it) and says verified",
            "probe" in [k for k, _ in calls.log] and outcome.tool_calls == "verified",
        )
    store = p3a.Store(tool_calls_value="not_served")
    calls = p3a.Calls(probe_report=Report(False, "never"))
    outcome = p3a.run_register(store, calls)
    check(
        "a version without tool calls is registered without the probe, tool_calls not_served",
        outcome.status == "REGISTERED"
        and outcome.tool_calls == "not_served"
        and "probe" not in [k for k, _ in calls.log],
    )
    for answer in (
        gmr.GatewayAnswer("failed", "gateway_registration_unverified"),
        gmr.GatewayAnswer("blocked", "gateway_unavailable"),
    ):
        store, calls = served(gateway_answer=answer, probe_report=Report(True))
        p3a.run_register(store, calls)
        check(
            f"a registration answered {answer.state} {answer.code} is never probed",
            "probe" not in [k for k, _ in calls.log],
        )
    store, calls = served(
        gateway_answer=gmr.GatewayAnswer("failed", "gateway_model_residue"),
        probe_report=Report(True),
    )
    outcome = p3a.run_register(store, calls)
    model_id = f"sovra-{store.binding}"
    check(
        "a residue from the read-back's cleanup is recorded failed with the gateway model id",
        outcome.code == "gateway_model_residue"
        and outcome.gateway_model_id == model_id
        and store.finished[-1][1]
        == {
            "observed": "registering",
            "state": "failed",
            "failure_code": "gateway_model_residue",
            "gateway_model_id": model_id,
        },
    )


def test_register_reads_tool_calls_before_any_write() -> None:
    class Down(p3a.Store):
        def tool_calls(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> str:
            raise RuntimeError("store unavailable")

    store, calls = Down(), p3a.Calls(probe_report=Report(True))
    try:
        p3a.run_register(store, calls)
        raised = False
    except RuntimeError:
        raised = True
    check(
        "a store that cannot read the version's tool calls stops registration before any row or gateway write",
        raised and store.begun == [] and store.finished == [] and calls.log == [],
    )
    store, calls = served(probe_report=Report(True))
    p3a.run_register(store, calls)
    check(
        "the version's tool calls are read once, before the binding is begun",
        len(store.tool_call_lookups) == 1 and len(store.begun) == 1,
    )


def test_register_probe_that_raises() -> None:
    class Calls(p3a.Calls):
        def gateway_probe(self, base_url: str, model: str, key: str) -> Any:
            self.log.append(("probe", (base_url, model, key)))
            raise OSError("probe broke")

    store, calls = p3a.Store(tool_calls_value="served"), Calls()
    outcome = p3a.run_register(store, calls)
    check(
        "a probe that cannot run is a failed probe: FAILED gateway_tool_call_unverified, cause tool_call_probe_error, the model removed",
        outcome.code == "gateway_tool_call_unverified"
        and outcome.cause == "tool_call_probe_error"
        and calls.log[-1][0] == "remove"
        and store.finished[-1][1]["state"] == "failed",
    )


def test_register_residue_code_is_exact() -> None:
    for code in ("GATEWAY_MODEL_RESIDUE", " gateway_model_residue"):
        store, calls = served(gateway_answer=gmr.GatewayAnswer("failed", code))
        outcome = p3a.run_register(store, calls)
        check(
            f"a gateway code {code!r} (not exactly the residue code) is recorded as given, without a model id",
            outcome.gateway_model_id is None
            and "gateway_model_id" not in store.finished[-1][1]
            and store.finished[-1][1]["failure_code"] == code,
        )


def test_answer_states_are_exact() -> None:
    saved = (gmr.remove_model, gmr.unregister_model)
    reg = dict(
        base_url="https://gw.example/",
        management_key=KEY,
        policy=p3a.POLICY,
        engine_key=p3a.ENGINE_KEY,
        **p3a.REG,
    )
    try:
        gmr.remove_model = lambda **_: gmr.GatewayAnswer("UNREGISTERED")
        with p3a.scripted(p3a.Gateway((200, {}), (200, {"data": []}))):
            got = gmr.register_model(**reg)
        check(
            "a removal answered UNREGISTERED (not exactly unregistered) after an unconfirmed read-back is that answer, never the clean unverified code",
            got == gmr.GatewayAnswer("UNREGISTERED"),
        )
        gmr.remove_model = saved[0]
        gmr.unregister_model = lambda **_: gmr.GatewayAnswer("UNREGISTERED")
        got, gateway = removal(listing())
        check(
            "a delete answered UNREGISTERED (not exactly unregistered) is the residue, the list never read",
            got == gmr.GatewayAnswer("failed", "gateway_model_residue") and gateway.calls == [],
        )
    finally:
        gmr.remove_model, gmr.unregister_model = saved
    gateway = p3a.Gateway((200, {}), listing("Sovra-ABC"))
    with p3a.scripted(gateway):
        got = gmr.remove_model(
            base_url="https://gw.example",
            management_key=KEY,
            policy=p3a.POLICY,
            gateway_model_id="Sovra-ABC",
        )
    check(
        "a mixed-case id still listed exactly is the residue (ids are compared exactly)",
        got == gmr.GatewayAnswer("failed", "gateway_model_residue"),
    )


def alias_check(*answers: Any) -> tuple[gmr.GatewayAnswer, p3a.Gateway]:
    gateway = p3a.Gateway(*answers)
    gateway.pre_list = None
    with p3a.scripted(gateway):
        return (
            gmr.register_model(
                base_url="https://gw.example/",
                management_key=KEY,
                policy=p3a.POLICY,
                engine_key=p3a.ENGINE_KEY,
                **p3a.REG,
            ),
            gateway,
        )


def names(*aliases: Any) -> tuple[int, dict[str, Any]]:
    return 200, {
        "data": [{"model_name": a, "model_info": {"id": f"x-{i}"}} for i, a in enumerate(aliases)]
    }


def test_alias_in_use_is_refused() -> None:
    # the answers after the list are there so a registration that ignored the alias would show
    got, gateway = alias_check(names("other", ALIAS), (200, {}), (200, p3a.info()))
    check(
        "an alias the gateway already lists for another model: BLOCKED gateway_alias_in_use, nothing written (one GET of the list)",
        got == gmr.GatewayAnswer("blocked", "gateway_alias_in_use")
        and [(c["method"], c["url"]) for c in gateway.calls]
        == [("GET", "https://gw.example/model/info")]
        and gateway.calls[0]["headers"]["Authorization"] == f"Bearer {KEY}",
    )
    got, gateway = alias_check(
        names("other", ALIAS.upper(), f" {ALIAS}"), (200, {}), (200, p3a.info())
    )
    check(
        "the alias is compared exactly: another case or a padded name does not occupy it",
        got == gmr.GatewayAnswer("registered")
        and [c["url"] for c in gateway.calls][:2]
        == ["https://gw.example/model/info", "https://gw.example/model/new"],
    )
    mixed = {**p3a.REG, "alias": "Acme/Candidate-1"}
    gateway = p3a.Gateway(
        names("acme/candidate-1"), (200, {}), (200, p3a.info(model_name="Acme/Candidate-1"))
    )
    gateway.pre_list = None
    with p3a.scripted(gateway):
        got = gmr.register_model(
            base_url="https://gw.example/",
            management_key=KEY,
            policy=p3a.POLICY,
            engine_key=p3a.ENGINE_KEY,
            **mixed,
        )
    check(
        "a requested alias is compared as given: 'Acme/Candidate-1' is free while only 'acme/candidate-1' is listed",
        got == gmr.GatewayAnswer("registered"),
    )
    got, gateway = alias_check(names(), (200, {}), (200, p3a.info()))
    check("an empty gateway list leaves the alias free", got == gmr.GatewayAnswer("registered"))
    for label, answer in (
        ("a 500 list", (500, {"data": []})),
        ("a 404 list", (404, {"data": []})),
        ("a list that is not JSON", (200, b"<html>")),
        ("a list without data", (200, {"models": []})),
        ("data not a list", (200, {"data": {"model_name": ALIAS}})),
        ("an entry not an object", (200, {"data": ["x"]})),
        ("an entry without a model name", (200, {"data": [{"model_info": {"id": "x"}}]})),
        ("a model name that is not a string", (200, {"data": [{"model_name": 7}]})),
    ):
        got, gateway = alias_check(answer)
        check(
            f"{label}: FAILED gateway_alias_unverified (never taken as free), nothing written",
            got == gmr.GatewayAnswer("failed", "gateway_alias_unverified")
            and len(gateway.calls) == 1,
        )
    for label, answer, expected in (
        ("refused (401)", (401, {}), ("blocked", "management_key_refused")),
        ("refused (403)", (403, {}), ("blocked", "management_key_refused")),
        ("unreachable", OutboundGuardError("down"), ("blocked", "gateway_unavailable")),
        ("dropped", http.client.RemoteDisconnected("x"), ("blocked", "gateway_unavailable")),
        (
            "denied by policy",
            OutboundPolicyError("denied"),
            ("blocked", "gateway_destination_denied"),
        ),
    ):
        got, gateway = alias_check(answer)
        check(
            f"a list {label}: {expected[0]} {expected[1]}, nothing written",
            got == gmr.GatewayAnswer(*expected) and len(gateway.calls) == 1,
        )
    store, calls = served(
        gateway_answer=gmr.GatewayAnswer("blocked", "gateway_alias_in_use"),
        probe_report=Report(True),
    )
    outcome = p3a.run_register(store, calls)
    check(
        "serving register records an alias in use as BLOCKED gateway_alias_in_use, never probed, nothing removed",
        outcome.status == "BLOCKED"
        and outcome.code == "gateway_alias_in_use"
        and store.finished[-1][1]
        == {"observed": "registering", "state": "blocked", "failure_code": "gateway_alias_in_use"}
        and not {"probe", "remove"} & {k for k, _ in calls.log},
    )


def test_register_answers_hold_no_key() -> None:
    for report, remove in (
        (Report(True), gmr.GatewayAnswer("unregistered")),
        (Report(False, "tool_call_in_text"), gmr.GatewayAnswer("unregistered")),
        (Report(False, "tool_call_in_text"), gmr.GatewayAnswer("failed", "gateway_model_residue")),
    ):
        store, calls = served(probe_report=report, remove_answer=remove)
        outcome = p3a.run_register(store, calls)
        text = json.dumps(outcome.to_dict()) + repr(store.finished) + repr(store.begun)
        check(
            f"the answer and the rows hold neither key ({outcome.status} {outcome.code})",
            KEY not in text and p3a.ENGINE_KEY not in text,
        )


# -- the command's ports --------------------------------------------------------------------------


def test_ports_bind_probe_and_removal() -> None:
    env = {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"}
    given = ConnectionPolicy(name="given", allowed_schemes=frozenset({"https"}))
    *_, gateway_probe, gateway_remove, _ = cli._gateway_ports(env, uuid.uuid4(), "the-store", given)
    seen: list[Any] = []

    def fetch(url: str, policy: Any, **kw: Any) -> Any:
        seen.append((url, policy, kw))
        body = json.loads(kw["body"]) if kw.get("body") else {}
        if "messages" in body:
            _, reply = Chat()("POST", url, headers=kw["headers"], body=kw["body"])
        else:
            reply = json.dumps({"data": []}).encode() if kw["method"] == "GET" else b"{}"
        return p3a.GuardedResponse(status=200, headers={}, body=reply, final_url=url)

    with p3a.scripted(fetch):
        report = gateway_probe(BASE, ALIAS, KEY)
    check(
        "the command's probe runs check_gateway over gateway_fetch under the connection's policy, with the management key",
        report.ok is True
        and report.target == "litellm"
        and len(seen) == 3
        and all(kw["headers"]["Authorization"] == f"Bearer {KEY}" for _, _, kw in seen)
        and all(
            policy is given and url == f"{BASE}/v1/chat/completions" for url, policy, _ in seen
        ),
    )
    seen.clear()
    with p3a.scripted(fetch):
        removed = gateway_remove(base_url=BASE, management_key=KEY, gateway_model_id="sovra-abc")
    check(
        "the command's removal is remove_model under the connection's policy (delete, then the list)",
        removed == gmr.GatewayAnswer("unregistered")
        and [u for u, _, _ in seen] == [f"{BASE}/model/delete", f"{BASE}/model/info"]
        and all(policy is given for _, policy, _ in seen),
    )


def test_command_passes_probe_ports() -> None:
    received: dict[str, Any] = {}
    saved = gr.register

    def fake(**kw: Any) -> gr.RegistrationOutcome:
        received.update(kw)
        return gr.RegistrationOutcome("REGISTERED", tool_calls="verified")

    gr.register = fake
    try:
        out = io_capture(
            lambda: cli._gateway_command(
                type(
                    "A",
                    (),
                    {
                        "registering": True,
                        "reconciling": False,
                        "deployment_id": str(uuid.uuid4()),
                        "connection_id": str(uuid.uuid4()),
                        "alias": ALIAS,
                    },
                )(),
                {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"},
                uuid.uuid4(),
                uuid.uuid4(),
                {"store": "s", "gateway_probe": "the-probe", "gateway_remove": "the-remove"},
            )
        )
    finally:
        gr.register = saved
    check(
        "serving register hands the probe and the removal to the registration (a harness may supply its own)",
        received.get("gateway_probe") == "the-probe"
        and received.get("gateway_remove") == "the-remove"
        and json.loads(out[1]) == {"status": "REGISTERED", "tool_calls": "verified"}
        and out[0] == cli.EXIT_OK,
    )


def io_capture(fn: Any) -> tuple[Any, str]:
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = fn()
    return result, buffer.getvalue()


def test_sql_store_tool_calls() -> None:
    from workers.deploy import gateway_registration_binding as gb

    opened: list[Any] = []

    @contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        opened.append((factory, context.organization_id))
        yield "session"

    seen: list[Any] = []
    saved = (gb.tenant_scoped_session_for, gb.tool_calls_of)
    gb.tenant_scoped_session_for = session_for
    gb.tool_calls_of = lambda s, c, p, v: seen.append((s, c.organization_id, p, v)) or "served"
    org, deployment = uuid.uuid4(), uuid.uuid4()
    try:
        value = gb.SqlRegistrationStore("factory", org, request_id="r").tool_calls(
            p3a.PROJECT, deployment
        )
    finally:
        gb.tenant_scoped_session_for, gb.tool_calls_of = saved
    check(
        "the SQL store reads the deployment's tool calls in one session of this organization",
        value == "served"
        and seen == [("session", org, p3a.PROJECT, deployment)]
        and opened == [("factory", org)],
    )


def test_real_gpu_proof_is_blocked_here() -> None:
    """FTF-1006-P3b-G: tests/integration/test_ftf_1006_p3b_real_gpu.py (owed on real hardware) on a
    host without a GPU or without its inputs answers BLOCKED_EXTERNAL, exit 2 -- never 0 (proven)
    or 1 (failed). Run as its own process with a PATH that holds no `nvidia-smi` (so it holds on a
    developer GPU host too), then with a stand-in `nvidia-smi` that lists a device, so each input
    check is reached."""
    import subprocess
    import tempfile

    script = ROOT / "tests" / "integration" / "test_ftf_1006_p3b_real_gpu.py"
    inputs = (
        "SOVRA_DATABASE_URL",
        "SOVRA_APP_DB_PASSWORD",
        "SOVRA_FTF1003_MODEL_DIR",
        "SOVRA_SERVING_API_KEY_REF",
        "SOVRA_OPENBAO_ADDR",
        "SOVRA_OPENBAO_TOKEN",
    )

    def run(path: str, **env: str) -> tuple[int, str]:
        done = subprocess.run(
            [sys.executable, str(script)],
            env={"PATH": path, **env},
            capture_output=True,
            text=True,
            timeout=120,
        )
        return done.returncode, done.stdout.strip()

    with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as gpu:
        code, out = run(empty)
        check(
            f"the real-GPU proof on a host without nvidia-smi: BLOCKED_EXTERNAL 'no NVIDIA GPU on this host', exit 2 ({code}, {out!r})",
            (code, out) == (2, "BLOCKED_EXTERNAL: no NVIDIA GPU on this host"),
        )
        fake = Path(gpu) / "nvidia-smi"
        fake.write_text('#!/bin/sh\necho "GPU 0: stand-in (UUID: GPU-0)"\n')
        fake.chmod(0o755)
        given: dict[str, str] = {}
        for name in inputs:
            code, out = run(gpu, **given)
            check(
                f"with a device listed and {name} missing: BLOCKED_EXTERNAL '{name} is not set', exit 2 ({code}, {out!r})",
                (code, out) == (2, f"BLOCKED_EXTERNAL: {name} is not set"),
            )
            given[name] = "set"
        code, out = run(gpu, **given)
        check(
            f"with every input but the gateway: BLOCKED_EXTERNAL naming the LiteLLM inputs, exit 2 ({code}, {out!r})",
            code == 2
            and out
            == "BLOCKED_EXTERNAL: neither SOVRA_LITELLM_PROXY_IMAGE nor SOVRA_LITELLM_PROXY_BIN is set (the LiteLLM gateway)",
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
