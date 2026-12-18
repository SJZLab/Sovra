"""FTF-TESTXMOD-F1: tests/tasks/collectors_guard.py reports failures recorded into another task
module's collector, and only those.

Each case runs a driver in a fresh subprocess, in a temporary directory holding a verbatim copy of
the real collectors_guard.py and small tests/tasks-style modules (so a fault in the guard shows
here). The driver prints the guard's findings as JSON.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests" / "tasks" / "collectors_guard.py"

MODULES = {
    "test_foreign.py": """
        FAILURES: list[str] = []

        def check(tag, label, ok):
            if not ok:
                FAILURES.append(f"FAIL [{tag}] {label}")

        def run(ok):
            check("F-1", "the foreign helper's check", ok)
    """,
    "test_foreign_private.py": """
        _failures: list[str] = []

        def record(ok):
            if not ok:
                _failures.append("P-1: private-style failure")
    """,
    "test_foreign_results.py": """
        RESULTS: list[bool] = []

        def record(ok):
            RESULTS.append(bool(ok))
    """,
    "test_base.py": """
        FAILURES: list[str] = []
    """,
    "test_caller.py": """
        import test_base as base

        FAILURES = base.FAILURES  # an aliased collector is the caller's own
    """,
}

DRIVER = """
import importlib.util, json, sys
sys.path.insert(0, ".")
import collectors_guard
import test_caller, test_foreign, test_foreign_private, test_foreign_results

out = {}
test_foreign.run(False)                      # recorded BEFORE start: not this run's
test_foreign_private.record(False)           # P-1, before start: makes the old length non-zero
guard = collectors_guard.start(test_caller.__file__)
test_foreign.run(True)                       # a passing check records nothing
test_foreign.run(False)                      # recorded during the run: foreign
test_foreign_results.record(True)
test_foreign_results.record(False)
test_caller.FAILURES.append("FAIL own entry")  # the caller's own (aliased) list: not foreign


def load(name):
    spec = importlib.util.spec_from_file_location(name, "test_foreign.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


untracked = load("untracked_copy")           # not in sys.modules and not tracked: invisible
untracked.run(False)
tracked = collectors_guard.track(load("tracked_copy"))
tracked.run(False)                           # loaded after start: counts from its start
test_foreign_private._failures = ["P-2: rebound collector"]  # rebound: read from its start
out["foreign"] = guard.foreign_failures()
out["own_guard"] = collectors_guard.start(test_foreign.__file__).foreign_failures()
print(json.dumps(out))
"""


def _run(tmp_path: Path) -> dict[str, list[str]]:
    shutil.copyfile(GUARD, tmp_path / "collectors_guard.py")
    for name, body in MODULES.items():
        (tmp_path / name).write_text(textwrap.dedent(body), encoding="utf-8")
    (tmp_path / "driver.py").write_text(DRIVER, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "driver.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_guard_reports_exactly_the_foreign_failures_of_this_run(tmp_path: Path) -> None:
    found = _run(tmp_path)
    assert sorted(found["foreign"]) == sorted(
        [
            "test_foreign.py FAILURES: FAIL [F-1] the foreign helper's check",
            "test_foreign.py FAILURES: FAIL [F-1] the foreign helper's check",
            "test_foreign_private.py _failures: P-2: rebound collector",
            "test_foreign_results.py RESULTS: check #2 failed",
        ]
    )


def test_guard_ignores_earlier_own_and_untracked_entries(tmp_path: Path) -> None:
    joined = "\n".join(_run(tmp_path)["foreign"])
    assert "own entry" not in joined
    assert "check #1" not in joined
    assert "P-1" not in joined  # recorded before start


def test_tracked_module_counts_and_untracked_does_not(tmp_path: Path) -> None:
    found = _run(tmp_path)["foreign"]
    # One entry comes from the module `test_foreign` (during the run), one from the tracked copy;
    # the untracked copy's entry is not seen, and the pre-start entry is not counted.
    assert found.count("test_foreign.py FAILURES: FAIL [F-1] the foreign helper's check") == 2


def test_the_callers_own_file_is_never_foreign(tmp_path: Path) -> None:
    # A guard started for test_foreign.py itself does not report test_foreign.py's entries.
    own = _run(tmp_path)["own_guard"]
    assert not any(line.startswith("test_foreign.py ") for line in own)


CONFTEST = ROOT / "tests" / "tasks" / "conftest.py"

PYTEST_MODULES = {
    "test_foreign.py": MODULES["test_foreign.py"],
    "test_driver.py": """
        import test_foreign

        FAILURES: list[str] = []


        def test_drives_a_failing_foreign_check():
            test_foreign.run(False)


        def test_drives_a_passing_foreign_check():
            test_foreign.run(True)
    """,
}


def test_conftest_fails_a_pytest_test_on_a_foreign_failure(tmp_path: Path) -> None:
    # The pytest side (FTF-TESTPYTEST-F1's conftest, extended here): a test whose check is
    # recorded into ANOTHER task module's collector fails, quoting that entry.
    shutil.copyfile(CONFTEST, tmp_path / "conftest.py")
    shutil.copyfile(GUARD, tmp_path / "collectors_guard.py")
    for name, body in PYTEST_MODULES.items():
        (tmp_path / name).write_text(textwrap.dedent(body), encoding="utf-8")
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rA", "test_driver.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = run.stdout
    assert run.returncode == 1, out
    assert "FAILED test_driver.py::test_drives_a_failing_foreign_check" in out
    assert "PASSED test_driver.py::test_drives_a_passing_foreign_check" in out
    assert "test_foreign.py FAILURES: FAIL [F-1] the foreign helper's check" in out
