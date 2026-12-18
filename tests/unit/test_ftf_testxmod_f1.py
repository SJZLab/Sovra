"""FTF-TESTXMOD-F1: tests/tasks/collectors_guard.py reports failures recorded into another task
module's collector, and only those.

Each case runs a driver in a fresh subprocess, in a temporary directory holding a verbatim copy of
the real collectors_guard.py and small tests/tasks-style modules (so a fault in the guard shows
here). The driver prints the guard's findings as JSON.
"""

from __future__ import annotations

import ast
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


def test_guard_also_reads_tests_integration_modules(tmp_path: Path) -> None:
    # tests/integration proofs load each other the same way (test_ftf_0703_estimate drives
    # test_ftf_0702_p2_auto_inputs): a guard in tests/tasks reads its sibling integration dir too.
    tasks, integration = tmp_path / "tasks", tmp_path / "integration"
    tasks.mkdir()
    integration.mkdir()
    shutil.copyfile(GUARD, tasks / "collectors_guard.py")
    (integration / "test_integ_helper.py").write_text(
        textwrap.dedent(MODULES["test_foreign.py"]), encoding="utf-8"
    )
    (integration / "test_integ_caller.py").write_text(
        "FAILURES: list[str] = []\n", encoding="utf-8"
    )
    driver = textwrap.dedent(
        """
        import json, sys
        sys.path[:0] = ["../tasks", "."]
        import collectors_guard, test_integ_caller, test_integ_helper
        guard = collectors_guard.start(test_integ_caller.__file__)
        test_integ_helper.run(False)
        print(json.dumps(guard.foreign_failures()))
        """
    )
    (integration / "driver.py").write_text(driver, encoding="utf-8")
    run = subprocess.run(
        [sys.executable, "driver.py"],
        cwd=integration,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert json.loads(run.stdout.strip().splitlines()[-1]) == [
        "test_integ_helper.py FAILURES: FAIL [F-1] the foreign helper's check"
    ]


#: The files whose foreign recordings were dropped (the PR's sweep), and how each wires the guard.
WIRED = {
    "tests/tasks/test_ftf_1006_p3a_f1.py": "guard.foreign_failures()",
    "tests/tasks/test_ftf_0804.py": "guard.foreign_failures()",
    "tests/tasks/test_ftf_1006_p2a.py": "guard.foreign_failures()",
    "tests/tasks/test_ftf_r006_p4.py": "guard.foreign_failures()",
    "tests/integration/test_ftf_0703_estimate.py": "_GUARD.foreign_failures()",
    "tests/integration/test_ftf_0703_p2_calibrations.py": "_GUARD.foreign_failures()",
}


def test_each_swept_file_wires_the_guard() -> None:
    # Removing the wiring from a file the sweep found would silently bring its false green back.
    for path, reads in WIRED.items():
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "collectors_guard.start(__file__)" in text, path
        assert reads in text, path
    assert "collectors_guard.track(mod)" in (ROOT / "tests/tasks/test_ftf_0804.py").read_text(
        encoding="utf-8"
    )


#: The integration proofs that fold the guard in at `_finish()` through a module-level `_GUARD`.
GLOBAL_GUARDED = ("test_ftf_0703_estimate", "test_ftf_0703_p2_calibrations")


def test_integration_folds_fail_closed_without_a_started_guard() -> None:
    # A `_finish()` reached with no started guard (main() not run, or `global _GUARD` deleted so
    # main() only set a local) records a failure and exits 1 -- it never skips the fold silently.
    driver = textwrap.dedent(
        """
        import json, sys
        sys.path[:0] = [".", "../tasks", "../..", "../../apps/api"]
        import importlib
        out = {}
        for name in sys.argv[1:]:
            module = importlib.import_module(name)
            module._GUARD = None
            try:
                module._finish()
                code = 0
            except SystemExit as stop:
                code = stop.code
            out[name] = [code, list(module.FAILURES)]
        print("RESULT " + json.dumps(out))
        """
    )
    run = subprocess.run(
        [sys.executable, "-c", driver, *GLOBAL_GUARDED],
        cwd=ROOT / "tests" / "integration",
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    line = [x for x in run.stdout.splitlines() if x.startswith("RESULT ")]
    assert line, run.stdout[-2000:] + run.stderr[-2000:]
    for name, (code, failures) in json.loads(line[-1][len("RESULT ") :]).items():
        assert code == 1, name
        assert any("collectors guard not started" in f for f in failures), name


def test_integration_mains_bind_the_module_guard() -> None:
    # `main()` must assign the MODULE's `_GUARD` (a missing `global` would only bind a local, and
    # `_finish()` would then fail closed on every run).
    for name in GLOBAL_GUARDED:
        tree = ast.parse(
            (ROOT / "tests" / "integration" / f"{name}.py").read_text(encoding="utf-8")
        )
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        declared = any(isinstance(n, ast.Global) and "_GUARD" in n.names for n in ast.walk(main))
        assert declared, name
