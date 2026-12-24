#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0708-P2 -- a REAL CPU training run whose step loss turns non-finite ends as
`non_finite_loss`, with the non-finite value in the trainer's own log and nothing published; the
same run with the trainer's `logging_nan_inf_filter` forced on hides it (the fault this closes).

How the loss turns non-finite, on the FTF-R003 fixture (a tiny real Llama, word-level tokenizer):
the base model's embedding row of one word ("sunny") is set to +inf, and exactly one training
conversation uses that word. RMSNorm turns an infinite activation into NaN (inf * rsqrt(inf) =
inf * 0), so every batch that contains that one row has a NaN loss, and its NaN gradient makes the
adapter NaN from then on; every other row is finite. The supervisor's preflight runs the trainer's
FIRST batch only, so the run is launched as long as that row is not in it (checked below: the
preflight passes and the trainer is launched); the non-finite loss appears later, in training.

1. Through the supervisor (`supervise_axolotl_run`, the real path, the compiled config with the
   filter off): no receipt, `non_finite_loss`; the quarantined output's trainer state logs a
   non-finite `loss`; no publication.
2. The same compiled job with only `logging_nan_inf_filter: true` written into a copy of its config,
   run by the pinned Axolotl directly (the supervisor and the guard refuse that config, so the
   fault is shown on the engine itself): every logged `loss` is finite -- the NaN steps are hidden
   behind the running average -- while the run trained on the same NaN batch.

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_0708_p2_nonfinite_run.py
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "integration"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

import ftf_0709_resume_proof as rp  # noqa: E402  # its pinned one-thread interpreter
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0708-P2"
POISON_WORD = "sunny"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def poisoned_job() -> tuple[Any, Path]:
    """The fixture with the POISON_WORD embedding row at +inf and exactly one training row using
    it (the last); prepared and compiled (the compiler emits the filter off)."""
    from safetensors.torch import load, save

    files = t2.fix.model_files()
    vocab = json.loads(files["tokenizer.json"])["model"]["vocab"]
    tensors = load(files["model.safetensors"])
    tensors["model.embed_tokens.weight"][vocab[POISON_WORD]] = float("inf")
    files["model.safetensors"] = save(tensors)
    case = t2.fix.build(files=files)
    train, _validation = t2.fix.conversations(len(case.train))
    clean = [c for c in train if POISON_WORD not in json.dumps(c.messages)]
    poisoned = [c for c in train if POISON_WORD in json.dumps(c.messages)][0]
    case.train[:] = [clean[i % len(clean)] for i in range(len(train) - 1)] + [poisoned]
    case.validation[:] = [c for c in case.validation if POISON_WORD not in json.dumps(c.messages)]
    case.validation += case.validation[: 2 - len(case.validation)]
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    compiled = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
        tokenizer_revision=case.config.doc["tokenizer"]["revision"],  # FTF-H014-P2
    )
    return compiled, prepared.job_directory


def logged(paths: list[Path], key: str) -> list[float]:
    values: list[float] = []
    for path in paths:
        for record in json.loads(path.read_text())["log_history"]:
            if key in record:
                values.append(float(record[key]))
    return values


def main() -> int:
    logging.disable(logging.CRITICAL)
    compiled, job = poisoned_job()
    check(
        "the compiled config turns the filter off",
        compiled.config["logging_nan_inf_filter"] is False,
    )
    interpreter = rp.pinned_interpreter()
    try:
        sv.supervise_axolotl_run(
            compiled,
            job_directory=job,
            device="cpu",
            wall_clock_seconds=900,
            interpreter=interpreter,
        )
        check("a run whose step loss turned non-finite got no receipt", False)
    except sv.AxolotlRunError as refused:
        check(
            f"the run ends as non_finite_loss (got {refused.code}: {refused.reason})",
            refused.code == "non_finite_loss",
        )
    check(
        "the preflight passed and the trainer was launched (the NaN came in training)",
        (job / "run" / "axolotl.log").is_file()
        and (job / "run" / "axolotl.log").stat().st_size > 0,
    )
    check("nothing was published", not (job / "publication.json").exists())
    states = sorted((job / "quarantine").rglob("trainer_state.json"))
    losses = logged(states, "loss")
    check(
        f"the trainer's own log shows the non-finite loss ({losses})",
        bool(losses) and any(not math.isfinite(v) for v in losses),
    )

    # The fault: the same compiled job with only the filter turned back on, run by the pinned
    # Axolotl itself (the guard refuses this config, so the supervisor cannot be the runner).
    scratch = Path(tempfile.mkdtemp(prefix="ftf0708p2-filter-"))
    document = dict(compiled.config)
    document.update(
        {
            "logging_nan_inf_filter": True,
            "output_dir": str(scratch / "output"),
            "dataset_prepared_path": str(scratch / "prepared"),
        }
    )
    config_path = scratch / "config.yml"
    config_path.write_text(json.dumps(document))
    environment = sv.child_environment(
        scratch / "run", interpreter=interpreter, gpu_indices=(), temporary=scratch / "tmp"
    )
    (scratch / "run").mkdir(exist_ok=True)
    (scratch / "tmp").mkdir(exist_ok=True)
    done = subprocess.run(
        [interpreter, "-I", "-m", "axolotl.cli.train", str(config_path)],
        env=environment,
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=900,
    )
    check(f"the filtered run itself completed (exit {done.returncode})", done.returncode == 0)
    filtered_states = sorted((scratch / "output").glob("checkpoint-*/trainer_state.json"))
    filtered_losses = logged(filtered_states[-1:], "loss")
    filtered_norms = logged(filtered_states[-1:], "grad_norm")
    check(
        f"with the filter on every logged loss is finite ({filtered_losses})",
        bool(filtered_losses) and all(math.isfinite(v) for v in filtered_losses),
    )
    check(
        f"while the same run trained on the non-finite batch (grad norms {filtered_norms})",
        any(not math.isfinite(v) for v in filtered_norms),
    )
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(
        f"{CID} real non-finite-loss run: all checks passed (filter off logs {losses}; "
        f"filter on logs {filtered_losses})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
