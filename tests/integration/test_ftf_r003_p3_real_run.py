#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P3 -- real CPU training proof with the pinned Axolotl 0.21.1 (integration; needs the
extra).

Every number here comes from REAL runs of the pinned release on a tiny real Llama (one layer,
hidden 16) served through FTF-0706/0707, compiled by FTF-R003-P1 and supervised by FTF-R003-P2:

  - tensors: the supervisor's preflight child builds the trainer exactly as `axolotl.cli.train`
    does and reports the trainer's own dataset rows and first collated batch; the run is refused
    unless they are the compiled FTF-0707 rows. This test then checks, from that report, that
    the trainer's rows equal the compiled split file's rows, that those equal the tensors the
    FTF-0707 renderer builds from the job's conversations, that every label is -100 exactly where
    the renderer's assistant mask is 0, and that the first batch is drawn from those rows with no
    label on padding (the prepared dataset is not read separately: the report is the trainer's
    own view of it);
  - gradients: the preflight's backward pass on the trainer's model gives finite, non-zero
    gradients on every `lora_B` weight (exactly zero on `lora_A`, since `lora_B` starts at zero)
    and none on the frozen base; after training both factors have moved;
  - artifact: the produced LoRA adapter loads back on the verified base (in the supervisor's
    load-check child and again here with `peft`) and changes the logits;
  - full-state resume: a run killed right after a complete checkpoint (simulated by deleting
    everything the run wrote after `checkpoint-4`) resumes through `resume_axolotl_run` (trusted
    checkpoint, same locked config) and reproduces the uninterrupted run's step 5-8 losses and
    final adapter weights within the tolerance declared below, before running; the optimizer,
    scheduler and RNG state come from the checkpoint (a resume with them replaced diverges);
  - network: the same run (preflight, training, load-back) inside a network namespace with only
    loopback (`unshare -rn`); a host that refuses one is BLOCKED_EXTERNAL, loudly, never a pass.

GPU rows (owner decision 2026-12-02: proven on a simulated GPU in tests/tasks/test_ftf_r003_p3.py,
owed on real hardware). On an NVIDIA host:

  uv run --no-sync python3 tests/integration/test_ftf_r003_p3_real_run.py --profile gpu \
      --method qlora --precision bf16
  uv run --no-sync python3 tests/integration/test_ftf_r003_p3_real_run.py --profile gpu \
      --method lora --precision bf16 --base-model <local model directory>

run the live commands on the real host -- `training-job prepare --device cuda` then `training-job
run --device cuda` through `workers.training.__main__.main` (tests/tasks/ftf_r003_live.py), the
second on a real model family's local safetensors directory -- under one lease on ONE GPU: the
first GPU this host's real FTF-0705 probe qualified, with the probed profile narrowed to it exactly
as `SqlHardwareProfiles.leased_profile` narrows the stored one. They assert a completed, published
receipt on cuda on that GPU with a passing preflight: the command's printed receipt, and the
`EngineRunReceipt` the supervisor handed the command (observed, unchanged: `engine_receipts`) for
what the command does not print. Without a SUPPORTED FTF-0705 profile each prints BLOCKED_EXTERNAL
and exits 2.

Run: uv sync --all-packages --frozen --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_r003_p3_real_run.py
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
import logging
import math
import shutil
import subprocess
import sys
import tempfile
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
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

FAILURES: list[str] = []
BLOCKED: list[str] = []
CID = "FTF-R003-P3"
# Declared before running (Section 17 / 68.4). The 1e-6 comparison of an uninterrupted and a
# resumed run is valid on CPU because everything that could differ between them is fixed:
#   - seed: the compiled config's `seed` (FTF-0701 hyperparameters) -- the trainer seeds python,
#     numpy and torch from it at start, and on resume restores the RNG state saved at the
#     checkpoint (`rng_state.pth`, content-checked before the resume);
#   - data order: `sample_packing: false`, `dataloader_num_workers: 0` and the trainer's seeded
#     sampler; on resume the trainer skips exactly the batches already consumed (`global_step`
#     from `trainer_state.json`);
#   - dropout: `lora_dropout: 0` (the fixture), and the tiny Llama has no other dropout;
#   - optimizer and schedule: Adam moments and step, and the scheduler's `last_epoch`, restored
#     from `optimizer.pt` / `scheduler.pt` (content-checked);
#   - arithmetic: CPU float32 (`--device cpu` is fp32-only) with the thread count pinned to
#     CPU_THREADS for every child (`pinned_interpreter`), so every reduction runs in the same
#     order. `torch.use_deterministic_algorithms` is not enabled (the trainer's
#     `full_determinism` is off); on CPU the kernels this model uses are deterministic for a fixed
#     thread count, which the zero observed difference confirms.
# `determinism_suite` asserts the config half of this before any run.
RESUME_LOSS_TOLERANCE = 1e-6
RESUME_WEIGHT_TOLERANCE = 1e-6
CPU_THREADS = 1
THREAD_VARIABLES = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")
STATE: dict[str, Any] = {}


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def expect(label: str, action: Any, code: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        return
    check(f"{label}: {code} (got no refusal)", False)


def expect_reason(label: str, action: Any, code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code} (got no refusal)", False)


def compiled_job(**build: Any) -> tuple[fix.Case, Any, cc.CompiledAxolotlInputs]:
    case = fix.build(**build)
    # `fetch=case.store.fetch` is the fixture's in-memory S3 bucket: a STORAGE stand-in serving
    # the base artifact, not the network boundary. The boundary-routed default fetch is proven by
    # FTF-R003-P2-F1's boundary_fetch_suite; these runs prove training, not object storage.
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


def rows_of(path: Path) -> list[tuple[list[int], list[int]]]:
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return sorted((r["input_ids"], r["labels"]) for r in rows)


def losses(checkpoint: Path) -> dict[int, float]:
    history = json.loads((checkpoint / "trainer_state.json").read_text())["log_history"]
    return {h["step"]: h["loss"] for h in history if "loss" in h}


def pinned_interpreter(prefix: str = "") -> Path:
    """The worker's interpreter behind a wrapper that pins the CPU thread count for every child
    (the supervisor builds the child environment from nothing; this sets the threads before the
    interpreter starts). With `prefix`, the child runs under that command (e.g. `unshare -rn`)."""
    wrapper = Path(tempfile.mkdtemp(prefix="ftfr003p3-py-")) / "python"
    threads = " ".join(f"{name}={CPU_THREADS}" for name in THREAD_VARIABLES)
    wrapper.write_text(f'#!/bin/bash\nexport {threads}\nexec {prefix} {sys.executable} "$@"\n')
    wrapper.chmod(0o700)
    return wrapper


def supervise(compiled: cc.CompiledAxolotlInputs, job: Path, **over: Any) -> Any:
    kwargs: dict[str, Any] = {
        "job_directory": job,
        "device": "cpu",
        "wall_clock_seconds": 900,
        "interpreter": str(pinned_interpreter()),
    }
    kwargs.update(over)
    return sv.supervise_axolotl_run(compiled, **kwargs)


# -- tensors, gradients, artifact ----------------------------------------------------------------


def training_suite() -> None:
    import torch
    from peft import PeftModel
    from safetensors.torch import load_file
    from transformers import AutoModelForCausalLM

    case, prepared, compiled = compiled_job()
    job = prepared.job_directory
    receipt = supervise(compiled, job)
    STATE.update(case=case, prepared=prepared, compiled=compiled, receipt=receipt)
    check(
        "run completed after a passing preflight",
        receipt.status == "completed"
        and math.isfinite(receipt.preflight_loss)
        and receipt.publication_generation == 1
        and receipt.resumed_from_step is None,
    )

    # Tensors: the trainer's own rows and first batch (preflight report) are the compiled rows,
    # which are the FTF-0707 renderer's tensors, with -100 exactly where the assistant mask is 0.
    log = (job / "run" / "preflight.log").read_text(errors="replace")
    report = json.loads([line for line in log.splitlines() if line.startswith("{")][-1])
    STATE["report"] = report
    compiled_rows = rows_of(compiled.datasets[0].path)
    trainer_rows = sorted((ids, labels) for ids, labels in report["train_rows"])
    check("the trainer's dataset rows are exactly the compiled rows", trainer_rows == compiled_rows)
    examples = [
        prepared.chat_renderer.build_training_example(c, max_seq_length=1024) for c in case.train
    ]
    check(
        "...and those rows are the FTF-0707 renderer's tensors",
        compiled_rows == sorted((list(e.input_ids), list(e.labels)) for e in examples),
    )
    check(
        "every label is -100 exactly where the renderer's assistant mask is 0",
        all(
            all(
                (lab == -100) == (m == 0) and (m == 0 or lab == tok)
                for tok, lab, m in zip(e.input_ids, e.labels, e.assistant_mask, strict=True)
            )
            for e in examples
        ),
    )
    batch = report["batch"]
    known = {json.dumps(list(r)) for r in compiled_rows}
    check(
        "the trainer's first batch is drawn from those rows, padding never labelled",
        bool(batch["input_ids"])
        and all(
            json.dumps([ids[: sum(mask)], labels[: sum(mask)]]) in known
            and all(lab == -100 for lab in labels[sum(mask) :])
            for ids, labels, mask in zip(
                batch["input_ids"], batch["labels"], batch["attention_mask"], strict=True
            )
        ),
    )

    # Gradients from the trainer's own backward pass (preflight).
    grads = receipt.adapter_gradient_norms
    check("adapter gradients for q_proj and v_proj, A and B (4 tensors)", len(grads) == 4)
    check(
        "every lora_B gradient finite and non-zero",
        all(v > 0 and math.isfinite(v) for k, v in grads.items() if ".lora_B." in k),
    )
    check(
        "lora_A gradient exactly zero on the first step (lora_B starts at zero)",
        all(v == 0.0 for k, v in grads.items() if ".lora_A." in k),
    )
    frozen = [n for n in report["parameters"] if ".lora_" not in n]
    check(
        "the base model's parameters are frozen and get no gradient",
        bool(frozen)
        and all(
            not report["parameters"][n]["requires_grad"]
            and report["parameters"][n]["grad_norm"] is None
            for n in frozen
        ),
    )
    check("the preflight scratch directory is removed", not (job / "preflight").exists())

    # FTF-0710-P1: the real child's peak memory. On this CPU run it is the process's peak
    # resident set, carried into the receipt exactly as the child reported it; the model was
    # loaded, so it is at least the base model's weight bytes.
    memory = receipt.preflight_memory
    weights = sum(
        f.stat().st_size
        for f in Path(json.loads(compiled.config_path.read_text())["base_model"]).glob(
            "*.safetensors"
        )
    )
    check(
        f"FTF-0710-P1: the receipt carries the real child's CPU peak resident set "
        f"({memory}, weights {weights} bytes)",
        memory.device == "cpu"
        and len(memory.peak_bytes) == 1
        and report["memory"] == {"device": "cpu", "peak_bytes": list(memory.peak_bytes)}
        and weights > 0
        and memory.peak_bytes[0] >= weights,
    )

    # Real updates: both LoRA factors moved from their initialisation.
    final = load_file(job / "output" / "adapter_model.safetensors")
    early = load_file(job / "output" / "checkpoint-4" / "adapter_model.safetensors")
    check(
        "trained lora_A and lora_B weights are non-zero",
        all(float(v.abs().max()) > 0 for v in final.values()),
    )
    check(
        "weights changed between checkpoint 4 and the final adapter",
        any(not torch.equal(final[k], early[k]) for k in final),
    )

    # Artifact: loads back on the verified base and changes outputs (also P2's load-check child).
    base = AutoModelForCausalLM.from_pretrained(
        str(prepared.base.directory), local_files_only=True, trust_remote_code=False
    )
    ids = torch.tensor(
        [json.loads(compiled.datasets[0].path.read_text().splitlines()[0])["input_ids"]]
    )
    with torch.no_grad():
        before = base(input_ids=ids).logits
        adapted = PeftModel.from_pretrained(base, str(job / "output"), local_files_only=True)
        after = adapted(input_ids=ids).logits
    delta = float((after - before).abs().max())
    check("the adapter loads with peft and changes the logits", delta > 0)
    check(
        "the supervisor's load-back measured the same change",
        abs(delta - receipt.max_logit_delta) <= 1e-6,
    )


# -- full-state resume ---------------------------------------------------------------------------


def reproduces(resumed: dict[int, float], uninterrupted: dict[int, float]) -> bool:
    """Steps 5-8 of a resumed run match the uninterrupted run within the declared tolerance."""
    return all(
        step in resumed and abs(resumed[step] - uninterrupted[step]) <= RESUME_LOSS_TOLERANCE
        for step in (5, 6, 7, 8)
    )


def determinism_suite(compiled: cc.CompiledAxolotlInputs) -> None:
    """The config half of the determinism the resume comparison relies on (see the constants)."""
    config = compiled.config
    check(
        "determinism: a fixed integer seed, no packing, no dataloader workers, no LoRA dropout",
        type(config["seed"]) is int
        and config["sample_packing"] is False
        and config["dataloader_num_workers"] == 0
        and config["lora_dropout"] == 0.0,
    )
    check(
        "determinism: CPU float32 (no bf16 / fp16 / 4-bit)",
        config["bf16"] is False and config["fp16"] is False and config["load_in_4bit"] is False,
    )


def _kill_after_checkpoint_4(out: Path) -> None:
    """What a kill right after the complete checkpoint 4 leaves: everything written later goes."""
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()


def resume_suite() -> None:
    from safetensors.torch import load_file

    prepared, compiled = STATE["prepared"], STATE["compiled"]
    determinism_suite(compiled)
    job = prepared.job_directory
    out = job / "output"
    uninterrupted = losses(out / "checkpoint-8")
    final = load_file(out / "adapter_model.safetensors")

    _kill_after_checkpoint_4(out)
    receipt = sv.resume_axolotl_run(
        compiled,
        job_directory=job,
        step=4,
        device="cpu",
        wall_clock_seconds=900,
        interpreter=str(pinned_interpreter()),
    )
    resume = json.loads((job / "axolotl" / "resume-4.yml").read_text())
    check(
        "the resume config is the same config plus resume_from_checkpoint",
        {k: v for k, v in resume.items() if k != "resume_from_checkpoint"} == dict(compiled.config)
        and resume["resume_from_checkpoint"] == str(out / "checkpoint-4"),
    )
    check(
        "the resumed run completed from step 4 to step 8",
        receipt.status == "completed"
        and receipt.resumed_from_step == 4
        and receipt.global_step == 8,
    )
    publication = json.loads((job / "publication.json").read_text())
    check(
        "publication generation advanced and records the resume",
        receipt.publication_generation == 2
        and publication["generation"] == 2
        and publication["resumed_from_step"] == 4,
    )
    resumed = losses(out / "checkpoint-8")
    check("resumed history holds steps 1-8 once each", sorted(resumed) == list(range(1, 9)))
    check(
        "the resumed run reproduces the uninterrupted steps 5-8",
        reproduces(resumed, uninterrupted),
    )
    for step in (5, 6, 7, 8):
        check(
            f"step {step} loss reproduced within {RESUME_LOSS_TOLERANCE} "
            f"({resumed.get(step)} vs {uninterrupted[step]})",
            step in resumed and abs(resumed[step] - uninterrupted[step]) <= RESUME_LOSS_TOLERANCE,
        )
    after = load_file(out / "adapter_model.safetensors")
    worst = max(float((after[k] - final[k]).abs().max()) for k in final)
    check(
        f"final adapter reproduced within {RESUME_WEIGHT_TOLERANCE} (worst {worst})",
        worst <= RESUME_WEIGHT_TOLERANCE and set(after) == set(final),
    )
    STATE["uninterrupted"] = uninterrupted

    # The checkpoint's CONTENTS are verified before a resume, not only its hashes: a real
    # checkpoint corrupted and then re-published (so its hashes match) is still refused.
    case, prepared2, compiled2 = compiled_job()
    job2 = prepared2.job_directory
    supervise(compiled2, job2)
    out2 = job2 / "output"
    _kill_after_checkpoint_4(out2)
    import torch

    checkpoint = out2 / "checkpoint-4"
    optimizer = checkpoint / "optimizer.pt"
    scheduler = checkpoint / "scheduler.pt"
    original_optimizer, original_scheduler = optimizer.read_bytes(), scheduler.read_bytes()
    state = torch.load(optimizer, weights_only=True)
    poisoned = copy.deepcopy(state)
    next(iter(poisoned["state"].values()))["exp_avg"].fill_(float("nan"))
    torch.save(poisoned, optimizer)
    _republish(job2, 4)
    expect_reason(
        "resume from a re-published checkpoint whose optimizer state is NaN",
        lambda: sv.resume_axolotl_run(
            compiled2,
            job_directory=job2,
            step=4,
            device="cpu",
            wall_clock_seconds=900,
            interpreter=str(pinned_interpreter()),
        ),
        "resume_incompatible",
        "checkpoint_content_invalid_optimizer",
    )
    (job2 / "axolotl" / "resume-4.yml").unlink()
    optimizer.write_bytes(original_optimizer)
    scheduler.write_bytes(original_scheduler[: len(original_scheduler) // 2])
    _republish(job2, 4)
    expect_reason(
        "resume from a re-published checkpoint whose scheduler file is truncated",
        lambda: sv.resume_axolotl_run(
            compiled2,
            job_directory=job2,
            step=4,
            device="cpu",
            wall_clock_seconds=900,
            interpreter=str(pinned_interpreter()),
        ),
        "resume_incompatible",
        "checkpoint_content_invalid_file_unreadable",
    )
    (job2 / "axolotl" / "resume-4.yml").unlink()
    scheduler.write_bytes(original_scheduler)

    # The state that resume restores matters: the same resume with the checkpoint's Adam moments
    # zeroed (content-valid, re-published so it is trusted) does not reproduce steps 5-8.
    for entry in state["state"].values():
        entry["exp_avg"].zero_()
        entry["exp_avg_sq"].zero_()
    torch.save(state, optimizer)
    _republish(job2, 4)
    sv.resume_axolotl_run(
        compiled2,
        job_directory=job2,
        step=4,
        device="cpu",
        wall_clock_seconds=900,
        interpreter=str(pinned_interpreter()),
    )
    reset = losses(out2 / "checkpoint-8")
    # Fault -> RED: the same reproduction check the proof passes is FALSE here, so a resume that
    # dropped the optimizer state would turn the proof RED.
    check(
        "fault (optimizer moments not restored) turns the reproduction check RED",
        not reproduces(reset, uninterrupted),
    )


def _republish(job: Path, step: int) -> None:
    """Re-records one checkpoint's hashes in the publication, as if it had been published so."""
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


# -- the whole run with no network ---------------------------------------------------------------


# Exit 0 only when a TCP connection to a public address fails as unreachable (no route at all).
CANARY = """
import errno, socket, sys
try:
    socket.create_connection(("1.1.1.1", 443), timeout=5).close()
except OSError as exc:
    sys.exit(0 if exc.errno == errno.ENETUNREACH else 2)
sys.exit(1)
"""


def network_denied_run(*, required: bool) -> int:
    """`--network-denied`: the same supervised run (preflight, training, content check, load-back)
    with the trainer's children inside a network namespace that has only loopback
    (`unshare -rn`), compared with the same job run with the network present. A canary first
    proves the namespace really has no route: a connection from inside it must fail ENETUNREACH,
    or the run fails (exit 1) before any training is trusted. A host that refuses
    the namespace is BLOCKED_EXTERNAL: exit 2 on a developer machine, but with
    `--require-network-denied` (CI, its own job) a loud failure, exit 1 -- never a silent skip."""
    probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, check=False)  # noqa: S607
    if probe.returncode != 0:
        print(
            "BLOCKED_EXTERNAL: network-denied run -- this host refuses an unprivileged network "
            "namespace (`unshare -rn`)"
        )
        if required:
            print(f"FAIL [{CID}] --require-network-denied: the network-denied run did not run")
            return 1
        return 2
    # Canary: inside the same namespace, through the same wrapper the trainer's children use, a
    # connection to a public address must fail as unreachable before any training is trusted.
    canary = subprocess.run(  # noqa: S603  # argument array, no shell
        [str(pinned_interpreter("unshare -rn")), "-I", "-c", CANARY],
        capture_output=True,
        text=True,
        check=False,
    )
    if canary.returncode != 0:
        print(
            f"FAIL [{CID}] the network namespace is not denied: a connection from inside it "
            f"did not fail as unreachable (canary exit {canary.returncode})"
        )
        return 1
    _case, prepared, compiled = compiled_job()
    networked = supervise(compiled, prepared.job_directory, interpreter=str(pinned_interpreter()))
    _case, prepared, compiled = compiled_job()
    denied = supervise(
        compiled, prepared.job_directory, interpreter=str(pinned_interpreter("unshare -rn"))
    )
    check(
        "preflight, training, content check and load-back complete with no network at all",
        denied.status == "completed" and denied.global_step == 8 and denied.max_logit_delta > 0,
    )
    check(
        "the network-denied run reproduces the networked run's final loss",
        abs(denied.final_loss - networked.final_loss) <= RESUME_LOSS_TOLERANCE,
    )
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} network-denied real training run: all checks passed")
    return 0


# -- owed on real hardware -----------------------------------------------------------------------


def _model_files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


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


def _reported_memory(job: Path) -> object:
    """The `memory` the preflight child itself reported (the last JSON line of the kept
    `run/preflight.log`), or None."""
    try:
        lines = (job / "run" / "preflight.log").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                return None
            return report.get("memory") if type(report) is dict else None
    return None


def gpu_run(
    method: str,
    precision: str,
    base_model: Path | None,
    oversize: tuple[int, int] | None = None,
) -> int:
    """`--profile gpu`: the live commands on THIS host's GPU -- the real FTF-0705 probe, then
    `training-job prepare --device cuda` and `training-job run --device cuda` (the pinned Axolotl
    on CUDA with the preflight) under one lease on the first GPU the probe qualified, the probed
    profile narrowed to that GPU as the stored profile reader narrows it. Without a SUPPORTED
    NVIDIA profile: BLOCKED_EXTERNAL, exit 2, never a pass.

    FTF-0710-P1: the supervisor's receipt (the one it hands `training-job run`) must carry the
    preflight's CUDA peak for the leased GPU -- exactly the figure the real child reported -- one
    positive figure within that GPU's qualified headroom.
    With `--oversize MICRO_BATCH SEQUENCE_LEN` the same job is prepared and run with that batch and
    sequence length and `training-job run` must instead be refused `preflight_memory_exceeded`
    (FAILED) with no trainer started: no checkpoint and no published adapter. The operator picks a
    size whose preflight peak lies above 90% of the card but still fits it; a size that does not
    fit is a CUDA out-of-memory in the preflight, which is `preflight_failed` and FAILS this run
    (pick a smaller size), never a pass."""
    if base_model is not None and not base_model.is_dir():
        print(f"--base-model {base_model} is not a directory")
        return 64

    def requirements(root: Path) -> EnvironmentRequirements:
        return EnvironmentRequirements(
            min_gpu_vram_gb=1,
            require_bf16=precision == "bf16",
            storage_path=str(root),
            min_free_storage_bytes=1,
            object_store=None,
        )

    probed = validate_nvidia_environment(requirements(Path(tempfile.mkdtemp(prefix="ftfr003p3-"))))
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            f"BLOCKED_EXTERNAL: --profile gpu ({method}, {precision}) needs a host with a "
            "supported NVIDIA profile (FTF-0705 SUPPORTED); this host reports "
            f"{getattr(probed, 'code', 'blocked')}"
        )
        return 2
    files = None if base_model is None else _model_files(base_model)
    # The live path trains on the ONE leased GPU: the first the probe qualified, and the probed
    # profile narrowed to it (`SqlHardwareProfiles.leased_profile` does the same to a stored one).
    by_index = {device.index: device for device in probed.gpus}
    if not probed.qualified_device_indices:
        print(f"FAIL [{CID}] the SUPPORTED profile qualifies no GPU")
        return 1
    gpu = by_index[probed.qualified_device_indices[0]]
    leased = dataclasses.replace(probed, gpus=(gpu,), qualified_device_indices=(gpu.index,))
    qualified = sv.QualifiedGpu(
        index=gpu.index, name=gpu.name, memory_total_bytes=gpu.memory_total_bytes
    )

    def enlarge(doc: dict[str, Any]) -> None:
        assert oversize is not None
        doc["hyperparameters"].update(
            {"micro_batch_size": oversize[0], "max_seq_length": oversize[1]}
        )

    case = fix.build(
        method=method, dtype=precision, files=files, edit=None if oversize is None else enlarge
    )

    def run() -> live.Trained:
        # `training-job prepare` then `training-job run`, both `--device cuda`, under one lease on
        # the leased GPU. The base artifact comes from the fixture's storage stand-in (see
        # `compiled_job`); the GPU is what this proves.
        return live.train(
            case, device="cuda", profiles=live.Profiles(gpu=leased), device_uuid=gpu.uuid
        )

    if oversize is not None:
        refused: live.Refused | None = None
        try:
            run()
        except live.Refused as error:
            refused = error
        started = [p for p in case.root.rglob("*") if p.name.startswith("checkpoint-")]
        published = [p for p in case.root.rglob("adapter_model.safetensors")]
        check(
            f"gpu {method}/{precision} at micro_batch_size={oversize[0]}, sequence_len="
            f"{oversize[1]} is refused preflight_memory_exceeded by `training-job run` before "
            f"the trainer starts (got {None if refused is None else refused.result}, "
            f"{len(started)} checkpoint(s), {len(published)} adapter(s))",
            refused is not None
            and refused.stage == "run"
            and refused.code == "preflight_memory_exceeded"
            and refused.state == sv.STATE_FAILED
            and not started
            and not published,
        )
        if FAILURES:
            print("\n".join(FAILURES))
            return 1
        print(f"{CID} real GPU {method}/{precision} oversize run: refused as required")
        return 0
    with engine_receipts() as seen:
        trained = run()
    printed = trained.receipt
    job = trained.job_directory
    check(f"`training-job run` ran the supervisor once ({len(seen)} receipt(s))", len(seen) == 1)
    if len(seen) != 1:
        print("\n".join(FAILURES))
        return 1
    receipt = seen[0]
    memory = receipt.preflight_memory
    check(
        f"the preflight's CUDA peak reached the receipt for the leased GPU {gpu.index}, as the "
        f"child reported it and within its qualified headroom ({memory}, child "
        f"{_reported_memory(job)}, headroom {sv.qualified_headroom_bytes(qualified)})",
        memory.device == "cuda"
        and len(memory.peak_bytes) == 1
        and _reported_memory(job) == {"device": "cuda", "peak_bytes": list(memory.peak_bytes)}
        and 0 < memory.peak_bytes[0] <= sv.qualified_headroom_bytes(qualified),
    )
    publication = job / "publication.json"
    check(
        f"gpu {method}/{precision} run completed on cuda on the leased GPU after a passing "
        f"preflight ({trained.result})",
        trained.result.get("status") == "COMPLETED"
        and receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.gpu_indices == (gpu.index,)
        and math.isfinite(receipt.preflight_loss)
        and bool(receipt.adapter_gradient_norms)
        and receipt.max_logit_delta > 0
        and receipt.publication_path == publication
        and publication.is_file(),
    )
    check(
        f"the printed receipt is that run's: cuda, the leased GPU, the publication by hash "
        f"({printed})",
        printed.get("status") == "completed"
        and printed.get("device") == "cuda"
        and printed.get("gpu_indices") == [gpu.index]
        and printed.get("publication_sha256")
        == receipt.publication_sha256
        == hashlib.sha256(publication.read_bytes()).hexdigest(),
    )
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} real GPU {method}/{precision} run: all checks passed")
    return 0


def _gpu_arguments(
    argv: list[str],
) -> tuple[str, str, Path | None, tuple[int, int] | None] | None:
    oversize: tuple[int, int] | None = None
    if "--oversize" in argv:
        at = argv.index("--oversize")
        sizes = argv[at + 1 : at + 3]
        if len(sizes) != 2 or not all(v.isascii() and v.isdigit() and int(v) > 0 for v in sizes):
            return None
        oversize = (int(sizes[0]), int(sizes[1]))
        argv = argv[:at] + argv[at + 3 :]
    options = dict(zip(argv[::2], argv[1::2], strict=False))
    if len(argv) % 2 or options.get("--profile") != "gpu":
        return None
    if set(options) - {"--profile", "--method", "--precision", "--base-model"}:
        return None
    method = options.get("--method", "lora")
    precision = options.get("--precision", "bf16")
    if method not in ("lora", "qlora") or precision not in ("bf16", "fp16", "fp32"):
        return None
    base = options.get("--base-model")
    return method, precision, None if base is None else Path(base), oversize


USAGE = (
    "usage: test_ftf_r003_p3_real_run.py [--network-denied [--require-network-denied]] | "
    "[--profile gpu [--method lora|qlora] [--precision bf16|fp16|fp32] [--base-model DIR]"
    " [--oversize MICRO_BATCH SEQUENCE_LEN]]"
)


def main() -> None:
    logging.disable(logging.CRITICAL)
    argv = sys.argv[1:]
    if argv[:1] == ["--network-denied"]:
        if argv[1:] not in ([], ["--require-network-denied"]):
            print(USAGE)
            sys.exit(64)
        sys.exit(network_denied_run(required=argv[1:] == ["--require-network-denied"]))
    if argv:
        parsed = _gpu_arguments(argv)
        if parsed is None:
            print(USAGE)
            sys.exit(64)
        sys.exit(gpu_run(*parsed))
    training_suite()
    resume_suite()
    for line in BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} real Axolotl training proof: all checks passed ({len(BLOCKED)} BLOCKED above)")


if __name__ == "__main__":
    main()
