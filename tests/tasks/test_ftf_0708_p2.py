#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0708-P2 -- every compiled training config logs the trainer's real step loss.

Hugging Face Trainer's `logging_nan_inf_filter` defaults to true (so does the pinned Axolotl
0.21.1: `axolotl/utils/schemas/config.py` line 1359, `default=True`): a NaN or infinite step loss
is replaced by the running average before it is logged, so FTF-0708-P1's per-step series could
never show it. The compiler now emits `logging_nan_inf_filter: false` in every compiled config
(the pinned Axolotl passes a non-None value through to the trainer arguments:
`axolotl/core/builders/base.py` line 744), and the default-deny guard that runs on every config
before launch (`check_axolotl_config`, also on the file on disk) refuses it true, absent or of any
other type.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0708_p2.py` (needs the `axolotl` extra: the
compile validates the config with the installed release's own schema).
The real run that ends as `non_finite_loss` is tests/integration/test_ftf_0708_p2_nonfinite_run.py.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import sys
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

# Imported by name so the mutation gate runs this file against mutants of the module it proves.
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0708-P2"
KEY = "logging_nan_inf_filter"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Callable[[], object], code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


def main() -> None:
    _case, compiled, job = t2.compiled_job()
    check(
        "C1 the compiled config turns the trainer's loss filter off",
        compiled.config.get(KEY) is False,
    )
    on_disk = cc.validate_with_installed_axolotl(compiled.config_path, compiled.config_sha256)
    check(
        "C1b the installed Axolotl's own schema validates it and keeps it false",
        on_disk.get(KEY) is False,
    )
    check("C1c the key is required by the guard", KEY in cc._REQUIRED_KEYS)
    cc.check_axolotl_config(dict(compiled.config), job)
    check("C2 the compiled config passes the guard", True)
    for label, value in (
        ("true (the trainer's default)", True),
        ("the integer 0", 0),
        ("the string false", "false"),
        ("null", None),
    ):
        expect(
            f"C3 the filter set to {label} is refused",
            functools.partial(cc.check_axolotl_config, {**compiled.config, KEY: value}, job),
            "config_value_invalid",
            "value_outside_enumerated_range",
        )
    absent = {k: v for k, v in compiled.config.items() if k != KEY}
    expect(
        "C4 a config without the key is refused (the trainer would default it on)",
        functools.partial(cc.check_axolotl_config, absent, job),
        "config_value_invalid",
        "required_key_missing",
    )
    resumed_from = job / "output" / "checkpoint-4"
    resumed_from.mkdir(parents=True)
    resume = cc.compile_resume_config(compiled, job_directory=job, checkpoint=resumed_from)
    check(
        "C5 a resume config keeps the filter off",
        resume.config.get(KEY) is False
        and json.loads(resume.config_path.read_text())[KEY] is False,
    )
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
