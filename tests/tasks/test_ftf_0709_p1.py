#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0709-P1 -- the QLoRA eligibility gate before launch and the in-trainer 4-bit probe.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0709_p1.py` (needs the `axolotl` extra of
workers/training, like the FTF-R003 task tests: the fixture is a tiny real Llama).

Suites:

- G (`qlora_eligibility.judge_qlora_eligibility`, pure): every typed refusal in its order, each
  boundary (compute capability 7.5, usable memory exactly reached), the run state each refusal
  carries, and the accepted facts.
- Q (`supervisor.check_quantization_facts`): the probe's facts against the compiled config: a QLoRA
  run whose trainer holds anything but NF4 `Linear4bit` weights on the GPU, computing in the
  configured dtype, is `qlora_not_quantized`; a LoRA run whose base layer is quantized is refused.
- W (wiring, Law 7): the live commands (`python -m workers.training training-job prepare` then
  `training-job run`, `--device cuda`, driven through tests/tasks/ftf_r003_live.py):
  `prepare` -> `qlora_eligibility_of` on the real prepared base artifact and the leased GPU's
  stored profile (the real FTF-0705 validation of a scripted host, narrowed to the one leased
  GPU as `SqlHardwareProfiles` returns it) before anything is compiled; `run` -> the recorded
  launch gate judged again (`judge_launch_gate`), then the supervisor's preflight probe and
  launch. A SIMULATED GPU only (FTF-0705's scripted host and a stand-in interpreter); production
  code never simulates one. What a real GPU must still show is owed
  (docs/certifications/gpu-owed.md rows listed in the PR body).
"""

from __future__ import annotations

import dataclasses
import functools
import importlib.util
import json
import os
import sys
import tempfile
import unittest.mock
from collections.abc import Callable
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

fix, t5 = t2.fix, t2.t5
import ftf_r003_live as live  # noqa: E402

# Imported by name so the mutation gate runs this file against mutants of every module it proves.
from workers.training import qlora_eligibility as qe  # noqa: E402
from workers.training import training_job, training_job_prepare  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import preflight_step  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.auto_config_rule_table import RULE_TABLE  # noqa: E402
from workers.training.auto_input_derivation import (  # noqa: E402
    AutoInputDerivationError,
    DerivedModelFacts,
)
from workers.training.nvidia_environment_validation import (  # noqa: E402
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)

from app.model_versions.import_artifact_validators import (  # noqa: E402
    SafetensorsHeader,
    TensorInfo,
)

FAILURES: list[str] = []
CID = "FTF-0709-P1"
GIB = 1024**3


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(
    label: str,
    action: Callable[[], object],
    code: str,
    reason: str | None = None,
    state: str | None = None,
    stage: str | None = None,
) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got} {exc})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", None)
            check(f"{label}: reason {reason} (got {said})", said == reason)
        if state is not None:
            check(f"{label}: state {state} (got {getattr(exc, 'state', None)})", exc.state == state)  # type: ignore[attr-defined]
        if stage is not None:
            # Which live command refused (`ftf_r003_live.Refused.stage`).
            told = getattr(exc, "stage", None)
            check(f"{label}: refused by `training-job {stage}` (got {told})", told == stage)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


# -- G: the gate ---------------------------------------------------------------------------------

MODULES = ("q_proj", "v_proj")


def doc(**over: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "method": "qlora",
        "precision": {"compute_dtype": "bf16", "quantization": "nf4"},
        "adapter": {"target_modules": list(MODULES)},
        "hyperparameters": {
            "micro_batch_size": 2,
            "max_seq_length": 512,
            "gradient_checkpointing": True,
        },
    }
    for key, value in over.items():
        section, _, field = key.partition("__")
        if field:
            document[section][field] = value
        else:
            document[section] = value
    return document


def facts(**over: Any) -> DerivedModelFacts:
    base = DerivedModelFacts(
        artifact_id="a",
        weights_digest="sha256:" + "ab" * 32,
        derivation_version="model_facts.v1",
        model_family="llama",
        parameter_count=1_000_000_000,
        max_context_tokens=4096,
        method_support=("lora", "qlora"),
        quantization_support=("nf4",),
        supports_gradient_checkpointing=True,
        tokenizer_json_sha256="0" * 64,
        chat_template_sha256="1" * 64,
        source_files=(),
        source_files_sha256="2" * 64,
    )
    return dataclasses.replace(base, **over)


def headers(
    dtype: str = "BF16", shape: tuple[int, ...] = (64, 64), modules: tuple[str, ...] = MODULES
) -> tuple[tuple[str, SafetensorsHeader], ...]:
    tensors = tuple(
        (f"model.layers.{layer}.self_attn.{m}.weight", TensorInfo(dtype, shape, 0, 1))
        for layer in (0, 1)
        for m in modules
    ) + (("model.embed_tokens.weight", TensorInfo("BF16", (32, 64), 0, 1)),)
    return (("model.safetensors", SafetensorsHeader(tensors, (), 1, 1)),)


def a100_profile() -> SupportedNvidiaProfile:
    root = Path(tempfile.mkdtemp(prefix="ftf0709-prof-"))
    probed = validate_nvidia_environment(
        t2.gpu_requirements(root), t2.scripted_gpu_host(root, total_gib=80)
    )
    assert isinstance(probed, SupportedNvidiaProfile), probed
    return probed


def with_gpus(profile: SupportedNvidiaProfile, **gpu: Any) -> SupportedNvidiaProfile:
    gpus = tuple(dataclasses.replace(g, **gpu) for g in profile.gpus)
    return dataclasses.replace(profile, gpus=gpus)


def peak(d: dict[str, Any], f: DerivedModelFacts) -> int:
    hyper = d["hyperparameters"]
    return qe._peak_bytes(
        "qlora",
        f.parameter_count,
        hyper["micro_batch_size"] * hyper["max_seq_length"],
        hyper["gradient_checkpointing"],
    )


def gate_suite() -> None:
    profile = a100_profile()
    check(
        "G0 the scripted A100 profile proves bf16 at capability 8.0",
        profile.bf16_supported is True and profile.gpus[0].compute_capability == (8, 0),
    )
    judge = qe.judge_qlora_eligibility
    ok = judge(doc(), facts(), headers(), profile)
    usable = profile.gpus[0].memory_total_bytes * RULE_TABLE["memory"]["usable_percent"] // 100
    check(
        "G1 an eligible QLoRA job is accepted with its facts",
        ok.quant_type == "nf4"
        and ok.compute_dtype == "bf16"
        and ok.device_index == 0
        and ok.compute_capability == (8, 0)
        and ok.usable_bytes == usable
        and ok.required_bytes == peak(doc(), facts())
        and 0 < ok.required_bytes <= usable
        and ok.memory_rule.endswith(":memory")
        and ok.weights_digest == facts().weights_digest,
    )
    check(
        "G1b fp16 is qualified too",
        judge(doc(precision__compute_dtype="fp16"), facts(), headers(), profile).compute_dtype
        == "fp16",
    )

    def refused(label: str, code: str, reason: str, state: str, *args: Any) -> None:
        expect(label, lambda: judge(*args), code, reason, state)

    refused(
        "G2 a LoRA document",
        "qlora_config_invalid",
        "qlora_requires_nf4_quantization",
        "failed",
        doc(method="lora"),
        facts(),
        headers(),
        profile,
    )
    refused(
        "G2b QLoRA without nf4",
        "qlora_config_invalid",
        "qlora_requires_nf4_quantization",
        "failed",
        doc(precision={"compute_dtype": "bf16", "quantization": "none"}),
        facts(),
        headers(),
        profile,
    )
    refused(
        "G3 fp32 compute",
        "qlora_compute_dtype_unsupported",
        "qlora_computes_in_bf16_or_fp16_only",
        "blocked",
        doc(precision__compute_dtype="fp32"),
        facts(),
        headers(),
        profile,
    )
    no_bf16 = dataclasses.replace(profile, bf16_supported=False)
    refused(
        "G3b bf16 not proven on the devices",
        "qlora_compute_dtype_unsupported",
        "bf16_not_proven_on_qualified_devices",
        "blocked",
        doc(),
        facts(),
        headers(),
        no_bf16,
    )
    check(
        "G3c fp16 runs where bf16 was not proven",
        judge(doc(precision__compute_dtype="fp16"), facts(), headers(), no_bf16).compute_dtype
        == "fp16",
    )
    for variant in ("BF16", " bf16", "bf16 ", "Fp16"):
        refused(
            f"G3d compute dtype {variant!r} is not a qualified spelling",
            "qlora_compute_dtype_unsupported",
            "qlora_computes_in_bf16_or_fp16_only",
            "blocked",
            doc(precision__compute_dtype=variant),
            facts(),
            headers(),
            profile,
        )
    refused(
        "G4 compute capability 7.0",
        "qlora_device_unsupported",
        "compute_capability_below_qlora_floor",
        "blocked",
        doc(precision__compute_dtype="fp16"),
        facts(),
        headers(),
        with_gpus(no_bf16, compute_capability=(7, 0)),
    )
    refused(
        "G4b compute capability 6.1",
        "qlora_device_unsupported",
        "compute_capability_below_qlora_floor",
        "blocked",
        doc(precision__compute_dtype="fp16"),
        facts(),
        headers(),
        with_gpus(no_bf16, compute_capability=(6, 1)),
    )
    check(
        "G4c compute capability 7.5 is the qualified floor",
        judge(
            doc(precision__compute_dtype="fp16"),
            facts(),
            headers(),
            with_gpus(no_bf16, compute_capability=(7, 5)),
        ).compute_capability
        == (7, 5),
    )
    refused(
        "G4d no qualified GPU",
        "qlora_device_unsupported",
        "no_qualified_gpu",
        "blocked",
        doc(),
        facts(),
        headers(),
        dataclasses.replace(profile, qualified_device_indices=()),
    )
    refused(
        "G4e a qualified index with no device record",
        "qlora_device_unsupported",
        "no_qualified_gpu",
        "blocked",
        doc(),
        facts(),
        headers(),
        dataclasses.replace(profile, qualified_device_indices=(0, 7)),
    )
    refused(
        "G5 facts without qlora",
        "qlora_model_unsupported",
        "base_artifact_does_not_support_nf4",
        "failed",
        doc(),
        facts(method_support=("lora",)),
        headers(),
        profile,
    )
    refused(
        "G5b facts without nf4",
        "qlora_model_unsupported",
        "base_artifact_does_not_support_nf4",
        "failed",
        doc(),
        facts(quantization_support=()),
        headers(),
        profile,
    )
    refused(
        "G5c a configured target module missing from the weights",
        "qlora_model_unsupported",
        "target_module_not_in_base_weights",
        "failed",
        doc(adapter={"target_modules": ["q_proj", "gate_proj"]}),
        facts(),
        headers(),
        profile,
    )
    refused(
        "G5d a target weight already quantized (I8)",
        "qlora_model_unsupported",
        "target_weight_not_quantizable",
        "failed",
        doc(),
        facts(),
        headers(dtype="I8"),
        profile,
    )
    refused(
        "G5e a target weight that is not 2-D",
        "qlora_model_unsupported",
        "target_weight_not_quantizable",
        "failed",
        doc(),
        facts(),
        headers(shape=(64,)),
        profile,
    )
    for dtype in ("F16", "F32"):
        check(
            f"G5f {dtype} target weights are quantizable",
            judge(doc(), facts(), headers(dtype=dtype), profile).quant_type == "nf4",
        )
    two = dataclasses.replace(
        profile,
        gpus=(profile.gpus[0], dataclasses.replace(profile.gpus[0], index=1)),
        qualified_device_indices=(0, 1),
    )
    refused(
        "G6 two qualified GPUs: the fit is unknown, never ready",
        "qlora_memory_unverified",
        "multi_device_memory_unmodelled",
        "blocked",
        doc(),
        facts(),
        headers(),
        two,
    )
    need = peak(doc(), facts())
    # usable = total * 90 // 100; the smallest total whose usable bytes reach `need` exactly fits
    total = -(-need * 100 // RULE_TABLE["memory"]["usable_percent"])
    exact = with_gpus(profile, memory_total_bytes=total)
    fits = judge(doc(), facts(), headers(), exact)
    check(
        "G7 a job that needs exactly the usable bytes fits",
        fits.usable_bytes >= need == fits.required_bytes,
    )
    short = with_gpus(profile, memory_total_bytes=total - 2)
    refused(
        "G7b one byte short of usable memory",
        "qlora_memory_overrun",
        "peak_bytes_exceed_usable_device_memory",
        "blocked",
        doc(),
        facts(),
        headers(),
        short,
    )
    refused(
        "G7c a 70B base on one 80 GiB card",
        "qlora_memory_overrun",
        "peak_bytes_exceed_usable_device_memory",
        "blocked",
        doc(
            hyperparameters={
                "micro_batch_size": 8,
                "max_seq_length": 4096,
                "gradient_checkpointing": False,
            }
        ),
        facts(parameter_count=70_000_000_000),
        headers(),
        profile,
    )
    expect(
        "G9 no SUPPORTED profile at the gate",
        lambda: qe.qlora_eligibility_of(doc(), None, None),  # type: ignore[arg-type]
        "qlora_device_unsupported",
        "no_qualified_gpu",
        "blocked",
    )
    with unittest.mock.patch.object(
        qe, "derive_model_facts", side_effect=AutoInputDerivationError("chat_template_missing")
    ):
        expect(
            "G10 an underivable model fact is refused, never defaulted",
            lambda: qe.qlora_eligibility_of(doc(), None, profile),  # type: ignore[arg-type]
            "qlora_model_unsupported",
            "model_facts_chat_template_missing",
            "failed",
        )
    # The overrun that comes only from activations: a 7B base, micro batch 4 x 4096 tokens and
    # gradient checkpointing OFF needs ~73.9 GiB under FTF-0702's rule, more than the 72 GiB an
    # 80 GiB card may use; the same job with checkpointing ON needs ~14.4 GiB and fits. The gate
    # must read the job's own checkpointing setting (pre-review F13).
    off = doc(
        hyperparameters={
            "micro_batch_size": 4,
            "max_seq_length": 4096,
            "gradient_checkpointing": False,
        }
    )
    on = doc(
        hyperparameters={
            "micro_batch_size": 4,
            "max_seq_length": 4096,
            "gradient_checkpointing": True,
        }
    )
    seven_b = facts(parameter_count=7_000_000_000)
    check(
        "G7d the activation-only case straddles the usable bytes",
        peak(on, seven_b) <= usable < peak(off, seven_b),
    )
    refused(
        "G7d with checkpointing off the activations overrun the card",
        "qlora_memory_overrun",
        "peak_bytes_exceed_usable_device_memory",
        "blocked",
        off,
        seven_b,
        headers(),
        profile,
    )
    check(
        "G7e the same job with checkpointing on fits",
        judge(on, seven_b, headers(), profile).required_bytes == peak(on, seven_b),
    )
    # order: the model is judged before the memory (a model that cannot be quantized is not a
    # memory question), the device before the model
    refused(
        "G8 device before model",
        "qlora_device_unsupported",
        "compute_capability_below_qlora_floor",
        "blocked",
        doc(),
        facts(method_support=("lora",)),
        headers(),
        with_gpus(profile, compute_capability=(7, 0)),
    )
    refused(
        "G8b model before memory",
        "qlora_model_unsupported",
        "base_artifact_does_not_support_nf4",
        "failed",
        doc(),
        facts(quantization_support=()),
        headers(),
        short,
    )


# -- Q: the in-trainer probe's facts -------------------------------------------------------------

LAYER = "base_model.model.model.layers.0.self_attn.q_proj"
GRADS = {f"{LAYER}.lora_A.default.weight": 0.0, f"{LAYER}.lora_B.default.weight": 0.5}
FOUR_BIT = {
    "base_class": "bitsandbytes.nn.modules.Linear4bit",
    "quant_type": "nf4",
    "compute_dtype": "torch.bfloat16",
    "weight_device": "cuda",
}
PLAIN = {
    "base_class": "torch.nn.modules.linear.Linear",
    "quant_type": None,
    "compute_dtype": None,
    "weight_device": "cpu",
}
QLORA_BF16 = {"load_in_4bit": True, "bf16": True, "fp16": False}
QLORA_FP16 = {"load_in_4bit": True, "bf16": False, "fp16": True}
LORA = {"load_in_4bit": False, "bf16": False, "fp16": False}


def quant_suite() -> None:
    judge = sv.check_quantization_facts

    def report(**layer: Any) -> dict[str, Any]:
        return {"quantization": {LAYER: layer}}

    judge(report(**FOUR_BIT), GRADS, QLORA_BF16)
    judge(report(**{**FOUR_BIT, "compute_dtype": "torch.float16"}), GRADS, QLORA_FP16)
    judge(report(**PLAIN), GRADS, LORA)
    judge(report(**{**PLAIN, "weight_device": "cuda"}), GRADS, LORA)
    check("Q0 correct 4-bit and full-precision facts pass", True)
    cases: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
        (
            "Q1 QLoRA trainer holds a plain Linear (silent full-precision load)",
            {**FOUR_BIT, **PLAIN},
            QLORA_BF16,
            "base_layer_is_not_4bit",
        ),
        (
            "Q1b QLoRA trainer holds an 8-bit layer",
            {**FOUR_BIT, "base_class": "bitsandbytes.nn.modules.Linear8bitLt"},
            QLORA_BF16,
            "base_layer_is_not_4bit",
        ),
        (
            "Q2 4-bit layer holding FP4",
            {**FOUR_BIT, "quant_type": "fp4"},
            QLORA_BF16,
            "weight_not_nf4_quantized",
        ),
        (
            "Q2b 4-bit layer with no quant state",
            {**FOUR_BIT, "quant_type": None},
            QLORA_BF16,
            "weight_not_nf4_quantized",
        ),
        (
            "Q3 4-bit weight on the CPU",
            {**FOUR_BIT, "weight_device": "cpu"},
            QLORA_BF16,
            "quantized_weight_not_on_gpu",
        ),
        (
            "Q4 computed in fp32 for a bf16 config",
            {**FOUR_BIT, "compute_dtype": "torch.float32"},
            QLORA_BF16,
            "compute_dtype_differs_from_config",
        ),
        (
            "Q4b computed in bf16 for an fp16 config",
            FOUR_BIT,
            QLORA_FP16,
            "compute_dtype_differs_from_config",
        ),
        (
            # certifier E2: a bf16 job whose 4-bit layers compute in fp16 is a silent
            # compute-dtype change against the config, never accepted as bf16
            "Q4d computed in fp16 for a bf16 config",
            {**FOUR_BIT, "compute_dtype": "torch.float16"},
            QLORA_BF16,
            "compute_dtype_differs_from_config",
        ),
        (
            "Q4c a 4-bit config with neither bf16 nor fp16",
            {**FOUR_BIT, "compute_dtype": None},
            {"load_in_4bit": True},
            "compute_dtype_differs_from_config",
        ),
    ]
    for label, layer, config, reason in cases:
        expect(
            label,
            functools.partial(judge, report(**layer), GRADS, config),
            "qlora_not_quantized",
            reason,
        )
    for label, layer in (
        ("Q5 LoRA over a 4-bit base layer", FOUR_BIT),
        ("Q5b LoRA over a base layer reporting a quantization", {**PLAIN, "quant_type": "nf4"}),
    ):
        expect(
            label,
            functools.partial(judge, report(**layer), GRADS, LORA),
            "preflight_failed",
            "lora_base_layer_not_full_precision",
        )
    other = LAYER.replace("q_proj", "v_proj")
    for label, rep in (
        ("Q6 no quantization facts", {}),
        ("Q6b facts not an object", {"quantization": [FOUR_BIT]}),
        ("Q6c a trained module missing from the facts", {"quantization": {other: FOUR_BIT}}),
        ("Q6d an extra module in the facts", {"quantization": {LAYER: FOUR_BIT, other: FOUR_BIT}}),
        ("Q6e a module's facts not an object", {"quantization": {LAYER: "nf4"}}),
    ):
        expect(
            label,
            functools.partial(judge, rep, GRADS, QLORA_BF16),
            "preflight_failed",
            "quantization_facts_missing",
        )
    check(
        "Q7 the code is one the supervisor may raise",
        "qlora_not_quantized" in sv.AXOLOTL_RUN_ERROR_CODES,
    )


# -- W: through `training-job prepare` and `training-job run` ----------------------------------


def leased_profile() -> SupportedNvidiaProfile:
    """The stored profile of the leased GPU, as `SqlHardwareProfiles.leased_profile` returns it:
    the real FTF-0705 validation of the scripted A100 host (a SIMULATED GPU, 80 GiB), narrowed to
    the one leased device."""
    full = a100_profile()
    leased = full.gpus[0]
    return dataclasses.replace(full, gpus=(leased,), qualified_device_indices=(leased.index,))


def gpu_run(
    case: Any, record: Path, *, preflight: str | None = None, profile: Any = None
) -> live.Trained:
    """`training-job prepare` then `training-job run` with `--device cuda` on the SIMULATED
    leased A100 (`leased_profile()` unless `profile`): a stand-in interpreter answers the device
    probe for the one exposed GPU, the preflight and checkpoint children (`preflight` replaces
    them) and the trainer (it records `launched` and copies a complete output). Raises
    `live.Refused` naming the command that refused."""
    source = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0709-syn-")) / "output")
    interpreter = t2.gpu_host_interpreter(
        record,
        case.root / case.config.config_sha256 / "output",
        {"0": t2.probe_verdict(t2.A100)},
        source,
    )
    if preflight is not None:
        text = Path(interpreter).read_text()
        assert text.count(t2.PREFLIGHT_STANDIN) == 1
        Path(interpreter).write_text(text.replace(t2.PREFLIGHT_STANDIN, preflight, 1))
    return live.train(
        case,
        device="cuda",
        profiles=live.Profiles(gpu=leased_profile() if profile is None else profile),
        interpreter=interpreter,
    )


def _nothing_prepared(case: Any) -> bool:
    """A refused `prepare` leaves nothing: no job directory (so nothing compiled, no mount, no
    preflight log) and no owner marker."""
    job = case.root / case.config.config_sha256
    marker = case.root / (case.config.config_sha256 + training_job_prepare.MARKER_SUFFIX)
    return (
        not (job / "axolotl").exists()
        and not (job / "data").exists()
        and not (job / "run" / "preflight.log").exists()
        and not job.exists()
        and not marker.exists()
    )


def wiring_suite() -> None:
    record = Path(tempfile.mkdtemp(prefix="ftf0709-w-"))
    case = fix.build(method="qlora", dtype="bf16")
    profile = leased_profile()
    done = gpu_run(case, record, profile=profile)
    # The commands print no QLoRA facts. What the gate judged is in the job directory: the launch
    # gate `prepare` recorded under the inputs digest, which `run` judged again on the leased
    # device before it launched. Judged here once more on the same recorded inputs and profile,
    # it gives the facts the launch was allowed on.
    job = cc.load_compiled_inputs(done.job_directory, done.inputs_sha256)
    gate = job.launch_gate or {}
    allowed = qe.judge_launch_gate(job.launch_gate, job.inputs.config, profile)
    check(
        "W1 an eligible QLoRA job is prepared, launches on the simulated A100 and its recorded "
        f"launch gate holds the gate's facts (receipt {done.receipt}, facts {allowed})",
        (record / "launched").exists()
        and done.prepared.get("status") == "PREPARED"
        and done.result.get("status") == "COMPLETED"
        and allowed is not None
        and allowed.quant_type == "nf4"
        and allowed.compute_dtype == "bf16"
        and allowed.device_index == 0
        and done.receipt.get("device") == "cuda"
        and done.receipt.get("gpu_indices") == [0]
        and allowed.weights_digest == case.artifact.weights_digest
        and (gate.get("model_facts") or {}).get("weights_digest") == case.artifact.weights_digest
        and gate.get("doc", {}).get("method") == "qlora"
        and gate.get("doc", {}).get("precision") == {"compute_dtype": "bf16", "quantization": "nf4"}
        and job.inputs.config.get("load_in_4bit") is True,
    )
    lora = fix.build(method="lora", dtype="bf16")
    lora_record = Path(tempfile.mkdtemp(prefix="ftf0709-wl-"))
    lora_done = gpu_run(lora, lora_record, profile=profile)
    lora_job = cc.load_compiled_inputs(lora_done.job_directory, lora_done.inputs_sha256)
    check(
        "W1b a LoRA job carries no QLoRA facts",
        (lora_record / "launched").exists()
        and lora_job.inputs.config.get("load_in_4bit", False) is False
        and qe.judge_launch_gate(lora_job.launch_gate, lora_job.inputs.config, profile) is None,
    )

    fp32 = fix.build(method="qlora", dtype="fp32")
    refused_record = Path(tempfile.mkdtemp(prefix="ftf0709-wr-"))
    expect(
        "W2 a QLoRA job computing in fp32 is refused before compile or launch",
        lambda: gpu_run(fp32, refused_record),
        "qlora_compute_dtype_unsupported",
        "qlora_computes_in_bf16_or_fp16_only",
        "blocked",
        stage="prepare",
    )
    check(
        "W2b nothing launched, no preflight, nothing compiled, the mount and the job directory "
        "removed",
        not (refused_record / "launched").exists()
        and not any(refused_record.iterdir())
        and _nothing_prepared(fp32),
    )

    # The real gate on the real prepared artifact: a base whose target weights are stored I8 is
    # refused by `training-job prepare` (the facts come from `derive_model_facts` on the
    # verified bytes, never a declared flag).
    quantized = fix.build(method="qlora", dtype="bf16", files=_int8_targets(fix.model_files()))
    q_record = Path(tempfile.mkdtemp(prefix="ftf0709-wq-"))
    expect(
        "W3 a base with already-quantized target weights",
        lambda: gpu_run(quantized, q_record),
        "qlora_model_unsupported",
        "base_artifact_does_not_support_nf4",
        "failed",
        stage="prepare",
    )
    check(
        "W3b nothing launched, nothing compiled, the job directory removed",
        not (q_record / "launched").exists()
        and not any(q_record.iterdir())
        and _nothing_prepared(quantized),
    )

    # The silent full-precision fallback: the trainer's own model holds plain Linear layers
    # although the config asked for 4-bit. The probe sees it; the trainer is never launched.
    edit = Path(tempfile.mkdtemp(prefix="ftf0709-edit-")) / "edit.json"
    layer = "base_model.model.model.layers.0.self_attn.q_proj"
    edit.write_text(json.dumps({"quantization": {layer: PLAIN}}))
    fallback = (
        f'case "$2" in *preflight_step.py)\n'
        f'  exec {sys.executable} {t2.PREFLIGHT_STUB} "$3" {edit};;\n'
        f"  *checkpoint_check.py) shift 2;\n"
        f'  exec {sys.executable} {t2.CHECKPOINT_STUB} "$@";; esac\n'
    )
    f_case = fix.build(method="qlora", dtype="bf16")
    f_record = Path(tempfile.mkdtemp(prefix="ftf0709-wf-"))
    expect(
        "W4 a QLoRA trainer that loaded full precision",
        lambda: gpu_run(f_case, f_record, preflight=fallback),
        "qlora_not_quantized",
        "base_layer_is_not_4bit",
        "failed",
        stage="run",
    )
    f_job = f_case.root / f_case.config.config_sha256
    check(
        "W4b the trainer never launched (the preflight ran; nothing published)",
        not (f_record / "launched").exists()
        and (f_job / "run" / "preflight.log").exists()
        and not (f_job / "publication.json").exists(),
    )
    # The gate is chosen by the exact method name: a config whose method is spelled "QLoRA" is not
    # a QLoRA job and never reaches the gate; the compiler refuses its unknown method.
    spelled = fix.build(
        method="qlora", dtype="bf16", edit=lambda d: d.__setitem__("method", "QLoRA")
    )
    s_record = Path(tempfile.mkdtemp(prefix="ftf0709-ws-"))
    expect(
        "W6 a method spelled QLoRA is not routed to the gate",
        lambda: gpu_run(spelled, s_record),
        "method_not_supported",
        stage="prepare",
    )
    check(
        "W6b nothing launched, the job directory removed",
        not (s_record / "launched").exists() and _nothing_prepared(spelled),
    )
    check(
        "W5 `training-job prepare`'s QLoRA gate is the one in qlora_eligibility",
        training_job_prepare.qlora_eligibility_of is qe.qlora_eligibility_of,
    )
    check(
        "W5b `training-job run` judges the recorded launch gate with qlora_eligibility's own",
        training_job.judge_launch_gate is qe.judge_launch_gate,
    )


def _int8_targets(files: dict[str, bytes]) -> dict[str, bytes]:
    """The fixture model with its attention and MLP projection weights re-stored as I8 (the bytes a
    pre-quantized export would carry); every other tensor and file is unchanged."""
    import torch
    from safetensors.torch import load, save

    tensors = load(files["model.safetensors"])
    out = {}
    for name, tensor in tensors.items():
        if name.endswith("_proj.weight"):
            out[name] = tensor.to(torch.int8)
        else:
            out[name] = tensor
    return {**files, "model.safetensors": save(out)}


def probe_suite() -> None:
    """R: the REAL preflight child code (`preflight_step.main`, Axolotl's three entry points
    replaced as FTF-R003-P3's own child test does) on REAL peft LoRA models: one over a plain
    `torch.nn.Linear`, one over a REAL bitsandbytes NF4 `Linear4bit` (bitsandbytes 0.50.2
    quantizes on the CPU too). The facts the child reads off the real objects are what the judge
    expects for each; the real 4-bit layer is on the CPU here, so the judge refuses it as not on
    the GPU -- on a GPU worker the same layer passes (owed: gpu-owed row in the PR body)."""
    import contextlib
    import io
    import types
    import unittest.mock

    import bitsandbytes as bnb
    import peft
    import torch

    rows = [{"input_ids": [5, 6, 7], "labels": [-100, 6, 7]}]
    batch = {
        "input_ids": torch.tensor([[5, 6, 7]]),
        "labels": torch.tensor([[-100, 6, 7]]),
        "attention_mask": torch.tensor([[1, 1, 1]]),
    }

    class Tiny(torch.nn.Module):
        def __init__(self, layer: torch.nn.Module, dtype: torch.dtype) -> None:
            super().__init__()
            self.embed = torch.nn.Embedding(16, 64, dtype=dtype)
            self.q_proj = layer
            self.embed.weight.requires_grad_(False)

        def forward(self, **inputs: Any) -> Any:
            hidden = self.embed(inputs["input_ids"])
            return types.SimpleNamespace(loss=self.q_proj(hidden).float().pow(2).mean())

    def report_of(layer: torch.nn.Module, dtype: torch.dtype) -> dict[str, Any]:
        torch.manual_seed(0)
        model = peft.get_peft_model(
            Tiny(layer, dtype), peft.LoraConfig(r=4, lora_alpha=8, target_modules=["q_proj"])
        )
        found: dict[str, dict[str, Any]] = {
            "axolotl.cli.config": {"load_cfg": lambda path, **_o: {"cfg": path}},
            "axolotl.common.datasets": {
                "load_datasets": lambda *, cfg: types.SimpleNamespace(train_dataset=rows)
            },
            "axolotl.train": {
                "setup_model_and_trainer": lambda cfg, meta: (
                    types.SimpleNamespace(get_train_dataloader=lambda: iter([batch])),
                    model,
                    None,
                    None,
                    None,
                )
            },
        }
        modules = {}
        for name, attrs in found.items():
            module = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            modules[name] = module
        out = io.StringIO()
        with unittest.mock.patch.dict(sys.modules, modules), contextlib.redirect_stdout(out):
            code = preflight_step.main(["/job/axolotl/config.yml", "/job/preflight"])
        check("R0 the real preflight child exits 0", code == 0)
        return json.loads(out.getvalue())

    plain = report_of(torch.nn.Linear(64, 64, bias=False), torch.float32)
    module = "base_model.model.q_proj"
    check(
        "R1 a LoRA over a real Linear: the child reads a plain, unquantized CPU layer",
        plain["quantization"] == {module: PLAIN},
    )
    grads = {n: g for n, g in _adapter_norms(plain).items()}
    sv.check_quantization_facts(plain, grads, LORA)
    expect(
        "R1b the same facts for a 4-bit config: the silent full-precision load",
        lambda: sv.check_quantization_facts(plain, grads, QLORA_BF16),
        "qlora_not_quantized",
        "base_layer_is_not_4bit",
    )
    four = bnb.nn.Linear4bit(64, 64, bias=False, compute_dtype=torch.bfloat16, quant_type="nf4").to(
        "cpu"
    )
    real = report_of(four, torch.bfloat16)
    check(
        "R2 a LoRA over a REAL bitsandbytes NF4 layer: the child reads its class, NF4, the "
        f"dtype it computed in and its device (got {real['quantization']})",
        real["quantization"] == {module: {**FOUR_BIT, "weight_device": "cpu"}},
    )
    grads4 = _adapter_norms(real)
    expect(
        "R2b the real 4-bit layer on the CPU is not a GPU QLoRA run",
        lambda: sv.check_quantization_facts(real, grads4, QLORA_BF16),
        "qlora_not_quantized",
        "quantized_weight_not_on_gpu",
    )
    expect(
        "R2c the real 4-bit layer under a LoRA config",
        lambda: sv.check_quantization_facts(real, grads4, LORA),
        "preflight_failed",
        "lora_base_layer_not_full_precision",
    )
    fp4 = bnb.nn.Linear4bit(64, 64, bias=False, compute_dtype=torch.bfloat16, quant_type="fp4").to(
        "cpu"
    )
    check(
        "R3 a REAL FP4 layer is read as fp4, never nf4",
        report_of(fp4, torch.bfloat16)["quantization"][module]["quant_type"] == "fp4",
    )


def _adapter_norms(report: dict[str, Any]) -> dict[str, float]:
    return {
        name: facts["grad_norm"]
        for name, facts in report["parameters"].items()
        if ".lora_A." in name or ".lora_B." in name
    }


def main() -> None:
    gate_suite()
    quant_suite()
    probe_suite()
    wiring_suite()
    for failure in FAILURES:
        print(failure)
    if FAILURES:
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
