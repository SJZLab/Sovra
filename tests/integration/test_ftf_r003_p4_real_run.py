"""FTF-R003-P4: the real Axolotl CPU run, started by the worker's own entry point
(`python -m workers.training training-job run`, `workers.training.__main__.main`) on a job compiled
by `compile_axolotl_inputs`, under a lease whose every beat is a real signed heartbeat verified with
the server's `verify_heartbeat` (the lease and heartbeat store on real PostgreSQL are
tests/integration/test_ftf_r003_p4_lease.py):

  - the run completes (the pinned Axolotl release, preflight, checkpoint content check, load-back,
    publication) and the receipt is printed; the lease beat while the children ran;
  - the same command again on the complete publication does nothing (`ALREADY_PUBLISHED`);
  - after a kill right after checkpoint 4 (everything written later deleted), the same command
    resumes from the published checkpoint 4 and reproduces the uninterrupted run's step 5-8 losses
    within FTF-R003-P3's declared tolerance; then it is complete again.

Run as CI does: `uv run --no-sync python3 tests/integration/test_ftf_r003_p4_real_run.py` (the
`axolotl` extra installed).
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


real = _load("ftf_r003_p3_real", ROOT / "tests" / "integration" / "test_ftf_r003_p3_real_run.py")
task = _load("ftf_r003_p4_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py")

from workers.training import __main__ as cli  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402

CID = "FTF-R003-P4"
FAILURES: list[str] = []


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def main() -> None:
    logging.disable(logging.CRITICAL)
    _case, prepared, compiled = real.compiled_job()
    job = prepared.job_directory
    digest = cc.inputs_sha256(compiled)
    interpreter = str(real.pinned_interpreter())
    store = task.Store()
    real.determinism_suite(compiled)

    def run() -> tuple[int, dict[str, Any]]:
        code: int
        result: dict[str, Any]
        code, result = task.run_command(job, digest, store=store, interpreter=interpreter)
        return code, result

    code, result = run()
    receipt = result.get("receipt", {})
    check(
        f"the real CPU run started by `training-job run`: COMPLETED ({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and receipt.get("device") == "cpu"
        and receipt.get("global_step") == 8
        and receipt.get("publication_generation") == 1
        and receipt.get("resumed_from_step") is None
        and receipt.get("training_config_sha256") == compiled.training_config_sha256,
    )
    check(
        "the receipt names the publication by hash",
        receipt.get("publication_sha256") == task.t2.sha(job / "publication.json"),
    )
    beats = len(store.beats)
    check(
        f"the lease beat (signed, verified) while the children ran ({beats} beats)",
        beats >= 3
        and all(
            (str(b.project_id), str(b.job_id), b.worker_id) == (task.PROJECT, task.JOB, task.WORKER)
            for b in store.beats
        ),
    )
    out = job / "output"
    uninterrupted = real.losses(out / "checkpoint-8")

    code, again = run()
    check(
        f"the same command on the complete publication: ALREADY_PUBLISHED ({again})",
        code == cli.EXIT_SUPPORTED
        and again
        == {
            "status": "ALREADY_PUBLISHED",
            "code": "publication_complete",
            "receipt": {"publication_generation": 1},
            # FTF-0715-P3: a complete publication's adapter package is registered (here by the
            # recording packager) and reported.
            "version": {"model_version_id": "recorded-by-the-packager-double"},
        },
    )
    check(
        "...nothing run again: one beat for the lease check, then one `finishing` before the "
        "adapter package (FTF-0715-P3), none beyond",
        len(store.beats) == beats + 2
        and [b.last_state for b in store.beats[-2:]] == ["starting", "finishing"],
    )

    real._kill_after_checkpoint_4(out)
    code, resumed = run()
    receipt = resumed.get("receipt", {})
    check(
        f"after a kill right after checkpoint 4: resumed from step 4 ({code} {resumed})",
        code == cli.EXIT_SUPPORTED
        and resumed.get("status") == "COMPLETED"
        and receipt.get("resumed_from_step") == 4
        and receipt.get("global_step") == 8
        and receipt.get("publication_generation") == 2,
    )
    steps = real.losses(out / "checkpoint-8")
    check(
        "the resumed run reproduces the uninterrupted steps 5-8",
        real.reproduces(steps, uninterrupted),
    )
    code, third = run()
    check(
        "after the resume the publication is complete again",
        third.get("status") == "ALREADY_PUBLISHED"
        and third.get("receipt") == {"publication_generation": 2},
    )
    FAILURES.extend(real.FAILURES)
    FAILURES.extend(task.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} real Axolotl CPU run through `training-job run`: all checks passed")


if __name__ == "__main__":
    main()
