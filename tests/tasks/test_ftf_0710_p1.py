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
- W (wiring, Law 7): `run_training_job` on FTF-0705's scripted A100 (a SIMULATED GPU, 80 GiB):
  the receipt carries the child's figure; an overrun or a missing figure is refused before the
  trainer is launched; a CPU proof run (the REAL preflight child on the fixture's tiny real model)
  carries its real CPU figure.
- M: each pin RED on its mutant of the changed production lines.

The real child on a real model: tests/integration/test_ftf_r003_p3_real_run.py ("FTF-0710-P1"):
the pinned Axolotl's own trainer on CPU, whose peak resident set reaches the receipt. The real-GPU
clause (the allocator's peak on a qualified card, an overrun refused) is owed: the gpu-owed row
is in the PR body.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import json
import os
import resource
import sys
import tempfile
import types
import unittest.mock
from collections.abc import Callable
from pathlib import Path
from typing import Any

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

# Imported by name so the mutation gate runs this file against mutants of every module it proves.
from workers.training import training_run  # noqa: E402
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


# -- W: through run_training_job ------------------------------------------------------------------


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


def wiring_suite(identity: bool = True) -> None:
    head = 80 * GIB * RULE_TABLE["memory"]["usable_percent"] // 100

    record = Path(tempfile.mkdtemp(prefix="ftf0710-w-"))
    done = t9.gpu_run(fix.build(method="lora", dtype="bf16"), record)
    check(
        f"W1 a job on the simulated A100 launches and its receipt carries the child's figure "
        f"({done.receipt.preflight_memory})",
        (record / "launched").exists()
        and _figure(done.receipt.preflight_memory) == ("cuda", (2 * GIB,)),
    )
    exact = Path(tempfile.mkdtemp(prefix="ftf0710-we-"))
    at = t9.gpu_run(
        fix.build(method="lora", dtype="bf16"),
        exact,
        preflight=edited({"device": "cuda", "peak_bytes": [head]}),
    )
    check(
        "W2 a peak exactly at FTF-0705's 80 GiB times the usable share launches",
        (exact / "launched").exists() and _figure(at.receipt.preflight_memory) == ("cuda", (head,)),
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
        )
        check(
            f"{tag}: refused before launch (the trainer never ran, nothing quarantined)",
            not (refused / "launched").exists()
            and (case.root / case.config.config_sha256 / "run" / "preflight.log").exists()
            and not (case.root / case.config.config_sha256 / "quarantine").exists(),
        )
    # The CPU proof profile runs the REAL preflight child on the fixture's tiny real model.
    cpu = t2.run(fix.build())
    figure = cpu.receipt.preflight_memory
    check(
        f"W6 a CPU proof run carries the real child's CPU peak resident set ({figure})",
        figure.device == "cpu"
        and len(figure.peak_bytes) == 1
        and type(figure.peak_bytes[0]) is int
        and figure.peak_bytes[0] > 0,
    )
    if identity:
        check(
            "W7 run_training_job runs the supervisor that judges memory",
            training_run.supervise_axolotl_run is sv.supervise_axolotl_run,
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
    # is put in run_training_job's place in memory (no file is changed).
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
        saved = training_run.supervise_axolotl_run
        training_run.supervise_axolotl_run = mutant.supervise_axolotl_run
        try:
            red = _red(lambda: wiring_suite(identity=False))
        finally:
            training_run.supervise_axolotl_run = saved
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
