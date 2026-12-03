#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0709 owed on real hardware (docs/certifications/gpu-owed.md): a REAL QLoRA run through the
pinned Axolotl on a REAL NVIDIA GPU.

Run on the GPU host (no host double, no stand-in trainer or probe):
  uv sync --all-packages --frozen --extra axolotl
  uv run --no-sync python3 tests/integration/test_ftf_0709_real_gpu.py

What it proves, on the tiny real Llama of the FTF-R003 fixture (one layer, hidden 16):

1. the FTF-0705 validation of THIS host is SUPPORTED and the QLoRA gate accepts the job on the
   qualified GPU (compute capability >= 7.5; bf16 when the profile proved it, else fp16);
2. the supervisor's preflight child -- the pinned Axolotl's own trainer -- reports every adapted
   module over a bitsandbytes NF4 `Linear4bit` on the GPU computing in the configured dtype (the
   run would be `qlora_not_quantized` otherwise), with finite adapter gradients;
3. the trainer completes on cuda, every checkpoint is complete and content-checked, the adapter
   loads back and changes the logits, and the run publishes;
4. the receipt's adapter gradient norms are finite and the gate's facts are the run's;
5. full-state resume on the GPU: a second QLoRA job (prepared, gated by `qlora_eligibility_of` on
   its verified base, compiled and supervised on the qualified GPUs) is run uninterrupted to step
   8, then killed right after its published, content-checked `checkpoint-4` (everything written
   later removed), and resumed through `resume_axolotl_run` on the GPU. The resumed steps 5-8
   and the final adapter must match the uninterrupted run within the tolerances declared below,
   before running.

Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no SUPPORTED NVIDIA profile); never skipped.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

from workers.training.nvidia_environment_validation import (  # noqa: E402
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.qlora_eligibility import QLORA_MIN_COMPUTE_CAPABILITY  # noqa: E402

# Declared before running (Section 17 / 68.4). On CPU float32 FTF-R003-P3 compares at 1e-6. A
# 4-bit QLoRA run on CUDA computes in bf16 / fp16 through bitsandbytes' dequantization and cuBLAS
# kernels whose reduction order is not guaranteed across launches (`full_determinism` is off), so
# an exactly restored state can still differ in the last bits of a 16-bit accumulation. At the
# fixture's loss scale (~4.2) one bf16 unit in the last place is 2**-5 = 0.03125; the bound is
# 5e-2 (under two such units) for each resumed step's loss and for any final adapter weight. A
# resume that lost the optimizer, scheduler or RNG state, or restarted from zero, lands far
# outside it (FTF-R003-P3 shows those diverge).
RESUME_LOSS_TOLERANCE_GPU = 5e-2
RESUME_WEIGHT_TOLERANCE_GPU = 5e-2

FAILURES: list[str] = []
CID = "FTF-0709"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def main() -> int:
    logging.disable(logging.CRITICAL)
    probe_case = t2.fix.build()
    probed = validate_nvidia_environment(t2.requirements(probe_case.root))
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            "BLOCKED_EXTERNAL: a real QLoRA run needs a host with a supported NVIDIA profile "
            f"(FTF-0705 SUPPORTED); this host reports {getattr(probed, 'code', 'blocked')}"
        )
        return 2
    by_index = {gpu.index: gpu for gpu in probed.gpus}
    capability = min(by_index[i].compute_capability for i in probed.qualified_device_indices)
    if tuple(capability) < QLORA_MIN_COMPUTE_CAPABILITY:
        print(
            f"BLOCKED_EXTERNAL: the qualified GPU has compute capability {capability}, below the "
            f"QLoRA floor {QLORA_MIN_COMPUTE_CAPABILITY}; run on a qualifying card"
        )
        return 2
    dtype = "bf16" if probed.bf16_supported else "fp16"
    case = t2.fix.build(method="qlora", dtype=dtype)
    result = t2.run(case, "gpu")
    receipt = result.receipt
    check(
        "a real QLoRA run completed on cuda on the qualified GPUs",
        result.profile == "gpu"
        and receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.gpu_indices == probed.qualified_device_indices,
    )
    check(
        "the gate's facts are the run's",
        result.qlora is not None
        and result.qlora.quant_type == "nf4"
        and result.qlora.compute_dtype == dtype
        and result.qlora.weights_digest == case.artifact.weights_digest,
    )
    check(
        "the trainer's 4-bit adapters trained with finite gradients",
        bool(receipt.adapter_gradient_norms)
        and all(math.isfinite(v) for v in receipt.adapter_gradient_norms.values())
        and math.isfinite(receipt.final_loss),
    )
    check(
        "checkpoints complete, adapter loads back and changes the logits, run published",
        bool(receipt.checkpoints)
        and receipt.max_logit_delta > 0
        and receipt.publication_path.is_file(),
    )
    resume_on_gpu(probed, dtype)
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} real QLoRA GPU run and GPU full-state resume: all checks passed")
    return 0


def _losses(checkpoint: Path) -> dict[int, float]:
    history = json.loads((checkpoint / "trainer_state.json").read_text())["log_history"]
    return {h["step"]: h["loss"] for h in history if "loss" in h}


def resume_on_gpu(probed: SupportedNvidiaProfile, dtype: str) -> None:
    """Item 5 of the module docstring."""
    from safetensors.torch import load_file
    from workers.training.adapters.axolotl_adapter import config_compiler as cc
    from workers.training.adapters.axolotl_adapter import supervisor as sv
    from workers.training.qlora_eligibility import qlora_eligibility_of
    from workers.training.training_job_preparation import prepare_training_job
    from workers.training.training_run import _qualified_gpus

    case = t2.fix.build(method="qlora", dtype=dtype)
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    qlora_eligibility_of(case.config.doc, prepared.base, probed)
    compiled = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
    )
    gpus = _qualified_gpus(probed)
    job = prepared.job_directory
    out = job / "output"
    first = sv.supervise_axolotl_run(
        compiled, job_directory=job, device="cuda", wall_clock_seconds=1800, gpus=gpus
    )
    check("uninterrupted GPU run reached step 8", first.global_step == 8)
    uninterrupted = _losses(out / "checkpoint-8")
    final = load_file(out / "adapter_model.safetensors")
    # a kill right after the complete checkpoint 4: everything written later goes
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    receipt = sv.resume_axolotl_run(
        compiled, job_directory=job, step=4, device="cuda", wall_clock_seconds=1800, gpus=gpus
    )
    check(
        "the GPU resume completed from step 4 to step 8 on the qualified GPUs",
        receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.resumed_from_step == 4
        and receipt.global_step == 8
        and receipt.publication_generation == 2,
    )
    resumed = _losses(out / "checkpoint-8")
    for step in (5, 6, 7, 8):
        check(
            f"GPU resume: step {step} loss within {RESUME_LOSS_TOLERANCE_GPU} "
            f"({resumed.get(step)} vs {uninterrupted.get(step)})",
            step in resumed
            and step in uninterrupted
            and abs(resumed[step] - uninterrupted[step]) <= RESUME_LOSS_TOLERANCE_GPU,
        )
    after = load_file(out / "adapter_model.safetensors")
    worst = max(float((after[k].float() - final[k].float()).abs().max()) for k in final)
    check(
        f"GPU resume: final adapter within {RESUME_WEIGHT_TOLERANCE_GPU} (worst {worst})",
        set(after) == set(final) and worst <= RESUME_WEIGHT_TOLERANCE_GPU,
    )


if __name__ == "__main__":
    sys.exit(main())
