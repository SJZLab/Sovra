#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0708-P1 -- the per-step metrics series and the frozen-base check on a REAL training run.

A real run of the pinned Axolotl 0.21.1 on the FTF-R003 fixture (a tiny real Llama, CPU) through
the live commands: `training-job prepare --device cpu` then `training-job run --device cpu`, driven
through `workers.training.__main__.main` (tests/tasks/ftf_r003_live.py). `training-job run` prints
hashes and counters of the supervisor's receipt only, so the series is read from the
`EngineRunReceipt` the supervisor handed the command (observed, unchanged: `engine_receipts`), and
that receipt is tied to the printed one by the publication hash. Asserts:

1. the receipt's series has one point per optimizer step 1..global_step, every value finite, the
   supervised-token count rising on every step, and each point equal to the trainer's own record
   in the last checkpoint's `trainer_state.json` (read here independently of the supervisor);
2. the evaluation points are the trainer's own eval records;
3. the base manifest on the receipt, in the publication and in the compile's manifest (the one
   `run` requires before it starts) is the manifest of the verified base directory after the run
   (the run did not change the frozen base on disk);
4. the LoRA adapter's real gradient norms logged per step are positive (the adapter trained).

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_0708_real_run.py
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
import ftf_r003_fixture as fix  # noqa: E402
import ftf_r003_live as live  # noqa: E402
from workers.training import training_job  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0708-P1"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


@contextlib.contextmanager
def engine_receipts() -> Iterator[list[sv.EngineRunReceipt]]:
    """The `EngineRunReceipt`s the supervisor hands `training-job run` while this is open.
    `training_job.supervise_axolotl_run` is called exactly as the command calls it and its result
    is recorded and returned unchanged; nothing is replaced. The command prints only hashes and
    counters of that receipt, so this is where the rest of what the supervisor carried is read."""
    seen: list[sv.EngineRunReceipt] = []
    inner = training_job.supervise_axolotl_run

    def observed(*args: Any, **kwargs: Any) -> sv.EngineRunReceipt:
        receipt = inner(*args, **kwargs)
        seen.append(receipt)
        return receipt

    training_job.supervise_axolotl_run = observed
    try:
        yield seen
    finally:
        training_job.supervise_axolotl_run = inner


def main() -> None:
    logging.disable(logging.CRITICAL)
    case = fix.build()
    with engine_receipts() as seen:
        trained = live.train(case)
    printed = trained.receipt
    job = trained.job_directory
    if len(seen) != 1:
        print(f"FAIL [{CID}] `training-job run` ran the supervisor {len(seen)} time(s), not once")
        sys.exit(1)
    receipt = seen[0]
    publication = job / "publication.json"
    check(
        f"`training-job run` completed on cpu and its printed receipt is the supervisor's: same "
        f"step count, the publication by hash ({trained.result})",
        trained.result.get("status") == "COMPLETED"
        and printed.get("status") == "completed"
        and printed.get("device") == "cpu"
        and printed.get("global_step") == receipt.global_step
        and receipt.publication_path == publication
        and printed.get("publication_sha256")
        == receipt.publication_sha256
        == hashlib.sha256(publication.read_bytes()).hexdigest(),
    )
    points = receipt.metrics
    check(
        f"one point per step 1..{receipt.global_step}",
        [p.step for p in points] == list(range(1, receipt.global_step + 1)),
    )
    check(
        "every logged value finite",
        all(
            math.isfinite(v)
            for p in points
            for v in (p.epoch, p.loss, p.grad_norm, p.learning_rate)
        ),
    )
    check(
        "the supervised-token count rises on every step",
        all(
            b.trainable_tokens > a.trainable_tokens
            for a, b in zip(points, points[1:], strict=False)
        )
        and points[0].trainable_tokens > 0,
    )
    check("the adapter's logged gradient norms are positive", all(p.grad_norm > 0 for p in points))
    last = receipt.checkpoints[-1].directory
    state = json.loads((last / "trainer_state.json").read_text())
    logged = [r for r in state["log_history"] if "loss" in r]
    check(
        "each point is the trainer's own record",
        [
            (r["step"], r["loss"], r["grad_norm"], r["learning_rate"], r["tokens/trainable"])
            for r in logged
        ]
        == [(p.step, p.loss, p.grad_norm, p.learning_rate, p.trainable_tokens) for p in points],
    )
    evals = [(r["step"], r["eval_loss"]) for r in state["log_history"] if "eval_loss" in r]
    check(
        "the eval points are the trainer's own",
        evals == [(e.step, e.eval_loss) for e in receipt.eval_metrics] and bool(evals),
    )
    base = case.root / case.config.config_sha256 / "base"
    after = sv.base_manifest_sha256(base)
    document = json.loads(receipt.publication_path.read_text())
    compiled = cc.load_compiled_inputs(job, trained.inputs_sha256)
    check(
        "the base manifest on the receipt, the publication and the compile's manifest is the "
        "base after the run",
        compiled.inputs.config["base_model"] == str(base)
        and receipt.base_manifest_sha256
        == after
        == document["base_manifest_sha256"]
        == compiled.base_manifest_sha256,
    )
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(
        f"{CID} real run metrics series and frozen base: all checks passed "
        f"({len(points)} steps, {len(evals)} evals)"
    )


if __name__ == "__main__":
    main()
