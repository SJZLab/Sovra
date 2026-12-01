"""AUTO input derivation from a verified base artifact (FTF-0702-P2; Sections 13, 15, 16 steps 4-5).

The FTF-0702 rule engine reads Section 13 model facts. This module derives exactly the facts
`auto_rules.v1` consumes, from the files FTF-0706 has already verified (every file fetched at its
pinned version and its sha256 compared with the manifest the approved `weights_digest` covers):

- `model_family`: `config.json` `model_type`, exactly as written;
- `parameter_count`: the sum, over every tensor of every safetensors header, of the product of its
  shape (the real tensor shapes; nothing is estimated from a name or a size class);
- `max_context_tokens`: `config.json` `max_position_embeddings` (a strict positive integer; absent
  or malformed is a refusal, never a default);
- `method_support`, `quantization_support`, `supports_gradient_checkpointing`: derivation rules of
  version `model_facts.v1` (below), read from the architecture and the tensor headers only.

`config.json` and `tokenizer_config.json` are read again from the job directory and their sha256
compared with the verified manifest entry before use, so a fact is never derived from bytes other
than the verified ones. Every fact is bound to the artifact id, its `weights_digest`, the
tokenizer identity (`tokenizer.json` sha256 and the chat template sha256) and the sha256 of every
source file it was derived from.

Derivation rules `model_facts.v1` (disclosed, versioned with the facts):

- A family is trainable by this version when its `config.json` `architectures` is exactly the one
  Hugging Face causal-LM class of that family (`_CAUSAL_LM_CLASS`), and the family is in the
  `auto_rules.v1` target-module table. Those transformers classes implement gradient
  checkpointing, so `supports_gradient_checkpointing` is that same condition.
- `lora` is supported when every target module the rule table names for the family is present as
  a 2-D `*.<module>.weight` tensor in the headers (the adapter has somewhere to attach).
- `qlora` and `nf4` are supported when, in addition, every one of those target weights is stored
  unquantized (`BF16`, `F16` or `F32`), the input 4-bit NF4 quantization requires.

Not derived (the engine does not consume them in `auto_rules.v1`): hidden size, layer count,
flash-attention support and VRAM recommendations.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from math import prod
from pathlib import Path
from typing import Any, Final

from workers.data.tokenization_analysis import ChatTemplateFastTokenizer
from workers.training.auto_config_rule_table import RULE_TABLE
from workers.training.base_artifact_loading import LoadedBaseArtifact
from workers.training.nvidia_environment_validation import (
    BlockedEnvironment,
    GpuDevice,
    ProbeOutcome,
    SupportedNvidiaProfile,
)

__all__ = [
    "MODEL_FACTS_DERIVATION_VERSION",
    "AutoInputDerivationError",
    "DerivedModelFacts",
    "HardwareResult",
    "analysis_tokenizer",
    "derive_model_facts",
    "hardware_profile_from_dict",
    "is_hardware_result",
]

# The FTF-0705 `validate-environment` result as the API stores and reads it back.
HardwareResult = SupportedNvidiaProfile | BlockedEnvironment

MODEL_FACTS_DERIVATION_VERSION: Final = "model_facts.v1"
_CAUSAL_LM_CLASS: Final = {
    "llama": "LlamaForCausalLM",
    "mistral": "MistralForCausalLM",
    "qwen2": "Qwen2ForCausalLM",
    "gemma": "GemmaForCausalLM",
}
_UNQUANTIZED_DTYPES: Final = frozenset({"BF16", "F16", "F32"})
_SOURCE_NAMES: Final = ("config.json", "tokenizer.json", "tokenizer_config.json")
_MAX_INT32: Final = 2**31 - 1


class AutoInputDerivationError(Exception):
    """A fact could not be derived from the verified bytes. The text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DerivedModelFacts:
    artifact_id: str
    weights_digest: str  # "sha256:<hex>", the approved digest the files were verified against
    derivation_version: str
    model_family: str
    parameter_count: int
    max_context_tokens: int
    method_support: tuple[str, ...]
    quantization_support: tuple[str, ...]
    supports_gradient_checkpointing: bool
    tokenizer_json_sha256: str
    chat_template_sha256: str
    source_files: tuple[tuple[str, str], ...]  # (path, sha256), sorted by path
    source_files_sha256: str


def _manifest_sha(loaded: LoadedBaseArtifact) -> dict[str, str]:
    return {f.path: f.sha256 for f in loaded.files}


def _verified_bytes(loaded: LoadedBaseArtifact, name: str, expected: Mapping[str, str]) -> bytes:
    """The bytes of `name` in the job directory, only if they are the verified manifest bytes."""
    want = expected.get(name)
    if want is None:
        raise AutoInputDerivationError("source_file_missing")
    try:
        body = (Path(loaded.directory) / name).read_bytes()
    except OSError:
        raise AutoInputDerivationError("source_file_missing") from None
    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), want):
        raise AutoInputDerivationError("source_file_changed")
    return body


def _json_object(body: bytes) -> dict[str, object]:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in items:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out

    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeDecodeError, ValueError):
        raise AutoInputDerivationError("source_file_unreadable") from None
    if type(value) is not dict:
        raise AutoInputDerivationError("source_file_unreadable")
    return value


def _target_weights(loaded: LoadedBaseArtifact, module: str) -> list[tuple[str, tuple[int, ...]]]:
    suffix = f".{module}.weight"
    return [
        (info.dtype, info.shape)
        for _file, header in loaded.weights
        for name, info in header.tensors
        if name.endswith(suffix)
    ]


def _method_facts(
    loaded: LoadedBaseArtifact, family: str
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    expected_class = _CAUSAL_LM_CLASS.get(family)
    modules = RULE_TABLE["target_modules"]["by_family"].get(family)
    architecture_ok = (
        expected_class is not None
        and modules is not None
        and loaded.model_config.architectures == (expected_class,)
    )
    if not architecture_ok:
        return (), (), False
    found = [_target_weights(loaded, m) for m in modules]
    attachable = all(found) and all(len(shape) == 2 for f in found for _dtype, shape in f)
    if not attachable:
        return (), (), architecture_ok
    unquantized = all(dtype in _UNQUANTIZED_DTYPES for f in found for dtype, _shape in f)
    if unquantized:
        return ("lora", "qlora"), ("nf4",), architecture_ok
    return ("lora",), (), architecture_ok


def derive_model_facts(loaded: LoadedBaseArtifact) -> DerivedModelFacts:
    """The `model_facts.v1` facts of one verified base artifact, or `AutoInputDerivationError`."""
    if type(loaded) is not LoadedBaseArtifact or not loaded.weights:
        raise AutoInputDerivationError("artifact_not_verified")
    expected = _manifest_sha(loaded)
    config = _json_object(_verified_bytes(loaded, "config.json", expected))
    _verified_bytes(loaded, "tokenizer_config.json", expected)
    _verified_bytes(loaded, "tokenizer.json", expected)
    family = loaded.model_config.model_type
    if type(family) is not str or not family or config.get("model_type") != family:
        raise AutoInputDerivationError("model_family_unknown")
    context = config.get("max_position_embeddings")
    if type(context) is not int or not 0 < context <= _MAX_INT32:
        raise AutoInputDerivationError("context_limit_unknown")
    parameters = sum(
        prod(info.shape) for _file, header in loaded.weights for _name, info in header.tensors
    )
    if parameters <= 0:
        raise AutoInputDerivationError("parameter_count_unknown")
    template_sha = loaded.tokenizer_config.chat_template_sha256
    if type(template_sha) is not str or len(template_sha) != 64:
        raise AutoInputDerivationError("chat_template_missing")
    methods, quantization, checkpointing = _method_facts(loaded, family)
    weight_names = sorted(name for name, _header in loaded.weights)
    index = "model.safetensors.index.json"
    indexed = [index] if expected.get(index) is not None else []
    names = sorted({*_SOURCE_NAMES, *weight_names, *indexed})
    source_files = tuple((name, expected[name]) for name in names)
    source_sha = hashlib.sha256(
        json.dumps([list(p) for p in source_files], separators=(",", ":")).encode()
    ).hexdigest()
    return DerivedModelFacts(
        artifact_id=loaded.artifact_id,
        weights_digest=loaded.weights_digest,
        derivation_version=MODEL_FACTS_DERIVATION_VERSION,
        model_family=family,
        parameter_count=parameters,
        max_context_tokens=context,
        method_support=methods,
        quantization_support=quantization,
        supports_gradient_checkpointing=checkpointing,
        tokenizer_json_sha256=expected["tokenizer.json"],
        chat_template_sha256=template_sha,
        source_files=source_files,
        source_files_sha256=source_sha,
    )


def analysis_tokenizer(loaded: LoadedBaseArtifact) -> ChatTemplateFastTokenizer:
    """The FTF-0510 exact analysis backend built from the verified `tokenizer.json` and chat
    template of this artifact, pinned to their verified digests."""
    expected = _manifest_sha(loaded)
    tokenizer_config = _json_object(_verified_bytes(loaded, "tokenizer_config.json", expected))
    _verified_bytes(loaded, "tokenizer.json", expected)
    template_sha = loaded.tokenizer_config.chat_template_sha256
    if type(template_sha) is not str:
        raise AutoInputDerivationError("chat_template_missing")
    try:
        return ChatTemplateFastTokenizer.from_resolved_files(
            Path(loaded.directory) / "tokenizer.json",
            tokenizer_config,
            expected_tokenizer_json_sha256=expected["tokenizer.json"],
            expected_chat_template_sha256=template_sha,
        )
    except Exception:  # noqa: BLE001  # any refusal of the pinned files is one coded refusal
        raise AutoInputDerivationError("tokenizer_unusable") from None


# -- the FTF-0705 result, stored and rebuilt -------------------------------------------------


def is_hardware_result(value: object) -> bool:
    return type(value) in (SupportedNvidiaProfile, BlockedEnvironment)


def _probes(items: Any) -> tuple[ProbeOutcome, ...]:
    # a non-list (a string, a mapping) fails on the first subscript below: TypeError
    return tuple(
        ProbeOutcome(probe=p["probe"], status=p["status"], code=p["code"], detail=p["detail"])
        for p in items
    )


def hardware_profile_from_dict(data: Mapping[str, Any]) -> HardwareResult:
    """Rebuild the FTF-0705 result from its stored `to_dict()` form, field for field."""
    if data["status"] == "BLOCKED":
        return BlockedEnvironment(
            status="BLOCKED",
            failed_probe=data["failed_probe"],
            code=data["code"],
            detail=data["detail"],
            failed_probes=tuple(data["failed_probes"]),
            probes=_probes(data["probes"]),
        )
    if data["status"] != "SUPPORTED":
        raise ValueError("status")
    gpus = tuple(
        GpuDevice(
            index=g["index"],
            name=g["name"],
            uuid=g["uuid"],
            driver_version=g["driver_version"],
            memory_total_bytes=g["memory_total_bytes"],
            memory_free_bytes=g["memory_free_bytes"],
            compute_capability=(g["compute_capability"][0], g["compute_capability"][1]),
        )
        for g in data["gpus"]
    )
    return SupportedNvidiaProfile(
        status="SUPPORTED",
        host_profile=data["host_profile"],
        in_container=data["in_container"],
        driver_version=data["driver_version"],
        cuda_version=data["cuda_version"],
        torch_version=data["torch_version"],
        gpus=gpus,
        qualified_device_indices=tuple(data["qualified_device_indices"]),
        bf16_supported=data["bf16_supported"],
        storage_path=data["storage_path"],
        storage_free_bytes=data["storage_free_bytes"],
        object_store_bucket=data["object_store_bucket"],
        probes=_probes(data["probes"]),
    )
