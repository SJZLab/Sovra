#!/usr/bin/env python3
# mypy: disable-error-code="misc"
"""FTF-1003-P1 -- vLLM serving configuration compiler, refusal set and engine pin (no network, no
engine needed).

Real path: small real artifacts (real safetensors files, real config/adapter JSON) under a real
approved root, digests computed by FTF-0304's `resolve_local_artifact` (the registry's own
`local_filesystem` digest), compiled by `compile_serving_inputs`. The pinned release's OWN parser
run is tests/integration/test_ftf_1003_p1_vllm_engine.py (needs `uv sync --project
workers/deploy/vllm_engine --frozen`); here the probe step is exercised against a stand-in
interpreter that replays fixed probe output (isolated fault tests), and the probe module itself
against stub `vllm` modules.

Acceptance (P1 part): "Deploy actual pinned private vLLM from approved artifact" -- the exact
pinned release and its compiled, verified inputs.
Negative (P1 part): "Public admin/runtime adapter management and arbitrary remote code/model load
are denied."

Run: uv run python3 tests/tasks/test_ftf_1003_p1.py
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import tomllib
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from scripts.architecture_lock import (  # noqa: E402
    COMPONENT_LOCK_SCHEMA_PATH,
    load_json,
    validate_instance,
)
from workers.deploy.adapters.vllm_adapter import engine_parser_probe as probe  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402

from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-1003-P1"
ORG = "org-7f3a"
PROJECT = "proj-support"
MODEL_VERSION = "mv-support-agent-v7"
SECRET_REF = "openbao://kv/serving/support-agent/api-key"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # the mutation gate's marker (set only for a mutant run, never a baseline): the
            # first failed check already kills the mutant, so stop here instead of timing out
            print(f"FAIL [{CID}] {description}", flush=True)
            sys.exit(1)


def refused(
    label: str, action: Callable[[], object], code: str, reason: str | None = None
) -> sc.VllmServingConfigError | None:
    try:
        action()
    except sc.VllmServingConfigError as exc:
        check(f"{label}: refused {code} (got {exc.code}/{exc.reason})", exc.code == code)
        if reason is not None:
            check(f"{label}: reason {reason} (got {exc.reason})", exc.reason == reason)
        check(f"{label}: code is declared", exc.code in sc.VLLM_SERVING_ERROR_CODES)
        check(f"{label}: message is code: reason", str(exc) == f"{exc.code}: {exc.reason}")
        return exc
    check(f"{label}: expected refusal {code}, got success", False)
    return None


def accepted(action: Callable[[], object]) -> bool:
    try:
        action()
    except sc.VllmServingConfigError:
        return False
    return True


# -- real artifacts ------------------------------------------------------------------------------


def safetensors_bytes(values: tuple[float, ...]) -> bytes:
    header = json.dumps(
        {"w": {"dtype": "F32", "shape": [len(values)], "data_offsets": [0, 4 * len(values)]}}
    ).encode()
    header += b" " * (-len(header) % 8)
    return struct.pack("<Q", len(header)) + header + struct.pack(f"<{len(values)}f", *values)


class Fixture:
    def __init__(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="ftf-1003-p1-"))
        self.root = self.base / "approved"
        self.model_uri = "models/support-agent-v7"
        self.write(
            self.model_uri,
            {
                "config.json": json.dumps(
                    {"architectures": ["LlamaForCausalLM"], "model_type": "llama"}
                ),
                "tokenizer_config.json": json.dumps({"chat_template": "{{ messages }}"}),
                "model.safetensors": safetensors_bytes((0.5, -1.0)),
            },
        )
        for name, rank in (("tone", 8), ("billing", 16)):
            self.write(
                f"adapters/{name}",
                {
                    "adapter_config.json": json.dumps({"r": rank, "peft_type": "LORA"}),
                    "adapter_model.safetensors": safetensors_bytes((float(rank),)),
                },
            )
        self.declaration = sc.ServingDeclaration(
            bind_host="127.0.0.1",
            ports=(8100, 8101),
            api_key_secret_ref=SECRET_REF,
            approved_roots=(self.root,),
        )
        self.artifact = sc.VerifiedArtifactRef(
            ORG, PROJECT, MODEL_VERSION, self.root, self.model_uri, self.digest(self.model_uri)
        )
        self.adapters = tuple(
            sc.ApprovedAdapterRef(
                name,
                ORG,
                PROJECT,
                f"mv-{name}-1",
                self.root,
                f"adapters/{name}",
                self.digest(f"adapters/{name}"),
                self.artifact.registry_weights_digest,
            )
            for name in ("tone", "billing")
        )

    def write(self, uri: str, files: dict[str, str | bytes]) -> Path:
        directory = self.root / uri
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            (directory / name).write_bytes(data)
        return directory

    def digest(self, uri: str) -> str:
        return "sha256:" + resolve_local_artifact(self.root, uri).manifest_sha256

    @staticmethod
    def request(**over: Any) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "organization_id": ORG,
            "project_id": PROJECT,
            "deployment_id": "dep-support-1",
            "model_version_id": MODEL_VERSION,
            "served_model_name": "support-agent-v7",
            "host": "127.0.0.1",
            "port": 8100,
            "max_model_len": 4096,
            "max_num_seqs": 16,
            "max_num_queued_reqs": 256,
            "max_request_bytes": 65536,
            "max_output_tokens": 512,
            "max_response_s": 120,
            "gpu_memory_utilization": 0.85,
            "dtype": "bfloat16",
            "tensor_parallel_size": 1,
            "seed": 7,
        }
        for key, value in over.items():
            if value is DROP:
                doc.pop(key, None)
            else:
                doc[key] = value
        return doc

    def compile(self, request: object = None, **kw: Any) -> sc.CompiledServingInputs:
        kwargs: dict[str, Any] = {
            "declaration": self.declaration,
            "artifact": self.artifact,
            "adapters": self.adapters,
        }
        kwargs.update(kw)
        return sc.compile_serving_inputs(self.request() if request is None else request, **kwargs)

    def close(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


DROP = object()


def expected_base_argv(fx: Fixture) -> list[str]:
    return [
        "--model",
        str(fx.root.resolve() / fx.model_uri),
        "--served-model-name",
        "support-agent-v7",
        "--host",
        "127.0.0.1",
        "--port",
        "8100",
        "--load-format",
        "safetensors",
        "--max-model-len",
        "4096",
        "--max-num-seqs",
        "16",
        "--max-num-queued-reqs",
        "256",
        "--gpu-memory-utilization",
        "0.85",
        "--dtype",
        "bfloat16",
        "--tensor-parallel-size",
        "1",
        "--seed",
        "7",
        "--no-trust-remote-code",
        "--disable-prefix-caching",
        "--disable-log-requests",
        "--disable-fastapi-docs",
        "--disable-tokenizer-info-endpoint",
    ]


# -- acceptance ----------------------------------------------------------------------------------


def acceptance_suite(fx: Fixture) -> None:
    compiled = fx.compile()
    model_path = str(fx.root.resolve() / fx.model_uri)
    check("argv is exactly the compiled base argv", list(compiled.argv) == expected_base_argv(fx))
    check("argv is a tuple", type(compiled.argv) is tuple)
    check(
        "environment is exactly the engine environment",
        dict(compiled.environment)
        == {
            "DO_NOT_TRACK": "1",
            "HF_DATASETS_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "VLLM_ALLOW_RUNTIME_LORA_UPDATING": "0",
            "VLLM_DO_NOT_TRACK": "1",
            "VLLM_NO_USAGE_STATS": "1",
            "VLLM_PLUGINS": "",
            "VLLM_SERVER_DEV_MODE": "0",
        },
    )
    check("no API key in environment", sc.API_KEY_ENVIRONMENT_VARIABLE not in compiled.environment)
    check("no secret text anywhere in argv", all(SECRET_REF not in a for a in compiled.argv))
    check("secret reference carried", compiled.api_key_secret_ref == SECRET_REF)
    check("model path", compiled.model_path == Path(model_path))
    check("weights digest", compiled.weights_digest == fx.artifact.registry_weights_digest)
    check("no adapters", dict(compiled.adapter_digests) == {})
    expected_namespace = {
        "model": model_path,
        "served_model_name": ["support-agent-v7"],
        "host": "127.0.0.1",
        "port": 8100,
        "load_format": "safetensors",
        "max_model_len": 4096,
        "max_num_seqs": 16,
        "max_num_queued_reqs": 256,
        "max_num_queued_tokens": None,
        "gpu_memory_utilization": 0.85,
        "dtype": "bfloat16",
        "tensor_parallel_size": 1,
        "seed": 7,
        "trust_remote_code": False,
        "enable_prefix_caching": False,
        "enable_log_requests": False,
        "disable_fastapi_docs": True,
        "enable_tokenizer_info_endpoint": False,
        "enforce_eager": False,
        "api_key": None,
        "otlp_traces_endpoint": None,
        "hf_token": None,
        "download_dir": None,
        "tokenizer": None,
        "revision": None,
        "code_revision": None,
        "hf_overrides": {},
        "allowed_local_media_path": "",
        "allowed_media_domains": None,
        "middleware": [],
        "uds": None,
        "enable_lora": None,
        "lora_modules": None,
    }
    check("expected parser namespace", dict(compiled.expected_namespace) == expected_namespace)
    expected_engine = {
        k: expected_namespace[k]
        for k in (
            "model",
            "served_model_name",
            "load_format",
            "trust_remote_code",
            "enable_prefix_caching",
            "max_model_len",
            "max_num_seqs",
            "max_num_queued_reqs",
            "max_num_queued_tokens",
            "gpu_memory_utilization",
            "dtype",
            "tensor_parallel_size",
            "seed",
            "enable_lora",
            "hf_overrides",
            "tokenizer",
            "revision",
        )
    }
    check("expected engine arguments", dict(compiled.expected_engine) == expected_engine)
    identity = {
        "argv": list(compiled.argv),
        "environment": dict(sc.ENGINE_ENVIRONMENT),
        "api_key_secret_ref": SECRET_REF,
        "weights_digest": fx.artifact.registry_weights_digest,
        "adapter_digests": {},
        "vllm_version": "0.34.0",
        "deployment_id": "dep-support-1",
        "front_limits": {
            "max_request_bytes": 65536,
            "max_output_tokens": 512,
            "max_response_s": 120,
        },
    }
    check(
        "front limits carried to the controller, never to the engine",
        dict(compiled.front_limits) == identity["front_limits"]
        and not any("request-bytes" in a or "response-s" in a for a in compiled.argv),
    )
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    check(
        "serving_config_sha256 is the canonical identity hash",
        compiled.serving_config_sha256 == hashlib.sha256(canonical).hexdigest(),
    )
    check("deterministic", fx.compile().serving_config_sha256 == compiled.serving_config_sha256)
    other = fx.compile(fx.request(deployment_id="dep-support-2"))
    check(
        "deployment identity in hash", other.serving_config_sha256 != compiled.serving_config_sha256
    )
    check("pinned version constant", sc.VLLM_PINNED_VERSION == "0.34.0")

    # optional values
    eager = fx.compile(
        fx.request(enforce_eager=True, max_num_batched_tokens=8192, max_num_queued_tokens=65536)
    )
    check(
        "enforce-eager, batched and queued tokens emitted",
        list(eager.argv)
        == expected_base_argv(fx)
        + [
            "--enforce-eager",
            "--max-num-batched-tokens",
            "8192",
            "--max-num-queued-tokens",
            "65536",
        ],
    )
    check("eager namespace", eager.expected_namespace["enforce_eager"] is True)
    check("batched namespace", eager.expected_namespace["max_num_batched_tokens"] == 8192)
    check(
        "queued tokens namespace and engine",
        eager.expected_namespace["max_num_queued_tokens"] == 65536
        and eager.expected_engine["max_num_queued_tokens"] == 65536,
    )
    refused(
        "waiting-queue bound below concurrency",
        lambda: fx.compile(fx.request(max_num_seqs=32, max_num_queued_reqs=31)),
        "serving_value_invalid",
        "queue_bound_below_concurrency",
    )
    check(
        "waiting-queue bound equal to concurrency accepted",
        accepted(lambda: fx.compile(fx.request(max_num_seqs=32, max_num_queued_reqs=32))),
    )
    refused(
        "output cap not below the context",
        lambda: fx.compile(fx.request(max_output_tokens=4096)),
        "serving_value_invalid",
        "output_cap_not_below_context",
    )
    for front_key in sc.FRONT_LIMIT_KEYS:
        refused(
            f"front limit {front_key} missing",
            lambda k=front_key: fx.compile(fx.request(**{k: DROP})),
            "serving_value_invalid",
            "required_key_missing",
        )
    refused(
        "waiting-queue bound missing",
        lambda: fx.compile(fx.request(max_num_queued_reqs=DROP)),
        "serving_value_invalid",
        "required_key_missing",
    )
    lazy = fx.compile(fx.request(enforce_eager=False))
    check("enforce_eager false emits nothing", list(lazy.argv) == expected_base_argv(fx))

    # adapters loaded at startup, from approved versions only
    with_adapters = fx.compile(fx.request(adapters=["tone", "billing"], max_lora_rank=16))
    root = fx.root.resolve()
    check(
        "adapter argv",
        list(with_adapters.argv)
        == expected_base_argv(fx)
        + [
            "--enable-lora",
            "--max-lora-rank",
            "16",
            "--max-loras",
            "2",
            "--max-cpu-loras",
            "2",
            "--lora-modules",
            f"tone={root / 'adapters/tone'}",
            f"billing={root / 'adapters/billing'}",
        ],
    )
    ns = with_adapters.expected_namespace
    check("adapter namespace enable_lora", ns["enable_lora"] is True)
    check("adapter namespace rank", ns["max_lora_rank"] == 16)
    check("adapter namespace count", ns["max_loras"] == 2)
    check(
        "adapter namespace modules",
        ns["lora_modules"]
        == [["tone", str(root / "adapters/tone")], ["billing", str(root / "adapters/billing")]],
    )
    check("adapter engine rank", with_adapters.expected_engine["max_lora_rank"] == 16)
    check("adapter engine count", with_adapters.expected_engine["max_loras"] == 2)
    check("adapter engine enable", with_adapters.expected_engine["enable_lora"] is True)
    check(
        "adapter digests",
        dict(with_adapters.adapter_digests)
        == {
            "tone": fx.adapters[0].registry_weights_digest,
            "billing": fx.adapters[1].registry_weights_digest,
        },
    )
    check(
        "adapters change the hash",
        with_adapters.serving_config_sha256 != compiled.serving_config_sha256,
    )
    one = fx.compile(fx.request(adapters=["tone"], max_lora_rank=8))
    check(
        "rank equal to declared maximum is accepted", one.expected_namespace["max_lora_rank"] == 8
    )
    check(
        "compiled argv passes the guard",
        accepted(lambda: sc.check_vllm_arguments(compiled.argv, fx.declaration)),
    )

    # boundaries accepted
    for key, value in (
        ("max_model_len", 16),
        ("max_model_len", 131072),
        ("max_num_seqs", 1),
        ("max_num_seqs", 256),
        ("gpu_memory_utilization", 0.1),
        ("gpu_memory_utilization", 0.95),
        ("seed", 0),
        ("seed", 2**31 - 1),
        ("tensor_parallel_size", 8),
        ("dtype", "auto"),
        ("dtype", "float16"),
        ("port", 8101),
        ("max_num_batched_tokens", 16),
        ("max_num_batched_tokens", 262144),
        ("max_num_queued_reqs", 4096),
        ("max_num_queued_tokens", 16),
        ("max_num_queued_tokens", 1048576),
        ("max_request_bytes", 1024),
        ("max_request_bytes", 16 << 20),
        ("max_output_tokens", 1),
        ("max_output_tokens", 4095),
        ("max_response_s", 1),
        ("max_response_s", 3600),
    ):
        try:
            # the smallest context leaves room for an output cap of 8
            room = {"max_output_tokens": 8} if (key, value) == ("max_model_len", 16) else {}
            fx.compile(fx.request(**{key: value, **room}))
        except sc.VllmServingConfigError as exc:
            check(f"boundary {key}={value} accepted (got {exc.code}/{exc.reason})", False)
    eight = [f"a{i}" for i in range(8)]
    try:
        sc._check_values(fx.request(adapters=eight, max_lora_rank=16))
    except sc.VllmServingConfigError:
        check("eight adapters is within the bound", False)


# -- refusals ------------------------------------------------------------------------------------


def refusal_suite(fx: Fixture) -> None:
    compile_ = fx.compile

    # 1. default-deny keys
    refused(
        "not a mapping",
        lambda: compile_(["--model"]),
        "serving_value_invalid",
        "configuration_is_not_a_string_keyed_mapping",
    )
    refused(
        "non-string key",
        lambda: compile_({**fx.request(), 1: "x"}),
        "serving_value_invalid",
        "configuration_is_not_a_string_keyed_mapping",
    )
    for key, code in (
        ("extra_args", "serving_flag_not_allowed"),
        ("--max-loras", "adapter_not_approved"),
        ("load_format", "serving_flag_not_allowed"),
        ("trust_remote_code", "remote_code_refused"),
        ("--trust-remote-code", "remote_code_refused"),
        ("Trust-Remote-Code", "remote_code_refused"),
        ("code_revision", "remote_code_refused"),
        ("model", "remote_model_refused"),
        ("model_tag", "remote_model_refused"),
        ("model_uri", "remote_model_refused"),
        ("tokenizer", "remote_model_refused"),
        ("revision", "remote_model_refused"),
        ("tokenizer_revision", "remote_model_refused"),
        ("download_dir", "remote_model_refused"),
        ("hf_token", "remote_model_refused"),
        ("hf_overrides", "remote_model_refused"),
        ("otlp_traces_endpoint", "telemetry_refused"),
        ("collect_detailed_traces", "telemetry_refused"),
        ("enable_log_requests", "telemetry_refused"),
        ("enable_log_outputs", "telemetry_refused"),
        ("VLLM_NO_USAGE_STATS", "telemetry_refused"),
        ("VLLM_USAGE_STATS_SERVER", "telemetry_refused"),
        ("DO_NOT_TRACK", "telemetry_refused"),
        ("enable_lora", "adapter_not_approved"),
        ("lora_modules", "adapter_not_approved"),
        ("max_cpu_loras", "adapter_not_approved"),
        ("VLLM_ALLOW_RUNTIME_LORA_UPDATING", "adapter_not_approved"),
        ("api_key", "secret_inline_refused"),
        ("VLLM_API_KEY", "secret_inline_refused"),
        ("hf_token_value", "secret_inline_refused"),
        ("uds", "serving_flag_not_allowed"),
        ("middleware", "serving_flag_not_allowed"),
    ):
        reason = (
            "configuration_key_not_on_allow_list"
            if code == "serving_flag_not_allowed"
            else "configuration_key_refused"
        )
        exc = refused(f"key {key}", lambda k=key: compile_(fx.request(**{k: True})), code, reason)
        check(f"key {key}: value never echoed", exc is None or "True" not in str(exc))
    for key in (" trust_remote_code", "trust_remote_code ", "trust_remote_code-", "Seed", "port "):
        refused(
            f"key {key!r} is not folded",
            lambda k=key: compile_(fx.request(**{k: 1})),
            "serving_flag_not_allowed",
            "configuration_key_not_on_allow_list",
        )
    refused(
        "secret value never echoed",
        lambda: compile_(fx.request(api_key="sk-live-123")),
        "secret_inline_refused",
    )
    for missing in ("organization_id", "host", "port", "seed", "served_model_name"):
        refused(
            f"missing {missing}",
            lambda m=missing: compile_(fx.request(**{m: DROP})),
            "serving_value_invalid",
            "required_key_missing",
        )

    # 2. bounded values
    for key, value in (
        ("organization_id", "org/../x"),
        ("organization_id", 7),
        ("project_id", ""),
        ("deployment_id", "-lead"),
        ("model_version_id", "a" * 65),
        ("served_model_name", "Upper"),
        ("served_model_name", "x" * 65),
        ("served_model_name", 3),
        ("max_model_len", 15),
        ("max_model_len", 131073),
        ("max_model_len", True),
        ("max_model_len", 4096.0),
        ("max_num_seqs", 0),
        ("max_num_seqs", 257),
        ("max_num_batched_tokens", 15),
        ("max_num_batched_tokens", 262145),
        ("max_num_queued_reqs", 0),
        ("max_num_queued_reqs", 4097),
        ("max_num_queued_reqs", True),
        ("max_num_queued_tokens", 15),
        ("max_num_queued_tokens", 1048577),
        ("max_request_bytes", 1023),
        ("max_request_bytes", (16 << 20) + 1),
        ("max_output_tokens", 0),
        ("max_output_tokens", 131073),
        ("max_output_tokens", 512.0),
        ("max_response_s", 0),
        ("max_response_s", 3601),
        ("max_response_s", 1.5),
        ("gpu_memory_utilization", 0.09),
        ("gpu_memory_utilization", 0.96),
        ("gpu_memory_utilization", 1),
        ("gpu_memory_utilization", float("nan")),
        ("gpu_memory_utilization", float("inf")),
        ("dtype", "float32"),
        ("dtype", None),
        ("tensor_parallel_size", 3),
        ("tensor_parallel_size", True),
        ("seed", -1),
        ("seed", 2**31),
        ("enforce_eager", 1),
        ("max_lora_rank", 12),
        ("max_lora_rank", True),
    ):
        refused(
            f"value {key}={value!r}",
            lambda k=key, v=value: compile_(fx.request(**{k: v})),
            "serving_value_invalid",
            "value_outside_enumerated_range",
        )
    refused(
        "adapters not a list",
        lambda: compile_(fx.request(adapters="tone")),
        "serving_value_invalid",
        "adapters_must_be_a_bounded_list",
    )
    refused(
        "nine adapters",
        lambda: compile_(fx.request(adapters=[f"a{i}" for i in range(9)], max_lora_rank=16)),
        "serving_value_invalid",
        "adapters_must_be_a_bounded_list",
    )
    refused(
        "adapter name invalid",
        lambda: compile_(fx.request(adapters=["Tone"], max_lora_rank=8)),
        "serving_value_invalid",
        "adapter_name_invalid",
    )
    refused(
        "adapter name type",
        lambda: compile_(fx.request(adapters=[1], max_lora_rank=8)),
        "serving_value_invalid",
        "adapter_name_invalid",
    )
    refused(
        "duplicate adapters",
        lambda: compile_(fx.request(adapters=["tone", "tone"], max_lora_rank=8)),
        "serving_value_invalid",
        "adapter_names_not_unique",
    )
    refused(
        "adapter named like the model",
        lambda: compile_(fx.request(adapters=["support-agent-v7"], max_lora_rank=8)),
        "serving_value_invalid",
        "adapter_names_not_unique",
    )
    refused(
        "rank without adapters",
        lambda: compile_(fx.request(max_lora_rank=8)),
        "serving_value_invalid",
        "max_lora_rank_iff_adapters",
    )
    refused(
        "adapters without rank",
        lambda: compile_(fx.request(adapters=["tone"])),
        "serving_value_invalid",
        "max_lora_rank_iff_adapters",
    )

    # 3. scope: identical to a missing artifact
    absent = refused(
        "other organization",
        lambda: compile_(fx.request(organization_id="org-other")),
        "artifact_not_found",
        "artifact_not_found",
    )
    for label, over in (
        ("other project", {"project_id": "proj-other"}),
        ("other model version", {"model_version_id": "mv-other"}),
    ):
        exc = refused(
            label,
            lambda o=over: compile_(fx.request(**o)),
            "artifact_not_found",
            "artifact_not_found",
        )
        check(
            f"{label}: identical to missing",
            exc is not None and absent is not None and str(exc) == str(absent),
        )
    # scope is exact: no case folding of the registry's identities
    for field in ("organization_id", "project_id", "model_version_id"):
        upper = dataclasses.replace(fx.artifact, **{field: getattr(fx.artifact, field).upper()})
        refused(
            f"artifact {field} differs only in case",
            lambda u=upper: compile_(artifact=u),
            "artifact_not_found",
            "artifact_not_found",
        )

    # 4. network and authentication
    def decl(**over: Any) -> sc.ServingDeclaration:
        fields: dict[str, Any] = {
            "bind_host": "127.0.0.1",
            "ports": (8100, 8101),
            "api_key_secret_ref": SECRET_REF,
            "approved_roots": (fx.root,),
        }
        fields.update(over)
        return sc.ServingDeclaration(**fields)

    long_ref = "openbao://kv/" + "p" * (256 - len("openbao://kv//f")) + "/f"
    for secret in (
        "",
        None,
        "-x",
        "a b",
        "serving/support-agent/api-key",
        "vault://kv/a/b",
        "openbao://kv/a/../b/f",
        "openbao://kv/./a/f",
        "openbao://kv/a//b/f",
        "openbao://kv/a/b/f?x",
        long_ref + "x",
    ):
        refused(
            f"secret ref {secret!r}",
            lambda r=secret: compile_(declaration=decl(api_key_secret_ref=r)),
            "authentication_required",
            "endpoint_key_secret_reference_missing",
        )
    check(
        "256-char secret ref accepted",
        fx.compile(declaration=decl(api_key_secret_ref=long_ref)).api_key_secret_ref == long_ref,
    )
    check(
        "secret ref with dotted names accepted",
        fx.compile(
            declaration=decl(api_key_secret_ref="openbao://kv/a.b/c..d/f")
        ).api_key_secret_ref.endswith("c..d/f"),
    )
    refused(
        "declared host not an IP",
        lambda: compile_(declaration=decl(bind_host="localhost")),
        "bind_address_refused",
        "declared_bind_address_not_an_ip_literal",
    )
    refused(
        "declared host not canonical",
        lambda: compile_(fx.request(host="::0"), declaration=decl(bind_host="::0")),
        "bind_address_refused",
        "declared_bind_address_not_canonical",
    )
    refused(
        "declared host in upper case",
        lambda: compile_(fx.request(host="FE80::1"), declaration=decl(bind_host="FE80::1")),
        "bind_address_refused",
        "declared_bind_address_not_canonical",
    )
    for spelled in ("FE80::1", " fe80::1"):
        refused(
            f"host {spelled!r} against declared fe80::1",
            lambda h=spelled: compile_(fx.request(host=h), declaration=decl(bind_host="fe80::1")),
            "bind_address_refused",
            "bind_address_not_declared",
        )
    for host in ("0.0.0.0", "127.000.0.1", "localhost", "", None, " 127.0.0.1"):
        refused(
            f"host {host!r}",
            lambda h=host: compile_(fx.request(host=h)),
            "bind_address_refused",
            "bind_address_not_declared",
        )
    v6 = fx.compile(fx.request(host="::1"), declaration=decl(bind_host="::1"))
    check("declared IPv6 host accepted", "::1" in v6.argv)
    for port in (8102, "8100", True, 80):
        refused(
            f"port {port!r}",
            lambda p=port: compile_(fx.request(port=p)),
            "port_not_declared",
            "port_not_declared",
        )
    refused(
        "declared low port still refused",
        lambda: compile_(fx.request(port=1023), declaration=decl(ports=(1023,))),
        "port_not_declared",
    )
    refused(
        "declared high port refused",
        lambda: compile_(fx.request(port=65536), declaration=decl(ports=(65536,))),
        "port_not_declared",
    )
    edge = fx.compile(fx.request(port=1024), declaration=decl(ports=(1024, 65535)))
    check("port 1024 accepted", "1024" in edge.argv)
    check(
        "port 65535 accepted",
        "65535" in fx.compile(fx.request(port=65535), declaration=decl(ports=(1024, 65535))).argv,
    )

    # 5. the artifact
    other_root = fx.base / "elsewhere"
    shutil.copytree(fx.root, other_root)
    moved = sc.VerifiedArtifactRef(
        ORG, PROJECT, MODEL_VERSION, other_root, fx.model_uri, fx.artifact.registry_weights_digest
    )
    refused(
        "root not declared",
        lambda: compile_(artifact=moved),
        "path_not_approved",
        "root_not_declared_for_serving",
    )
    check(
        "same root, declared twice, accepted",
        fx.compile(declaration=decl(approved_roots=(other_root, fx.root))).model_path.is_dir(),
    )
    gone = sc.VerifiedArtifactRef(
        ORG,
        PROJECT,
        MODEL_VERSION,
        fx.base / "missing",
        fx.model_uri,
        fx.artifact.registry_weights_digest,
    )
    refused(
        "root missing",
        lambda: compile_(artifact=gone),
        "path_not_approved",
        "approved_root_unavailable",
    )
    refused(
        "declared root missing",
        lambda: compile_(declaration=decl(approved_roots=(fx.base / "missing",))),
        "path_not_approved",
        "approved_root_unavailable",
    )
    for uri in ("../approved/models/support-agent-v7", "/etc", "models/none", "https://hub/x"):
        bad = sc.VerifiedArtifactRef(
            ORG, PROJECT, MODEL_VERSION, fx.root, uri, fx.artifact.registry_weights_digest
        )
        refused(
            f"artifact uri {uri}",
            lambda b=bad: compile_(artifact=b),
            "path_not_approved",
            "artifact_path_refused",
        )
    link_dir = fx.root / "models" / "linked"
    link_dir.symlink_to(fx.root / fx.model_uri)
    linked = sc.VerifiedArtifactRef(
        ORG, PROJECT, MODEL_VERSION, fx.root, "models/linked", fx.artifact.registry_weights_digest
    )
    refused(
        "symlinked artifact",
        lambda: compile_(artifact=linked),
        "path_not_approved",
        "artifact_path_refused",
    )
    for digest in (
        "sha256:" + "0" * 64,
        "",
        fx.artifact.registry_weights_digest.upper(),
        fx.artifact.registry_weights_digest.removeprefix("sha256:"),
    ):
        wrong = sc.VerifiedArtifactRef(ORG, PROJECT, MODEL_VERSION, fx.root, fx.model_uri, digest)
        refused(
            f"registry digest {digest[:12]!r}",
            lambda w=wrong: compile_(artifact=w),
            "artifact_digest_mismatch",
            "recomputed_digest_differs_from_registry",
        )

    def variant(uri: str, files: dict[str, str | bytes]) -> sc.VerifiedArtifactRef:
        fx.write(uri, files)
        return sc.VerifiedArtifactRef(ORG, PROJECT, MODEL_VERSION, fx.root, uri, fx.digest(uri))

    good_files: dict[str, str | bytes] = {
        "config.json": json.dumps({"model_type": "llama"}),
        "model.safetensors": safetensors_bytes((1.0,)),
    }
    file_model = variant("models/single", good_files)
    single = sc.VerifiedArtifactRef(
        ORG,
        PROJECT,
        MODEL_VERSION,
        fx.root,
        "models/single/model.safetensors",
        fx.digest("models/single/model.safetensors"),
    )
    refused(
        "artifact is a single file",
        lambda: compile_(artifact=single),
        "path_not_approved",
        "artifact_is_not_a_safe_directory",
    )
    check("plain variant compiles", fx.compile(artifact=file_model).model_path.name == "single")
    spaced = variant("models/with space", good_files)
    refused(
        "unsafe path characters",
        lambda: compile_(artifact=spaced),
        "path_not_approved",
        "artifact_is_not_a_safe_directory",
    )
    for name, code, reason in (
        ("modeling_custom.py", "remote_code_refused", "artifact_carries_code"),
        ("sub/Helper.PY", "remote_code_refused", "artifact_carries_code"),
        ("pytorch_model.bin", "unsafe_weight_format", "artifact_carries_pickle_weights"),
        ("weights.pt", "unsafe_weight_format", "artifact_carries_pickle_weights"),
        ("weights.pth", "unsafe_weight_format", "artifact_carries_pickle_weights"),
        ("weights.PKL", "unsafe_weight_format", "artifact_carries_pickle_weights"),
        ("weights.pickle", "unsafe_weight_format", "artifact_carries_pickle_weights"),
        ("weights.ckpt", "unsafe_weight_format", "artifact_carries_pickle_weights"),
    ):
        uri = "models/x-" + re.sub(r"[^a-z0-9]", "-", name.lower())
        (fx.root / uri / "sub").mkdir(parents=True, exist_ok=True)
        carrying = variant(uri, {**good_files, name: b"x"})
        refused(f"artifact carrying {name}", lambda r=carrying: compile_(artifact=r), code, reason)
    custom = variant(
        "models/auto-map",
        {
            **good_files,
            "config.json": json.dumps({"model_type": "x", "auto_map": {"AutoModel": "m.Model"}}),
        },
    )
    refused(
        "config auto_map",
        lambda: compile_(artifact=custom),
        "remote_code_refused",
        "model_config_requests_custom_code",
    )
    metadata_cases: tuple[tuple[str, dict[str, str | bytes]], ...] = (
        ("no config.json", {"model.safetensors": safetensors_bytes((1.0,))}),
        ("config not JSON", {**good_files, "config.json": "{not json"}),
        ("config not an object", {**good_files, "config.json": "[1]"}),
        ("config not UTF-8", {**good_files, "config.json": b"\xff\xfe"}),
    )
    for label, files in metadata_cases:
        meta = variant("models/meta-" + label.replace(" ", "-").replace(".", ""), files)
        refused(
            label,
            lambda r=meta: compile_(artifact=r),
            "serving_value_invalid",
            "artifact_metadata_unreadable",
        )

    # 6. adapters
    def with_adapters(
        adapters: tuple[sc.ApprovedAdapterRef, ...], names: list[str], rank: int = 16
    ):
        return lambda: compile_(fx.request(adapters=names, max_lora_rank=rank), adapters=adapters)

    tone = fx.adapters[0]
    refused(
        "unknown adapter",
        with_adapters(fx.adapters, ["sales"]),
        "adapter_not_approved",
        "adapter_not_approved_for_this_base",
    )
    foreign_org = sc.ApprovedAdapterRef(**{**tone.__dict__, "organization_id": "org-other"})
    foreign_project = sc.ApprovedAdapterRef(**{**tone.__dict__, "project_id": "proj-other"})
    other_base = sc.ApprovedAdapterRef(
        **{**tone.__dict__, "base_weights_digest": "sha256:" + "1" * 64}
    )
    unknown = refused("adapter absent", with_adapters((), ["tone"]), "adapter_not_approved")
    for label, scoped in (
        ("cross-tenant adapter", foreign_org),
        ("cross-project adapter", foreign_project),
        ("adapter on another base", other_base),
    ):
        exc = refused(
            label,
            with_adapters((scoped,), ["tone"]),
            "adapter_not_approved",
            "adapter_not_approved_for_this_base",
        )
        check(
            f"{label}: identical to absent",
            exc is not None and unknown is not None and str(exc) == str(unknown),
        )
    check(
        "an out-of-scope duplicate does not shadow the approved one",
        fx.compile(
            fx.request(adapters=["tone"], max_lora_rank=8), adapters=(tone, foreign_org)
        ).adapter_digests["tone"]
        == tone.registry_weights_digest,
    )
    check(
        "an approved adapter after an out-of-scope one wins",
        fx.compile(
            fx.request(adapters=["tone"], max_lora_rank=8), adapters=(foreign_org, tone)
        ).adapter_digests["tone"]
        == tone.registry_weights_digest,
    )
    for label, base_digest in (
        ("adapter base digest in upper case", tone.base_weights_digest.upper()),
        ("adapter base digest with a space", tone.base_weights_digest + " "),
        ("adapter base digest not ASCII", "sha256:" + "\u00e9" * 64),
        ("adapter base digest bare hex", tone.base_weights_digest.removeprefix("sha256:")),
    ):
        odd_base = dataclasses.replace(tone, base_weights_digest=base_digest)
        refused(
            label,
            with_adapters((odd_base,), ["tone"]),
            "adapter_not_approved",
            "adapter_not_approved_for_this_base",
        )
    tampered = sc.ApprovedAdapterRef(
        **{**tone.__dict__, "registry_weights_digest": "sha256:" + "2" * 64}
    )
    refused(
        "adapter digest mismatch",
        with_adapters((tampered,), ["tone"]),
        "artifact_digest_mismatch",
        "recomputed_digest_differs_from_registry",
    )
    refused(
        "adapter rank above maximum",
        with_adapters(fx.adapters, ["billing"], rank=8),
        "adapter_not_approved",
        "adapter_rank_exceeds_declared_maximum",
    )
    for label, cfg in (
        ("rank zero", {"r": 0}),
        ("rank missing", {}),
        ("rank string", {"r": "8"}),
        ("rank bool", {"r": True}),
    ):
        uri = "adapters/" + label.replace(" ", "-")
        fx.write(
            uri,
            {
                "adapter_config.json": json.dumps(cfg),
                "adapter_model.safetensors": safetensors_bytes((1.0,)),
            },
        )
        odd = sc.ApprovedAdapterRef(
            "odd",
            ORG,
            PROJECT,
            "mv-odd",
            fx.root,
            uri,
            fx.digest(uri),
            fx.artifact.registry_weights_digest,
        )
        refused(
            label,
            with_adapters((odd,), ["odd"]),
            "adapter_not_approved",
            "adapter_rank_exceeds_declared_maximum",
        )
    fx.write(
        "adapters/rank-one",
        {
            "adapter_config.json": json.dumps({"r": 1}),
            "adapter_model.safetensors": safetensors_bytes((1.0,)),
        },
    )
    rank_one = sc.ApprovedAdapterRef(
        "one",
        ORG,
        PROJECT,
        "mv-one",
        fx.root,
        "adapters/rank-one",
        fx.digest("adapters/rank-one"),
        fx.artifact.registry_weights_digest,
    )
    check(
        "rank one accepted",
        fx.compile(
            fx.request(adapters=["one"], max_lora_rank=8), adapters=(rank_one,)
        ).adapter_digests["one"]
        != "",
    )
    fx.write("adapters/no-config", {"adapter_model.safetensors": safetensors_bytes((1.0,))})
    no_cfg = sc.ApprovedAdapterRef(
        "nocfg",
        ORG,
        PROJECT,
        "mv-n",
        fx.root,
        "adapters/no-config",
        fx.digest("adapters/no-config"),
        fx.artifact.registry_weights_digest,
    )
    refused(
        "adapter without config",
        with_adapters((no_cfg,), ["nocfg"]),
        "serving_value_invalid",
        "artifact_metadata_unreadable",
    )
    fx.write("adapters/code", {"adapter_config.json": json.dumps({"r": 8}), "hook.py": "x"})
    code_adapter = sc.ApprovedAdapterRef(
        "code",
        ORG,
        PROJECT,
        "mv-c",
        fx.root,
        "adapters/code",
        fx.digest("adapters/code"),
        fx.artifact.registry_weights_digest,
    )
    refused(
        "adapter carrying code",
        with_adapters((code_adapter,), ["code"]),
        "remote_code_refused",
        "artifact_carries_code",
    )
    outside = sc.ApprovedAdapterRef(**{**tone.__dict__, "approved_root": other_root})
    refused(
        "adapter outside declared roots",
        with_adapters((outside,), ["tone"]),
        "path_not_approved",
        "root_not_declared_for_serving",
    )

    # the compiled argv always passes through the default-deny guard (fault injection)
    real_guard = sc.check_vllm_arguments

    def refusing_guard(argv: tuple[str, ...], declaration: sc.ServingDeclaration) -> None:
        raise sc.VllmServingConfigError("serving_flag_not_allowed", "injected_guard_refusal")

    sc.check_vllm_arguments = refusing_guard  # type: ignore[assignment]
    try:
        refused(
            "compile runs the guard",
            lambda: compile_(),
            "serving_flag_not_allowed",
            "injected_guard_refusal",
        )
    finally:
        sc.check_vllm_arguments = real_guard


# -- the argv guard ------------------------------------------------------------------------------


def guard_suite(fx: Fixture) -> None:
    base = fx.compile(fx.request(adapters=["tone", "billing"], max_lora_rank=16)).argv
    plain = fx.compile().argv
    guard = sc.check_vllm_arguments
    d = fx.declaration

    def edited(argv: tuple[str, ...], index: int, value: str) -> tuple[str, ...]:
        out = list(argv)
        out[index] = value
        return tuple(out)

    def at(argv: tuple[str, ...], option: str) -> int:
        return argv.index(option) + 1

    refused(
        "argv list",
        lambda: guard(list(plain), d),
        "serving_value_invalid",
        "argv_is_not_a_tuple_of_strings",
    )
    refused(
        "argv non-string",
        lambda: guard((*plain, 1), d),  # type: ignore[arg-type]
        "serving_value_invalid",
        "argv_is_not_a_tuple_of_strings",
    )
    for extra, code in (
        (("--trust-remote-code",), "remote_code_refused"),
        (("--trust-remote-code=true",), "remote_code_refused"),
        (("--api-key", "k"), "secret_inline_refused"),
        (("--otlp-traces-endpoint", "http://x"), "telemetry_refused"),
        (("--enable-log-requests",), "telemetry_refused"),
        (("--download-dir", "/tmp"), "remote_model_refused"),
        (("--tokenizer", "org/tok"), "remote_model_refused"),
        (("--revision", "main"), "remote_model_refused"),
        (("--hf-token", "t"), "remote_model_refused"),
    ):
        refused(
            f"guard {extra[0]}", lambda e=extra: guard((*plain, *e), d), code, "argument_refused"
        )
    for extra in (
        ("--uds", "/tmp/s"),
        ("--middleware", "x"),
        ("--model=/x",),
        ("positional",),
        ("--port",),
        ("--enable-lora=1",),
        ("--allowed-local-media-path", "/"),
    ):
        refused(
            f"guard {extra[0]}",
            lambda e=extra: guard((*plain, *e), d),
            "serving_flag_not_allowed",
            "argument_not_on_allow_list",
        )
    for option, value in (
        ("--model", "relative/path"),
        ("--model", "/a b"),
        ("--served-model-name", "Bad"),
        ("--host", ""),
        ("--port", "8x"),
        ("--load-format", "pt"),
        ("--max-model-len", "-1"),
        ("--max-num-seqs", "x"),
        ("--max-num-queued-reqs", "x"),
        ("--gpu-memory-utilization", "1.0"),
        ("--gpu-memory-utilization", "0."),
        ("--dtype", "float32"),
        ("--tensor-parallel-size", "3"),
        ("--seed", "-1"),
    ):
        refused(
            f"guard value {option}={value}",
            lambda o=option, v=value: guard(edited(plain, at(plain, o), v), d),
            "serving_value_invalid",
            "argument_value_invalid",
        )
    for option, value in (
        ("--max-lora-rank", "12"),
        ("--max-lora-rank", "x"),
        ("--max-loras", "x"),
        ("--max-cpu-loras", "x"),
        ("--lora-modules", "tone"),
        ("--lora-modules", "a=b=c"),
        ("--lora-modules", "Bad=/x"),
        ("--lora-modules", "a,b=/x"),
    ):
        refused(
            f"guard value {option}={value}",
            lambda o=option, v=value: guard(edited(base, at(base, o), v), d),
            "serving_value_invalid",
            "argument_value_invalid",
        )
    for flag in sorted(sc._REQUIRED_FLAGS):
        refused(
            f"guard missing {flag}",
            lambda f=flag: guard(tuple(a for a in plain if a != f), d),
            "serving_value_invalid",
            "required_argument_missing",
        )
    for option in sorted(sc._REQUIRED_OPTIONS):
        i = plain.index(option)
        refused(
            f"guard missing {option}",
            lambda i=i: guard(plain[:i] + plain[i + 2 :], d),
            "serving_value_invalid",
            "required_argument_missing",
        )
    refused(
        "guard repeated option",
        lambda: guard((*plain, "--seed", "8"), d),
        "serving_value_invalid",
        "argument_repeated",
    )
    refused(
        "guard repeated flag",
        lambda: guard((*plain, "--disable-log-requests"), d),
        "serving_value_invalid",
        "argument_repeated",
    )
    check(
        "guard batched tokens accepted",
        accepted(lambda: guard((*plain, "--max-num-batched-tokens", "64"), d)),
    )
    check(
        "guard queued tokens accepted",
        accepted(lambda: guard((*plain, "--max-num-queued-tokens", "64"), d)),
    )

    check("guard eager accepted", accepted(lambda: guard((*plain, "--enforce-eager"), d)))
    check("guard adapters accepted", accepted(lambda: guard(base, d)))
    outside = edited(plain, at(plain, "--model"), "/srv/other/model")
    refused(
        "guard model outside roots",
        lambda: guard(outside, d),
        "path_not_approved",
        "argument_path_outside_approved_roots",
    )
    root_itself = edited(plain, at(plain, "--model"), str(fx.root.resolve()))
    check("guard root itself is inside", accepted(lambda: guard(root_itself, d)))
    prefix = edited(plain, at(plain, "--model"), str(fx.root.resolve()) + "x/m")
    refused("guard sibling with root prefix", lambda: guard(prefix, d), "path_not_approved")
    lora_out = edited(
        base, base.index(next(a for a in base if a.startswith("tone="))), "tone=/srv/x"
    )
    refused(
        "guard adapter outside roots",
        lambda: guard(lora_out, d),
        "path_not_approved",
        "argument_path_outside_approved_roots",
    )
    refused(
        "guard host",
        lambda: guard(edited(plain, at(plain, "--host"), "0.0.0.0"), d),
        "bind_address_refused",
        "argument_bind_address_not_declared",
    )
    refused(
        "guard port",
        lambda: guard(edited(plain, at(plain, "--port"), "9000"), d),
        "port_not_declared",
        "argument_port_not_declared",
    )
    check("guard other declared port", guard(edited(plain, at(plain, "--port"), "8101"), d) is None)
    no_enable = tuple(a for a in base if a != "--enable-lora")
    refused(
        "guard lora without enable",
        lambda: guard(no_enable, d),
        "adapter_not_approved",
        "adapter_arguments_inconsistent",
    )
    refused(
        "guard enable without modules",
        lambda: guard((*plain, "--enable-lora"), d),
        "adapter_not_approved",
        "adapter_arguments_inconsistent",
    )
    i = base.index("--max-cpu-loras")
    refused(
        "guard lora without cpu count",
        lambda: guard(base[:i] + base[i + 2 :], d),
        "adapter_not_approved",
        "adapter_arguments_inconsistent",
    )
    i = base.index("--lora-modules")
    refused(
        "guard modules fewer than count",
        lambda: guard(base[: i + 1] + base[i + 2 :], d),
        "adapter_not_approved",
        "adapter_count_mismatch",
    )
    refused(
        "guard cpu count differs",
        lambda: guard(edited(base, at(base, "--max-cpu-loras"), "3"), d),
        "adapter_not_approved",
        "adapter_count_mismatch",
    )
    refused(
        "guard both counts differ",
        lambda: guard(
            edited(edited(base, at(base, "--max-loras"), "3"), at(base, "--max-cpu-loras"), "3"), d
        ),
        "adapter_not_approved",
        "adapter_count_mismatch",
    )
    # vLLM keeps only the LAST `--lora-modules` occurrence: a split list is a repeat, refused
    i = base.index("--lora-modules")
    split = base[: i + 2] + ("--lora-modules",) + base[i + 2 :]
    refused(
        "guard split adapter list",
        lambda: guard(split, d),
        "serving_value_invalid",
        "argument_repeated",
    )
    trailing = base + ("--enforce-eager",)
    check("guard adapter list ends at the next option", accepted(lambda: guard(trailing, d)))
    refused(
        "guard adapter option without values",
        lambda: guard((*plain, "--lora-modules", "--enforce-eager"), d),
        "serving_flag_not_allowed",
        "argument_not_on_allow_list",
    )
    refused(
        "guard adapter option at the end",
        lambda: guard((*plain, "--lora-modules"), d),
        "serving_flag_not_allowed",
        "argument_not_on_allow_list",
    )
    # exact spelling: no case or whitespace folding of options or values
    for extra, code in (
        (("--Trust-Remote-Code",), "serving_flag_not_allowed"),
        (("--Enforce-Eager",), "serving_flag_not_allowed"),
        (("--Max-Num-Batched-Tokens", "64"), "serving_flag_not_allowed"),
        ((" --enforce-eager",), "serving_flag_not_allowed"),
    ):
        refused(
            f"guard spelling {extra[0]!r}",
            lambda e=extra: guard((*e, *plain), d),
            code,
            "argument_not_on_allow_list",
        )
    for option, value in (
        ("--load-format", "SafeTensors"),
        ("--dtype", "BFloat16"),
        ("--tensor-parallel-size", " 1"),
    ):
        refused(
            f"guard spelling {option}={value!r}",
            lambda o=option, v=value: guard(edited(plain, at(plain, o), v), d),
            "serving_value_invalid",
            "argument_value_invalid",
        )
    refused(
        "guard blank host",
        lambda: guard(edited(plain, at(plain, "--host"), " "), d),
        "bind_address_refused",
        "argument_bind_address_not_declared",
    )


# -- the pinned-parser step, against a stand-in interpreter ---------------------------------------


class StandIn:
    """An executable that records what it was given and replays fixed probe output."""

    def __init__(self, base: Path, stdout: str, code: int = 0, sleep: float = 0.0) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=base))
        self.record = self.dir / "record.json"
        self.path = self.dir / "python"
        recorder = (
            "import json, os, sys, time\n"
            f"data = sys.stdin.read()\n"
            f"json.dump({{'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd(),"
            f" 'stdin': data}}, open({str(self.record)!r}, 'w'))\n"
            f"time.sleep({sleep})\n"
            f"sys.stdout.write({stdout!r})\n"
            f"sys.exit({code})\n"
        )
        (self.dir / "recorder.py").write_text(recorder)
        self.path.write_text(
            f"#!/bin/sh\nexec {sys.executable} {self.dir / 'recorder.py'} \"$@\"\n"
        )
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)

    def seen(self) -> dict[str, Any]:
        return json.loads(self.record.read_text())


WHEEL_SHA = "79ca4b3cd74aec08c4bf476bdf0cb15735b605ae5368526a2faae1e30f044ca2"
QUALIFIED_RECORD = "49243bb0341523299fb395c3677eb481d019fdd8db17d8ba6a1bc4d08088837b"


def good_probe(compiled: sc.CompiledServingInputs, **over: Any) -> dict[str, Any]:
    result = {
        "ok": True,
        "vllm_version": "0.34.0",
        "setuptools_version": "84.2.1",
        "installed": {"record_sha256": QUALIFIED_RECORD, "files_intact": True},
        "namespace": copy.deepcopy(dict(compiled.expected_namespace)),
        "engine": copy.deepcopy(dict(compiled.expected_engine)),
        "switches": {
            "VLLM_NO_USAGE_STATS": True,
            "VLLM_DO_NOT_TRACK": True,
            "VLLM_ALLOW_RUNTIME_LORA_UPDATING": False,
            "VLLM_SERVER_DEV_MODE": False,
            "general_plugins_loaded": 0,
        },
    }
    result.update(over)
    return result


def parser_suite(fx: Fixture) -> None:
    compiled = fx.compile(fx.request(adapters=["tone"], max_lora_rank=8))

    def run(stdout: str, code: int = 0, **kw: Any) -> tuple[StandIn, Callable[[], object]]:
        stand_in = StandIn(fx.base, stdout, code, **kw.pop("stand_in", {}))
        return stand_in, lambda: sc.validate_with_pinned_vllm(
            compiled, engine_python=stand_in.path, **kw
        )

    stand_in, action = run("noise\n" + json.dumps(good_probe(compiled)) + "\n")
    polluted = {
        "SENTRY_DSN": "https://key@sentry.example/1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317",
        "OTEL_SDK_DISABLED": "false",
        "HTTPS_PROXY": "http://proxy:3128",
        "http_proxy": "http://proxy:3128",
        "NO_PROXY": "*",
        "VLLM_API_KEY": "sk-parent",
        "VLLM_ALLOW_RUNTIME_LORA_UPDATING": "1",
        "VLLM_USAGE_STATS_SERVER": "https://stats.example",
        "HF_TOKEN": "hf_parent",
    }
    saved = {k: os.environ.get(k) for k in polluted}
    os.environ.update(polluted)
    try:
        result = action()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert isinstance(result, sc.PinnedParserResult)
    check("parser result version", result.vllm_version == "0.34.0")
    check("parser result setuptools", result.setuptools_version == "84.2.1")
    check("parser result namespace", dict(result.namespace) == dict(compiled.expected_namespace))
    check("parser result engine", dict(result.engine) == dict(compiled.expected_engine))
    check("parser result switches", result.switches["VLLM_NO_USAGE_STATS"] is True)
    seen = stand_in.seen()
    check(
        "probe invoked isolated with the probe script", seen["argv"] == ["-I", str(sc.PROBE_SCRIPT)]
    )
    check(
        "probe script exists",
        sc.PROBE_SCRIPT.is_file() and sc.PROBE_SCRIPT.name == "engine_parser_probe.py",
    )
    payload = json.loads(seen["stdin"])
    check("probe receives the compiled argv", payload["argv"] == list(compiled.argv))
    check("probe namespace keys", payload["namespace_keys"] == sorted(compiled.expected_namespace))
    check("probe engine keys", payload["engine_keys"] == sorted(compiled.expected_engine))
    env = seen["env"]
    home = env.get("HOME", "")
    check(
        "probe env is clean (only compiled + HOME/PATH/target device)",
        set(env) - {"PWD", "SHLVL", "_", "LC_CTYPE"}
        == {*sc.ENGINE_ENVIRONMENT, "HOME", "PATH", "VLLM_TARGET_DEVICE"},
    )
    check("probe env values", all(env[k] == v for k, v in sc.ENGINE_ENVIRONMENT.items()))
    check("probe target device is cpu (parse only)", env["VLLM_TARGET_DEVICE"] == "cpu")
    check("probe PATH", env["PATH"] == "/usr/bin:/bin")
    check(
        "probe HOME is a fresh temp dir, removed afterwards",
        "vllm-probe-" in home and not Path(home).exists(),
    )
    check("probe cwd is its HOME", seen["cwd"] == home)
    check("no API key handed to the parser probe", "VLLM_API_KEY" not in env)
    for name in sorted(env):
        check(
            f"probe env {name}: no Sentry/OpenTelemetry/proxy/token variable",
            not name.upper().startswith(("SENTRY", "OTEL", "HF_TOKEN"))
            and "PROXY" not in name.upper(),
        )
    check(
        "probe runtime LoRA updating stays off despite the parent",
        env["VLLM_ALLOW_RUNTIME_LORA_UPDATING"] == "0",
    )
    for name in compiled.environment:
        check(f"compiled env {name}: allow-listed", name in sc.ENGINE_ENVIRONMENT)
    check(
        "compiled env sets the three tracking switches",
        all(
            compiled.environment[k] == "1"
            for k in ("VLLM_NO_USAGE_STATS", "DO_NOT_TRACK", "VLLM_DO_NOT_TRACK")
        ),
    )
    check("parser result installed identity", result.record_sha256 == QUALIFIED_RECORD)
    check(
        "qualified wheel table",
        dict(sc.QUALIFIED_VLLM_WHEELS) == {WHEEL_SHA: ("0.34.0", QUALIFIED_RECORD)},
    )
    check("lock wheel is the qualified wheel", sc.verify_engine_lock()["wheel_sha256"] == WHEEL_SHA)

    check(
        "default engine python is the engine venv",
        sc.ENGINE_PYTHON == ROOT / "workers/deploy/vllm_engine/.venv/bin/python",
    )
    other_lock = fx.base / "other-wheel.lock"
    other_lock.write_text(sc.ENGINE_LOCK_PATH.read_text().replace(WHEEL_SHA, "a" * 64))
    refused(
        "locked wheel not qualified",
        lambda: sc.validate_with_pinned_vllm(
            compiled, engine_python=stand_in.path, lock_path=other_lock
        ),
        "component_lock_mismatch",
        "locked_wheel_not_qualified",
    )
    refused(
        "lock unreadable before any run",
        lambda: sc.validate_with_pinned_vllm(
            compiled, engine_python=stand_in.path, lock_path=fx.base / "none.lock"
        ),
        "component_lock_mismatch",
        "engine_lock_unreadable",
    )
    refused(
        "engine not installed",
        lambda: sc.validate_with_pinned_vllm(compiled, engine_python=fx.base / "nope" / "python"),
        "vllm_engine_not_installed",
        "pinned_engine_environment_absent",
    )
    exc = refused(
        "engine not installed is blocked",
        lambda: sc.validate_with_pinned_vllm(compiled, engine_python=fx.base / "nope"),
        "vllm_engine_not_installed",
    )
    check("not installed state blocked", exc is not None and exc.state == "blocked")
    not_exec = fx.base / "not-executable"
    not_exec.write_text("x")
    exc = refused(
        "engine not runnable",
        lambda: sc.validate_with_pinned_vllm(compiled, engine_python=not_exec),
        "vllm_engine_not_installed",
        "pinned_engine_did_not_run",
    )
    check("not runnable state blocked", exc is not None and exc.state == "blocked")
    _, slow = run(json.dumps(good_probe(compiled)), stand_in={"sleep": 5.0}, timeout=0.5)
    exc = refused("engine timeout", slow, "vllm_engine_not_installed", "pinned_engine_did_not_run")
    check("timeout state blocked", exc is not None and exc.state == "blocked")
    exc = refused("failed state default", run("")[1], "vllm_config_rejected")
    check("rejection state failed", exc is not None and exc.state == "failed")

    for label, stdout, reason in (
        ("no output", "", "parser_probe_produced_no_result"),
        ("no JSON line", "warning only\n", "parser_probe_produced_no_result"),
        ("broken JSON", "{not json\n", "parser_probe_produced_no_result"),
        ("JSON array only", "[1]\n", "parser_probe_produced_no_result"),
    ):
        refused(label, run(stdout)[1], "vllm_config_rejected", reason)
    check(
        "last JSON line wins",
        isinstance(
            run(json.dumps({"ok": False}) + "\n" + json.dumps(good_probe(compiled)) + "\n")[1](),
            sc.PinnedParserResult,
        ),
    )
    for label, over, code, reason in (
        (
            "other release",
            {"vllm_version": "0.33.0"},
            "vllm_version_mismatch",
            "installed_engine_is_not_the_pinned_release",
        ),
        (
            "no release",
            {"vllm_version": None},
            "vllm_version_mismatch",
            "installed_engine_is_not_the_pinned_release",
        ),
        (
            "unpatched setuptools",
            {"setuptools_version": "80.10.2"},
            "vllm_version_mismatch",
            "engine_environment_holds_unpatched_setuptools",
        ),
        (
            "setuptools just below",
            {"setuptools_version": "84.0.9"},
            "vllm_version_mismatch",
            "engine_environment_holds_unpatched_setuptools",
        ),
        (
            "no setuptools",
            {"setuptools_version": None},
            "vllm_version_mismatch",
            "engine_environment_holds_unpatched_setuptools",
        ),
        (
            "installed content differs",
            {"installed": {"record_sha256": "0" * 64, "files_intact": True}},
            "vllm_version_mismatch",
            "installed_engine_is_not_the_locked_wheel",
        ),
        (
            "installed file altered",
            {"installed": {"record_sha256": QUALIFIED_RECORD, "files_intact": False}},
            "vllm_version_mismatch",
            "installed_engine_is_not_the_locked_wheel",
        ),
        (
            "installed identity missing",
            {"installed": None},
            "vllm_version_mismatch",
            "installed_engine_is_not_the_locked_wheel",
        ),
        (
            "parser refused",
            {"ok": False, "error": "SystemExit"},
            "vllm_config_rejected",
            "pinned_parser_refused_the_configuration",
        ),
        (
            "ok not boolean",
            {"ok": "true"},
            "vllm_config_rejected",
            "pinned_parser_refused_the_configuration",
        ),
        (
            "usage stats on",
            {"switches": {**good_probe(compiled)["switches"], "VLLM_NO_USAGE_STATS": False}},
            "vllm_config_drifted",
            "engine_switch_not_in_required_state",
        ),
        (
            "runtime lora on",
            {
                "switches": {
                    **good_probe(compiled)["switches"],
                    "VLLM_ALLOW_RUNTIME_LORA_UPDATING": True,
                }
            },
            "vllm_config_drifted",
            "engine_switch_not_in_required_state",
        ),
        (
            "switches missing",
            {"switches": None},
            "vllm_config_drifted",
            "engine_switch_not_in_required_state",
        ),
        (
            "namespace drift",
            {"namespace": {**dict(compiled.expected_namespace), "trust_remote_code": True}},
            "vllm_config_drifted",
            "parser_changed_an_emitted_value",
        ),
        (
            "namespace extra key",
            {"namespace": {**dict(compiled.expected_namespace), "x": 1}},
            "vllm_config_drifted",
            "parser_changed_an_emitted_value",
        ),
        (
            "engine drift",
            {"engine": {**dict(compiled.expected_engine), "max_lora_rank": 16}},
            "vllm_config_drifted",
            "engine_arguments_changed_an_emitted_value",
        ),
    ):
        refused(label, run(json.dumps(good_probe(compiled, **over)))[1], code, reason)
    refused(
        "nonzero exit",
        run(json.dumps(good_probe(compiled)), code=1)[1],
        "vllm_config_rejected",
        "pinned_parser_refused_the_configuration",
    )
    check(
        "setuptools exactly 84.1.0 accepted",
        isinstance(
            run(json.dumps(good_probe(compiled, setuptools_version="84.1.0")))[1](),
            sc.PinnedParserResult,
        ),
    )
    check(
        "setuptools 85 accepted",
        isinstance(
            run(json.dumps(good_probe(compiled, setuptools_version="85.0")))[1](),
            sc.PinnedParserResult,
        ),
    )


# -- the probe module, against stub vllm modules ---------------------------------------------------


def probe_suite() -> None:
    class LoRA:
        def __init__(self, name: str, path: str) -> None:
            self.name, self.path = name, path

    check(
        "plain scalars",
        [probe._plain(v) for v in (None, True, 3, 0.5, "s")] == [None, True, 3, 0.5, "s"],
    )
    check(
        "plain containers",
        probe._plain({"b": (1, [LoRA("a", "/p")]), "a": {}}) == {"a": {}, "b": [1, [["a", "/p"]]]},
    )
    check("plain dict ordering", list(probe._plain({"b": 1, "a": 2})) == ["a", "b"])
    check("plain dict keys stringified", probe._plain({1: 2}) == {"1": 2})
    check("plain other objects", probe._plain(object).startswith("<class"))
    check(
        "plain object with name only",
        probe._plain(types.SimpleNamespace(name="n")).startswith("namespace("),
    )

    parsed: dict[str, Any] = {}

    class Parser:
        def parse_args(self, argv: list[str]) -> types.SimpleNamespace:
            if "--bad" in argv:
                raise SystemExit(2)
            parsed["argv"] = argv
            return types.SimpleNamespace(model="/m", lora_modules=[LoRA("t", "/a")], port=8100)

    class EngineArgs:
        @staticmethod
        def from_cli_args(args: types.SimpleNamespace) -> types.SimpleNamespace:
            return types.SimpleNamespace(model=args.model, max_loras=1)

    def make_arg_parser(parser: object) -> Parser:
        parsed["base"] = parser
        return Parser()

    class Flexible:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

    validated: list[object] = []
    plugin_groups: list[str] = []

    def load_plugins_by_group(group: str) -> dict[str, object]:
        plugin_groups.append(group)
        return {}

    stubs = {
        "vllm": types.ModuleType("vllm"),
        "vllm.envs": types.SimpleNamespace(
            VLLM_NO_USAGE_STATS=1,
            VLLM_DO_NOT_TRACK=True,
            VLLM_ALLOW_RUNTIME_LORA_UPDATING=0,
            VLLM_SERVER_DEV_MODE="",
        ),
        "vllm.engine.arg_utils": types.SimpleNamespace(AsyncEngineArgs=EngineArgs),
        "vllm.entrypoints.common.cli_args": types.SimpleNamespace(
            make_arg_parser=make_arg_parser, validate_parsed_serve_args=validated.append
        ),
        "vllm.utils.argparse_utils": types.SimpleNamespace(FlexibleArgumentParser=Flexible),
        "vllm.plugins": types.SimpleNamespace(load_plugins_by_group=load_plugins_by_group),
    }
    versions = {"vllm": "0.34.0", "setuptools": "84.2.1"}

    class Dist:
        """A stand-in installed distribution over real files (isolated unit test)."""

        def __init__(self, root: Path, record: str | None) -> None:
            self.root, self.record = root, record

        def read_text(self, name: str) -> str | None:
            return self.record if name == "RECORD" else None

        def locate_file(self, path: str) -> Path:
            return self.root / path

    def b64(data: bytes) -> str:
        return (
            "sha256="
            + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        )

    site = Path(tempfile.mkdtemp(prefix="ftf-1003-probe-"))
    (site / "vllm").mkdir()
    (site / "vllm" / "a.py").write_bytes(b"A = 1\n")
    (site / "vllm" / "b.so").write_bytes(b"\x7fELF")
    elf, source = b"\x7fELF", b"A = 1\n"
    rows = [
        f"vllm/b.so,{b64(elf)},4",
        f"vllm/a.py,{b64(source)},6",
        "vllm-0.34.0.dist-info/RECORD,,",
        "vllm/__pycache__/a.cpython-312.pyc,,",
        f"other/x.py,{b64(b'x')},1",
        "",
    ]
    record = "\n".join(rows)
    listing = "\n".join(sorted(r.rsplit(",", 1)[0] for r in rows[:2]))
    dist = Dist(site, record)
    identity = probe.installed_identity(dist)  # type: ignore[arg-type]
    check(
        "installed identity digest",
        identity
        == {"record_sha256": hashlib.sha256(listing.encode()).hexdigest(), "files_intact": True},
    )
    (site / "vllm" / "a.py").write_bytes(b"A = 2\n")
    check("altered file detected", probe.installed_identity(dist)["files_intact"] is False)  # type: ignore[arg-type]
    (site / "vllm" / "a.py").write_bytes(b"A = 1\n")
    (site / "vllm" / "b.so").write_bytes(b"\x7fELG")
    check("altered first file detected", probe.installed_identity(dist)["files_intact"] is False)  # type: ignore[arg-type]
    (site / "vllm" / "b.so").write_bytes(b"\x7fELF")
    check(
        "no package rows is not intact",
        probe.installed_identity(Dist(site, "other/x.py,h,1"))["files_intact"]  # type: ignore[arg-type]
        is False,
    )
    check(
        "no RECORD is not intact",
        probe.installed_identity(Dist(site, None))["files_intact"]  # type: ignore[arg-type]
        is False,
    )
    installed = probe.installed_identity(dist)  # type: ignore[arg-type]

    def run(request: dict[str, Any], missing: str | None = None) -> tuple[int, dict[str, Any]]:
        saved_modules = {k: sys.modules.get(k) for k in stubs}
        saved_stdin, saved_stdout, saved_version = sys.stdin, sys.stdout, probe.metadata.version
        saved_distribution = probe.metadata.distribution

        def version(name: str) -> str:
            if name == missing:
                raise probe.metadata.PackageNotFoundError(name)
            return versions[name]

        try:
            sys.modules.update(stubs)  # type: ignore[arg-type]
            sys.modules["vllm"].envs = stubs["vllm.envs"]  # type: ignore[attr-defined]
            probe.metadata.version = version  # type: ignore[assignment]
            probe.metadata.distribution = lambda name: dist  # type: ignore[assignment,return-value]
            sys.stdin, sys.stdout = io.StringIO(json.dumps(request)), io.StringIO()
            code = probe.main()
            out = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = saved_stdin, saved_stdout
            probe.metadata.version = saved_version
            probe.metadata.distribution = saved_distribution
            for k, v in saved_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        check(
            "probe output is one JSON line after a newline",
            out.startswith("\n") and out.endswith("\n") and out.count("\n") == 2,
        )
        return code, json.loads(out.strip())

    request = {
        "argv": ["--model", "/m"],
        "namespace_keys": ["model", "lora_modules", "gone"],
        "engine_keys": ["model", "max_loras", "absent"],
    }
    code, out = run(request)
    check("probe exit 0", code == 0)
    check(
        "probe full result",
        out
        == {
            "ok": True,
            "vllm_version": "0.34.0",
            "setuptools_version": "84.2.1",
            "installed": installed,
            "namespace": {"model": "/m", "lora_modules": [["t", "/a"]], "gone": "<absent>"},
            "engine": {"model": "/m", "max_loras": 1, "absent": "<absent>"},
            "switches": {
                "VLLM_NO_USAGE_STATS": True,
                "VLLM_DO_NOT_TRACK": True,
                "VLLM_ALLOW_RUNTIME_LORA_UPDATING": False,
                "VLLM_SERVER_DEV_MODE": False,
                "general_plugins_loaded": 0,
            },
        },
    )
    check("probe asks vLLM for its general plugins", plugin_groups == ["vllm.general_plugins"])
    check("probe parses exactly the argv", parsed["argv"] == ["--model", "/m"])
    check(
        "probe parser does not exit on error",
        parsed["base"].kw == {"prog": "vllm serve", "exit_on_error": False},
    )
    check("probe runs vLLM's pre-load checks", len(validated) == 1)
    code, out = run({**request, "argv": ["--bad"]})
    check(
        "probe refusal",
        code == 0
        and out
        == {
            "ok": False,
            "vllm_version": "0.34.0",
            "setuptools_version": "84.2.1",
            "installed": installed,
            "error": "SystemExit",
        },
    )
    code, out = run(request, missing="vllm")
    check("probe without vllm", out == {"ok": False, "error": "PackageNotFoundError"})
    check("probe module guarded main", 'if __name__ == "__main__":' in sc.PROBE_SCRIPT.read_text())


# -- the engine pin ------------------------------------------------------------------------------


def lock_suite(fx: Fixture) -> None:
    facts = sc.verify_engine_lock()
    check("lock pins the release", facts["package_version"] == "0.34.0")
    check("lock wheel digest", re.fullmatch(r"[0-9a-f]{64}", facts["wheel_sha256"]) is not None)
    deps = facts["dependencies"]
    check(
        "lock dependencies sorted and exclude vllm",
        deps == sorted(deps) and not any(d.startswith("vllm==") for d in deps),
    )
    check("lock dependencies include torch", any(d.startswith("torch==") for d in deps))
    check("patched setuptools in lock", "setuptools==84.2.1" in deps)
    check("no unpatched setuptools", not any(d.startswith("setuptools==80.") for d in deps))
    entry = sc.build_vllm_lock_entry(facts)
    schema = load_json(COMPONENT_LOCK_SCHEMA_PATH)
    lock_schema = {**schema["$defs"]["componentVersionLock"], "$defs": schema["$defs"]}
    errors = validate_instance(entry, lock_schema)
    check(f"lock entry matches componentVersionLock schema: {errors}", errors == [])
    check("lock entry key", entry["component_key"] == "vllm")
    check("lock entry version", entry["package_version"] == "0.34.0")
    check("lock entry image digest", entry["image_digest"] == "sha256:" + facts["wheel_sha256"])
    check("lock entry dependencies", entry["dependencies"] == deps)
    check("lock entry pending", entry["qualification_status"] == "pending")
    check(
        "lock entry api",
        entry["supported_api_versions"] == ["openai/v1/models", "openai/v1/chat/completions"],
    )
    check(
        "lock entry license",
        entry["source_license_evidence"].startswith("Apache-2.0 https://")
        and "v0.34.0" in entry["source_license_evidence"],
    )
    policy = {
        "environment": dict(sc.ENGINE_ENVIRONMENT),
        "allowed_options": sorted(sc._ARG_CHECKS),
        "flags": sorted(sc._FLAGS),
        "required_flags": sorted(sc._REQUIRED_FLAGS),
    }
    digest = hashlib.sha256(
        json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    check("lock entry configuration digest", entry["configuration_digest"] == "sha256:" + digest)

    text = sc.ENGINE_LOCK_PATH.read_text()

    def tampered(edit: Callable[[str], str]) -> Path:
        path = fx.base / f"lock-{len(list(fx.base.glob('lock-*')))}.toml"
        path.write_text(edit(text))
        return path

    refused(
        "lock unreadable",
        lambda: sc.verify_engine_lock(fx.base / "none.lock"),
        "component_lock_mismatch",
        "engine_lock_unreadable",
    )
    refused(
        "lock not TOML",
        lambda: sc.verify_engine_lock(tampered(lambda t: "[[x")),
        "component_lock_mismatch",
        "engine_lock_unreadable",
    )
    refused(
        "lock other release",
        lambda: sc.verify_engine_lock(
            tampered(
                lambda t: t.replace(
                    'name = "vllm"\nversion = "0.34.0"', 'name = "vllm"\nversion = "0.33.0"'
                )
            )
        ),
        "component_lock_mismatch",
        "engine_lock_does_not_pin_the_release",
    )
    refused(
        "lock without vllm",
        lambda: sc.verify_engine_lock(
            tampered(lambda t: t.replace('name = "vllm"', 'name = "vllm-other"'))
        ),
        "component_lock_mismatch",
        "engine_lock_does_not_pin_the_release",
    )
    vllm_block = text[text.index('[[package]]\nname = "vllm"\n') :]
    vllm_block = (
        vllm_block[: vllm_block.index("\n[[package]]", 1) + 1]
        if "\n[[package]]" in vllm_block[1:]
        else vllm_block
    )
    refused(
        "lock with two vllm",
        lambda: sc.verify_engine_lock(tampered(lambda t: t + "\n" + vllm_block)),
        "component_lock_mismatch",
        "engine_lock_does_not_pin_the_release",
    )
    refused(
        "lock without x86 wheel",
        lambda: sc.verify_engine_lock(
            tampered(
                lambda t: t.replace(vllm_block, re.sub(r"x86_64\.whl", "aarch64.whl", vllm_block))
            )
        ),
        "component_lock_mismatch",
        "engine_wheel_not_pinned_by_digest",
    )
    refused(
        "lock wheel without digest",
        lambda: sc.verify_engine_lock(
            tampered(
                lambda t: t.replace(
                    vllm_block,
                    re.sub(r'hash = "sha256:[0-9a-f]{64}"', 'hash = "md5:00"', vllm_block),
                )
            )
        ),
        "component_lock_mismatch",
        "engine_wheel_not_pinned_by_digest",
    )
    refused(
        "lock unpatched setuptools",
        lambda: sc.verify_engine_lock(
            tampered(
                lambda t: t.replace(
                    'name = "setuptools"\nversion = "84.2.1"',
                    'name = "setuptools"\nversion = "80.10.2"',
                )
            )
        ),
        "component_lock_mismatch",
        "engine_lock_holds_unpatched_setuptools",
    )
    refused(
        "lock without setuptools",
        lambda: sc.verify_engine_lock(
            tampered(lambda t: t.replace('name = "setuptools"', 'name = "setuptools-gone"'))
        ),
        "component_lock_mismatch",
        "engine_lock_holds_unpatched_setuptools",
    )
    check(
        "setuptools 84.1.0 accepted",
        sc.verify_engine_lock(
            tampered(
                lambda t: t.replace(
                    'name = "setuptools"\nversion = "84.2.1"',
                    'name = "setuptools"\nversion = "84.1.0"',
                )
            )
        )["package_version"]
        == "0.34.0",
    )

    # the default workspace environment never sees the engine
    root_lock = (ROOT / "uv.lock").read_text()
    check("root lock holds no vllm", 'name = "vllm"' not in root_lock)
    root_project = (ROOT / "pyproject.toml").read_text()
    check(
        "root workspace excludes the engine project",
        'exclude = ["workers/deploy/vllm_engine"]' in root_project,
    )
    engine_project = (ROOT / "workers/deploy/vllm_engine/pyproject.toml").read_text()
    check("engine project pins exactly", 'dependencies = ["vllm==0.34.0"]' in engine_project)
    check(
        "engine project overrides setuptools",
        'override-dependencies = ["setuptools>=84.1.0"]' in engine_project,
    )
    check(
        "adapter never imports vllm",
        "import vllm" not in Path(sc.__file__).read_text()
        and "from vllm" not in Path(sc.__file__).read_text(),
    )

    # control-plane condition 1: the default environment never holds the engine
    root_names = {p["name"] for p in tomllib.loads(root_lock)["package"]}
    vllm_only = {
        "vllm", "flashinfer-python", "xgrammar", "llguidance", "outlines-core",
        "lm-format-enforcer", "compressed-tensors", "depyf", "tilelang", "quack-kernels",
        "humming-kernels", "tokenspeed-mla", "tokenspeed-triton", "pynvvideocodec",
        "nvidia-cutlass-dsl", "apache-tvm-ffi", "fastsafetensors", "instanttensor",
        "model-hosting-container-standards", "oss-harmony", "sentry-sdk",
        "opentelemetry-exporter-otlp", "torchaudio", "torchvision", "torchcodec",
    }  # fmt: skip
    check(
        f"root lock holds no vLLM-only package: {sorted(root_names & vllm_only)}",
        not root_names & vllm_only,
    )
    check(
        "vllm is not importable in the default environment",
        importlib.util.find_spec("vllm") is None,
    )

    # control-plane condition 2: the OSV dependency scan reads both locks
    sys.path.insert(0, str(ROOT / "tests" / "security"))
    import dependency_scanning as scan

    check("scan covers the engine lock", sc.ENGINE_LOCK_PATH in scan.UV_LOCK_PATHS)
    check("scan covers the workspace lock", ROOT / "uv.lock" in scan.UV_LOCK_PATHS)
    scanned = {(d.name, d.version) for d in scan.pinned_python_dependencies()}
    check("scan reads vllm 0.34.0", ("vllm", "0.34.0") in scanned)
    check("scan reads the patched setuptools", ("setuptools", "84.2.1") in scanned)
    check(
        "scan still reads the workspace lock",
        (
            "sqlalchemy",
            next(
                p["version"]
                for p in tomllib.loads(root_lock)["package"]
                if p["name"] == "sqlalchemy"
            ),
        )
        in scanned,
    )
    pairs = [(d.name, d.version) for d in scan.pinned_python_dependencies()]
    check("scan lists each pin once", len(pairs) == len(set(pairs)))


def main() -> None:
    os.environ.pop("VLLM_API_KEY", None)
    fx = Fixture()
    try:
        acceptance_suite(fx)
        refusal_suite(fx)
        guard_suite(fx)
        parser_suite(fx)
        probe_suite()
        lock_suite(fx)
    finally:
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
