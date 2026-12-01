#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P3 -- real training proof with the pinned Axolotl 0.21.1 on CPU (needs the extra).

Every number here comes from REAL runs of the pinned release on a tiny real Llama (one layer,
hidden 16) served through FTF-0706/0707 and compiled by FTF-R003-P1, supervised by FTF-R003-P2:

  - tensors: the supervisor's preflight child builds the trainer exactly as `axolotl.cli.train`
    does and reports the trainer's own dataset rows and first collated batch; the run is refused
    unless they are the compiled FTF-0707 rows. Independently, the dataset Axolotl prepared and
    trained on (`<job>/prepared`, read with `datasets.load_from_disk`) is compared with them;
  - gradients: the preflight's backward pass on the trainer's model gives finite, non-zero
    gradients on every `lora_B` weight (exactly zero on `lora_A`, since `lora_B` starts at zero)
    and none on the frozen base; after training both factors have moved;
  - artifact: the produced LoRA adapter loads back on the verified base (in the supervisor's
    load-check child and again here with `peft`) and changes the logits;
  - resume: a run killed right after a complete checkpoint (simulated by deleting everything the
    run wrote after `checkpoint-4`) resumes from that published checkpoint under the same locked
    config and reproduces the uninterrupted run's steps 5-8 losses and final adapter weights
    within the tolerance declared below, before running;
  - network: the same run (preflight, training, load-back) inside a network namespace with no
    interface but loopback, when the host allows one (BLOCKED, loudly, otherwise).

Acceptance: "prove actual supervised tensors, real gradients, LoRA/QLoRA artifact and full-state
resume" (QLoRA: BLOCKED_EXTERNAL, bitsandbytes needs CUDA). Negative: "missing token mask, partial
checkpoint" (preflight refusals; resume from an untrusted checkpoint).

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/tasks/test_ftf_r003_p3.py
"""

from __future__ import annotations

import copy
import functools
import json
import logging
import math
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ftf_r003_fixture as fix  # noqa: E402

from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

FAILURES: list[str] = []
BLOCKED: list[str] = []
CID = "FTF-R003-P3"
# Declared before running (Section 17 / 68.4): same host, same locked config, same seed.
RESUME_LOSS_TOLERANCE = 1e-6
RESUME_WEIGHT_TOLERANCE = 1e-6


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def expect(label: str, action: Callable[[], object], code: str) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


def compiled_job() -> tuple[fix.Case, Any, cc.CompiledAxolotlInputs]:
    case = fix.build()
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
    )
    return case, prepared, compiled


def rows_of(path: Path) -> list[tuple[list[int], list[int]]]:
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return sorted((r["input_ids"], r["labels"]) for r in rows)


def losses(checkpoint: Path) -> dict[int, float]:
    history = json.loads((checkpoint / "trainer_state.json").read_text())["log_history"]
    return {h["step"]: h["loss"] for h in history if "loss" in h}


def interpreter(body: str) -> str:
    path = Path(tempfile.mkdtemp(prefix="ftfr003p3-interp-")) / "python"
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


STATE: dict[str, Any] = {}


# -- tensors, gradients, artifact ----------------------------------------------------------------


def training_suite() -> None:
    from datasets import load_from_disk
    from peft import PeftModel
    from safetensors.torch import load_file
    from transformers import AutoModelForCausalLM
    import torch

    case, prepared, compiled = compiled_job()
    job = prepared.job_directory
    receipt = sv.supervise_axolotl_run(
        compiled, job_directory=job, device="cpu", wall_clock_seconds=900
    )
    STATE.update(case=case, prepared=prepared, compiled=compiled, receipt=receipt)
    check("run completed with a preflight", receipt.status == "completed"
          and math.isfinite(receipt.preflight_loss))

    # Tensors: the dataset Axolotl prepared and trained on is the compiled renderer rows.
    compiled_rows = rows_of(compiled.datasets[0].path)
    prepared_dirs = [p for p in (job / "prepared").rglob("dataset_info.json")]
    trained: list[tuple[list[int], list[int]]] = []
    for info in prepared_dirs:
        dataset = load_from_disk(str(info.parent))
        if "labels" in dataset.column_names and len(dataset) == len(compiled_rows):
            trained = sorted((list(r["input_ids"]), list(r["labels"])) for r in dataset)
            break
    check("Axolotl's prepared training dataset is exactly the compiled rows",
          bool(trained) and trained == compiled_rows)
    renderer = prepared.chat_renderer
    expected = sorted(
        (list(ex.input_ids), list(ex.labels))
        for ex in (renderer.build_training_example(c, max_seq_length=1024) for c in case.train)
    )
    check("…and those rows are the FTF-0707 renderer's tensors", compiled_rows == expected)
    check("every trained row keeps a supervised token and masks the prompt",
          all(any(lab != -100 for lab in labels) and labels[0] == -100
              for _ids, labels in trained))

    # Gradients from the trainer's own backward pass (preflight).
    grads = receipt.adapter_gradient_norms
    check("adapter gradients reported for q_proj and v_proj A and B (4 tensors)", len(grads) == 4)
    check("every lora_B gradient finite and non-zero",
          all(v > 0 and math.isfinite(v) for k, v in grads.items() if ".lora_B." in k))
    check("lora_A gradient exactly zero on the first step (lora_B starts at zero)",
          all(v == 0.0 for k, v in grads.items() if ".lora_A." in k))
    log = (job / "run" / "preflight.log").read_text(errors="replace")
    report = json.loads([line for line in log.splitlines() if line.startswith("{")][-1])
    STATE["report"] = report
    frozen = [n for n, f in report["parameters"].items() if ".lora_" not in n]
    check("the base model's parameters are frozen and get no gradient",
          frozen and all(not report["parameters"][n]["requires_grad"]
                         and report["parameters"][n]["grad_norm"] is None for n in frozen))

    # Real updates: both LoRA factors moved from their initialisation.
    final = load_file(job / "output" / "adapter_model.safetensors")
    early = load_file(job / "output" / "checkpoint-4" / "adapter_model.safetensors")
    check("trained lora_B weights are non-zero", all(
        float(v.abs().max()) > 0 for k, v in final.items() if "lora_B" in k))
    check("weights changed between checkpoint 4 and the final adapter", any(
        not torch.equal(final[k], early[k]) for k in final))

    # Artifact: loads back on the verified base and changes outputs (also checked by P2's child).
    base = AutoModelForCausalLM.from_pretrained(
        str(prepared.base.directory), local_files_only=True, trust_remote_code=False
    )
    ids = torch.tensor([trained[0][0]])
    with torch.no_grad():
        before = base(input_ids=ids).logits
        adapted = PeftModel.from_pretrained(base, str(job / "output"), local_files_only=True)
        after = adapted(input_ids=ids).logits
    delta = float((after - before).abs().max())
    check("adapter loads with peft and changes the logits", delta > 0)
    check("supervisor's load-back measured the same change",
          abs(delta - receipt.max_logit_delta) < 1e-6)
    BLOCKED.append("BLOCKED_EXTERNAL: QLoRA artifact -- bitsandbytes 4-bit training needs a CUDA "
                   "GPU host; the qlora config compiles (P1) but cannot run here")


# -- full-state resume ---------------------------------------------------------------------------


def resume_suite() -> None:
    from safetensors.torch import load_file

    prepared, compiled = STATE["prepared"], STATE["compiled"]
    job = prepared.job_directory
    out = job / "output"
    uninterrupted = losses(out / "checkpoint-8")
    final = load_file(out / "adapter_model.safetensors")
    saved = Path(tempfile.mkdtemp(prefix="ftfr003p3-saved-")) / "output"
    shutil.copytree(out, saved)

    # A kill right after the complete checkpoint 4: everything written later is gone.
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    resume = cc.compile_resume_config(compiled, job_directory=job, checkpoint=out / "checkpoint-4")
    check("resume config is the same config plus resume_from_checkpoint",
          {k: v for k, v in resume.config.items() if k != "resume_from_checkpoint"}
          == dict(compiled.config)
          and resume.config["resume_from_checkpoint"] == str(out / "checkpoint-4"))
    receipt = sv.supervise_axolotl_run(
        resume, job_directory=job, device="cpu", wall_clock_seconds=900
    )
    check("resumed run completed from step 4", receipt.status == "completed"
          and receipt.resumed_from_step == 4 and receipt.global_step == 8)
    check("publication generation advanced", receipt.publication_generation == 2)
    resumed = losses(out / "checkpoint-8")
    check("resumed history holds steps 1-8 once each", sorted(resumed) == list(range(1, 9)))
    for step in (5, 6, 7, 8):
        check(f"step {step} loss reproduced within {RESUME_LOSS_TOLERANCE}",
              abs(resumed[step] - uninterrupted[step]) <= RESUME_LOSS_TOLERANCE)
    after = load_file(out / "adapter_model.safetensors")
    worst = max(float((after[k] - final[k]).abs().max()) for k in final)
    check(f"final adapter reproduced within {RESUME_WEIGHT_TOLERANCE} (got {worst})",
          worst <= RESUME_WEIGHT_TOLERANCE and set(after) == set(final))

    # Untrusted resumes are refused before anything is launched.
    launched = Path(tempfile.mkdtemp(prefix="ftfr003p3-l-")) / "launched"
    never = interpreter(f"touch {launched}\nexit 1\n")
    publication = job / "publication.json"
    document = json.loads(publication.read_text())
    optimizer = out / "checkpoint-4" / "optimizer.pt"
    original = optimizer.read_bytes()
    optimizer.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    resume2 = resume
    try:
        expect("checkpoint changed since publication", lambda: sv.supervise_axolotl_run(
            resume2, job_directory=job, device="cpu", wall_clock_seconds=60,
            interpreter=never), "resume_incompatible")
    finally:
        optimizer.write_bytes(original)
    other = dict(document, training_config_sha256="e" * 64)
    publication.write_text(json.dumps(other))
    expect("checkpoint published under another training config",
           lambda: sv.trusted_resume_checkpoint(job, 4, compiled.training_config_sha256),
           "resume_incompatible")
    publication.write_text(json.dumps(document))
    expect("step never published", lambda: sv.trusted_resume_checkpoint(
        job, 12, compiled.training_config_sha256), "resume_incompatible")
    bogus = dict(compiled.config)
    bogus["resume_from_checkpoint"] = str(prepared.base.directory)
    raw = (json.dumps(bogus, sort_keys=True, separators=(",", ":")) + "\n").encode()
    path = job / "axolotl" / "resume-base.yml"
    path.write_bytes(raw)
    import hashlib
    base_resume = cc.CompiledAxolotlInputs(**{
        **{f: getattr(compiled, f) for f in compiled.__dataclass_fields__},
        "config_path": path, "config": bogus, "config_sha256": hashlib.sha256(raw).hexdigest()})
    expect("resume path that is not a job checkpoint", lambda: sv.supervise_axolotl_run(
        base_resume, job_directory=job, device="cpu", wall_clock_seconds=60,
        interpreter=never), "resume_incompatible")
    expect("resuming a resume config", lambda: cc.compile_resume_config(
        resume, job_directory=job, checkpoint=out / "checkpoint-4"), "config_value_invalid")
    check("no untrusted resume launched anything", not launched.exists())
    (publication.unlink())
    expect("no publication at all", lambda: sv.trusted_resume_checkpoint(
        job, 4, compiled.training_config_sha256), "resume_incompatible")


# -- the preflight judges the trainer's tensors --------------------------------------------------


def preflight_suite() -> None:
    report = STATE["report"]
    compiled = STATE["compiled"]
    rows = sv._rows(compiled.datasets[0].path)
    loss, grads = sv.check_preflight_report(copy.deepcopy(report), rows)
    check("the real report passes", math.isfinite(loss) and len(grads) == 4)

    def edited(edit: Callable[[dict[str, Any]], None]) -> Callable[[], object]:
        r = copy.deepcopy(report)
        edit(r)
        return functools.partial(sv.check_preflight_report, r, rows)

    lora_b = next(n for n in report["parameters"] if ".lora_B." in n)
    base_name = next(n for n in report["parameters"] if ".lora_" not in n)

    def unmask(r: dict[str, Any]) -> None:
        r["train_rows"][0][1] = list(r["train_rows"][0][0])

    def all_ignored(r: dict[str, Any]) -> None:
        r["train_rows"][0][1] = [-100] * len(r["train_rows"][0][1])

    def foreign_batch(r: dict[str, Any]) -> None:
        r["batch"]["labels"][0] = [-100] * len(r["batch"]["labels"][0])

    def padded_label(r: dict[str, Any]) -> None:
        mask = r["batch"]["attention_mask"][0]
        if 0 in mask:
            r["batch"]["labels"][0][mask.index(0)] = 5
        else:
            r["batch"]["attention_mask"][0][-1] = 0

    cases: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
        ("trainer row unmasked (labels = input_ids)", unmask, "trainer_rows_differ"),
        ("trainer row with no supervised token", all_ignored, "trainer_rows_differ"),
        ("trainer row missing", lambda r: r["train_rows"].pop(), "trainer_rows_differ"),
        ("batch not drawn from the rows", foreign_batch, "batch"),
        ("label on a padded position", padded_label, "batch"),
        ("batch columns of different lengths",
         lambda r: r["batch"]["labels"].pop(), "batch_malformed"),
        ("non-finite loss", lambda r: r.__setitem__("loss", None), "loss"),
        ("base parameter trains",
         lambda r: r["parameters"][base_name].__setitem__("requires_grad", True), "base"),
        ("base parameter has a gradient",
         lambda r: r["parameters"][base_name].__setitem__("grad_norm", 0.1), "base"),
        ("lora_B gradient zero",
         lambda r: r["parameters"][lora_b].__setitem__("grad_norm", 0.0), "gradient_is_zero"),
        ("lora_B gradient missing",
         lambda r: r["parameters"][lora_b].__setitem__("grad_norm", None), "finite_gradient"),
        ("lora_B gradient NaN",
         lambda r: r["parameters"][lora_b].__setitem__("grad_norm", float("nan")),
         "finite_gradient"),
        ("lora weight frozen",
         lambda r: r["parameters"][lora_b].__setitem__("requires_grad", False),
         "finite_gradient"),
        ("no adapter parameter", lambda r: r.__setitem__("parameters", {
            base_name: report["parameters"][base_name]}), "no_adapter"),
        ("no rows", lambda r: r.__setitem__("train_rows", []), "no_rows"),
    ]
    for label, edit, reason in cases:
        exc = expect(label, edited(edit), "preflight_failed")
        check(f"{label}: reason mentions {reason}", exc is not None
              and reason in getattr(exc, "reason", ""))
    expect("no report", functools.partial(sv.check_preflight_report, None, rows),
           "preflight_failed")

    # End to end: a trainer whose preflight reports unmasked rows is never launched.
    case, prepared, fresh = compiled_job()
    job = prepared.job_directory
    bad = copy.deepcopy(report)
    unmask(bad)
    report_file = Path(tempfile.mkdtemp(prefix="ftfr003p3-r-")) / "report.json"
    report_file.write_text(json.dumps(bad))
    launched = report_file.parent / "launched"
    lying = interpreter(
        f'if [ "$2" = "-m" ]; then touch {launched}; exit 0; fi\n'
        f'case "$2" in *preflight_step.py) cat {report_file}; echo; exit 0;; esac\n'
        f'exec {sys.executable} "$@"\n'
    )
    expect("preflight reports an unmasked trainer row", lambda: sv.supervise_axolotl_run(
        fresh, job_directory=job, device="cpu", wall_clock_seconds=120, interpreter=lying),
        "preflight_failed")
    check("trainer never launched after a failed preflight", not launched.exists())
    check("nothing published after a failed preflight", not (job / "publication.json").exists())


# -- the whole run with no network ---------------------------------------------------------------


def network_suite() -> None:
    probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, check=False)
    if probe.returncode != 0:
        BLOCKED.append("BLOCKED: network-denied run -- this host refuses an unprivileged network "
                       "namespace (`unshare -rn`)")
        return
    case, prepared, compiled = compiled_job()
    denied = interpreter(f'exec unshare -rn {sys.executable} "$@"\n')
    receipt = sv.supervise_axolotl_run(
        compiled, job_directory=prepared.job_directory, device="cpu", wall_clock_seconds=900,
        interpreter=denied,
    )
    check("preflight, training and load-back complete with no network at all",
          receipt.status == "completed" and receipt.global_step == 8
          and receipt.max_logit_delta > 0)
    check("network-denied run reproduces the networked run's final loss",
          abs(receipt.final_loss - STATE["receipt"].final_loss) <= RESUME_LOSS_TOLERANCE)


def main() -> None:
    logging.disable(logging.CRITICAL)
    training_suite()
    preflight_suite()
    resume_suite()
    network_suite()
    for line in BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} real Axolotl training proof: all checks passed "
          f"({len(BLOCKED)} BLOCKED line(s) above)")


if __name__ == "__main__":
    main()
