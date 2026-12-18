"""FTF-1006-P2b -- tool-call compatibility validation wired into live serving, both placements
(FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 68, 77, 81).

The engine tool-call parser of a deployment is the approved model version's RECORDED parser
(`model_versions.tool_call_parser`, written by import validation: FTF-1006-P2a), compiled in only
when the verified template still derives the same one. Proven here, each on the real code:

  * `compile_serving_inputs` / `plan_serving_inputs`: the recorded parser is part of the argv,
    the expected parser namespace and the configuration digest; no record -> no tool option,
    whatever the files say, and the certified identity of such a configuration is unchanged; a
    record the verified template does not derive is `tool_parser_mismatch`; a caller cannot
    supply a parser; the argv guard refuses a half-configured or unpinned parser; the file-free
    plan and the verified compile give one identity;
  * the pod plan carries the recorded parser only when there is one;
  * the local `ServingController` through its real `start`, and the real pod entry (`run_pod`):
    a tool-capable version reads ready only after the tool-call round trip (auto call, forced
    call, tool result) went through the serving address; an engine that answers the call as text
    (always, or only for the auto call), truncates it, names another function, breaks the
    argument schema or does not consume the result is never ready;
  * where a wrong record is caught: the local controller refuses before anything is leased,
    recorded or launched; the BYOC controller cannot read the files, so there the POD refuses
    before the engine is launched (`tool_parser_mismatch`, never ready);
  * the BYOC controller plans the recorded parser into the Job's plan; the pod spec is the same
    pod as without it.

The engine is the stand-in (tests/tasks/ftf_1003_stand_in_engine.py): it stands in for the tool
PROTOCOL only. What the pinned engine's real parser and a real template produce is real-GPU
evidence (owed).
"""

# mypy: disable-error-code="no-untyped-call,no-any-return,assignment,unused-ignore,attr-defined"
# ruff: noqa: E501
from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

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


p4 = _load("ftf1003p4_for_1006p2", "tests/tasks/test_ftf_1003_p4.py")
pb = _load("ftf1003p4byoc_for_1006p2", "tests/tasks/test_ftf_1003_p4_byoc.py")
l2 = _load("ftf1004p2_for_1006p2", "tests/tasks/test_ftf_1004_p2.py")
p2 = pb.p2

from workers.deploy import serving_pod as sp  # noqa: E402
from workers.deploy import serving_store_binding as store_binding  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

from app.serving import serving_deployment_store as deployment_store  # noqa: E402

CID = "FTF-1006-P2b"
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


def model(fx: Any, name: str, template: object, recorded: str | None = None, **extra: str) -> Any:
    """A copy of the fixture whose approved base version is a model directory with `template`
    and whose model version RECORDS the parser `recorded`."""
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
        tool_call_parser=recorded,
    )
    return clone


def case(variant: Any, gate: Any, factory: Any, **kw: Any) -> Any:
    """A local controller whose approval gate returns `variant`'s version, recorded parser
    included (the gate is the real store module over the scenario's version row)."""
    made = p2.Case(variant, gate, factory, **kw)
    gate.version.tool_call_parser = variant.artifact.tool_call_parser
    return made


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
        ("d-unknown", UNKNOWN, None),
        ("d-two", TWO, None),
    ):
        got = sc.derive_tool_call_parser(model(fx, name, template).root / f"models/{name}")
        check(f"derive: {name} -> {parser} (got {got})", got == parser)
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
        (
            "d-list-json",
            {"chat_template.json": json.dumps({"chat_template": 7})},
            None,
            "chat_template_is_not_one_text",
        ),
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


def compiled(variant: Any) -> Any:
    return sc.compile_serving_inputs(
        variant.request(), declaration=variant.declaration, artifact=variant.artifact
    )


def planned(variant: Any) -> Any:
    return sc.plan_serving_inputs(
        variant.request(), declaration=variant.declaration, artifact=variant.artifact
    )


def compile_suite(fx: Any) -> None:
    plain = compiled(fx)
    tools = compiled(model(fx, "c-hermes", HERMES, "hermes"))
    other = compiled(model(fx, "c-mistral", MISTRAL, "mistral"))
    check(
        f"compile: a recorded parser the template confirms adds exactly the two engine options, last ({tools.argv[-3:]})",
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
        "compile: no record compiles no tool option, key or parser",
        not any("tool" in argument for argument in plain.argv)
        and not any("tool" in key for key in plain.expected_namespace)
        and plain.tool_call_parser is None,
    )
    # a configuration without a recorded parser keeps its certified identity: the digest is
    # still the digest of exactly the FTF-1003 identity document (no tool key entered it)
    identity = {
        "argv": list(plain.argv),
        "environment": dict(sc.ENGINE_ENVIRONMENT),
        "api_key_secret_ref": fx.declaration.api_key_secret_ref,
        "weights_digest": fx.artifact.registry_weights_digest,
        "adapter_digests": {},
        "vllm_version": sc.VLLM_PINNED_VERSION,
        "deployment_id": fx.request()["deployment_id"],
        "front_limits": {key: fx.request()[key] for key in sc.FRONT_LIMIT_KEYS},
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    check(
        "compile: without a recorded parser the configuration digest is the certified identity document's, unchanged",
        plain.serving_config_sha256 == hashlib.sha256(canonical).hexdigest()
        and sc._sha256(sc._canonical(identity)) == plain.serving_config_sha256,
    )
    # no record: served without tool calls, whatever the files say
    unrecorded = model(fx, "c-unrecorded", HERMES)
    silent = compiled(unrecorded)
    check(
        "compile: a tool template with NO recorded parser compiles no tool option (no backfill by the files)",
        not any("tool" in argument for argument in silent.argv) and silent.tool_call_parser is None,
    )
    same_files = compiled(model(fx, "c-hermes", HERMES, "hermes"))
    recorded_twin = compiled(model(fx, "c-unrecorded", HERMES, "hermes"))
    check(
        "compile: the configuration digest covers the parser",
        len({plain.serving_config_sha256, tools.serving_config_sha256, other.serving_config_sha256})
        == 3
        and same_files.serving_config_sha256 == tools.serving_config_sha256
        and recorded_twin.serving_config_sha256 != silent.serving_config_sha256,
    )
    # a record the verified template does not derive
    mismatch = ("tool_parser_mismatch", "verified_template_does_not_derive_the_recorded_parser")
    for label, template, recorded in (
        ("a recorded parser on a template without tools", PLAIN, "hermes"),
        ("a recorded parser on another parser's template", HERMES, "mistral"),
        ("a recorded parser on a template with unknown markup", UNKNOWN, "hermes"),
        ("a recorded parser on a template with two markups", TWO, "hermes"),
        ("a recorded parser and no template at all", None, "llama3_json"),
    ):
        got = refusal(lambda t=template, r=recorded: compiled(model(fx, "c-mismatch", t, r)))
        check(f"compile: {label} is refused {mismatch} (got {got})", got == mismatch)
    check(
        "compile: the refusal code is a declared serving code, and one a pod may end with",
        "tool_parser_mismatch" in sc.VLLM_SERVING_ERROR_CODES
        and "tool_parser_mismatch" in sp.POD_OUTCOME_CODES,
    )
    # FTF-1006-P2b-A3: a tool-capable deployment's output cap must hold the tool-call round trip
    # its readiness probe makes (`tcv.MAX_TOKENS`, the one constant compile and probe both read)
    hermes = model(fx, "c-hermes", HERMES, "hermes")
    floor = tcv.MAX_TOKENS

    def capped(variant: Any, cap: int) -> Any:
        return sc.compile_serving_inputs(
            variant.request(max_output_tokens=cap),
            declaration=variant.declaration,
            artifact=variant.artifact,
        )

    def plan_capped(variant: Any, cap: int) -> Any:
        return sc.plan_serving_inputs(
            variant.request(max_output_tokens=cap),
            declaration=variant.declaration,
            artifact=variant.artifact,
        )

    plan_below = refusal(lambda: plan_capped(hermes, floor - 1))
    check(
        f"plan: the file-free plan (BYOC's) refuses a tool-capable cap one below too ({plan_below})",
        plan_below == ("tool_call_output_cap_too_small", "output_cap_below_tool_call_round_trip"),
    )
    check(
        "plan: ... and plans one exactly at the probe's tokens, with the parser",
        plan_capped(hermes, floor).tool_call_parser == "hermes",
    )
    below = refusal(lambda: capped(hermes, floor - 1))
    check(
        f"compile: a tool-capable cap one below the probe's {floor} tokens is refused (got {below})",
        below == ("tool_call_output_cap_too_small", "output_cap_below_tool_call_round_trip"),
    )
    at_floor = capped(hermes, floor)
    check(
        "compile: a tool-capable cap exactly at the probe's tokens compiles, with the parser",
        at_floor.tool_call_parser == "hermes"
        and at_floor.front_limits["max_output_tokens"] == floor,
    )
    check(
        "compile: a cap below the probe's tokens without a recorded parser still compiles",
        capped(fx, floor - 1).tool_call_parser is None,
    )
    sent: list[Any] = []

    class _Recording(tcv.ToolCallCompatibility):
        def _target(self, *args: Any, **kwargs: Any) -> Any:
            sent.append(kwargs.get("max_tokens"))
            raise StopIteration

    try:
        _Recording().check_serving(
            serving_endpoint="127.0.0.1:1",
            served_model_name="m",
            serving_api_key="k",
            max_tokens=at_floor.front_limits["max_output_tokens"],
        )
    except StopIteration:
        pass
    check(
        f"probe: at the compiled minimum cap the round trip asks for exactly its own tokens ({sent})",
        sent == [floor],
    )
    with mock.patch.object(tcv, "MAX_TOKENS", floor + 1):
        moved = refusal(lambda: capped(hermes, floor))
    check(
        "compile: the minimum IS the probe's constant (the probe asking for one more token refuses "
        f"the old minimum) ({moved})",
        moved == ("tool_call_output_cap_too_small", "output_cap_below_tool_call_round_trip"),
    )
    check(
        "compile: the cap refusal is a declared serving code, and one a pod may end with",
        "tool_call_output_cap_too_small" in sc.VLLM_SERVING_ERROR_CODES
        and "tool_call_output_cap_too_small" in sp.POD_OUTCOME_CODES,
    )
    for bad in ("pythonic", "", "HERMES", " hermes"):
        # the file-free plan can only see that the name is not pinned; the verified compile sees
        # that the files do not derive it (the record is compared exactly as stored)
        got = refusal(lambda b=bad: planned(model(fx, "c-hermes", HERMES, b)))
        check(
            f"plan: a recorded parser {bad!r} that is not pinned is refused (got {got})",
            got == ("serving_value_invalid", "tool_call_parser_not_pinned"),
        )
        got = refusal(lambda b=bad: compiled(model(fx, "c-hermes", HERMES, b)))
        check(
            f"compile: a recorded parser {bad!r} is not what the hermes template derives (got {got})",
            got == mismatch,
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
            "a parser name that only resembles a pinned one",
            (*base, "--enable-auto-tool-choice", "--tool-call-parser", " Hermes"),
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
    # the file-free plan (a controller that cannot read the files) and the verified compile
    hermes = model(fx, "c-hermes", HERMES, "hermes")
    plan, verified = planned(hermes), compiled(hermes)
    check(
        "plan: the recorded parser is planned as it stands; plan and verified compile give one argv and one digest",
        plan.argv == verified.argv
        and plan.serving_config_sha256 == verified.serving_config_sha256
        and plan.tool_call_parser == "hermes"
        and planned(fx).serving_config_sha256 == plain.serving_config_sha256,
    )
    wrong = model(fx, "c-mismatch", PLAIN, "hermes")
    check(
        "plan: a record the files will not confirm is still planned (the plan reads no file); only the verified compile can refuse it",
        planned(wrong).tool_call_parser == "hermes"
        and refusal(lambda: compiled(wrong)) == mismatch,
    )


def registry_suite(fx: Any) -> None:
    """`validate_with_pinned_vllm` against a stand-in interpreter that replays probe output: the
    compiled parser must be in the pinned engine's own registry. (The real engine environment
    answers this in the integration proof.)"""
    p1 = p2.p1
    tools = compiled(model(fx, "r-hermes", HERMES, "hermes"))

    def validate(built: Any, **probe: Any) -> Any:
        stand_in = p1.StandIn(fx.base, json.dumps(p1.good_probe(built, **probe)) + "\n")
        return sc.validate_with_pinned_vllm(built, engine_python=stand_in.path)

    accepted = validate(tools, tool_parsers=["hermes", "mistral"])
    check(
        f"registry: a compiled parser the engine registers is accepted; the registry is returned ({accepted.tool_parsers})",
        accepted.tool_parsers == ("hermes", "mistral")
        and accepted.namespace["tool_call_parser"] == "hermes",
    )
    unknown = ("vllm_config_rejected", "tool_call_parser_not_registered_in_pinned_engine")
    for label, probe in (
        ("a registry without the compiled parser", {"tool_parsers": ["mistral", "llama3_json"]}),
        ("an empty registry", {"tool_parsers": []}),
        ("no registry in the answer", {}),
        ("a registry that is not a list", {"tool_parsers": "hermes"}),
        ("a registry with a value that is not a name", {"tool_parsers": ["hermes", 7]}),
    ):
        got = refusal(lambda pr=probe: validate(tools, **pr))
        check(f"registry: {label} is refused {unknown} (got {got})", got == unknown)
    # the name is compared as it is compiled, never normalized towards a registry entry
    shouted = dataclasses.replace(tools, tool_call_parser="Hermes ")
    got = refusal(lambda: validate(shouted, tool_parsers=["hermes"]))
    check(
        f"registry: a name that only resembles a registered one is refused (got {got})",
        got == unknown,
    )
    plain = validate(compiled(fx))
    check(
        "registry: a configuration without a parser needs no registry (the certified probe answer still passes)",
        plain.tool_parsers == (),
    )
    probe_source = (
        ROOT / "workers/deploy/adapters/vllm_adapter/engine_parser_probe.py"
    ).read_text()
    check(
        "registry: the probe that runs inside the engine environment reports that release's own registry",
        'result["tool_parsers"] = sorted(ToolParserManager.list_registered())' in probe_source
        and "from vllm.tool_parsers import ToolParserManager" in probe_source,
    )
    asked = p1.StandIn(fx.base, json.dumps(p1.good_probe(tools, tool_parsers=["hermes"])) + "\n")
    sc.validate_with_pinned_vllm(tools, engine_python=asked.path)
    quiet = p1.StandIn(fx.base, json.dumps(p1.good_probe(compiled(fx))) + "\n")
    sc.validate_with_pinned_vllm(compiled(fx), engine_python=quiet.path)
    check(
        "registry: the registry is asked for exactly when a parser is compiled in (the certified request is unchanged otherwise)",
        json.loads(asked.seen()["stdin"]).get("tool_parsers") is True
        and "tool_parsers" not in json.loads(quiet.seen()["stdin"]),
    )


def plan_text_suite(fx: Any) -> None:
    """The pod plan's text: the recorded parser travels only when there is one."""
    pod = p4.Pod(fx)
    base_text = pod.plan().to_json()
    check(
        "plan json: without a recorded parser the text carries no tool key",
        "tool_call_parser" not in json.loads(base_text) and "tool" not in base_text,
    )
    hermes = model(fx, "j-hermes", HERMES, "hermes")
    tool_pod = p4.Pod(hermes)
    tool_pod.artifact = dataclasses.replace(tool_pod.artifact, tool_call_parser="hermes")
    text = tool_pod.plan().to_json()
    parsed = sp.parse_plan(text)
    check(
        "plan json: the recorded parser round trips onto the pod's artifact reference",
        json.loads(text)["tool_call_parser"] == "hermes"
        and parsed.artifact.tool_call_parser == "hermes"
        and parsed.artifact == tool_pod.artifact
        and sp.parse_plan(base_text).artifact.tool_call_parser is None,
    )
    document = json.loads(text)
    for label, value in (("null", None), ("empty", ""), ("a number", 7), ("a list", ["hermes"])):
        try:
            sp.parse_plan(json.dumps({**document, "tool_call_parser": value}))
            got = "accepted"
        except ValueError as exc:
            got = str(exc)
        check(
            f"plan json: a tool_call_parser that is {label} is refused ({got})",
            got == "the pod plan's tool_call_parser must be a parser name when present",
        )
    try:
        sp.parse_plan(json.dumps({**document, "tool_parser_plugin": "x"}))
        got = "accepted"
    except ValueError as exc:
        got = str(exc)
    check(
        f"plan json: any other tool key is an unknown key ({got})",
        got == "the pod plan has missing or unknown keys",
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

    # FTF-1006-P2b-A2: the probe keeps its own failed round trip's code, and only that
    import ast

    refused = {
        node.args[0].value
        for node in ast.walk(ast.parse(Path(tcv.__file__).read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "_Refused"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }
    check(
        f"A2: READINESS_CODES is exactly every code a round trip refuses with ({sorted(refused ^ tcv.READINESS_CODES)})",
        tcv.READINESS_CODES == refused and len(refused) >= 10,
    )
    kept_inner, kept_check = (
        _Inner([waiting, ready, ready]),
        _Check(["tool_call_truncated", "tool_call_in_text"]),
    )
    kept = tcv.ToolCallReadinessProbe(kept_inner, 512, kept_check)  # type: ignore[arg-type]
    seen = [kept.probe("e", BASE, KEY) for _ in range(1)]
    before = kept.last_code
    seen += [kept.probe("e", BASE, KEY) for _ in range(2)]
    check(
        f"A2: a base result passed through sets no code; each failed round trip keeps its own, the latest ({before}, {kept.last_code}, {[r.code for r in seen]})",
        before is None and kept.last_code == "tool_call_in_text",
    )
    stray = tcv.ToolCallReadinessProbe(_Inner([ready]), 512, _Check(["not_a_readiness_code"]))  # type: ignore[arg-type]
    stray.probe("e", BASE, KEY)
    check(
        f"A2: a code outside the closed set is never kept ({stray.last_code})",
        stray.last_code is None,
    )
    # the base reads not ready after a failed round trip: that round trip is no longer the cause
    stale_check = _Check(["tool_call_request_failed"])
    stale = tcv.ToolCallReadinessProbe(_Inner([ready, waiting]), 512, stale_check)  # type: ignore[arg-type]
    stale.probe("e", BASE, KEY)
    after_failure = stale.last_code
    stale.probe("e", BASE, KEY)
    check(
        f"A2: a failed round trip is the cause ({after_failure}) until the base reads not ready, which clears it ({stale.last_code})",
        after_failure == "tool_call_request_failed" and stale.last_code is None,
    )
    replaced_check = _Check(["tool_call_in_text", "not_a_readiness_code"])
    replaced = tcv.ToolCallReadinessProbe(_Inner([ready, ready]), 512, replaced_check)  # type: ignore[arg-type]
    replaced.probe("e", BASE, KEY)
    replaced.probe("e", BASE, KEY)
    check(
        f"A2: a later out-of-set code never leaves the earlier one standing ({replaced.last_code})",
        replaced.last_code is None,
    )
    look_alike = tcv.ToolCallReadinessProbe(_Inner([ready]), 512, _Check([" Tool_Call_In_Text "]))  # type: ignore[arg-type]
    look_alike.probe("e", BASE, KEY)
    check(
        f"A2: a look-alike of a closed-set code (case, spaces) is never kept ({look_alike.last_code!r})",
        look_alike.last_code is None,
    )
    for label, probe_obj, want in (
        ("a base probe (no round trip)", _Inner([waiting]), "startup_timeout"),
        (
            "the tool probe with no failed round trip",
            tcv.ToolCallReadinessProbe(_Inner([waiting]), 512),
            "startup_timeout",
        ),
        ("the tool probe after a failed round trip", kept, "tool_call_in_text"),
        (
            "a probe whose last_code is not text",
            type("P", (), {"last_code": 7})(),
            "startup_timeout",
        ),
        (
            "a probe whose last_code is outside the closed set",
            type("P", (), {"last_code": "adapter_route_missing"})(),
            "startup_timeout",
        ),
        ("a probe whose last_code is empty", type("P", (), {"last_code": ""})(), "startup_timeout"),
        (
            "a probe whose last_code is not text and not hashable",
            type("P", (), {"last_code": ["tool_call_in_text"]})(),
            "startup_timeout",
        ),
        (
            "a probe whose last_code is a look-alike (case, spaces)",
            type("P", (), {"last_code": " Tool_Call_In_Text "})(),
            "startup_timeout",
        ),
    ):
        got = vc.startup_failure_code(probe_obj)  # type: ignore[arg-type]
        check(f"A2: startup_failure_code, {label} -> {want} ({got})", got == want)

    class _PosingCode(str):
        """Text that claims to equal every closed-set code while carrying other text."""

        def __eq__(self, _other: object) -> bool:
            return True

        def __hash__(self) -> int:
            return hash("tool_call_in_text")

    for label, posing in (
        ("a str subclass equal to a member", type("S", (str,), {})("tool_call_in_text")),
        ("a str subclass posing as every member", _PosingCode("rm -rf; <script>")),
    ):
        got = vc.startup_failure_code(type("P", (), {"last_code": posing})())  # type: ignore[arg-type]
        check(
            f"A2: startup_failure_code, {label} -> startup_timeout ({got!r})",
            got == "startup_timeout" and type(got) is str,
        )
    echoed = "".join(["tool_call", "_in_text"])
    got = vc.startup_failure_code(type("P", (), {"last_code": echoed})())  # type: ignore[arg-type]
    check(
        "A2: startup_failure_code returns the closed set's own member, never the probe's object",
        got == echoed and got is not echoed and any(got is m for m in tcv.READINESS_CODES),
    )
    # the BYOC controller reads a pod's ending only from its closed set (anything else is
    # engine_exited): every round-trip code is in it, so a BYOC record keeps the cause too
    from types import SimpleNamespace

    from workers.deploy import byoc_serving, serving_pod

    check(
        f"A2: every round-trip code is a pod outcome the BYOC controller accepts ({sorted(tcv.READINESS_CODES - serving_pod.POD_OUTCOME_CODES)})",
        tcv.READINESS_CODES <= serving_pod.POD_OUTCOME_CODES,
    )
    for ending in ("tool_call_in_text", "tool_result_not_consumed"):
        reader = SimpleNamespace(
            _provider=SimpleNamespace(
                termination_message=lambda _lease, e=ending: json.dumps({"outcome": e}),
                get_logs_now=lambda _lease: SimpleNamespace(text=""),
            )
        )
        got = byoc_serving.ByocServingController._pod_code(reader, "lease-1")  # type: ignore[arg-type]
        check(f"A2: the BYOC controller reads the pod's {ending} as itself ({got})", got == ending)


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


def tool_requests(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        r
        for r in record.get("requests", [])
        if r.get("method") == "POST" and "tools" in r.get("body", {})
    ]


def round_trip(label: str, probes: list[dict[str, Any]], key: str) -> None:
    choices = [r["body"].get("tool_choice") for r in probes]
    check(
        f"{label}: ready came after exactly one authenticated round trip through the front: auto call, forced call, tool result ({choices})",
        len(probes) == 3
        and choices[0] == "auto"
        and isinstance(choices[1], dict)
        and choices[2] is None
        and probes[2]["body"]["messages"][-1]["role"] == "tool"
        and all(r["auth"] for r in probes)
        and all(r["body"]["model"] == BASE for r in probes)
        and all(r["body"]["max_tokens"] == tcv.MAX_TOKENS for r in probes),
    )
    del key


def client_tool_call(port: int, key: str) -> tuple[int, Any]:
    status, answer = l2.call(
        port,
        "/v1/chat/completions",
        key,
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
    calls = ((answer or {}).get("choices") or [{}])[0].get("message", {}).get("tool_calls") or [{}]
    return status, calls[0]


FAILING_ENGINES = (
    ("tool_text", "the call comes back as text (wrong parser)"),
    # the decided fault: a recorded parser the engine cannot parse tool calls with never reads
    # ready (a forced call hides it: the engine builds that one itself; the auto call cannot)
    (
        "tool_text_auto",
        "a recorded parser the engine cannot parse tool calls with: only the auto call comes back as text",
    ),
    ("tool_truncated", "the call is cut short"),
    ("tool_wrong_name", "the call names another function"),
    ("tool_bad_args", "the arguments break the advertised schema"),
    ("tool_no_consume", "the tool result is answered with another call"),
)
# FTF-1006-P2b-A2 (Law 15: these deployments closed as `startup_timeout` before): a deployment that
# never gets ready closes with the failed round trip's own code, from the probe's closed set
FAILING_CODES = {
    "tool_text": "tool_call_in_text",
    "tool_text_auto": "tool_call_in_text",
    "tool_truncated": "tool_call_truncated",
    "tool_wrong_name": "tool_name_invalid",
    "tool_bad_args": "tool_arguments_invalid",
    "tool_no_consume": "tool_result_not_consumed",
}


def recorded_parser(factory: Any, deployment_id: str) -> str | None:
    """FTF-1006-P2b-A1: the deployment record's own compiled parser, read from the store."""
    with factory() as session:
        row = session.get(deployment_store.ServingDeployment, uuid.UUID(str(deployment_id)))
        return None if row is None else row.tool_call_parser


def controller_suite(fx: Any, gate: Any, factory: Any) -> None:
    hermes = model(fx, "s-hermes", HERMES, "hermes")
    serving = case(hermes, gate, factory)
    thread = threading.Thread(
        target=lambda: setattr(serving, "result", serving.start("tools-prod")), daemon=True
    )
    thread.start()
    check("serve: a tool-capable version reads ready", serving.wait_event("ready"))
    first = serving.events[0]["deployment"] if serving.events else {}
    deployment_id = str(first.get("id"))
    seen = serving.record(deployment_id)
    argv = list(seen.get("argv", []))
    check(
        f"serve: the engine is launched with the version's recorded parser ({argv[-3:]})",
        argv[-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"],
    )
    built = serving.validated[0] if serving.validated else None
    check(
        "serve: the recorded configuration digest is the compiled one, parser included",
        built is not None
        and built.tool_call_parser == "hermes"
        and first.get("serving_config_sha256") == built.serving_config_sha256,
    )
    check(
        "serve: the record keeps the parser the configuration was COMPILED with (FTF-1006-P2b-A1)",
        recorded_parser(factory, deployment_id) == "hermes",
    )
    round_trip("serve", tool_requests(seen), KEY)
    status, call = client_tool_call(serving.port, KEY)
    check(
        f"serve: a client's tool request through the serving address gets a structured call ({status})",
        status == 200
        and call.get("function", {}).get("name") == tcv.TOOL_NAME
        and json.loads(call["function"]["arguments"])
        == {"order_id": "A-17", "include_history": True},
    )
    check(
        "serve: the record is ready",
        serving.store.get(p2.PROJECT, uuid.UUID(deployment_id)).state == "ready",
    )
    serving.controller.request_stop()
    thread.join(30)
    check(
        f"serve: stop -> TERMINATED ({getattr(serving.result, 'status', None)})",
        not thread.is_alive() and getattr(serving.result, "status", None) == "TERMINATED",
    )
    check(
        "serve: the round trip was not repeated on later probe rounds",
        len(tool_requests(serving.record(deployment_id)))
        == 4,  # the probe's three, the client's one
    )

    # only visible at the engine: never ready
    for mode, why in FAILING_ENGINES:
        failing = case(hermes, gate, factory, mode=mode, startup=1.0)
        telemetry: list[Any] = []
        failing.controller._events = telemetry.append
        result = l2.bounded(failing, f"t-{mode.replace('_', '-')}", dict(p2.SERVING))
        want = FAILING_CODES[mode]
        logged = [
            dict(e.fields)
            for e in telemetry
            if e.kind == "log"
            and e.fields.get("message_code") == want
            and e.fields.get("level") == "warning"
        ]
        check(
            f"{mode} ({why}): never ready, FAILED {want}, the round trip's own code ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            getattr(result, "status", None) == "FAILED"
            and getattr(result, "code", None) == want
            and not any(e.get("event") == "ready" for e in failing.events),
        )
        check(
            f"{mode}: the record keeps it and the structured log says it, at warning ({logged})",
            getattr(getattr(result, "deployment", None), "failure_code", None) == want
            and len(logged) == 1
            and logged[0].get("job_id") == str(getattr(result.deployment, "id", "")),
        )

    # FTF-1006-P2b-A2: a tool deployment whose own (base) probe never reads ready: no round trip
    # ever failed, so it closes `startup_timeout`, never a base or adapter code
    failing = case(hermes, gate, factory, mode="never_ready", startup=1.0)
    result = l2.bounded(failing, "t-never-ready", dict(p2.SERVING))
    check(
        f"never_ready (the base probe never ready): FAILED startup_timeout, no probe code leaks in ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
        getattr(result, "status", None) == "FAILED"
        and getattr(result, "code", None) == "startup_timeout",
    )

    # visible in the verified files: refused before anything is leased, recorded or launched
    for label, template, recorded in (
        ("a recorded parser the template does not derive", PLAIN, "hermes"),
        ("another parser's template", MISTRAL, "hermes"),
    ):
        wrong = case(model(fx, "s-wrong", template, recorded), gate, factory)
        result = l2.bounded(wrong, "t-wrong", dict(p2.SERVING))
        check(
            f"{label}: REFUSED tool_parser_mismatch ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            (getattr(result, "status", None), getattr(result, "code", None))
            == ("REFUSED", "tool_parser_mismatch"),
        )
        check(f"{label}: nothing leased, recorded or launched", l2.nothing_started(wrong))
    for key, value in (("tool_call_parser", "hermes"), ("enable_auto_tool_choice", True)):
        supplied = case(hermes, gate, factory)
        result = l2.bounded(supplied, "t-supplied", {**p2.SERVING, key: value})
        check(
            f"a caller's `{key}`: REFUSED, nothing started ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            (getattr(result, "status", None), getattr(result, "code", None))
            == ("REFUSED", "serving_flag_not_allowed")
            and l2.nothing_started(supplied),
        )

    # no recorded parser (a template without tools, or a version imported before the record
    # existed): served as before, no tool option, no tool request
    for label, variant in (
        ("plain", fx),
        ("unrecorded tool template", model(fx, "s-unrecorded", HERMES)),
    ):
        quiet = case(variant, gate, factory)
        thread = threading.Thread(
            target=lambda q=quiet: setattr(q, "result", q.start("plain-prod")), daemon=True
        )
        thread.start()
        check(f"{label}: a version with no recorded parser reads ready", quiet.wait_event("ready"))
        quiet_id = str((quiet.events[0]["deployment"] if quiet.events else {}).get("id"))
        quiet_seen = quiet.record(quiet_id)
        check(
            f"{label}: no tool option reaches the engine and no tool request is sent",
            not any("tool" in a for a in quiet_seen.get("argv", []))
            and tool_requests(quiet_seen) == [],
        )
        status, _ = client_tool_call(quiet.port, KEY)
        check(f"{label}: a client's tool request is not served ({status})", status != 200)
        quiet.controller.request_stop()
        thread.join(30)

    # the probe chosen for a compiled deployment
    chooser = case(hermes, gate, factory)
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
    without = case(fx, gate, factory)
    no_tools = without.controller._compile(
        without.store.approve(p2.PROJECT, p2.VERSION), "k", dict(p2.SERVING), {}
    )
    check(
        "a deployment without a parser keeps its own probe",
        without.controller._probe_for(BASE, no_tools) is without.controller._probe,
    )
    gate.version.tool_call_parser = None


# -- the pod placement: the real pod entry ----------------------------------------------------------

POD_KEY = "sk-pod-key"


def tool_pod(variant: Any, recorded: str | None) -> Any:
    pod = p4.Pod(variant)
    pod.artifact = dataclasses.replace(pod.artifact, tool_call_parser=recorded)
    return pod


def run_entry(pod: Any, plan: Any, mode: str = "serve", startup: float = 30.0) -> Any:
    tmp = Path(pod.fx.base) / f"tmp-{uuid.uuid4().hex[:6]}"
    tmp.mkdir()
    process = subprocess.Popen(
        [
            sys.executable,
            str(p4.ENTRY),
            *sp.plan_arguments(plan),
            "--mode",
            mode,
            "--startup-timeout",
            str(startup),
            "--termination-log",
            str(tmp / "termination-log"),
        ],
        env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp), "SOVRA_SERVING_API_KEY": POD_KEY},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    process.tmp = tmp  # type: ignore[attr-defined]
    return process


def ended(process: Any, timeout: float = 60.0) -> tuple[int, dict[str, Any], dict[str, Any]]:
    try:
        out, _err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=60)
        return -1, {"status": "STILL_RUNNING"}, {}
    docs = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    message = process.tmp / "termination-log"
    return (
        process.returncode,
        docs[-1] if docs else {},
        json.loads(message.read_text()) if message.exists() else {},
    )


def pod_suite(fx: Any) -> None:
    hermes = model(fx, "p-hermes", HERMES, "hermes")
    pod = tool_pod(hermes, "hermes")
    process = run_entry(pod, pod.plan())
    try:
        check("pod: a tool-capable version reads ready", p4.wait_ready(pod.front_port))
        record = json.loads((process.tmp / "serving" / "stand-in-record.json").read_text())
        check(
            f"pod: the engine is launched with the recorded parser ({record['argv'][-3:]})",
            record["argv"][-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"],
        )
        round_trip("pod", tool_requests(record), POD_KEY)
        status, call = client_tool_call(pod.front_port, POD_KEY)
        check(
            f"pod: a client's tool request through the front gets a structured call ({status})",
            status == 200 and call.get("function", {}).get("name") == tcv.TOOL_NAME,
        )
    finally:
        process.send_signal(signal.SIGTERM)
    code, last, message = ended(process)
    check(
        f"pod: stop -> TERMINATED, exit 0 ({code} {last})",
        code == sp.EXIT_STOPPED and last.get("status") == "TERMINATED" and message == last,
    )
    for mode, why in FAILING_ENGINES:
        pod = tool_pod(hermes, "hermes")
        code, last, message = ended(run_entry(pod, pod.plan(), mode=mode, startup=1.5))
        want = FAILING_CODES[mode]
        check(
            f"pod {mode} ({why}): never ready, FAILED {want}, the round trip's own code ({code} {last})",
            code == sp.EXIT_FAILED
            and (last.get("status"), last.get("code")) == ("FAILED", want)
            and message == last,
        )
    # the controller planned a record the files on the claim do not confirm: the POD refuses,
    # before the engine is launched
    for label, template in (
        ("a template without tools", PLAIN),
        ("another parser's template", MISTRAL),
    ):
        wrong = tool_pod(model(fx, "p-wrong", template, "hermes"), "hermes")
        process = run_entry(wrong, wrong.plan())
        code, last, message = ended(process)
        check(
            f"pod, {label} under a recorded parser: REFUSED tool_parser_mismatch, exit 3, no engine launched ({code} {last})",
            code == sp.EXIT_REFUSED
            and (last.get("status"), last.get("code")) == ("REFUSED", "tool_parser_mismatch")
            and message == last
            and not (process.tmp / "serving" / "stand-in-record.json").exists(),
        )
    # no record: the pod serves without tool calls even when the files carry a tool template
    quiet = tool_pod(model(fx, "p-unrecorded", HERMES), None)
    process = run_entry(quiet, quiet.plan())
    try:
        check("pod: a version with no recorded parser reads ready", p4.wait_ready(quiet.front_port))
        record = json.loads((process.tmp / "serving" / "stand-in-record.json").read_text())
        check(
            "pod: no tool option reaches the engine and no tool request is sent",
            not any("tool" in a for a in record["argv"]) and tool_requests(record) == [],
        )
    finally:
        process.send_signal(signal.SIGTERM)
    ended(process)


# -- the BYOC controller plans the recorded parser ------------------------------------------------


def byoc_suite(fx: Any, gate: Any, factory: Any) -> None:
    def job_plan(world: Any) -> tuple[Any, dict[str, Any]]:
        spec = world.k.job()["spec"]["template"]["spec"]
        command = spec["containers"][0]["command"]
        parts = [command[i + 1] for i, a in enumerate(command) if a == "--plan-part"]
        return sp.parse_plan("".join(parts)), spec

    gate.artifact.source_uri = "models/support-agent-v7"
    gate.version.tool_call_parser = None
    plain_world = pb.World(factory)
    plain_world.ready_on_first_poll()
    plain = plain_world.start(key="plain", serving=dict(p2.SERVING))
    plain_plan, plain_spec = job_plan(plain_world)
    gate.version.tool_call_parser = "hermes"
    world = pb.World(factory)
    world.ready_on_first_poll()
    result = world.start(key="tools", serving=dict(p2.SERVING))
    check(
        f"byoc: STARTED for a version with a recorded parser ({result})", result.status == "STARTED"
    )
    plan, spec = job_plan(world)
    check(
        "byoc: the record keeps the parser the plan was compiled with, and none without one "
        "(FTF-1006-P2b-A1)",
        result.deployment is not None
        and plain.deployment is not None
        and recorded_parser(factory, result.deployment.id) == "hermes"
        and recorded_parser(factory, plain.deployment.id) is None,
    )
    check(
        "byoc: the Job's plan carries the version's recorded parser (and none when there is no record)",
        plan.artifact.tool_call_parser == "hermes" and plain_plan.artifact.tool_call_parser is None,
    )
    mount = Path(pb.SETTINGS.serving.weights_mount)
    expected = sc.plan_serving_inputs(
        dict(plan.request),
        declaration=sp.pod_declaration(
            plan.declaration.api_key_secret_ref, plan.engine_port, mount
        ),
        artifact=plan.artifact,
    )
    check(
        "byoc: the recorded configuration digest is the plan's identity, parser included",
        result.deployment is not None
        and result.deployment.serving_config_sha256 == plan.serving_config_sha256
        and plan.serving_config_sha256 == expected.serving_config_sha256
        and expected.argv[-3:] == ("--enable-auto-tool-choice", "--tool-call-parser", "hermes")
        and plain.deployment is not None
        and plain.deployment.serving_config_sha256 != plan.serving_config_sha256,
    )

    def without_command(pod_spec: dict[str, Any]) -> dict[str, Any]:
        copied = json.loads(json.dumps(pod_spec))
        for container in copied["containers"]:
            container.pop("command", None)
        return copied

    check(
        "byoc: apart from its command the pod is the same pod as without a parser (nothing new to admit)",
        without_command(spec) == without_command(plain_spec),
    )
    for key, value in (("tool_call_parser", "hermes"), ("enable_auto_tool_choice", True)):
        refused_world = pb.World(factory)
        outcome = refused_world.start(key="supplied", serving={**p2.SERVING, key: value})
        check(
            f"byoc: a caller's `{key}`: REFUSED, nothing dry-run, leased or applied ({outcome.status} {outcome.code})",
            (outcome.status, outcome.code) == ("REFUSED", "serving_flag_not_allowed")
            and not refused_world.k.jobs
            and not refused_world.k.objects
            and refused_world.k.dry_runs == []
            and not refused_world.active_leases(),
        )
    # FTF-1006-P2b-A3: a tool-capable cap below the probe's tokens is refused by the controller's
    # own plan, before anything is dry-run, leased, recorded or applied
    small = pb.World(factory)
    outcome = small.start(
        key="small-cap", serving={**p2.SERVING, "max_output_tokens": tcv.MAX_TOKENS - 1}
    )
    check(
        f"byoc: a tool-capable cap below the probe's tokens: REFUSED, nothing leased, recorded or "
        f"applied ({outcome.status} {outcome.code})",
        (outcome.status, outcome.code) == ("REFUSED", "tool_call_output_cap_too_small")
        and not small.k.jobs
        and not small.k.objects
        and small.k.dry_runs == []
        and not small.active_leases()
        and outcome.deployment is None,
    )
    gate.version.tool_call_parser = "pythonic"
    unpinned = pb.World(factory)
    outcome = unpinned.start(key="unpinned", serving=dict(p2.SERVING))
    check(
        f"byoc: a recorded value that is not a pinned parser is refused before anything is applied ({outcome.status} {outcome.code})",
        (outcome.status, outcome.code) == ("REFUSED", "serving_value_invalid")
        and not unpinned.k.jobs
        and not unpinned.active_leases(),
    )
    gate.version.tool_call_parser = None


# -- status says whether tool calls are served -----------------------------------------------------


def status_suite(gate: Any, factory: Any) -> None:
    from workers.deploy import __main__ as entry

    binding = p2.MemoryStore(factory).inner  # the real SqlServingStore over the real store module
    check(
        "status: the binding under test is the real one",
        isinstance(binding, store_binding.SqlServingStore),
    )
    # FTF-1006-P2b-A1 (Law 15: read from the version's record before): a deployment's tool_calls
    # come from the parser it was COMPILED with (its own `tool_call_parser`, migration 0077)
    from app.db.tenant_context import TenantContext

    made_ports: list[int] = []

    def deployment(parser: str | None) -> uuid.UUID:
        made_ports.append(len(made_ports))
        made = deployment_store.ServingDeployment(
            id=uuid.uuid4(),
            organization_id=p2.ORG,
            project_id=p2.PROJECT,
            model_version_id=p2.VERSION,
            deployment_key=f"a1-{uuid.uuid4().hex[:8]}",
            serving_provider="local_nvidia",
            serving_config_sha256="0" * 64,
            weights_digest="sha256:" + "0" * 64,
            vllm_version="0.34.0",
            endpoint=f"10.0.0.1:{len(made_ports) + 2000}",
            health_endpoint=f"10.0.0.1:{len(made_ports) + 3000}",
            provider_ref=f"lease-{uuid.uuid4().hex[:8]}",
            state="ready",
            created_by="a1",
            tool_call_parser=parser,
        )
        with factory() as session:
            session.add(made)
            session.commit()
        return made.id

    compiled_with = {parser: deployment(parser) for parser in (None, "hermes", "mistral")}
    for record in (None, "hermes", "llama3_json"):
        # the version's record rewritten (a re-validation) with every compiled parser unchanged
        gate.version.tool_call_parser = record
        answers = {p: binding.tool_calls(p2.PROJECT, d) for p, d in compiled_with.items()}
        check(
            f"status: tool_calls follow the deployment's compiled parser whatever the version's "
            f"record says ({record!r}: {answers})",
            answers == {None: "not_served", "hermes": "served", "mistral": "served"},
        )
    # the store function itself, in a session of the tenant
    direct: dict[str | None, str] = {}
    with factory() as session:
        gate.version.tool_call_parser = "hermes"
        for parser in (None, "mistral"):
            direct[parser] = deployment_store.tool_calls_of(
                session, TenantContext(p2.ORG), p2.PROJECT, compiled_with[parser]
            )
    check(
        f"status: tool_calls_of answers from the deployment's own parser ({direct})",
        direct
        == {
            None: deployment_store.TOOL_CALLS_NOT_SERVED,
            "mistral": deployment_store.TOOL_CALLS_SERVED,
        }
        and (
            deployment_store.TOOL_CALLS_SERVED,
            deployment_store.TOOL_CALLS_NOT_SERVED,
            deployment_store.TOOL_CALLS_UNKNOWN,
        )
        == ("served", "not_served", "unknown"),
    )
    check(
        "status: a deployment written before 0077 (no parser) whose version records one says "
        "not_served (never backfilled from the record)",
        binding.tool_calls(p2.PROJECT, compiled_with[None]) == "not_served",
    )
    check(
        "status: a deployment of another project, or one that does not exist, reads unknown",
        binding.tool_calls(uuid.uuid4(), compiled_with["hermes"]) == "unknown"
        and binding.tool_calls(p2.PROJECT, uuid.uuid4()) == "unknown"
        and binding.tool_calls(p2.PROJECT, p2.VERSION) == "unknown",
    )
    refusals: dict[str, str | None] = {}
    for unpinned in ("pythonic", "HERMES", " hermes", "hermes "):
        with factory() as session:
            refused = None
            try:
                deployment_store.create_deployment(
                    session,
                    TenantContext(p2.ORG),
                    deployment_store.ServingDeploymentActor("user", "a1", "r"),
                    project_id=p2.PROJECT,
                    model_version_id=p2.VERSION,
                    deployment_key="a1-unpinned",
                    serving_provider="local_nvidia",
                    serving_config_sha256="0" * 64,
                    weights_digest="sha256:" + "0" * 64,
                    vllm_version="0.34.0",
                    endpoint="127.0.0.1:1",
                    health_endpoint="127.0.0.1:2",
                    provider_ref="lease-unpinned",
                    tool_call_parser=unpinned,
                )
            except deployment_store.ServingDeploymentError as exc:
                refused = exc.code
            refusals[unpinned] = refused
    check(
        f"store: a compiled parser that is not exactly a pinned name is refused at create ({refusals})",
        set(refusals.values()) == {"invalid_request"},
    )
    gate.version.tool_call_parser = "hermes"
    row = vc.DeploymentRow(
        id=str(uuid.uuid4()),
        project_id=str(p2.PROJECT),
        model_version_id=str(p2.VERSION),
        deployment_key="k",
        serving_provider="local_nvidia",
        serving_config_sha256="0" * 64,
        weights_digest="sha256:" + "0" * 64,
        vllm_version="0.34.0",
        endpoint="127.0.0.1:1",
        health_endpoint="127.0.0.1:2",
        provider_ref="lease",
        state="ready",
        failure_code=None,
    )
    status = vc.ServingStatus(row, "ready", "controller_ready")
    asked: list[tuple[Any, Any]] = []

    class Recording:
        def tool_calls(self, project_id: Any, deployment_id: Any) -> str:
            asked.append((project_id, deployment_id))
            return binding.tool_calls(project_id, deployment_id)

    row = dataclasses.replace(row, id=str(compiled_with["hermes"]))
    status = vc.ServingStatus(row, "ready", "controller_ready")
    gate.version.tool_call_parser = None
    body = entry._answer(status, Recording(), p2.PROJECT)
    check(
        f"status: the command's answer is the status document plus tool_calls, read for this deployment itself ({body.get('tool_calls')} {asked})",
        body == {**status.to_dict(), "tool_calls": "served"}
        and "tool_calls" not in status.to_dict()
        and asked == [(p2.PROJECT, compiled_with["hermes"])],
    )
    plain = vc.ServingStatus(
        dataclasses.replace(row, id=str(compiled_with[None])), "ready", "controller_ready"
    )
    gate.version.tool_call_parser = "hermes"
    check(
        "status: a deployment compiled without a parser says not_served, whatever its version records",
        entry._answer(plain, binding, p2.PROJECT)["tool_calls"] == "not_served",
    )
    check(
        "status: a store that cannot say reads unknown",
        entry._answer(status, object(), p2.PROJECT)["tool_calls"] == "unknown",
    )
    outcome = vc.ServingOutcome("TERMINATED", None, row)
    check(
        "status: start and stop answers are unchanged (no tool_calls key)",
        entry._answer(outcome, binding, p2.PROJECT) == outcome.to_dict(),
    )


# -- FTF-1006-P2b-A1: migration 0077, pinned as the exact SQL alembic renders offline ---------


def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check(f"0077: alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


def _statements(sql: str, marker: str) -> list[str]:
    body = sql[sql.find(marker) + len(marker) :] if marker in sql else ""
    return [
        line.strip()
        for line in body.splitlines()
        if line.strip() and not line.startswith("--") and "alembic_version" not in line
    ]


_LIFECYCLE_HEAD = (
    "CREATE OR REPLACE FUNCTION serving_deployments_lifecycle() RETURNS trigger AS $$ BEGIN "
    "IF NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id "
    "OR NEW.project_id <> OLD.project_id OR NEW.model_version_id <> OLD.model_version_id "
    "OR NEW.deployment_key <> OLD.deployment_key OR NEW.serving_provider <> OLD.serving_provider "
    "OR NEW.serving_config_sha256 <> OLD.serving_config_sha256 "
    "OR NEW.weights_digest <> OLD.weights_digest OR NEW.vllm_version <> OLD.vllm_version "
    "OR NEW.endpoint <> OLD.endpoint OR NEW.health_endpoint <> OLD.health_endpoint "
    "OR NEW.provider_ref <> OLD.provider_ref OR NEW.created_by <> OLD.created_by "
    "OR NEW.created_at <> OLD.created_at "
    "OR NEW.engine_key_ref IS DISTINCT FROM OLD.engine_key_ref "
)
_LIFECYCLE_TAIL = (
    "OR NOT ((OLD.state = NEW.state AND OLD.state IN ('ready', 'unknown', 'starting')) "
    "OR (OLD.state = 'starting' AND NEW.state IN ('ready', 'failed', 'unknown', 'terminated')) "
    "OR (OLD.state = 'ready' AND NEW.state IN ('failed', 'unknown', 'terminated')) "
    "OR (OLD.state = 'unknown' AND NEW.state IN ('ready', 'failed', 'terminated')) "
    "OR (OLD.state = 'failed' AND NEW.state = 'terminated')) "
    "OR (OLD.failure_code IS NOT NULL AND NEW.failure_code IS DISTINCT FROM OLD.failure_code) "
    "THEN RAISE EXCEPTION 'serving_deployment_transition_refused' USING ERRCODE = '23514'; "
    "END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;"
)


def migration_suite() -> None:
    head = "0072_checkpoint_publications"
    mine = "0077_deployment_tool_call_parser"
    up = _statements(
        alembic_sql("upgrade", f"{head}:{mine}"), f"-- Running upgrade {head} -> {mine}"
    )
    down = _statements(
        alembic_sql("downgrade", f"{mine}:{head}"), f"-- Running downgrade {mine} -> {head}"
    )
    check(
        f"0077: the upgrade adds the nullable pinned-name column and makes it immutable, nothing "
        f"else (RLS, policy and grants untouched) ({up})",
        up
        == [
            "ALTER TABLE serving_deployments ADD COLUMN tool_call_parser VARCHAR(32);",
            "ALTER TABLE serving_deployments ADD CONSTRAINT "
            "ck_serving_deployments_tool_call_parser CHECK (tool_call_parser IS NULL OR "
            "tool_call_parser IN ('hermes', 'llama3_json', 'mistral'));",
            _LIFECYCLE_HEAD
            + "OR NEW.tool_call_parser IS DISTINCT FROM OLD.tool_call_parser "
            + _LIFECYCLE_TAIL,
            "COMMIT;",
        ],
    )
    check(
        f"0077: the downgrade refuses while a deployment records a parser, restores 0068's "
        f"lifecycle and drops what the upgrade added ({down})",
        down
        == [
            "ALTER TABLE serving_deployments NO FORCE ROW LEVEL SECURITY;",
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM serving_deployments WHERE tool_call_parser "
            "IS NOT NULL) THEN RAISE EXCEPTION 'serving_deployments_tool_call_parser_present'; "
            "END IF; END $$;",
            "ALTER TABLE serving_deployments FORCE ROW LEVEL SECURITY;",
            _LIFECYCLE_HEAD + _LIFECYCLE_TAIL,
            "ALTER TABLE serving_deployments DROP CONSTRAINT "
            "ck_serving_deployments_tool_call_parser;",
            "ALTER TABLE serving_deployments DROP COLUMN tool_call_parser;",
            "COMMIT;",
        ],
    )
    from app.model_versions.tool_call_parser import TOOL_CALL_PARSERS

    check(
        "0077: the migration's frozen parser names are today's pinned names",
        set(TOOL_CALL_PARSERS) == {"hermes", "llama3_json", "mistral"},
    )


def main() -> None:
    fx = p2.p1.Fixture()
    try:
        derive_suite(fx)
        compile_suite(fx)
        registry_suite(fx)
        plan_text_suite(fx)
        probe_suite()
        library_suite()
        pod_suite(fx)
        with p2.sqlite_world() as (factory, _audit, gate):
            controller_suite(fx, gate, factory)
            byoc_suite(fx, gate, factory)
            status_suite(gate, factory)
            migration_suite()
    finally:
        fx.close()
    failures = FAILURES + p2.FAILURES + l2.FAILURES + p4.FAILURES + pb.FAILURES
    if failures:
        print("\n".join(dict.fromkeys(failures)))
        # a failed run can leave a controller or an engine of this proof alive: end them and
        # exit 1 now, never block on them
        mutant_exit.end_mutant_run(f"{len(failures)} {CID} check(s) failed")
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
