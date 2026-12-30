#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0708-P1 -- the trainer's own per-step metrics series and the post-run frozen-base check.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0708_p1.py` (needs the `axolotl` extra of
workers/training, like the FTF-R003 task tests: the fixture is a tiny real Llama).

Suites:

- M (`supervisor.training_metrics`): the series is read from the trainer's own
  `trainer_state.json` `log_history` (the record shape of a REAL pinned-Axolotl run, copied
  below), never computed here. Every refusal is typed: a non-finite loss, gradient norm, learning
  rate, epoch or eval loss is `non_finite_loss`; a gap, duplicate, out-of-range or missing step,
  a missing field, a truncated or missing log is `metrics_series_invalid`; an unreadable trainer
  state is `partial_checkpoint`; a step whose supervised-token count does not rise (every label of
  its batch masked) is `no_supervised_tokens`.
- B (`supervisor.base_manifest_sha256`): the base directory's manifest changes with any byte,
  file added or removed, rename; a symbolic link or an empty base is `base_modified`.
- S (the supervisor's path, a stand-in trainer): a run's receipt carries the series, the eval
  points and the base manifest, and the publication records the manifest with every key FTF-R003-P4
  reads unchanged; a trainer that changes the base on disk, logs a non-finite value or trains a step
  on no supervised token gets no receipt, its output quarantined and nothing published.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p3_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p3.py"
)
assert _spec is not None and _spec.loader is not None
t3: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p3_task"] = t3
_spec.loader.exec_module(t3)  # helpers only; its suites do not run
t2 = t3.t2

# Imported by name so the mutation gate runs this file against mutants of the module it proves.
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0708-P1"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(
    label: str, action: Callable[[], object], code: str, reason: str | None = None
) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got} {exc})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", None)
            check(f"{label}: reason {reason} (got {said})", said == reason)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


# -- M: the series -------------------------------------------------------------------------------

# The record shape of a REAL run of the pinned Axolotl on the FTF-R003 fixture (CPU, logging_steps
# 1): an eval at step 0, then one training record per step with the callback's fields.
REAL_EVAL = {
    "epoch": 0,
    "eval_loss": 4.2660813331604,
    "eval_ppl": 71.24191,
    "eval_runtime": 0.0081,
    "memory/max_allocated (GiB)": 0.0,
    "step": 0,
}


def real_step(step: int) -> dict[str, Any]:
    return {
        "epoch": step / 8,
        "grad_norm": 0.03 + step / 1000,
        "learning_rate": 0.001 - step / 10000,
        "loss": 4.2 + step / 100,
        "memory/max_allocated (GiB)": 0.0,
        "ppl": 67.9,
        "step": step,
        "tokens/total": 128 * step,
        "tokens/trainable": 6 * step,
    }


def history(last: int = 4) -> list[dict[str, Any]]:
    return [dict(REAL_EVAL)] + [real_step(s) for s in range(1, last + 1)]


def checkpoint_with(log: object, *, step: int = 4, raw: str | None = None) -> Path:
    directory = Path(tempfile.mkdtemp(prefix="ftf0708-ck-")) / f"checkpoint-{step}"
    directory.mkdir()
    text = raw if raw is not None else json.dumps({"global_step": step, "log_history": log})
    (directory / "trainer_state.json").write_text(text)
    return directory


def metrics_suite() -> None:
    points, evals = sv.training_metrics(checkpoint_with(history()), 4)
    check(
        "M1 one point per step 1..4, each the trainer's own logged values",
        [p.step for p in points] == [1, 2, 3, 4]
        and all(
            (p.epoch, p.loss, p.grad_norm, p.learning_rate, p.trainable_tokens)
            == (
                r["epoch"],
                r["loss"],
                r["grad_norm"],
                r["learning_rate"],
                r["tokens/trainable"],
            )
            for p, r in zip(points, history()[1:], strict=True)
        ),
    )
    check(
        "M1b the evaluation points beside them",
        [(e.step, e.eval_loss) for e in evals] == [(0, REAL_EVAL["eval_loss"])],
    )
    summary = history() + [{"step": 4, "train_runtime": 3.2, "train_loss": 4.2}]
    check(
        "M1c a run summary record is not a metric of a step",
        len(sv.training_metrics(checkpoint_with(summary), 4)[0]) == 4,
    )
    with_eval = history() + [{"step": 4, "eval_loss": 4.1, "epoch": 0.5}]
    check(
        "M1d a later eval point is kept in order",
        [e.step for e in sv.training_metrics(checkpoint_with(with_eval), 4)[1]] == [0, 4],
    )
    check(
        "M1e an integer loss or epoch is a finite number too",
        sv.training_metrics(
            checkpoint_with(
                [{**real_step(1), "loss": 4, "epoch": 1}, {**real_step(2), "epoch": 1}]
            ),
            2,
        )[0][0].loss
        == 4.0,
    )

    def edited(edit: Callable[[list[dict[str, Any]]], object], last: int = 4) -> Callable[[], Any]:
        log = history()
        edit(log)
        return functools.partial(sv.training_metrics, checkpoint_with(log), last)

    def set_field(index: int, key: str, value: object) -> Callable[[list[Any]], None]:
        return lambda log: log[index].__setitem__(key, value)

    for key in ("loss", "grad_norm", "learning_rate", "epoch"):
        for bad in (float("nan"), float("inf"), float("-inf")):
            expect(
                f"M2 {key}={bad} is refused, never a dropped row",
                edited(set_field(2, key, bad)),
                "non_finite_loss",
                "logged_step_metric_not_finite",
            )
        expect(
            f"M2b {key} given as text",
            edited(set_field(2, key, "0.1")),
            "non_finite_loss",
            "logged_step_metric_not_finite",
        )
        expect(
            f"M2c {key} given as a boolean",
            edited(set_field(2, key, True)),
            "non_finite_loss",
            "logged_step_metric_not_finite",
        )
    for key in ("grad_norm", "learning_rate", "epoch"):
        expect(
            f"M3 a step record without {key}",
            edited(functools.partial(_pop_field, index=2, key=key)),
            "metrics_series_invalid",
            "step_metric_missing",
        )
    expect(
        "M3b a step record without the supervised-token count",
        edited(lambda log: log[2].pop("tokens/trainable")),
        "metrics_series_invalid",
        "trainable_tokens_missing",
    )
    expect(
        "M3c a supervised-token count that is not an integer",
        edited(set_field(2, "tokens/trainable", 12.0)),
        "metrics_series_invalid",
        "trainable_tokens_missing",
    )
    expect(
        "M4 a step whose supervised tokens did not rise (every label masked)",
        edited(set_field(3, "tokens/trainable", 12)),
        "no_supervised_tokens",
        "step_trained_on_no_supervised_token",
    )
    expect(
        "M4b a first step that trained on no supervised token",
        edited(set_field(1, "tokens/trainable", 0)),
        "no_supervised_tokens",
        "step_trained_on_no_supervised_token",
    )
    expect(
        "M4c supervised tokens going backwards",
        edited(set_field(3, "tokens/trainable", 5)),
        "no_supervised_tokens",
    )
    expect(
        "M5 a gap (step 2 missing)",
        edited(lambda log: log.pop(2)),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    expect(
        "M5b a duplicated step",
        edited(lambda log: log.insert(3, dict(log[2]))),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    expect(
        "M5c steps out of order",
        edited(lambda log: log.__setitem__(slice(2, 4), [log[3], log[2]])),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    expect(
        "M5d a truncated log (the last step missing)",
        edited(lambda log: log.pop()),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    expect(
        "M5e a step past the checkpoint's own step",
        edited(lambda log: log.append(real_step(5))),
        "metrics_series_invalid",
        "record_step_invalid",
    )
    expect(
        "M5f a series starting at step 2",
        edited(lambda log: log.pop(1)),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    for label, value in (("missing", None), ("text", "3"), ("negative", -1), ("boolean", True)):
        expect(
            f"M5g a record step {label}",
            edited(
                (lambda log: log[2].pop("step")) if value is None else set_field(2, "step", value)
            ),
            "metrics_series_invalid",
            "record_step_invalid",
        )
    expect(
        "M6 an epoch going backwards",
        edited(set_field(3, "epoch", 0.1)),
        "metrics_series_invalid",
        "epoch_went_backwards",
    )
    expect(
        "M7 a non-finite eval loss",
        edited(lambda log: log.append({"step": 4, "eval_loss": float("nan")})),
        "non_finite_loss",
        "logged_eval_loss_not_finite",
    )
    expect(
        "M7b eval points out of order",
        edited(
            lambda log: log.extend([{"step": 4, "eval_loss": 4.0}, {"step": 2, "eval_loss": 4.0}])
        ),
        "metrics_series_invalid",
        "eval_steps_out_of_order",
    )
    summary_values: tuple[tuple[str, object], ...] = (
        ("NaN", float("nan")),
        ("inf", float("inf")),
        ("text", "4.2"),
    )
    for label, summary_loss in summary_values:
        expect(
            f"M7c a run summary whose train_loss is {label} is refused, never skipped",
            edited(functools.partial(_append_summary, train_loss=summary_loss)),
            "non_finite_loss",
            "logged_summary_loss_not_finite",
        )
    for key in ("loss", "learning_rate", "epoch"):
        expect(
            f"M7d an integer {key} too large for a float",
            edited(set_field(2, key, 10**400)),
            "non_finite_loss",
            "logged_step_metric_not_finite",
        )
    expect(
        "M8 an empty log",
        functools.partial(sv.training_metrics, checkpoint_with([]), 4),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    expect(
        "M8b a log of evals only",
        functools.partial(sv.training_metrics, checkpoint_with([REAL_EVAL]), 4),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    for label, log in (("absent", None), ("not a list", {"0": real_step(1)})):
        raw = (
            json.dumps({"global_step": 4})
            if log is None
            else json.dumps({"global_step": 4, "log_history": log})
        )
        expect(
            f"M9 log_history {label}",
            functools.partial(sv.training_metrics, checkpoint_with(None, raw=raw), 4),
            "metrics_series_invalid",
            "log_history_missing",
        )
    expect(
        "M9b a log record that is not an object",
        edited(lambda log: log.insert(2, cast(Any, [1, 2]))),
        "partial_checkpoint",
        "trainer_state_log_malformed",
    )
    expect(
        "M9c a truncated trainer_state.json",
        functools.partial(
            sv.training_metrics,
            checkpoint_with(None, raw=json.dumps({"log_history": history()})[:-40]),
            4,
        ),
        "partial_checkpoint",
        "trainer_state_unreadable",
    )
    expect(
        "M9d a trainer state with NaN tokens in its JSON text",
        functools.partial(
            sv.training_metrics,
            checkpoint_with(
                None,
                raw=json.dumps({"log_history": [real_step(1)]}).replace(
                    '"loss": 4.21', '"loss": NaN'
                ),
            ),
            1,
        ),
        "non_finite_loss",
    )


# -- B: the base manifest ------------------------------------------------------------------------


def base_suite() -> None:
    base = Path(tempfile.mkdtemp(prefix="ftf0708-base-"))
    (base / "config.json").write_text('{"a": 1}')
    (base / "model.safetensors").write_bytes(b"\x00" * 64)
    (base / "sub").mkdir()
    (base / "sub" / "tokenizer.json").write_text("{}")
    first = sv.base_manifest_sha256(base)
    check("B1 the manifest is stable", sv.base_manifest_sha256(base) == first)

    def changed(edit: Callable[[Path], object]) -> str:
        copy_dir = Path(tempfile.mkdtemp(prefix="ftf0708-bc-")) / "base"
        shutil.copytree(base, copy_dir)
        check("B0 a copy has the same manifest", sv.base_manifest_sha256(copy_dir) == first)
        edit(copy_dir)
        return sv.base_manifest_sha256(copy_dir)

    for label, edit in (
        (
            "one weight byte",
            lambda d: (d / "model.safetensors").write_bytes(b"\x01" + b"\x00" * 63),
        ),
        ("a nested file's content", lambda d: (d / "sub" / "tokenizer.json").write_text("{ }")),
        ("a file added", lambda d: (d / "extra.bin").write_bytes(b"")),
        ("a file removed", lambda d: (d / "config.json").unlink()),
        ("a rename", lambda d: (d / "config.json").rename(d / "config2.json")),
        (
            "a file moved into a subdirectory",
            lambda d: (d / "config.json").rename(d / "sub" / "config.json"),
        ),
        ("a file grown", lambda d: (d / "model.safetensors").write_bytes(b"\x00" * 65)),
    ):
        check(f"B2 {label} changes the manifest", changed(edit) != first)
    link = Path(tempfile.mkdtemp(prefix="ftf0708-bl-"))
    (link / "real.bin").write_bytes(b"x")
    (link / "model.safetensors").symlink_to(link / "real.bin")
    expect(
        "B3 a symbolic link in the base",
        functools.partial(sv.base_manifest_sha256, link),
        "base_modified",
        "base_entry_not_a_regular_file",
    )
    expect(
        "B3b an empty base directory",
        functools.partial(sv.base_manifest_sha256, Path(tempfile.mkdtemp(prefix="ftf0708-be-"))),
        "base_modified",
        "base_directory_empty",
    )


# -- S: on the supervisor's path -----------------------------------------------------------------


def synthetic(steps: tuple[int, ...] = (4, 8)) -> Path:
    return t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0708-syn-")) / "output", steps)


def rewrite_logs(source: Path, edit: Callable[[list[dict[str, Any]]], object]) -> Path:
    for state_file in source.glob("checkpoint-*/trainer_state.json"):
        state = json.loads(state_file.read_text())
        edit(state["log_history"])
        state_file.write_text(json.dumps(state))
    return source


def _append_summary(log: list[dict[str, Any]], *, train_loss: object) -> None:
    log.append({"step": 4, "train_loss": train_loss, "train_runtime": 3.2})


def _pop_field(log: list[dict[str, Any]], *, index: int, key: str) -> None:
    log[index].pop(key)


def _flat_tokens_at_step_6(log: list[dict[str, Any]]) -> None:
    by_step = {r.get("step"): r for r in log if "loss" in r}
    if 6 in by_step:
        by_step[6]["tokens/trainable"] = by_step[5]["tokens/trainable"]


def supervisor_suite() -> None:
    case, compiled, job = t2.compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftf0708-rec-"))
    base = Path(compiled.config["base_model"])
    before = sv.base_manifest_sha256(base)
    receipt = t2.supervise(compiled, job, t3.trainer(synthetic(), out, record))
    expected = sv.training_metrics(receipt.checkpoints[-1].directory, 8)
    check(
        "S1 the receipt carries the trainer's series, one point per step to its global step",
        receipt.metrics == expected[0]
        and [p.step for p in receipt.metrics] == list(range(1, 9))
        and receipt.global_step == 8,
    )
    check("S1b and its eval points", receipt.eval_metrics == expected[1])
    check(
        "S1c the base manifest is the base the trainer was handed",
        receipt.base_manifest_sha256 == before,
    )
    document = json.loads(receipt.publication_path.read_text())
    check(
        "S2 the publication records the base manifest",
        document.get("base_manifest_sha256") == before,
    )
    check(
        "S2b every key FTF-R003-P4's published_state reads is unchanged",
        type(document.get("generation")) is int
        and document.get("training_config_sha256") == compiled.training_config_sha256
        and type(document.get("artifact", {}).get("files")) is list
        and all(
            type(c.get("step")) is int and type(c.get("files")) is list
            for c in document.get("checkpoints", [])
        ),
    )

    def refused(
        label: str, source: Path, code: str, reason: str, *, prefix: str = "", tamper: bool = False
    ) -> None:
        _case, comp, job_dir = t2.compiled_job()
        output = job_dir / "output"
        rec = Path(tempfile.mkdtemp(prefix="ftf0708-r-"))
        base_dir = Path(comp.config["base_model"])
        body = (
            f'if [ "$2" = "-m" ]; then echo tampered >> {base_dir}/config.json; fi\n'
            if tamper
            else ""
        )
        interp = t3.trainer(source, output, rec)
        if body:
            text = Path(interp).read_text()
            Path(interp).write_text(text.replace("#!/bin/bash\n", "#!/bin/bash\n" + body, 1))
        expect(label, lambda: t2.supervise(comp, job_dir, interp), code, reason)
        check(
            f"{label}: output quarantined, nothing published",
            not output.exists()
            and any((job_dir / "quarantine").iterdir())
            and not (job_dir / "publication.json").exists(),
        )

    refused(
        "S3 a trainer that wrote to the base during the run",
        synthetic(),
        "base_modified",
        "base_files_changed_during_the_run",
        tamper=True,
    )
    refused(
        "S4 a step that trained on no supervised token",
        rewrite_logs(
            synthetic(),
            _flat_tokens_at_step_6,
        ),
        "no_supervised_tokens",
        "step_trained_on_no_supervised_token",
    )
    refused(
        "S5 a learning rate logged as infinity",
        rewrite_logs(synthetic(), lambda log: log[2].__setitem__("learning_rate", float("inf"))),
        "non_finite_loss",
        "logged_step_metric_not_finite",
    )
    refused(
        "S6 a log with a gap",
        rewrite_logs(synthetic(), lambda log: log.pop(3)),
        "metrics_series_invalid",
        "training_steps_not_contiguous",
    )
    check(
        "S7 the new codes are ones the supervisor may raise",
        {"base_modified", "metrics_series_invalid", "no_supervised_tokens"}
        <= set(sv.AXOLOTL_RUN_ERROR_CODES),
    )


def main() -> None:
    metrics_suite()
    base_suite()
    supervisor_suite()
    for failure in FAILURES:
        print(failure)
    if FAILURES:
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
