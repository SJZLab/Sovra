#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
"""FTF-0710-P1 -- the memory half of the preflight train step.

Contract (FTF-0710 acceptance): "Run one real representative forward/backward/memory step and
inspect finite gradients before running state." FTF-R003-P3 built the forward/backward step and
its gradient checks; this slice adds the memory: the preflight child records its peak memory, the
supervisor judges it against the FTF-0705-qualified GPUs before anything is launched, and the
figure is carried into the receipt. Never "ready" on an overrun or a missing figure.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0710_p1.py` (needs the `axolotl` extra of
workers/training: real torch for the child suite and the FTF-R003 fixture).

Suites:

- C (`preflight_step.main`, real torch on CPU, the pinned Axolotl's three entry points stood in
  as FTF-R003-P3's child test does): the child reports `memory` -- the process's peak resident
  set on CPU (bounded by `ru_maxrss` before and after the call, in bytes); on a SIMULATED GPU
  (`torch.cuda` patched in the test only; production never simulates one) the allocator's peak
  per visible device, read after the backward pass.
- J (`supervisor.check_preflight_memory`, pure): the qualified headroom is the AUTO rule table's
  `memory.usable_percent` of each qualified GPU's total memory; a peak exactly at it fits, one
  byte over is `preflight_memory_exceeded` (any GPU); a missing, foreign-device or malformed
  figure is `preflight_failed`; a CPU run is recorded, not judged.
- S (`supervisor.supervise_axolotl_run` / `resume_axolotl_run` around the judge, stand-in
  children, no model): the entry the memory judge sits in keeps every refusal it had -- device,
  config, lock, inputs, compiled base and existing output before any child; a failed preflight
  child or missing quantization facts before the trainer; a failed, killed, output-less,
  unreadable, partial-checkpoint or base-changing trainer quarantined and unpublished -- and a
  completed run and a resume carry their figure and their facts in the receipt. FTF-R003-P2/P3
  and FTF-0708/0709 hold these lines; they are pinned here again, cheaply and before the first
  fixture run, because the mutation gate mutates every function this slice touched.
- W (wiring, Law 7): the live commands (`python -m workers.training training-job prepare` then
  `training-job run`, driven through tests/tasks/ftf_r003_live.py) with `--device cuda` on the
  leased GPU's stored profile -- FTF-0705's scripted A100 (a SIMULATED GPU, 80 GiB), narrowed to
  the one leased device: the supervisor's receipt carries the child's figure; an overrun or a
  missing figure is refused by `run` before the trainer is launched; a `--device cpu` run (the
  REAL preflight child on the fixture's tiny real model) carries its real CPU figure. The JSON
  receipt `training-job run` prints has no memory field (`training_job._receipt`), so the figure
  is read off the `EngineRunReceipt` the supervisor hands the command: `receipts()` wraps
  `training_job.supervise_axolotl_run` with a pass-through that records what it returns and
  replaces nothing.
- M: each pin RED on its mutant of the changed production lines (the supervisor wiring mutants
  are put in `training_job.supervise_axolotl_run`'s place, in memory).

The real child on a real model: tests/integration/test_ftf_r003_p3_real_run.py ("FTF-0710-P1"):
the pinned Axolotl's own trainer on CPU, whose peak resident set reaches the receipt. The real-GPU
clause (the allocator's peak on a qualified card, an overrun refused) is owed: the gpu-owed row
is in the PR body.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import importlib.util
import io
import json
import os
import re
import resource
import shutil
import sys
import tempfile
import types
import unittest.mock
from collections.abc import Callable
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Helpers only; their suites do not run.
t9: Any = _load("ftf_0709_p1_task", "tests/tasks/test_ftf_0709_p1.py")
t2 = t9.t2
fix = t2.fix
live = t9.live

# Imported by name so the mutation gate runs this file against mutants of every module it proves.
from workers.training import training_job  # noqa: E402
from workers.training.adapters.axolotl_adapter import preflight_step  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.auto_config_rule_table import RULE_TABLE  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0710-P1"
GIB = 1024**3


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(
    label: str,
    action: Callable[[], object],
    code: str,
    reason: str | None = None,
    state: str | None = None,
    stage: str | None = None,
) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got} {exc})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", None)
            check(f"{label}: reason {reason} (got {said})", said == reason)
        if state is not None:
            check(
                f"{label}: state {state} (got {getattr(exc, 'state', None)})",
                getattr(exc, "state", None) == state,
            )
        if stage is not None:
            # Which live command refused (`ftf_r003_live.Refused.stage`).
            told = getattr(exc, "stage", None)
            check(f"{label}: refused by `training-job {stage}` (got {told})", told == stage)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


# -- C: the child ---------------------------------------------------------------------------------


def child_suite(module: Any = preflight_step) -> None:
    import torch

    seen: dict[str, Any] = {}

    class Model(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.base = torch.nn.Parameter(torch.ones(2), requires_grad=False)
            self.q = torch.nn.Module()
            for factor, start in (("lora_A", torch.ones(2)), ("lora_B", torch.zeros(2))):
                holder = torch.nn.Module()
                holder.weight = torch.nn.Parameter(start)
                setattr(self.q, factor, torch.nn.ModuleDict({"default": holder}))
            # FTF-0709-P1's facts, which this slice's `memory` is reported beside: one adapted
            # module over a base layer with a CPU weight and a compute dtype, one over a base
            # layer with neither.
            layer = types.SimpleNamespace(weight=self.base, compute_dtype=torch.bfloat16)
            bare: Any = torch.nn.Module()
            bare.lora_A = None
            bare.get_base_layer = object
            self.bare = bare
            adapted: Any = self.q
            adapted.get_base_layer = lambda: layer

        def forward(self, **inputs: Any) -> Any:
            a, b = (p for n, p in self.named_parameters() if ".lora_" in n)
            return types.SimpleNamespace(loss=(b * a).sum() + 1.5)

    rows = [{"input_ids": [5, 6, 7], "labels": [-100, 6, 7]}]
    batch = {
        "input_ids": torch.tensor([[5, 6, 7]]),
        "labels": torch.tensor([[-100, 6, 7]]),
        "attention_mask": torch.tensor([[1, 1, 1]]),
    }

    def modules(model: Model) -> dict[str, types.ModuleType]:
        found = {}
        for name, attrs in (
            ("axolotl.cli.config", {"load_cfg": lambda path, **over: {"cfg": path}}),
            (
                "axolotl.common.datasets",
                {"load_datasets": lambda *, cfg: types.SimpleNamespace(train_dataset=rows)},
            ),
            (
                "axolotl.train",
                {
                    "setup_model_and_trainer": lambda cfg, meta: (
                        types.SimpleNamespace(get_train_dataloader=lambda: iter([batch])),
                        model,
                        None,
                        None,
                        None,
                    )
                },
            ),
        ):
            mod = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(mod, key, value)
            found[name] = mod
        return found

    def run(model: Model, *patches: Any) -> dict[str, Any]:
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch.dict(sys.modules, modules(model)))
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(out))
            code = module.main(["/job/axolotl/config.yml", "/job/preflight"])
        seen["code"] = code
        return dict(json.loads(out.getvalue()))

    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    report = run(Model(), unittest.mock.patch.object(torch.cuda, "is_available", lambda: False))
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    memory = report.get("memory")
    peaks = memory.get("peak_bytes") if isinstance(memory, dict) else None
    check(
        f"C1 without a GPU the child reports its peak resident set in bytes ({memory}, "
        f"ru_maxrss {before}..{after} bytes)",
        seen["code"] == 0
        and isinstance(memory, dict)
        and set(memory) == {"device", "peak_bytes"}
        and memory["device"] == "cpu"
        and isinstance(peaks, list)
        and len(peaks) == 1
        and type(peaks[0]) is int
        and before <= peaks[0] <= after,
    )

    check(
        f"C1b the report still carries every adapted module's base-layer facts beside the memory "
        f"({report.get('quantization')})",
        report.get("quantization")
        == {
            "q": {
                "base_class": "types.SimpleNamespace",
                "quant_type": None,
                "compute_dtype": "torch.bfloat16",
                "weight_device": "cpu",
            },
            "bare": {
                "base_class": "builtins.object",
                "quant_type": None,
                "compute_dtype": None,
                "weight_device": None,
            },
        },
    )

    model = Model()

    def allocated(index: int) -> int:
        # Read after the backward pass: the adapter's gradient exists by then.
        grad = dict(model.named_parameters())["q.lora_B.default.weight"].grad
        seen.setdefault("grad_at_read", []).append(grad is not None)
        return [3 * GIB + 7, 5 * GIB + 11][index]

    report = run(
        model,
        unittest.mock.patch.object(torch.cuda, "is_available", lambda: True),
        unittest.mock.patch.object(torch.cuda, "device_count", lambda: 2),
        unittest.mock.patch.object(torch.cuda, "max_memory_allocated", allocated),
    )
    check(
        f"C2 on a (simulated) GPU the child reports the allocator's peak for every visible device, "
        f"in order ({report.get('memory')})",
        report.get("memory") == {"device": "cuda", "peak_bytes": [3 * GIB + 7, 5 * GIB + 11]},
    )
    check(
        "C3 ...read after the backward pass (the gradients' memory is in the peak)",
        seen.get("grad_at_read") == [True, True],
    )


# -- J: the judge ---------------------------------------------------------------------------------

A100 = sv.QualifiedGpu(index=0, name="NVIDIA A100-SXM4-80GB", memory_total_bytes=80 * GIB)
L4 = sv.QualifiedGpu(index=3, name="NVIDIA L4", memory_total_bytes=23034 * 1024**2)


def judge_suite(module: Any = sv) -> None:
    usable = RULE_TABLE["memory"]["usable_percent"]
    head = A100.memory_total_bytes * usable // 100
    head_l4 = L4.memory_total_bytes * usable // 100
    check(
        f"J1 the qualified headroom is the rule table's usable share ({usable}%) of the GPU's total",
        usable == 90
        and module.qualified_headroom_bytes(A100) == head
        and module.qualified_headroom_bytes(L4) == head_l4,
    )

    def report(device: object, peaks: object) -> dict[str, Any]:
        return {"memory": {"device": device, "peak_bytes": peaks}}

    try:
        got = module.check_preflight_memory(report("cuda", [head]), (A100,))
    except Exception as exc:  # noqa: BLE001
        got = exc
    check(
        f"J2 a peak exactly at the headroom fits, and the figure is returned ({got})",
        got == module.PreflightMemory(device="cuda", peak_bytes=(head,)),
    )
    expect(
        "J3 one byte over the headroom",
        lambda: module.check_preflight_memory(report("cuda", [head + 1]), (A100,)),
        "preflight_memory_exceeded",
        "peak_memory_exceeds_qualified_headroom",
        "failed",
    )
    try:
        two = module.check_preflight_memory(report("cuda", [head, head_l4]), (A100, L4))
    except Exception as exc:  # noqa: BLE001
        two = exc
    check(
        "J4 two GPUs, each at its own headroom: fits, in their order",
        two == module.PreflightMemory(device="cuda", peak_bytes=(head, head_l4)),
    )
    expect(
        "J5 the second GPU over its own (smaller) headroom",
        lambda: module.check_preflight_memory(report("cuda", [1, head_l4 + 1]), (A100, L4)),
        "preflight_memory_exceeded",
        "peak_memory_exceeds_qualified_headroom",
    )
    expect(
        "J5b the first GPU's figure is judged against the first GPU",
        lambda: module.check_preflight_memory(report("cuda", [head_l4 + 1, 1]), (L4, A100)),
        "preflight_memory_exceeded",
    )
    for label, document in (
        ("no memory figure", {}),
        ("a null figure", {"memory": None}),
        ("a list instead of an object", {"memory": [head]}),
        ("no device", {"memory": {"peak_bytes": [1]}}),
        ("no peaks", {"memory": {"device": "cuda"}}),
        ("an extra key", {"memory": {"device": "cuda", "peak_bytes": [1], "free": 1}}),
    ):
        expect(
            f"J6 {label}",
            functools.partial(module.check_preflight_memory, document, (A100,)),
            "preflight_failed",
            "preflight_memory_missing",
            "failed",
        )
    devices: tuple[tuple[str, dict[str, Any], tuple[Any, ...]], ...] = (
        ("a CPU figure on a GPU run", report("cpu", [1]), (A100,)),
        ("a GPU figure on a CPU run", report("cuda", [1]), ()),
        ("another device", report("mps", [1]), (A100,)),
        ("a device that is not a string", report(["cuda"], [1]), (A100,)),
    )
    for label, document, gpus in devices:
        expect(
            f"J7 {label}",
            functools.partial(module.check_preflight_memory, document, gpus),
            "preflight_failed",
            "preflight_memory_device_mismatch",
        )
    shapes: tuple[tuple[str, object, tuple[Any, ...]], ...] = (
        ("one figure for two GPUs", [1], (A100, L4)),
        ("two figures for one GPU", [1, 1], (A100,)),
        ("no figure", [], (A100,)),
        ("two figures on CPU", [1, 1], ()),
        ("zero bytes", [0], (A100,)),
        ("a negative figure", [-5], (A100,)),
        ("a boolean", [True], (A100,)),
        ("a float", [1.5], (A100,)),
        ("a string", ["1"], (A100,)),
        ("not a list", 5, (A100,)),
        ("a tuple-like string", "1", (A100,)),
    )
    for label, peaks, gpus in shapes:
        expect(
            f"J8 {label}",
            functools.partial(
                module.check_preflight_memory, report("cuda" if gpus else "cpu", peaks), gpus
            ),
            "preflight_failed",
            "preflight_memory_malformed",
        )
    try:
        cpu = module.check_preflight_memory(report("cpu", [10**15]), ())
    except Exception as exc:  # noqa: BLE001
        cpu = exc
    check(
        "J9 a CPU run is recorded, not judged (there is no qualified GPU memory)",
        cpu == module.PreflightMemory(device="cpu", peak_bytes=(10**15,)),
    )
    check(
        "J10 preflight_memory_exceeded is a closed supervisor code",
        "preflight_memory_exceeded" in module.AXOLOTL_RUN_ERROR_CODES,
    )


# -- S: the supervisor entry the judge sits in ----------------------------------------------------


def _script(body: str) -> str:
    """An executable stand-in interpreter with exactly `body`."""
    path = Path(tempfile.mkdtemp(prefix="ftf0710-interp-")) / "python"
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o700)
    return str(path)


def _children(preflight: str | None = None, checkpoints: str | None = None) -> str:
    """The preflight and checkpoint-content children: the correct stubs, or the given commands."""
    return (
        f'case "$2" in *preflight_step.py) '
        f'{preflight or f"exec {sys.executable} {t2.PREFLIGHT_STUB} $3"};;\n'
        f"  *checkpoint_check.py) "
        f'{checkpoints or f"shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} $@"};; esac\n'
    )


def supervisor_suite() -> None:
    case, compiled, job = t2.compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftf0710-s-"))
    launched = _script(_children() + f"touch {record}/launched\nexit 1\n")

    def run(c: Any = compiled, interp: str = launched, device: str = "cpu", **over: Any) -> Any:
        return sv.supervise_axolotl_run(
            c, job_directory=job, device=device, wall_clock_seconds=60, interpreter=interp, **over
        )

    # Refused before any child (the stand-in would leave `launched`).
    for device in ("tpu", "CPU", " cpu"):
        expect(
            f"S1 device {device!r}",
            functools.partial(run, device=device),
            "device_invalid",
            "device_must_be_cpu_or_cuda",
        )
    for label, device, gpus in (
        ("cuda without a qualified GPU", "cuda", ()),
        ("cpu with a qualified GPU", "cpu", (A100,)),
        ("cuda on the same GPU twice", "cuda", (A100, A100)),
    ):
        expect(
            f"S2 {label}",
            functools.partial(run, device=device, gpus=gpus),
            "device_invalid",
            "cuda_runs_on_its_qualified_gpus_and_cpu_on_none",
        )
    replace = dataclasses.replace
    original = compiled.config_path.read_bytes()
    outside = case.root / "config.yml"
    outside.write_bytes(original)
    for label, config_path in (
        ("a URL", Path("https://example.com/axolotl.yml")),
        ("a copy outside <job>/axolotl", outside),
    ):
        expect(
            f"S3 the config given as {label}",
            functools.partial(run, replace(compiled, config_path=config_path)),
            "config_url_refused",
            "config_is_not_the_compiled_local_file",
        )
    expect(
        "S4 the recorded config hash differing only in case",
        functools.partial(run, replace(compiled, config_sha256=compiled.config_sha256.upper())),
        "config_file_tampered",
        "config_file_differs_from_compiled_hash",
    )
    try:
        document = json.loads(original)
        document["learning_rate"] = 0.0009
        compiled.config_path.write_bytes(json.dumps(document).encode())
        expect(
            "S4b the config changed on disk",
            run,
            "config_file_tampered",
            "config_file_differs_from_compiled_hash",
        )
        compiled.config_path.write_bytes(b"not json")
        expect(
            "S5 a config that is not JSON under a matching hash",
            functools.partial(
                run, replace(compiled, config_sha256=hashlib.sha256(b"not json").hexdigest())
            ),
            "config_file_tampered",
            "config_file_not_json",
        )
        document = json.loads(original)
        document["hub_model_id"] = "me/model"
        raw = json.dumps(document).encode()
        compiled.config_path.write_bytes(raw)
        expect(
            "S6 a config rewritten with a hub push under a matching hash",
            functools.partial(
                run, replace(compiled, config_sha256=hashlib.sha256(raw).hexdigest())
            ),
            "hub_push_refused",
        )
    finally:
        compiled.config_path.write_bytes(original)
    lock_text = (ROOT / "uv.lock").read_text()
    found = re.search(r'/axolotl-[^"/]*\.whl", hash = "sha256:([0-9a-f]{64})"', lock_text)
    assert found is not None
    wheel = found.group(1)
    bad_lock = record / "uv.lock"
    bad_lock.write_text(lock_text.replace(wheel, "0" * 64))
    expect(
        "S7 an installed axolotl that differs from the lock",
        functools.partial(run, lock_path=bad_lock),
        "component_lock_mismatch",
        "installed_axolotl_differs_from_lock",
        "blocked",
    )
    rows = compiled.datasets[0].path
    kept = rows.read_bytes()
    try:
        rows.write_bytes(kept + b"\n")
        expect(
            "S8 a dataset file changed after the compile",
            run,
            "dataset_file_tampered",
            "dataset_file_differs_from_compiled_hash",
        )
    finally:
        rows.write_bytes(kept)
    expect(
        "S9 a base that is not the compiled base",
        functools.partial(run, compiled_base_sha256="0" * 64),
        "base_modified",
        "base_differs_from_the_compiled_base",
    )
    out.mkdir()
    expect(
        "S10 a fresh run into an existing output",
        run,
        "output_directory_exists",
        "fresh_run_into_existing_output",
    )
    out.rmdir()
    check(
        "S11 none of those refusals started a child",
        not (record / "launched").exists() and not (job / "run" / "preflight.log").exists(),
    )

    # Refused by the preflight, before the trainer.
    stub = f"{sys.executable} {t2.PREFLIGHT_STUB} $3"
    expect(
        "S12 a preflight child that printed a correct report and exited 7",
        functools.partial(
            run, interp=_script(_children(f"{stub}; exit 7") + f"touch {record}/launched\n")
        ),
        "preflight_failed",
        "preflight_child_failed",
    )
    no_facts = record / "no-facts.json"
    no_facts.write_text(json.dumps({"quantization": {}}))
    expect(
        "S13 a preflight report without the adapted modules' quantization facts",
        functools.partial(
            run,
            interp=_script(_children(f"exec {stub} {no_facts}") + f"touch {record}/launched\n"),
        ),
        "preflight_failed",
        "quantization_facts_missing",
    )
    check(
        "S14 a refused preflight launched no trainer, quarantined and published nothing",
        not (record / "launched").exists()
        and not (job / "quarantine").exists()
        and not (job / "publication.json").exists(),
    )

    # The trainer's outcome: nothing a failed run wrote is left in place or published.
    def trainer(body: str, **children: str) -> str:
        return _script(_children(**children) + body)

    verdict = record / "load.json"
    verdict.write_text(
        json.dumps({"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": 0.5})
        + "\n"
    )

    def copying(source: Path, extra: str = "", **children: str) -> str:
        """The trainer copies `source` into the output (then `extra`); load-back passes."""
        return trainer(
            f'if [ "$2" = "-m" ]; then echo run >> {record}/launches; mkdir -p {out}; '
            f"cp -r {source}/. {out}/; {extra or ':'}; exit 0; fi\ncat {verdict}\nexit 0\n",
            **children,
        )

    four = t2.synthetic_output(record / "four" / "output", steps=(4,))
    base = Path(compiled.config["base_model"])
    weights = sorted(p for p in base.iterdir() if p.is_file())[0]
    mode, content = weights.stat().st_mode, weights.read_bytes()
    for label, interp, code, reason in (
        (
            "S15 a trainer that exits 3",
            trainer(f"mkdir -p {out}\nexit 3\n"),
            "child_failed",
            "trainer_exited_non_zero",
        ),
        (
            "S16 a trainer killed by a signal",
            trainer("kill -9 $$\n"),
            "child_killed",
            "trainer_was_killed_by_a_signal",
        ),
        (
            "S17 a trainer that exits 0 without output",
            trainer("exit 0\n"),
            "artifact_missing",
            "trainer_wrote_no_output",
        ),
        (
            "S18 run inputs unreadable after the trainer",
            copying(four, f"rm {rows}"),
            "artifact_missing",
            "run_output_unreadable",
        ),
        (
            "S19 a checkpoint whose content check fails",
            copying(four, checkpoints="exit 5"),
            "partial_checkpoint",
            None,
        ),
        (
            "S20 a trainer that changed a base file",
            copying(four, f"chmod u+w {weights}; echo x >> {weights}"),
            "base_modified",
            "base_files_changed_during_the_run",
        ),
    ):
        try:
            expect(label, functools.partial(run, interp=interp), code, reason, "failed")
        finally:
            rows.write_bytes(kept)
            weights.chmod(mode | 0o200)
            weights.write_bytes(content)
            weights.chmod(mode)
        check(
            f"{label}: the output is not left in place and nothing is published",
            not out.exists() and not (job / "publication.json").exists(),
        )

    # A completed run, then a resume: the receipt's own facts.
    done = run(interp=copying(four))
    lock = sv.lock_entry_sha256(sv.build_axolotl_lock_entry(sv.verify_installed_axolotl_lock(None)))
    check(
        f"S21 a completed CPU run: status, device, lock, generation 1, no resume, the child's "
        f"figure ({done.status}, {done.device}, generation {done.publication_generation}, "
        f"resumed {done.resumed_from_step}, {done.preflight_memory})",
        done.status == "completed"
        and done.device == "cpu"
        and done.gpu_indices == ()
        and done.component_lock_sha256 == lock
        and done.publication_generation == 1
        and done.resumed_from_step is None
        and done.global_step == 4
        and _figure(done.preflight_memory) == ("cpu", (2 * GIB,)),
    )
    full = t2.synthetic_output(record / "full" / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")

    def resume(interp: str, step: int) -> Any:
        return sv.resume_axolotl_run(
            compiled,
            job_directory=job,
            step=step,
            device="cpu",
            wall_clock_seconds=60,
            interpreter=interp,
        )

    again = resume(copying(full), 4)
    check(
        f"S22 the resume: from step 4 to 8, generation 2, its own figure (resumed "
        f"{again.resumed_from_step}, step {again.global_step}, generation "
        f"{again.publication_generation})",
        again.status == "completed"
        and again.resumed_from_step == 4
        and again.global_step == 8
        and again.publication_generation == 2
        and again.device == "cpu"
        and _figure(again.preflight_memory) == ("cpu", (2 * GIB,)),
    )
    launches = (record / "launches").read_text()
    expect(
        "S23 a resume whose checkpoint fails the content check",
        functools.partial(resume, copying(full, checkpoints="exit 5"), 8),
        "resume_incompatible",
    )
    check(
        "S23b ...launched no trainer and left the published run in place",
        (record / "launches").read_text() == launches
        and (out / "checkpoint-8").is_dir()
        and json.loads((job / "publication.json").read_text())["generation"] == 2,
    )


# -- W: through `training-job prepare` and `training-job run` ------------------------------------


def edited(memory: object) -> str:
    edit = Path(tempfile.mkdtemp(prefix="ftf0710-edit-")) / "edit.json"
    edit.write_text(json.dumps({"memory": memory}))
    return (
        f'case "$2" in *preflight_step.py)\n'
        f'  exec {sys.executable} {t2.PREFLIGHT_STUB} "$3" {edit};;\n'
        f"  *checkpoint_check.py) shift 2;\n"
        f'  exec {sys.executable} {t2.CHECKPOINT_STUB} "$@";; esac\n'
    )


def _figure(memory: Any) -> tuple[object, object]:
    return getattr(memory, "device", None), getattr(memory, "peak_bytes", None)


@contextlib.contextmanager
def receipts() -> Any:
    """The `EngineRunReceipt`s the supervisor hands `training-job run` while this is open.
    `training_job.supervise_axolotl_run` (whatever is in its place: the real supervisor, or a
    mutant in the fault matrix) is called exactly as the command calls it and its result is
    recorded and returned unchanged; nothing is replaced. The command's printed receipt has no
    memory field, so this is where the figure the supervisor carried can be read."""
    seen: list[Any] = []
    inner = training_job.supervise_axolotl_run

    def observed(*args: Any, **kwargs: Any) -> Any:
        receipt = inner(*args, **kwargs)
        seen.append(receipt)
        return receipt

    training_job.supervise_axolotl_run = observed
    try:
        yield seen
    finally:
        training_job.supervise_axolotl_run = inner


def _reported(job: Path) -> object:
    """The `memory` the preflight child itself reported (the last JSON line of the kept
    `run/preflight.log`)."""
    for line in reversed((job / "run" / "preflight.log").read_text().splitlines()):
        if line.startswith("{"):
            return json.loads(line).get("memory")
    return None


def wiring_suite(identity: bool = True) -> None:
    head = 80 * GIB * RULE_TABLE["memory"]["usable_percent"] // 100

    record = Path(tempfile.mkdtemp(prefix="ftf0710-w-"))
    with receipts() as seen:
        done = t9.gpu_run(fix.build(method="lora", dtype="bf16"), record)
    check(
        f"W1 a job on the simulated A100 launches and the supervisor's receipt carries the "
        f"child's figure ({[r.preflight_memory for r in seen]})",
        (record / "launched").exists()
        and done.result.get("status") == "COMPLETED"
        and done.receipt.get("device") == "cuda"
        and done.receipt.get("gpu_indices") == [0]
        and len(seen) == 1
        and seen[0].publication_sha256 == done.receipt.get("publication_sha256")
        and _figure(seen[0].preflight_memory) == ("cuda", (2 * GIB,))
        and _reported(done.job_directory) == {"device": "cuda", "peak_bytes": [2 * GIB]},
    )
    exact = Path(tempfile.mkdtemp(prefix="ftf0710-we-"))
    with receipts() as seen:
        at = t9.gpu_run(
            fix.build(method="lora", dtype="bf16"),
            exact,
            preflight=edited({"device": "cuda", "peak_bytes": [head]}),
        )
    check(
        "W2 a peak exactly at FTF-0705's 80 GiB times the usable share launches",
        (exact / "launched").exists()
        and at.result.get("status") == "COMPLETED"
        and len(seen) == 1
        and seen[0].publication_sha256 == at.receipt.get("publication_sha256")
        and _figure(seen[0].preflight_memory) == ("cuda", (head,)),
    )
    for tag, memory, code, reason in (
        (
            "W3 one byte over",
            {"device": "cuda", "peak_bytes": [head + 1]},
            "preflight_memory_exceeded",
            "peak_memory_exceeds_qualified_headroom",
        ),
        ("W4 no figure", None, "preflight_failed", "preflight_memory_missing"),
        (
            "W5 a CPU figure from a GPU run",
            {"device": "cpu", "peak_bytes": [1]},
            "preflight_failed",
            "preflight_memory_device_mismatch",
        ),
    ):
        refused = Path(tempfile.mkdtemp(prefix="ftf0710-wr-"))
        case = fix.build(method="lora", dtype="bf16")
        expect(
            tag,
            functools.partial(t9.gpu_run, case, refused, preflight=edited(memory)),
            code,
            reason,
            "failed",
            stage="run",
        )
        job = case.root / case.config.config_sha256
        check(
            f"{tag}: refused before launch (the trainer never ran, nothing quarantined or "
            "published)",
            not (refused / "launched").exists()
            and (job / "run" / "preflight.log").exists()
            and not (job / "quarantine").exists()
            and not (job / "publication.json").exists(),
        )
    # `--device cpu` runs the REAL preflight child on the fixture's tiny real model.
    with receipts() as seen:
        cpu = live.train(fix.build())
    figure = seen[0].preflight_memory if len(seen) == 1 else None
    check(
        f"W6 a CPU run carries the real child's CPU peak resident set ({figure})",
        cpu.result.get("status") == "COMPLETED"
        and cpu.receipt.get("device") == "cpu"
        and figure is not None
        and seen[0].publication_sha256 == cpu.receipt.get("publication_sha256")
        and figure.device == "cpu"
        and len(figure.peak_bytes) == 1
        and type(figure.peak_bytes[0]) is int
        and figure.peak_bytes[0] > 0,
    )
    if identity:
        check(
            "W7 `training-job run` runs the supervisor that judges memory",
            training_job.supervise_axolotl_run is sv.supervise_axolotl_run,
        )


# -- M: mutants -----------------------------------------------------------------------------------


def _mutant(path: str, name: str, old: str, new: str) -> Any:
    source = (ROOT / path).read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    spec = importlib.util.spec_from_loader(name, loader=None)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    module.__dict__["__file__"] = str(ROOT / path)
    sys.modules[name] = module  # dataclasses resolve their module by name
    exec(compile(source.replace(old, new), name, "exec"), module.__dict__)
    return module


def _red(run: Callable[[], None]) -> bool:
    saved = list(FAILURES)
    marker = os.environ.pop("MUTATION_GATE_MUTANT", None)
    try:
        run()
    except Exception:  # noqa: BLE001 -- a mutant that crashes is red
        FAILURES[:] = saved
        return True
    finally:
        if marker is not None:
            os.environ["MUTATION_GATE_MUTANT"] = marker
    red = len(FAILURES) > len(saved)
    FAILURES[:] = saved
    return red


def mutant_suite() -> None:
    sup = "workers/training/adapters/axolotl_adapter/supervisor.py"
    for tag, old, new in (
        (
            "M1 the overrun not judged",
            "        if peaks[index] > qualified_headroom_bytes(gpu):\n",
            "        if False:\n",
        ),
        (
            "M2 the headroom is the whole card",
            '    return gpu.memory_total_bytes * int(RULE_TABLE["memory"]["usable_percent"]) // 100\n',
            "    return gpu.memory_total_bytes\n",
        ),
        (
            "M3 a peak at the headroom refused",
            "        if peaks[index] > qualified_headroom_bytes(gpu):\n",
            "        if peaks[index] >= qualified_headroom_bytes(gpu):\n",
        ),
        (
            "M4 every GPU judged against the first",
            "        if peaks[index] > qualified_headroom_bytes(gpu):\n",
            "        if peaks[index] > qualified_headroom_bytes(gpus[0]):\n",
        ),
        (
            "M5 a missing figure accepted",
            '        raise _preflight_refused("preflight_memory_missing")\n',
            '        return PreflightMemory(device="cpu", peak_bytes=())\n',
        ),
        (
            "M6 the device not checked",
            '        raise _preflight_refused("preflight_memory_device_mismatch")\n',
            "        pass\n",
        ),
        (
            "M7 the count not checked",
            "        or len(peaks) != max(len(gpus), 1)\n",
            "",
        ),
        (
            "M8 zero accepted",
            "        or not all(type(peak) is int and peak > 0 for peak in peaks)\n",
            "        or not all(type(peak) is int for peak in peaks)\n",
        ),
        (
            "M9 a boolean accepted",
            "        or not all(type(peak) is int and peak > 0 for peak in peaks)\n",
            "        or not all(isinstance(peak, int) and peak > 0 for peak in peaks)\n",
        ),
        (
            "M10 overrun refused as plain preflight_failed",
            '            raise _fail("preflight_memory_exceeded", "peak_memory_exceeds_qualified_headroom")\n',
            '            raise _preflight_refused("peak_memory_exceeds_qualified_headroom")\n',
        ),
    ):
        mutant = _mutant(sup, "supervisor_mutant_0710", old, new)
        check(f"{tag}: RED", _red(functools.partial(judge_suite, mutant)))

    # The supervisor wiring: the judge not called, or the figure not carried. The mutant module
    # is put in `training-job run`'s place for the supervisor in memory (no file is changed).
    for tag, old, new in (
        (
            "M11 the memory judge not called",
            "    memory = check_preflight_memory(cast(dict[str, Any], report), gpus)\n",
            '    memory = PreflightMemory(device="cuda", peak_bytes=(1,))\n',
        ),
        (
            "M12 the receipt not carrying the figure",
            "        preflight_memory=memory,\n",
            '        preflight_memory=PreflightMemory(device="cpu", peak_bytes=(1,)),\n',
        ),
    ):
        mutant = _mutant(sup, "supervisor_mutant_0710w", old, new)
        saved = training_job.supervise_axolotl_run
        training_job.supervise_axolotl_run = mutant.supervise_axolotl_run
        try:
            red = _red(lambda: wiring_suite(identity=False))
        finally:
            training_job.supervise_axolotl_run = saved
        check(f"{tag}: RED", red)

    child = "workers/training/adapters/axolotl_adapter/preflight_step.py"
    for tag, old, new in (
        (
            "M13 the CPU figure in KiB",
            "    resident = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024\n",
            "    resident = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n",
        ),
        (
            "M14 only the first GPU measured",
            "        peaks = [int(torch.cuda.max_memory_allocated(index)) for index in range(count)]\n",
            "        peaks = [int(torch.cuda.max_memory_allocated(0))]\n",
        ),
        (
            "M15 measured before the backward pass",
            "    value = float(loss.detach())\n    memory = _peak_memory()\n",
            "    value = float(loss.detach())\n    memory = _early\n",
        ),
        (
            "M16 the figure not reported",
            '                "memory": memory,\n',
            "",
        ),
    ):
        if tag.startswith("M15"):
            source = (ROOT / child).read_text(encoding="utf-8")
            assert source.count("    loss.backward()\n") == 1 and source.count(old) == 1
            text = source.replace(old, new)
            text = text.replace(
                "    loss.backward()\n", "    _early = _peak_memory()\n    loss.backward()\n", 1
            )
            spec = importlib.util.spec_from_loader("child_mutant_0710b", loader=None)
            assert spec is not None
            mutant = importlib.util.module_from_spec(spec)
            mutant.__dict__["__file__"] = str(ROOT / child)
            sys.modules["child_mutant_0710b"] = mutant
            exec(compile(text, "child_mutant_0710b", "exec"), mutant.__dict__)
        else:
            mutant = _mutant(child, "child_mutant_0710", old, new)
        check(f"{tag}: RED", _red(functools.partial(child_suite, mutant)))


def main() -> None:
    child_suite()
    judge_suite()
    supervisor_suite()
    wiring_suite()
    # The fault matrix proves THIS file's checks can fail on the unmutated source. Against a
    # mutation-gate mutant it judges nothing new (a second fault on an already faulted source)
    # and costs most of the run, so the gate's mutant runs stop here: a mutant the three suites
    # above leave green is then a survivor, never killed by the matrix by accident. The baseline
    # run (no MUTATION_GATE_MUTANT) is unchanged.
    if not FAILURES and os.environ.get("MUTATION_GATE_MUTANT") != "1":
        mutant_suite()
    for failure in FAILURES:
        print(failure)
    if FAILURES:
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
