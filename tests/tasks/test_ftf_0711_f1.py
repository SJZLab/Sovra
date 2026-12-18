#!/usr/bin/env python3
"""FTF-0711-F1 -- a lease lost while a supervised check child runs is reported `lease_lost`.

The supervisor waits on every child (the trainer, the load-back check, the GPU device probe, the
checkpoint-content check) under the worker's heartbeat (`_wait`): a refused or unconfirmed beat
ends the wait `lease_lost`. Before this slice, the three check children relabelled any error of
their wait as their own failure, so a lease lost during them was reported as
`artifact_load_failed`, `gpu_unavailable` or `partial_checkpoint` -- the true cause hidden (Law 17;
seen in CI on #1401, documented by FTF-0711-P2's M2R). Now `lease_lost` passes through unchanged,
and a check that really times out keeps its own code.

  F1 a lease lost during the load-back check: `lease_lost` (its reason and FAILED state), not
     `artifact_load_failed`.
  F2 ...during the GPU device probe: `lease_lost`, not `gpu_unavailable` (which is BLOCKED).
  F3 ...during the checkpoint-content check: `lease_lost`, not the check's code.
  F4 a check child that runs out of its wall-clock budget keeps its own code and reason:
     `artifact_load_failed` / `load_check_timed_out`, `gpu_unavailable` / `device_probe_timed_out`,
     `partial_checkpoint` / `checkpoint_content_invalid_check_timed_out`.
  F5 only the exact `lease_lost` code passes through: a look-alike code is relabelled.

The live proof is tests/integration/test_ftf_0711_p2_attempts.py M2R (a lease released while the
real load-back check child, or the real checkpoint-content check child, is held).

Run as CI does: uv run --no-sync python3 tests/tasks/test_ftf_0711_f1.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

CID = "FTF-0711-F1"
FAILURES: list[str] = []
CHECKS = [0]


def check(check_id: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {check_id} {description}")


def run_check(child: str, error: sv.AxolotlRunError) -> sv.AxolotlRunError | None:
    """Runs one supervised check whose child wait ends with `error`; returns what it raised."""
    real = sv._run_child

    def ended(*_args: object, **_kwargs: object) -> tuple[int, float]:
        raise error

    directory = Path(tempfile.mkdtemp(prefix="ftf0711f1-"))
    sv._run_child = ended
    try:
        if child == "load_back":
            sv._load_back(
                deadline=time.monotonic() + 60,
                interpreter=sys.executable,
                base_directory=directory,
                output_directory=directory,
                ids=(1, 2),
                environment={},
                run_directory=directory,
            )
        elif child == "device_probe":
            sv._observe_devices(
                interpreter=sys.executable, gpus=(), environment={}, run_directory=directory
            )
        else:
            sv._check_checkpoints(
                deadline=time.monotonic() + 60,
                interpreter=sys.executable,
                checkpoints=((4, directory),),
                environment={},
                run_directory=directory,
                code="partial_checkpoint",
            )
    except sv.AxolotlRunError as raised:
        return raised
    finally:
        sv._run_child = real
        shutil.rmtree(directory, ignore_errors=True)
    return None


def main() -> None:
    for check_id, child, hidden in (
        ("F1", "load_back", "artifact_load_failed"),
        ("F2", "device_probe", "gpu_unavailable"),
        ("F3", "checkpoint_check", "partial_checkpoint"),
    ):
        raised = run_check(child, sv._lease_lost())
        check(
            check_id,
            f"a lease lost during the {child} child is lease_lost, not {hidden} "
            f"({getattr(raised, 'code', None)} {getattr(raised, 'reason', None)} "
            f"{getattr(raised, 'state', None)})",
            raised is not None
            and raised.code == "lease_lost"
            and raised.reason == "the_worker_no_longer_holds_its_lease"
            and raised.state == sv.STATE_FAILED,
        )
    for child, code, reason, state in (
        ("load_back", "artifact_load_failed", "load_check_timed_out", sv.STATE_FAILED),
        ("device_probe", "gpu_unavailable", "device_probe_timed_out", sv.STATE_BLOCKED),
        (
            "checkpoint_check",
            "partial_checkpoint",
            "checkpoint_content_invalid_check_timed_out",
            sv.STATE_FAILED,
        ),
    ):
        raised = run_check(child, sv._fail("time_limit_exceeded", "run_exceeded_its_budget"))
        check(
            "F4",
            f"the {child} child running out of its budget keeps {code} / {reason} "
            f"({getattr(raised, 'code', None)} {getattr(raised, 'reason', None)})",
            raised is not None
            and raised.code == code
            and raised.reason == reason
            and raised.state == state,
        )
    # Only the supervisor's own `lease_lost` code passes through, compared exactly: a code that
    # merely looks like it is any other error of the wait, relabelled as the check's failure.
    for lookalike in (" lease_lost", "LEASE_LOST", "lease_lost "):
        raised = run_check("load_back", sv._fail(lookalike, "not_the_lease_code"))
        check(
            "F5",
            f"an error coded {lookalike!r} is not the lease code: artifact_load_failed "
            f"({getattr(raised, 'code', None)})",
            raised is not None and raised.code == "artifact_load_failed",
        )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} lease_lost passes through the check children: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
