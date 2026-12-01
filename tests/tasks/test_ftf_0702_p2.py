#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,no-untyped-def"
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
import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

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
    t6.check  # the FTF-0706 double is used unchanged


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
            "string max_position_embeddings",
            {"max_position_embeddings": "4096"},
            "context_limit_unknown",
        ),
    ):
        got = code_of(lambda over=over: facts_of(llama_files(**over)))
        check("N", f"{label}: {code} ({got})", got == code)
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
    for label, over in (
        ("a source digest that does not recompute", {"source_files_sha256": "0" * 64}),
        ("another derivation version", {"derivation_version": "model_facts.v0"}),
        ("a bool parameter count", {"parameter_count": True}),
        ("a bare digest", {"weights_digest": facts.weights_digest[len("sha256:") :]}),
        ("a list method support", {"method_support": ["lora"]}),
        ("no source files", {"source_files": ()}),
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
        "provider = auto_inputs or RecordedAutoInputs(session, context)" in text,
    )
    check(
        "W",
        "the empty provider is no longer the production default anywhere in apps/",
        not any("NO_RECORDED_AUTO_INPUTS" in p.read_text() for p in (ROOT / "apps").rglob("*.py")),
    )
    exposure = subprocess.run(
        [sys.executable, "scripts/data_exposure_check.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    check(
        "W",
        f"data_exposure_check passes with migration 0045 ({exposure.stdout[-300:]})",
        exposure.returncode == 0,
    )
    migration = (ROOT / "apps/api/alembic/versions/0045_auto_config_inputs.py").read_text()
    check(
        "W",
        "the migration chains on 0044 and forces RLS with a tenant policy on all three tables",
        'down_revision = "0044_compute_device_leases"' in migration
        and "FORCE ROW LEVEL SECURITY" in migration
        and "USING (organization_id = {_TENANT})" in migration,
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
        mutated != store_text
        and "provider = auto_inputs or RecordedAutoInputs(session, context)" not in mutated,
    )


def main() -> int:
    verify_suite()
    facts_suite()
    refusal_suite()
    tokenizer_suite()
    hardware_suite()
    store_suite()
    cli_suite()
    wiring_suite()
    fault_suite()
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks")
        return 1
    print(f"OK {CID}: {CHECKS[0]} checks")
    return 0


if __name__ == "__main__" and os.environ.get("FTF_0702_P2_NO_MAIN") != "1":
    sys.exit(main())
