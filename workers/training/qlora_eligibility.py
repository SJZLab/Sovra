"""QLoRA eligibility before launch (FTF-0709-P1; FINE_TUNING_FACTORY_RELEASE_1.md Sections 13-17,
19, 68 and 77-80; AF-17).

`judge_qlora_eligibility` decides, before any trainer is launched, whether one resolved QLoRA job
may run on the GPUs the worker's FTF-0705 validation qualified. It reads only real, recorded facts:

- the resolved `training_config.v1` document (FTF-0701): method `qlora`, quantization `nf4`, the
  compute dtype, the adapter's target modules, micro batch, sequence length and gradient
  checkpointing;
- the `SupportedNvidiaProfile` the same run's `validate_nvidia_environment` returned (FTF-0705):
  the qualified devices' compute capability and total memory, and whether bf16 was proven on them;
- the verified base artifact the job prepared (FTF-0706 `LoadedBaseArtifact`): its `model_facts.v1`
  facts (FTF-0702 `derive_model_facts`, from the verified bytes only) and its tensor headers.

Checks, in order; the first failure raises `QloraIneligible` with a typed code, and nothing is
launched:

1. `qlora_config_invalid` -- the document is not a QLoRA job quantized to `nf4`.
2. `qlora_compute_dtype_unsupported` -- the compute dtype is not one this Factory qualifies for
   QLoRA (`bf16` or `fp16`; a 4-bit run computing in `fp32` is not qualified), or it is `bf16` and
   the profile did not prove bf16 on the qualified devices.
3. `qlora_device_unsupported` -- no qualified GPU, or one whose compute capability is below
   `QLORA_MIN_COMPUTE_CAPABILITY` (SM 7.5: the pinned bitsandbytes 0.50.2 lists SM60 as the minimum
   and SM75 as recommended for NVIDIA, and its own `CUDASpecs.has_imma` is `>= (7, 5)`; the Factory
   qualifies the recommended floor, not the minimum).
4. `qlora_model_unsupported` -- the base artifact's facts do not support `qlora` / `nf4` (the
   family's architecture is not one `model_facts.v1` knows, or a target weight is already stored
   quantized: 4-bit NF4 needs BF16 / F16 / F32 input), or a target module the configuration names
   has no 2-D, unquantized `*.<module>.weight` tensor in the verified headers. A pre-quantized
   checkpoint (`quantization_config` in `config.json`) never gets this far: the import refuses it
   (`quantization_unverified`, FTF-0306 import validators).
5. `qlora_memory_unverified` -- more than one qualified GPU: FTF-0702's memory rule is for one
   device and how a 4-bit model shards over several is not modelled, so the fit is unknown, and
   an unknown fit is never treated as ready.
6. `qlora_memory_overrun` -- the job's peak bytes under FTF-0702's own memory rule (`_peak_bytes`
   for `qlora`, the rule table's `usable_percent` of the device's total memory; never a second
   formula) exceed what the device may use.

What this gate cannot see -- whether the trainer really holds 4-bit weights once it has loaded
the model (a silent full-precision load is exactly the case the configuration alone cannot rule
out) -- is the in-trainer probe's job: the FTF-R003-P3 preflight child reports every LoRA module's
base layer, and `supervisor.check_preflight_report` refuses a QLoRA run unless each one is a
bitsandbytes `Linear4bit` holding NF4 weights on the GPU in the configured compute dtype
(`qlora_not_quantized`).

Pure and standard-library only (plus the Factory's own types): no GPU, file or network access.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from app.model_versions.import_artifact_validators import SafetensorsHeader
from workers.training.auto_config_rule_engine import _peak_bytes
from workers.training.auto_config_rule_table import RULE_SET_VERSION, RULE_TABLE
from workers.training.auto_input_derivation import (
    AutoInputDerivationError,
    DerivedModelFacts,
    derive_model_facts,
)
from workers.training.base_artifact_loading import LoadedBaseArtifact
from workers.training.nvidia_environment_validation import SupportedNvidiaProfile

__all__ = [
    "QLORA_COMPUTE_DTYPES",
    "QLORA_MIN_COMPUTE_CAPABILITY",
    "QloraEligibility",
    "QloraIneligible",
    "judge_qlora_eligibility",
    "qlora_eligibility_of",
]

QLORA_MIN_COMPUTE_CAPABILITY: Final = (7, 5)
# qualified QLoRA compute dtype -> whether it needs bf16 proven on the qualified devices
_NEEDS_BF16_PROOF: Final = MappingProxyType({"bf16": True, "fp16": False})
QLORA_COMPUTE_DTYPES: Final = tuple(_NEEDS_BF16_PROOF)
QLORA_QUANT_TYPE: Final = "nf4"
# 4-bit NF4 quantizes floating-point input only (the `model_facts.v1` rule's own set).
_UNQUANTIZED_DTYPES: Final = frozenset({"BF16", "F16", "F32"})

# code -> run state: what the hardware cannot do is `blocked` (another worker may run it); what
# the job or the model asks for that no worker may run is `failed`.
_STATE: Final = {
    "qlora_config_invalid": "failed",
    "qlora_compute_dtype_unsupported": "blocked",
    "qlora_device_unsupported": "blocked",
    "qlora_model_unsupported": "failed",
    "qlora_memory_unverified": "blocked",
    "qlora_memory_overrun": "blocked",
}


class QloraIneligible(Exception):
    """A QLoRA job that must not be launched here. The text is the stable code and reason only."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = _STATE[code]


@dataclass(frozen=True)
class QloraEligibility:
    """The facts the launch was allowed on (recorded with the run)."""

    quant_type: str
    compute_dtype: str
    device_index: int
    compute_capability: tuple[int, int]
    required_bytes: int
    usable_bytes: int
    memory_rule: str
    weights_digest: str


def _refuse(code: str, reason: str) -> QloraIneligible:
    return QloraIneligible(code, reason)


def _target_tensors(
    headers: Sequence[tuple[str, SafetensorsHeader]], module: str
) -> list[tuple[str, tuple[int, ...]]]:
    suffix = f".{module}.weight"
    return [
        (info.dtype, tuple(info.shape))
        for _file, header in headers
        for name, info in header.tensors
        if name.endswith(suffix)
    ]


def judge_qlora_eligibility(
    doc: Mapping[str, Any],
    facts: DerivedModelFacts,
    headers: Sequence[tuple[str, SafetensorsHeader]],
    profile: SupportedNvidiaProfile,
) -> QloraEligibility:
    """See the module docstring. `headers` are the verified base artifact's tensor headers."""
    precision = doc["precision"]
    if doc["method"] != "qlora" or precision["quantization"] != QLORA_QUANT_TYPE:
        raise _refuse("qlora_config_invalid", "qlora_requires_nf4_quantization")
    dtype = precision["compute_dtype"]
    needs_bf16_proof = _NEEDS_BF16_PROOF.get(dtype)
    if needs_bf16_proof is None:
        raise _refuse("qlora_compute_dtype_unsupported", "qlora_computes_in_bf16_or_fp16_only")
    if needs_bf16_proof and profile.bf16_supported is not True:
        raise _refuse("qlora_compute_dtype_unsupported", "bf16_not_proven_on_qualified_devices")
    by_index = {gpu.index: gpu for gpu in profile.gpus}
    qualified = [by_index[i] for i in profile.qualified_device_indices if i in by_index]
    if not qualified or len(qualified) != len(profile.qualified_device_indices):
        raise _refuse("qlora_device_unsupported", "no_qualified_gpu")
    for gpu in qualified:
        if tuple(gpu.compute_capability) < QLORA_MIN_COMPUTE_CAPABILITY:
            raise _refuse("qlora_device_unsupported", "compute_capability_below_qlora_floor")
    if "qlora" not in facts.method_support or QLORA_QUANT_TYPE not in facts.quantization_support:
        raise _refuse("qlora_model_unsupported", "base_artifact_does_not_support_nf4")
    for module in doc["adapter"]["target_modules"]:
        found = _target_tensors(headers, module)
        if not found:
            raise _refuse("qlora_model_unsupported", "target_module_not_in_base_weights")
        for tensor_dtype, shape in found:
            if len(shape) != 2 or tensor_dtype not in _UNQUANTIZED_DTYPES:
                raise _refuse("qlora_model_unsupported", "target_weight_not_quantizable")
    if len(qualified) != 1:
        raise _refuse("qlora_memory_unverified", "multi_device_memory_unmodelled")
    device = qualified[0]
    hyper = doc["hyperparameters"]
    required = _peak_bytes(
        "qlora",
        facts.parameter_count,
        hyper["micro_batch_size"] * hyper["max_seq_length"],
        hyper["gradient_checkpointing"],
    )
    usable = device.memory_total_bytes * RULE_TABLE["memory"]["usable_percent"] // 100
    if required > usable:
        raise _refuse("qlora_memory_overrun", "peak_bytes_exceed_usable_device_memory")
    return QloraEligibility(
        quant_type=QLORA_QUANT_TYPE,
        compute_dtype=dtype,
        device_index=device.index,
        compute_capability=tuple(device.compute_capability),  # type: ignore[arg-type]
        required_bytes=required,
        usable_bytes=usable,
        memory_rule=f"{RULE_SET_VERSION}:memory",
        weights_digest=facts.weights_digest,
    )


def qlora_eligibility_of(
    doc: Mapping[str, Any], base: LoadedBaseArtifact, profile: SupportedNvidiaProfile | None
) -> QloraEligibility:
    """The gate on a prepared job: the base artifact's `model_facts.v1` facts are derived from its
    verified bytes here (an underivable fact is `qlora_model_unsupported`, never a default). With
    no SUPPORTED profile (`None`) there is no qualified GPU: `qlora_device_unsupported`."""
    if profile is None:
        raise _refuse("qlora_device_unsupported", "no_qualified_gpu")
    try:
        facts = derive_model_facts(base)
    except AutoInputDerivationError as error:
        raise _refuse("qlora_model_unsupported", f"model_facts_{error.code}") from None
    return judge_qlora_eligibility(doc, facts, base.weights, profile)
