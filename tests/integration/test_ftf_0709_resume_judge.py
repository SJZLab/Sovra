#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0709-P1-F2 -- the resume judge of the owed real-GPU command, proven on the CPU.

The owed command (tests/integration/test_ftf_0709_real_gpu.py) cannot run here; its judging logic
can. This proof feeds the SAME functions (tests/integration/ftf_0709_resume_proof.py) with:

- J (pure): the declared bounds at and around their edges, a missing step, mismatched tensors, no
  training movement, and the falsifiability rule (noise < bound < control);
- R (real CPU runs of the pinned Axolotl on the FTF-R003 fixture, LoRA fp32, the learning rate
  the GPU command uses, one thread per child):
  1. a correct resume from checkpoint-4 PASSES the judge;
  2. the negative control -- the same resume with checkpoint-4's Adam moments zeroed and
     re-published content-valid -- FAILS it, and deviates by more than the bound;
  3. a resume whose adapter restarted from zero (checkpoint-4's lora_B zeroed, re-published)
     FAILS it;
  4. two uninterrupted runs of the same job differ by less than the bound (run-to-run noise),
     so the falsifiability rule holds on this device: noise < bound < control.

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_0709_resume_judge.py
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "integration"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

import ftf_0709_resume_proof as rp  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0709-P1-F2"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# -- J: the judge ----------------------------------------------------------------------------------


def judge_suite() -> None:
    import torch

    def snap(w8: float, losses: dict[int, float] | None = None, name: str = "a.lora_B.w") -> Any:
        return rp.Snapshot(
            losses=losses if losses is not None else {s: 4.0 for s in rp.RESUMED_STEPS},
            w4={name: torch.zeros(2, 2)},
            w8={name: torch.full((2, 2), w8)},
        )

    reference = snap(0.01)
    bound = rp.weight_bound(reference)
    check("J1 the weight bound is a tenth of the reference's movement", abs(bound - 0.001) < 1e-9)
    check("J2 an identical resume passes", rp.judge_resume(reference, snap(0.01)).passed)
    check(
        "J3 a resume just inside the weight bound passes",
        rp.judge_resume(reference, snap(0.01 + 0.0009)).passed,
    )
    outside = rp.judge_resume(reference, snap(0.01 + 0.0011))
    check(
        "J4 a resume just outside the weight bound fails on its weights",
        not outside.passed and outside.reason == "final_weights_outside_bound",
    )
    check(
        "J5 a resume that never trained after step 4 fails",
        not rp.judge_resume(reference, snap(0.0)).passed,
    )
    near = {s: 4.0 for s in rp.RESUMED_STEPS} | {6: 4.0 + 0.0099}
    check(
        "J6 a loss just inside the loss bound passes",
        rp.judge_resume(reference, snap(0.01, near)).passed,
    )
    far = {s: 4.0 for s in rp.RESUMED_STEPS} | {6: 4.0 + 0.0101}
    verdict = rp.judge_resume(reference, snap(0.01, far))
    check(
        "J7 a loss just outside the loss bound fails on its loss",
        not verdict.passed and verdict.reason == "resumed_loss_outside_bound",
    )
    missing = {s: 4.0 for s in rp.RESUMED_STEPS if s != 7}
    check(
        "J8 a missing resumed step fails",
        not rp.judge_resume(reference, snap(0.01, missing)).passed,
    )
    check(
        "J9 different tensor names fail",
        not rp.judge_resume(reference, snap(0.01, name="b.lora_B.w")).passed,
    )
    still = rp.judge_resume(snap(0.0), snap(0.0))
    check(
        "J10 a reference that never moved cannot judge anything",
        not still.passed and still.reason == "no_training_movement_to_compare",
    )
    check("J11 noise < bound < control holds", rp.falsifiable(0.0, 1e-3, 2e-3)[0])
    check(
        "J12 noise equal to the bound is not falsifiable",
        rp.falsifiable(1e-3, 1e-3, 2e-3) == (False, "run_to_run_noise_not_below_bound"),
    )
    check(
        "J13 a control inside the bound is not falsifiable",
        rp.falsifiable(0.0, 1e-3, 1e-3) == (False, "negative_control_not_outside_bound"),
    )


# -- R: real CPU runs ----------------------------------------------------------------------------


def _job() -> tuple[Any, Path]:
    _case, prepared, compiled = rp.prepared_job(t2.fix, method="lora", dtype="fp32")
    return compiled, prepared.job_directory


def _run_and_kill(compiled: Any, job: Path, interpreter: str) -> rp.Snapshot:
    rp.run(compiled, job, device="cpu", gpus=(), interpreter=interpreter)
    finished = rp.snapshot(job / "output")
    rp.kill_after_checkpoint_4(job / "output")
    check(
        "after the kill nothing written after checkpoint 4 is left (no checkpoint-8, no adapter)",
        rp.killed(job / "output"),
    )
    return finished


def _resumed(compiled: Any, job: Path, interpreter: str) -> rp.Snapshot:
    receipt = rp.resume(compiled, job, device="cpu", gpus=(), interpreter=interpreter)
    check(
        "a resume completed from step 4 to step 8",
        receipt.resumed_from_step == rp.RESUME_STEP and receipt.global_step == rp.FINAL_STEP,
    )
    check(
        "the judged final adapter and checkpoint-8 are the ones the resume published",
        rp.written_by(receipt, job / "output"),
    )
    return rp.snapshot(job / "output")


def entry_point_suite() -> None:
    """G: the owed real-GPU command, run exactly as its row quotes it, on this GPU-less host:
    it must report BLOCKED_EXTERNAL and exit 2 -- never print nothing and exit 0 (FTF-0709-P1-F3:
    the F2 version lost its `__main__` entry point and did exactly that)."""
    import subprocess

    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "integration" / "test_ftf_0709_real_gpu.py")],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=ROOT,
    )
    check(
        f"G1 the owed GPU command exits 2 on a GPU-less host (got {done.returncode})",
        done.returncode == 2,
    )
    check(
        "G2 and says BLOCKED_EXTERNAL on stdout",
        "BLOCKED_EXTERNAL" in done.stdout,
    )


def real_suite() -> None:
    interpreter = rp.pinned_interpreter()
    compiled1, job1 = _job()
    reference = _run_and_kill(compiled1, job1, interpreter)
    bound = rp.weight_bound(reference)
    check(f"R0 the reference run moved the adapter after step 4 (bound {bound})", bound > 0.0)
    correct = rp.judge_resume(reference, _resumed(compiled1, job1, interpreter))
    check(f"R1 a correct resume passes the judge ({correct})", correct.passed)

    compiled2, job2 = _job()
    second = _run_and_kill(compiled2, job2, interpreter)
    noise = rp.max_abs_difference(second.w8, reference.w8)
    rp.zero_adam_moments(job2)
    control = rp.judge_resume(reference, _resumed(compiled2, job2, interpreter))
    check(
        f"R2 the zeroed-Adam-moments control fails the judge on its weights ({control})",
        not control.passed and control.weight_deviation > bound,
    )
    ok, why = rp.falsifiable(noise, bound, control.weight_deviation)
    check(
        f"R4 noise {noise} < bound {bound} < control {control.weight_deviation} ({why})",
        ok,
    )

    compiled3, job3 = _job()
    _run_and_kill(compiled3, job3, interpreter)
    rp.restart_adapter_from_zero(job3)
    restarted = rp.judge_resume(reference, _resumed(compiled3, job3, interpreter))
    check(
        f"R3 a resume whose adapter restarted from zero fails the judge ({restarted})",
        not restarted.passed,
    )
    print(
        f"{CID} measured: movement after step 4 {bound / rp.WEIGHT_FRACTION:.3e}, bound "
        f"{bound:.3e}, noise {noise:.3e}, correct {correct.weight_deviation:.3e}, zeroed-moments "
        f"control {control.weight_deviation:.3e}, restarted {restarted.weight_deviation:.3e}"
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    judge_suite()
    entry_point_suite()
    real_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} resume judge: all checks passed")


if __name__ == "__main__":
    main()
