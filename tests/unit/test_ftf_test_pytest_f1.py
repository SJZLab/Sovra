"""FTF-TEST-PYTEST-F1: tests/tasks/conftest.py fails a pytest test whose check() recorded a failure.

Each case is a small tests/tasks-style module (a module-level collector plus a `check()` helper)
run by a real pytest subprocess next to a verbatim copy of the real tests/tasks/conftest.py, so a
fault in the conftest shows here. A control run without the conftest shows the gap it closes: the
same failing check passes under plain pytest.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFTEST = ROOT / "tests" / "tasks" / "conftest.py"

LIST_STYLE = """
{name}: list[str] = []


def check(tag, label, ok):
    if not ok:
        {name}.append(f"FAIL [{{tag}}] {{label}}")


def test_fails():
    check("X-1", "the {name} check that fails", False)


def test_passes():
    check("X-2", "a check that holds", True)
"""

CASES = {
    "test_style_failures_upper.py": LIST_STYLE.format(name="FAILURES"),
    "test_style_failures_private.py": LIST_STYLE.format(name="_failures"),
    "test_style_failures_lower.py": LIST_STYLE.format(name="failures"),
    "test_style_results.py": """
RESULTS: list[bool] = []


def check(tag, label, ok):
    RESULTS.append(bool(ok))


def test_fails():
    check("X-1", "first holds", True)
    check("X-2", "second fails", False)


def test_passes():
    check("X-3", "holds", True)
""",
    "test_style_meta.py": """
# Recorded at import, before any test runs: never charged to a test, and it makes the collector
# non-empty, so a rebound collector must be read from its start, not from the old length.
FAILURES: list[str] = ["FAIL [IMPORT] recorded at import time"]


def check(tag, label, ok):
    if not ok:
        FAILURES.append(f"FAIL [{tag}] {label}")


def test_check_records_a_failure_then_cleans_up():
    before = len(FAILURES)
    check("META", "deliberately false", False)
    recorded = len(FAILURES) == before + 1
    del FAILURES[before:]
    assert recorded


def test_rebinds_the_collector():
    global FAILURES
    FAILURES = ["FAIL [R-1] recorded into a rebound collector"]


def test_already_failing_assert():
    check("A-1", "also recorded", False)
    assert False, "plain assertion failure"
""",
    "test_style_no_collector.py": """
CHECKS = 0


def test_counts_only():
    global CHECKS
    CHECKS += 1
""",
}

EXPECTED = {
    ("test_style_failures_upper", "test_fails"): "failed",
    ("test_style_failures_upper", "test_passes"): "passed",
    ("test_style_failures_private", "test_fails"): "failed",
    ("test_style_failures_private", "test_passes"): "passed",
    ("test_style_failures_lower", "test_fails"): "failed",
    ("test_style_failures_lower", "test_passes"): "passed",
    ("test_style_results", "test_fails"): "failed",
    ("test_style_results", "test_passes"): "passed",
    ("test_style_meta", "test_check_records_a_failure_then_cleans_up"): "passed",
    ("test_style_meta", "test_rebinds_the_collector"): "failed",
    ("test_style_meta", "test_already_failing_assert"): "failed",
    ("test_style_no_collector", "test_counts_only"): "passed",
}


def _run(directory: Path, *, with_conftest: bool) -> dict[tuple[str, str], tuple[str, str]]:
    for name, body in CASES.items():
        (directory / name).write_text(textwrap.dedent(body), encoding="utf-8")
    if with_conftest:
        shutil.copyfile(CONFTEST, directory / "conftest.py")
        # FTF-TESTXMOD-F1: the conftest reads other task modules through the guard.
        shutil.copyfile(CONFTEST.parent / "collectors_guard.py", directory / "collectors_guard.py")
    report = directory / "junit.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}"],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    outcomes: dict[tuple[str, str], tuple[str, str]] = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        module = case.get("classname", "").rsplit(".", 1)[-1]
        failure = case.find("failure")
        error = case.find("error")
        if failure is not None:
            outcomes[(module, case.get("name", ""))] = ("failed", failure.get("message", ""))
        elif error is not None:
            outcomes[(module, case.get("name", ""))] = ("error", error.get("message", ""))
        else:
            outcomes[(module, case.get("name", ""))] = ("passed", "")
    return outcomes


def test_conftest_fails_each_collector_style(tmp_path: Path) -> None:
    outcomes = _run(tmp_path, with_conftest=True)
    got = {key: outcome for key, (outcome, _) in outcomes.items()}
    assert got == EXPECTED


def test_failure_message_quotes_the_new_entries(tmp_path: Path) -> None:
    outcomes = _run(tmp_path, with_conftest=True)
    assert (
        "FAILURES: FAIL [X-1] the FAILURES check that fails"
        in (outcomes[("test_style_failures_upper", "test_fails")][1])
    )
    assert (
        "_failures: FAIL [X-1] the _failures check that fails"
        in (outcomes[("test_style_failures_private", "test_fails")][1])
    )
    results = outcomes[("test_style_results", "test_fails")][1]
    assert "RESULTS: check #2 failed" in results and "check #1" not in results
    assert (
        "FAIL [R-1] recorded into a rebound collector"
        in (outcomes[("test_style_meta", "test_rebinds_the_collector")][1])
    )
    # A test that already fails keeps its own failure (the hook never masks it).
    assert (
        "plain assertion failure" in outcomes[("test_style_meta", "test_already_failing_assert")][1]
    )


def test_without_the_conftest_failing_checks_pass(tmp_path: Path) -> None:
    # The gap this slice closes: plain pytest passes a test whose check() recorded a failure.
    outcomes = _run(tmp_path, with_conftest=False)
    assert outcomes[("test_style_failures_upper", "test_fails")][0] == "passed"
    assert outcomes[("test_style_results", "test_fails")][0] == "passed"
    assert outcomes[("test_style_meta", "test_rebinds_the_collector")][0] == "passed"
