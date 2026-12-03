#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0708-P1 -- the per-step metrics series and the frozen-base check on a REAL training run.

A real run of the pinned Axolotl 0.21.1 on the FTF-R003 fixture (a tiny real Llama, CPU, the
explicit `cpu_proof` profile) through `run_training_job`. Asserts:

1. the receipt's series has one point per optimizer step 1..global_step, every value finite, the
   supervised-token count rising on every step, and each point equal to the trainer's own record
   in the last checkpoint's `trainer_state.json` (read here independently of the supervisor);
2. the evaluation points are the trainer's own eval records;
3. the base manifest on the receipt and in the publication is the manifest of the verified base
   directory after the run (the run did not change the frozen base on disk);
4. the LoRA adapter's real gradient norms logged per step are positive (the adapter trained).

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_0708_real_run.py
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import sys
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

from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0708-P1"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def main() -> None:
    logging.disable(logging.CRITICAL)
    case = t2.fix.build()
    result = t2.run(case)
    receipt = result.receipt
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
    check(
        "the base manifest on the receipt and the publication is the base after the run",
        receipt.base_manifest_sha256 == after == document["base_manifest_sha256"],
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
