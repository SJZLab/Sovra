#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0709 owed on real hardware (docs/certifications/gpu-owed.md): a REAL QLoRA run through the
pinned Axolotl on a REAL NVIDIA GPU.

Run on the GPU host (no host double, no stand-in trainer or probe):
  uv sync --all-packages --frozen --extra axolotl
  uv run --no-sync python3 tests/integration/test_ftf_0709_real_gpu.py

The run goes through the live commands -- `training-job prepare --device cuda` then `training-job
run --device cuda`, driven through `workers.training.__main__.main` (tests/tasks/ftf_r003_live.py)
-- under one lease on ONE GPU: the first GPU this host's real FTF-0705 probe qualified, with the
probed profile narrowed to it exactly as `SqlHardwareProfiles.leased_profile` narrows the stored
one. What it proves, on the tiny real Llama of the FTF-R003 fixture (one layer, hidden 16):

1. the FTF-0705 validation of THIS host is SUPPORTED and the QLoRA gate accepts the job on the
   leased GPU (compute capability >= 7.5; bf16 when the profile proved it, else fp16): `prepare`
   judges it before the compile and `run` re-judges the recorded launch gate before the first beat;
2. the supervisor's preflight child -- the pinned Axolotl's own trainer -- reports every adapted
   module over a bitsandbytes NF4 `Linear4bit` on the GPU computing in the configured dtype (the
   run would be `qlora_not_quantized` otherwise), with finite adapter gradients;
3. the trainer completes on cuda on the leased GPU, every checkpoint is complete and
   content-checked, the adapter loads back and changes the logits, and the run publishes;
4. the receipt's adapter gradient norms are finite (the `EngineRunReceipt` the supervisor handed
   the command, observed unchanged: `engine_receipts`; the command prints only its hashes and
   counters) and the gate's facts (the launch gate the compile recorded, judged on the leased GPU
   with `judge_launch_gate` as `run` judges it) are the run's;
5. full-state resume on the GPU, judged by tests/integration/ftf_0709_resume_proof.py (bounds
   declared there before any run, and proven on the CPU in CI by
   tests/integration/test_ftf_0709_resume_judge.py): a QLoRA job at the proof's learning rate is
   run uninterrupted to step 8, killed right after its published, content-checked checkpoint-4
   and resumed through `resume_axolotl_run` on the leased GPU; the final adapter must be within a
   tenth of what the uninterrupted run moved it after step 4, and each resumed step's loss within
   1e-2.
   The bound must be falsifiable on this GPU: a second uninterrupted run of the same job measures
   the run-to-run noise, and a negative control -- the same resume with checkpoint-4's Adam
   moments zeroed and re-published content-valid -- must deviate by more than the bound. noise <
   bound < control, or the command fails (exit 1), never passes and never reports BLOCKED.

Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no SUPPORTED NVIDIA profile); never skipped.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import logging
import math
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
import ftf_r003_fixture as fix  # noqa: E402
import ftf_r003_live as live  # noqa: E402
from workers.training import training_job  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    EnvironmentRequirements,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.qlora_eligibility import (  # noqa: E402
    QLORA_MIN_COMPUTE_CAPABILITY,
    judge_launch_gate,
)

FAILURES: list[str] = []
CID = "FTF-0709"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def requirements(root: Path) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=1,
        require_bf16=False,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=None,
    )


@contextlib.contextmanager
def engine_receipts() -> Iterator[list[sv.EngineRunReceipt]]:
    """The `EngineRunReceipt`s the supervisor hands `training-job run` while this is open.
    `training_job.supervise_axolotl_run` is called exactly as the command calls it and its result
    is recorded and returned unchanged; nothing is replaced. The command prints only hashes and
    counters of that receipt, so this is where the rest of what the supervisor carried is read."""
    seen: list[sv.EngineRunReceipt] = []
    inner = training_job.supervise_axolotl_run

    def observed(*args: Any, **kwargs: Any) -> sv.EngineRunReceipt:
        receipt = inner(*args, **kwargs)
        seen.append(receipt)
        return receipt

    training_job.supervise_axolotl_run = observed
    try:
        yield seen
    finally:
        training_job.supervise_axolotl_run = inner


def main() -> int:
    logging.disable(logging.CRITICAL)
    probe_case = fix.build()
    probed = validate_nvidia_environment(requirements(probe_case.root))
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            "BLOCKED_EXTERNAL: a real QLoRA run needs a host with a supported NVIDIA profile "
            f"(FTF-0705 SUPPORTED); this host reports {getattr(probed, 'code', 'blocked')}"
        )
        return 2
    # The live path trains on the ONE leased GPU: the first the probe qualified, and the probed
    # profile narrowed to it (`SqlHardwareProfiles.leased_profile` does the same to a stored one).
    by_index = {device.index: device for device in probed.gpus}
    if not probed.qualified_device_indices:
        print(f"FAIL [{CID}] the SUPPORTED profile qualifies no GPU")
        return 1
    gpu = by_index[probed.qualified_device_indices[0]]
    leased = dataclasses.replace(probed, gpus=(gpu,), qualified_device_indices=(gpu.index,))
    capability = gpu.compute_capability
    if tuple(capability) < QLORA_MIN_COMPUTE_CAPABILITY:
        print(
            f"BLOCKED_EXTERNAL: the leased GPU has compute capability {capability}, below the "
            f"QLoRA floor {QLORA_MIN_COMPUTE_CAPABILITY}; run on a qualifying card"
        )
        return 2
    dtype = "bf16" if probed.bf16_supported else "fp16"
    case = fix.build(method="qlora", dtype=dtype)
    # `training-job prepare` then `training-job run`, both `--device cuda`, under one lease.
    with engine_receipts() as seen:
        trained = live.train(
            case, device="cuda", profiles=live.Profiles(gpu=leased), device_uuid=gpu.uuid
        )
    printed = trained.receipt
    job = trained.job_directory
    if len(seen) != 1:
        print(f"FAIL [{CID}] `training-job run` ran the supervisor {len(seen)} time(s), not once")
        return 1
    receipt = seen[0]
    publication = job / "publication.json"
    check(
        f"a real QLoRA run completed on cuda on the leased GPU {gpu.index} ({trained.result})",
        trained.result.get("status") == "COMPLETED"
        and receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.gpu_indices == (gpu.index,)
        and printed.get("status") == "completed"
        and printed.get("device") == "cuda"
        and printed.get("gpu_indices") == [gpu.index],
    )
    # The gate's facts: the launch gate the compile recorded (under the inputs digest), judged on
    # the leased GPU by the same call `training-job run` makes before its first beat.
    compiled = cc.load_compiled_inputs(job, trained.inputs_sha256)
    qlora = judge_launch_gate(compiled.launch_gate, compiled.inputs.config, leased)
    check(
        "the gate's facts are the run's",
        qlora is not None
        and qlora.quant_type == "nf4"
        and qlora.compute_dtype == dtype
        and qlora.device_index == gpu.index
        and qlora.weights_digest == case.artifact.weights_digest,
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
        and receipt.publication_path == publication
        and publication.is_file()
        and printed.get("publication_sha256")
        == receipt.publication_sha256
        == hashlib.sha256(publication.read_bytes()).hexdigest(),
    )
    resume_on_gpu(leased, dtype)
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} real QLoRA GPU run and GPU full-state resume: all checks passed")
    return 0


def resume_on_gpu(leased: SupportedNvidiaProfile, dtype: str) -> None:
    """Item 5 of the module docstring, on the leased GPU (`leased`: the probed profile narrowed to
    it). The runs and resumes are the supervisor's own (`supervise_axolotl_run`,
    `resume_axolotl_run`), as the judge's CPU proof drives them: the judge needs their receipts."""
    sys.path.insert(0, str(ROOT / "tests" / "integration"))
    import ftf_0709_resume_proof as rp
    from workers.training.qlora_eligibility import qlora_eligibility_of

    gpus = tuple(
        sv.QualifiedGpu(index=g.index, name=g.name, memory_total_bytes=g.memory_total_bytes)
        for g in leased.gpus
    )
    jobs = []
    for _ in range(2):
        case, prepared, compiled = rp.prepared_job(fix, method="qlora", dtype=dtype)
        qlora_eligibility_of(case.config.doc, prepared.base, leased)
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
        "the GPU resume completed from step 4 to step 8 on the leased GPU",
        receipt.device == "cuda"
        and receipt.gpu_indices == tuple(g.index for g in gpus)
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
