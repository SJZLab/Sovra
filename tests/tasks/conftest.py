"""FTF-TEST-PYTEST-F1: make tests/tasks meaningful under pytest.

CI runs every tests/tasks file as a script (`python tests/tasks/<file>.py`); a file's `check()`
records a failed check into a module-level collector and `main()` turns a non-empty collector into
exit code 1. Under pytest nothing reads that collector, so a `test_*` function whose checks fail
still passes -- a reviewer or certifier who runs these files with pytest gets meaningless fault
results. This hook fails the pytest test whenever its run added a failure to the module's
collector, quoting the new entries. Script runs never import this file, so script behaviour and
exit codes are unchanged.

Collectors, from an inventory of every tests/tasks/test_*.py (module-level, appended to by the
file's check helper):
- lists of failure entries: FAILURES (325 files), _failures (9), failures (1);
- a list of pass/fail booleans, where a False entry is a failed check: RESULTS (3).
Not covered (no failure collector): counters of checks run (CHECKS, _count, CHECK_COUNT) are not
failures. Files with no module-level `test_*` function (133, all `main()`-only) collect nothing
under pytest, so pytest reports "no tests ran" (exit 5) rather than a pass; run them as scripts.
A test that deliberately records failures and then removes them (`del FAILURES[before:]`) nets
zero and stays green, which is what those meta-tests of `check()` intend.

FTF-TESTXMOD-F1: every other loaded tests/tasks test module's collectors are read too
(tests/tasks/collectors_guard.py), so a check this test drives in another task module also fails
it. Known limits (pre-review advisories, not covered here): a collector cleared and then
refilled with fewer entries than it held is missed (an earlier test already failed, so the file
is red anyway); an entry appended asynchronously after a test
returns is charged to the next test; fixture setup and teardown are not watched (tests/tasks has
no fixtures); and the main()-only parts of a file that also has `test_*` functions do not run.
"""

from __future__ import annotations

from collections.abc import Generator
from types import ModuleType
from typing import Any

import collectors_guard
import pytest

FAILURE_LISTS = ("FAILURES", "_failures", "failures")
BOOLEAN_RESULTS = ("RESULTS",)


def _collectors(module: ModuleType | None) -> dict[str, tuple[list[Any], int]]:
    found: dict[str, tuple[list[Any], int]] = {}
    for name in FAILURE_LISTS + BOOLEAN_RESULTS:
        value = getattr(module, name, None)
        if isinstance(value, list):
            found[name] = (value, len(value))
    return found


def new_check_failures(
    module: ModuleType | None, before: dict[str, tuple[list[Any], int]]
) -> list[str]:
    """The failures recorded in `module`'s collectors since the `before` snapshot."""
    failures: list[str] = []
    for name in FAILURE_LISTS + BOOLEAN_RESULTS:
        value = getattr(module, name, None)
        if not isinstance(value, list):
            continue
        old, count = before.get(name, (None, 0))
        # A collector rebound to a new list during the test counts from its start.
        added = value[count:] if value is old else list(value)
        if name in BOOLEAN_RESULTS:
            failures += [f"{name}: check #{i} failed" for i, ok in enumerate(added, 1) if not ok]
        else:
            failures += [f"{name}: {entry}" for entry in added]
    return failures


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, None, None]:
    module = getattr(item, "module", None)
    before = _collectors(module)
    # FTF-TESTXMOD-F1: checks this test drives in OTHER tests/tasks modules count too.
    guard = collectors_guard.start(getattr(module, "__file__", None))
    result = yield
    failures = new_check_failures(module, before) + guard.foreign_failures()
    if failures:
        pytest.fail(
            "check() recorded failures during this test:\n" + "\n".join(failures), pytrace=False
        )
    return result
