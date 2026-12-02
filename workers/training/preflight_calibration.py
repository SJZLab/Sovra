"""Measured preflight calibration (FTF-0703-P2; Sections 16 step 15, 18, 19, 70.3).

The training estimate (FTF-0703-P1) prices the worst case from the config's wall-clock cap, but it
cannot say how long a run will really take without a measured throughput. This module measures it
on the real machine, the way Section 16 step 15 asks for: load the verified base artifact with the
experiment's resolved configuration (method, precision and quantization, LoRA adapter, micro batch,
sequence length, gradient checkpointing) on one qualified GPU, run warm-up steps, then time real
forward / backward / optimizer steps, and report the measured tokens per second and peak memory.

- The measurement runs in a separate interpreter (`python -I -c CALIBRATION_PROBE_SCRIPT`), so
  PyTorch, Transformers and PEFT (the pinned Axolotl extra) never load into the caller. The input is
  `micro_batch_size x max_seq_length` uniformly random token ids of the model's own vocabulary: the
  step time depends on the shapes, not on the text, so no dataset is read (Law 16). The report says
  so (`input_kind`).
- `measure_preflight_calibration` refuses before running anything when the recorded environment is
  BLOCKED (the FTF-0705 code; BLOCKED_EXTERNAL exactly when the machine has no NVIDIA GPU) or the
  device is not a qualified one; a probe that fails, times out, runs out of memory or prints
  anything but the expected report is a typed `CalibrationBlocked`. Nothing is ever defaulted
  (Laws 11, 17).
- `parse_calibration_report` is the strict, pure parser of the probe's one JSON line: exact keys,
  positive integers, the device it names must be the device asked for, and the tokens per second
  must equal the measured tokens over the measured time.

`MeasuredCalibration` is what the API's store records (`app.training.preflight_calibration_store`).
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from workers.training.nvidia_environment_validation import (
    BlockedEnvironment,
    HostAccess,
    SupportedNvidiaProfile,
    blocked_by_gpu_absence,
)

__all__ = [
    "CALIBRATION_BLOCKED_CODES",
    "CALIBRATION_PROBE_SCRIPT",
    "CALIBRATION_PROBE_SHA256",
    "INPUT_KIND",
    "MEASURED_STEPS",
    "WARMUP_STEPS",
    "CalibrationBlocked",
    "CalibrationRequest",
    "MeasuredCalibration",
    "calibration_request",
    "measure_preflight_calibration",
    "parse_calibration_report",
]

WARMUP_STEPS: Final = 2
MEASURED_STEPS: Final = 8
INPUT_KIND: Final = "uniform_random_token_ids"
PROBE_TIMEOUT_SECONDS: Final = 1800.0
MAX_REPORT_CHARS: Final = 65536
# The largest value a PostgreSQL BIGINT holds; a larger measured number is refused, typed.
MAX_STORED_INT: Final = 2**63 - 1
CALIBRATION_BLOCKED_CODES: Final = (
    "device_not_qualified",
    "invalid_calibration_request",
    "calibration_probe_failed",
    "calibration_probe_unparseable",
    "calibration_device_mismatch",
    "calibration_inconsistent",
    "training_libraries_unavailable",
    "cuda_unavailable",
    "calibration_oom",
    "calibration_step_failed",
)
# Probe-side failures it reports itself (anything else it prints is unparseable).
_PROBE_ERRORS: Final = frozenset(
    {
        "training_libraries_unavailable",
        "cuda_unavailable",
        "calibration_oom",
        "calibration_step_failed",
    }
)
_REPORT_KEYS: Final = frozenset(
    {
        "ok",
        "device_name",
        "torch_version",
        "cuda_version",
        "tokens_per_step",
        "measured_steps",
        "elapsed_ns",
        "tokens_per_second",
        "peak_memory_bytes",
        "input_kind",
    }
)

# One JSON argument in, exactly one JSON object out. Runs only on a worker with the Axolotl extra
# (PyTorch, Transformers, PEFT, bitsandbytes for nf4) and a CUDA device.
CALIBRATION_PROBE_SCRIPT: Final = r"""
import json, os, sys, time
# FTF-0705-F1: `device_index` is an FTF-0705 qualified index, i.e. PCI bus numbering.
os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
args = json.loads(sys.argv[1])
def done(report):
    print(json.dumps(report, sort_keys=True))
    sys.exit(0)
try:
    import torch
    import transformers
    import peft
except Exception:
    done({"ok": False, "error": "training_libraries_unavailable"})
if not torch.cuda.is_available():
    done({"ok": False, "error": "cuda_unavailable"})
index = args["device_index"]
device = torch.device("cuda", index)
dtype = {"bf16": torch.bfloat16, "fp16": torch.float16}[args["compute_dtype"]]
try:
    kwargs = {"torch_dtype": dtype, "local_files_only": True, "trust_remote_code": False,
              "device_map": {"": index}}
    if args["quantization"] == "nf4":
        kwargs["quantization_config"] = transformers.BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=dtype)
    model = transformers.AutoModelForCausalLM.from_pretrained(args["model_dir"], **kwargs)
    if args["quantization"] == "nf4":
        model = peft.prepare_model_for_kbit_training(
            model, use_gradient_checkpointing=args["gradient_checkpointing"])
    elif args["gradient_checkpointing"]:
        model.gradient_checkpointing_enable()
        model.enable_input_require_grads()
    model = peft.get_peft_model(model, peft.LoraConfig(
        r=args["lora_rank"], lora_alpha=args["lora_alpha"], lora_dropout=args["lora_dropout"],
        target_modules=args["target_modules"], task_type="CAUSAL_LM"))
    model.train()
    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args["learning_rate"])
    vocab = int(model.config.vocab_size)
    shape = (args["micro_batch_size"], args["max_seq_length"])
    generator = torch.Generator(device=device).manual_seed(args["seed"])
    ids = torch.randint(0, vocab, shape, device=device, generator=generator)
    def step():
        loss = model(input_ids=ids, labels=ids).loss
        loss.backward()
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
    for _ in range(args["warmup_steps"]):
        step()
    torch.cuda.synchronize(device)
    torch.cuda.reset_peak_memory_stats(device)
    started = time.perf_counter_ns()
    for _ in range(args["measured_steps"]):
        step()
    torch.cuda.synchronize(device)
    elapsed = time.perf_counter_ns() - started
except torch.cuda.OutOfMemoryError:
    done({"ok": False, "error": "calibration_oom"})
except Exception:
    done({"ok": False, "error": "calibration_step_failed"})
tokens_per_step = shape[0] * shape[1]
done({
    "ok": True,
    "device_name": torch.cuda.get_device_name(index),
    "torch_version": str(torch.__version__),
    "cuda_version": str(torch.version.cuda),
    "tokens_per_step": tokens_per_step,
    "measured_steps": args["measured_steps"],
    "elapsed_ns": elapsed,
    "tokens_per_second": tokens_per_step * args["measured_steps"] * 1_000_000_000 // elapsed,
    "peak_memory_bytes": int(torch.cuda.max_memory_allocated(device)),
    "input_kind": "uniform_random_token_ids",
})
"""
CALIBRATION_PROBE_SHA256: Final = hashlib.sha256(CALIBRATION_PROBE_SCRIPT.encode()).hexdigest()


@dataclass(frozen=True)
class CalibrationRequest:
    """What the probe runs: the device and the experiment's resolved training shape."""

    device_index: int
    device_uuid: str
    device_name: str
    driver_version: str
    config_sha256: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class MeasuredCalibration:
    config_sha256: str
    device_uuid: str
    device_name: str
    driver_version: str
    cuda_version: str
    torch_version: str
    tokens_per_second: int
    tokens_per_step: int
    measured_steps: int
    elapsed_ns: int
    peak_memory_bytes: int
    probe_sha256: str
    report_sha256: str
    measured_at: datetime
    status: Literal["MEASURED"] = "MEASURED"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "config_sha256": self.config_sha256,
            "device_uuid": self.device_uuid,
            "device_name": self.device_name,
            "driver_version": self.driver_version,
            "cuda_version": self.cuda_version,
            "torch_version": self.torch_version,
            "tokens_per_second": self.tokens_per_second,
            "tokens_per_step": self.tokens_per_step,
            "measured_steps": self.measured_steps,
            "elapsed_ns": self.elapsed_ns,
            "peak_memory_bytes": self.peak_memory_bytes,
            "probe_sha256": self.probe_sha256,
            "report_sha256": self.report_sha256,
            "measured_at": self.measured_at.isoformat(),
        }


@dataclass(frozen=True)
class CalibrationBlocked:
    code: str
    detail: str
    blocked_external: bool
    status: Literal["BLOCKED"] = "BLOCKED"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "code": self.code,
            "detail": self.detail,
            "blocked_external": self.blocked_external,
        }


def _blocked(code: str, detail: str) -> CalibrationBlocked:
    return CalibrationBlocked(code=code, detail=detail, blocked_external=False)


def calibration_request(
    profile: SupportedNvidiaProfile | BlockedEnvironment,
    *,
    device_index: int,
    doc: Mapping[str, Any],
    config_sha256: str,
    model_dir: str,
) -> CalibrationRequest | CalibrationBlocked:
    """The probe arguments for one qualified device of a SUPPORTED profile, from the resolved
    `training_config.v1` document. A BLOCKED profile passes on its own FTF-0705 code."""
    if type(profile) is BlockedEnvironment:
        return CalibrationBlocked(
            code=profile.code,
            detail=profile.detail,
            blocked_external=blocked_by_gpu_absence(profile),
        )
    if type(profile) is not SupportedNvidiaProfile:
        return _blocked("invalid_calibration_request", "not an FTF-0705 environment result")
    if type(device_index) is not int or device_index not in profile.qualified_device_indices:
        return _blocked("device_not_qualified", f"device {device_index} is not a qualified device")
    gpu = next(g for g in profile.gpus if g.index == device_index)
    try:
        hyper = doc["hyperparameters"]
        adapter = doc["adapter"]
        precision = doc["precision"]
        args = {
            "model_dir": model_dir,
            "device_index": device_index,
            "compute_dtype": precision["compute_dtype"],
            "quantization": precision["quantization"],
            "gradient_checkpointing": hyper["gradient_checkpointing"],
            "lora_rank": adapter["lora_rank"],
            "lora_alpha": adapter["lora_alpha"],
            "lora_dropout": float(adapter["lora_dropout"]),
            "target_modules": list(adapter["target_modules"]),
            "learning_rate": float(hyper["learning_rate"]),
            "micro_batch_size": hyper["micro_batch_size"],
            "max_seq_length": hyper["max_seq_length"],
            "seed": hyper["seed"],
            "warmup_steps": WARMUP_STEPS,
            "measured_steps": MEASURED_STEPS,
        }
    except (KeyError, TypeError, ValueError):
        return _blocked(
            "invalid_calibration_request", "the config is not a resolved training config"
        )
    if doc.get("method") not in ("lora", "qlora") or args["compute_dtype"] not in ("bf16", "fp16"):
        return _blocked(
            "invalid_calibration_request", "only LoRA / QLoRA in bf16 or fp16 is measured"
        )
    return CalibrationRequest(
        device_index=device_index,
        device_uuid=gpu.uuid,
        device_name=gpu.name,
        driver_version=gpu.driver_version,
        config_sha256=config_sha256,
        args=args,
    )


def _positive_int(value: object) -> bool:
    """A positive integer that fits the BIGINT column it is stored in."""
    return type(value) is int and 0 < value <= MAX_STORED_INT


def parse_calibration_report(
    stdout: str, request: CalibrationRequest, *, measured_at: datetime
) -> MeasuredCalibration | CalibrationBlocked:
    """The probe's single JSON object, checked exactly. Never a default."""
    text = stdout.strip()
    if not text or len(text) > MAX_REPORT_CHARS or "\n" in text:
        return _blocked("calibration_probe_unparseable", "the probe did not print one JSON object")
    try:
        report = json.loads(text)
    except ValueError:
        return _blocked("calibration_probe_unparseable", "the probe output is not JSON")
    if type(report) is not dict:
        return _blocked("calibration_probe_unparseable", "the probe output is not an object")
    if report.get("ok") is False:
        error = report.get("error")
        if set(report) != {"ok", "error"} or error not in _PROBE_ERRORS:
            return _blocked("calibration_probe_unparseable", "unknown probe failure")
        return _blocked(str(error), f"the preflight probe reported {error}")
    if set(report) != _REPORT_KEYS or report["ok"] is not True:
        return _blocked(
            "calibration_probe_unparseable", "the report keys are not the expected ones"
        )
    numbers = (
        "tokens_per_step",
        "measured_steps",
        "elapsed_ns",
        "tokens_per_second",
        "peak_memory_bytes",
    )
    if not all(_positive_int(report[k]) for k in numbers):
        return _blocked(
            "calibration_probe_unparseable", "a measured number is not a positive integer"
        )
    if not all(
        type(report[k]) is str and report[k]
        for k in ("device_name", "torch_version", "cuda_version")
    ):
        return _blocked("calibration_probe_unparseable", "a version or device name is missing")
    if report["device_name"] != request.device_name:
        return _blocked("calibration_device_mismatch", "the probe ran on another device model")
    args = request.args
    expected_tokens = args["micro_batch_size"] * args["max_seq_length"]
    rate = (
        report["tokens_per_step"] * report["measured_steps"] * 1_000_000_000 // report["elapsed_ns"]
    )
    if (
        report["tokens_per_step"] != expected_tokens
        or report["measured_steps"] != args["measured_steps"]
        or report["tokens_per_second"] != rate
        or report["input_kind"] not in (INPUT_KIND,)
    ):
        return _blocked("calibration_inconsistent", "the report does not match the requested shape")
    return MeasuredCalibration(
        config_sha256=request.config_sha256,
        device_uuid=request.device_uuid,
        device_name=request.device_name,
        driver_version=request.driver_version,
        cuda_version=report["cuda_version"],
        torch_version=report["torch_version"],
        tokens_per_second=report["tokens_per_second"],
        tokens_per_step=report["tokens_per_step"],
        measured_steps=report["measured_steps"],
        elapsed_ns=report["elapsed_ns"],
        peak_memory_bytes=report["peak_memory_bytes"],
        probe_sha256=CALIBRATION_PROBE_SHA256,
        report_sha256=hashlib.sha256(text.encode()).hexdigest(),
        measured_at=measured_at,
    )


def measure_preflight_calibration(
    host: HostAccess,
    request: CalibrationRequest,
    *,
    measured_at: datetime,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> MeasuredCalibration | CalibrationBlocked:
    """Run the probe on the real machine (`host` is `RealHostAccess` on the product path)."""
    result = host.run(
        [sys.executable, "-I", "-c", CALIBRATION_PROBE_SCRIPT, json.dumps(dict(request.args))],
        timeout,
    )
    if result.timed_out:
        return _blocked("calibration_probe_failed", f"the probe ran longer than {timeout:.0f}s")
    if result.returncode != 0:
        return _blocked("calibration_probe_failed", f"the probe exited with {result.returncode}")
    return parse_calibration_report(result.stdout, request, measured_at=measured_at)
