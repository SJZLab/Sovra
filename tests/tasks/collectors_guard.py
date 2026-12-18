"""FTF-TESTXMOD-F1: catch check failures recorded into ANOTHER tests/tasks module's collector.

A tests/tasks file records failed checks into its own module-level collector (FAILURES,
_failures, failures, or the boolean RESULTS) and its main() exits 1 when that collector is
non-empty. A file that calls into another task module's helpers (`t2.run_mode(...)`) has those
helpers record into THAT module's collector, which the calling main() never reads -- so the
failure is silently dropped and the script exits 0 (a false green in CI).

Usage, in a main() that calls into other task modules:

    guard = collectors_guard.start(__file__)
    ...  # the checks
    foreign = guard.foreign_failures()
    for line in foreign:
        print(f"FAIL {line}")
    if FAILURES or foreign:
        return 1

`start` snapshots the collectors of every loaded tests/tasks test module except the caller's own
file; `foreign_failures` returns the entries added since then (a module first loaded after the
snapshot counts from its start), each prefixed with the module's file name and collector.

A module loaded with `importlib.util.spec_from_file_location` + `exec_module` is not in
`sys.modules` (and may be freed before main() ends), so a loader like that hands it to
`collectors_guard.track(module)`, which keeps it for the guard.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from typing import Any

TASKS_DIR = Path(__file__).resolve().parent
#: tests/tasks and tests/integration task modules record the same way and load each other.
SCAN_DIRS = (TASKS_DIR, TASKS_DIR.parent / "integration")
FAILURE_LISTS = ("FAILURES", "_failures", "failures")
BOOLEAN_RESULTS = ("RESULTS",)
COLLECTORS = FAILURE_LISTS + BOOLEAN_RESULTS
_TRACKED: list[ModuleType] = []


def track(module: ModuleType) -> ModuleType:
    """Keep a task module the guard cannot find in `sys.modules` (loaded by file location)."""
    _TRACKED.append(module)
    return module


def task_modules() -> list[tuple[Path, ModuleType]]:
    """Every loaded module whose file is a tests/tasks or tests/integration test_*.py (any module
    name)."""
    found: list[tuple[Path, ModuleType]] = []
    seen: set[int] = set()
    for module in [*sys.modules.values(), *_TRACKED]:
        if id(module) in seen:
            continue
        seen.add(id(module))
        file = getattr(module, "__file__", None)
        if not isinstance(file, str):
            continue
        path = Path(file).resolve()
        if path.parent in SCAN_DIRS and path.name.startswith("test_") and path.suffix == ".py":
            found.append((path, module))
    return found


def own_lists(own: Path | None) -> set[int]:
    """The collector lists of the caller's own module(s): never foreign, even when another module
    shares them (`FAILURES = base.FAILURES`)."""
    return {
        id(value)
        for path, module in task_modules()
        if path == own
        for name in COLLECTORS
        if isinstance(value := getattr(module, name, None), list)
    }


def snapshot() -> dict[int, dict[str, tuple[list[Any], int]]]:
    """Every loaded task module's collectors and their lengths, keyed by module identity."""
    taken: dict[int, dict[str, tuple[list[Any], int]]] = {}
    for _path, module in task_modules():
        taken[id(module)] = {
            name: (value, len(value))
            for name in COLLECTORS
            if isinstance(value := getattr(module, name, None), list)
        }
    return taken


def grown(own: Path | None, before: dict[int, dict[str, tuple[list[Any], int]]]) -> list[str]:
    """Failures added to non-`own` task modules' collectors since `before`."""
    lines: list[str] = []
    mine = own_lists(own)  # the caller's own collectors, whichever module holds them
    for path, module in task_modules():
        old = before.get(id(module), {})
        for name in COLLECTORS:
            value = getattr(module, name, None)
            if not isinstance(value, list) or id(value) in mine:
                continue
            held, count = old.get(name, (None, 0))
            added = value[count:] if value is held else list(value)
            if name in BOOLEAN_RESULTS:
                lines += [
                    f"{path.name} {name}: check #{i} failed"
                    for i, ok in enumerate(added, 1)
                    if not ok
                ]
            else:
                lines += [f"{path.name} {name}: {entry}" for entry in added]
    return lines


class CollectorsGuard:
    def __init__(self, own_file: str | None) -> None:
        self.own = Path(own_file).resolve() if own_file else None
        self.before = snapshot()

    def foreign_failures(self) -> list[str]:
        return grown(self.own, self.before)


def start(own_file: str | None) -> CollectorsGuard:
    """Snapshot every other loaded task module's collectors; call at the start of main()."""
    return CollectorsGuard(own_file)
