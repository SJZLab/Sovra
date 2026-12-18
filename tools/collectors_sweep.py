"""FTF-TESTXMOD-F1: run one tests/tasks or tests/integration file as a script and report
cross-module recording.

    python tools/collectors_sweep.py tests/tasks/test_ftf_1006_p3a_f1.py

Runs the file as `__main__` under a profiler and prints one `XMOD_REPORT {json}` line:
- `exit`: the script's exit code (or the exception it raised);
- `foreign_recorder_calls`: functions of OTHER tests/tasks or tests/integration test_*.py modules
  that reference a failure collector (FAILURES, _failures, failures, RESULTS) and were called
  during the run;
- `foreign_left`: failure entries left in those modules' collectors at exit -- modules found in
  `sys.modules`, plus the globals of every foreign recorder that ran (which covers modules loaded
  by file location, never registered in `sys.modules`).
A file with foreign recorder calls must fold those failures into its own exit code (directly, or
with tests/tasks/collectors_guard.py); a non-empty `foreign_left` with `exit` 0 is a hidden
failure.
"""

from __future__ import annotations

import ast
import json
import os
import runpy
import sys
import threading
from pathlib import Path
from types import FrameType
from typing import Any

COLLECTORS = ("FAILURES", "_failures", "failures", "RESULTS")


def recorders(path: Path) -> set[str]:
    """Names of the functions in `path` that reference a failure collector."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(isinstance(n, ast.Name) and n.id in COLLECTORS for n in ast.walk(node))
    }


def failures_in(namespace: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for name in COLLECTORS:
        value = namespace.get(name)
        if isinstance(value, list):
            bad = [x for x in value if x is False] if name == "RESULTS" else list(value)
            found += [f"{name}: {entry}"[:200] for entry in bad[:5]]
    return found


def main() -> None:
    target = Path(sys.argv[1]).resolve()
    tests_root = target.parent.parent
    # tests/tasks and tests/integration modules record the same way and load each other.
    prefixes = tuple(str(tests_root / d) + os.sep for d in ("tasks", "integration"))
    cache: dict[str, set[str]] = {}
    calls: dict[str, set[str]] = {}
    held: dict[int, tuple[str, dict[str, Any]]] = {}

    def profile(frame: FrameType, event: str, _arg: Any) -> None:
        if event != "call":
            return
        file = frame.f_code.co_filename
        if not file.startswith(prefixes) or file == str(target):
            return
        if not os.path.basename(file).startswith("test_"):
            return
        if file not in cache:
            cache[file] = recorders(Path(file))
        if frame.f_code.co_name in cache[file]:
            calls.setdefault(os.path.basename(file), set()).add(frame.f_code.co_name)
            held.setdefault(id(frame.f_globals), (os.path.basename(file), frame.f_globals))

    sys.argv = [str(target), *sys.argv[2:]]
    sys.path.insert(0, str(target.parent))
    sys.setprofile(profile)
    threading.setprofile(profile)
    exit_code: int | str = 0
    try:
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit as stop:
        exit_code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
    except BaseException as raised:  # noqa: BLE001 - reported in the JSON, not swallowed
        exit_code = f"raised {type(raised).__name__}: {raised}"[:200]
    finally:
        sys.setprofile(None)
        threading.setprofile(None)

    left: dict[str, list[str]] = {}
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None) or ""
        name = os.path.basename(file)
        if (
            file.startswith(prefixes)
            and name.startswith("test_")
            and Path(file).resolve() != target
        ):
            if entries := failures_in(vars(module)):
                left.setdefault(name, []).extend(entries)
    for name, namespace in held.values():
        if entries := failures_in(namespace):
            left.setdefault(f"{name} (via recorder globals)", []).extend(entries)
    report = {
        "file": target.name,
        "exit": exit_code,
        "foreign_recorder_calls": {k: sorted(v) for k, v in calls.items()},
        "foreign_left": left,
    }
    print("XMOD_REPORT " + json.dumps(report))
    sys.stdout.flush()
    os._exit(0)  # the target's own threads and atexit hooks are not this report's concern


if __name__ == "__main__":
    main()
