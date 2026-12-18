"""FTF-1006 -- tool-call compatibility validation: does a served model really issue a tool call
through the engine AND through the organization's LiteLLM route (FINE_TUNING_FACTORY_RELEASE_1.md
Sections 34-36, 68, 77, 81)?

Refined from the packet path `services/serving-controller/vllm/`; it sits beside the
FTF-1003/1004/1005 adapters in this package.

A tool call is a protocol fact, not a text pattern. The check sends one bounded, synthetic request
that advertises a fixed tool and forces it (`tool_choice` names it), then judges only the structured
`message.tool_calls` the engine's own tool parser produced:

  * text that merely LOOKS like a call (JSON or `<tool_call>` markup in `content`, no
    `tool_calls`) is `tool_call_in_text` -- the wrong parser or a text-JSON impersonation of the
    protocol, never capability;
  * a call that was cut short (`finish_reason` "length") is `tool_call_truncated`, even when what is
    left happens to parse;
  * exactly one call, a non-empty id, type `function`, the advertised name, and `arguments` a JSON
    STRING that parses (no duplicate keys, no NaN/Infinity) to an object that matches the fixed
    schema exactly (every required key, no other key, each of the declared type) and carries the
    per-check nonce the request put in the user message (so the arguments came from this prompt);
  * a second turn returns that call's result as a `tool` message and the model must consume it: a
    non-empty assistant answer, no further call, finish reason `stop`. A template that cannot
    render a tool result fails here.

The same check runs against the serving endpoint and against the LiteLLM route (alias) that fronts
it; the model is `capable` only when BOTH pass. Every report is content-free: codes and per-step
timings, never a prompt, an answer, an argument, a key or a response body.

Stated limits: the second turn proves the template renders a tool result and the model answers
without a further call (not that it understood the result); `capable` means the LiteLLM alias
answers correctly, and binding the alias to this engine is the staging deployment's (FTF-1008)
job.

FTF-1006-P2b wires the SERVING half into live serving: `ToolCallReadinessProbe` (chosen by the
controller's `readiness_probe` in both placements whenever a tool-call parser is compiled in)
runs `check_serving` -- an AUTO call first, then the forced call and the tool result -- and the
deployment never reads ready while it fails.

FTF-1006-P3b wires the LITELLM half: `serving register` (workers/deploy/gateway_registration.py)
runs `check_gateway` through the organization's gateway on the gateway model it has just
registered and read back (its model id, so the request reaches exactly this deployment even when
other models share the alias) -- the same AUTO call, forced call and tool result, sent with the
connection's management key over the connection's outbound policy -- and the alias is
`registered` only when it passes; otherwise the gateway model is removed again and the removal
verified. The probe's requests carry `user` and `metadata.tags` set to `PROBE_TAG`, so the
gateway's spend and usage logs show them as the Factory's registration probe, never as a tenant's
traffic (the gateway strips both before the engine). It sends no `max_tokens`: the deployment's
serving front injects its own output cap. Real parser and template output on a GPU is proven
against a simulated engine and owed on real hardware.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    EngineProbe,
    ProbeResult,
    _http,
    _json,
)

__all__ = [
    "AUTO_STEP",
    "MAX_TOKENS",
    "PROBE_STEPS",
    "PROBE_TAG",
    "READINESS_CODES",
    "TOOL_ARGUMENTS_SCHEMA",
    "TOOL_NAME",
    "TargetReport",
    "ToolCallCompatibility",
    "ToolCallReadinessProbe",
    "ToolCallReport",
]

TOOL_NAME: Final = "lookup_order_status"
# The fixed schema of the one tool the check advertises. Both properties are required, nothing else
# is allowed (`additionalProperties` false).
TOOL_ARGUMENTS_SCHEMA: Final[Mapping[str, object]] = {
    "type": "object",
    "properties": {
        "order_id": {"type": "string"},
        "include_history": {"type": "boolean"},
    },
    "required": ["order_id", "include_history"],
    "additionalProperties": False,
}
# the output tokens each request of the check asks for; FTF-1006-P2b-A3: also the least output cap
# a tool-capable deployment compiles with (serving_config_compiler reads this constant)
MAX_TOKENS: Final = 256
PROBE_STEPS: Final = ("tool_call", "tool_result")
AUTO_STEP: Final = "tool_call_auto"
# the marker on every request of the gateway probe (`user` and `metadata.tags`), FTF-1006-P3b
PROBE_TAG: Final = "sovra-registration-probe"

# the Python type each property of TOOL_ARGUMENTS_SCHEMA must have (a bool is not an int here)
_PROPERTY_TYPES: Final[Mapping[str, type]] = {"order_id": str, "include_history": bool}
_FINISH_AFTER_CALL: Final = frozenset({"tool_calls", "stop"})
_TEXT_CALL: Final = re.compile(
    r"<tool_call|<function_call|\[TOOL_CALLS\]|<\|python_tag\|>|\"(?:name|function)\"\s*:",
    re.IGNORECASE,
)
_MAX_TEXT: Final = 1 << 16


@dataclass(frozen=True)
class TargetReport:
    target: str  # "serving" | "litellm"
    ok: bool
    code: str
    steps: tuple[tuple[str, int], ...] = ()  # (step, elapsed milliseconds)

    def to_dict(self) -> dict[str, object]:
        return {
            "target": self.target,
            "ok": self.ok,
            "code": self.code,
            "steps": [{"step": name, "elapsed_ms": ms} for name, ms in self.steps],
        }


@dataclass(frozen=True)
class ToolCallReport:
    capable: bool
    code: str
    serving: TargetReport
    litellm: TargetReport

    def to_dict(self) -> dict[str, object]:
        return {
            "capable": self.capable,
            "code": self.code,
            "serving": self.serving.to_dict(),
            "litellm": self.litellm.to_dict(),
        }


# FTF-1006-P2b-A2: every code a failed tool-call round trip reports (`_Refused`), the closed set a
# deployment that never gets ready may close with instead of `startup_timeout`.
READINESS_CODES: Final = frozenset(
    {
        "target_url_invalid",
        "tool_arguments_invalid",
        "tool_call_finish_invalid",
        "tool_call_in_text",
        "tool_call_invalid",
        "tool_call_not_issued",
        "tool_call_request_failed",
        "tool_call_response_invalid",
        "tool_call_truncated",
        "tool_call_usage_invalid",
        "tool_name_invalid",
        "tool_result_not_consumed",
    }
)


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    unique = dict(pairs)
    if len(unique) != len(pairs):
        raise ValueError("duplicate_key")
    return unique


def _arguments(raw: object, nonce: str) -> None:
    """`raw` is the call's `arguments`: a JSON string of an object matching the fixed schema."""
    bad = _Refused("tool_arguments_invalid")
    if type(raw) is not str or len(raw) > _MAX_TEXT:
        raise bad
    try:
        parsed = json.loads(raw, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):
        raise bad from None
    if not isinstance(parsed, dict) or set(parsed) != set(_PROPERTY_TYPES):
        raise bad
    for key, value in parsed.items():
        if type(value) is not _PROPERTY_TYPES[key]:
            raise bad
    if parsed["order_id"] != nonce:
        raise bad


def _usage(answer: dict[str, Any]) -> None:
    usage = answer.get("usage")
    ok = (
        isinstance(usage, dict)
        and type(usage.get("prompt_tokens")) is int
        and type(usage.get("completion_tokens")) is int
        and usage["prompt_tokens"] >= 1
        and usage["completion_tokens"] >= 1
    )
    if not ok:
        raise _Refused("tool_call_usage_invalid")


def _message(answer: object, served: str) -> tuple[dict[str, Any], str]:
    if not isinstance(answer, dict) or answer.get("model") != served:
        raise _Refused("tool_call_response_invalid")
    choices = answer.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise _Refused("tool_call_response_invalid")
    message = choices[0].get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise _Refused("tool_call_response_invalid")
    _usage(answer)
    return message, str(choices[0].get("finish_reason"))


def _issued_call(message: dict[str, Any], finish: str, nonce: str) -> dict[str, Any]:
    calls = message.get("tool_calls")
    content = message.get("content")
    if not calls:
        if isinstance(content, str) and _TEXT_CALL.search(content):
            raise _Refused("tool_call_in_text")
        raise _Refused("tool_call_not_issued")
    if finish == "length":
        raise _Refused("tool_call_truncated")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise _Refused("tool_call_invalid")
    call = calls[0]
    function = call.get("function")
    if (
        not isinstance(call.get("id"), str)
        or not call["id"]
        or call.get("type") != "function"
        or not isinstance(function, dict)
    ):
        raise _Refused("tool_call_invalid")
    if function.get("name") != TOOL_NAME:
        raise _Refused("tool_name_invalid")
    _arguments(function.get("arguments"), nonce)
    if finish not in _FINISH_AFTER_CALL:
        raise _Refused("tool_call_finish_invalid")
    return call


def _tools() -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": TOOL_NAME,
                "description": "Look up the status of one order.",
                "parameters": dict(TOOL_ARGUMENTS_SCHEMA),
            },
        }
    ]


class ToolCallCompatibility:
    """Judges whether a served model issues a valid tool call and consumes its result, through the
    engine and through the LiteLLM route."""

    def __init__(
        self,
        http: Callable[..., tuple[int, bytes]] = _http,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._clock = clock

    def check(
        self,
        *,
        serving_endpoint: str,
        served_model_name: str,
        serving_api_key: str,
        litellm_base_url: str,
        litellm_alias: str,
        litellm_api_key: str,
    ) -> ToolCallReport:
        serving = self._target(
            "serving", f"http://{serving_endpoint}", served_model_name, serving_api_key
        )
        litellm = self._target("litellm", litellm_base_url, litellm_alias, litellm_api_key)
        for report in (serving, litellm):
            if not report.ok:
                return ToolCallReport(False, f"{report.target}:{report.code}", serving, litellm)
        return ToolCallReport(True, "compatible", serving, litellm)

    def check_serving(
        self,
        *,
        serving_endpoint: str,
        served_model_name: str,
        serving_api_key: str,
        max_tokens: int = MAX_TOKENS,
    ) -> TargetReport:
        """The serving half alone, for the readiness of a deployment (FTF-1006-P2). It adds one
        step before the forced call: the same request with `tool_choice` "auto". A forced call
        can be built by the engine itself; only an auto call has to come out of the engine's
        configured tool-call parser, so only this step sees a wrong one."""
        return self._target(
            "serving",
            f"http://{serving_endpoint}",
            served_model_name,
            serving_api_key,
            auto=True,
            max_tokens=min(MAX_TOKENS, max_tokens),
        )

    def check_gateway(self, *, base_url: str, model: str, api_key: str) -> TargetReport:
        """The LiteLLM half, for `serving register` (FTF-1006-P3b): the same three steps as
        `check_serving` (the AUTO call, the forced call, the tool result) on the gateway `model`
        (the registered model's id, or an alias),
        each request tagged with `PROBE_TAG` and without `max_tokens` (the serving front behind the
        alias injects the deployment's own output cap)."""
        return self._target(
            "litellm",
            base_url,
            model,
            api_key,
            auto=True,
            max_tokens=None,
            extra={"user": PROBE_TAG, "metadata": {"tags": [PROBE_TAG]}},
        )

    def _target(
        self,
        target: str,
        base: str,
        model: str,
        api_key: str,
        *,
        auto: bool = False,
        max_tokens: int | None = MAX_TOKENS,
        extra: Mapping[str, object] | None = None,
    ) -> TargetReport:
        steps: list[tuple[str, int]] = []
        try:
            self._run(
                base, model, api_key, steps, auto=auto, max_tokens=max_tokens, extra=extra or {}
            )
        except _Refused as refused:
            return TargetReport(target, False, refused.code, tuple(steps))
        return TargetReport(target, True, "compatible", tuple(steps))

    def _chat(
        self, step: str, base: str, api_key: str, body: dict[str, Any], steps: list[Any]
    ) -> Any:
        started = self._clock()
        status, raw = self._http(
            "POST",
            f"{base}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            body=json.dumps(body).encode(),
        )
        steps.append((step, max(0, round((self._clock() - started) * 1000))))
        if status != 200:
            raise _Refused("tool_call_request_failed")
        return _json(raw)

    def _run(
        self,
        base: str,
        model: str,
        api_key: str,
        steps: list[tuple[str, int]],
        *,
        auto: bool = False,
        max_tokens: int | None = MAX_TOKENS,
        extra: Mapping[str, object],
    ) -> None:
        parts = urlsplit(base)
        if (
            not base.startswith(("http://", "https://"))
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise _Refused("target_url_invalid")
        base = base.removesuffix("/")
        nonce = secrets.token_urlsafe(12)
        question = {
            "role": "user",
            "content": f"What is the status of order {nonce}? Include its history.",
        }
        # a bound the caller gives travels in every request; None leaves it to the target
        bound = {} if max_tokens is None else {"max_tokens": max_tokens}
        first = {
            **extra,
            "model": model,
            "messages": [question],
            "tools": _tools(),
            "tool_choice": {"type": "function", "function": {"name": TOOL_NAME}},
            **bound,
            "temperature": 0,
        }
        if auto:
            chosen = {**first, "tool_choice": "auto"}
            message, finish = _message(self._chat(AUTO_STEP, base, api_key, chosen, steps), model)
            _issued_call(message, finish, nonce)
        message, finish = _message(self._chat("tool_call", base, api_key, first, steps), model)
        call = _issued_call(message, finish, nonce)
        second = {
            **extra,
            "model": model,
            "messages": [
                question,
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"order_id": nonce, "status": "shipped"}),
                },
            ],
            "tools": _tools(),
            **bound,
            "temperature": 0,
        }
        message, finish = _message(self._chat("tool_result", base, api_key, second, steps), model)
        text = message.get("content")
        if (
            message.get("tool_calls")
            or not isinstance(text, str)
            or not text
            or text.isspace()
            or finish != "stop"
        ):
            raise _Refused("tool_result_not_consumed")


class ToolCallReadinessProbe:
    """FTF-1006-P2: the `EngineProbe` of a deployment whose compiled configuration carries a
    tool-call parser. The deployment's own probe (base, or base and adapters) comes first; once
    it reads ready, one tool-call round trip through the same serving address must pass before
    this probe ever reads ready. The configuration is immutable for the process, so a passed
    round trip is not repeated on later rounds; a failed one is retried and the deployment is
    never ready while it fails (its code is the probe's code). `last_code` is the latest round
    trip's code while that is the current cause (one of `READINESS_CODES`, FTF-1006-P2b-A2): a
    base or adapter result this probe passes through clears it, never sets it."""

    def __init__(
        self,
        inner: EngineProbe,
        max_output_tokens: int,
        check: ToolCallCompatibility | None = None,
    ) -> None:
        self._inner = inner
        self._max_tokens = max_output_tokens
        self._check = check if check is not None else ToolCallCompatibility()
        self._passed = False
        self.last_code: str | None = None

    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> ProbeResult:
        result = self._inner.probe(endpoint, served_model_name, api_key, engine=engine)
        if not result.ready:
            # the deployment's own probe is not ready: no round trip ran, so no round-trip code
            # is the current cause (a code from an earlier round never outlives this)
            self.last_code = None
            return result
        if self._passed:
            return result
        report = self._check.check_serving(
            serving_endpoint=endpoint,
            served_model_name=served_model_name,
            serving_api_key=api_key,
            max_tokens=self._max_tokens,
        )
        if not report.ok:
            self.last_code = report.code if report.code in READINESS_CODES else None
            return ProbeResult(False, report.code)
        self._passed = True
        return result
