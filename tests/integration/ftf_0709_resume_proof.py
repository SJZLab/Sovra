"""Shared resume proof for FTF-0709 (FTF-0709-P1-F2): the judge and the run steps used by BOTH the
owed real-GPU command (tests/integration/test_ftf_0709_real_gpu.py) and its CPU proof that runs in
CI (tests/integration/test_ftf_0709_resume_judge.py). Not a test file itself.

The judge (declared before any run; Section 17 / 68.4)
-------------------------------------------------------
A resume is compared with the uninterrupted run of the same job, which trained the adapter from
its `checkpoint-4` weights W4 to its final weights W8:

- final-weight deviation  max |W_resumed - W8|  <=  WEIGHT_FRACTION x max |W8 - W4|
  (a tenth of what the uninterrupted run itself moved the adapter after the resume point: a resume
  that did not train after step 4, or restarted the adapter, deviates by about the whole movement);
- per-step loss deviation, steps 5..8,  |loss_resumed - loss_uninterrupted|  <=  LOSS_BOUND
  (1e-2: the loss is computed in fp32 from upcast logits, so the bound is not reasoned in bf16
  units; it is about a tenth of the 0.017-0.096 the fixture's consecutive losses differ by from the
  data alone, measured by the certifier on CPU fp32).

A bound is only evidence when it is falsifiable on the device itself (`falsifiable`): the
run-to-run noise (two uninterrupted runs of the same job) must be below the weight bound, and a
negative control -- the same resume with the checkpoint's Adam moments zeroed and re-published
content-valid -- must deviate by MORE than the bound. If either fails, the proof fails (exit 1),
never passes and never reports BLOCKED.

The runs use the fixture's learning rate, 1e-3 (LEARNING_RATE). The ruling allowed raising it
for this script to widen the gap, but the compiler's enumerated range caps it at 1e-3
(workers/training/adapters/axolotl_adapter/config_compiler.py `_VALUE_CHECKS["learning_rate"] =
_float_between(1e-7, 1e-3)`): a higher rate is refused as `config_value_invalid`, and widening that
range is a production change outside this test-only slice. The weight bound is relative to the
measured movement, so it needs no re-derivation; the falsifiability rule is what proves the gap
is wide enough on the device that runs it.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

WEIGHT_FRACTION = 0.1
LOSS_BOUND = 1e-2
LEARNING_RATE = "0.001"
RESUME_STEP = 4
FINAL_STEP = 8
RESUMED_STEPS = (5, 6, 7, 8)


# -- the judge (pure) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """What one finished run left: its per-step losses, its checkpoint-4 and final adapter."""

    losses: Mapping[int, float]
    w4: Mapping[str, Any]
    w8: Mapping[str, Any]


@dataclass(frozen=True)
class Verdict:
    passed: bool
    weight_deviation: float
    weight_bound: float
    loss_deviation: float
    loss_bound: float
    reason: str


def max_abs_difference(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    """max |a - b| over every tensor; tensors of different names are an infinite difference."""
    if set(a) != set(b) or not a:
        return float("inf")
    return max(float((a[k].float() - b[k].float()).abs().max()) for k in a)


def weight_bound(reference: Snapshot) -> float:
    return WEIGHT_FRACTION * max_abs_difference(reference.w8, reference.w4)


def judge_resume(reference: Snapshot, resumed: Snapshot) -> Verdict:
    """The declared judge: pass only when the final adapter and every resumed step's loss are
    within the bounds above (a missing step is an infinite deviation)."""
    bound = weight_bound(reference)
    weights = max_abs_difference(resumed.w8, reference.w8)
    loss = max(
        (
            abs(resumed.losses[s] - reference.losses[s])
            if s in resumed.losses and s in reference.losses
            else float("inf")
        )
        for s in RESUMED_STEPS
    )
    if not bound > 0.0:
        return Verdict(False, weights, bound, loss, LOSS_BOUND, "no_training_movement_to_compare")
    if weights > bound:
        return Verdict(False, weights, bound, loss, LOSS_BOUND, "final_weights_outside_bound")
    if loss > LOSS_BOUND:
        return Verdict(False, weights, bound, loss, LOSS_BOUND, "resumed_loss_outside_bound")
    return Verdict(True, weights, bound, loss, LOSS_BOUND, "within_bounds")


def falsifiable(noise: float, bound: float, control: float) -> tuple[bool, str]:
    """The bound is evidence only when noise < bound < control deviation."""
    if not noise < bound:
        return False, "run_to_run_noise_not_below_bound"
    if not bound < control:
        return False, "negative_control_not_outside_bound"
    return True, "noise_below_bound_below_control"


# -- the run steps ---------------------------------------------------------------------------------


def losses(checkpoint: Path) -> dict[int, float]:
    history = json.loads((checkpoint / "trainer_state.json").read_text())["log_history"]
    return {h["step"]: h["loss"] for h in history if "loss" in h}


def snapshot(output: Path) -> Snapshot:
    from safetensors.torch import load_file

    return Snapshot(
        losses=losses(output / f"checkpoint-{FINAL_STEP}"),
        w4=load_file(output / f"checkpoint-{RESUME_STEP}" / "adapter_model.safetensors"),
        w8=load_file(output / "adapter_model.safetensors"),
    )


def kill_after_checkpoint_4(output: Path) -> None:
    """What a kill right after the complete checkpoint 4 leaves: everything written later goes."""
    shutil.rmtree(output / f"checkpoint-{FINAL_STEP}")
    for path in output.iterdir():
        if path.is_file():
            path.unlink()


def killed(output: Path) -> bool:
    """After `kill_after_checkpoint_4`: nothing written after checkpoint 4 is left (no
    checkpoint-8, no final adapter), so whatever the resume is judged on, the resume wrote."""
    return (output / f"checkpoint-{RESUME_STEP}").is_dir() and not (
        (output / f"checkpoint-{FINAL_STEP}").exists()
        or (output / "adapter_model.safetensors").exists()
    )


def written_by(receipt: Any, output: Path) -> bool:
    """The final adapter and checkpoint-8 on disk are the ones the resume's receipt published
    (same names and sha256), so the comparison judges the resume's own output."""
    import hashlib

    def digests(directory: Path) -> dict[str, str]:
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in directory.iterdir()
            if p.is_file()
        }

    final = {name: sha for name, _size, sha in receipt.artifact.files}
    last = receipt.checkpoints[-1]
    checkpoint = {name: sha for name, _size, sha in last.files}
    return (
        "adapter_model.safetensors" in final
        and digests(output) == final
        and last.step == FINAL_STEP
        and digests(output / f"checkpoint-{FINAL_STEP}") == checkpoint
    )


def republish(job: Path, step: int) -> None:
    """Re-records one checkpoint's hashes in the publication, as if it had been published so."""
    from workers.training.adapters.axolotl_adapter import supervisor as sv
    from workers.training.adapters.axolotl_adapter.checkpoint_manifest import manifest_sha256

    document = json.loads((job / "publication.json").read_text())
    for entry in document["checkpoints"]:
        if entry["step"] == step:
            again = sv._publish(job / "output" / f"checkpoint-{step}", step)
            entry["files"] = [list(f) for f in again.files]
            entry["manifest_sha256"] = again.manifest_sha256
            # FTF-0713-P1: a re-publication re-records the checkpoint in the hash manifest too
            # (unsigned until FTF-0712), or the resume refuses it before its contents are read.
            for listed in document["manifest"]["checkpoints"]:
                if listed["step"] == step:
                    listed["files"] = sorted(entry["files"])
            document["manifest"]["manifest_sha256"] = manifest_sha256(document["manifest"])
    (job / "publication.json").write_text(json.dumps(document))


def zero_adam_moments(job: Path) -> None:
    """The negative control: checkpoint-4's Adam moments zeroed (content-valid: finite, same ids
    and steps), re-published so the resume trusts it."""
    import torch

    optimizer = job / "output" / f"checkpoint-{RESUME_STEP}" / "optimizer.pt"
    state = torch.load(optimizer, weights_only=True)
    for entry in state["state"].values():
        entry["exp_avg"].zero_()
        entry["exp_avg_sq"].zero_()
    torch.save(state, optimizer)
    republish(job, RESUME_STEP)


def restart_adapter_from_zero(job: Path) -> None:
    """A resume that silently restarted the adapter: checkpoint-4's lora_B factors zeroed (the
    adapter as initialized adds nothing), re-published so the resume trusts it."""
    from safetensors.torch import load_file, save_file

    path = job / "output" / f"checkpoint-{RESUME_STEP}" / "adapter_model.safetensors"
    tensors = load_file(path)
    save_file({k: (v.zero_() if ".lora_B." in k else v) for k, v in tensors.items()}, path)
    republish(job, RESUME_STEP)


def pinned_interpreter() -> str:
    """For CPU runs: one thread per child, so every reduction runs in the same order."""
    wrapper = Path(tempfile.mkdtemp(prefix="ftf0709-py-")) / "python"
    threads = " ".join(
        f"{n}=1" for n in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    )
    wrapper.write_text(f'#!/bin/bash\nexport {threads}\nexec {sys.executable} "$@"\n')
    wrapper.chmod(0o700)
    return str(wrapper)


def prepared_job(fix: Any, *, method: str, dtype: str) -> tuple[Any, Any, Any]:
    """A fixture job at LEARNING_RATE, prepared and compiled (case, prepared, compiled)."""
    from workers.training.adapters.axolotl_adapter import config_compiler as cc
    from workers.training.training_job_preparation import prepare_training_job

    case = fix.build(
        method=method,
        dtype=dtype,
        edit=lambda d: d["hyperparameters"].__setitem__("learning_rate", LEARNING_RATE),
    )
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    compiled = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
        tokenizer_revision=case.config.doc["tokenizer"]["revision"],  # FTF-H014-P2
    )
    return case, prepared, compiled


def run(compiled: Any, job: Path, *, device: str, gpus: Sequence[Any], interpreter: str) -> Any:
    from workers.training.adapters.axolotl_adapter import supervisor as sv

    return sv.supervise_axolotl_run(
        compiled,
        job_directory=job,
        device=device,
        wall_clock_seconds=1800,
        gpus=gpus,
        interpreter=interpreter,
    )


def resume(compiled: Any, job: Path, *, device: str, gpus: Sequence[Any], interpreter: str) -> Any:
    from workers.training.adapters.axolotl_adapter import supervisor as sv

    return sv.resume_axolotl_run(
        compiled,
        job_directory=job,
        step=RESUME_STEP,
        device=device,
        wall_clock_seconds=1800,
        gpus=gpus,
        interpreter=interpreter,
    )
