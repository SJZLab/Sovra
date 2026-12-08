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
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Final

from app.model_versions.import_artifact_validators import SafetensorsHeader, TensorInfo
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
    "gate_inputs_of",
    "judge_launch_gate",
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
    # FTF-R003-P4-F1, the launch gate re-judged by `training-job run`:
    "bf16_not_proven": "blocked",
    "launch_gate_missing": "blocked",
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


# -- the launch gate, recorded at compile and re-judged on the leased device (FTF-R003-P4-F1) ----

LAUNCH_GATE_FORMAT: Final = 1
_DOC_HYPER: Final = ("micro_batch_size", "max_seq_length", "gradient_checkpointing")


def gate_inputs_of(doc: Mapping[str, Any], base: LoadedBaseArtifact) -> dict[str, Any] | None:
    """The launch gate's device-independent inputs, recorded by the compile in the job's manifest
    (so the manifest digest covers them) for a job that needs one: 4-bit (`qlora`) or a bf16
    compute dtype. None for any other job. Holds the configuration the gate reads, the base
    artifact's `model_facts.v1` facts derived from its verified bytes (or the derivation's refusal
    code) and the target modules' tensor dtypes and shapes from its verified headers."""
    precision = doc["precision"]
    if doc["method"] != "qlora" and precision["compute_dtype"] != "bf16":
        return None
    try:
        facts: dict[str, Any] | None = asdict(derive_model_facts(base))
        facts_error = None
    except AutoInputDerivationError as error:
        facts, facts_error = None, error.code
    modules = tuple(doc["adapter"]["target_modules"])
    tensors = sorted(
        [name, info.dtype, list(info.shape)]
        for _file, header in base.weights
        for name, info in header.tensors
        if any(name.endswith(f".{module}.weight") for module in modules)
    )
    return {
        "format": LAUNCH_GATE_FORMAT,
        "doc": {
            "method": doc["method"],
            "precision": dict(precision),
            "adapter": {"target_modules": list(modules)},
            "hyperparameters": {k: doc["hyperparameters"][k] for k in _DOC_HYPER},
        },
        "model_facts": facts,
        "model_facts_error": facts_error,
        "target_tensors": tensors,
    }


def _facts_from(recorded: Mapping[str, Any]) -> DerivedModelFacts:
    values = dict(recorded)
    for key in ("method_support", "quantization_support"):
        values[key] = tuple(values[key])
    values["source_files"] = tuple(tuple(pair) for pair in values["source_files"])
    return DerivedModelFacts(**values)


def judge_launch_gate(
    gate: Mapping[str, Any] | None,
    compiled_config: Mapping[str, Any],
    profile: SupportedNvidiaProfile | None,
) -> QloraEligibility | None:
    """Re-judges a compiled job on the device actually leased (`profile`: the worker's stored
    SUPPORTED profile, narrowed to the leased GPU) before anything starts. What the job asks for
    is read from the compiled Axolotl config itself (hash-bound): a 4-bit job is judged by
    `judge_qlora_eligibility` on the recorded inputs, a bf16 job needs bf16 proven on the device
    (`bf16_not_proven`), and either without recorded inputs is `launch_gate_missing` (never run on
    trust). Any other job needs no gate (None). Raises `QloraIneligible`."""
    quantized = compiled_config.get("adapter") == "qlora" or (
        compiled_config.get("load_in_4bit") is True
    )
    bf16 = compiled_config.get("bf16") is True
    if not quantized and not bf16:
        return None
    if type(gate) is not dict or gate.get("format") != LAUNCH_GATE_FORMAT:
        raise _refuse("launch_gate_missing", "job_compiled_without_its_launch_gate")
    if profile is None:
        raise _refuse("qlora_device_unsupported", "no_qualified_gpu")
    if bf16 and profile.bf16_supported is not True:
        raise _refuse("bf16_not_proven", "bf16_not_proven_on_the_leased_device")
    if not quantized:
        return None
    try:
        if gate["model_facts"] is None:
            raise _refuse("qlora_model_unsupported", f"model_facts_{gate['model_facts_error']}")
        header = SafetensorsHeader(
            tensors=tuple(
                (name, TensorInfo(dtype=dtype, shape=tuple(shape), begin=0, end=0))
                for name, dtype, shape in gate["target_tensors"]
            ),
            metadata=(),
            header_size=0,
            data_size=0,
        )
        return judge_qlora_eligibility(
            gate["doc"], _facts_from(gate["model_facts"]), (("compiled.json", header),), profile
        )
    except (KeyError, TypeError, ValueError):
        # Recorded by the compile and covered by the manifest digest: unreadable here means it
        # was never a launch gate this worker can judge, and an unjudged job never runs.
        raise _refuse("launch_gate_missing", "launch_gate_unreadable") from None
