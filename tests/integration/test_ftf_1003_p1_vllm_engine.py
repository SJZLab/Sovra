#!/usr/bin/env python3
"""FTF-1003-P1 -- the compiled serving configuration against the INSTALLED pinned vLLM release.

Needs the engine environment: `uv sync --project workers/deploy/vllm_engine --frozen` (vllm==0.34.0
and its lock, Linux x86_64, CPython 3.12). Without it this test is RED (`vllm_engine_not_installed`,
state blocked), never skipped.

Real path, no stand-ins: real artifacts under a real approved root, digests from FTF-0304's
`resolve_local_artifact`, `compile_serving_inputs`, then `validate_with_pinned_vllm`, which runs
vLLM 0.34.0's own `make_arg_parser` (the `vllm serve` parser), `validate_parsed_serve_args` and
`AsyncEngineArgs.from_cli_args` in the engine interpreter with the compiled clean environment.

Proven here: the pinned release accepts every compiled form (base model, startup adapters,
optional limits) and maps every emitted value unchanged; the must-stay-off switches (usage stats,
tracking, runtime LoRA updating, dev endpoints) read as required by vLLM itself; and the check
fails closed on real engine behaviour -- an argv the pinned parser refuses is
`vllm_config_rejected`, an argv that silently turns on remote code or changes a value is
`vllm_config_drifted`, an
environment that re-enables runtime LoRA updating or usage stats is `vllm_config_drifted`.

Owed on real hardware (CLAUDE.md "GPU evidence until release", docs/certifications/gpu-owed.md):
starting the engine on these inputs and serving a request. The pinned wheel is a CUDA build and
cannot run inference on a CPU host; the probe selects vLLM's CPU platform only so the parser can
compute device-dependent defaults, and starts no engine.

Run: uv sync --project workers/deploy/vllm_engine --frozen && uv run --no-sync python3 \
tests/integration/test_ftf_1003_p1_vllm_engine.py
"""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf1003p1", ROOT / "tests/tasks/test_ftf_1003_p1.py"
)
assert _spec is not None and _spec.loader is not None
task: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf1003p1"] = task
_spec.loader.exec_module(task)

CID = "FTF-1003-P1-ENGINE"
FAILURES: list[str] = task.FAILURES


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def main() -> None:
    check("engine environment installed", sc.ENGINE_PYTHON.is_file())
    fx = task.Fixture()
    try:
        cases = {
            "base": fx.request(),
            "adapters": fx.request(adapters=["tone", "billing"], max_lora_rank=16),
            "limits": fx.request(
                enforce_eager=True,
                max_num_batched_tokens=8192,
                max_num_queued_tokens=65536,
                dtype="float16",
            ),
        }
        compiled = {}
        for label, request in cases.items():
            compiled[label] = fx.compile(request)
            try:
                result = sc.validate_with_pinned_vllm(compiled[label])
            except sc.VllmServingConfigError as exc:
                check(f"{label}: pinned parser accepted ({exc.code}/{exc.reason})", False)
                continue
            check(f"{label}: release", result.vllm_version == "0.34.0")
            check(f"{label}: patched setuptools", result.setuptools_version == "84.2.1")
            check(
                f"{label}: switches read by vLLM",
                dict(result.switches)
                == {
                    "VLLM_NO_USAGE_STATS": True,
                    "VLLM_DO_NOT_TRACK": True,
                    "VLLM_ALLOW_RUNTIME_LORA_UPDATING": False,
                    "VLLM_SERVER_DEV_MODE": False,
                    "general_plugins_loaded": 0,
                },
            )
            check(f"{label}: remote code off", result.engine["trust_remote_code"] is False)
            check(f"{label}: safetensors only", result.engine["load_format"] == "safetensors")
            check(f"{label}: no inline key", result.namespace["api_key"] is None)
            print(f"{CID} {label}: accepted by vLLM {result.vllm_version}; "
                  f"serving_config_sha256={compiled[label].serving_config_sha256}")  # fmt: skip
        adapters = compiled["adapters"]

        def variant(argv: tuple[str, ...], **over: Any) -> sc.CompiledServingInputs:
            return dataclasses.replace(adapters, argv=argv, **over)

        # fail closed on the real engine's behaviour (each argv bypasses the Factory guard on
        # purpose, to show the parser step catches what the guard would have refused)
        argv = adapters.argv
        i = argv.index("--lora-modules")
        split = argv[: i + 2] + ("--lora-modules",) + argv[i + 2 :]
        for label, bad, code in (
            ("unknown option", (*argv, "--no-such-option"), "vllm_config_rejected"),
            ("bad dtype", tuple("float64" if a == "bfloat16" else a for a in argv),
             "vllm_config_rejected"),
            ("remote code on", (*argv, "--trust-remote-code"), "vllm_config_drifted"),
            ("prefix caching on", (*argv, "--enable-prefix-caching"), "vllm_config_drifted"),
            ("rank changed", tuple("32" if a == "16" else a for a in argv), "vllm_config_drifted"),
            ("inline key", (*argv, "--api-key", "k"), "vllm_config_drifted"),
            ("split adapter list (vLLM keeps the last)", split, "vllm_config_drifted"),
            ("tracing sink", (*argv, "--otlp-traces-endpoint", "http://collector:4317"),
             "vllm_config_drifted"),
        ):  # fmt: skip
            try:
                sc.validate_with_pinned_vllm(variant(bad))
                check(f"{label}: refused {code}", False)
            except sc.VllmServingConfigError as exc:
                check(f"{label}: refused {code} (got {exc.code}/{exc.reason})", exc.code == code)
        for label, env in (
            ("runtime lora updating", {"VLLM_ALLOW_RUNTIME_LORA_UPDATING": "1"}),
            ("usage stats", {"VLLM_NO_USAGE_STATS": "0", "VLLM_DO_NOT_TRACK": "0"}),
            ("dev endpoints", {"VLLM_SERVER_DEV_MODE": "1"}),
            ("plugins (runtime LoRA resolvers) loaded", {"VLLM_PLUGINS": "lora_hf_hub_resolver"}),
        ):  # fmt: skip
            tampered = variant(argv, environment=MappingProxyType({**adapters.environment, **env}))
            try:
                sc.validate_with_pinned_vllm(tampered)
                check(f"env {label}: refused", False)
            except sc.VllmServingConfigError as exc:
                check(
                    f"env {label}: vllm_config_drifted (got {exc.code}/{exc.reason})",
                    exc.code == "vllm_config_drifted"
                    and exc.reason == "engine_switch_not_in_required_state",
                )
    finally:
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
