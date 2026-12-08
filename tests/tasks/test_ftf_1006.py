#!/usr/bin/env python3
# mypy: disable-error-code="misc"
"""FTF-1006 -- tool-call compatibility validation through the engine and the LiteLLM route.

Acceptance: "Real tool-call parser/template outputs valid names/arguments through serving and
LiteLLM."
Negative: "Text JSON impersonating tool protocol, truncation or wrong parser fails
capability/qualification."

Both targets are real HTTP servers on loopback ports that answer per mode (SIMULATED engine and
gateway: real parser/template output on a GPU is owed on real hardware,
docs/certifications/gpu-owed.md).

Run: uv run python3 tests/tasks/test_ftf_1006.py
"""

from __future__ import annotations

import json
import secrets
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)

FAILURES: list[str] = []
CID = "FTF-1006"
SERVED = "support-agent-v7"
ALIAS = "support-agent"
KEY = "k-ftf1006-" + "0123456789abcdef"
LKEY = "l-ftf1006-" + "fedcba9876543210"

Answer = tuple[int, Any]


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def nonce_of(body: dict[str, Any]) -> str:
    return str(body["messages"][0]["content"]).split("order ")[1].split("?")[0]


def call(body: dict[str, Any], **change: Any) -> dict[str, Any]:
    function = {
        "name": tcv.TOOL_NAME,
        "arguments": json.dumps({"order_id": nonce_of(body), "include_history": True}),
    }
    function.update(change.pop("function", {}))
    if callable(function["arguments"]):
        function["arguments"] = function["arguments"](nonce_of(body))
    item = {"id": "call_1", "type": "function", "function": function}
    item.update(change)
    return item


def answer(body: dict[str, Any], message: dict[str, Any], finish: str, **change: Any) -> Answer:
    out: dict[str, Any] = {
        "id": "chatcmpl-1",
        "model": body["model"],
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27},
    }
    out.update(change)
    return 200, out


def good_first(body: dict[str, Any], **change: Any) -> Answer:
    message = {"role": "assistant", "content": None, "tool_calls": [call(body, **change)]}
    return answer(body, message, "tool_calls")


def good_second(body: dict[str, Any]) -> Answer:
    return answer(body, {"role": "assistant", "content": "Your order shipped."}, "stop")


def chat(first: Callable[[dict[str, Any]], Answer], second: Callable[[dict[str, Any]], Answer]):
    return lambda body: second(body) if body["messages"][-1]["role"] == "tool" else first(body)


GOOD = chat(good_first, good_second)


def serve(model: str, key: str, handler: Callable[[dict[str, Any]], Answer]) -> Any:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"), **body})
            if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != (
                f"Bearer {key}"
            ):
                status, payload = 401, {}  # type: ignore[var-annotated]
            else:
                status, payload = handler(body)
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"127.0.0.1:{server.server_port}", seen


def run(
    serving: Callable[[dict[str, Any]], Answer] = GOOD,
    litellm: Callable[[dict[str, Any]], Answer] = GOOD,
    slash: str = "",
    served: str = SERVED,
    **overrides: Any,
) -> tuple[tcv.ToolCallReport, list[Any], list[Any]]:
    s_server, s_endpoint, s_seen = serve(served, KEY, serving)
    l_server, l_endpoint, l_seen = serve(ALIAS, LKEY, litellm)
    try:
        arguments: dict[str, Any] = {
            "serving_endpoint": s_endpoint,
            "served_model_name": served,
            "serving_api_key": KEY,
            "litellm_base_url": f"http://{l_endpoint}{slash}",
            "litellm_alias": ALIAS,
            "litellm_api_key": LKEY,
        }
        arguments.update(overrides)
        return tcv.ToolCallCompatibility().check(**arguments), s_seen, l_seen
    finally:
        for server in (s_server, l_server):
            server.shutdown()
            server.server_close()


def verdict(label: str, code: str, **kwargs: Any) -> tcv.ToolCallReport:
    report, _, _ = run(**kwargs)
    check(
        f"{label}: capable False with {code} (got {report.capable} {report.code})",
        not report.capable and report.code == code,
    )
    return report


def bad_first(label: str, code: str, **change: Any) -> None:
    verdict(label, f"serving:{code}", serving=chat(lambda b: good_first(b, **change), good_second))


def text_answer(content: str) -> Callable[[dict[str, Any]], Answer]:
    return lambda body: answer(body, {"role": "assistant", "content": content}, "stop")


def main() -> int:
    # --- a real tool call through both targets is compatible ------------------------------------
    report, s_seen, l_seen = run()
    check(
        f"good path is capable (got {report.code})", report.capable and report.code == "compatible"
    )
    check("both targets report ok", report.serving.ok and report.litellm.ok)
    check(
        "each target ran both steps in order",
        [n for n, _ in report.serving.steps] == list(tcv.PROBE_STEPS)
        and [n for n, _ in report.litellm.steps] == list(tcv.PROBE_STEPS),
    )
    check("two requests reached each target", len(s_seen) == 2 and len(l_seen) == 2)
    first = s_seen[0]
    check(
        "the request advertises the fixed tool and forces it",
        first["tools"][0]["function"]["name"] == tcv.TOOL_NAME
        and first["tool_choice"] == {"type": "function", "function": {"name": tcv.TOOL_NAME}}
        and first["tools"][0]["function"]["parameters"] == tcv.TOOL_ARGUMENTS_SCHEMA,
    )
    check(
        "the request is bounded and deterministic",
        first["max_tokens"] == tcv.MAX_TOKENS and first["temperature"] == 0,
    )
    check(
        "the second turn returns the call's result under its id",
        s_seen[1]["messages"][-1]["role"] == "tool"
        and s_seen[1]["messages"][-1]["tool_call_id"] == "call_1"
        and s_seen[1]["messages"][1]["tool_calls"][0]["id"] == "call_1",
    )
    check(
        "each target got its own model name and key",
        first["model"] == SERVED
        and first["auth"] == f"Bearer {KEY}"
        and l_seen[0]["model"] == ALIAS
        and l_seen[0]["auth"] == f"Bearer {LKEY}",
    )
    check("the nonce differs per check", nonce_of(run()[1][0]) != nonce_of(first))
    dumped = json.dumps(report.to_dict())
    check(
        "the report is content-free",
        KEY not in dumped
        and LKEY not in dumped
        and nonce_of(first) not in dumped
        and "shipped" not in dumped,
    )

    # --- negative: text JSON impersonating the tool protocol is not a tool call -----------------
    def impersonate(body: dict[str, Any]) -> Answer:
        text = json.dumps(
            {
                "name": tcv.TOOL_NAME,
                "arguments": {"order_id": nonce_of(body), "include_history": True},
            }
        )
        return answer(body, {"role": "assistant", "content": text}, "stop")

    verdict("text JSON impersonation (serving)", "serving:tool_call_in_text", serving=impersonate)
    verdict("text JSON impersonation (litellm)", "litellm:tool_call_in_text", litellm=impersonate)
    markup = text_answer('<tool_call>{"name": "lookup_order_status", "arguments": {}}</tool_call>')
    verdict("wrong parser leaves markup in content", "serving:tool_call_in_text", serving=markup)
    verdict(
        "plain text answer is no call",
        "serving:tool_call_not_issued",
        serving=text_answer("I cannot look that up."),
    )
    verdict(
        "empty tool_calls list is no call",
        "serving:tool_call_not_issued",
        serving=lambda b: answer(
            b, {"role": "assistant", "content": "x", "tool_calls": []}, "stop"
        ),
    )

    # --- truncation -----------------------------------------------------------------------------
    verdict(
        "a call cut at max_tokens (finish length) even with parseable arguments",
        "serving:tool_call_truncated",
        serving=lambda b: answer(
            b, {"role": "assistant", "content": None, "tool_calls": [call(b)]}, "length"
        ),
    )
    bad_first(
        "truncated arguments JSON",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": "abc", "include_hist'},
    )
    verdict(
        "an unrecognised finish reason after a call",
        "serving:tool_call_finish_invalid",
        serving=lambda b: answer(
            b, {"role": "assistant", "content": None, "tool_calls": [call(b)]}, "content_filter"
        ),
    )

    # --- names and arguments --------------------------------------------------------------------
    bad_first("wrong tool name", "tool_name_invalid", function={"name": "delete_order"})
    bad_first(
        "name with trailing space", "tool_name_invalid", function={"name": tcv.TOOL_NAME + " "}
    )
    bad_first(
        "arguments as an object, not a string",
        "tool_arguments_invalid",
        function={"arguments": {"order_id": "x", "include_history": True}},
    )
    bad_first("arguments not an object", "tool_arguments_invalid", function={"arguments": "[1]"})
    bad_first("arguments missing", "tool_arguments_invalid", function={"arguments": None})
    bad_first("empty arguments", "tool_arguments_invalid", function={"arguments": "{}"})
    bad_first(
        "a required key missing",
        "tool_arguments_invalid",
        function={"arguments": '{"include_history": true}'},
    )
    bad_first(
        "an extra key",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": "x", "include_history": true, "z": 1}'},
    )
    bad_first(
        "wrong type: boolean as string",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": "x", "include_history": "true"}'},
    )
    bad_first(
        "wrong type: string as integer",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": 1, "include_history": true}'},
    )
    bad_first(
        "wrong type: boolean as integer",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": "x", "include_history": 1}'},
    )
    bad_first(
        "duplicate key with the right value both times",
        "tool_arguments_invalid",
        function={
            "arguments": lambda n: (
                f'{{"order_id": "{n}", "order_id": "{n}", "include_history": true}}'
            )
        },
    )
    bad_first(
        "non-finite constant",
        "tool_arguments_invalid",
        function={"arguments": lambda n: f'{{"order_id": "{n}", "include_history": NaN}}'},
    )
    bad_first(
        "arguments the prompt did not produce",
        "tool_arguments_invalid",
        function={"arguments": '{"order_id": "someone-else", "include_history": true}'},
    )
    limit = tcv._MAX_TEXT

    def padded(extra: int) -> Callable[[str], str]:
        def make(n: str) -> str:
            body = f'{{"order_id": "{n}", "include_history": true}}'
            return body + " " * (limit - len(body) + extra)

        return make

    exact, _, _ = run(
        serving=chat(lambda b: good_first(b, function={"arguments": padded(0)}), good_second)
    )
    check("arguments of exactly the bound are accepted", exact.capable)
    bad_first(
        "arguments one over the bound", "tool_arguments_invalid", function={"arguments": padded(1)}
    )

    # --- the call envelope ----------------------------------------------------------------------
    bad_first("call id missing", "tool_call_invalid", id="")
    bad_first("call id not a string", "tool_call_invalid", id=7)
    bad_first("call type not function", "tool_call_invalid", type="code")
    verdict(
        "two calls",
        "serving:tool_call_invalid",
        serving=lambda b: answer(
            b,
            {"role": "assistant", "content": None, "tool_calls": [call(b), call(b, id="call_2")]},
            "tool_calls",
        ),
    )
    verdict(
        "calls not a list",
        "serving:tool_call_invalid",
        serving=lambda b: answer(
            b, {"role": "assistant", "content": None, "tool_calls": {"a": 1}}, "tool_calls"
        ),
    )
    verdict(
        "call not an object",
        "serving:tool_call_invalid",
        serving=lambda b: answer(
            b, {"role": "assistant", "content": None, "tool_calls": ["x"]}, "tool_calls"
        ),
    )
    verdict(
        "function not an object",
        "serving:tool_call_invalid",
        serving=lambda b: answer(
            b,
            {"role": "assistant", "content": None, "tool_calls": [{**call(b), "function": "x"}]},
            "tool_calls",
        ),
    )

    # --- the response itself --------------------------------------------------------------------
    good_message = lambda b: {"role": "assistant", "content": None, "tool_calls": [call(b)]}  # noqa: E731
    verdict(
        "another model answered",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(b, good_message(b), "tool_calls", model="other-model"),
    )
    verdict(
        "not a JSON object", "serving:tool_call_response_invalid", serving=lambda b: (200, b"[]")
    )
    verdict(
        "unparseable body",
        "serving:tool_call_response_invalid",
        serving=lambda b: (200, b"not json"),
    )
    verdict(
        "two choices",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(
            b, good_message(b), "tool_calls", choices=[{"message": good_message(b)}] * 2
        ),
    )
    verdict(
        "choice not an object",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(b, good_message(b), "tool_calls", choices=["x"]),
    )
    verdict(
        "choices not a list",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(b, good_message(b), "tool_calls", choices={}),
    )
    verdict(
        "message not assistant",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(b, {**good_message(b), "role": "user"}, "tool_calls"),
    )
    verdict(
        "message missing",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(b, "x", "tool_calls"),  # type: ignore[arg-type]
    )
    for label, usage in (
        ("usage missing", None),
        ("usage not an object", "x"),
        ("zero completion tokens", {"prompt_tokens": 5, "completion_tokens": 0}),
        ("zero prompt tokens", {"prompt_tokens": 0, "completion_tokens": 2}),
        ("boolean token counts", {"prompt_tokens": True, "completion_tokens": True}),
        ("string token counts", {"prompt_tokens": "5", "completion_tokens": "2"}),
    ):
        verdict(
            label,
            "serving:tool_call_usage_invalid",
            serving=lambda b, u=usage: answer(b, good_message(b), "tool_calls", usage=u),
        )

    # --- the transport --------------------------------------------------------------------------
    verdict("engine error status", "serving:tool_call_request_failed", serving=lambda b: (500, {}))
    verdict("engine refuses the key", "serving:tool_call_request_failed", serving_api_key="wrong")
    verdict("gateway refuses the key", "litellm:tool_call_request_failed", litellm_api_key="wrong")
    verdict(
        "nothing listens (engine)",
        "serving:tool_call_request_failed",
        serving_endpoint="127.0.0.1:1",
    )
    verdict(
        "nothing listens (gateway)",
        "litellm:tool_call_request_failed",
        litellm_base_url="http://127.0.0.1:1",
    )

    # --- the tool result must be consumed -------------------------------------------------------
    for label, second in (
        ("another call instead of an answer", good_first),
        ("empty answer", lambda b: answer(b, {"role": "assistant", "content": "  "}, "stop")),
        ("no content", lambda b: answer(b, {"role": "assistant", "content": None}, "stop")),
        ("answer cut off", lambda b: answer(b, {"role": "assistant", "content": "Your"}, "length")),
        (
            "answer with a call and text",
            lambda b: answer(
                b, {"role": "assistant", "content": "ok", "tool_calls": [call(b)]}, "stop"
            ),
        ),
    ):
        verdict(label, "serving:tool_result_not_consumed", serving=chat(good_first, second))
    verdict(
        "second turn status",
        "serving:tool_call_request_failed",
        serving=chat(good_first, lambda b: (500, {})),
    )
    verdict(
        "second turn another model",
        "serving:tool_call_response_invalid",
        serving=chat(
            good_first,
            lambda b: answer(b, {"role": "assistant", "content": "ok"}, "stop", model="other"),
        ),
    )

    # --- both targets are required; each is judged on its own -----------------------------------
    report = verdict(
        "gateway fails while the engine passes", "litellm:tool_call_in_text", litellm=markup
    )
    check("the engine leg is still reported ok", report.serving.ok and not report.litellm.ok)
    report = verdict(
        "engine fails while the gateway passes", "serving:tool_call_in_text", serving=markup
    )
    check("the gateway leg is still reported ok", report.litellm.ok and not report.serving.ok)
    report = verdict(
        "both fail: the engine is named first",
        "serving:tool_call_in_text",
        serving=markup,
        litellm=text_answer("no"),
    )
    check("both legs are judged", not report.serving.ok and not report.litellm.ok)

    # --- the gateway URL ------------------------------------------------------------------------
    for url in (
        "ftp://127.0.0.1:1",
        "file:///etc/passwd",
        "http://",
        "http://user:" + secrets.token_hex(4) + "@127.0.0.1:1",
        "http://127.0.0.1:1?x=1",
        "http://127.0.0.1:1#f",
        "127.0.0.1:1",
        "",
        "http://:" + secrets.token_hex(4) + "@127.0.0.1:1",
        "http://user@127.0.0.1:1",
    ):
        verdict(
            f"gateway URL #{len(url)} refused", "litellm:target_url_invalid", litellm_base_url=url
        )
    ok, _, seen = run(litellm_base_url="http://127.0.0.1:1/")  # a trailing slash alone is fine
    check(
        "a trailing slash does not hide an unreachable gateway",
        ok.code == "litellm:tool_call_request_failed",
    )

    # --- exact spellings, exact report shape, minimum counts ------------------------------------
    for spelled in (" length", "LENGTH", "Tool_Calls", "tool_calls ", "STOP"):
        verdict(
            f"finish reason {spelled!r} is not a recognised spelling",
            "serving:tool_call_finish_invalid",
            serving=lambda b, f=spelled: answer(
                b, {"role": "assistant", "content": None, "tool_calls": [call(b)]}, f
            ),
        )
    bad_first(
        "order id in another case",
        "tool_arguments_invalid",
        function={
            "arguments": lambda n: json.dumps({"order_id": n.upper(), "include_history": True})
        },
    )
    bad_first(
        "order id with a trailing space",
        "tool_arguments_invalid",
        function={
            "arguments": lambda n: json.dumps({"order_id": n + " ", "include_history": True})
        },
    )
    verdict(
        "model name in another case",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(
            b,
            {"role": "assistant", "content": None, "tool_calls": [call(b)]},
            "tool_calls",
            model=SERVED.upper(),
        ),
    )
    verdict(
        "model name with a space",
        "serving:tool_call_response_invalid",
        serving=lambda b: answer(
            b,
            {"role": "assistant", "content": None, "tool_calls": [call(b)]},
            "tool_calls",
            model=SERVED + " ",
        ),
    )
    minimum, _, _ = run(
        serving=chat(
            lambda b: good_first(b),
            lambda b: good_second(b),
        ),
        litellm=lambda b: (
            lambda a: (a[0], {**a[1], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        )(GOOD(b)),
    )
    check("one prompt and one completion token are enough", minimum.capable)
    slashed, _, _ = run(slash="/")
    check("a trailing slash on the gateway URL is tolerated", slashed.capable)
    for text in ("\n\t ", " ", ""):
        verdict(
            f"answer of only whitespace {text!r}",
            "serving:tool_result_not_consumed",
            serving=chat(
                good_first, lambda b, t=text: answer(b, {"role": "assistant", "content": t}, "stop")
            ),
        )
    padded_ok, _, _ = run(
        serving=chat(
            good_first,
            lambda b: answer(b, {"role": "assistant", "content": "\n shipped \n"}, "stop"),
        )
    )
    check("an answer with surrounding whitespace is an answer", padded_ok.capable)
    steps = (("tool_call", 5), ("tool_result", 6))
    ok_t = tcv.TargetReport("serving", True, "compatible", steps)
    bad_t = tcv.TargetReport("litellm", False, "tool_call_in_text")
    check(
        "TargetReport.to_dict is exact",
        ok_t.to_dict()
        == {
            "target": "serving",
            "ok": True,
            "code": "compatible",
            "steps": [
                {"step": "tool_call", "elapsed_ms": 5},
                {"step": "tool_result", "elapsed_ms": 6},
            ],
        }
        and bad_t.to_dict()["steps"] == [],
    )
    check(
        "ToolCallReport.to_dict is exact",
        tcv.ToolCallReport(False, "litellm:tool_call_in_text", ok_t, bad_t).to_dict()
        == {
            "capable": False,
            "code": "litellm:tool_call_in_text",
            "serving": ok_t.to_dict(),
            "litellm": bad_t.to_dict(),
        },
    )

    for spelled in ("STOP", " stop", "Stop"):
        verdict(
            f"second-turn finish {spelled!r} is not stop",
            "serving:tool_result_not_consumed",
            serving=chat(
                good_first,
                lambda b, f=spelled: answer(b, {"role": "assistant", "content": "ok"}, f),
            ),
        )
    capitals, _, _ = run(served="Support-Agent-V7")
    check("a served name with capitals is matched as spelled", capitals.capable)
    # --- the schema the check enforces is the one it advertises ---------------------------------
    schema: Any = tcv.TOOL_ARGUMENTS_SCHEMA
    check(
        "the advertised schema is closed and requires every property",
        schema["additionalProperties"] is False
        and set(schema["required"]) == set(schema["properties"]),
    )
    json_types = {str: "string", bool: "boolean"}
    check(
        "the enforced types are the advertised ones",
        {k: json_types[v] for k, v in tcv._PROPERTY_TYPES.items()}
        == {k: v["type"] for k, v in schema["properties"].items()},
    )

    for failure in FAILURES:
        print(failure)
    print(f"[{CID}] {'FAILED' if FAILURES else 'OK'} ({len(FAILURES)} failures)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
