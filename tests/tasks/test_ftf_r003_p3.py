#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P3 -- the in-trainer preflight, full-state resume and the GPU clauses (fast task test;
needs the extra).

The mutation gate re-runs this file per mutant. It drives the real stage (FTF-0705/0706/0707), the
P1 compiler, the real installed Axolotl's config validation and the P2 supervisor; the children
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
with the commands in tests/integration/test_ftf_r003_p3_real_run.py). Without a qualified GPU a
QLoRA/bf16 job is the typed blocked `gpu_unavailable`, never a run.

Run: uv sync --all-packages --frozen --extra axolotl && uv run --no-sync python3 \
tests/tasks/test_ftf_r003_p3.py
"""

from __future__ import annotations

import copy
import functools
import importlib.util
import json
import logging
import math
import shutil
import sys
import tempfile
import time
import unittest.mock
from collections.abc import Callable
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

import ftf_r003_preflight_stub as stub  # noqa: E402  # t2 put tests/tasks on sys.path

fix, cc, sv, tr = t2.fix, t2.cc, t2.sv, t2.tr
from workers.training.nvidia_environment_validation import (  # noqa: E402
    EnvironmentRequirements,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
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


def trainer(source: Path, out: Path, record: Path, *, preflight: str | None = None) -> str:
    """Stand-in interpreter: the preflight child is the stub (or `preflight`); the trainer
    (`-m axolotl.cli.train`) records its argv and copies `source` into `out`; the load-check child
    prints a passing verdict."""
    head = (
        t2.PREFLIGHT_STANDIN
        if preflight is None
        else f'case "$2" in *preflight_step.py) {preflight};; esac\n'
    )
    body = (
        head
        + f'if [ "$2" = "-m" ]; then echo "$@" >> {record}/launches; mkdir -p {out}; '
        + f"cp -r {source}/. {out}/; exit 0; fi\n"
        + f"cat {load_report()}\nexit 0\n"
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
            lambda r: r["batch"].__setitem__("labels", "x"),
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


def resume_suite() -> None:
    case, compiled, job = t2.compiled_job()
    record = scratch("rec")
    out = job / "output"
    first = t2.synthetic_output(scratch("syn") / "output", steps=(4,))
    t2.supervise(compiled, job, trainer(first, out, record))
    full = t2.synthetic_output(scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    resumer = trainer(full, out, record)

    receipt = sv.resume_axolotl_run(
        compiled,
        job_directory=job,
        step=4,
        device="cpu",
        wall_clock_seconds=120,
        interpreter=resumer,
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


# -- GPU clauses on a simulated GPU --------------------------------------------------------------


def gpu_requirements(root: Path, *, bf16: bool) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=24,
        require_bf16=bf16,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=t2.t5.Store(),
    )


def gpu_suite() -> None:
    source = t2.synthetic_output(scratch("syn") / "output")
    for method, dtype in (("qlora", "bf16"), ("lora", "bf16"), ("qlora", "fp16")):
        label = f"{method}/{dtype}"
        case = fix.build(method=method, dtype=dtype)
        job = case.root / case.config.config_sha256
        record = scratch("rec")
        env_file = record / "env"
        interp = t2.interpreter(
            f'if [ "$2" = "-m" ]; then env > {env_file}; cp -r {source} {job}/output; exit 0; fi\n'
            f"cat {load_report()}\nexit 0\n"
        )
        done = t2.run(
            case,
            "gpu",
            environment=gpu_requirements(case.root, bf16=dtype == "bf16"),
            host=t2.scripted_gpu_host(case.root),
            interpreter=interp,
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
        env = dict(line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)
        check(
            f"{label}: on a simulated SUPPORTED GPU it runs on cuda with GPU 0 after a preflight",
            done.profile == "gpu"
            and done.environment_status == "SUPPORTED"
            and done.receipt.device == "cuda"
            and done.receipt.preflight_loss == 4.25
            and env.get("CUDA_VISIBLE_DEVICES") == "0",
        )
        # Without a qualified GPU: blocked, never a run.
        for host_label, host, bf16 in (
            ("this host", None, dtype == "bf16"),
            (
                "a GPU below the memory requirement",
                t2.scripted_gpu_host(case.root, total_gib=16),
                False,
            ),
        ):
            again = fix.build(method=method, dtype=dtype)
            launched = scratch("l")
            exc = expect(
                f"{label} on {host_label}",
                lambda again=again, host=host, launched=launched, bf16=bf16: t2.run(
                    again,
                    "gpu",
                    environment=gpu_requirements(again.root, bf16=bf16),
                    host=host,
                    interpreter=t2.interpreter(f"touch {launched}/x\nexit 0\n"),
                ),
                "gpu_unavailable",
            )
            check(f"{label} on {host_label}: blocked", getattr(exc, "state", None) == "blocked")
            check(f"{label} on {host_label}: nothing launched", not (launched / "x").exists())
        cpu = fix.build(method=method, dtype=dtype)
        expect(
            f"{label} never runs on the CPU proof profile",
            lambda cpu=cpu: t2.run(cpu, "cpu_proof", interpreter=t2.interpreter("exit 1\n")),
            "cpu_proof_not_eligible",
        )
    # bf16 required but the simulated GPU lacks it (capability 7.0): blocked.
    case = fix.build(method="qlora", dtype="bf16")
    host = t2.scripted_gpu_host(case.root)
    report = t2.t5.torch_report(
        devices=[
            {
                "index": 0,
                "name": "Tesla V100-SXM2-32GB",
                "capability": [7, 0],
                "total_bytes": 32 * t2.t5.GIB,
                "free_bytes": 32 * t2.t5.GIB,
            }
        ]
    )
    host.commands[sys.executable] = t2.t5.nv.CommandResult(0, report, "")
    probed = validate_nvidia_environment(gpu_requirements(case.root, bf16=True), host)
    check(
        "a GPU without bf16 is not SUPPORTED for a bf16 job",
        not isinstance(probed, SupportedNvidiaProfile),
    )
    expect(
        "qlora/bf16 on a GPU without bf16",
        lambda: t2.run(
            case,
            "gpu",
            environment=gpu_requirements(case.root, bf16=True),
            host=host,
            interpreter=t2.interpreter("exit 1\n"),
        ),
        "gpu_unavailable",
    )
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


def main() -> None:
    logging.disable(logging.CRITICAL)
    judge_suite()
    preflight_path_suite()
    resume_suite()
    gpu_suite()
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
