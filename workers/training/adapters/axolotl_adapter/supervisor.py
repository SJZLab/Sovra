"""Axolotl run supervisor (FTF-R003-P2; FINE_TUNING_FACTORY_RELEASE_1.md Sections 16-17, 70 and
Section 78.1 items 5, 7-10).

Refined from the packet path `services/training-worker/trainers/axolotl/supervisor.py` to
`workers/training/adapters/axolotl_adapter/` (Control-plane ruling 1).

`supervise_axolotl_run` runs the pinned Axolotl release on one compiled job (FTF-R003-P1
`CompiledAxolotlInputs`) and returns an `EngineRunReceipt` only when the run really produced a
complete, loadable artifact. In order:

  1. config: the config path is a local absolute file inside `<job>/axolotl/` (a URL or any other
     path is `config_url_refused`); its bytes still hash to the compiled `config_sha256`
     (`config_file_tampered`); the P1 default-deny guard runs again on what is on disk (which also
     pins `datasets` / `test_datasets` to the compiled `train.jsonl` / `validation.jsonl`);
  1a. inputs, immediately before launch: each compiled dataset file still hashes to the sha256
     the compiler recorded (`dataset_file_tampered`); the plugins the release would load are still
     only its pinned built-ins (`plugin_refused`, P1 `check_installed_plugins`); a resume names a
     checkpoint this job published -- the exact path the config names, at the only place this
     supervisor publishes -- unchanged since (`resume_incompatible`,
     `trusted_resume_checkpoint`); the prepared-dataset path (`<job>/prepared`, bound by the
     guard) is absent or empty (`prepared_cache_present`: Axolotl keys that cache on the config
     alone, so a seeded cache would be trained on instead of the verified token files), and it is
     removed again after every launch, with the private TMPDIR, whatever the outcome;
  2. component lock: the installed axolotl matches its `uv.lock` entry (`component_lock_mismatch`,
     FTF-R003-P2 `component_lock.py`), and the receipt carries the lock entry's sha256;
  3. launch: an argument array, never a shell -- `<interpreter> -I -m axolotl.cli.train <config>`
     (`-I`: no PYTHON* variables, no user site, no current directory on `sys.path`; the module
     entry, not the `axolotl` click CLI, so no `.env` file is loaded and no accelerate launcher or
     cloud command is involved); an environment built from nothing (no variable of the worker is
     inherited, so no proxy, token or credential): only `PATH`, locale, private `HOME` / cache
     directories under `<job>/run/`, a short private `TMPDIR` (removed after the run), the
     offline and telemetry-off flags (`HF_HUB_OFFLINE`, `HF_DATASETS_OFFLINE`,
     `TRANSFORMERS_OFFLINE`, `AXOLOTL_DO_NOT_TRACK`, `DO_NOT_TRACK`, ...),
     and `CUDA_VISIBLE_DEVICES` (empty for the CPU device); an empty working directory
     `<job>/run/cwd`; a new session (its own process group); stdin closed; output to
     `<job>/run/axolotl.log`; resource limits in the child (no core files, bounded open files);
  4. supervision: the wall-clock limit from the job's budget (`max_wall_clock_seconds`); on expiry
     the whole process group is killed and the run is `time_limit_exceeded`. Whatever the exit,
     the process group is killed afterwards so no child of the trainer outlives it. A child killed
     by a signal is `child_killed`, a non-zero exit `child_failed`: neither ever yields a receipt;
  5. outputs, only after exit 0: every `checkpoint-N` directory must be complete (adapter weights
     and config, optimizer, scheduler, RNG state, trainer state whose `global_step` is N, training
     arguments) -- one incomplete checkpoint is `partial_checkpoint`, no checkpoint at all
     `checkpoint_missing`; every logged loss and gradient norm must be finite (`non_finite_loss`);
     the final adapter must exist (`artifact_missing`);
  6. load-back: a child (`load_check.py`, same environment, same process-group supervision and a
     bounded time) loads the verified base model and the
     produced adapter from local files only and runs the same token ids through both; it must
     exit 0 with finite logits and a non-zero change (`artifact_load_failed` /
     `artifact_not_updated`);
  7. publication: only now are the checkpoint and artifact files hashed and one manifest
     (`<job>/publication.json`, written to a temporary file then renamed) records them.
     A failed run publishes nothing; its output directory is moved to `<job>/quarantine/`.

Leases, heartbeats and spend (Section 70) -- disclosed remainder: the device lease (FTF-0803-P2),
heartbeat and fencing epoch (FTF-0802) and the durable workflow (FTF-0801) are not built. This
supervisor enforces the job's own wall-clock budget and returns measured wall-clock time; it holds
no lease and writes no workflow state. The `EngineRunReceipt` is what those owners will record.

The run is local: `device="cuda"` launches with the GPUs the worker validated (FTF-0705) and is
BLOCKED_EXTERNAL until a GPU worker exists; `device="cpu"` is the explicit tiny CPU proof profile
(`workers/training/training_run.py` decides which a job may use).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

from workers.training.adapters.axolotl_adapter.component_lock import (
    ComponentLockError,
    build_axolotl_lock_entry,
    lock_entry_sha256,
    verify_installed_axolotl_lock,
)
from workers.training.adapters.axolotl_adapter.config_compiler import (
    COMPILE_DIRECTORY,
    OFFLINE_ENVIRONMENT,
    CompiledAxolotlInputs,
    check_axolotl_config,
    check_installed_plugins,
    compile_resume_config,
    same_digest,
)

__all__ = [
    "AXOLOTL_RUN_ERROR_CODES",
    "REQUIRED_CHECKPOINT_FILES",
    "AxolotlRunError",
    "EngineRunReceipt",
    "PublishedFiles",
    "check_preflight_report",
    "child_environment",
    "resume_axolotl_run",
    "supervise_axolotl_run",
    "trusted_resume_checkpoint",
    "verify_run_outputs",
]

STATE_FAILED: Final = "failed"
STATE_BLOCKED: Final = "blocked"
ENTRY_MODULE: Final = "axolotl.cli.train"
LOAD_CHECK: Final = Path(__file__).resolve().with_name("load_check.py")
PREFLIGHT: Final = Path(__file__).resolve().with_name("preflight_step.py")
IGNORE_INDEX: Final = -100
LOAD_CHECK_SECONDS: Final = 600
MAX_OPEN_FILES: Final = 4096

AXOLOTL_RUN_ERROR_CODES: Final = (
    "artifact_load_failed",
    "artifact_missing",
    "artifact_not_updated",
    "checkpoint_missing",
    "child_failed",
    "child_killed",
    "component_lock_mismatch",
    "config_file_tampered",
    "config_url_refused",
    "dataset_file_tampered",
    "device_invalid",
    "non_finite_loss",
    "output_directory_exists",
    "partial_checkpoint",
    "preflight_failed",
    "prepared_cache_present",
    "resume_incompatible",
    "time_limit_exceeded",
)

REQUIRED_CHECKPOINT_FILES: Final = (
    "adapter_config.json",
    "adapter_model.safetensors",
    "optimizer.pt",
    "rng_state.pth",
    "scheduler.pt",
    "trainer_state.json",
    "training_args.bin",
)
REQUIRED_ARTIFACT_FILES: Final = ("adapter_config.json", "adapter_model.safetensors")
# trainer_state log keys that must be finite numbers wherever they are logged
_LOGGED_VALUES: Final = frozenset({"loss", "grad_norm", "eval_loss"})
# device -> CUDA_VISIBLE_DEVICES for the child
_VISIBLE_DEVICES: Final = MappingProxyType({"cpu": "", "cuda": "0"})
_CHECKPOINT = re.compile(r"checkpoint-([1-9][0-9]{0,9})")


class AxolotlRunError(Exception):
    """A typed refusal or failure. `reason` is static; no log line or value appears in it."""

    def __init__(self, code: str, reason: str, *, state: str = STATE_FAILED) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = state


def _fail(code: str, reason: str) -> AxolotlRunError:
    return AxolotlRunError(code, reason)


@dataclass(frozen=True)
class PublishedFiles:
    """One published directory: each file's name, size and sha256, and the manifest's sha256."""

    directory: Path
    files: tuple[tuple[str, int, str], ...]
    manifest_sha256: str
    step: int | None = None


@dataclass(frozen=True)
class EngineRunReceipt:
    status: Literal["completed"]
    training_config_sha256: str
    config_sha256: str
    component_lock_sha256: str
    dependency_tuple: Mapping[str, str]
    device: str
    exit_code: int
    wall_clock_seconds: float
    global_step: int
    final_loss: float
    artifact: PublishedFiles
    checkpoints: tuple[PublishedFiles, ...]
    max_logit_delta: float
    publication_path: Path
    publication_sha256: str
    publication_generation: int
    preflight_loss: float
    adapter_gradient_norms: Mapping[str, float]
    resumed_from_step: int | None


# -- the child's environment ---------------------------------------------------------------------


def child_environment(
    run_directory: Path, *, interpreter: str, device: str, temporary: Path
) -> dict[str, str]:
    """The trainer's whole environment, built from nothing (nothing of the worker is inherited).
    `temporary` is a short private directory: the trainer's dataset workers bind AF_UNIX sockets
    under TMPDIR, whose path must stay under the 108-byte socket path limit."""
    home = run_directory / "home"
    environment = {
        "PATH": f"{Path(interpreter).parent}:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "HF_HOME": str(home / "hf"),
        "HF_DATASETS_CACHE": str(home / "hf" / "datasets"),
        "TRITON_CACHE_DIR": str(home / "triton"),
        "MPLCONFIGDIR": str(home / "mpl"),
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "CUDA_VISIBLE_DEVICES": _VISIBLE_DEVICES[device],
        **OFFLINE_ENVIRONMENT,
    }
    return environment


def _limit_child() -> None:  # pragma: no cover - runs in the child between fork and exec
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (MAX_OPEN_FILES, MAX_OPEN_FILES))


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run_child(
    argv: Sequence[str],
    *,
    environment: Mapping[str, str],
    cwd: Path,
    log_path: Path,
    seconds: float,
) -> tuple[int, float]:
    started = time.monotonic()
    with open(log_path, "ab") as log:
        process = subprocess.Popen(  # noqa: S603  # argument array, no shell
            list(argv),
            cwd=cwd,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
            preexec_fn=_limit_child,  # noqa: PLW1509  # single-threaded worker; limits only
        )
        try:
            code = process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            process.wait()
            raise _fail("time_limit_exceeded", "run_exceeded_its_wall_clock_budget") from None
        finally:
            _kill_group(process)  # nothing the child started outlives it
    return code, time.monotonic() - started


# -- outputs -------------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _publish(directory: Path, step: int | None) -> PublishedFiles:
    files = tuple(
        (path.name, path.stat().st_size, _sha256_file(path))
        for path in sorted(directory.iterdir())
        if path.is_file()
    )
    manifest = json.dumps([list(f) for f in files], separators=(",", ":")).encode("ascii")
    return PublishedFiles(
        directory=directory,
        files=files,
        manifest_sha256=hashlib.sha256(manifest).hexdigest(),
        step=step,
    )


def _trainer_state(checkpoint: Path) -> dict[str, Any]:
    try:
        state = json.loads((checkpoint / "trainer_state.json").read_text("utf-8"))
    except (OSError, ValueError):
        raise _fail("partial_checkpoint", "trainer_state_unreadable") from None
    if type(state) is not dict:
        raise _fail("partial_checkpoint", "trainer_state_unreadable")
    return state


def verify_run_outputs(output_directory: Path) -> tuple[list[tuple[int, Path]], int, float]:
    """Checks a finished run's output directory; returns the checkpoints (step, path), the last
    global step and the last logged training loss. Raises `AxolotlRunError` on anything partial."""
    checkpoints: list[tuple[int, Path]] = []
    for entry in sorted(output_directory.iterdir()):
        if not entry.name.startswith("checkpoint"):
            continue
        match = _CHECKPOINT.fullmatch(entry.name)
        if match is None or not entry.is_dir():
            raise _fail("partial_checkpoint", "unexpected_checkpoint_entry")
        for name in REQUIRED_CHECKPOINT_FILES:
            if not (entry / name).is_file() or (entry / name).stat().st_size == 0:
                raise _fail("partial_checkpoint", "checkpoint_file_missing")
        state = _trainer_state(entry)
        recorded = state.get("global_step")
        if type(recorded) is not int or recorded != int(match.group(1)):
            raise _fail("partial_checkpoint", "checkpoint_step_differs_from_trainer_state")
        checkpoints.append((int(match.group(1)), entry))
    if not checkpoints:
        raise _fail("checkpoint_missing", "run_saved_no_checkpoint")
    checkpoints.sort()
    last_step, last = checkpoints[-1]
    losses: list[float] = []
    for record in _trainer_state(last).get("log_history", []):
        if type(record) is not dict:
            raise _fail("partial_checkpoint", "trainer_state_log_malformed")
        for key in _LOGGED_VALUES.intersection(record):
            value = record[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise _fail("non_finite_loss", "logged_loss_or_gradient_not_finite")
        if "loss" in record:
            losses.append(float(record["loss"]))
    if not losses:
        raise _fail("non_finite_loss", "run_logged_no_training_loss")
    for name in REQUIRED_ARTIFACT_FILES:
        if not (output_directory / name).is_file():
            raise _fail("artifact_missing", "final_adapter_not_saved")
    return checkpoints, last_step, losses[-1]


def _load_back(
    *,
    interpreter: str,
    base_directory: Path,
    output_directory: Path,
    ids: Sequence[int],
    environment: Mapping[str, str],
    run_directory: Path,
) -> float:
    ids_file = run_directory / "load_check_ids.json"
    ids_file.write_text(json.dumps(list(ids)), "ascii")
    report = run_directory / "load_check.log"
    # A fresh report per check: a verdict left by an earlier check must never be read as this
    # one's (a child that exits 0 and prints nothing is a failed load-back, not a passed one).
    report.unlink(missing_ok=True)
    argv = [interpreter, "-I", str(LOAD_CHECK), str(base_directory), str(output_directory)]
    argv.append(str(ids_file))
    try:
        code, _seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=report,
            seconds=LOAD_CHECK_SECONDS,
        )
    except AxolotlRunError:
        raise _fail("artifact_load_failed", "load_check_timed_out") from None
    result: object = None
    for line in reversed(report.read_text("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                result = None
            break
    if code != 0 or type(result) is not dict or result.get("loaded") is not True:
        raise _fail("artifact_load_failed", "produced_adapter_did_not_load")
    delta = result.get("max_logit_delta")
    if result.get("finite") is not True or type(delta) is not float or not math.isfinite(delta):
        raise _fail("artifact_load_failed", "adapted_logits_not_finite")
    if delta <= 0.0 or type(result.get("adapter_tensors")) is not int:
        raise _fail("artifact_not_updated", "adapter_does_not_change_outputs")
    return delta


# -- the in-trainer preflight (FTF-R003-P3) ------------------------------------------------------


def _rows(path: Path) -> list[str]:
    """The compiled split's rows as canonical `[input_ids, labels]` strings, sorted."""
    rows = []
    for line in path.read_text("ascii").splitlines():
        row = json.loads(line)
        rows.append(json.dumps([row["input_ids"], row["labels"]], separators=(",", ":")))
    return sorted(rows)


def _preflight_refused(reason: str) -> AxolotlRunError:
    return _fail("preflight_failed", reason)


def _check_batch(batch: object, known: frozenset[str]) -> None:
    if type(batch) is not dict:
        raise _preflight_refused("trainer_batch_missing")
    columns: list[list[Any]] = []
    for key in ("input_ids", "labels", "attention_mask"):
        column = batch.get(key)
        if type(column) is not list:
            raise _preflight_refused("trainer_batch_malformed")
        columns.append(column)
    if len({len(column) for column in columns}) != 1 or not columns[0]:
        raise _preflight_refused("trainer_batch_malformed")
    for ids, labels, mask in zip(*columns, strict=True):
        length = sum(mask)
        row = json.dumps([ids[:length], labels[:length]], separators=(",", ":"))
        if row not in known or set(labels[length:]) - {IGNORE_INDEX}:
            raise _preflight_refused("trainer_batch_is_not_the_compiled_rows")


def check_preflight_report(
    report: object, compiled_rows: Sequence[str]
) -> tuple[float, dict[str, float]]:
    """Judges the preflight child's report (`preflight_step.py`): the trainer's dataset rows are
    exactly the compiled rows (FTF-0707 tensors, -100 exactly where the assistant mask is 0),
    every row keeps a supervised token, the first collated batch is made of those rows with no
    label on padding, the loss is finite, every LoRA weight trains with a finite gradient (every
    `lora_B` one non-zero; `lora_A` is exactly zero on the first step because `lora_B` starts at
    zero) and no base parameter trains or gets a gradient. Returns the loss and the adapter
    gradient norms; anything else is `preflight_failed`."""
    if type(report) is not dict:
        raise _preflight_refused("preflight_report_missing")
    rows = report.get("train_rows")
    if type(rows) is not list or not rows:
        raise _preflight_refused("trainer_has_no_rows")
    trainer_rows = sorted(json.dumps(row, separators=(",", ":")) for row in rows)
    if trainer_rows != list(compiled_rows):
        raise _preflight_refused("trainer_rows_differ_from_compiled_rows")
    for _ids, labels in rows:
        if not set(labels) - {IGNORE_INDEX}:
            raise _preflight_refused("trainer_row_has_no_supervised_token")
    _check_batch(report.get("batch"), frozenset(trainer_rows))
    loss = report.get("loss")
    if type(loss) is not float or not math.isfinite(loss):
        raise _preflight_refused("preflight_loss_not_finite")
    parameters = report.get("parameters")
    if type(parameters) is not dict:
        raise _preflight_refused("preflight_parameters_missing")
    gradients: dict[str, float] = {}
    for name, facts in sorted(parameters.items()):
        if type(facts) is not dict:
            raise _preflight_refused("preflight_parameters_missing")
        norm = facts.get("grad_norm")
        trains = facts.get("requires_grad") is True
        if ".lora_A." not in name and ".lora_B." not in name:
            if trains or norm is not None:
                raise _preflight_refused("base_parameter_is_trained")
            continue
        if not trains or type(norm) is not float or not math.isfinite(norm):
            raise _preflight_refused("adapter_parameter_without_finite_gradient")
        if ".lora_B." in name and norm <= 0.0:
            raise _preflight_refused("adapter_gradient_is_zero")
        gradients[name] = norm
    if not gradients:
        raise _preflight_refused("no_adapter_parameter")
    return loss, gradients


def _preflight(
    *,
    interpreter: str,
    compiled: CompiledAxolotlInputs,
    environment: Mapping[str, str],
    run_directory: Path,
    job_directory: Path,
    seconds: float,
) -> tuple[float, dict[str, float]]:
    """Runs `preflight_step.py` (same environment, same process-group supervision) on the
    compiled config, with its output and prepared-dataset cache in a scratch directory removed
    afterwards, and judges its report."""
    scratch = job_directory / "preflight"
    shutil.rmtree(scratch, ignore_errors=True)
    report_path = run_directory / "preflight.log"
    # A fresh report per preflight: an earlier verdict must never be read as this one's.
    report_path.unlink(missing_ok=True)
    argv = [interpreter, "-I", str(PREFLIGHT), str(compiled.config_path), str(scratch)]
    try:
        code, _seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=report_path,
            seconds=seconds,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if code != 0:
        raise _preflight_refused("preflight_child_failed")
    report: object = None
    for line in reversed(report_path.read_text("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                report = None
            break
    return check_preflight_report(report, _rows(compiled.datasets[0].path))


def trusted_resume_checkpoint(
    job_directory: Path, checkpoint: Path, training_config_sha256: str
) -> Path:
    """`checkpoint` -- the exact path the resume config names -- is a checkpoint this supervisor
    published for this job (`<job>/output/checkpoint-N`, the only place it publishes), unchanged
    since: its files re-hash to the published manifest, and it was trained under the same
    resolved config. Anything else is `resume_incompatible` (Section 17: never a silent
    restart)."""
    match = _CHECKPOINT.fullmatch(checkpoint.name)
    if match is None or checkpoint.parent != job_directory / "output":
        raise _fail("resume_incompatible", "checkpoint_is_not_a_published_location")
    step = int(match.group(1))
    try:
        document = json.loads((job_directory / "publication.json").read_text("ascii"))
    except (OSError, ValueError):
        raise _fail("resume_incompatible", "no_published_checkpoint") from None
    if type(document) is not dict or not same_digest(
        document.get("training_config_sha256"), training_config_sha256
    ):
        raise _fail("resume_incompatible", "checkpoint_from_another_training_config")
    entries = [
        c for c in document.get("checkpoints", []) if type(c) is dict and c.get("step") == step
    ]
    if len(entries) != 1:
        raise _fail("resume_incompatible", "checkpoint_not_published")
    if not checkpoint.is_dir():
        raise _fail("resume_incompatible", "published_checkpoint_missing")
    current = _publish(checkpoint, step)
    # Every file's name, size and sha256 as published (the manifest hash is a function of these).
    if [list(f) for f in current.files] != entries[0].get("files"):
        raise _fail("resume_incompatible", "checkpoint_changed_since_publication")
    return checkpoint


def _check_inputs(compiled: CompiledAxolotlInputs, config: Mapping[str, Any], job: Path) -> None:
    """Immediately before launch: the compiled dataset files are the ones the config names and
    still hash to what the compiler recorded; no plugin outside the pinned built-ins is
    installed; a resume names a trusted checkpoint of this job."""
    named = [entry["path"] for key in ("datasets", "test_datasets") for entry in config[key]]
    if named != [str(file.path) for file in compiled.datasets]:
        raise _fail("dataset_file_tampered", "config_names_other_dataset_files")
    for file in compiled.datasets:
        try:
            digest = _sha256_file(file.path)
        except OSError:
            raise _fail("dataset_file_tampered", "dataset_file_unreadable") from None
        if not hmac.compare_digest(digest, file.sha256):
            raise _fail("dataset_file_tampered", "dataset_file_differs_from_compiled_hash")
    check_installed_plugins()
    prepared = Path(config["dataset_prepared_path"])
    if prepared.exists() and (not prepared.is_dir() or any(prepared.iterdir())):
        # Axolotl keys its prepared-dataset cache on the config alone: a cache present before
        # launch would be trained on instead of the verified token files.
        raise _fail("prepared_cache_present", "prepared_dataset_path_not_empty")
    if "resume_from_checkpoint" in config:
        trusted_resume_checkpoint(
            job, Path(config["resume_from_checkpoint"]), compiled.training_config_sha256
        )


def _quarantine(job_directory: Path, output_directory: Path) -> None:
    if output_directory.exists():
        target = job_directory / "quarantine"
        target.mkdir(mode=0o700, exist_ok=True)
        output_directory.rename(target / f"output-{time.time_ns()}")


# -- the entry point -----------------------------------------------------------------------------


def supervise_axolotl_run(
    compiled: CompiledAxolotlInputs,
    *,
    job_directory: Path,
    device: str,
    wall_clock_seconds: float,
    interpreter: str = sys.executable,
    lock_path: Path | None = None,
) -> EngineRunReceipt:
    """Runs the pinned Axolotl release on one compiled job; see the module docstring."""
    if device not in _VISIBLE_DEVICES:
        raise _fail("device_invalid", "device_must_be_cpu_or_cuda")
    config_text = str(compiled.config_path)
    inputs = job_directory / COMPILE_DIRECTORY
    if (
        "://" in config_text
        or not compiled.config_path.is_absolute()
        or compiled.config_path.parent != inputs
        or not compiled.config_path.is_file()
    ):
        raise _fail("config_url_refused", "config_is_not_the_compiled_local_file")
    raw = compiled.config_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != compiled.config_sha256:
        raise _fail("config_file_tampered", "config_file_differs_from_compiled_hash")
    try:
        config = json.loads(raw)
        check_axolotl_config(config, job_directory)
    except ValueError:
        raise _fail("config_file_tampered", "config_file_not_json") from None
    try:
        lock_sha256 = lock_entry_sha256(
            build_axolotl_lock_entry(verify_installed_axolotl_lock(lock_path))
        )
    except ComponentLockError:
        raise AxolotlRunError(
            "component_lock_mismatch", "installed_axolotl_differs_from_lock", state=STATE_BLOCKED
        ) from None
    _check_inputs(compiled, config, job_directory)

    output_directory = Path(config["output_dir"])
    if "resume_from_checkpoint" not in config and output_directory.exists():
        raise _fail("output_directory_exists", "fresh_run_into_existing_output")
    run_directory = job_directory / "run"
    for sub in ("cwd", "home"):
        (run_directory / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="sovra-axl-"))
    environment = child_environment(
        run_directory, interpreter=interpreter, device=device, temporary=temporary
    )
    argv = [interpreter, "-I", "-m", ENTRY_MODULE, str(compiled.config_path)]
    try:
        return _launch_and_publish(
            compiled,
            config,
            argv=argv,
            job_directory=job_directory,
            run_directory=run_directory,
            output_directory=output_directory,
            environment=environment,
            interpreter=interpreter,
            device=device,
            wall_clock_seconds=wall_clock_seconds,
            lock_sha256=lock_sha256,
        )
    finally:
        # Whatever happened: the private TMPDIR and the prepared-dataset cache never outlive
        # the launch (the cache would be reused by the next launch of the same config).
        shutil.rmtree(temporary, ignore_errors=True)
        shutil.rmtree(Path(config["dataset_prepared_path"]), ignore_errors=True)


def _launch_and_publish(
    compiled: CompiledAxolotlInputs,
    config: Mapping[str, Any],
    *,
    argv: Sequence[str],
    job_directory: Path,
    run_directory: Path,
    output_directory: Path,
    environment: Mapping[str, str],
    interpreter: str,
    device: str,
    wall_clock_seconds: float,
    lock_sha256: str,
) -> EngineRunReceipt:
    deadline = time.monotonic() + wall_clock_seconds
    # Before the trainer: the trainer's own tensors and gradients (nothing is launched or
    # quarantined when they are refused).
    preflight_loss, gradients = _preflight(
        interpreter=interpreter,
        compiled=compiled,
        environment=environment,
        run_directory=run_directory,
        job_directory=job_directory,
        seconds=wall_clock_seconds,
    )
    resumed_from: int | None = None
    generation = 1
    if "resume_from_checkpoint" in config:
        # `_check_inputs` already trusted this checkpoint and the publication naming it.
        resumed_from = int(Path(config["resume_from_checkpoint"]).name.split("-")[1])
        previous = json.loads((job_directory / "publication.json").read_text("ascii"))
        generation = int(previous["generation"]) + 1
    try:
        code, seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=run_directory / "axolotl.log",
            seconds=max(deadline - time.monotonic(), 0.0),
        )
        if code < 0:
            raise _fail("child_killed", "trainer_was_killed_by_a_signal")
        if code != 0:
            raise _fail("child_failed", "trainer_exited_non_zero")
        if not output_directory.is_dir():
            raise _fail("artifact_missing", "trainer_wrote_no_output")
        checkpoints, step, loss = verify_run_outputs(output_directory)
        first_row = compiled.datasets[0].path.read_text("ascii").splitlines()[0]
        delta = _load_back(
            interpreter=interpreter,
            base_directory=Path(config["base_model"]),
            output_directory=output_directory,
            ids=json.loads(first_row)["input_ids"],
            environment=environment,
            run_directory=run_directory,
        )
    except BaseException as exc:
        _quarantine(job_directory, output_directory)
        if isinstance(exc, OSError):
            raise _fail("artifact_missing", "run_output_unreadable") from None
        raise

    artifact = _publish(output_directory, None)
    published = tuple(_publish(path, n) for n, path in checkpoints)
    document = {
        "generation": generation,
        "resumed_from_step": resumed_from,
        "training_config_sha256": compiled.training_config_sha256,
        "config_sha256": compiled.config_sha256,
        "component_lock_sha256": lock_sha256,
        "artifact": {"manifest_sha256": artifact.manifest_sha256, "files": artifact.files},
        "checkpoints": [
            {"step": c.step, "manifest_sha256": c.manifest_sha256, "files": c.files}
            for c in published
        ],
    }
    body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    publication = job_directory / "publication.json"
    staging = job_directory / "publication.json.tmp"
    with open(staging, "wb") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(staging, publication)
    return EngineRunReceipt(
        status="completed",
        training_config_sha256=compiled.training_config_sha256,
        config_sha256=compiled.config_sha256,
        component_lock_sha256=lock_sha256,
        dependency_tuple=MappingProxyType(dict(compiled.dependency_tuple)),
        device=device,
        exit_code=code,
        wall_clock_seconds=seconds,
        global_step=step,
        final_loss=loss,
        artifact=artifact,
        checkpoints=published,
        max_logit_delta=delta,
        publication_path=publication,
        publication_sha256=hashlib.sha256(body).hexdigest(),
        publication_generation=generation,
        preflight_loss=preflight_loss,
        adapter_gradient_norms=MappingProxyType(gradients),
        resumed_from_step=resumed_from,
    )


def resume_axolotl_run(
    compiled: CompiledAxolotlInputs,
    *,
    job_directory: Path,
    step: int,
    device: str,
    wall_clock_seconds: float,
    interpreter: str = sys.executable,
    lock_path: Path | None = None,
) -> EngineRunReceipt:
    """Resumes a compiled job from its own published `checkpoint-<step>` (Section 17: exact resume
    under the same locked configuration): the checkpoint is trusted first
    (`trusted_resume_checkpoint`), then the same config plus `resume_from_checkpoint` is compiled
    and validated by the installed release, then supervised like any run (where the checkpoint
    is trusted again immediately before launch). The trainer restores the adapter, optimizer,
    scheduler and RNG state from the checkpoint; the publication's generation advances."""
    checkpoint = job_directory / "output" / f"checkpoint-{step}"
    trusted_resume_checkpoint(job_directory, checkpoint, compiled.training_config_sha256)
    resumed = compile_resume_config(compiled, job_directory=job_directory, checkpoint=checkpoint)
    return supervise_axolotl_run(
        resumed,
        job_directory=job_directory,
        device=device,
        wall_clock_seconds=wall_clock_seconds,
        interpreter=interpreter,
        lock_path=lock_path,
    )
