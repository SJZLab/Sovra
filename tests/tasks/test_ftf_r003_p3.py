#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P3 -- the in-trainer preflight, full-state resume and the GPU clauses (fast task test;
needs the extra).

The mutation gate re-runs this file per mutant. It drives FTF-0706/0707, the P1 compiler, the
real installed Axolotl's config validation and the P2 supervisor, and -- for the GPU clauses --
the live commands `training-job prepare` then `training-job run` (tests/tasks/ftf_r003_live.py,
through `workers.training.__main__.main`) on the worker's stored FTF-0705 profile; the children
the supervisor launches are small executable stand-ins (Section 75.1 test doubles): the preflight
child answers with a report built from the compiled rows (tests/tasks/ftf_r003_preflight_stub.py),
optionally corrupted; the trainer copies a finished output tree. They never replace the real-run
evidence: tests/integration/test_ftf_r003_p3_real_run.py runs the pinned Axolotl for real
(actual tensors and mask, real gradients, the LoRA artifact loading back, full-state resume, a
network-denied run).

Acceptance: "prove actual supervised tensors, real gradients, LoRA/QLoRA artifact and full-state
resume". Negative: "missing token mask, partial checkpoint" -- the preflight refuses a trainer
whose rows or batch are not the compiled ones (`preflight_failed`) before anything is launched;
a resume from anything but a trusted published checkpoint is `resume_incompatible`.

GPU clauses (owner decision 2026-12-02): QLoRA (4-bit), bf16 and the GPU worker run are proven on
a SIMULATED GPU -- FTF-0705's scripted host facts and the pinned release's own `validate_config`
on the compiled config -- and reported as owed on real hardware (BLOCKED_EXTERNAL lines below,
with the commands in tests/integration/test_ftf_r003_p3_real_run.py). Without a stored SUPPORTED
profile for the leased GPU a QLoRA/bf16 job is the typed BLOCKED `profile_missing` of
`training-job prepare`; with one whose GPU the trainer's environment does not expose it is the
typed blocked `gpu_unavailable` of `training-job run`. Never a run.

Run: uv sync --all-packages --frozen --extra axolotl && uv run --no-sync python3 \
tests/tasks/test_ftf_r003_p3.py
"""

from __future__ import annotations

import contextlib
import copy
import functools
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest.mock
from collections.abc import Callable, Iterator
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

import ftf_r003_checkpoint_stub as cstub  # noqa: E402  # t2 put tests/tasks on sys.path
import ftf_r003_preflight_stub as stub  # noqa: E402

fix, tr, live = t2.fix, t2.tr, t2.live
# Imported by name (not only through `t2`) so the mutation gate runs this file against mutants of
# every module it proves.
from workers.training import training_job as tj  # noqa: E402
from workers.training.adapters.axolotl_adapter import (  # noqa: E402
    checkpoint_check,
    preflight_step,
)
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    EnvironmentRequirements,
    SupportedNvidiaProfile,
)

FAILURES: list[str] = []
BLOCKED: list[str] = []
CID = "FTF-R003-P3"
LORA_B = "base_model.model.model.layers.0.self_attn.q_proj.lora_B.default.weight"
LORA_A = "base_model.model.model.layers.0.self_attn.q_proj.lora_A.default.weight"
BASE = "base_model.model.model.layers.0.self_attn.q_proj.base_layer.weight"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # scripts/mutation_gate.py sets this only while a mutant is under test, never for the
            # baseline: the first failed check already kills the mutant, so stop here instead of
            # running the real-child suites to the end. The failure is recorded first, so even a
            # caller that swallowed this exit could not turn the run into a pass.
            print(FAILURES[-1])
            sys.exit(1)


def expect(
    label: str, action: Callable[[], object], code: str, reason: str | None = None
) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", None)
            check(f"{label}: reason {reason} (got {said})", said == reason)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


def scratch(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"ftfr003p3-{prefix}-"))


def load_report(delta: float = 0.25) -> Path:
    path = scratch("lc") / "report.json"
    report = {"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": delta}
    path.write_text(json.dumps(report) + "\n")
    return path


def script(body: str) -> str:
    """An executable stand-in interpreter with exactly `body` (no default preflight answer)."""
    path = scratch("interp") / "python"
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o700)
    return str(path)


def trainer(
    source: Path,
    out: Path,
    record: Path,
    *,
    preflight: str | None = None,
    checkpoints: str | None = None,
) -> str:
    """Stand-in interpreter: the preflight and checkpoint-content children are the stubs (or
    `preflight` / `checkpoints`); the trainer (`-m axolotl.cli.train`) records its argv and copies
    `source` into `out`; the load-check child records its launch and prints a passing verdict."""
    stub_preflight = f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"'
    stub_checkpoints = f'shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} "$@"'
    head = (
        f'case "$2" in *preflight_step.py) {preflight or stub_preflight};;\n'
        f"  *checkpoint_check.py) {checkpoints or stub_checkpoints};; esac\n"
    )
    body = (
        head
        + f'if [ "$2" = "-m" ]; then echo "$@" >> {record}/launches; mkdir -p {out}; '
        + f"cp -r {source}/. {out}/; exit 0; fi\n"
        + f"touch {record}/load-check\ncat {load_report()}\nexit 0\n"
    )
    return script(body)


# -- the preflight judge -------------------------------------------------------------------------


def judge_suite() -> None:
    case, compiled, _job = t2.compiled_job()
    rows = sv._rows(compiled.datasets[0].path)
    good = stub.report(str(compiled.config_path))
    loss, grads = sv.check_preflight_report(copy.deepcopy(good), rows)
    check("a correct report passes with its loss", loss == 4.25)
    check(
        "the adapter gradients are returned, base excluded",
        grads == {LORA_A: 0.0, LORA_B: 0.5},
    )
    check(
        "the compiled rows are the split file's [input_ids, labels], sorted",
        rows
        == sorted(
            json.dumps([r["input_ids"], r["labels"]], separators=(",", ":"))
            for r in map(json.loads, compiled.datasets[0].path.read_text().splitlines())
        ),
    )

    def edited(edit: Callable[[dict[str, Any]], object]) -> Callable[[], object]:
        report = copy.deepcopy(good)
        edit(report)
        return functools.partial(sv.check_preflight_report, report, rows)

    def unmask(r: dict[str, Any]) -> None:
        r["train_rows"][0][1] = list(r["train_rows"][0][0])

    def first_label_unmasked(r: dict[str, Any]) -> None:
        ids, labels = r["train_rows"][0]
        labels[0] = ids[0]

    def all_ignored(r: dict[str, Any]) -> None:
        r["train_rows"][0][1] = [-100] * len(r["train_rows"][0][1])

    def foreign_batch(r: dict[str, Any]) -> None:
        r["batch"]["labels"][0] = [-100] * len(r["batch"]["labels"][0])

    def padded_label(r: dict[str, Any]) -> None:
        for labels, mask in zip(r["batch"]["labels"], r["batch"]["attention_mask"], strict=True):
            labels.append(7)
            mask.append(0)
        for ids in r["batch"]["input_ids"]:
            ids.append(0)

    def padding_masked(r: dict[str, Any]) -> None:
        for labels, mask, ids in zip(
            r["batch"]["labels"], r["batch"]["attention_mask"], r["batch"]["input_ids"], strict=True
        ):
            labels.append(-100)
            mask.append(0)
            ids.append(0)

    def facts(name: str, **change: Any) -> Callable[[dict[str, Any]], None]:
        return lambda r: r["parameters"][name].update(change)

    cases: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
        (
            "trainer row unmasked (labels = input_ids)",
            unmask,
            "trainer_rows_differ_from_compiled_rows",
        ),
        (
            "one prompt token labelled",
            first_label_unmasked,
            "trainer_rows_differ_from_compiled_rows",
        ),
        (
            "trainer row with no supervised token",
            all_ignored,
            "trainer_rows_differ_from_compiled_rows",
        ),
        (
            "trainer row missing",
            lambda r: r["train_rows"].pop(),
            "trainer_rows_differ_from_compiled_rows",
        ),
        (
            "trainer row duplicated",
            lambda r: r["train_rows"].append(r["train_rows"][0]),
            "trainer_rows_differ_from_compiled_rows",
        ),
        ("no rows", lambda r: r.__setitem__("train_rows", []), "trainer_has_no_rows"),
        ("rows not a list", lambda r: r.__setitem__("train_rows", {}), "trainer_has_no_rows"),
        ("batch missing", lambda r: r.pop("batch"), "trainer_batch_missing"),
        ("batch not drawn from the rows", foreign_batch, "trainer_batch_is_not_the_compiled_rows"),
        ("label on a padded position", padded_label, "trainer_batch_is_not_the_compiled_rows"),
        (
            "batch columns of different lengths",
            lambda r: r["batch"]["labels"].pop(),
            "trainer_batch_malformed",
        ),
        (
            "batch column not a list",
            lambda r: r["batch"].__setitem__("labels", tuple(r["batch"]["labels"])),
            "trainer_batch_malformed",
        ),
        (
            "empty batch",
            lambda r: r.__setitem__("batch", {"input_ids": [], "labels": [], "attention_mask": []}),
            "trainer_batch_malformed",
        ),
        ("loss missing", lambda r: r.__setitem__("loss", None), "preflight_loss_not_finite"),
        ("loss NaN", lambda r: r.__setitem__("loss", float("nan")), "preflight_loss_not_finite"),
        ("loss inf", lambda r: r.__setitem__("loss", float("inf")), "preflight_loss_not_finite"),
        ("loss an int", lambda r: r.__setitem__("loss", 4), "preflight_loss_not_finite"),
        ("parameters missing", lambda r: r.pop("parameters"), "preflight_parameters_missing"),
        (
            "parameter facts not an object",
            lambda r: r["parameters"].__setitem__(BASE, None),
            "preflight_parameters_missing",
        ),
        ("base parameter trains", facts(BASE, requires_grad=True), "base_parameter_is_trained"),
        ("base parameter has a gradient", facts(BASE, grad_norm=0.1), "base_parameter_is_trained"),
        (
            "base parameter has a zero gradient",
            facts(BASE, grad_norm=0.0),
            "base_parameter_is_trained",
        ),
        ("lora_B gradient zero", facts(LORA_B, grad_norm=0.0), "adapter_gradient_is_zero"),
        ("lora_B gradient negative", facts(LORA_B, grad_norm=-0.5), "adapter_gradient_is_zero"),
        (
            "lora_B gradient missing",
            facts(LORA_B, grad_norm=None),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "lora_B gradient NaN",
            facts(LORA_B, grad_norm=float("nan")),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "lora_A gradient inf",
            facts(LORA_A, grad_norm=float("inf")),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "lora_A gradient an int",
            facts(LORA_A, grad_norm=0),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "lora weight frozen",
            facts(LORA_B, requires_grad=False),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "lora requires_grad truthy, not True",
            facts(LORA_A, requires_grad=1),
            "adapter_parameter_without_finite_gradient",
        ),
        (
            "no adapter parameter",
            lambda r: r.__setitem__("parameters", {BASE: good["parameters"][BASE]}),
            "no_adapter_parameter",
        ),
        ("no parameter at all", lambda r: r.__setitem__("parameters", {}), "no_adapter_parameter"),
        (
            "lora_A without its lora_B",
            lambda r: r["parameters"].pop(LORA_B),
            "adapter_factors_unpaired",
        ),
        (
            "lora_B without its lora_A",
            lambda r: r["parameters"].pop(LORA_A),
            "adapter_factors_unpaired",
        ),
        (
            "an extra lora_A",
            lambda r: r["parameters"].__setitem__(
                LORA_A.replace("q_proj", "v_proj"), {"requires_grad": True, "grad_norm": 0.0}
            ),
            "adapter_factors_unpaired",
        ),
        (
            "equal counts, but lora_A and lora_B on different modules",
            lambda r: r["parameters"].__setitem__(
                LORA_B.replace("q_proj", "v_proj"), r["parameters"].pop(LORA_B)
            ),
            "adapter_factors_unpaired",
        ),
        (
            "no frozen base parameter",
            lambda r: r["parameters"].pop(BASE),
            "no_frozen_base_parameter",
        ),
    ]
    for label, edit, reason in cases:
        expect(label, edited(edit), "preflight_failed", reason)
    for label, report in (("no report", None), ("report not an object", [good])):
        expect(
            label,
            functools.partial(sv.check_preflight_report, report, rows),
            "preflight_failed",
            "preflight_report_missing",
        )
    padded = copy.deepcopy(good)
    padding_masked(padded)
    check(
        "padding labelled -100 is accepted",
        sv.check_preflight_report(padded, rows)[0] == 4.25,
    )
    lora_v = LORA_B.replace("q_proj", "v_proj")
    more = copy.deepcopy(good)
    more["parameters"][lora_v] = {"requires_grad": True, "grad_norm": 0.25}
    more["parameters"][LORA_A.replace("q_proj", "v_proj")] = {
        "requires_grad": True,
        "grad_norm": 0.0,
    }
    check("every adapter tensor is reported", lora_v in sv.check_preflight_report(more, rows)[1])


# -- the preflight on the supervisor's path ------------------------------------------------------


def preflight_path_suite() -> None:
    case, compiled, job = t2.compiled_job()
    record = scratch("rec")
    source = t2.synthetic_output(scratch("syn") / "output")
    out = job / "output"

    receipt = t2.supervise(compiled, job, trainer(source, out, record))
    check(
        "a passing preflight, then the trainer: completed with the preflight's facts",
        receipt.status == "completed"
        and receipt.preflight_loss == 4.25
        and dict(receipt.adapter_gradient_norms) == {LORA_A: 0.0, LORA_B: 0.5}
        and receipt.publication_generation == 1
        and receipt.resumed_from_step is None,
    )
    publication = json.loads((job / "publication.json").read_text())
    check(
        "a fresh run publishes generation 1, resumed from nothing",
        publication["generation"] == 1 and publication["resumed_from_step"] is None,
    )
    check("the trainer was launched once", len((record / "launches").read_text().splitlines()) == 1)
    check("the preflight scratch directory is removed", not (job / "preflight").exists())
    log = (job / "run" / "preflight.log").read_text()
    check("the preflight report is kept in the run log", log.startswith('{"train_rows"'))

    def refused(label: str, preflight: str, reason: str, seconds: float = 120) -> None:
        _c, comp, j = t2.compiled_job()
        rec = scratch("rec")
        interp = trainer(source, j / "output", rec, preflight=preflight)
        expect(label, lambda: t2.supervise(comp, j, interp, seconds), "preflight_failed", reason)
        check(f"{label}: the trainer never launched", not (rec / "launches").exists())
        check(f"{label}: nothing published", not (j / "publication.json").exists())
        check(f"{label}: no output", not (j / "output").exists())
        check(f"{label}: scratch removed", not (j / "preflight").exists())

    edit = scratch("edit") / "edit.json"
    bad = stub.report(str(compiled.config_path))["train_rows"]
    bad[0][1] = list(bad[0][0])
    edit.write_text(json.dumps({"train_rows": bad}))
    refused(
        "preflight reports an unmasked trainer row",
        f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3" {edit}',
        "trainer_rows_differ_from_compiled_rows",
    )
    refused("preflight child exits non-zero", "exit 3", "preflight_child_failed")
    refused("preflight child prints no report", "echo starting; exit 0", "preflight_report_missing")
    refused(
        "preflight child prints broken JSON", "echo '{nope'; exit 0", "preflight_report_missing"
    )
    # A stale passing report must never be read as this preflight's verdict.
    _c, comp, j = t2.compiled_job()
    (j / "run").mkdir(mode=0o700)
    (j / "run" / "preflight.log").write_text(json.dumps(stub.report(str(comp.config_path))) + "\n")
    rec = scratch("rec")
    silent = trainer(source, j / "output", rec, preflight="exit 0")
    expect(
        "a silent preflight after an earlier passing report",
        lambda: t2.supervise(comp, j, silent),
        "preflight_failed",
        "preflight_report_missing",
    )
    check("stale report: the trainer never launched", not (rec / "launches").exists())

    # The preflight's arguments: isolated interpreter, the preflight child, the compiled config
    # and the job's scratch directory (where its own output and prepared cache go).
    args = scratch("args")
    _c, comp, j = t2.compiled_job()
    spy = trainer(
        source,
        j / "output",
        scratch("rec"),
        preflight=f'echo "$@" > {args}/argv; ls -d "$4" 2>/dev/null > {args}/exists; '
        f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"',
    )
    t2.supervise(comp, j, spy)
    check(
        "preflight argv: -I <preflight_step.py> <config> <job>/preflight",
        (args / "argv").read_text().split()
        == ["-I", str(sv.PREFLIGHT), str(comp.config_path), str(j / "preflight")],
    )
    check(
        "the preflight scratch directory starts empty (absent)", (args / "exists").read_text() == ""
    )

    # One wall-clock budget for preflight and trainer together.
    _c, comp, j = t2.compiled_job()
    slow = script(
        f'case "$2" in *preflight_step.py) sleep 1.5; exec {sys.executable} {t2.PREFLIGHT_STUB} '
        f'"$3";; esac\nif [ "$2" = "-m" ]; then sleep 1.5; exit 7; fi\nexit 0\n'
    )
    started = time.monotonic()
    expect(
        "preflight and trainer share the job's wall-clock budget",
        lambda: t2.supervise(comp, j, slow, 2.5),
        "time_limit_exceeded",
    )
    check("the budget was enforced, not waited out", time.monotonic() - started < 10)
    _c, comp, j = t2.compiled_job()
    hang = script('case "$2" in *preflight_step.py) sleep 30;; esac\nexit 0\n')
    expect(
        "a hanging preflight is killed at the budget",
        lambda: t2.supervise(comp, j, hang, 1),
        "time_limit_exceeded",
    )


# -- resume --------------------------------------------------------------------------------------


@contextlib.contextmanager
def _hash_count() -> Iterator[list[str]]:
    """FTF-0713-F3: every base hash the supervisor takes, by directory."""
    real = sv.base_manifest_sha256
    seen: list[str] = []

    def counted(base_directory: Path) -> str:
        seen.append(str(base_directory))
        return real(base_directory)

    sv.base_manifest_sha256 = counted
    try:
        yield seen
    finally:
        sv.base_manifest_sha256 = real


def resume_suite() -> None:
    case, compiled, job = t2.compiled_job()
    record = scratch("rec")
    out = job / "output"
    first = t2.synthetic_output(scratch("syn") / "output", steps=(4,))
    with _hash_count() as hashed:
        t2.supervise(compiled, job, trainer(first, out, record))
    check(
        f"FTF-0713-F3: a run hashes the base twice, before launch and after the run ({hashed})",
        hashed == [str(Path(compiled.config["base_model"]))] * 2,
    )
    full = t2.synthetic_output(scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    resumer = trainer(full, out, record)

    with _hash_count() as hashed:
        receipt = sv.resume_axolotl_run(
            compiled,
            job_directory=job,
            step=4,
            device="cpu",
            wall_clock_seconds=120,
            interpreter=resumer,
        )
    check(
        f"FTF-0713-F3: a resume hashes the base once before launch and once after the run, "
        f"not once per check ({len(hashed)})",
        hashed == [str(Path(compiled.config["base_model"]))] * 2,
    )
    resume_path = job / "axolotl" / "resume-4.yml"
    document = json.loads(resume_path.read_text())
    check(
        "resume: the same config plus resume_from_checkpoint, as its own file",
        {k: v for k, v in document.items() if k != "resume_from_checkpoint"}
        == dict(compiled.config)
        and document["resume_from_checkpoint"] == str(out / "checkpoint-4"),
    )
    launches = (record / "launches").read_text().splitlines()
    check(
        "resume: the trainer is launched on the resume config",
        launches[-1].split() == ["-I", "-m", sv.ENTRY_MODULE, str(resume_path)],
    )
    check(
        "resume: completed from step 4 to 8, generation 2",
        receipt.status == "completed"
        and receipt.resumed_from_step == 4
        and receipt.global_step == 8
        and receipt.publication_generation == 2
        and receipt.config_sha256 == t2.sha(resume_path),
    )
    publication = json.loads((job / "publication.json").read_text())
    check(
        "resume: the publication records generation 2 and the step resumed from",
        publication["generation"] == 2
        and publication["resumed_from_step"] == 4
        and [c["step"] for c in publication["checkpoints"]] == [4, 8],
    )
    # Generation keeps advancing from what was published.
    expect(
        "the same resume config cannot be written twice",
        lambda: sv.resume_axolotl_run(
            compiled,
            job_directory=job,
            step=4,
            device="cpu",
            wall_clock_seconds=120,
            interpreter=resumer,
        ),
        "compile_directory_exists",
        "resume_config_already_written",
    )
    third = sv.resume_axolotl_run(
        compiled,
        job_directory=job,
        step=8,
        device="cpu",
        wall_clock_seconds=120,
        interpreter=resumer,
    )
    check("a second resume publishes generation 3", third.publication_generation == 3)
    resumed = dataclass_replace(compiled, document, resume_path)
    expect(
        "a resume config is not resumed again",
        lambda: cc.compile_resume_config(
            resumed, job_directory=job, checkpoint=out / "checkpoint-4"
        ),
        "config_value_invalid",
        "already_a_resume_config",
    )

    # Untrusted checkpoints are refused before anything is compiled or launched.
    count = len((record / "launches").read_text().splitlines())
    configs = sorted(p.name for p in (job / "axolotl").iterdir())
    expect(
        "resume from a step never published",
        lambda: sv.resume_axolotl_run(
            compiled,
            job_directory=job,
            step=12,
            device="cpu",
            wall_clock_seconds=120,
            interpreter=resumer,
        ),
        "resume_incompatible",
        "checkpoint_not_published",
    )
    check(
        "an unpublished step writes no resume config",
        not (job / "axolotl" / "resume-12.yml").exists(),
    )
    optimizer = out / "checkpoint-8" / "optimizer.pt"
    original = optimizer.read_bytes()
    optimizer.write_bytes(original + b"x")
    expect(
        "resume from a checkpoint changed since publication",
        lambda: sv.resume_axolotl_run(
            compiled,
            job_directory=job,
            step=8,
            device="cpu",
            wall_clock_seconds=120,
            interpreter=resumer,
        ),
        "resume_incompatible",
        "checkpoint_changed_since_publication",
    )
    optimizer.write_bytes(original)
    check(
        "no untrusted resume launched the trainer",
        len((record / "launches").read_text().splitlines()) == count,
    )
    check(
        "a refused resume writes no resume config",
        sorted(p.name for p in (job / "axolotl").iterdir()) == configs,
    )

    # A resume config the installed release refuses is removed.
    _c, comp, j = t2.compiled_job()
    t2.supervise(comp, j, trainer(first, j / "output", scratch("rec")))

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise cc.AxolotlConfigError(
            "axolotl_config_rejected", "installed_axolotl_schema_refused_config"
        )

    with unittest.mock.patch.object(cc, "validate_with_installed_axolotl", refuse):
        expect(
            "the installed release refuses the resume config",
            lambda: cc.compile_resume_config(
                comp, job_directory=j, checkpoint=j / "output" / "checkpoint-4"
            ),
            "axolotl_config_rejected",
        )
    check("a refused resume config is removed", not (j / "axolotl" / "resume-4.yml").exists())
    resumed4 = cc.compile_resume_config(
        comp, job_directory=j, checkpoint=j / "output" / "checkpoint-4"
    )
    raw = resumed4.config_path.read_bytes()
    check(
        "the resume config is canonical JSON, hashed and validated",
        raw == (cc._canonical(dict(resumed4.config)) + "\n").encode()
        and resumed4.config_sha256 == t2.sha(resumed4.config_path)
        and resumed4.datasets == comp.datasets
        and resumed4.training_config_sha256 == comp.training_config_sha256,
    )
    shutil.copytree(j / "output" / "checkpoint-4", j / "other" / "checkpoint-4")
    expect(
        "resume from a path that is not a job checkpoint",
        lambda: cc.compile_resume_config(
            comp, job_directory=j, checkpoint=j / "other" / "checkpoint-4"
        ),
        "resume_incompatible",
    )


def dataclass_replace(compiled: Any, document: dict[str, Any], path: Path) -> Any:
    import dataclasses
    from types import MappingProxyType

    return dataclasses.replace(compiled, config=MappingProxyType(document), config_path=path)


# -- one wall-clock budget for every phase after the device probe --------------------------------


def budget_suite() -> None:
    """The content check, the preflight and the load-back are charged to the job's
    `wall_clock_seconds`, not only bounded by their own caps: a child that hangs after the trainer
    stops at the job's deadline, with that phase's own typed code, and a resume's preflight gets
    only what its content check left."""
    source = t2.synthetic_output(scratch("syn") / "output")
    stub_preflight = f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"'
    stub_checkpoints = f'shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} "$@"'
    for label, checkpoints, load_back, reason in (
        ("a hanging content check", "sleep 60", f"cat {load_report()}", "partial_checkpoint"),
        ("a hanging load-back", stub_checkpoints, "sleep 60", "artifact_load_failed"),
    ):
        _c, comp, j = t2.compiled_job()
        interp = script(
            f'case "$2" in *preflight_step.py) {stub_preflight};;\n'
            f"  *checkpoint_check.py) {checkpoints};; esac\n"
            f'if [ "$2" = "-m" ]; then mkdir -p {j}/output; '
            f"cp -r {source}/. {j}/output/; exit 0; fi\n"
            f"{load_back}\nexit 0\n"
        )
        started = time.monotonic()
        exc = expect(
            f"{label} after the trainer, with a 4-second job budget",
            functools.partial(t2.supervise, comp, j, interp, 4),
            reason,
        )
        took = time.monotonic() - started
        check(
            f"{label}: stopped at the job's deadline ({took:.1f}s), not its own 600-second cap",
            took < 20,
        )
        check(
            f"{label}: typed as that phase's timeout",
            getattr(exc, "reason", "").endswith("timed_out"),
        )
        check(f"{label}: nothing published", not (j / "publication.json").exists())

    # Before a resume the content check runs first; the preflight then gets only what is left of
    # the job's budget, never a fresh `wall_clock_seconds` of its own.
    _c, comp, j = t2.compiled_job()
    first = t2.synthetic_output(scratch("syn") / "output", steps=(4,))
    rec = scratch("rec")
    t2.supervise(comp, j, trainer(first, j / "output", rec))
    launched = len((rec / "launches").read_text().splitlines())
    marks = scratch("marks")
    started = time.monotonic()
    expect(
        "a resume whose content check used most of a 6-second budget: the preflight is cut off",
        lambda: sv.resume_axolotl_run(
            comp,
            job_directory=j,
            step=4,
            device="cpu",
            wall_clock_seconds=6,
            interpreter=trainer(
                first,
                j / "output",
                rec,
                checkpoints=f'sleep 3; shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} "$@"',
                preflight=f"sleep 5; touch {marks}/preflight-finished; "
                f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"',
            ),
        ),
        "time_limit_exceeded",
    )
    took = time.monotonic() - started
    check(
        "the preflight after a slow content check was killed at the job's deadline, not run out",
        not (marks / "preflight-finished").exists(),
    )
    # Generous on a loaded runner (the input checks before the deadline is set are included); the
    # marker above is what tells a preflight cut off from one run to its end.
    check(f"the resume stopped near the job's deadline ({took:.1f}s), not long after", took < 12)
    check(
        "no trainer was launched after the preflight was cut off",
        len((rec / "launches").read_text().splitlines()) == launched,
    )


# -- checkpoint contents -------------------------------------------------------------------------


def content_suite() -> None:
    """The files a resume restores are content-verified (certifier DoD): judged from the content
    child's facts at publication (`partial_checkpoint`) and before a resume
    (`resume_incompatible`)."""
    good = cstub.facts(4)
    sv.check_checkpoint_facts(copy.deepcopy(good), 4, code="partial_checkpoint")
    adapter_names = sorted(good["adapter"])
    a_name = next(n for n in adapter_names if ".lora_A." in n)
    b_name = next(n for n in adapter_names if ".lora_B." in n)

    def edited(edit: Callable[[dict[str, Any]], object], step: int = 4) -> Callable[[], object]:
        facts = copy.deepcopy(good)
        edit(facts)
        return functools.partial(sv.check_checkpoint_facts, facts, step, code="partial_checkpoint")

    def opt(**change: Any) -> Callable[[dict[str, Any]], None]:
        return lambda f: f["optimizer"].update(change)

    def tensor(name: str, **change: Any) -> Callable[[dict[str, Any]], None]:
        return lambda f: f["adapter"][name].update(change)

    prefix = "checkpoint_content_invalid_"
    cases: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
        (
            "a file failed to load",
            lambda f: f.__setitem__("error", "optimizer_unreadable"),
            "file_unreadable",
        ),
        (
            "trainer state at another step",
            lambda f: f.__setitem__("trainer_step", 8),
            "trainer_state_step",
        ),
        (
            "trainer state step a float",
            lambda f: f.__setitem__("trainer_step", 4.0),
            "trainer_state_step",
        ),
        ("trainer state step missing", lambda f: f.pop("trainer_step"), "trainer_state_step"),
        ("not a LoRA adapter", lambda f: f.__setitem__("peft_type", "IA3"), "adapter"),
        ("rank missing", lambda f: f.__setitem__("rank", None), "adapter"),
        ("adapter missing", lambda f: f.__setitem__("adapter", None), "adapter"),
        ("adapter empty", lambda f: f.__setitem__("adapter", {}), "adapter"),
        ("adapter tensor not finite", tensor(b_name, finite=False), "adapter"),
        ("adapter finite flag truthy, not True", tensor(a_name, finite=1), "adapter"),
        ("lora_A of another rank", tensor(a_name, shape=[8, 16]), "adapter"),
        ("lora_B of another rank", tensor(b_name, shape=[16, 8]), "adapter"),
        ("adapter tensor not 2-D", tensor(a_name, shape=[4]), "adapter"),
        ("adapter tensor shape missing", tensor(a_name, shape=None), "adapter"),
        (
            "adapter tensor facts not an object",
            lambda f: f["adapter"].__setitem__(a_name, None),
            "adapter",
        ),
        (
            "a non-LoRA tensor in the adapter",
            lambda f: f["adapter"].__setitem__("x.weight", {"shape": [4, 4], "finite": True}),
            "adapter",
        ),
        ("a lora_A without its lora_B", lambda f: f["adapter"].pop(b_name), "adapter"),
        (
            "only lora_B tensors",
            lambda f: [f["adapter"].pop(n) for n in adapter_names if ".lora_A." in n],
            "adapter",
        ),
        ("optimizer missing", lambda f: f.__setitem__("optimizer", None), "optimizer"),
        ("optimizer state for other parameters", opt(state_ids=[0, 1, 2]), "optimizer"),
        ("optimizer groups name other parameters", opt(param_ids=[0, 1, 2]), "optimizer"),
        ("optimizer state ids not a list", opt(param_ids=None, state_ids=None), "optimizer"),
        (
            "optimizer for more parameters than the adapter",
            opt(param_ids=[0, 1, 2, 3, 4], state_ids=[0, 1, 2, 3, 4]),
            "optimizer",
        ),
        ("optimizer at another step", opt(steps=[3.0]), "optimizer"),
        ("optimizer states at mixed steps", opt(steps=[3.0, 4.0]), "optimizer"),
        ("optimizer state not finite", opt(finite=False), "optimizer"),
        ("optimizer finite flag truthy, not True", opt(finite=1), "optimizer"),
        (
            "scheduler at another step",
            lambda f: f.__setitem__("scheduler_last_epoch", 3),
            "scheduler",
        ),
        ("scheduler step missing", lambda f: f.pop("scheduler_last_epoch"), "scheduler"),
        (
            "scheduler step a float",
            lambda f: f.__setitem__("scheduler_last_epoch", 4.0),
            "scheduler",
        ),
        (
            "rng state without numpy",
            lambda f: f.__setitem__("rng_keys", ["cpu", "python"]),
            "rng_state",
        ),
        (
            "rng state without the CPU generator",
            lambda f: f.__setitem__("rng_keys", ["numpy", "python"]),
            "rng_state",
        ),
        ("rng keys not a list", lambda f: f.__setitem__("rng_keys", None), "rng_state"),
    ]
    for label, edit, reason in cases:
        expect(label, edited(edit), "partial_checkpoint", prefix + reason)
    at_one = cstub.facts(1)
    at_one["scheduler_last_epoch"] = True
    expect(
        "scheduler step a bool (True == 1)",
        functools.partial(sv.check_checkpoint_facts, at_one, 1, code="partial_checkpoint"),
        "partial_checkpoint",
        prefix + "scheduler",
    )
    for label, facts in (("no facts", None), ("facts not an object", [good])):
        expect(
            label,
            functools.partial(sv.check_checkpoint_facts, facts, 4, code="resume_incompatible"),
            "resume_incompatible",
            prefix + "file_unreadable",
        )
    extra = copy.deepcopy(good)
    extra["rng_keys"].append("cuda")
    sv.check_checkpoint_facts(extra, 4, code="partial_checkpoint")
    check("a CUDA run's extra RNG generator is accepted", True)

    # At publication: a checkpoint whose contents are wrong is never published.
    case, compiled, job = t2.compiled_job()
    record = scratch("rec")
    source = t2.synthetic_output(scratch("syn") / "output")
    edit_file = scratch("edit") / "edit.json"
    edit_file.write_text(json.dumps({"optimizer": {"finite": False}}))
    bad = f'shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} --edit {edit_file} "$@"'
    expect(
        "publication: a checkpoint with non-finite optimizer state",
        lambda: t2.supervise(
            compiled, job, trainer(source, job / "output", record, checkpoints=bad)
        ),
        "partial_checkpoint",
        prefix + "optimizer",
    )
    check("publication: nothing published", not (job / "publication.json").exists())
    check(
        "publication: output quarantined",
        not (job / "output").exists() and (job / "quarantine").is_dir(),
    )
    check("publication: load-back never ran", not (record / "load-check").exists())

    args = scratch("args")
    children: tuple[tuple[str, str, str | None], ...] = (
        ("the content child exits non-zero", "exit 2", "no_verdict"),
        ("the content child prints no verdict", "echo loading; exit 0", "no_verdict"),
        ("the content verdict has no checkpoints", "echo '{\"x\": 1}'; exit 0", "no_verdict"),
        (
            "the content verdict omits a checkpoint",
            "echo '{\"checkpoints\": {}}'; exit 0",
            "file_unreadable",
        ),
        (
            "content child argv",
            f'echo "$@" > {args}/argv; shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} "$@"',
            None,
        ),
    )
    for child_label, child, child_reason in children:
        _c, comp, j = t2.compiled_job()
        interp = trainer(source, j / "output", scratch("rec"), checkpoints=child)
        if child_reason is None:
            t2.supervise(comp, j, interp)
            check(
                "the content child runs as `-I checkpoint_check.py <every checkpoint>`",
                (args / "argv").read_text().split()
                == ["-I", str(sv.CHECKPOINT_CHECK)]
                + [str(j / "output" / f"checkpoint-{n}") for n in (4, 8)],
            )
            continue
        expect(
            child_label,
            functools.partial(t2.supervise, comp, j, interp),
            "partial_checkpoint",
            prefix + child_reason,
        )

    # A stale passing verdict is never read as this check's.
    _c, comp, j = t2.compiled_job()
    (j / "run").mkdir(mode=0o700)
    stale = {"checkpoints": {str(j / "output" / f"checkpoint-{n}"): cstub.facts(n) for n in (4, 8)}}
    (j / "run" / "checkpoint_check.log").write_text(json.dumps(stale) + "\n")
    expect(
        "a silent content child after an earlier passing verdict",
        lambda: t2.supervise(
            comp, j, trainer(source, j / "output", scratch("rec"), checkpoints="exit 0")
        ),
        "partial_checkpoint",
        prefix + "no_verdict",
    )
    _c, comp, j = t2.compiled_job()
    with unittest.mock.patch.object(sv, "CHECKPOINT_CHECK_SECONDS", 1):
        expect(
            "a hanging content child",
            lambda: t2.supervise(
                comp, j, trainer(source, j / "output", scratch("rec"), checkpoints="sleep 30")
            ),
            "partial_checkpoint",
            prefix + "check_timed_out",
        )

    # Before a resume: the published checkpoint's contents are checked again, before anything runs.
    _c, comp, j = t2.compiled_job()
    first = t2.synthetic_output(scratch("syn") / "output", steps=(4,))
    rec = scratch("rec")
    t2.supervise(comp, j, trainer(first, j / "output", rec))
    edit_file.write_text(json.dumps({"scheduler_last_epoch": 0}))
    preflights = scratch("pf")
    expect(
        "resume from a checkpoint whose scheduler state is wrong",
        lambda: sv.resume_axolotl_run(
            comp,
            job_directory=j,
            step=4,
            device="cpu",
            wall_clock_seconds=120,
            interpreter=trainer(
                first,
                j / "output",
                rec,
                checkpoints=bad,
                preflight=f'touch {preflights}/ran; exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"',
            ),
        ),
        "resume_incompatible",
        prefix + "scheduler",
    )
    check(
        "content-refused resume: one launch only (the first run)",
        len((rec / "launches").read_text().splitlines()) == 1,
    )
    check("content-refused resume: no preflight ran", not (preflights / "ran").exists())
    check(
        "content-refused resume: the published checkpoint is kept",
        (j / "output" / "checkpoint-4").is_dir()
        and json.loads((j / "publication.json").read_text())["generation"] == 1,
    )


# -- the two children themselves, run in-process ------------------------------------------------


def _real_checkpoint(step: int = 4) -> Path:
    """A checkpoint directory with REAL files in the formats the trainer writes (safetensors,
    `torch.save` dicts, the RNG state as `transformers` saves it), shaped like the stub's facts."""
    import random

    import numpy as np
    import torch
    from safetensors.torch import save_file

    directory = scratch("ckpt") / f"checkpoint-{step}"
    directory.mkdir()
    (directory / "trainer_state.json").write_text(json.dumps({"global_step": step}))
    (directory / "adapter_config.json").write_text(json.dumps({"peft_type": "LORA", "r": 4}))
    tensors = {}
    for module in ("q_proj", "v_proj"):
        tensors[f"{cstub.LAYER}.{module}.lora_A.weight"] = torch.ones(4, 16)
        tensors[f"{cstub.LAYER}.{module}.lora_B.weight"] = torch.ones(16, 4)
    save_file(tensors, str(directory / "adapter_model.safetensors"))
    state = {
        i: {
            "step": torch.tensor(float(step)),
            "exp_avg": torch.zeros(2),
            "exp_avg_sq": torch.ones(2),
        }
        for i in range(4)
    }
    groups = [{"params": [0, 1, 2, 3], "lr": 0.001}, {"params": [], "lr": 0.001}]
    torch.save({"state": state, "param_groups": groups}, directory / "optimizer.pt")
    torch.save({"last_epoch": step, "base_lrs": [0.001]}, directory / "scheduler.pt")
    rng = {
        "python": random.getstate(),
        "numpy": np.random.get_state(),
        "cpu": torch.get_rng_state(),
    }
    torch.save(rng, directory / "rng_state.pth")
    return directory


class _Gadget:
    """Not a tensor, dict or numpy type: `weights_only` loading must refuse to rebuild it."""


class _GadgetDict(dict):
    """A dict that `weights_only` loading must refuse to rebuild. Rebuilt, it would read exactly
    like the real file, so only the refusal tells the two loads apart."""


def checkpoint_child_suite() -> None:
    import contextlib
    import io

    import torch

    cchk = checkpoint_check

    directory = _real_checkpoint()
    facts = cchk._facts(str(directory))
    check("real checkpoint files give exactly the expected facts", facts == cstub.facts(4))
    sv.check_checkpoint_facts(facts, 4, code="partial_checkpoint")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cchk.main([str(directory), str(_real_checkpoint(8))])
    printed = json.loads(out.getvalue())
    check(
        "the child prints one verdict naming every checkpoint",
        code == 0
        and list(printed) == ["checkpoints"]
        and printed["checkpoints"][str(directory)] == cstub.facts(4)
        and len(printed["checkpoints"]) == 2,
    )

    def variant(edit: Callable[[Path], object]) -> dict[str, Any]:
        d = _real_checkpoint()
        edit(d)
        return cchk._facts(str(d))

    def poison_adapter(d: Path) -> None:
        from safetensors.torch import load_file, save_file

        t = load_file(str(d / "adapter_model.safetensors"))
        next(iter(t.values()))[0, 0] = float("inf")
        save_file(t, str(d / "adapter_model.safetensors"))

    def poison_optimizer(d: Path) -> None:
        o = torch.load(d / "optimizer.pt", weights_only=True)
        o["state"][2]["exp_avg_sq"][0] = float("nan")
        torch.save(o, d / "optimizer.pt")

    def extra_entry(d: Path) -> None:
        o = torch.load(d / "optimizer.pt", weights_only=True)
        o["state"][0]["note"] = 3
        torch.save(o, d / "optimizer.pt")

    def gadget_rng(d: Path) -> None:
        torch.save({"python": _Gadget(), "numpy": 0, "cpu": 0}, d / "rng_state.pth")

    def gadget(name: str) -> Callable[[Path], None]:
        def edit(d: Path) -> None:
            torch.save(_GadgetDict(torch.load(d / name, weights_only=True)), d / name)

        return edit

    def truncate(name: str) -> Callable[[Path], object]:
        return lambda d: (d / name).write_bytes((d / name).read_bytes()[:5])

    def nan_step(d: Path) -> None:
        (d / "trainer_state.json").write_text('{"global_step": NaN}')

    bad_adapter = variant(poison_adapter)
    check(
        "a non-finite adapter value is reported",
        [v["finite"] for v in bad_adapter["adapter"].values()].count(False) == 1,
    )
    check(
        "a NaN optimizer moment is reported",
        variant(poison_optimizer)["optimizer"]["finite"] is False,
    )
    check(
        "a non-tensor optimizer entry is not a tensor fact",
        variant(extra_entry)["optimizer"] == cstub.facts(4)["optimizer"],
    )
    check(
        "a pickled object in the RNG file is never rebuilt",
        variant(gadget_rng).get("error") == "rng_state_unreadable",
    )
    for name, stage in (("optimizer.pt", "optimizer"), ("scheduler.pt", "scheduler")):
        check(
            f"a pickled object in {name} is never rebuilt",
            variant(gadget(name)).get("error") == f"{stage}_unreadable",
        )
    for name, stage in (
        ("trainer_state.json", "trainer_state"),
        ("adapter_config.json", "adapter"),
        ("adapter_model.safetensors", "adapter"),
        ("optimizer.pt", "optimizer"),
        ("scheduler.pt", "scheduler"),
        ("rng_state.pth", "rng_state"),
    ):
        got = variant(truncate(name))
        check(
            f"a truncated {name} is {stage}_unreadable", got.get("error") == f"{stage}_unreadable"
        )
    check("a NaN trainer step is reported as none", variant(nan_step)["trainer_step"] is None)


def preflight_child_suite() -> None:
    import contextlib
    import io
    import types

    import torch

    seen: dict[str, Any] = {}

    class Model(torch.nn.Module):
        def __init__(self, *, lora_scale: float = 1.0, loss: float | None = None) -> None:
            super().__init__()
            self.base = torch.nn.Parameter(torch.ones(2), requires_grad=False)
            self.q = torch.nn.Module()
            for factor, start in (("lora_A", torch.ones(2)), ("lora_B", torch.zeros(2))):
                holder = torch.nn.Module()
                holder.weight = torch.nn.Parameter(start)
                setattr(self.q, factor, torch.nn.ModuleDict({"default": holder}))
            self.lora_scale = lora_scale
            self.fixed = loss

        def forward(self, **inputs: Any) -> Any:
            seen["training"] = self.training
            seen["inputs"] = sorted(inputs)
            a, b = (p for n, p in self.named_parameters() if ".lora_" in n)
            loss = (a * self.lora_scale).sum() * 0 + (b * a).sum() + 1.5
            if self.fixed is not None:
                loss = loss * 0 + self.fixed
            return types.SimpleNamespace(loss=loss)

    rows = [
        {"input_ids": [5, 6, 7], "labels": [-100, 6, 7]},
        {"input_ids": [8, 9], "labels": [-100, 9]},
    ]
    batch = {
        "input_ids": torch.tensor([[5, 6, 7]]),
        "labels": torch.tensor([[-100, 6, 7]]),
        "attention_mask": torch.tensor([[1, 1, 1]]),
        "position_ids": torch.tensor([[0, 1, 2]]),
    }

    def modules(model: Model) -> dict[str, types.ModuleType]:
        def load_cfg(path: str, **overrides: Any) -> Any:
            seen["cfg"] = (path, overrides)
            return {"cfg": path}

        def load_datasets(*, cfg: Any) -> Any:
            seen["datasets_cfg"] = cfg
            return types.SimpleNamespace(train_dataset=rows)

        def setup_model_and_trainer(cfg: Any, meta: Any) -> Any:
            seen["setup"] = (cfg, meta.train_dataset is rows)
            trainer = types.SimpleNamespace(get_train_dataloader=lambda: iter([batch]))
            model.eval()
            return trainer, model, None, None, None

        found = {}
        for name, attrs in (
            ("axolotl.cli.config", {"load_cfg": load_cfg}),
            ("axolotl.common.datasets", {"load_datasets": load_datasets}),
            ("axolotl.train", {"setup_model_and_trainer": setup_model_and_trainer}),
        ):
            module = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            found[name] = module
        return found

    def run(model: Model) -> tuple[int, dict[str, Any]]:
        out = io.StringIO()
        with unittest.mock.patch.dict(sys.modules, modules(model)), contextlib.redirect_stdout(out):
            code = preflight_step.main(["/job/axolotl/config.yml", "/job/preflight"])
        return code, json.loads(out.getvalue())

    code, report = run(Model())
    check("the preflight child exits 0", code == 0)
    check(
        "it builds the trainer from the config, with output and cache in its scratch directory",
        seen["cfg"]
        == (
            "/job/axolotl/config.yml",
            {
                "output_dir": "/job/preflight/output",
                "dataset_prepared_path": "/job/preflight/prepared",
            },
        )
        and seen["datasets_cfg"] == {"cfg": "/job/axolotl/config.yml"}
        and seen["setup"] == ({"cfg": "/job/axolotl/config.yml"}, True),
    )
    check(
        "it reports every trainer row as [input_ids, labels]",
        report["train_rows"] == [[r["input_ids"], r["labels"]] for r in rows],
    )
    check(
        "it reports the first batch's three columns only",
        report["batch"]
        == {"input_ids": [[5, 6, 7]], "attention_mask": [[1, 1, 1]], "labels": [[-100, 6, 7]]},
    )
    check(
        "the forward pass runs in training mode on exactly those columns",
        seen["training"] is True and seen["inputs"] == ["attention_mask", "input_ids", "labels"],
    )
    check("it reports the finite loss", report["loss"] == 1.5)
    check(
        "it reports each parameter's requires_grad and gradient norm",
        report["parameters"]
        == {
            "base": {"requires_grad": False, "grad_norm": None},
            "q.lora_A.default.weight": {"requires_grad": True, "grad_norm": 0.0},
            "q.lora_B.default.weight": {
                "requires_grad": True,
                "grad_norm": float(torch.ones(2).norm()),
            },
        },
    )
    _code, nan_report = run(Model(loss=float("nan")))
    check("a non-finite loss is reported as none", nan_report["loss"] is None)


# -- GPU clauses on a simulated GPU --------------------------------------------------------------


def gpu_requirements(root: Path, *, bf16: bool) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=24,
        require_bf16=bf16,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=t2.t5.Store(),
    )


def without_bf16(host: Any) -> Any:
    """The same scripted host, but its GPUs are compute capability 7.0 (no bf16) -- in nvidia-smi
    and in the machine FTF-0705's real torch probe script reads, consistently."""
    for card in host.machine["cards"]:
        card["capability"] = [7, 0]
    host.commands["nvidia-smi"] = t2.t5.nv.CommandResult(0, t2.t5.smi_for_machine(host.machine), "")
    return host


@contextlib.contextmanager
def receipts() -> Any:
    """The `EngineRunReceipt`s the supervisor hands `training-job run` while this is open:
    `training_job.supervise_axolotl_run` is called exactly as the command calls it and its result
    is recorded and returned unchanged; nothing is replaced. The command's printed receipt has no
    preflight fields, so this is where what the supervisor carried can be read."""
    seen: list[Any] = []
    inner = tj.supervise_axolotl_run

    def observed(*args: Any, **kwargs: Any) -> Any:
        receipt = inner(*args, **kwargs)
        seen.append(receipt)
        return receipt

    tj.supervise_axolotl_run = observed
    try:
        yield seen
    finally:
        tj.supervise_axolotl_run = inner


def blocked_by(label: str, exc: Exception | None, stage: str, case: Any) -> None:
    """The refusal is the command's own typed BLOCKED (exit 3) from `stage`; a refused prepare
    leaves no job directory and no marker, a refused run publishes nothing."""
    job = case.root / case.config.config_sha256
    check(
        f"{label}: BLOCKED by `training-job {stage}`, exit 3 (got {exc!r})",
        isinstance(exc, live.Refused)
        and (exc.stage, exc.status, exc.state, exc.exit_code)
        == (stage, "BLOCKED", "blocked", live.cli.EXIT_BLOCKED),
    )
    if stage == "prepare":
        check(f"{label}: no job directory and no marker left", t2.nothing_left(case))
    else:
        check(
            f"{label}: nothing published, no output",
            not (job / "publication.json").exists() and not (job / "output").exists(),
        )


def gpu_suite() -> None:
    """QLoRA (4-bit), bf16 and the GPU dispatch on a SIMULATED GPU, through `training-job
    prepare` then `training-job run` on `--device cuda`: FTF-0705's scripted host facts qualify
    the devices (the worker's stored profile, read narrowed to the leased GPU: `t2.HostProfiles`),
    FTF-R003-P2-F1's device probe (a stand-in verdict in the trainer's own environment) observes
    the leased one, and the compiled config is validated by the pinned release."""
    source = t2.synthetic_output(scratch("syn") / "output")
    a10g = ("NVIDIA A10G", 16)
    for method, dtype in (("qlora", "bf16"), ("lora", "bf16"), ("qlora", "fp16")):
        label = f"{method}/{dtype}"
        case = fix.build(method=method, dtype=dtype)
        job = case.root / case.config.config_sha256
        record = scratch("rec")
        # GPU 0 is 16 GiB, GPU 1 an 80 GiB A100; the job needs 24 GiB: FTF-0705 qualifies (1,).
        profiles = t2.HostProfiles(
            gpu_requirements(case.root, bf16=dtype == "bf16"),
            t2.scripted_gpu_host(case.root, gpus=(a10g, t2.A100)),
        )
        qualified = getattr(profiles.probed, "qualified_device_indices", None)
        check(f"{label}: the simulated host qualifies only GPU 1", qualified == (1,))
        # A lease on GPU 0, which FTF-0705 did not qualify: no profile, never a run.
        other = fix.build(method=method, dtype=dtype)
        other_record = scratch("rec")
        exc = expect(
            f"{label}: a lease on the unqualified GPU 0",
            functools.partial(
                t2.run,
                other,
                "gpu",
                profiles=t2.HostProfiles(
                    gpu_requirements(other.root, bf16=dtype == "bf16"),
                    t2.scripted_gpu_host(other.root, gpus=(a10g, t2.A100)),
                ),
                device_uuid=t2.gpu_uuid(0),
                interpreter=t2.gpu_host_interpreter(
                    other_record,
                    scratch("o") / "out",
                    {"0": t2.probe_verdict(a10g), "1": t2.probe_verdict(t2.A100)},
                    source,
                ),
            ),
            "profile_missing",
        )
        blocked_by(f"{label}: a lease on the unqualified GPU 0", exc, "prepare", other)
        check(
            f"{label}: the unqualified GPU 0 never launched",
            not (other_record / "launched").exists(),
        )
        with receipts() as seen:
            done = t2.run(
                case,
                "gpu",
                profiles=profiles,
                device_uuid=t2.gpu_uuid(1),
                interpreter=t2.gpu_host_interpreter(
                    record,
                    job / "output",
                    {"0": t2.probe_verdict(a10g), "1": t2.probe_verdict(t2.A100)},
                    source,
                ),
            )
        config_path = job / "axolotl" / cc.CONFIG_NAME
        config = json.loads(config_path.read_text())
        validated = cc.validate_with_installed_axolotl(config_path, t2.sha(config_path))
        quantized = method == "qlora"
        check(
            f"{label}: compiled for the pinned release (adapter, 4-bit load, precision)",
            config["adapter"] == method
            and config["load_in_4bit"] is quantized
            and config["bf16"] is (dtype == "bf16")
            and config["fp16"] is (dtype == "fp16"),
        )
        check(
            f"{label}: the pinned release's validate_config accepts it unchanged",
            validated["adapter"] == method
            and validated["load_in_4bit"] is quantized
            and validated["bf16"] is (dtype == "bf16"),
        )
        trainer_env = t2.env_of(record / "trainer-env")
        check(
            f"{label}: on the simulated GPU it runs on cuda, on the leased, qualified GPU only",
            done.prepared.get("status") == "PREPARED"
            and done.result.get("status") == "COMPLETED"
            and isinstance(profiles.probed, SupportedNvidiaProfile)
            and profiles.asked == [(live.WORKER, t2.gpu_uuid(1))] * 2
            and done.receipt.get("status") == "completed"
            and done.receipt.get("device") == "cuda"
            and done.receipt.get("gpu_indices") == list(qualified or ())
            and done.receipt.get("config_sha256") == t2.sha(config_path)
            and trainer_env.get("CUDA_VISIBLE_DEVICES") == "1",
        )
        check(
            f"{label}: after a passing preflight (the supervisor's own receipt of this run)",
            len(seen) == 1
            and seen[0].publication_sha256 == done.receipt.get("publication_sha256")
            and seen[0].publication_sha256 == t2.sha(job / "publication.json")
            and seen[0].gpu_indices == qualified
            and seen[0].preflight_loss == 4.25
            and bool(seen[0].adapter_gradient_norms),
        )
        # The probe sees a CPU fallback: blocked before any preflight or launch.
        fallback = fix.build(method=method, dtype=dtype)
        fb_record = scratch("rec")
        exc = expect(
            f"{label}: the trainer environment has no CUDA device",
            functools.partial(
                t2.run,
                fallback,
                "gpu",
                profiles=t2.HostProfiles(
                    gpu_requirements(fallback.root, bf16=dtype == "bf16"),
                    t2.scripted_gpu_host(fallback.root),
                ),
                device_uuid=t2.gpu_uuid(0),
                interpreter=t2.gpu_host_interpreter(fb_record, scratch("o") / "out", {}, source),
            ),
            "gpu_unavailable",
            "trainer_environment_has_no_cuda_device",
        )
        check(f"{label}: CPU fallback is blocked", getattr(exc, "state", None) == "blocked")
        blocked_by(f"{label}: CPU fallback", exc, "run", fallback)
        check(f"{label}: CPU fallback never launched", not (fb_record / "launched").exists())
        check(
            f"{label}: CPU fallback ran no preflight",
            not (fallback.root / fallback.config.config_sha256 / "run" / "preflight.log").exists(),
        )
        # Without a qualified GPU the worker holds no SUPPORTED profile for the lease: blocked,
        # never a run. "This host" is the real FTF-0705 probe of this machine, asked for a GPU
        # it does not have.
        hosts: tuple[tuple[str, Any, bool, str, bool], ...] = (
            ("this host", None, dtype == "bf16", live.DEVICE_UUID, False),
            (
                "a GPU below the memory requirement",
                t2.scripted_gpu_host(case.root, total_gib=16),
                False,
                t2.gpu_uuid(0),
                True,
            ),
        )
        for host_label, other_host, bf16, leased, never_supported in hosts:
            again = fix.build(method=method, dtype=dtype)
            launched = scratch("l")
            stored = t2.HostProfiles(gpu_requirements(again.root, bf16=bf16), other_host)
            if never_supported:
                check(
                    f"{label} on {host_label}: FTF-0705 does not qualify it",
                    not isinstance(stored.probed, SupportedNvidiaProfile),
                )
            exc = expect(
                f"{label} on {host_label}",
                functools.partial(
                    t2.run,
                    again,
                    "gpu",
                    profiles=stored,
                    device_uuid=leased,
                    interpreter=t2.interpreter(f"touch {launched}/x\nexit 0\n"),
                ),
                "profile_missing",
            )
            check(f"{label} on {host_label}: blocked", getattr(exc, "state", None) == "blocked")
            blocked_by(f"{label} on {host_label}", exc, "prepare", again)
            check(
                f"{label} on {host_label}: the profile was asked for the leased GPU",
                stored.asked == [(live.WORKER, leased)],
            )
            check(f"{label} on {host_label}: nothing launched", not (launched / "x").exists())
        cpu = fix.build(method=method, dtype=dtype)
        exc = expect(
            f"{label} never runs on `--device cpu`",
            functools.partial(t2.run, cpu, "cpu_proof", interpreter=t2.interpreter("exit 1\n")),
            "cpu_proof_not_eligible",
            "cpu_runs_fp32_lora_only",
        )
        blocked_by(f"{label} never runs on `--device cpu`", exc, "prepare", cpu)
    # bf16 required but the simulated GPU lacks it (capability 7.0): not qualified, blocked.
    case = fix.build(method="qlora", dtype="bf16")
    no_bf16 = t2.HostProfiles(
        gpu_requirements(case.root, bf16=True), without_bf16(t2.scripted_gpu_host(case.root))
    )
    probed = no_bf16.probed
    check(
        "a GPU without bf16 is blocked as bf16_unsupported for a bf16 job",
        not isinstance(probed, SupportedNvidiaProfile)
        and getattr(probed, "code", None) == "bf16_unsupported",
    )
    exc = expect(
        "qlora/bf16 on a GPU without bf16",
        functools.partial(
            t2.run,
            case,
            "gpu",
            profiles=no_bf16,
            device_uuid=t2.gpu_uuid(0),
            interpreter=t2.interpreter("exit 1\n"),
        ),
        "profile_missing",
    )
    blocked_by("qlora/bf16 on a GPU without bf16", exc, "prepare", case)
    command = (
        "uv run --no-sync python3 tests/integration/test_ftf_r003_p3_real_run.py --profile gpu"
    )
    BLOCKED.extend(
        [
            "BLOCKED_EXTERNAL: QLoRA 4-bit training on CUDA -- proven on a simulated GPU, owed on "
            f"real hardware: {command} --method qlora --precision bf16",
            "BLOCKED_EXTERNAL: bf16 training on CUDA -- proven on a simulated GPU, owed on real "
            f"hardware: {command} --method lora --precision bf16",
            "BLOCKED_EXTERNAL: real-model-family qualification -- owed on real hardware: "
            f"{command} --method lora --precision bf16 --base-model <local model directory>",
        ]
    )


# -- CI: the network-denied run cannot be skipped silently ---------------------------------------

NETWORK_JOB = "axolotl-network-denied-training-integration"
REAL_RUN = "tests/integration/test_ftf_r003_p3_real_run.py"


def ci_suite() -> None:
    import contextlib
    import io
    import subprocess
    import types

    import yaml

    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    runs = {
        name: [step.get("run", "") for step in job.get("steps", [])] for name, job in jobs.items()
    }
    check("the network-denied run has its own job", NETWORK_JOB in jobs)
    check("ci-verdict needs the network-denied job", NETWORK_JOB in jobs["ci-verdict"]["needs"])
    check(
        "CI runs the network-denied proof with --require-network-denied (a block fails the job)",
        f"uv run --no-sync python3 {REAL_RUN} --network-denied --require-network-denied"
        in runs.get(NETWORK_JOB, []),
    )
    sysctl = [name for name, steps in runs.items() if any("apparmor_restrict" in r for r in steps)]
    check("the AppArmor sysctl is set in the network-denied job only", sysctl == [NETWORK_JOB])
    axolotl = runs["axolotl-training-adapter-integration"]
    check(
        "the Axolotl job runs the P3 task test and the P3 real run",
        "uv run --no-sync python3 tests/tasks/test_ftf_r003_p3.py" in axolotl
        and f"uv run --no-sync python3 {REAL_RUN}" in axolotl,
    )

    spec = importlib.util.spec_from_file_location("ftf_r003_p3_real", ROOT / REAL_RUN)
    assert spec is not None and spec.loader is not None
    real: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)  # its suites do not run
    refused = types.SimpleNamespace(returncode=1)
    for required, expected in ((True, 1), (False, 2)):
        out = io.StringIO()
        with (
            unittest.mock.patch.object(subprocess, "run", return_value=refused),
            contextlib.redirect_stdout(out),
        ):
            code = real.network_denied_run(required=required)
        check(
            f"a host refusing the namespace: exit {expected} with required={required}",
            code == expected and "BLOCKED_EXTERNAL: network-denied run" in out.getvalue(),
        )
    # The canary: a namespace that still connects (or fails some other way) fails the run, exit 1,
    # whether or not the run is required, before any job is built or trained.
    for canary_exit, label in ((1, "connects"), (2, "fails other than unreachable")):
        out = io.StringIO()
        answers = [
            types.SimpleNamespace(returncode=0),
            types.SimpleNamespace(returncode=canary_exit),
        ]
        with (
            unittest.mock.patch.object(subprocess, "run", side_effect=answers) as ran,
            unittest.mock.patch.object(real, "compiled_job", side_effect=AssertionError),
            contextlib.redirect_stdout(out),
        ):
            try:
                code = real.network_denied_run(required=False)
            except AssertionError:
                code = "went on to build and train a job"
        canary_argv = ran.call_args_list[1].args[0]
        check(
            f"a namespace whose canary {label}: exit 1 before any training",
            code == 1 and "the network namespace is not denied" in out.getvalue(),
        )
        check(
            f"the canary ({label}) runs through the trainer's own unshare wrapper",
            canary_argv[1:] == ["-I", "-c", real.CANARY]
            and "exec unshare -rn " in Path(canary_argv[0]).read_text(),
        )
    for argv, expected in (
        (["--network-denied", "--bogus"], 64),
        (["--require-network-denied"], 64),
    ):
        with (
            unittest.mock.patch.object(sys, "argv", ["x", *argv]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                real.main()
                got = None
            except SystemExit as exc:
                got = exc.code
        check(f"real-run argv {argv}: exit {expected} (got {got})", got == expected)


def main() -> None:
    logging.disable(logging.CRITICAL)
    judge_suite()
    preflight_path_suite()
    resume_suite()
    content_suite()
    budget_suite()
    checkpoint_child_suite()
    preflight_child_suite()
    gpu_suite()
    ci_suite()
    for line in BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} preflight, resume and GPU clauses: all checks passed ({len(BLOCKED)} BLOCKED above)"
    )


if __name__ == "__main__":
    main()
