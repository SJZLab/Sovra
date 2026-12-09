"""FTF-1006-P2 -- tool-call compatibility validation wired into live serving
(FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 68, 77, 81).

What is proven here, each on the real code (no production function is replaced):

  * `derive_tool_call_parser`: the engine parser comes from the VERIFIED chat template alone
    (one pinned markup -> one pinned parser; no tools in the template -> none; tools with unknown
    or ambiguous markup, disagreeing template sources or a template that is not one text ->
    typed refusal);
  * `compile_serving_inputs`: the parser is part of the compiled argv, the expected parser
    namespace and the configuration digest; a caller cannot supply one; the argv guard refuses a
    half-configured or unpinned parser;
  * the local `ServingController` through its real `start`: a tool-capable version reads ready
    only after the tool-call round trip (auto call, forced call, tool result) went through the
    serving address; an engine that answers the call as text (always, or only for the auto call),
    truncates it, names another function, breaks the argument schema or does not consume the
    result is never ready; a template with unknown markup is refused before anything is leased,
    recorded or launched; a template without tools is served with no tool option and no tool
    request.

The engine is the stand-in (tests/tasks/ftf_1003_stand_in_engine.py): it stands in for the tool
PROTOCOL only. What the pinned engine's real parser and a real template produce is real-GPU
evidence (owed).
"""

# mypy: disable-error-code="no-untyped-call,no-any-return"
# ruff: noqa: E501
from __future__ import annotations

import copy
import dataclasses
import importlib.util
import json
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2 = _load("ftf1003p2_for_1006p2", "tests/tasks/test_ftf_1003_p2.py")
l2 = _load("ftf1004p2_for_1006p2", "tests/tasks/test_ftf_1004_p2.py")

from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

CID = "FTF-1006-P2"
FAILURES: list[str] = []
BASE = "support-agent-v7"
KEY = "sk-test-key"

HERMES = "{% if tools %}<tools>{{ tools | tojson }}</tools>{% endif %}{{ messages }}<tool_call>"
MISTRAL = "{% if tools %}[AVAILABLE_TOOLS]{{ tools }}{% endif %}{{ messages }}[TOOL_CALLS]"
LLAMA = "{% if tools %}{{ tools }}{% endif %}{{ messages }}<|python_tag|>"
PLAIN = "{{ messages }}"
UNKNOWN = "{% if tools %}{{ tools }}{% endif %}{{ messages }}<call>"
TWO = HERMES + "[TOOL_CALLS]"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)
        if mutant_exit.mutant_run():
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


def model(fx: Any, name: str, template: object, **extra: str) -> Any:
    """A copy of the fixture whose approved base version is a model directory with `template`."""
    clone = copy.copy(fx)
    clone.model_uri = f"models/{name}"
    files: dict[str, str | bytes] = {
        "config.json": json.dumps({"architectures": ["LlamaForCausalLM"], "model_type": "llama"}),
        "model.safetensors": p2.p1.safetensors_bytes((0.5, -1.0)),
        **extra,
    }
    if template is not None:
        files["tokenizer_config.json"] = json.dumps({"chat_template": template})
    clone.write(clone.model_uri, files)
    clone.artifact = dataclasses.replace(
        fx.artifact,
        source_uri=clone.model_uri,
        registry_weights_digest=clone.digest(clone.model_uri),
    )
    return clone


def refusal(run: Any) -> tuple[str, str] | None:
    try:
        run()
    except sc.VllmServingConfigError as exc:
        return exc.code, exc.reason
    return None


# -- the parser comes from the verified template ----------------------------------------------------


def derive_suite(fx: Any) -> None:
    for name, template, parser in (
        ("d-hermes", HERMES, "hermes"),
        ("d-mistral", MISTRAL, "mistral"),
        ("d-llama", LLAMA, "llama3_json"),
        ("d-plain", PLAIN, None),
        ("d-none", None, None),
        # the word inside another word is not the `tools` variable
        ("d-word", "{{ messages }}{{ toolset }}<tool_call>", None),
    ):
        got = sc.derive_tool_call_parser(model(fx, name, template).root / f"models/{name}")
        check(f"derive: {name} -> {parser} (got {got})", got == parser)
    unknown = ("tool_parser_unknown", "template_tool_markup_matches_no_single_pinned_parser")
    for name, template in (("d-unknown", UNKNOWN), ("d-two", TWO)):
        directory = model(fx, name, template).root / f"models/{name}"
        got_refusal = refusal(lambda d=directory: sc.derive_tool_call_parser(d))
        check(f"derive: {name} is refused {unknown} (got {got_refusal})", got_refusal == unknown)
    check(
        "derive: every parser of the markup table is a pinned parser, each markup once",
        {parser for _m, parser in sc.TOOL_CALL_MARKUP} == set(sc.TOOL_CALL_PARSERS)
        and len({m for m, _p in sc.TOOL_CALL_MARKUP}) == len(sc.TOOL_CALL_MARKUP),
    )
    # the template sources of one directory must agree, and be one text
    same = model(fx, "d-same", HERMES, **{"chat_template.jinja": HERMES})
    check(
        "derive: the same template in two sources is one template",
        sc.derive_tool_call_parser(same.root / "models/d-same") == "hermes",
    )
    jinja_only = model(fx, "d-jinja", None, **{"chat_template.jinja": MISTRAL})
    check(
        "derive: a template in chat_template.jinja alone is read",
        sc.derive_tool_call_parser(jinja_only.root / "models/d-jinja") == "mistral",
    )
    json_only = model(
        fx, "d-json", None, **{"chat_template.json": json.dumps({"chat_template": LLAMA})}
    )
    check(
        "derive: a template in chat_template.json alone is read",
        sc.derive_tool_call_parser(json_only.root / "models/d-json") == "llama3_json",
    )
    for name, extra, template, reason in (
        ("d-split", {"chat_template.jinja": PLAIN}, HERMES, "chat_template_sources_disagree"),
        (
            "d-split-json",
            {"chat_template.json": json.dumps({"chat_template": MISTRAL})},
            HERMES,
            "chat_template_sources_disagree",
        ),
        ("d-list", {}, [{"name": "default", "template": HERMES}], "chat_template_is_not_one_text"),
    ):
        directory = model(fx, name, template, **extra).root / f"models/{name}"
        got_refusal = refusal(lambda d=directory: sc.derive_tool_call_parser(d))
        check(
            f"derive: {name} is refused serving_value_invalid {reason} (got {got_refusal})",
            got_refusal == ("serving_value_invalid", reason),
        )
    binary = model(fx, "d-binary", None)
    (binary.root / "models/d-binary/chat_template.jinja").write_bytes(b"\xff\xfe\x00")
    got_refusal = refusal(lambda: sc.derive_tool_call_parser(binary.root / "models/d-binary"))
    check(
        f"derive: an unreadable template is refused (got {got_refusal})",
        got_refusal == ("serving_value_invalid", "chat_template_unreadable"),
    )


# -- the parser is part of the compiled configuration ---------------------------------------------


def compile_suite(fx: Any) -> None:
    def compiled(variant: Any) -> Any:
        return sc.compile_serving_inputs(
            variant.request(), declaration=variant.declaration, artifact=variant.artifact
        )

    plain = compiled(fx)
    tools = compiled(model(fx, "c-hermes", HERMES))
    other = compiled(model(fx, "c-mistral", MISTRAL))
    check(
        f"compile: a tool template adds exactly the two engine options, last ({tools.argv[-3:]})",
        tools.argv[-3:] == ("--enable-auto-tool-choice", "--tool-call-parser", "hermes")
        and tools.argv.count("--tool-call-parser") == 1
        and tools.tool_call_parser == "hermes"
        and other.argv[-1] == "mistral"
        and other.tool_call_parser == "mistral",
    )
    check(
        "compile: the pinned release is asked for exactly these parsed values",
        tools.expected_namespace["enable_auto_tool_choice"] is True
        and tools.expected_namespace["tool_call_parser"] == "hermes"
        and other.expected_namespace["tool_call_parser"] == "mistral",
    )
    check(
        "compile: a template without tools compiles no tool option, key or parser",
        not any("tool" in argument for argument in plain.argv)
        and not any("tool" in key for key in plain.expected_namespace)
        and plain.tool_call_parser is None,
    )
    same_files = compiled(model(fx, "c-hermes", HERMES))
    check(
        "compile: the configuration digest covers the parser",
        len({plain.serving_config_sha256, tools.serving_config_sha256, other.serving_config_sha256})
        == 3
        and same_files.serving_config_sha256 == tools.serving_config_sha256,
    )
    unknown = model(fx, "c-unknown", UNKNOWN)
    got = refusal(lambda: compiled(unknown))
    check(
        f"compile: tools with unknown markup are refused (got {got})",
        got is not None and got[0] == "tool_parser_unknown",
    )
    check(
        "compile: the refusal code is a declared serving code",
        "tool_parser_unknown" in sc.VLLM_SERVING_ERROR_CODES,
    )
    # nothing tool-related is accepted from the caller
    for key, value in (
        ("tool_call_parser", "hermes"),
        ("enable_auto_tool_choice", True),
        ("chat_template", HERMES),
        ("tool-call-parser", "hermes"),
    ):
        got = refusal(
            lambda k=key, v=value: sc.compile_serving_inputs(
                fx.request(**{k: v}), declaration=fx.declaration, artifact=fx.artifact
            )
        )
        check(
            f"compile: the caller's `{key}` is refused (got {got})",
            got is not None and got[0] == "serving_flag_not_allowed",
        )
    # the argv guard on its own
    base = tuple(plain.argv)
    for label, argv, expected in (
        (
            "auto tool choice without a parser",
            (*base, "--enable-auto-tool-choice"),
            ("serving_value_invalid", "tool_call_arguments_inconsistent"),
        ),
        (
            "a parser without auto tool choice",
            (*base, "--tool-call-parser", "hermes"),
            ("serving_value_invalid", "tool_call_arguments_inconsistent"),
        ),
        (
            "a parser that is not pinned",
            (*base, "--enable-auto-tool-choice", "--tool-call-parser", "pythonic"),
            ("serving_value_invalid", "argument_value_invalid"),
        ),
        (
            "a parser plugin",
            (*tools.argv, "--tool-parser-plugin", "/tmp/x.py"),
            ("serving_flag_not_allowed", "argument_not_on_allow_list"),
        ),
        (
            "a chat template from outside the artifact",
            (*tools.argv, "--chat-template", "/tmp/x.jinja"),
            ("serving_flag_not_allowed", "argument_not_on_allow_list"),
        ),
    ):
        got = refusal(lambda a=argv: sc.check_vllm_arguments(a, fx.declaration))
        check(f"argv guard: {label} is refused {expected} (got {got})", got == expected)
    check(
        "argv guard: the compiled tool argv passes",
        refusal(lambda: sc.check_vllm_arguments(tools.argv, fx.declaration)) is None,
    )
    for bad in ("pythonic", "", "HERMES"):
        got = refusal(
            lambda b=bad: sc.plan_serving_inputs(
                fx.request(),
                declaration=fx.declaration,
                artifact=fx.artifact,
                tool_call_parser=b,
            )
        )
        check(
            f"plan: a parser {bad!r} that is not pinned is refused (got {got})",
            got == ("serving_value_invalid", "tool_call_parser_not_pinned"),
        )


# -- the readiness probe ---------------------------------------------------------------------------


class _Inner:
    def __init__(self, results: list[vc.ProbeResult]) -> None:
        self.results = results
        self.calls: list[tuple[str, str, str, str | None]] = []

    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> vc.ProbeResult:
        self.calls.append((endpoint, served_model_name, api_key, engine))
        return self.results[min(len(self.calls), len(self.results)) - 1]


class _Check:
    def __init__(self, codes: list[str]) -> None:
        self.codes = codes
        self.calls: list[dict[str, object]] = []

    def check_serving(self, **kw: object) -> tcv.TargetReport:
        self.calls.append(kw)
        code = self.codes[min(len(self.calls), len(self.codes)) - 1]
        return tcv.TargetReport("serving", code == "compatible", code)


def probe_suite() -> None:
    ready, waiting = (
        vc.ProbeResult(True, "ready"),
        vc.ProbeResult(False, "engine_health_unavailable"),
    )
    unsafe = vc.ProbeResult(False, "authentication_not_enforced", unsafe=True)
    inner, checker = _Inner([waiting, unsafe, ready]), _Check(["tool_call_in_text", "compatible"])
    probe = tcv.ToolCallReadinessProbe(inner, 512, checker)  # type: ignore[arg-type]
    first = probe.probe("127.0.0.1:1", BASE, KEY, engine="127.0.0.1:2")
    second = probe.probe("127.0.0.1:1", BASE, KEY, engine="127.0.0.1:2")
    check(
        "probe: while the deployment's own probe is not ready its answer is passed on and no tool request is sent",
        first is waiting and second is unsafe and checker.calls == [],
    )
    third = probe.probe("127.0.0.1:1", BASE, KEY, engine="127.0.0.1:2")
    check(
        f"probe: a failed round trip is not ready and carries the tool code ({third})",
        third == vc.ProbeResult(False, "tool_call_in_text"),
    )
    fourth = probe.probe("127.0.0.1:1", BASE, KEY, engine="127.0.0.1:2")
    fifth = probe.probe("127.0.0.1:1", BASE, KEY, engine="127.0.0.1:2")
    check(
        "probe: ready only after a passed round trip; a passed round trip is not repeated",
        fourth is ready and fifth is ready and len(checker.calls) == 2,
    )
    check(
        f"probe: the round trip goes to the serving address with the served name, the key and the deployment's output cap ({checker.calls[:1]})",
        checker.calls[0]
        == {
            "serving_endpoint": "127.0.0.1:1",
            "served_model_name": BASE,
            "serving_api_key": KEY,
            "max_tokens": 512,
        }
        and inner.calls[0] == ("127.0.0.1:1", BASE, KEY, "127.0.0.1:2"),
    )
    flapping = _Inner([ready, waiting, ready])
    again = tcv.ToolCallReadinessProbe(flapping, 512, _Check(["compatible"]))  # type: ignore[arg-type]
    answers = [again.probe("e", BASE, KEY) for _ in range(3)]
    check(
        "probe: after the round trip passed, readiness still follows the deployment's own probe",
        [a.ready for a in answers] == [True, False, True],
    )
    default = tcv.ToolCallReadinessProbe(_Inner([ready]), 512)  # type: ignore[arg-type]
    check(
        "probe: the default check is the FTF-1006 library's",
        isinstance(default._check, tcv.ToolCallCompatibility),
    )


def library_suite() -> None:
    """`check_serving` against a scripted HTTP function: the auto step, its judgement, the cap."""
    sent: list[dict[str, Any]] = []

    def http(method: str, url: str, **kw: Any) -> tuple[int, bytes]:
        body = json.loads(kw["body"])
        sent.append({"url": url, "body": body, "headers": kw["headers"]})
        nonce = body["messages"][0]["content"].split("order ")[1].split("?")[0]
        if body["messages"][-1]["role"] == "tool":
            message: dict[str, Any] = {"role": "assistant", "content": "shipped"}
            finish = "stop"
        elif mode[0] == "auto_text" and body.get("tool_choice") == "auto":
            message, finish = {"role": "assistant", "content": '<tool_call>{"name": "x"}'}, "stop"
        else:
            arguments = json.dumps({"order_id": nonce, "include_history": True})
            call = {"id": "c1", "type": "function", "function": {"name": tcv.TOOL_NAME, "arguments": arguments}}  # fmt: skip
            message, finish = (
                {"role": "assistant", "content": None, "tool_calls": [call]},
                "tool_calls",
            )
        answer = {"model": body["model"], "choices": [{"message": message, "finish_reason": finish}],
                  "usage": {"prompt_tokens": 3, "completion_tokens": 2}}  # fmt: skip
        return 200, json.dumps(answer).encode()

    mode = ["ok"]
    checker = tcv.ToolCallCompatibility(http=http)
    report = checker.check_serving(
        serving_endpoint="127.0.0.1:9", served_model_name=BASE, serving_api_key=KEY
    )
    check(
        f"library: the serving check runs the auto call, the forced call, then the tool result ({[s for s, _ in report.steps]})",
        report.ok
        and report.target == "serving"
        and [s for s, _ in report.steps] == [tcv.AUTO_STEP, *tcv.PROBE_STEPS]
        and tcv.AUTO_STEP == "tool_call_auto",
    )
    check(
        "library: the auto request differs from the forced one in `tool_choice` alone; all go to the serving address with the key",
        len(sent) == 3
        and sent[0]["body"]["tool_choice"] == "auto"
        and {**sent[0]["body"], "tool_choice": sent[1]["body"]["tool_choice"]} == sent[1]["body"]
        and sent[1]["body"]["tool_choice"]
        == {"type": "function", "function": {"name": tcv.TOOL_NAME}}
        and all(s["url"] == "http://127.0.0.1:9/v1/chat/completions" for s in sent)
        and all(s["headers"]["Authorization"] == f"Bearer {KEY}" for s in sent)
        and all(s["body"]["max_tokens"] == tcv.MAX_TOKENS for s in sent),
    )
    sent.clear()
    checker.check_serving(
        serving_endpoint="127.0.0.1:9", served_model_name=BASE, serving_api_key=KEY, max_tokens=64
    )
    low = [s["body"]["max_tokens"] for s in sent]
    sent.clear()
    checker.check_serving(
        serving_endpoint="127.0.0.1:9", served_model_name=BASE, serving_api_key=KEY, max_tokens=9000
    )
    high = [s["body"]["max_tokens"] for s in sent]
    check(
        f"library: the output bound is the smaller of the deployment's cap and the check's own ({low} {high})",
        low == [64, 64, 64] and high == [tcv.MAX_TOKENS] * 3,
    )
    mode[0] = "auto_text"
    sent.clear()
    report = checker.check_serving(
        serving_endpoint="127.0.0.1:9", served_model_name=BASE, serving_api_key=KEY
    )
    check(
        f"library: an auto call answered as text fails as tool_call_in_text at the first step, nothing after it ({report.code})",
        not report.ok
        and report.code == "tool_call_in_text"
        and [s for s, _ in report.steps] == [tcv.AUTO_STEP]
        and len(sent) == 1,
    )
    sent.clear()
    whole = checker.check(
        serving_endpoint="127.0.0.1:9",
        served_model_name=BASE,
        serving_api_key=KEY,
        litellm_base_url="http://127.0.0.1:9",
        litellm_alias=BASE,
        litellm_api_key=KEY,
    )
    check(
        "library: the two-target check is unchanged (no auto step; an engine that only fails the auto call passes it)",
        whole.capable
        and [s for s, _ in whole.serving.steps] == list(tcv.PROBE_STEPS)
        and not any(s["body"].get("tool_choice") == "auto" for s in sent),
    )


# -- the local controller, through its real start --------------------------------------------------


def tool_requests(case: Any, deployment_id: str) -> list[dict[str, Any]]:
    return [
        r
        for r in case.record(deployment_id).get("requests", [])
        if r.get("method") == "POST" and "tools" in r.get("body", {})
    ]


def controller_suite(fx: Any, gate: Any, factory: Any) -> None:
    hermes = model(fx, "s-hermes", HERMES)
    case = p2.Case(hermes, gate, factory)
    thread = threading.Thread(
        target=lambda: setattr(case, "result", case.start("tools-prod")), daemon=True
    )
    thread.start()
    check("serve: a tool-capable version reads ready", case.wait_event("ready"))
    first = case.events[0]["deployment"] if case.events else {}
    deployment_id = str(first.get("id"))
    seen = case.record(deployment_id)
    argv = list(seen.get("argv", []))
    check(
        f"serve: the engine is launched with the parser of the verified template ({argv[-3:]})",
        argv[-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"],
    )
    compiled = case.validated[0] if case.validated else None
    check(
        "serve: the recorded configuration digest is the compiled one, parser included",
        compiled is not None
        and compiled.tool_call_parser == "hermes"
        and first.get("serving_config_sha256") == compiled.serving_config_sha256,
    )
    probes = tool_requests(case, deployment_id)
    choices = [r["body"].get("tool_choice") for r in probes]
    check(
        f"serve: ready came after exactly one authenticated round trip through the front: auto call, forced call, tool result ({choices})",
        len(probes) == 3
        and choices[0] == "auto"
        and isinstance(choices[1], dict)
        and choices[2] is None
        and probes[2]["body"]["messages"][-1]["role"] == "tool"
        and all(r["auth"] for r in probes)
        and all(r["body"]["model"] == BASE for r in probes)
        and all(r["body"]["max_tokens"] == tcv.MAX_TOKENS for r in probes),
    )
    status, answer = l2.call(
        case.port,
        "/v1/chat/completions",
        KEY,
        {
            "model": BASE,
            "messages": [
                {
                    "role": "user",
                    "content": "What is the status of order A-17? Include its history.",
                }
            ],
            "tools": tcv._tools(),
            "tool_choice": "auto",
            "max_tokens": 64,
        },
    )
    call = ((answer or {}).get("choices") or [{}])[0].get("message", {}).get("tool_calls") or [{}]
    check(
        f"serve: a client's tool request through the serving address gets a structured call ({status})",
        status == 200
        and call[0].get("function", {}).get("name") == tcv.TOOL_NAME
        and json.loads(call[0]["function"]["arguments"])
        == {"order_id": "A-17", "include_history": True},
    )
    check(
        "serve: the record is ready",
        case.store.get(p2.PROJECT, uuid.UUID(deployment_id)).state == "ready",
    )
    case.controller.request_stop()
    thread.join(30)
    check(
        f"serve: stop -> TERMINATED ({getattr(case.result, 'status', None)})",
        not thread.is_alive() and getattr(case.result, "status", None) == "TERMINATED",
    )
    check(
        "serve: the round trip was not repeated on later probe rounds",
        len(tool_requests(case, deployment_id)) == 4,  # the three of the probe, the client's one
    )

    # only visible at the engine: never ready
    for mode, why in (
        ("tool_text", "the call comes back as text (wrong parser)"),
        (
            "tool_text_auto",
            "only the auto call comes back as text (wrong parser behind a forced call)",
        ),
        ("tool_truncated", "the call is cut short"),
        ("tool_wrong_name", "the call names another function"),
        ("tool_bad_args", "the arguments break the advertised schema"),
        ("tool_no_consume", "the tool result is answered with another call"),
    ):
        failing = p2.Case(hermes, gate, factory, mode=mode, startup=1.0)
        result = l2.bounded(failing, f"t-{mode.replace('_', '-')}", dict(p2.SERVING))
        check(
            f"{mode} ({why}): never ready, FAILED startup_timeout ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            getattr(result, "status", None) == "FAILED"
            and getattr(result, "code", None) == "startup_timeout"
            and not any(e.get("event") == "ready" for e in failing.events),
        )

    # visible in the verified files: refused before anything is leased, recorded or launched
    unknown = p2.Case(model(fx, "s-unknown", UNKNOWN), gate, factory)
    result = l2.bounded(unknown, "t-unknown", dict(p2.SERVING))
    check(
        f"unknown markup: REFUSED tool_parser_unknown ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
        (getattr(result, "status", None), getattr(result, "code", None))
        == ("REFUSED", "tool_parser_unknown"),
    )
    check("unknown markup: nothing leased, recorded or launched", l2.nothing_started(unknown))
    for key, value in (("tool_call_parser", "hermes"), ("enable_auto_tool_choice", True)):
        supplied = p2.Case(hermes, gate, factory)
        result = l2.bounded(supplied, "t-supplied", {**p2.SERVING, key: value})
        check(
            f"a caller's `{key}`: REFUSED, nothing started ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            (getattr(result, "status", None), getattr(result, "code", None))
            == ("REFUSED", "serving_flag_not_allowed")
            and l2.nothing_started(supplied),
        )

    # a template without tools: served as before, no tool option, no tool request
    plain = p2.Case(fx, gate, factory)
    thread = threading.Thread(
        target=lambda: setattr(plain, "result", plain.start("plain-prod")), daemon=True
    )
    thread.start()
    check("plain: a version whose template renders no tools reads ready", plain.wait_event("ready"))
    plain_id = str((plain.events[0]["deployment"] if plain.events else {}).get("id"))
    plain_seen = plain.record(plain_id)
    check(
        "plain: no tool option reaches the engine and no tool request is sent",
        not any("tool" in a for a in plain_seen.get("argv", []))
        and tool_requests(plain, plain_id) == [],
    )
    status, _ = l2.call(
        plain.port,
        "/v1/chat/completions",
        KEY,
        {
            "model": BASE,
            "messages": [{"role": "user", "content": "order A-1?"}],
            "tools": tcv._tools(),
            "max_tokens": 8,
        },
    )
    check(f"plain: a client's tool request is not served ({status})", status != 200)
    plain.controller.request_stop()
    thread.join(30)

    # the probe chosen for a compiled deployment
    chooser = p2.Case(hermes, gate, factory)
    with_tools = chooser.controller._compile(
        chooser.store.approve(p2.PROJECT, p2.VERSION), "k", dict(p2.SERVING), {}
    )
    chosen = chooser.controller._probe_for(BASE, with_tools)
    check(
        "the tool probe wraps the deployment's own probe exactly when a parser is compiled in, with the deployment's output cap",
        isinstance(chosen, tcv.ToolCallReadinessProbe)
        and chosen._inner is chooser.controller._probe
        and chosen._max_tokens == p2.SERVING["max_output_tokens"],
    )
    without = p2.Case(fx, gate, factory)
    no_tools = without.controller._compile(
        without.store.approve(p2.PROJECT, p2.VERSION), "k", dict(p2.SERVING), {}
    )
    check(
        "a deployment without a parser keeps its own probe",
        without.controller._probe_for(BASE, no_tools) is without.controller._probe,
    )


def main() -> None:
    fx = p2.p1.Fixture()
    try:
        derive_suite(fx)
        compile_suite(fx)
        probe_suite()
        library_suite()
        with p2.sqlite_world() as (factory, _audit, gate):
            controller_suite(fx, gate, factory)
    finally:
        fx.close()
    failures = FAILURES + p2.FAILURES + l2.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
