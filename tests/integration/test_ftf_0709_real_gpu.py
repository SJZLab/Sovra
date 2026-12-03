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
5. full-state resume on the GPU, judged by tests/integration/ftf_0709_resume_proof.py (bounds
   declared there before any run, and proven on the CPU in CI by
   tests/integration/test_ftf_0709_resume_judge.py): a QLoRA job at the proof's learning rate is
   run uninterrupted to step 8, killed right after its published, content-checked checkpoint-4
   and resumed through `resume_axolotl_run` on the GPU; the final adapter must be within a tenth
   of what the uninterrupted run moved it after step 4, and each resumed step's loss within 1e-2.
   The bound must be falsifiable on this GPU: a second uninterrupted run of the same job measures
   the run-to-run noise, and a negative control -- the same resume with checkpoint-4's Adam
   moments zeroed and re-published content-valid -- must deviate by more than the bound. noise <
   bound < control, or the command fails (exit 1), never passes and never reports BLOCKED.

Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no SUPPORTED NVIDIA profile); never skipped.
"""

from __future__ import annotations

import importlib.util
import logging
import math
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


def resume_on_gpu(probed: SupportedNvidiaProfile, dtype: str) -> None:
    """Item 5 of the module docstring."""
    sys.path.insert(0, str(ROOT / "tests" / "integration"))
    import ftf_0709_resume_proof as rp
    from workers.training.qlora_eligibility import qlora_eligibility_of
    from workers.training.training_run import _qualified_gpus

    gpus = _qualified_gpus(probed)
    jobs = []
    for _ in range(2):
        case, prepared, compiled = rp.prepared_job(t2.fix, method="qlora", dtype=dtype)
        qlora_eligibility_of(case.config.doc, prepared.base, probed)
        jobs.append((compiled, prepared.job_directory))
    (compiled1, job1), (compiled2, job2) = jobs
    finished = []
    for compiled, job in jobs:
        receipt = rp.run(compiled, job, device="cuda", gpus=gpus, interpreter=sys.executable)
        check("uninterrupted GPU run reached step 8", receipt.global_step == rp.FINAL_STEP)
        finished.append(rp.snapshot(job / "output"))
        rp.kill_after_checkpoint_4(job / "output")
        check("after the kill no checkpoint-8 or final adapter is left", rp.killed(job / "output"))
    reference, second = finished
    bound = rp.weight_bound(reference)
    noise = rp.max_abs_difference(second.w8, reference.w8)

    receipt = rp.resume(compiled1, job1, device="cuda", gpus=gpus, interpreter=sys.executable)
    check(
        "the GPU resume completed from step 4 to step 8 on the qualified GPUs",
        receipt.device == "cuda"
        and receipt.resumed_from_step == rp.RESUME_STEP
        and receipt.global_step == rp.FINAL_STEP,
    )
    check(
        "the judged files are the ones the GPU resume published",
        rp.written_by(receipt, job1 / "output"),
    )
    correct = rp.judge_resume(reference, rp.snapshot(job1 / "output"))
    check(f"GPU resume within the declared bounds ({correct})", correct.passed)

    rp.zero_adam_moments(job2)
    control_receipt = rp.resume(
        compiled2, job2, device="cuda", gpus=gpus, interpreter=sys.executable
    )
    check(
        "the control's judged files are the ones its resume published",
        rp.written_by(control_receipt, job2 / "output"),
    )
    control = rp.judge_resume(reference, rp.snapshot(job2 / "output"))
    check(f"the zeroed-Adam-moments control fails the judge ({control})", not control.passed)
    ok, why = rp.falsifiable(noise, bound, control.weight_deviation)
    check(f"noise {noise} < bound {bound} < control {control.weight_deviation} ({why})", ok)


if __name__ == "__main__":
    sys.exit(main())
