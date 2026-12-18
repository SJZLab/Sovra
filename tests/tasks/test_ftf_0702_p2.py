#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,no-untyped-def,assignment,misc,return-value,list-item,unused-ignore,operator,call-overload,func-returns-value"
# ruff: noqa: E501
"""FTF-0702-P2 CPU proof: the AUTO inputs are derived from verified bytes and recorded, and the
production provider is wired (the live PostgreSQL 16 proof is
tests/integration/test_ftf_0702_p2_auto_inputs.py).

V  verify without a job: `verify_base_artifact` runs the FTF-0706 record, digest, listing, file and
   header checks for an approved artifact no job names yet (a not-ready, re-digested or
   remote-code artifact still refuses, with nothing left on disk).
M  model facts (`model_facts.v1`) from a real llama-layout artifact served by the FTF-0706 versioned
   bucket double: family = `model_type`; parameter count = the sum of the real tensor shapes;
   context limit = `max_position_embeddings`; LoRA + QLoRA + nf4 when every rule-table target
   module is a 2-D unquantized weight; LoRA only for quantized (I8) targets; nothing for a missing
   target, another architecture or an unknown family; the tokenizer identity and every source file
   sha256 are the verified manifest's.
N  refusals, never defaults: no / bool / zero context limit; a family the config does not name; a
   config.json or tokenizer file changed on disk after verification; no chat template.
T  the analysis tokenizer is the FTF-0510 exact backend pinned to the verified digests.
H  the FTF-0705 result round-trips exactly through its stored form (SUPPORTED and BLOCKED); a
   malformed stored profile is refused.
S  store-level shape checks: facts whose source digest does not recompute are refused before any
   database call; the store and provider never name a GPU-probe module (FTF-0803 D18).
C  worker CLI: `record-auto-inputs` and `validate-environment --record-organization-id` refuse a
   usage error (exit 2) before any probe or database call.
W  wiring: `RecordedAutoInputs` is the store's production provider, the router's default is None,
   the recorders have live callers, and the migration's tables pass data_exposure_check.
F  faults, each turned RED by the predicate that guards it: parameter count from config instead of
   shapes; facts from unverified bytes; context limit defaulted; QLoRA offered for quantized
   weights; a provider default that is not the recorded one.

Run as CI does: `uv run python3 tests/tasks/test_ftf_0702_p2.py`.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0706 as t6  # noqa: E402  (the FTF-0706 versioned bucket double)
from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from workers.training import auto_input_derivation as deriv  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training.auto_config_rule_table import RULE_TABLE  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    BlockedEnvironment,
    GpuDevice,
    ProbeOutcome,
    SupportedNvidiaProfile,
)

from app.training import auto_inputs_store as inputs_store  # noqa: E402

CID = "FTF-0702-P2"
FAILURES: list[str] = []
CHECKS = [0]
DERIVATION_PATH = ROOT / "workers" / "training" / "auto_input_derivation.py"
STORE_PATH = ROOT / "apps" / "api" / "app" / "training" / "auto_inputs_store.py"
MODULES = RULE_TABLE["target_modules"]["by_family"]["llama"]
CONTEXT = 4096
CHAT_TEMPLATE = (
    "{% for m in messages %}{{ m['role'] }} : {{ m['content'] }}\n{% endfor %}"
    "{% if add_generation_prompt %}assistant : {% endif %}"
)


def check(part: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}-{part}] {description}")


# -- a small real llama-layout base artifact --------------------------------------------------

_DTYPE_BYTES = {"BF16": 2, "F16": 2, "F32": 4, "I8": 1}


def safetensors_file(tensors: list[tuple[str, str, tuple[int, ...]]]) -> bytes:
    """A real safetensors file: header + zero-filled data covering every tensor exactly."""
    header: dict[str, Any] = {}
    offset = 0
    for name, dtype, shape in tensors:
        size = _DTYPE_BYTES[dtype]
        for dim in shape:
            size *= dim
        header[name] = {
            "dtype": dtype,
            "shape": list(shape),
            "data_offsets": [offset, offset + size],
        }
        offset += size
    raw = json.dumps(header).encode("utf-8")
    raw += b" " * (-len(raw) % 8)
    return struct.pack("<Q", len(raw)) + raw + bytes(offset)


def llama_tensors(
    dtype: str = "BF16", *, drop: str | None = None
) -> list[tuple[str, str, tuple[int, ...]]]:
    tensors: list[tuple[str, str, tuple[int, ...]]] = [("model.embed_tokens.weight", "F32", (8, 4))]
    for module in MODULES:
        if module == drop:
            continue
        group = "self_attn" if module.endswith(("q_proj", "k_proj", "v_proj", "o_proj")) else "mlp"
        tensors.append((f"model.layers.0.{group}.{module}.weight", dtype, (4, 4)))
    tensors.append(("model.norm.weight", "F32", (4,)))
    return tensors


def param_count(tensors: list[tuple[str, str, tuple[int, ...]]]) -> int:
    total = 0
    for _name, _dtype, shape in tensors:
        n = 1
        for dim in shape:
            n *= dim
        total += n
    return total


def config_json(**over: Any) -> bytes:
    doc: dict[str, Any] = {
        "model_type": "llama",
        "architectures": ["LlamaForCausalLM"],
        "hidden_size": 4,
        "num_hidden_layers": 1,
        "vocab_size": 8,
        "torch_dtype": "bfloat16",
        "max_position_embeddings": CONTEXT,
    }
    doc.update(over)
    return json.dumps({k: v for k, v in doc.items() if v is not ...}).encode("utf-8")


def tokenizer_config_json(**over: Any) -> bytes:
    doc: dict[str, Any] = {
        "bos_token": "<s>",
        "eos_token": "</s>",
        "unk_token": "[UNK]",
        "chat_template": CHAT_TEMPLATE,
    }
    doc.update(over)
    return json.dumps({k: v for k, v in doc.items() if v is not ...}).encode("utf-8")


def llama_files(
    tensors: list[tuple[str, str, tuple[int, ...]]] | None = None, **config_over: Any
) -> dict[str, bytes]:
    return {
        "config.json": config_json(**config_over),
        "tokenizer.json": t6.tokenizer_json(),
        "tokenizer_config.json": tokenizer_config_json(),
        "model.safetensors": safetensors_file(llama_tensors() if tensors is None else tensors),
    }


def build(files: dict[str, bytes] | None = None, **artifact_over: Any) -> t6.Case:
    return t6.build_case(llama_files() if files is None else files, artifact_over=artifact_over)


def verify(case: t6.Case, directory: Path | None = None) -> bal.LoadedBaseArtifact:
    target = directory or Path(tempfile.mkdtemp(prefix="ftf0702p2-")) / "base"
    return bal.verify_base_artifact(
        case.artifact, connection=t6.CONNECTION, directory=target, fetch=case.store.fetch
    )


def code_of(fn: Callable[[], Any]) -> str | None:
    try:
        fn()
    except (bal.BaseArtifactLoadError, deriv.AutoInputDerivationError) as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def load_copy(path: Path, name: str, patches: list[tuple[str, str]]) -> ModuleType:
    """A module copy with each `old` replaced (exactly once) by `new`."""
    source = path.read_text(encoding="utf-8")
    for old, new in patches:
        if source.count(old) != 1:
            raise AssertionError(f"patch text occurs {source.count(old)} times: {old!r}")
        source = source.replace(old, new)
    tmp = Path(tempfile.mkdtemp(prefix="ftf0702p2_")) / f"{name}.py"
    tmp.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, tmp)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------------------------
# V: verification without a job
# ---------------------------------------------------------------------------------------------


def verify_suite() -> None:
    case = build()
    loaded = verify(case)
    check(
        "V",
        "an approved artifact no job names verifies",
        loaded.artifact_id == str(case.artifact.id),
    )
    check(
        "V",
        "the verified digest is the record's",
        loaded.weights_digest == case.artifact.weights_digest,
    )
    for label, over, code in (
        ("not ready", {"status": "registered"}, "artifact_not_approved"),
        ("license not accepted", {"license_accepted_at": None}, "license_not_accepted"),
        ("no digest", {"weights_digest": None}, "digest_unknown"),
        ("remote code allowed", {"trust_remote_code_allowed": True}, "remote_code_not_allowed"),
        ("not private_s3", {"_source_type": "huggingface"}, "unsupported_source_type"),
    ):
        late = {k[1:]: v for k, v in over.items() if k.startswith("_")}
        bad = build(**{k: v for k, v in over.items() if not k.startswith("_")})
        for key, value in late.items():
            # set after construction: the record validator refuses the combination up front
            object.__setattr__(bad.artifact, key, value)
        target = Path(tempfile.mkdtemp(prefix="ftf0702p2-")) / "base"
        got = code_of(lambda bad=bad, target=target: verify(bad, target))
        check("V", f"{label}: refused {code} (got {got})", got == code)
        check("V", f"{label}: nothing left on disk", not target.exists())
    other = build()
    other.artifact.weights_digest = "sha256:" + "0" * 64
    got = code_of(lambda: verify(other))
    check(
        "V",
        f"a record digest the manifest does not hash to: digest_mismatch ({got})",
        got == "digest_mismatch",
    )
    sentinel = object()
    seen_policy: list[Any] = []
    real_default, real_load = bal.default_private_s3_resolver_policy, bal._load
    bal.default_private_s3_resolver_policy = lambda: sentinel  # type: ignore[assignment]
    bal._load = lambda *args: seen_policy.append(args[4]) or loaded  # type: ignore[assignment]
    try:
        bal.verify_base_artifact(case.artifact, connection=t6.CONNECTION, directory=Path("x"))
        bal.verify_base_artifact(
            case.artifact,
            connection=t6.CONNECTION,
            directory=Path("x"),
            policy="given",  # type: ignore[arg-type]
        )
    finally:
        bal.default_private_s3_resolver_policy, bal._load = real_default, real_load
    check(
        "V",
        "no policy given: the default private-S3 resolver policy; a given policy is used as is",
        seen_policy == [sentinel, "given"],
    )


# ---------------------------------------------------------------------------------------------
# M: model facts from verified bytes
# ---------------------------------------------------------------------------------------------


def facts_of(files: dict[str, bytes]) -> deriv.DerivedModelFacts:
    return deriv.derive_model_facts(verify(build(files)))


def facts_suite() -> None:
    tensors = llama_tensors()
    files = llama_files(tensors)
    case = build(files)
    loaded = verify(case)
    facts = deriv.derive_model_facts(loaded)
    manifest = {f.path: f.sha256 for f in loaded.files}
    check("M", "family is config.json model_type", facts.model_family == "llama")
    check(
        "M",
        f"parameter count is the sum of the real tensor shapes ({facts.parameter_count} vs {param_count(tensors)})",
        facts.parameter_count == param_count(tensors),
    )
    check("M", "context limit is max_position_embeddings", facts.max_context_tokens == CONTEXT)
    check("M", "bf16 targets: lora + qlora", facts.method_support == ("lora", "qlora"))
    check("M", "bf16 targets: nf4", facts.quantization_support == ("nf4",))
    check(
        "M",
        "LlamaForCausalLM supports gradient checkpointing",
        facts.supports_gradient_checkpointing is True,
    )
    check(
        "M",
        "bound to the artifact id and its approved digest",
        facts.artifact_id == str(case.artifact.id)
        and facts.weights_digest == case.artifact.weights_digest,
    )
    check(
        "M",
        "tokenizer identity is the verified tokenizer.json and the chat template",
        facts.tokenizer_json_sha256 == hashlib.sha256(files["tokenizer.json"]).hexdigest()
        and facts.chat_template_sha256 == hashlib.sha256(CHAT_TEMPLATE.encode()).hexdigest(),
    )
    check(
        "M",
        "source files are every read file with its verified sha256",
        dict(facts.source_files) == {n: manifest[n] for n in files}
        and [p for p, _ in facts.source_files] == sorted(files),
    )
    check(
        "M",
        "source digest recomputes",
        facts.source_files_sha256
        == hashlib.sha256(
            json.dumps([list(p) for p in facts.source_files], separators=(",", ":")).encode()
        ).hexdigest(),
    )
    check("M", "derivation version is model_facts.v1", facts.derivation_version == "model_facts.v1")
    f32 = facts_of(llama_files(llama_tensors("F32")))
    check("M", "f32 targets are unquantized: qlora too", f32.method_support == ("lora", "qlora"))
    i8 = facts_of(llama_files(llama_tensors("I8")))
    check(
        "M",
        "quantized (I8) targets: lora only, no nf4",
        i8.method_support == ("lora",) and i8.quantization_support == (),
    )
    for module in (MODULES[0], MODULES[-1]):
        missing = facts_of(llama_files(llama_tensors(drop=module)))
        check(
            "M",
            f"target {module} absent: no adapter method",
            missing.method_support == () and missing.quantization_support == (),
        )
    flat = [(n, d, (16,) if "q_proj" in n else s) for n, d, s in llama_tensors()]
    one_d = facts_of(llama_files(flat))
    check("M", "a 1-D target weight: no adapter method", one_d.method_support == ())
    other_arch = facts_of(llama_files(architectures=["MistralForCausalLM"]))
    check(
        "M",
        "another architecture for the family: nothing supported",
        other_arch.method_support == () and other_arch.supports_gradient_checkpointing is False,
    )
    two_arch = facts_of(llama_files(architectures=["LlamaForCausalLM", "LlamaModel"]))
    check("M", "an ambiguous architecture list: nothing supported", two_arch.method_support == ())
    unknown = facts_of(llama_files(model_type="phi", architectures=["PhiForCausalLM"]))
    check(
        "M",
        "a family outside the rule table: recorded as is, nothing supported",
        unknown.model_family == "phi" and unknown.method_support == (),
    )
    capital = facts_of(llama_files(model_type="Llama"))
    check(
        "M",
        "the family is recorded exactly as config.json writes it (no case folding)",
        capital.model_family == "Llama" and capital.method_support == (),
    )
    mistral = facts_of(llama_files(model_type="mistral", architectures=["MistralForCausalLM"]))
    check(
        "M",
        "mistral with its own class: lora + qlora",
        mistral.model_family == "mistral" and mistral.method_support == ("lora", "qlora"),
    )
    again = deriv.derive_model_facts(verify(build(files)))
    check(
        "M",
        "deterministic: the same files give the same facts (modulo the artifact record)",
        {k: v for k, v in again.__dict__.items() if k not in {"artifact_id", "weights_digest"}}
        == {k: v for k, v in facts.__dict__.items() if k not in {"artifact_id", "weights_digest"}},
    )


# ---------------------------------------------------------------------------------------------
# N: refusals, never defaults
# ---------------------------------------------------------------------------------------------


def refusal_suite() -> None:
    for label, over, code in (
        ("no max_position_embeddings", {"max_position_embeddings": ...}, "context_limit_unknown"),
        (
            "bool max_position_embeddings",
            {"max_position_embeddings": True},
            "context_limit_unknown",
        ),
        ("zero max_position_embeddings", {"max_position_embeddings": 0}, "context_limit_unknown"),
        (
            "max_position_embeddings past int32",
            {"max_position_embeddings": 2**31},
            "context_limit_unknown",
        ),
        (
            "string max_position_embeddings",
            {"max_position_embeddings": "4096"},
            "context_limit_unknown",
        ),
    ):
        got = code_of(lambda over=over: facts_of(llama_files(**over)))
        check("N", f"{label}: {code} ({got})", got == code)
    edge = facts_of(llama_files(max_position_embeddings=2**31 - 1))
    check(
        "N",
        "max_position_embeddings at the int32 limit is accepted",
        edge.max_context_tokens == 2**31 - 1,
    )
    no_template = llama_files()
    no_template["tokenizer_config.json"] = tokenizer_config_json(chat_template=...)
    got = code_of(lambda: facts_of(no_template))
    check("N", f"no chat template: chat_template_missing ({got})", got == "chat_template_missing")
    for name in ("config.json", "tokenizer_config.json", "tokenizer.json"):
        loaded = verify(build())
        path = Path(loaded.directory) / name
        path.write_bytes(path.read_bytes() + b" ")
        got = code_of(lambda loaded=loaded: deriv.derive_model_facts(loaded))
        check(
            "N",
            f"{name} changed after verification: source_file_changed ({got})",
            got == "source_file_changed",
        )
        got = code_of(lambda loaded=loaded: deriv.analysis_tokenizer(loaded))
        if name != "config.json":
            check(
                "N",
                f"{name} changed: the analysis tokenizer refuses ({got})",
                got == "source_file_changed",
            )
    loaded = verify(build())
    (Path(loaded.directory) / "config.json").unlink()
    got = code_of(lambda: deriv.derive_model_facts(loaded))
    check("N", f"config.json gone: source_file_missing ({got})", got == "source_file_missing")
    got = code_of(lambda: deriv.derive_model_facts("not loaded"))  # type: ignore[arg-type]
    check(
        "N",
        f"not a verified artifact: artifact_not_verified ({got})",
        got == "artifact_not_verified",
    )


# ---------------------------------------------------------------------------------------------
# T: the analysis tokenizer
# ---------------------------------------------------------------------------------------------


def tokenizer_suite() -> None:
    files = llama_files()
    loaded = verify(build(files))
    tok = deriv.analysis_tokenizer(loaded)
    check("T", "the FTF-0510 exact backend", tok.exact is True)
    check(
        "T",
        "pinned to the verified tokenizer.json and template digests",
        tok.tokenizer_json_sha256 == hashlib.sha256(files["tokenizer.json"]).hexdigest()
        and tok.chat_template_sha256 == hashlib.sha256(CHAT_TEMPLATE.encode()).hexdigest(),
    )
    counts = tok.prefix_token_counts(
        [
            {"role": "user", "content": [{"type": "text", "text": "hello world"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "world"}]},
        ]
    )
    check(
        "T",
        f"it measures real token counts ({counts})",
        len(counts) == 2 and 0 < counts[0] < counts[1],
    )


# ---------------------------------------------------------------------------------------------
# H: the FTF-0705 result round-trips
# ---------------------------------------------------------------------------------------------

MIB = 1024 * 1024


def supported_profile(memory_mib: int = 81920, *, bf16: bool = True) -> SupportedNvidiaProfile:
    gpu = GpuDevice(
        index=0,
        name="NVIDIA A100-SXM4-80GB",
        uuid="GPU-11111111-2222-3333-4444-555555555555",
        driver_version="550.54.15",
        memory_total_bytes=memory_mib * MIB,
        memory_free_bytes=memory_mib * MIB - 512 * MIB,
        compute_capability=(8, 0),
    )
    return SupportedNvidiaProfile(
        status="SUPPORTED",
        host_profile="linux",
        in_container=True,
        driver_version="550.54.15",
        cuda_version="12.4",
        torch_version="2.4.0",
        gpus=(gpu,),
        qualified_device_indices=(0,),
        bf16_supported=bf16,
        storage_path="/srv/sovra",
        storage_free_bytes=500 * 1024 * MIB,
        object_store_bucket="sovra-artifacts",
        probes=(ProbeOutcome(probe="nvidia_smi", status="passed", code="ok"),),
    )


def blocked_profile() -> BlockedEnvironment:
    return BlockedEnvironment(
        status="BLOCKED",
        failed_probe="nvidia_smi",
        code="nvidia_smi_missing",
        detail="nvidia-smi is not installed",
        failed_probes=("nvidia_smi",),
        probes=(ProbeOutcome(probe="nvidia_smi", status="failed", code="nvidia_smi_missing"),),
    )


def hardware_suite() -> None:
    for label, value in (("SUPPORTED", supported_profile()), ("BLOCKED", blocked_profile())):
        stored = json.loads(json.dumps(value.to_dict()))
        check(
            "H",
            f"{label} round-trips exactly through its stored JSON",
            deriv.hardware_profile_from_dict(stored) == value,
        )
        check("H", f"{label} is a hardware result", deriv.is_hardware_result(value))
    check(
        "H",
        "a dict is not a hardware result",
        not deriv.is_hardware_result({"status": "SUPPORTED"}),
    )
    for label, edit in (
        ("unknown status", lambda d: d.update(status="MAYBE")),
        ("missing gpus", lambda d: d.pop("gpus")),
        ("probes not a list", lambda d: d.update(probes="x")),
    ):
        data = supported_profile().to_dict()
        edit(data)
        try:
            deriv.hardware_profile_from_dict(data)
            refused = False
        except (KeyError, TypeError, ValueError):
            refused = True
        check("H", f"a malformed stored profile is refused: {label}", refused)


# ---------------------------------------------------------------------------------------------
# S: store-level checks that need no database
# ---------------------------------------------------------------------------------------------


def store_suite() -> None:
    facts = facts_of(llama_files())
    check("S", "derived facts pass the store's shape check", inputs_store._facts_shape_ok(facts))
    check(
        "S",
        "a 64-character family passes",
        inputs_store._facts_shape_ok(
            deriv.DerivedModelFacts(**{**facts.__dict__, "model_family": "f" * 64})
        ),
    )
    for label, over in (
        ("a source digest that does not recompute", {"source_files_sha256": "0" * 64}),
        ("another derivation version", {"derivation_version": "model_facts.v0"}),
        ("a bool parameter count", {"parameter_count": True}),
        ("a bare digest", {"weights_digest": facts.weights_digest[len("sha256:") :]}),
        ("a list method support", {"method_support": ["lora"]}),
        (
            "no source files",
            {"source_files": (), "source_files_sha256": inputs_store._canonical_source_sha(())},
        ),
        ("an empty method name", {"method_support": ("lora", "")}),
        ("another-case derivation version", {"derivation_version": "MODEL_FACTS.V1"}),
        ("a padded derivation version", {"derivation_version": " model_facts.v1"}),
        ("an empty family", {"model_family": ""}),
        ("a zero parameter count", {"parameter_count": 0}),
        ("a zero context limit", {"max_context_tokens": 0}),
        (
            "an upper-case whole-source digest",
            {"source_files_sha256": facts.source_files_sha256.upper()},
        ),
        ("a 65-character family", {"model_family": "f" * 65}),
        (
            "a source file entry that is a list",
            {
                "source_files": (["config.json", "a" * 64],),
                "source_files_sha256": inputs_store._canonical_source_sha(
                    (("config.json", "a" * 64),)
                ),
            },
        ),
        (
            "an upper-case source digest",
            {
                "source_files": (("config.json", "A" * 64),),
                "source_files_sha256": inputs_store._canonical_source_sha(
                    (("config.json", "A" * 64),)
                ),
            },
        ),
    ):
        bad = deriv.DerivedModelFacts(**{**facts.__dict__, **over})
        check(
            "S", f"refused before any database call: {label}", not inputs_store._facts_shape_ok(bad)
        )
    refused = None
    try:
        inputs_store.record_model_facts(
            None,  # type: ignore[arg-type]  # never reached: the shape check refuses first
            None,  # type: ignore[arg-type]
            deriv.DerivedModelFacts(**{**facts.__dict__, "source_files_sha256": "0" * 64}),
            actor=inputs_store.RecordingActor("training-worker", "req-1"),
        )
    except inputs_store.AutoInputsRecordError as exc:
        refused = exc.code
    check(
        "S",
        f"record_model_facts refuses tampered facts: invalid_model_facts ({refused})",
        refused == "invalid_model_facts",
    )
    for name in (
        "apps/api/app/training/auto_inputs_store.py",
        "apps/api/app/training/training_experiment_store.py",
    ):
        text = (ROOT / name).read_text()
        check(
            "S",
            f"{name} names no GPU-probe module (FTF-0803 D18)",
            not any(
                m in text
                for m in (
                    "local_nvidia_provider",
                    "nvidia_environment_validation",
                    "object_store_probe",
                    "workers.training.__main__",
                )
            ),
        )
    check(
        "S",
        "a recorded profile expires after 24 h",
        inputs_store.HARDWARE_PROFILE_TTL.total_seconds() == 86400,
    )


# ---------------------------------------------------------------------------------------------
# D: the store and the production provider on an in-process database (the same code paths the
#    PostgreSQL proof runs; row-level security itself is proven there)
# ---------------------------------------------------------------------------------------------

ORG = uuid.UUID("0eaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
PROJECT = uuid.UUID("0ebbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2")
MANIFEST = uuid.UUID("0ecccccc-cccc-4ccc-8ccc-ccccccccccc3")
FROZEN = "f" * 64
ACTOR = inputs_store.RecordingActor("training-worker", "req-p2")


def _canonical_hash(content: dict[str, Any]) -> str:
    from workers.data.canonical_conversation_normalizer import SCHEMA_VERSION

    body = {"schema_version": SCHEMA_VERSION, **content}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _content(words: int, tag: int) -> dict[str, Any]:
    return {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": " ".join(["hello"] * words)}]},
            {"role": "assistant", "content": [{"type": "text", "text": f"world {tag}"}]},
        ],
        "metadata": {"n": tag},
    }


class DbWorld:
    """SQLite tables of the three ORM classes and the certified reads the store calls, replaced by
    recorded doubles (artifact read, FTF-0519 training read, audit writer)."""

    def __init__(self) -> None:
        import sqlalchemy
        from sqlalchemy.orm import Session

        self.engine = sqlalchemy.create_engine("sqlite://")
        inputs_store.Base.metadata.create_all(
            self.engine,
            tables=[
                inputs_store.AutoModelFactsRow.__table__,
                inputs_store.AutoTokenStatisticsRow.__table__,
                inputs_store.WorkerHardwareProfileRow.__table__,
            ],
        )
        self.session = Session(self.engine)
        self.ctx = SimpleNamespace(organization_id=ORG)
        self.audit: list[dict[str, Any]] = []
        self.orgs: list[uuid.UUID] = []
        self.artifacts: dict[uuid.UUID, Any] = {}
        self.split_error: str | None = None
        self.records: dict[str, dict[str, Any]] = {}
        self.saved = {
            name: getattr(inputs_store, name)
            for name in (
                "execute_tenant_scoped",
                "get_artifact",
                "load_training_split",
                "write_audit_event",
            )
        }

    def __enter__(self) -> DbWorld:
        def scoped(
            session: Any, organization_id: uuid.UUID, statement: Any, params: Any = None
        ) -> Any:
            self.orgs.append(organization_id)
            return session.execute(statement)

        def get_artifact(session: Any, context: Any, artifact_id: uuid.UUID) -> Any:
            if artifact_id not in self.artifacts:
                raise inputs_store.ArtifactNotFoundError(str(artifact_id))
            return self.artifacts[artifact_id]

        def load_training_split(
            session: Any, context: Any, *, project_id: uuid.UUID, manifest_id: uuid.UUID
        ) -> Any:
            if self.split_error is not None:
                raise inputs_store.SplitManifestError(self.split_error)
            rows = tuple(
                SimpleNamespace(role="train", record_id=rid, normalized_sha256=_canonical_hash(c))
                for rid, c in self.records.items()
            ) + (
                SimpleNamespace(role="validation", record_id="v:0", normalized_sha256="0" * 64),
                # a role that is "train" only after case/space folding is not a train row
                SimpleNamespace(role=" Train", record_id="v:1", normalized_sha256="0" * 64),
            )
            return SimpleNamespace(
                manifest_id=manifest_id, version=1, frozen_manifest_sha256=FROZEN, rows=rows
            )

        def audit(session: Any, **kwargs: Any) -> None:
            self.audit.append(kwargs)

        inputs_store.execute_tenant_scoped = scoped
        inputs_store.get_artifact = get_artifact
        inputs_store.load_training_split = load_training_split
        inputs_store.write_audit_event = audit
        return self

    def __exit__(self, *exc: object) -> None:
        for name, value in self.saved.items():
            setattr(inputs_store, name, value)
        self.session.close()
        self.engine.dispose()

    def artifact(self, facts: deriv.DerivedModelFacts, **over: Any) -> uuid.UUID:
        artifact_id = uuid.UUID(facts.artifact_id)
        values = {
            "id": artifact_id,
            "status": "ready",
            "license_accepted_at": datetime.now(UTC),
            "weights_digest": facts.weights_digest,
        }
        values.update(over)
        self.artifacts[artifact_id] = SimpleNamespace(**values)
        return artifact_id

    def count(self, orm: Any) -> int:
        from sqlalchemy import func, select

        return int(self.session.execute(select(func.count()).select_from(orm)).scalar() or 0)


def _store_code(fn: Callable[[], Any]) -> str | None:
    try:
        fn()
    except inputs_store.AutoInputsRecordError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def _ask(facts: deriv.DerivedModelFacts, **over: Any) -> dict[str, Any]:
    values = {
        "artifact_id": facts.artifact_id,
        "weights_digest": facts.weights_digest[len("sha256:") :],
        "split_manifest_id": str(MANIFEST),
        "frozen_manifest_sha256": FROZEN,
        "tokenizer_revision": "rev-1",
    }
    values.update(over)
    return values


def db_suite() -> None:
    loaded = verify(build())
    facts = deriv.derive_model_facts(loaded)
    tokenizer = deriv.analysis_tokenizer(loaded)
    lengths = [3 + (i * 7) % 40 for i in range(240)] + [1500, 1600]
    with DbWorld() as w:
        provider = inputs_store.RecordedAutoInputs(w.session, w.ctx)
        empty = provider.auto_inputs(**_ask(facts))
        check(
            "D",
            "nothing recorded: every input is None",
            (empty.model, empty.hardware, empty.tokens) == (None, None, None),
        )
        # -- model facts
        check(
            "D",
            "an unknown artifact: artifact_not_found",
            _store_code(
                lambda: inputs_store.record_model_facts(w.session, w.ctx, facts, actor=ACTOR)
            )
            == "artifact_not_found",
        )
        for label, over in (
            ("not ready", {"status": "registered"}),
            ("license not accepted", {"license_accepted_at": None}),
            ("another digest", {"weights_digest": "sha256:" + "9" * 64}),
        ):
            w.artifact(facts, **over)
            got = _store_code(
                lambda: inputs_store.record_model_facts(w.session, w.ctx, facts, actor=ACTOR)
            )
            check(
                "D",
                f"artifact {label}: artifact_not_approved ({got})",
                got == "artifact_not_approved",
            )
        w.artifact(facts)
        for label, actor in (
            ("not an actor", ("training-worker", "r")),
            ("an empty actor id", inputs_store.RecordingActor("", "r")),
            ("a 201-character actor id", inputs_store.RecordingActor("a" * 201, "r")),
            ("an empty request id", inputs_store.RecordingActor("w", "")),
            ("a non-string request id", inputs_store.RecordingActor("w", 1)),  # type: ignore[arg-type]
        ):
            got = _store_code(
                lambda actor=actor: inputs_store.record_model_facts(
                    w.session, w.ctx, facts, actor=actor
                )
            )
            check("D", f"{label}: invalid_actor ({got})", got == "invalid_actor")
        check(
            "D",
            "a 200-character actor id is accepted",
            inputs_store._actor(inputs_store.RecordingActor("a" * 200, "r")).actor_id == "a" * 200,
        )
        row = inputs_store.record_model_facts(
            w.session, w.ctx, facts, actor=ACTOR, now=lambda: datetime(2026, 12, 1, tzinfo=UTC)
        )
        check(
            "D",
            "the stored facts are the derived facts",
            row.organization_id == ORG
            and str(row.trainable_artifact_id) == facts.artifact_id
            and row.weights_digest == facts.weights_digest
            and row.parameter_count == facts.parameter_count
            and row.max_context_tokens == facts.max_context_tokens
            and row.method_support == list(facts.method_support)
            and row.quantization_support == list(facts.quantization_support)
            and row.supports_gradient_checkpointing is facts.supports_gradient_checkpointing
            and row.tokenizer_json_sha256 == facts.tokenizer_json_sha256
            and row.chat_template_sha256 == facts.chat_template_sha256
            and row.source_files == [list(p) for p in facts.source_files]
            and row.source_files_sha256 == facts.source_files_sha256
            and row.derivation_version == "model_facts.v1"
            and row.recorded_by == "training-worker",
        )
        check(
            "D",
            "one content-free audit row for the facts",
            [a["action"] for a in w.audit] == ["auto_model_facts.record"]
            and w.audit[0]["details"]
            == {
                "trainable_artifact_id": facts.artifact_id,
                "derivation_version": "model_facts.v1",
                "source_files_sha256": facts.source_files_sha256,
            }
            and w.audit[0]["actor_type"] == "worker"
            and w.audit[0]["resource_type"] == "auto_model_facts"
            and w.audit[0]["resource_id"] == str(row.id)
            and w.audit[0]["organization_id"] == ORG
            and w.audit[0]["request_id"] == "req-p2",
        )
        again = inputs_store.record_model_facts(w.session, w.ctx, facts, actor=ACTOR)
        check(
            "D",
            "the same facts again: the same row, nothing written",
            again.id == row.id
            and w.count(inputs_store.AutoModelFactsRow) == 1
            and len(w.audit) == 1,
        )
        changed = deriv.DerivedModelFacts(**{**facts.__dict__, "max_context_tokens": 8192})
        check(
            "D",
            "other facts for the same artifact and digest: model_facts_conflict",
            _store_code(
                lambda: inputs_store.record_model_facts(w.session, w.ctx, changed, actor=ACTOR)
            )
            == "model_facts_conflict",
        )
        check(
            "D",
            "a malformed artifact id: artifact_not_found",
            _store_code(
                lambda: inputs_store.record_model_facts(
                    w.session,
                    w.ctx,
                    deriv.DerivedModelFacts(**{**facts.__dict__, "artifact_id": "x"}),
                    actor=ACTOR,
                )
            )
            in ("artifact_not_found", "invalid_model_facts"),
        )
        shouty = deriv.DerivedModelFacts(**{**facts.__dict__, "artifact_id": str(uuid.uuid4())})
        w.artifact(shouty, status="READY")
        check(
            "D",
            "an artifact whose status is READY (not exactly ready): artifact_not_approved",
            _store_code(
                lambda: inputs_store.record_model_facts(w.session, w.ctx, shouty, actor=ACTOR)
            )
            == "artifact_not_approved",
        )
        moved = deriv.DerivedModelFacts(**{**facts.__dict__, "artifact_id": str(uuid.uuid4())})
        moved_id = w.artifact(moved)
        moved_first = inputs_store.record_model_facts(w.session, w.ctx, moved, actor=ACTOR)
        redigest = deriv.DerivedModelFacts(
            **{**moved.__dict__, "weights_digest": "sha256:" + "e" * 64}
        )
        w.artifacts[moved_id].weights_digest = redigest.weights_digest
        moved_second = inputs_store.record_model_facts(w.session, w.ctx, redigest, actor=ACTOR)
        check(
            "D",
            "facts at a new digest of the same artifact: a new row, the old digest's row untouched",
            moved_second.id != moved_first.id
            and moved_second.weights_digest == redigest.weights_digest
            and moved_first.weights_digest == moved.weights_digest,
        )
        legacy = deriv.DerivedModelFacts(**{**facts.__dict__, "artifact_id": str(uuid.uuid4())})
        w.artifact(legacy)
        w.session.add(
            inputs_store.AutoModelFactsRow(
                organization_id=ORG,
                trainable_artifact_id=uuid.UUID(legacy.artifact_id),
                **{**inputs_store._facts_columns(legacy), "derivation_version": "model_facts.v0"},
                recorded_by="owner",
                recorded_at=datetime.now(UTC),
            )
        )
        w.session.flush()
        check(
            "D",
            "a stored row of another derivation version is not read as this version's facts",
            provider.auto_inputs(**_ask(legacy)).model is None,
        )
        current = inputs_store.record_model_facts(w.session, w.ctx, legacy, actor=ACTOR)
        check(
            "D",
            "recording this version beside another version's row: a new row, not a replay",
            current.derivation_version == "model_facts.v1"
            and provider.auto_inputs(**_ask(legacy)).model is not None,
        )
        got = provider.auto_inputs(**_ask(facts))
        check(
            "D",
            "the provider returns the recorded facts as the engine's ModelFacts",
            got.model is not None
            and got.model.artifact_id == facts.artifact_id
            and got.model.weights_digest == facts.weights_digest[len("sha256:") :]
            and got.model.model_family == "llama"
            and got.model.parameter_count == facts.parameter_count
            and got.model.max_context_tokens == facts.max_context_tokens
            and got.model.method_support == facts.method_support
            and got.model.quantization_support == facts.quantization_support
            and got.model.supports_gradient_checkpointing is True,
        )
        check(
            "D", "every provider read is scoped to the caller's organization", set(w.orgs) == {ORG}
        )
        for label, over in (
            ("another artifact", {"artifact_id": str(uuid.uuid4())}),
            ("another digest", {"weights_digest": "8" * 64}),
            ("a malformed artifact id", {"artifact_id": "nope"}),
        ):
            check(
                "D",
                f"facts asked for {label}: None",
                provider.auto_inputs(**_ask(facts, **over)).model is None,
            )
        # -- token statistics
        w.records = {f"d:{i}": _content(n, i) for i, n in enumerate(lengths)}
        record = functools.partial(
            inputs_store.record_token_statistics,
            w.session,
            w.ctx,
            project_id=PROJECT,
            split_manifest_id=MANIFEST,
            tokenizer=tokenizer,
            tokenizer_revision="rev-1",
            actor=ACTOR,
        )
        check(
            "D",
            "an alias tokenizer: tokenizer_not_exact",
            _store_code(lambda: record(train_records=w.records, tokenizer=object()))
            == "tokenizer_not_exact",
        )
        for bad in ("", "r" * 201, 7):
            check(
                "D",
                f"tokenizer revision {bad!r}: invalid_tokenizer_revision",
                _store_code(lambda bad=bad: record(train_records=w.records, tokenizer_revision=bad))
                == "invalid_tokenizer_revision",
            )
        check(
            "D",
            "a 200-character revision is accepted by the shape check",
            _store_code(lambda: record(train_records={}, tokenizer_revision="r" * 200))
            == "token_records_mismatch",
        )
        w.split_error = "manifest_not_locked"
        check(
            "D",
            "the FTF-0519 read refuses: split_<code>",
            _store_code(lambda: record(train_records=w.records)) == "split_manifest_not_locked",
        )
        w.split_error = None
        first = sorted(w.records)[0]
        for label, supplied in (
            ("a record missing", {k: v for k, v in w.records.items() if k != first}),
            ("an extra record", {**w.records, "x:1": _content(3, 999)}),
            ("a changed record", {**w.records, first: _content(4, 12345)}),
            ("a record with an extra key", {**w.records, first: {**w.records[first], "x": 1}}),
            ("a record that is not a mapping", {**w.records, first: ["messages"]}),
            (
                "a record that is not JSON",
                {**w.records, first: {"messages": {1, 2}, "metadata": {}}},
            ),
            ("not a mapping at all", list(w.records)),
        ):
            got = _store_code(lambda supplied=supplied: record(train_records=supplied))
            check("D", f"{label}: token_records_mismatch ({got})", got == "token_records_mismatch")
        saved_records = w.records
        w.records = {}
        check(
            "D",
            "no train record: token_records_mismatch",
            _store_code(lambda: record(train_records={})) == "token_records_mismatch",
        )
        w.records = {"d:0": {"messages": [{"role": "user", "content": "plain"}], "metadata": {}}}
        check(
            "D",
            "an analysis that refuses: token_analysis_failed",
            _store_code(lambda: record(train_records=w.records)) == "token_analysis_failed",
        )
        w.records = saved_records
        before = len(w.audit)
        trow = record(train_records=w.records, now=lambda: datetime(2026, 12, 1, tzinfo=UTC))
        report = analyze_for(tokenizer, w.records)
        totals = sorted(c.total_token_count for c in report.conversations)
        rank = lambda pct: totals[min(len(totals), max(1, -(-pct * len(totals) // 100))) - 1]  # noqa: E731
        check(
            "D",
            "the stored statistics are the analyzer's own (count, p50, p95, max, per-bucket over)",
            trow.record_count == len(lengths)
            and trow.p50_tokens == rank(50)
            and trow.p95_tokens == rank(95)
            and trow.max_tokens == totals[-1]
            and trow.records_over
            == [sum(1 for t in totals if t > b) for b in (1024, 2048, 4096, 8192, 16384)]
            and trow.project_id == PROJECT
            and trow.split_manifest_id == MANIFEST
            and trow.frozen_manifest_sha256 == FROZEN
            and trow.tokenizer_revision == "rev-1"
            and trow.tokenizer_json_sha256 == facts.tokenizer_json_sha256
            and trow.chat_template_sha256 == facts.chat_template_sha256
            and trow.organization_id == ORG
            and trow.report_sha256
            == hashlib.sha256(
                json.dumps(
                    {
                        "totals": totals,
                        "tokenizer_json_sha256": facts.tokenizer_json_sha256,
                        "chat_template_sha256": facts.chat_template_sha256,
                        "frozen_manifest_sha256": FROZEN,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
        )
        check(
            "D",
            "one content-free audit row for the statistics",
            len(w.audit) == before + 1
            and w.audit[-1]["action"] == "auto_token_statistics.record"
            and w.audit[-1]["details"]
            == {
                "split_manifest_id": str(MANIFEST),
                "record_count": len(lengths),
                "report_sha256": trow.report_sha256,
            },
        )
        check(
            "D",
            "the same records again: the same row",
            record(train_records=w.records).id == trow.id
            and w.count(inputs_store.AutoTokenStatisticsRow) == 1,
        )
        upper = record(train_records=w.records, tokenizer_revision="REV-1 ")
        check(
            "D",
            "a revision differing only in case and space is another identity (a new row)",
            upper.id != trow.id
            and upper.tokenizer_revision == "REV-1 "
            and w.count(inputs_store.AutoTokenStatisticsRow) == 2,
        )
        w.records = {**w.records, first: _content(2, 777)}
        check(
            "D",
            "other contents measured for the same manifest and tokenizer: token_statistics_conflict",
            _store_code(lambda: record(train_records=w.records)) == "token_statistics_conflict",
        )
        w.records = saved_records
        got = provider.auto_inputs(**_ask(facts))
        check(
            "D",
            "the provider returns the recorded statistics",
            got.tokens is not None
            and got.tokens.record_count == trow.record_count
            and got.tokens.p95_tokens == trow.p95_tokens
            and got.tokens.max_tokens == trow.max_tokens
            and got.tokens.records_over == tuple(trow.records_over)
            and got.tokens.frozen_manifest_sha256 == FROZEN
            and got.tokens.tokenizer_revision == "rev-1"
            and got.tokens.tokenizer_json_sha256 == facts.tokenizer_json_sha256
            and got.tokens.chat_template_sha256 == facts.chat_template_sha256,
        )
        for label, over in (
            ("another manifest", {"split_manifest_id": str(uuid.uuid4())}),
            ("a malformed manifest id", {"split_manifest_id": "nope"}),
            ("another frozen hash", {"frozen_manifest_sha256": "e" * 64}),
            ("another tokenizer revision", {"tokenizer_revision": "rev-2"}),
            ("an upper-case frozen hash", {"frozen_manifest_sha256": FROZEN.upper()}),
            ("a padded frozen hash", {"frozen_manifest_sha256": FROZEN + " "}),
            ("an upper-case revision", {"tokenizer_revision": "REV-1"}),
            ("a padded revision", {"tokenizer_revision": " rev-1"}),
        ):
            got = provider.auto_inputs(**_ask(facts, **over))
            check(
                "D",
                f"statistics asked for {label}: None",
                got.model is not None and got.tokens is None,
            )
        other_tok = deriv.DerivedModelFacts(
            **{
                **facts.__dict__,
                "artifact_id": str(uuid.uuid4()),
                "tokenizer_json_sha256": "7" * 64,
            }
        )
        other_tpl = deriv.DerivedModelFacts(
            **{**facts.__dict__, "artifact_id": str(uuid.uuid4()), "chat_template_sha256": "6" * 64}
        )
        for label, other in (("tokenizer", other_tok), ("chat template", other_tpl)):
            w.artifact(other)
            inputs_store.record_model_facts(w.session, w.ctx, other, actor=ACTOR)
            got = provider.auto_inputs(**_ask(other))
            check(
                "D",
                f"facts of an artifact with another {label}: its statistics are None",
                got.model is not None and got.tokens is None,
            )
        # -- hardware profiles
        for label, result, worker, code in (
            ("not a result", {"status": "SUPPORTED"}, "w", "invalid_hardware_profile"),
            ("an empty worker id", supported_profile(), "", "invalid_worker_id"),
            ("a 201-character worker id", supported_profile(), "w" * 201, "invalid_worker_id"),
            ("a worker id with a newline", supported_profile(), "w\n1", "invalid_worker_id"),
            ("a non-string worker id", supported_profile(), 5, "invalid_worker_id"),
        ):
            got = _store_code(
                lambda result=result, worker=worker: inputs_store.record_hardware_profile(
                    w.session, w.ctx, result=result, worker_id=worker, actor=ACTOR
                )
            )
            check("D", f"profile {label}: {code} ({got})", got == code)
        unparseable = BlockedEnvironment(**{**blocked_profile().__dict__, "status": "PENDING"})
        check(
            "D",
            "a result whose stored form does not parse back: invalid_hardware_profile",
            _store_code(
                lambda: inputs_store.record_hardware_profile(
                    w.session, w.ctx, result=unparseable, worker_id="w", actor=ACTOR
                )
            )
            == "invalid_hardware_profile",
        )
        odd = SupportedNvidiaProfile(
            **{**supported_profile().__dict__, "qualified_device_indices": [0]}
        )
        check(
            "D",
            "a profile that does not round-trip exactly: invalid_hardware_profile",
            _store_code(
                lambda: inputs_store.record_hardware_profile(
                    w.session, w.ctx, result=odd, worker_id="w", actor=ACTOR
                )
            )
            == "invalid_hardware_profile",
        )
        check(
            "D", "no profile: hardware None", provider.auto_inputs(**_ask(facts)).hardware is None
        )
        t0 = datetime(2026, 12, 1, 8, tzinfo=UTC)
        hw = inputs_store.record_hardware_profile(
            w.session,
            w.ctx,
            result=supported_profile(),
            worker_id="w" * 200,
            actor=ACTOR,
            now=lambda: t0,
        )
        check(
            "D",
            "a SUPPORTED profile is stored with its worker, time, expiry and digest",
            hw.status == "SUPPORTED"
            and hw.failed_probe is None
            and hw.worker_id == "w" * 200
            and hw.organization_id == ORG
            and hw.recorded_at == t0
            and hw.expires_at == t0 + inputs_store.HARDWARE_PROFILE_TTL
            and hw.profile_json == supported_profile().to_dict()
            and hw.profile_sha256
            == hashlib.sha256(
                json.dumps(
                    supported_profile().to_dict(), sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
            and hw.recorded_by == "training-worker",
        )
        check(
            "D",
            "its audit row is content-free",
            w.audit[-1]["action"] == "worker_hardware_profile.record"
            and w.audit[-1]["details"]
            == {"status": "SUPPORTED", "blocked": False, "profile_sha256": hw.profile_sha256},
        )

        def at(moment: datetime) -> Any:
            return (
                inputs_store.RecordedAutoInputs(w.session, w.ctx, now=lambda: moment)
                .auto_inputs(**_ask(facts))
                .hardware
            )

        expiry = t0 + inputs_store.HARDWARE_PROFILE_TTL
        check(
            "D",
            "before expiry: the SUPPORTED profile",
            at(expiry - timedelta(seconds=1)) == supported_profile(),
        )
        check("D", "at expiry: None", at(expiry) is None)
        check("D", "after expiry: None", at(expiry + timedelta(hours=1)) is None)
        t1 = t0 + timedelta(hours=1)
        blocked = inputs_store.record_hardware_profile(
            w.session, w.ctx, result=blocked_profile(), worker_id="w2", actor=ACTOR, now=lambda: t1
        )
        check(
            "D",
            "a BLOCKED profile stores its failed probe",
            blocked.status == "BLOCKED" and blocked.failed_probe == "nvidia_smi",
        )
        check("D", "its audit row says blocked", w.audit[-1]["details"]["blocked"] is True)
        check(
            "D",
            "the latest profile wins: BLOCKED",
            at(t1 + timedelta(minutes=1)) == blocked_profile(),
        )
        t2 = t1 + timedelta(hours=1)
        inputs_store.record_hardware_profile(
            w.session,
            w.ctx,
            result=supported_profile(40960),
            worker_id="w3",
            actor=ACTOR,
            now=lambda: t2,
        )
        check(
            "D",
            "a newer SUPPORTED profile wins again",
            at(t2 + timedelta(minutes=1)) == supported_profile(40960),
        )
        t3 = t2 + timedelta(hours=1)
        tie = inputs_store.record_hardware_profile(
            w.session, w.ctx, result=blocked_profile(), worker_id="w4", actor=ACTOR, now=lambda: t3
        )
        late = inputs_store.record_hardware_profile(
            w.session,
            w.ctx,
            result=supported_profile(20480),
            worker_id="w5",
            actor=ACTOR,
            now=lambda: t3,
        )
        newest = max((tie, late), key=lambda r: str(r.id))
        want = supported_profile(20480) if newest is late else blocked_profile()
        check(
            "D",
            "two profiles at the same instant: the larger id is the latest (deterministic)",
            at(t3 + timedelta(minutes=1)) == want,
        )
        t4 = t3 + timedelta(hours=1)
        broken = inputs_store.record_hardware_profile(
            w.session,
            w.ctx,
            result=supported_profile(),
            worker_id="w6",
            actor=ACTOR,
            now=lambda: t4,
        )
        broken.profile_json = {"status": "SUPPORTED"}
        w.session.flush()
        check(
            "D",
            "a stored profile that no longer parses: None",
            at(t4 + timedelta(minutes=1)) is None,
        )
        broken.profile_json = blocked_profile().to_dict()
        w.session.flush()
        check(
            "D",
            "a stored profile whose status differs from its row: None",
            at(t4 + timedelta(minutes=1)) is None,
        )
        trow.records_over = {"x": 1}
        w.session.flush()
        check(
            "D",
            "stored over-length counts that are not a list are not trusted",
            provider.auto_inputs(**_ask(facts)).tokens.records_over == (),
        )


def analyze_for(tokenizer: Any, records: dict[str, dict[str, Any]]) -> Any:
    from workers.data.tokenization_analysis import analyze_tokenization

    ordered = [{"content": records[k]} for k in sorted(records)]
    return analyze_tokenization(ordered, tokenizer=tokenizer, max_sequence_length=2**31 - 1)


# ---------------------------------------------------------------------------------------------
# C: the worker CLI refuses usage errors before any probe or database call
# ---------------------------------------------------------------------------------------------


def _cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full.update(env)
    return subprocess.run(
        [sys.executable, "-m", "workers.training", *args],
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def cli_suite() -> None:
    work = tempfile.mkdtemp(prefix="ftf0702p2-cli-")
    ids = [str(uuid.uuid4()) for _ in range(4)]
    records = Path(work) / "train.jsonl"
    records.write_text("")
    base = [
        "record-auto-inputs",
        "--organization-id",
        ids[0],
        "--project-id",
        ids[1],
        "--artifact-id",
        ids[2],
        "--split-manifest-id",
        ids[3],
        "--train-records",
        str(records),
        "--artifact-bucket",
        "sovra-models",
        "--tenant-key-prefix",
        "org-7",
        "--work-dir",
        work,
    ]
    s3 = {
        "SOVRA_STORAGE_S3_SCHEME": "http",
        "SOVRA_STORAGE_S3_HOST": "seaweedfs.internal",
        "SOVRA_STORAGE_S3_PORT": "8333",
        "SOVRA_STORAGE_S3_REGION": "us-east-1",
        "SOVRA_STORAGE_S3_ACCESS_KEY": "a",
        "SOVRA_STORAGE_S3_SECRET_KEY": "b",
    }
    upper = list(base)
    upper[2] = ids[0].upper()
    for label, env, args in (
        ("a non-canonical organization id", s3, upper),
        ("no S3 variables", {"SOVRA_DATABASE_URL": "postgresql+psycopg://x@127.0.0.1:1/x"}, base),
        ("no database URL", s3, base),
        ("a missing work directory", s3, [*base[:-1], work + "/absent"]),
    ):
        got = _cli(env, *args)
        check(
            "C",
            f"record-auto-inputs, {label}: exit 2 ({got.returncode} {got.stderr[-200:]})",
            got.returncode == 2 and "USAGE_ERROR" in got.stderr,
        )
    bad = Path(work) / "bad.jsonl"
    bad.write_text(json.dumps({"record_id": "a", "messages": []}) + "\n")
    got = _cli(s3, *[*base[:12], str(bad), *base[13:]])
    check(
        "C",
        f"record-auto-inputs, a malformed train record line: exit 2 ({got.returncode})",
        got.returncode == 2,
    )
    got = _cli(
        {},
        "validate-environment",
        "--min-gpu-vram-gb",
        "16",
        "--precision",
        "bf16",
        "--min-free-storage-gb",
        "1",
        "--work-dir",
        work,
        "--record-organization-id",
        ids[0],
    )
    check(
        "C",
        f"validate-environment --record-organization-id without a worker identity: exit 2 before probing ({got.returncode})",
        got.returncode == 2 and "SOVRA_TRAINING_WORKER_ID" in got.stderr and got.stdout == "",
    )


def cli_inprocess_suite() -> None:
    """The recording branches of the worker entry, in process, with the database step replaced by a
    recorder (the PostgreSQL proof runs the real one as a subprocess)."""
    import contextlib
    import io

    import test_ftf_0705 as t5
    from workers.training import __main__ as entry
    from workers.training import auto_input_recording as recording
    from workers.training.auto_input_derivation import AutoInputDerivationError

    names = (
        "session_factory_from_environment",
        "record_hardware_profile_result",
        "record_artifact_inputs",
    )
    saved = {n: getattr(recording, n) for n in names}
    calls: list[dict[str, Any]] = []

    def run(
        argv: list[str], env: dict[str, str], host: Any = None
    ) -> tuple[int, dict[str, Any] | None, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = entry.main(argv, env, host)
        text = out.getvalue().strip()
        return rc, (json.loads(text) if text.startswith("{") else None), err.getvalue()

    org = str(ORG)
    validate = [
        "validate-environment",
        "--min-gpu-vram-gb",
        "16",
        "--precision",
        "bf16",
        "--min-free-storage-gb",
        "1",
        "--work-dir",
        "/work",
    ]
    try:
        recording.session_factory_from_environment = lambda env: (
            "factory",
            env.get("SOVRA_DATABASE_URL"),
        )

        def record_hw(
            factory: Any, organization_id: Any, result: Any, *, worker_id: str, request_id: str
        ) -> uuid.UUID:
            calls.append(
                {
                    "factory": factory,
                    "org": organization_id,
                    "result": result,
                    "worker": worker_id,
                    "request": request_id,
                }
            )
            return uuid.UUID(int=7)

        recording.record_hardware_profile_result = record_hw
        rc, printed, _ = run(
            [*validate, "--record-organization-id", org],
            {"SOVRA_TRAINING_WORKER_ID": "w-1", "SOVRA_DATABASE_URL": "db"},
            t5.Host(),
        )
        status = (printed or {}).get("status")
        check(
            "C",
            f"validate-environment --record-organization-id: exit code follows the result ({rc} {status})",
            rc == {"SUPPORTED": 0, "BLOCKED": 3}.get(status),
        )
        check(
            "C",
            "the printed result is the recorded one, with the recorded profile id",
            printed is not None
            and printed.get("recorded_profile_id") == str(uuid.UUID(int=7))
            and len(calls) == 1
            and calls[0]["result"].to_dict()
            == {k: v for k, v in printed.items() if k != "recorded_profile_id"},
        )
        check(
            "C",
            "recorded for that organization, by this worker, through the environment's database",
            calls[0]["org"] == ORG
            and calls[0]["worker"] == "w-1"
            and calls[0]["factory"] == ("factory", "db")
            and calls[0]["request"].startswith("validate-environment-"),
        )
        rc, printed, _ = run(validate, {"SOVRA_TRAINING_WORKER_ID": "w-1"}, t5.Host())
        check(
            "C",
            "without the flag nothing is recorded and the output is unchanged",
            len(calls) == 1 and printed is not None and "recorded_profile_id" not in printed,
        )
        rc, printed, _ = run(
            [*validate, "--record-organization-id", org.upper()],
            {"SOVRA_TRAINING_WORKER_ID": "w"},
            t5.Host(),
        )
        check("C", f"a non-canonical organization id: exit 2 ({rc})", rc == 2 and len(calls) == 1)
        recording.session_factory_from_environment = saved["session_factory_from_environment"]
        rc, printed, err = run(
            [*validate, "--record-organization-id", org],
            {"SOVRA_TRAINING_WORKER_ID": "w-1"},
            t5.Host(),
        )
        check(
            "C",
            f"recording with no database URL: exit 2 ({rc} {err[-120:]})",
            rc == 2 and "SOVRA_DATABASE_URL" in err and len(calls) == 1,
        )
        recording.session_factory_from_environment = lambda env: (
            "factory",
            env.get("SOVRA_DATABASE_URL"),
        )

        # record-auto-inputs
        work = tempfile.mkdtemp(prefix="ftf0702p2-cli-")
        lines = [
            {"record_id": "d:x", "messages": [{"role": "user", "content": "a"}], "metadata": {}},
            {
                "record_id": "D:X",  # ids are compared exactly: another case is another id
                "messages": [{"role": "user", "content": "b"}],
                "metadata": {"k": 1},
            },
        ]
        jsonl = Path(work) / "train.jsonl"
        jsonl.write_text("\n".join(json.dumps(x) for x in lines) + "\n   \n\n")
        ids = {k: str(uuid.uuid4()) for k in ("project", "artifact", "manifest")}
        argv = [
            "record-auto-inputs",
            "--organization-id",
            org,
            "--project-id",
            ids["project"],
            "--artifact-id",
            ids["artifact"],
            "--split-manifest-id",
            ids["manifest"],
            "--train-records",
            str(jsonl),
            "--artifact-bucket",
            "sovra-models",
            "--tenant-key-prefix",
            "org-7",
            "--work-dir",
            work,
        ]
        env = {
            "SOVRA_DATABASE_URL": "db",
            "SOVRA_STORAGE_S3_SCHEME": "https",
            "SOVRA_STORAGE_S3_HOST": "s3.internal",
            "SOVRA_STORAGE_S3_PORT": "9000",
            "SOVRA_STORAGE_S3_REGION": "eu-1",
            "SOVRA_STORAGE_S3_ACCESS_KEY": "ak",
            "SOVRA_STORAGE_S3_SECRET_KEY": "sk",
        }
        seen: list[dict[str, Any]] = []
        outcome: list[Any] = [recording.RecordedArtifactInputs(uuid.UUID(int=1), uuid.UUID(int=2))]

        def record_artifact(factory: Any, organization_id: Any, **kwargs: Any) -> Any:
            seen.append({"factory": factory, "org": organization_id, **kwargs})
            if isinstance(outcome[0], Exception):
                raise outcome[0]
            return outcome[0]

        recording.record_artifact_inputs = record_artifact
        rc, printed, err = run(argv, env)
        check(
            "C",
            f"record-auto-inputs: exit 0 and the recorded row ids ({rc} {printed} {err[-200:]})",
            rc == 0
            and printed
            == {
                "status": "RECORDED",
                "model_facts_id": str(uuid.UUID(int=1)),
                "token_statistics_id": str(uuid.UUID(int=2)),
            },
        )
        got = seen[0] if seen else {}
        conn = got.get("connection")
        check(
            "C",
            "the ids, records, work directory and object-store connection reach the recorder exactly",
            got.get("org") == ORG
            and got.get("factory") == ("factory", "db")
            and got.get("project_id") == uuid.UUID(ids["project"])
            and got.get("artifact_id") == uuid.UUID(ids["artifact"])
            and got.get("split_manifest_id") == uuid.UUID(ids["manifest"])
            and got.get("train_records")
            == {
                x["record_id"]: {"messages": x["messages"], "metadata": x["metadata"]}
                for x in lines
            }
            and got.get("work_dir") == Path(work)
            and str(got.get("request_id", "")).startswith("record-auto-inputs-")
            and conn is not None
            and (conn.endpoint.scheme, conn.endpoint.host, conn.endpoint.port, conn.endpoint.region)
            == ("https", "s3.internal", 9000, "eu-1")
            and (conn.credentials.access_key, conn.credentials.secret_key) == ("ak", "sk")
            and (conn.expected_bucket, conn.tenant_key_prefix) == ("sovra-models", "org-7"),
        )
        rc, printed, _ = run(argv, {**env, "SOVRA_STORAGE_S3_HOST": " s3.internal "})
        padded = seen[-1]["connection"] if seen else None
        check(
            "C",
            "S3 variables are trimmed on both sides",
            rc == 0 and padded is not None and padded.endpoint.host == "s3.internal",
        )
        before_missing = len(seen)
        rc, printed, err = run([*argv[:-1], work + "/absent"], env)
        check(
            "C",
            f"a work directory that does not exist: exit 2, nothing recorded ({rc})",
            rc == 2 and len(seen) == before_missing and "work directory" in err,
        )
        rc, printed, err = run(argv[:-2], env)
        check(
            "C", f"no work directory at all: exit 2 ({rc})", rc == 2 and len(seen) == before_missing
        )
        rc, printed, _ = run(
            [a if a != work else "" for a in argv[:-2]], {**env, "SOVRA_TRAINING_WORK_DIR": work}
        )
        check("C", f"the work directory may come from SOVRA_TRAINING_WORK_DIR ({rc})", rc == 0)
        for error in (
            inputs_store.AutoInputsRecordError("artifact_not_found"),
            AutoInputDerivationError("context_limit_unknown"),
            bal.BaseArtifactLoadError("digest_mismatch", "x"),
        ):
            outcome[0] = error
            rc, printed, _ = run(argv, env)
            check(
                "C",
                f"a typed refusal ({error.code}): exit 3 with the code ({rc} {printed})",
                rc == 3 and printed == {"status": "REFUSED", "code": error.code},
            )
        outcome[0] = recording.RecordedArtifactInputs(uuid.UUID(int=1), uuid.UUID(int=2))
        before = len(seen)
        for label, edit_env, text in (
            ("a non-numeric S3 port", {"SOVRA_STORAGE_S3_PORT": "x"}, None),
            ("an empty S3 host", {"SOVRA_STORAGE_S3_HOST": " "}, None),
            (
                "a duplicate record id",
                {},
                json.dumps(lines[0]) + "\n" + json.dumps(lines[0]) + "\n",
            ),
            ("a non-string record id", {}, json.dumps({**lines[0], "record_id": 1}) + "\n"),
            ("a line that is not an object", {}, "[1]\n"),
            ("a line with an extra key", {}, json.dumps({**lines[0], "x": 1}) + "\n"),
            ("a line that is not JSON", {}, "{\n"),
        ):
            if text is not None:
                jsonl.write_text(text)
            rc, printed, err = run(argv, {**env, **edit_env})
            check(
                "C",
                f"record-auto-inputs, {label}: exit 2 before any recording ({rc})",
                rc == 2 and "USAGE_ERROR" in err and len(seen) == before,
            )
            jsonl.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        for flag in ("--project-id", "--artifact-id", "--split-manifest-id"):
            bad = list(argv)
            bad[bad.index(flag) + 1] = bad[bad.index(flag) + 1].upper()
            rc, printed, err = run(bad, env)
            check("C", f"a non-canonical {flag}: exit 2 ({rc})", rc == 2 and len(seen) == before)
        recording.session_factory_from_environment = saved["session_factory_from_environment"]
        rc, printed, err = run(argv, {k: v for k, v in env.items() if k != "SOVRA_DATABASE_URL"})
        check(
            "C",
            f"no database URL: exit 2 ({rc})",
            rc == 2 and "SOVRA_DATABASE_URL" in err and len(seen) == before,
        )
    finally:
        for name, value in saved.items():
            setattr(recording, name, value)


def impact_suite() -> None:
    """Section 15.2 on the real router + store (the FTF-0702 SQLite world): the truncation
    refusal's 409 carries the impact; every other AUTO refusal stays exactly `{detail}`."""
    os.environ["FTF_0702_NO_MAIN"] = "1"
    import test_ftf_0702 as t2

    p2 = t2.p2
    saved = t2.routes.tenant_scoped_session_for, p2.create_engine
    saved_guard = inputs_store.execute_tenant_scoped
    p2.create_engine = t2._threadsafe_sqlite
    try:
        with p2.sqlite_world() as world:
            inputs_store.Base.metadata.create_all(
                world.session.get_bind(),
                tables=[
                    inputs_store.AutoModelFactsRow.__table__,
                    inputs_store.AutoTokenStatisticsRow.__table__,
                    inputs_store.WorkerHardwareProfileRow.__table__,
                ],
            )
            inputs_store.execute_tenant_scoped = p2.passthrough
            world.roles[0].record_count = 1200
            stats = t2.tokens_for([100] * 1150 + [1500] * 50, frozen_manifest_sha256=p2.SHA_FROZEN)
            model = t2.model(artifact_id=str(world.artifact.id), weights_digest=p2.WEIGHTS)
            path = (
                f"/api/v1/organizations/{p2.ORG1}/projects/{world.project_id}/training/experiments"
            )

            def post(hardware: Any, key: str, **over: Any) -> Any:
                client = t2._client(
                    world, t2.Captured(t2.engine.AutoInputs(model, hardware, stats))
                )
                body = {
                    "name": "auto-i",
                    "idempotency_key": key,
                    "config": t2.auto_body(world, **over),
                }
                return client.post(path, json=body)

            got = post(t2.A100_80GB, "i-1")
            check(
                "I",
                f"records over the p95 bucket: 409 with the Section 15.2 impact ({got.status_code} {got.text[:200]})",
                got.status_code == 409
                and got.json()
                == {
                    "detail": "auto_sequence_length_decision_required",
                    "impact": {
                        "selected_max_seq_length": 1024,
                        "records_over": 50,
                        "max_tokens": 1500,
                        "model_max_context_tokens": 4096,
                        "fit_longest_max_seq_length": 2048,
                    },
                },
            )
            got = post(t2.GPU_4GB, "i-2", sequence_length_policy="fit_longest")
            check(
                "I",
                f"another AUTO refusal that carries an impact internally stays {{detail}} ({got.text[:120]})",
                got.status_code == 409 and got.json() == {"detail": "auto_insufficient_gpu_memory"},
            )
            got = post(None, "i-3")
            check(
                "I",
                "a missing profile: exactly {detail}",
                got.status_code == 409
                and got.json() == {"detail": "auto_hardware_profile_unavailable"},
            )
            got = t2._client(world, None).post(
                path,
                json={"name": "auto-d", "idempotency_key": "i-4", "config": t2.auto_body(world)},
            )
            check(
                "I",
                "the production default provider (nothing recorded) names the facts",
                got.status_code == 409 and got.json() == {"detail": "auto_model_facts_unavailable"},
            )
            err = inputs_store_error_with_impact()
            check("I", "a store error without an impact has impact None", err is None)
    finally:
        t2.routes.tenant_scoped_session_for, p2.create_engine = saved
        inputs_store.execute_tenant_scoped = saved_guard


def inputs_store_error_with_impact() -> Any:
    from app.training.training_experiment_store import TrainingExperimentError

    return TrainingExperimentError("not_found").impact


# ---------------------------------------------------------------------------------------------
# K: derivation refusals on a verified artifact whose record is altered after verification, the
#    worker recording plumbing, and the other worker-entry commands (Law 15 regressions)
# ---------------------------------------------------------------------------------------------


def derivation_edges_suite() -> None:
    import dataclasses

    from app.model_versions.import_artifact_validators import SafetensorsHeader, TensorInfo

    loaded = verify(build())
    without = dataclasses.replace(
        loaded, files=tuple(f for f in loaded.files if f.path != "config.json")
    )
    got = code_of(lambda: deriv.derive_model_facts(without))
    check(
        "K",
        f"a source file the manifest does not list: source_file_missing ({got})",
        got == "source_file_missing",
    )
    for label, mc_over, code in (
        ("a family the config does not name", {"model_type": "mistral"}, "model_family_unknown"),
        ("an empty family", {"model_type": ""}, "model_family_unknown"),
        ("a family that is not a string", {"model_type": 7}, "model_family_unknown"),
    ):
        odd = dataclasses.replace(
            loaded, model_config=dataclasses.replace(loaded.model_config, **mc_over)
        )
        got = code_of(lambda odd=odd: deriv.derive_model_facts(odd))
        check("K", f"{label}: {code} ({got})", got == code)
    empty = SafetensorsHeader(
        tensors=(("x", TensorInfo("F32", (0, 4), 0, 0)),), metadata=(), header_size=8, data_size=0
    )
    zero = dataclasses.replace(loaded, weights=(("model.safetensors", empty),))
    got = code_of(lambda: deriv.derive_model_facts(zero))
    check(
        "K",
        f"tensors with zero parameters: parameter_count_unknown ({got})",
        got == "parameter_count_unknown",
    )
    for label, tpl, code in (
        ("no template digest", None, "chat_template_missing"),
        ("a template digest the file does not have", "0" * 64, "tokenizer_unusable"),
    ):
        odd = dataclasses.replace(
            loaded,
            tokenizer_config=dataclasses.replace(loaded.tokenizer_config, chat_template_sha256=tpl),
        )
        got = code_of(lambda odd=odd: deriv.analysis_tokenizer(odd))
        check("K", f"analysis tokenizer, {label}: {code} ({got})", got == code)
    check(
        "K",
        "keys differing only in case are distinct keys",
        deriv._json_object(b'{"a": 1, "A": 2}') == {"a": 1, "A": 2},
    )
    for label, body in (
        ("a duplicate key", b'{"a": 1, "a": 2}'),
        ("a JSON array", b"[1]"),
        ("not UTF-8", b"\xff"),
    ):
        got = code_of(lambda body=body: deriv._json_object(body))
        check("K", f"{label}: source_file_unreadable ({got})", got == "source_file_unreadable")
    indexed = llama_files()
    names = [n for n, _ in deriv.derive_model_facts(verify(build(indexed))).source_files]
    check(
        "K",
        "without an index file the source files are the four read files",
        names == sorted(indexed),
    )


def recording_suite() -> None:
    import contextlib

    from workers.training import auto_input_recording as recording

    names = (
        "tenant_scoped_session_for",
        "get_artifact",
        "verify_base_artifact",
        "derive_model_facts",
        "analysis_tokenizer",
        "record_model_facts",
        "record_token_statistics",
        "record_hardware_profile",
    )
    saved = {n: getattr(recording, n) for n in names}
    calls: list[tuple[str, Any]] = []
    session = SimpleNamespace(expunge=lambda obj: calls.append(("expunge", obj)))

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        calls.append(("session", (factory, context.organization_id)))
        yield session

    artifact = SimpleNamespace(id=uuid.uuid4(), base_model_revision="rev-9")
    work = Path(tempfile.mkdtemp(prefix="ftf0702p2-rec-"))
    try:
        recording.tenant_scoped_session_for = scoped
        recording.record_hardware_profile = lambda s, c, **kw: (
            calls.append(("hw", (s, c.organization_id, kw))),
            SimpleNamespace(id=uuid.UUID(int=3)),
        )[1]
        got = recording.record_hardware_profile_result(
            "factory", ORG, blocked_profile(), worker_id="w-7", request_id="req-7"
        )
        hw = next(c for c in calls if c[0] == "hw")[1]
        check(
            "K",
            "record_hardware_profile_result: one tenant session, the result, worker and request id, the row id back",
            got == uuid.UUID(int=3)
            and ("session", ("factory", ORG)) in calls
            and hw[0] is session
            and hw[1] == ORG
            and hw[2]["result"] == blocked_profile()
            and hw[2]["worker_id"] == "w-7"
            and hw[2]["actor"] == inputs_store.RecordingActor("training-worker", "req-7"),
        )
        calls.clear()
        recording.get_artifact = (
            lambda s, c, artifact_id: artifact
            if artifact_id == artifact.id
            else (_ for _ in ()).throw(inputs_store.ArtifactNotFoundError("x"))
        )
        seen_dir: list[Path] = []

        def fake_verify(
            art: Any, *, connection: Any, directory: Path, policy: Any, fetch: Any
        ) -> Any:
            directory.mkdir()
            (directory / "f").write_text("x")
            seen_dir.append(directory)
            calls.append(("verify", (art, connection, policy, fetch)))
            return "loaded"

        recording.verify_base_artifact = fake_verify
        recording.derive_model_facts = lambda loaded: ("facts", loaded)
        recording.analysis_tokenizer = lambda loaded: ("tok", loaded)
        recording.record_model_facts = lambda s, c, facts, *, actor: (
            calls.append(("facts", (facts, actor))),
            SimpleNamespace(id=uuid.UUID(int=4)),
        )[1]
        recording.record_token_statistics = lambda s, c, **kw: (
            calls.append(("tokens", kw)),
            SimpleNamespace(id=uuid.UUID(int=5)),
        )[1]
        got = recording.record_artifact_inputs(
            "factory",
            ORG,
            project_id=PROJECT,
            artifact_id=artifact.id,
            split_manifest_id=MANIFEST,
            train_records={"d:0": {}},
            connection="conn",
            work_dir=work,
            request_id="req-8",
            policy="pol",
            fetch="fetch",
        )
        tokens = dict(calls).get("tokens", {})
        check(
            "K",
            "record_artifact_inputs: verifies the artifact with the given connection, records facts then statistics",
            got == recording.RecordedArtifactInputs(uuid.UUID(int=4), uuid.UUID(int=5))
            and ("expunge", artifact) in calls
            and dict(calls)["verify"] == (artifact, "conn", "pol", "fetch")
            and dict(calls)["facts"]
            == (("facts", "loaded"), inputs_store.RecordingActor("training-worker", "req-8"))
            and tokens.get("tokenizer") == ("tok", "loaded")
            and tokens.get("tokenizer_revision") == "rev-9"
            and tokens.get("project_id") == PROJECT
            and tokens.get("split_manifest_id") == MANIFEST
            and tokens.get("train_records") == {"d:0": {}}
            and tokens.get("actor") == inputs_store.RecordingActor("training-worker", "req-8"),
        )
        check(
            "K",
            "the verified files are removed afterwards",
            bool(seen_dir) and not seen_dir[0].exists() and seen_dir[0].parent == work,
        )

        def refuse(art: Any, **kw: Any) -> Any:
            kw["directory"].mkdir()
            seen_dir.append(kw["directory"])
            raise bal.BaseArtifactLoadError("digest_mismatch", "x")

        recording.verify_base_artifact = refuse
        got = None
        try:
            recording.record_artifact_inputs(
                "factory",
                ORG,
                project_id=PROJECT,
                artifact_id=artifact.id,
                split_manifest_id=MANIFEST,
                train_records={},
                connection="conn",
                work_dir=work,
                request_id="r",
            )
        except bal.BaseArtifactLoadError as exc:
            got = exc.code
        check(
            "K",
            "a refused verification propagates and still removes the files",
            got == "digest_mismatch" and not seen_dir[-1].exists(),
        )
        got = None
        try:
            recording.record_artifact_inputs(
                "factory",
                ORG,
                project_id=PROJECT,
                artifact_id=uuid.uuid4(),
                split_manifest_id=MANIFEST,
                train_records={},
                connection="conn",
                work_dir=work,
                request_id="r",
            )
        except inputs_store.AutoInputsRecordError as exc:
            got = exc.code
        check(
            "K",
            f"an artifact the organization does not have: artifact_not_found ({got})",
            got == "artifact_not_found",
        )
    finally:
        for name, value in saved.items():
            setattr(recording, name, value)
    check(
        "K",
        "session_factory_from_environment refuses a missing database URL",
        _store_code_any(lambda: recording.session_factory_from_environment({})) == "ValueError",
    )
    factory = recording.session_factory_from_environment(
        {"SOVRA_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/none"}
    )
    check(
        "K",
        "the worker's sessions keep loaded rows readable after commit (expire_on_commit off)",
        factory.kw.get("expire_on_commit") is False,
    )


def _store_code_any(fn: Callable[[], Any]) -> str | None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__
    return None


def entry_regression_suite() -> None:
    """Law 15: the worker entry gained two commands; every other command's proof still passes."""
    for test in ("test_ftf_0705.py", "test_ftf_0803.py", "test_ftf_0803_p2.py", "test_ftf_0806.py"):
        run = subprocess.run(
            [sys.executable, str(ROOT / "tests" / "tasks" / test)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        check(
            "R",
            f"{test} passes unchanged ({run.returncode} {run.stdout[-160:]})",
            run.returncode == 0,
        )


def regression_0706_suite() -> None:
    """Law 15: this slice changed `base_artifact_loading.py` (the job checks became optional for
    `verify_base_artifact`), so the FTF-0706 proof runs here unchanged as a regression: CI runs only
    the proofs a change touches, and its mutants must be killed by this file too."""
    import logging

    logging.disable(logging.CRITICAL)
    before = len(t6.FAILURES)
    for suite in (
        t6.acceptance_suite,
        t6.hardening_suite,
        t6.record_suite,
        t6.remote_code_suite,
        t6.consistency_suite,
        t6.fail_closed_suite,
        t6.workspace_suite,
    ):
        suite()
    logging.disable(logging.NOTSET)
    failed = t6.FAILURES[before:]
    check("R", f"the FTF-0706 proof passes unchanged ({failed[:3]})", failed == [])


# ---------------------------------------------------------------------------------------------
# G: migration 0047 as the SQL it renders (alembic --sql, offline: no server needed). Every
#    statement equals the reviewed text; Law 18 is restated independently below.
# ---------------------------------------------------------------------------------------------

EXPECTED_UP: tuple[str, ...] = (
    "CREATE TABLE auto_model_facts ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, trainable_artifact_id UUID NOT NULL, weights_digest VARCHAR(71) NOT NULL, derivation_version VARCHAR(32) NOT NULL, model_family VARCHAR(64) NOT NULL, parameter_count BIGINT NOT NULL, max_context_tokens INTEGER NOT NULL, method_support JSONB NOT NULL, quantization_support JSONB NOT NULL, supports_gradient_checkpointing BOOLEAN NOT NULL, tokenizer_json_sha256 VARCHAR(64) NOT NULL, chat_template_sha256 VARCHAR(64) NOT NULL, source_files JSONB NOT NULL, source_files_sha256 VARCHAR(64) NOT NULL, recorded_by VARCHAR(200) NOT NULL, recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, PRIMARY KEY (id), CONSTRAINT fk_auto_model_facts_artifact FOREIGN KEY(organization_id, trainable_artifact_id) REFERENCES trainable_artifacts (organization_id, id) ON DELETE RESTRICT, CONSTRAINT uq_auto_model_facts_artifact_digest UNIQUE (organization_id, trainable_artifact_id, weights_digest, derivation_version), CONSTRAINT ck_auto_model_facts_numbers CHECK (parameter_count > 0 AND max_context_tokens > 0), CONSTRAINT ck_auto_model_facts_digests CHECK (weights_digest ~ '^sha256:[0-9a-f]{64}$' AND source_files_sha256 ~ '^[0-9a-f]{64}$' AND tokenizer_json_sha256 ~ '^[0-9a-f]{64}$' AND chat_template_sha256 ~ '^[0-9a-f]{64}$'), CONSTRAINT ck_auto_model_facts_shape CHECK (jsonb_typeof(method_support) = 'array' AND jsonb_typeof(quantization_support) = 'array' AND jsonb_typeof(source_files) = 'array' AND jsonb_array_length(source_files) > 0 AND length(model_family) > 0), CONSTRAINT fk_auto_model_facts_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE TABLE auto_token_statistics ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, project_id UUID NOT NULL, split_manifest_id UUID NOT NULL, frozen_manifest_sha256 VARCHAR(64) NOT NULL, tokenizer_revision VARCHAR(200) NOT NULL, tokenizer_json_sha256 VARCHAR(64) NOT NULL, chat_template_sha256 VARCHAR(64) NOT NULL, record_count INTEGER NOT NULL, p50_tokens INTEGER NOT NULL, p95_tokens INTEGER NOT NULL, max_tokens INTEGER NOT NULL, records_over JSONB NOT NULL, report_sha256 VARCHAR(64) NOT NULL, recorded_by VARCHAR(200) NOT NULL, recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, PRIMARY KEY (id), CONSTRAINT fk_auto_token_statistics_manifest FOREIGN KEY(organization_id, split_manifest_id) REFERENCES dataset_split_manifests (organization_id, id) ON DELETE RESTRICT, CONSTRAINT fk_auto_token_statistics_project FOREIGN KEY(organization_id, project_id) REFERENCES projects (organization_id, id) ON DELETE RESTRICT, CONSTRAINT uq_auto_token_statistics_manifest_tokenizer UNIQUE (organization_id, split_manifest_id, tokenizer_revision, tokenizer_json_sha256, chat_template_sha256), CONSTRAINT ck_auto_token_statistics_numbers CHECK (record_count > 0 AND p50_tokens > 0 AND p50_tokens <= p95_tokens AND p95_tokens <= max_tokens AND jsonb_typeof(records_over) = 'array'), CONSTRAINT ck_auto_token_statistics_identity CHECK (frozen_manifest_sha256 ~ '^[0-9a-f]{64}$' AND tokenizer_json_sha256 ~ '^[0-9a-f]{64}$' AND chat_template_sha256 ~ '^[0-9a-f]{64}$' AND report_sha256 ~ '^[0-9a-f]{64}$' AND length(tokenizer_revision) > 0), CONSTRAINT fk_auto_token_statistics_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE TABLE worker_hardware_profiles ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, worker_id VARCHAR(200) NOT NULL, status VARCHAR(16) NOT NULL, failed_probe VARCHAR(64), profile_json JSONB NOT NULL, profile_sha256 VARCHAR(64) NOT NULL, recorded_by VARCHAR(200) NOT NULL, recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, expires_at TIMESTAMP WITH TIME ZONE NOT NULL, PRIMARY KEY (id), CONSTRAINT ck_worker_hardware_profiles_status CHECK ((status = 'SUPPORTED' AND failed_probe IS NULL) OR (status = 'BLOCKED' AND failed_probe IS NOT NULL AND length(failed_probe) > 0)), CONSTRAINT ck_worker_hardware_profiles_shape CHECK (expires_at > recorded_at AND length(worker_id) > 0 AND profile_sha256 ~ '^[0-9a-f]{64}$' AND jsonb_typeof(profile_json) = 'object' AND profile_json->>'status' = status), CONSTRAINT fk_worker_hardware_profiles_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE INDEX ix_auto_model_facts_organization_id ON auto_model_facts (organization_id);",
    "CREATE INDEX ix_auto_token_statistics_organization_id ON auto_token_statistics (organization_id);",
    "CREATE INDEX ix_worker_hardware_profiles_organization_id ON worker_hardware_profiles (organization_id);",
    "CREATE INDEX ix_worker_hardware_profiles_org_recorded ON worker_hardware_profiles (organization_id, recorded_at);",
    "CREATE FUNCTION auto_model_facts_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE a_status text; a_license timestamptz; a_digest text; BEGIN SELECT status, license_accepted_at, weights_digest INTO a_status, a_license, a_digest FROM trainable_artifacts WHERE id = NEW.trainable_artifact_id AND organization_id = NEW.organization_id; IF a_status IS DISTINCT FROM 'ready' OR a_license IS NULL OR a_digest IS DISTINCT FROM NEW.weights_digest THEN RAISE EXCEPTION 'model facts name a ready licensed artifact at its current digest' USING ERRCODE = 'check_violation', CONSTRAINT = 'tr_auto_model_facts_artifact'; END IF; RETURN NEW; END $$;",
    "CREATE FUNCTION auto_token_statistics_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE m_status text; m_frozen text; m_project uuid; BEGIN SELECT status, frozen_manifest_sha256, project_id INTO m_status, m_frozen, m_project FROM dataset_split_manifests WHERE id = NEW.split_manifest_id AND organization_id = NEW.organization_id; IF m_status IS DISTINCT FROM 'locked' OR m_project IS DISTINCT FROM NEW.project_id OR m_frozen IS DISTINCT FROM NEW.frozen_manifest_sha256 THEN RAISE EXCEPTION 'token statistics name a locked manifest of their project at its frozen hash' USING ERRCODE = 'check_violation', CONSTRAINT = 'tr_auto_token_statistics_manifest'; END IF; RETURN NEW; END $$;",
    "CREATE FUNCTION auto_config_inputs_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'auto_config_input_immutable' USING ERRCODE = '23514'; END $$;",
    "CREATE TRIGGER auto_model_facts_insert_guard BEFORE INSERT ON auto_model_facts FOR EACH ROW EXECUTE FUNCTION auto_model_facts_insert_guard();",
    "CREATE TRIGGER auto_token_statistics_insert_guard BEFORE INSERT ON auto_token_statistics FOR EACH ROW EXECUTE FUNCTION auto_token_statistics_insert_guard();",
    "CREATE TRIGGER auto_model_facts_immutable BEFORE UPDATE OR DELETE ON auto_model_facts FOR EACH ROW EXECUTE FUNCTION auto_config_inputs_immutable();",
    'GRANT SELECT, INSERT ON auto_model_facts TO "sovra_app";',
    "ALTER TABLE auto_model_facts ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE auto_model_facts FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON auto_model_facts FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    "CREATE TRIGGER auto_token_statistics_immutable BEFORE UPDATE OR DELETE ON auto_token_statistics FOR EACH ROW EXECUTE FUNCTION auto_config_inputs_immutable();",
    'GRANT SELECT, INSERT ON auto_token_statistics TO "sovra_app";',
    "ALTER TABLE auto_token_statistics ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE auto_token_statistics FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON auto_token_statistics FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    "CREATE TRIGGER worker_hardware_profiles_immutable BEFORE UPDATE OR DELETE ON worker_hardware_profiles FOR EACH ROW EXECUTE FUNCTION auto_config_inputs_immutable();",
    'GRANT SELECT, INSERT ON worker_hardware_profiles TO "sovra_app";',
    "ALTER TABLE worker_hardware_profiles ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE worker_hardware_profiles FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON worker_hardware_profiles FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    "UPDATE alembic_version SET version_num='0047_auto_config_inputs' WHERE alembic_version.version_num = '0046_review_exports';",
)

EXPECTED_DOWN: tuple[str, ...] = (
    "DROP POLICY IF EXISTS tenant_isolation ON worker_hardware_profiles;",
    'REVOKE ALL ON worker_hardware_profiles FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS worker_hardware_profiles_immutable ON worker_hardware_profiles;",
    "DROP POLICY IF EXISTS tenant_isolation ON auto_token_statistics;",
    'REVOKE ALL ON auto_token_statistics FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS auto_token_statistics_immutable ON auto_token_statistics;",
    "DROP POLICY IF EXISTS tenant_isolation ON auto_model_facts;",
    'REVOKE ALL ON auto_model_facts FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS auto_model_facts_immutable ON auto_model_facts;",
    "DROP TRIGGER IF EXISTS auto_token_statistics_insert_guard ON auto_token_statistics;",
    "DROP TRIGGER IF EXISTS auto_model_facts_insert_guard ON auto_model_facts;",
    "DROP FUNCTION IF EXISTS auto_config_inputs_immutable();",
    "DROP FUNCTION IF EXISTS auto_token_statistics_insert_guard();",
    "DROP FUNCTION IF EXISTS auto_model_facts_insert_guard();",
    "DROP INDEX ix_worker_hardware_profiles_org_recorded;",
    "DROP INDEX ix_worker_hardware_profiles_organization_id;",
    "DROP TABLE worker_hardware_profiles;",
    "DROP INDEX ix_auto_token_statistics_organization_id;",
    "DROP TABLE auto_token_statistics;",
    "DROP INDEX ix_auto_model_facts_organization_id;",
    "DROP TABLE auto_model_facts;",
    "UPDATE alembic_version SET version_num='0046_review_exports' WHERE alembic_version.version_num = '0047_auto_config_inputs';",
)


def _rendered(action: str, revisions: str) -> list[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    check("G", f"alembic {action} --sql exits 0 ({result.stderr[-200:]})", result.returncode == 0)
    blocks = [" ".join(b.split()) for b in result.stdout.split("\n\n")]
    return [b for b in blocks if b and not b.startswith("--") and b not in ("BEGIN;", "COMMIT;")]


def migration_suite() -> None:
    up = _rendered("upgrade", "0046_review_exports:0047_auto_config_inputs")
    check(
        "G",
        f"upgrade renders exactly the reviewed statements ({len(up)})",
        tuple(up) == EXPECTED_UP,
    )
    for want, got in zip(EXPECTED_UP, up, strict=False):
        if want != got:
            check("G", f"first differing statement: wanted {want[:160]!r} got {got[:160]!r}", False)
            break
    down = _rendered("downgrade", "0047_auto_config_inputs:0046_review_exports")
    check(
        "G",
        f"downgrade renders exactly the reviewed statements ({len(down)})",
        tuple(down) == EXPECTED_DOWN,
    )
    flat = " ".join(up)
    tenant = (
        "organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
    )
    for table in ("auto_model_facts", "auto_token_statistics", "worker_hardware_profiles"):
        check(
            "G",
            f"Law 18 on {table}: RLS enabled and forced, a tenant policy, SELECT + INSERT only",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;" in up
            and f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;" in up
            and f"CREATE POLICY tenant_isolation ON {table} FOR ALL USING ({tenant}) WITH CHECK ({tenant});"
            in up
            and f'GRANT SELECT, INSERT ON {table} TO "sovra_app";' in up,
        )
    check(
        "G",
        "no allow-all policy and no wider grant",
        "USING (true)" not in flat
        and not re.search(r"GRANT [^;]*(DELETE|UPDATE|TRUNCATE|ALL)", flat),
    )
    check(
        "G",
        "the chain is 0046_review_exports -> 0047",
        "'0047_auto_config_inputs' WHERE alembic_version.version_num = '0046_review_exports'"
        in up[-1],
    )


# ---------------------------------------------------------------------------------------------
# W: wiring
# ---------------------------------------------------------------------------------------------


def wiring_suite() -> None:
    for symbol, caller in (
        ("RecordedAutoInputs", "apps/api/app/training/training_experiment_store.py"),
        ("record_model_facts", "workers/training/auto_input_recording.py"),
        ("record_token_statistics", "workers/training/auto_input_recording.py"),
        ("record_hardware_profile", "workers/training/auto_input_recording.py"),
        ("record_artifact_inputs", "workers/training/__main__.py"),
        ("record_hardware_profile_result", "workers/training/__main__.py"),
        ("verify_base_artifact", "workers/training/auto_input_recording.py"),
        ("derive_model_facts", "workers/training/auto_input_recording.py"),
    ):
        callers = find_callers(symbol, SOURCE_ROOTS)
        check("W", f"{symbol} has the live caller {caller} ({callers})", caller in callers)
    store_tree = ast.parse(
        (ROOT / "apps/api/app/training/training_experiment_store.py").read_text()
    )
    defaults = [
        n
        for n in ast.walk(store_tree)
        if isinstance(n, ast.FunctionDef) and n.name == "create_training_experiment"
    ]
    kw = {
        a.arg: d
        for a, d in zip(defaults[0].args.kwonlyargs, defaults[0].args.kw_defaults, strict=True)
    }
    check(
        "W",
        "the store's auto_inputs default is None (then the recorded provider)",
        isinstance(kw.get("auto_inputs"), ast.Constant) and kw["auto_inputs"].value is None,
    )
    text = (ROOT / "apps/api/app/training/training_experiment_store.py").read_text()
    check(
        "W",
        "None means RecordedAutoInputs over the request's own session and context",
        _wires_recorded(text),
    )
    check(
        "W",
        "the empty provider is no longer the production default anywhere in apps/",
        not any("NO_RECORDED_AUTO_INPUTS" in p.read_text() for p in (ROOT / "apps").rglob("*.py")),
    )
    exposure = subprocess.run(
        [
            sys.executable,
            "scripts/data_exposure_check.py",
            "--backends",
            "postgres_rls,s3_identity",
            "--fail-on-exposure",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    check(
        "W",
        f"data_exposure_check (CI flags) passes with migration 0047 ({exposure.stdout[-300:]})",
        exposure.returncode == 0,
    )
    migration = (ROOT / "apps/api/alembic/versions/0047_auto_config_inputs.py").read_text()
    check(
        "W",
        "the migration chains on 0046_review_exports and forces RLS with a tenant policy on all three tables",
        'down_revision = "0046_review_exports"' in migration
        and "FORCE ROW LEVEL SECURITY" in migration
        and "USING (organization_id = {_TENANT})" in migration
        and migration.count("FORCE ROW LEVEL SECURITY") == 3,
    )


# ---------------------------------------------------------------------------------------------
# F: faults turn RED
# ---------------------------------------------------------------------------------------------


def _facts_correct(module: ModuleType) -> bool:
    """The M predicate on a (possibly patched) derivation module."""
    tensors = llama_tensors()
    loaded = verify(build(llama_files(tensors)))
    facts = module.derive_model_facts(loaded)
    i8 = module.derive_model_facts(verify(build(llama_files(llama_tensors("I8")))))
    return (
        facts.parameter_count == param_count(tensors)
        and facts.max_context_tokens == CONTEXT
        and i8.quantization_support == ()
        and "qlora" not in i8.method_support
    )


def _refuses_changed_bytes(module: ModuleType) -> bool:
    loaded = verify(build())
    path = Path(loaded.directory) / "config.json"
    path.write_bytes(config_json(max_position_embeddings=999999))
    try:
        module.derive_model_facts(loaded)
    except module.AutoInputDerivationError as exc:
        return exc.code == "source_file_changed"
    return False


def _refuses_missing_context(module: ModuleType) -> bool:
    try:
        module.derive_model_facts(verify(build(llama_files(max_position_embeddings=...))))
    except module.AutoInputDerivationError as exc:
        return exc.code == "context_limit_unknown"
    return False


def fault_suite() -> None:
    check(
        "F",
        "the real module passes every fault predicate",
        _facts_correct(deriv) and _refuses_changed_bytes(deriv) and _refuses_missing_context(deriv),
    )
    faults: list[tuple[str, list[tuple[str, str]], Callable[[ModuleType], bool]]] = [
        (
            "parameter count from config hidden_size x layers instead of the tensor shapes",
            [
                (
                    "    parameters = sum(\n        prod(info.shape) for _file, header in loaded.weights for _name, info in header.tensors\n    )\n",
                    "    parameters = loaded.model_config.hidden_size * loaded.model_config.num_hidden_layers\n",
                )
            ],
            _facts_correct,
        ),
        (
            "facts read from unverified bytes (the sha256 comparison skipped)",
            [
                (
                    '    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), want):\n        raise AutoInputDerivationError("source_file_changed")\n',
                    "",
                )
            ],
            _refuses_changed_bytes,
        ),
        (
            "a missing context limit defaulted to 2048",
            [
                (
                    '    context = config.get("max_position_embeddings")\n',
                    '    context = config.get("max_position_embeddings", 2048)\n',
                )
            ],
            _refuses_missing_context,
        ),
        (
            "QLoRA offered whatever the stored dtype",
            [("    if unquantized:\n", "    if True:\n")],
            _facts_correct,
        ),
    ]
    for index, (label, patches, predicate) in enumerate(faults):
        mutant = load_copy(DERIVATION_PATH, f"ftf0702p2_fault_{index}", patches)
        try:
            held = predicate(mutant)
        except Exception:  # noqa: BLE001  # a crash is also RED
            held = False
        check("F", f"fault RED: {label}", held is False)
    store_text = (ROOT / "apps/api/app/training/training_experiment_store.py").read_text()
    mutated = store_text.replace(
        "provider = auto_inputs or RecordedAutoInputs(session, context)",
        "provider = auto_inputs or NO_RECORDED_AUTO_INPUTS",
    )
    check(
        "F",
        "fault RED: the store falls back to the empty provider (the W wiring predicate)",
        mutated != store_text and _wires_recorded(store_text) and not _wires_recorded(mutated),
    )


def _wires_recorded(store_text: str) -> bool:
    """The W predicate, shared with its fault: None resolves to the recorded provider over the
    request's own session and context, and the empty provider is not the fallback."""
    return (
        "provider = auto_inputs or RecordedAutoInputs(session, context)" in store_text
        and "NO_RECORDED_AUTO_INPUTS" not in store_text
    )


def boundary_routing_suite() -> None:
    """FTF-H027-P4b requalification: the AUTO-input path verifies the base artifact through
    the boundary-aware fetch by default (the declared `training` surface when a private
    boundary is configured), never a bare `guarded_fetch`."""
    import inspect

    from workers.training import auto_input_recording as air

    defaults = [
        p.default
        for fn in (air.record_artifact_inputs, bal.verify_base_artifact)
        for p in inspect.signature(fn).parameters.values()
        if p.name == "fetch"
    ]
    check(
        "W",
        "AUTO-input recording and verification default to the boundary-aware fetch",
        defaults == [bal._fetch_in_boundary] * 2,
    )


def main() -> int:
    verify_suite()
    facts_suite()
    refusal_suite()
    tokenizer_suite()
    hardware_suite()
    store_suite()
    db_suite()
    cli_suite()
    cli_inprocess_suite()
    impact_suite()
    derivation_edges_suite()
    recording_suite()
    regression_0706_suite()
    entry_regression_suite()
    migration_suite()
    wiring_suite()
    fault_suite()
    boundary_routing_suite()
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks")
        return 1
    print(f"OK {CID}: {CHECKS[0]} checks")
    return 0


if __name__ == "__main__" and os.environ.get("FTF_0702_P2_NO_MAIN") != "1":
    sys.exit(main())
