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
     and `CUDA_VISIBLE_DEVICES` (exactly the FTF-0705-qualified GPU indices; empty for the CPU
     device); an empty working directory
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
  5a. metrics (FTF-0708-P1): the trainer's own per-step series from the last checkpoint's
     `log_history` (`training_metrics`): one record per step 1..global_step with a finite loss,
     gradient norm, learning rate and epoch and a supervised-token count that rises every step,
     or `metrics_series_invalid` / `non_finite_loss` / `no_supervised_tokens`; it is on the receipt;
  6a. frozen base (FTF-0708-P1): the base directory's manifest (`base_manifest_sha256`) taken
     before anything ran must be unchanged after load-back (`base_modified` otherwise); the
     manifest is on the receipt and in the publication. (During training the checkpoints' content
     check already holds optimizer state for exactly the adapter tensors: no base parameter
     trained.)
  7. publication: only now are the checkpoint and artifact files hashed and one manifest
     (`<job>/publication.json`, written to a temporary file then renamed) records them.
     FTF-0713-P1: the publication also carries the checkpoint hash manifest (`manifest`, built
     by `checkpoint_manifest.build_manifest` from the files as published; its sha256 is the
     receipt's `manifest_sha256`), which judges each checkpoint's full-resume eligibility; a
     held-out input role is refused (`held_out_data_refused`) and nothing is published. A
     symbolic link in the output or a checkpoint is never published (`partial_checkpoint`): the
     manifest lists regular files only. Before a resume, `trusted_resume_checkpoint` also
     requires that manifest to judge the checkpoint full-resume eligible
     (`checkpoint_manifest.resume_eligibility`, else `resume_incompatible`).
     A failed run publishes nothing; its output directory is moved to `<job>/quarantine/`.

Leases, heartbeats and spend (Section 70) -- disclosed remainder: the device lease (FTF-0803-P2),
heartbeat and fencing epoch (FTF-0802) and the durable workflow (FTF-0801) are not built. This
supervisor enforces the job's own wall-clock budget and returns measured wall-clock time; it holds
no lease and writes no workflow state. The `EngineRunReceipt` is what those owners will record.

The run is local: `device="cuda"` launches with exactly the GPUs the worker validated (FTF-0705),
and only after a probe child in the trainer's own environment observed those GPUs
(`device_probe.py`; a CPU fallback or another card is `gpu_unavailable`, blocked); it is
BLOCKED_EXTERNAL until a GPU worker exists; `device="cpu"` is the explicit tiny CPU proof profile
(`workers/training/training_job_prepare.py` decides which a job may use).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import resource
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol, cast

from workers.training.adapters.axolotl_adapter.checkpoint_manifest import (
    ManifestError,
    build_manifest,
    resume_eligibility,
)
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
from workers.training.auto_config_rule_table import RULE_TABLE
from workers.training.process_identity import identity_of
from workers.training.template_quantization_fingerprint import (
    FingerprintUnavailable,
    same_fingerprint,
)
from workers.training.worker_heartbeat import RUN_HEARTBEAT, RUN_TRAINER_RECORD

__all__ = [
    "AXOLOTL_RUN_ERROR_CODES",
    "REQUIRED_CHECKPOINT_FILES",
    "AxolotlRunError",
    "EngineRunReceipt",
    "PublishedFiles",
    "PublishedState",
    "QualifiedGpu",
    "check_checkpoint_facts",
    "check_preflight_memory",
    "check_preflight_report",
    "check_quantization_facts",
    "qualified_headroom_bytes",
    "PreflightMemory",
    "child_environment",
    "published_state",
    "require_compiled_base",
    "resume_axolotl_run",
    "supervise_axolotl_run",
    "trusted_resume_checkpoint",
    "verify_run_outputs",
    "wait_beating",
    "Waitable",
    "training_metrics",
    "base_manifest_sha256",
    "MetricPoint",
    "EvalPoint",
]

STATE_FAILED: Final = "failed"
STATE_BLOCKED: Final = "blocked"
ENTRY_MODULE: Final = "axolotl.cli.train"
LOAD_CHECK: Final = Path(__file__).resolve().with_name("load_check.py")
PREFLIGHT: Final = Path(__file__).resolve().with_name("preflight_step.py")
CHECKPOINT_CHECK: Final = Path(__file__).resolve().with_name("checkpoint_check.py")
CHECKPOINT_CHECK_SECONDS: Final = 600
# rng_state.pth keys the trainer restores on CPU (a CUDA run adds "cuda")
_RNG_KEYS: Final = frozenset({"python", "numpy", "cpu"})
IGNORE_INDEX: Final = -100
LOAD_CHECK_SECONDS: Final = 600
DEVICE_PROBE: Final = Path(__file__).resolve().with_name("device_probe.py")
DEVICE_PROBE_SECONDS: Final = 120
# The observed total memory of a visible GPU may differ from FTF-0705's reading (driver-reserved
# memory, MiB rounding) by at most this fraction; a different card is far outside it.
GPU_MEMORY_TOLERANCE: Final = 0.1
MAX_OPEN_FILES: Final = 4096
# FTF-0802-F1: every child runs under the parent-death guard (`trainer_guard.py`); the guard must
# report `ready` within this many seconds, and stops its group with this grace when its parent
# dies.
TRAINER_GUARD: Final = Path(__file__).resolve().with_name("trainer_guard.py")
GUARD_READY_SECONDS: Final = 30.0
GUARD_GRACE_SECONDS: Final = 10.0

AXOLOTL_RUN_ERROR_CODES: Final = (
    "artifact_load_failed",
    "artifact_missing",
    "artifact_not_updated",
    "base_modified",
    "checkpoint_missing",
    "child_failed",
    "child_killed",
    "component_lock_mismatch",
    "config_file_tampered",
    "config_url_refused",
    "dataset_file_tampered",
    "device_invalid",
    "gpu_unavailable",
    "held_out_data_refused",
    "lease_lost",
    "metrics_series_invalid",
    "no_supervised_tokens",
    "non_finite_loss",
    "output_directory_exists",
    "partial_checkpoint",
    "preflight_failed",
    "preflight_memory_exceeded",
    "prepared_cache_present",
    "qlora_not_quantized",
    "resume_incompatible",
    "time_limit_exceeded",
    "trainer_guard_unavailable",
    "trainer_identity_unrecorded",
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
# device -> whether it runs on the qualified GPUs
_ON_GPU: Final = MappingProxyType({"cpu": False, "cuda": True})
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
class QualifiedGpu:
    """One GPU FTF-0705 qualified for the job: its host index, name and total memory."""

    index: int
    name: str
    memory_total_bytes: int


@dataclass(frozen=True)
class PreflightMemory:
    """FTF-0710-P1: the preflight step's peak memory as the child measured it."""

    device: Literal["cpu", "cuda"]
    peak_bytes: tuple[int, ...]


@dataclass(frozen=True)
class MetricPoint:
    """One optimizer step as the trainer logged it (`trainer_state.json` `log_history`)."""

    step: int
    epoch: float
    loss: float
    grad_norm: float
    learning_rate: float
    # supervised (label != -100) tokens trained on so far; it rises on every step
    trainable_tokens: int


@dataclass(frozen=True)
class EvalPoint:
    step: int
    eval_loss: float


@dataclass(frozen=True)
class EngineRunReceipt:
    status: Literal["completed"]
    training_config_sha256: str
    config_sha256: str
    component_lock_sha256: str
    dependency_tuple: Mapping[str, str]
    device: str
    gpu_indices: tuple[int, ...]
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
    # FTF-0710-P1: the preflight step's peak memory ("cuda": per qualified GPU, in their order;
    # "cpu": the child's peak resident set), judged before launch
    preflight_memory: PreflightMemory
    # FTF-0708-P1: the trainer's own per-step series (every step 1..global_step, as it logged it)
    metrics: tuple[MetricPoint, ...]
    eval_metrics: tuple[EvalPoint, ...]
    # FTF-0708-P1: the base model directory's file manifest, identical before launch and after
    # the run (`base_modified` otherwise)
    base_manifest_sha256: str
    # FTF-0713-P1: the publication's checkpoint hash manifest (its own canonical sha256)
    manifest_sha256: str


# -- the child's environment ---------------------------------------------------------------------


def child_environment(
    run_directory: Path, *, interpreter: str, gpu_indices: Sequence[int], temporary: Path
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
        # Exactly the qualified GPUs, by host index; none at all for the CPU device. The
        # indices are nvidia-smi's (PCI bus order): CUDA must number devices the same way, not
        # by its default fastest-first order.
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        "CUDA_VISIBLE_DEVICES": ",".join(str(index) for index in gpu_indices),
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


def _lease_lost() -> AxolotlRunError:
    return _fail("lease_lost", "the_worker_no_longer_holds_its_lease")


def _reraise_lease_lost(error: AxolotlRunError) -> None:
    """FTF-0711-F1: a child's wait ends `lease_lost` when the worker's lease is gone (a refused or
    unconfirmed beat). That is the run's true cause, whatever the child was checking, so it is
    raised as is, never relabelled as the check's own failure (`artifact_load_failed`,
    `gpu_unavailable`, `partial_checkpoint`)."""
    if error.code == "lease_lost":
        raise error


def _beat_until(beat: Callable[[], bool], lease_deadline: float) -> bool:
    """One beat in its own thread, waited for at most until the lease deadline: a beat that hangs
    (a stalled database) is a lost lease at the deadline, never a trainer kept running past it."""
    outcome: list[bool] = []
    thread = threading.Thread(target=lambda: outcome.append(beat()), daemon=True)
    thread.start()
    thread.join(max(0.0, lease_deadline - time.monotonic()))
    return outcome == [True]


class Waitable(Protocol):
    """What `wait_beating` waits on: a trainer child, or `training-job prepare`'s work."""

    def wait(self, timeout: float | None = None) -> int: ...


def _wait(process: Waitable, seconds: float, started: float) -> int:
    """The trainer's exit code. With FTF-0802's heartbeat set (`worker_heartbeat.beating`), the
    wait wakes every beat period to beat, and never sleeps past the worker's lease deadline; a
    lost lease (refused, unconfirmed, or a beat still running at the deadline) ends the run
    `lease_lost` (the caller kills the whole process group). The wall-clock budget is the same
    either way."""
    hook = RUN_HEARTBEAT.get()
    if hook is None:
        return process.wait(timeout=seconds)
    beat, period, lease_deadline = hook
    deadline = started + seconds
    last_beat: float | None = None
    while True:
        now = time.monotonic()
        lease_end = lease_deadline()
        if now >= lease_end:
            raise _lease_lost()
        # Beat every period, but at the latest half a period BEFORE the lease deadline (so the
        # smallest setting, expiry = 2 x interval, never wakes exactly at it); after a missed beat
        # retry no sooner than a quarter period later, and never sleep past either deadline.
        wake = min(now + period, lease_end - period / 2)
        if last_beat is not None:
            wake = max(wake, last_beat + period / 4)
        wake = min(wake, lease_end, deadline)
        try:
            return process.wait(timeout=max(0.0, wake - now))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise  # the wait ran into the wall-clock budget
            if time.monotonic() >= lease_deadline():
                raise _lease_lost() from None
            last_beat = time.monotonic()
            if not _beat_until(beat, lease_deadline()):
                raise _lease_lost() from None


# The one beat schedule, for whoever holds a lease while it works (`training-job prepare`).
wait_beating = _wait


def _guard_ready(status: int) -> bool:
    """True once the guard wrote `ready` on its status pipe within GUARD_READY_SECONDS."""
    received = b""
    until = time.monotonic() + GUARD_READY_SECONDS
    while time.monotonic() < until:
        readable, _, _ = select.select([status], [], [], max(0.0, until - time.monotonic()))
        if not readable:
            break
        chunk = os.read(status, 16)
        if not chunk:
            break
        received += chunk
        if received == b"ready":
            return True
    return False


def _start_guarded(process: subprocess.Popen[bytes], status: int, go: int) -> None:
    """Hold the trainer until its group is guarded and, under a lease, its identity recorded."""
    if not _guard_ready(status):
        raise _fail("trainer_guard_unavailable", "the_trainer_cannot_run_under_its_guard")
    record = RUN_TRAINER_RECORD.get()
    if record is not None:
        identity = identity_of(process.pid)
        if identity is None:
            raise _fail("trainer_identity_unrecorded", "the_trainer_identity_is_unreadable")
        try:
            record(identity)
        except Exception:  # noqa: BLE001 -- an unrecorded trainer never starts
            raise _fail(
                "trainer_identity_unrecorded", "the_trainer_identity_was_not_recorded"
            ) from None
    os.write(go, b"g")


def _run_child(
    argv: Sequence[str],
    *,
    environment: Mapping[str, str],
    cwd: Path,
    log_path: Path,
    seconds: float,
) -> tuple[int, float]:
    started = time.monotonic()
    status_r, status_w = os.pipe()
    go_r, go_w = os.pipe()
    guarded = [
        sys.executable,
        "-I",
        str(TRAINER_GUARD),
        str(status_w),
        str(go_r),
        str(GUARD_GRACE_SECONDS),
        "--",
        *argv,
    ]
    with open(log_path, "ab") as log:
        try:
            process = subprocess.Popen(  # noqa: S603  # argument array, no shell
                guarded,
                cwd=cwd,
                env=dict(environment),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                pass_fds=(status_w, go_r),
                start_new_session=True,
                preexec_fn=_limit_child,  # noqa: PLW1509  # single-threaded worker; limits only
            )
        finally:
            os.close(status_w)
            os.close(go_r)
        try:
            try:
                _start_guarded(process, status_r, go_w)
            finally:
                os.close(status_r)
                os.close(go_w)
            code = _wait(process, seconds, started)
        except AxolotlRunError:
            _kill_group(process)
            process.wait()
            raise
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


def _has_symbolic_link(directory: Path) -> bool:
    return directory.is_symlink() or any(path.is_symlink() for path in directory.iterdir())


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


# -- the trainer's own metrics and the frozen base (FTF-0708-P1) ---------------------------------

# keys of a training step's `log_history` record (the pinned Axolotl logs every step: logging_steps
# is 1) and the cumulative supervised-token count its callback adds to it
_STEP_KEYS: Final = ("epoch", "loss", "grad_norm", "learning_rate")
_STEP_KEY_SET: Final = frozenset(_STEP_KEYS)
_TRAINABLE_TOKENS: Final = "tokens/trainable"


def _metrics_invalid(reason: str) -> AxolotlRunError:
    return _fail("metrics_series_invalid", reason)


def _finite_number(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except OverflowError:  # an integer too large for a float is not a finite metric
        return None
    return number if math.isfinite(number) else None


def training_metrics(
    checkpoint: Path, last_step: int
) -> tuple[tuple[MetricPoint, ...], tuple[EvalPoint, ...]]:
    """The trainer's own per-step series from `<checkpoint>/trainer_state.json` (`log_history`),
    never a value this worker computes: exactly one training record per optimizer step 1..
    `last_step` in order (`metrics_series_invalid` for a gap, a duplicate, a step past the end or a
    missing field), each with a finite loss, gradient norm, learning rate and a non-decreasing
    epoch (`non_finite_loss`), and a supervised-token count that rises on every step
    (`no_supervised_tokens`: a step whose batch had every label masked trained on nothing). The
    evaluation records (step, finite `eval_loss`) are returned beside them."""
    history = _trainer_state(checkpoint).get("log_history")
    if type(history) is not list:
        raise _metrics_invalid("log_history_missing")
    points: list[MetricPoint] = []
    evals: list[EvalPoint] = []
    for record in history:
        if type(record) is not dict:
            raise _fail("partial_checkpoint", "trainer_state_log_malformed")
        step = record.get("step")
        if type(step) is not int or not 0 <= step <= last_step:
            raise _metrics_invalid("record_step_invalid")
        if "loss" not in record:
            if "eval_loss" not in record:
                # A run summary (train_runtime, train_loss, ...) is not a metric of a step, but a
                # loss it reports must be finite too: never a silently skipped non-finite row.
                for key, value in record.items():
                    if "loss" in key and _finite_number(value) is None:
                        raise _fail("non_finite_loss", "logged_summary_loss_not_finite")
                continue
            eval_loss = _finite_number(record["eval_loss"])
            if eval_loss is None:
                raise _fail("non_finite_loss", "logged_eval_loss_not_finite")
            evals.append(EvalPoint(step=step, eval_loss=eval_loss))
            continue
        values = [_finite_number(record.get(key)) for key in _STEP_KEYS]
        if not _STEP_KEY_SET.issubset(record):
            raise _metrics_invalid("step_metric_missing")
        epoch, loss, grad_norm, learning_rate = values
        if epoch is None or loss is None or grad_norm is None or learning_rate is None:
            raise _fail("non_finite_loss", "logged_step_metric_not_finite")
        tokens = record.get(_TRAINABLE_TOKENS)
        if type(tokens) is not int:
            raise _metrics_invalid("trainable_tokens_missing")
        previous = points[-1] if points else None
        if step != (previous.step + 1 if previous else 1):
            raise _metrics_invalid("training_steps_not_contiguous")
        if previous is not None and epoch < previous.epoch:
            raise _metrics_invalid("epoch_went_backwards")
        if tokens <= (previous.trainable_tokens if previous else 0):
            raise _fail("no_supervised_tokens", "step_trained_on_no_supervised_token")
        points.append(MetricPoint(step, epoch, loss, grad_norm, learning_rate, tokens))
    if not points or points[-1].step != last_step:
        raise _metrics_invalid("training_steps_not_contiguous")
    if [e.step for e in evals] != sorted(e.step for e in evals):
        raise _metrics_invalid("eval_steps_out_of_order")
    return tuple(points), tuple(evals)


def base_manifest_sha256(base_directory: Path) -> str:
    """The sha256 of the base model directory's manifest: every file (recursively, by relative
    path in sorted order) with its size and sha256. A symbolic link or anything but a regular file
    or directory is `base_modified` (the verified base is plain files only)."""
    entries = []
    for path in sorted(base_directory.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise _fail("base_modified", "base_entry_not_a_regular_file")
        if path.is_file():
            relative = path.relative_to(base_directory).as_posix()
            entries.append([relative, path.stat().st_size, _sha256_file(path)])
    if not entries:
        raise _fail("base_modified", "base_directory_empty")
    body = json.dumps(entries, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def require_compiled_base(config: Mapping[str, Any], expected: str | None) -> None:
    """FTF-R003-P4-F1: the base on disk at launch is the base the compile recorded (verified by
    FTF-0706 at prepare), or `base_modified` before anything starts. `None`: nothing recorded to
    hold it to (the caller decides whether that is allowed)."""
    if expected is None:
        return
    if not same_digest(expected, base_manifest_sha256(Path(config["base_model"]))):
        raise _fail("base_modified", "base_differs_from_the_compiled_base")


def require_same_fingerprint(config: Mapping[str, Any], recorded: str, revision: str) -> None:
    """FTF-H014-P2: the template and quantization fingerprint recomputed from this config and its
    base on disk is the one `prepare` recorded, or BLOCKED `template_or_quantization_changed`
    before anything starts; unreadable inputs are BLOCKED `fingerprint_unavailable`."""
    try:
        same = same_fingerprint(recorded, config, Path(config["base_model"]), revision)
    except FingerprintUnavailable as refused:
        raise AxolotlRunError(refused.code, refused.reason, state=STATE_BLOCKED) from None
    if not same:
        raise AxolotlRunError(
            "template_or_quantization_changed",
            "fingerprint_differs_from_the_prepared_job",
            state=STATE_BLOCKED,
        )


def _remaining(deadline: float, cap: float) -> float:
    """Seconds a bounded phase may take: its own cap, but never past the job's wall-clock deadline
    (a phase started with nothing left times out at once, with its own typed code)."""
    return min(cap, deadline - time.monotonic())


def _load_back(
    *,
    deadline: float,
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
            seconds=_remaining(deadline, LOAD_CHECK_SECONDS),
        )
    except AxolotlRunError as error:
        _reraise_lease_lost(error)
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


def _gpu_unavailable(reason: str) -> AxolotlRunError:
    return AxolotlRunError("gpu_unavailable", reason, state=STATE_BLOCKED)


def _observe_devices(
    *,
    interpreter: str,
    gpus: Sequence[QualifiedGpu],
    environment: Mapping[str, str],
    run_directory: Path,
) -> None:
    """Before a GPU launch: a probe child in the trainer's exact environment must see exactly the
    qualified GPUs (same count, order, names, and total memory within the tolerance). Anything
    else -- CUDA unavailable (a silent CPU fallback), another card, a missing or extra device, a
    probe that fails or prints no verdict -- is `gpu_unavailable` (blocked), never a launch."""
    report = run_directory / "device_probe.log"
    report.unlink(missing_ok=True)  # never read an earlier probe's verdict as this one's
    try:
        code, _seconds = _run_child(
            [interpreter, "-I", str(DEVICE_PROBE)],
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=report,
            seconds=DEVICE_PROBE_SECONDS,
        )
    except AxolotlRunError as error:
        _reraise_lease_lost(error)
        raise _gpu_unavailable("device_probe_timed_out") from None
    result: Any = None
    for line in reversed(report.read_text("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                result = None
            break
    if code != 0 or type(result) is not dict:
        raise _gpu_unavailable("device_probe_gave_no_verdict")
    if result.get("cuda_available") is not True:
        raise _gpu_unavailable("trainer_environment_has_no_cuda_device")
    seen = result.get("devices")
    if type(seen) is not list or len(seen) != len(gpus):
        raise _gpu_unavailable("trainer_environment_sees_other_gpus")
    for observed, qualified in zip(seen, gpus, strict=True):
        memory = observed.get("total_memory") if type(observed) is dict else None
        if (
            type(memory) is not int
            or observed.get("name") != qualified.name
            or abs(memory - qualified.memory_total_bytes)
            > qualified.memory_total_bytes * GPU_MEMORY_TOLERANCE
        ):
            raise _gpu_unavailable("trainer_environment_sees_other_gpus")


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


def _check_batch(batch: object, known: frozenset[tuple[tuple[int, ...], tuple[int, ...]]]) -> None:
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
        row = (tuple(ids[:length]), tuple(labels[:length]))
        if row not in known or set(labels[length:]) - {IGNORE_INDEX}:
            raise _preflight_refused("trainer_batch_is_not_the_compiled_rows")


def check_preflight_report(
    report: object, compiled_rows: Sequence[str]
) -> tuple[float, dict[str, float]]:
    """Judges the preflight child's report (`preflight_step.py`): the trainer's dataset rows are
    exactly the compiled rows (FTF-0707 tensors, -100 exactly where the assistant mask is 0; the
    compiler refuses a row without a supervised token, `token_mask_missing`, so an unsupervised
    trainer row differs from them), the first collated batch is made of those rows with no
    label on padding, the loss is finite, every LoRA weight trains with a finite gradient (every
    `lora_B` one non-zero; `lora_A` is exactly zero on the first step because `lora_B` starts at
    zero), every module with an A factor has its B factor and none has only one, and there is a
    frozen base whose parameters neither train nor get a gradient. Returns the loss and the adapter
    gradient norms; anything else is `preflight_failed`."""
    if type(report) is not dict:
        raise _preflight_refused("preflight_report_missing")
    rows = report.get("train_rows")
    if type(rows) is not list or not rows:
        raise _preflight_refused("trainer_has_no_rows")
    trainer_rows = sorted(json.dumps(row, separators=(",", ":")) for row in rows)
    if trainer_rows != list(compiled_rows):
        raise _preflight_refused("trainer_rows_differ_from_compiled_rows")
    _check_batch(report.get("batch"), frozenset((tuple(i), tuple(lab)) for i, lab in rows))
    loss = report.get("loss")
    if type(loss) is not float or not math.isfinite(loss):
        raise _preflight_refused("preflight_loss_not_finite")
    parameters = report.get("parameters")
    if type(parameters) is not dict:
        raise _preflight_refused("preflight_parameters_missing")
    gradients: dict[str, float] = {}
    frozen = 0
    for name, facts in sorted(parameters.items()):
        if type(facts) is not dict:
            raise _preflight_refused("preflight_parameters_missing")
        norm = facts.get("grad_norm")
        trains = facts.get("requires_grad") is True
        if ".lora_A." not in name and ".lora_B." not in name:
            if trains or norm is not None:
                raise _preflight_refused("base_parameter_is_trained")
            frozen += 1
            continue
        if not trains or type(norm) is not float or not math.isfinite(norm):
            raise _preflight_refused("adapter_parameter_without_finite_gradient")
        if ".lora_B." in name and norm <= 0.0:
            raise _preflight_refused("adapter_gradient_is_zero")
        gradients[name] = norm
    if not gradients:
        raise _preflight_refused("no_adapter_parameter")
    # every module adapts with one A and one B factor (a missing lora_B is never trained): the
    # modules with an A factor are exactly the modules with a B factor
    if {n.replace(".lora_A.", ".") for n in gradients if ".lora_A." in n} != {
        n.replace(".lora_B.", ".") for n in gradients if ".lora_B." in n
    }:
        raise _preflight_refused("adapter_factors_unpaired")
    if frozen == 0:
        raise _preflight_refused("no_frozen_base_parameter")
    return loss, gradients


# What a LoRA base layer is when nothing quantized it, and what the pinned bitsandbytes makes of it
# when Axolotl loads the model 4-bit (`BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type=
# "nf4", bnb_4bit_compute_dtype=<torch_dtype>)`, axolotl 0.21.1 `loaders/model.py`).
FULL_PRECISION_LAYER: Final = "torch.nn.modules.linear.Linear"
FOUR_BIT_LAYER: Final = "bitsandbytes.nn.modules.Linear4bit"
FOUR_BIT_QUANT_TYPE: Final = "nf4"
_TORCH_DTYPE: Final = MappingProxyType({"bf16": "torch.bfloat16", "fp16": "torch.float16"})


def _not_quantized(reason: str) -> AxolotlRunError:
    return _fail("qlora_not_quantized", reason)


def check_quantization_facts(
    report: Mapping[str, Any], gradients: Mapping[str, float], config: Mapping[str, Any]
) -> None:
    """Judges the preflight child's `quantization` facts (FTF-0709-P1) against the compiled config:
    they name exactly the modules the adapter trains (the modules of the `lora_A` gradients
    `check_preflight_report` returned). For a 4-bit config (`load_in_4bit`, QLoRA) every one of
    them must adapt a bitsandbytes `Linear4bit` whose weight holds NF4 on the GPU and which
    computed in the configured dtype -- anything else (a plain `Linear`, another quantization, a
    weight on the CPU, a full-precision compute dtype) is the silent full-precision fallback and is
    `qlora_not_quantized`. For a full-precision config (LoRA) every one must adapt a plain `Linear`
    with no quantization (`preflight_failed`)."""
    facts = report.get("quantization")
    modules = {name.split(".lora_A.")[0] for name in gradients if ".lora_A." in name}
    if type(facts) is not dict or set(facts) != modules:
        raise _preflight_refused("quantization_facts_missing")
    four_bit = config.get("load_in_4bit") is True
    # the one dtype a 4-bit layer may compute in (none when the config names neither 16-bit dtype)
    expected: tuple[str, ...] = ()
    if config.get("bf16") is True:
        expected = (_TORCH_DTYPE["bf16"],)
    elif config.get("fp16") is True:
        expected = (_TORCH_DTYPE["fp16"],)
    for name in sorted(modules):
        layer = facts[name]
        if type(layer) is not dict:
            raise _preflight_refused("quantization_facts_missing")
        if not four_bit:
            if (
                layer.get("base_class") != FULL_PRECISION_LAYER
                or layer.get("quant_type") is not None
            ):
                raise _preflight_refused("lora_base_layer_not_full_precision")
            continue
        if layer.get("base_class") != FOUR_BIT_LAYER:
            raise _not_quantized("base_layer_is_not_4bit")
        if layer.get("quant_type") != FOUR_BIT_QUANT_TYPE:
            raise _not_quantized("weight_not_nf4_quantized")
        if layer.get("weight_device") != "cuda":
            raise _not_quantized("quantized_weight_not_on_gpu")
        if layer.get("compute_dtype") not in expected:
            raise _not_quantized("compute_dtype_differs_from_config")


def qualified_headroom_bytes(gpu: QualifiedGpu) -> int:
    """FTF-0710-P1: what a job may use of one qualified GPU -- the AUTO rule table's
    `memory.usable_percent` of its total memory (FTF-0705's recorded figure), the same share the
    configuration was planned against."""
    return gpu.memory_total_bytes * int(RULE_TABLE["memory"]["usable_percent"]) // 100


def check_preflight_memory(
    report: Mapping[str, Any], gpus: Sequence[QualifiedGpu]
) -> PreflightMemory:
    """Judges the preflight child's `memory` (FTF-0710-P1). It must name the device the run uses
    ("cuda" with one positive peak per qualified GPU, in their order; "cpu" with one positive
    peak resident set) -- anything else, or no figure at all, is `preflight_failed`, never
    "ready". On a GPU run, a peak above a device's qualified headroom is
    `preflight_memory_exceeded`: the trainer is never launched. A CPU run is recorded, not
    judged (there is no qualified GPU memory to judge it against)."""
    memory = report.get("memory")
    if type(memory) is not dict or set(memory) != {"device", "peak_bytes"}:
        raise _preflight_refused("preflight_memory_missing")
    device, peaks = memory["device"], memory["peak_bytes"]
    if (device,) != (("cuda" if gpus else "cpu"),):
        raise _preflight_refused("preflight_memory_device_mismatch")
    if (
        type(peaks) is not list
        or len(peaks) != max(len(gpus), 1)
        or not all(type(peak) is int and peak > 0 for peak in peaks)
    ):
        raise _preflight_refused("preflight_memory_malformed")
    for index, gpu in enumerate(gpus):
        if peaks[index] > qualified_headroom_bytes(gpu):
            raise _fail("preflight_memory_exceeded", "peak_memory_exceeds_qualified_headroom")
    return PreflightMemory(device=device, peak_bytes=tuple(peaks))


def _preflight(
    *,
    interpreter: str,
    compiled: CompiledAxolotlInputs,
    environment: Mapping[str, str],
    run_directory: Path,
    job_directory: Path,
    seconds: float,
    gpus: Sequence[QualifiedGpu],
) -> tuple[float, dict[str, float], PreflightMemory]:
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
    loss, gradients = check_preflight_report(report, _rows(compiled.datasets[0].path))
    # `check_preflight_report` refused anything but an object
    check_quantization_facts(cast(dict[str, Any], report), gradients, compiled.config)
    memory = check_preflight_memory(cast(dict[str, Any], report), gpus)
    return loss, gradients, memory


# -- checkpoint contents (FTF-R003-P3) -----------------------------------------------------------


def _content_refused(code: str, reason: str) -> AxolotlRunError:
    return _fail(code, f"checkpoint_content_invalid_{reason}")


def check_checkpoint_facts(facts: object, step: int, *, code: str) -> None:
    """Judges one checkpoint's content facts (`checkpoint_check.py`) for `checkpoint-<step>`: every
    file a resume restores loaded; the trainer state, optimizer and scheduler are all at `step`;
    the adapter is a LoRA of the configured rank whose every tensor is finite (an A and a B
    factor for each module); the optimizer holds finite state for exactly the parameters its groups
    name, one per adapter tensor; the RNG state carries the generators the trainer restores.
    Anything else raises `code` (`partial_checkpoint` at publication, `resume_incompatible`
    before a resume)."""
    if type(facts) is not dict or "error" in facts:
        raise _content_refused(code, "file_unreadable")
    if facts.get("trainer_step") != step or type(facts.get("trainer_step")) is not int:
        raise _content_refused(code, "trainer_state_step")
    rank = facts.get("rank")
    adapter = facts.get("adapter")
    if facts.get("peft_type") != "LORA" or type(rank) is not int or type(adapter) is not dict:
        raise _content_refused(code, "adapter")
    factors = {"lora_A": 0, "lora_B": 0}
    for name, tensor in adapter.items():
        kind = "lora_A" if ".lora_A." in name else "lora_B" if ".lora_B." in name else None
        shape = tensor.get("shape") if type(tensor) is dict else None
        if kind is None or type(shape) is not list or len(shape) != 2:
            raise _content_refused(code, "adapter")
        if shape[0 if kind == "lora_A" else 1] != rank or tensor.get("finite") is not True:
            raise _content_refused(code, "adapter")
        factors[kind] += 1
    if factors["lora_A"] == 0 or factors["lora_A"] != factors["lora_B"]:
        raise _content_refused(code, "adapter")
    optimizer = facts.get("optimizer")
    if type(optimizer) is not dict:
        raise _content_refused(code, "optimizer")
    ids = optimizer.get("param_ids")
    if ids != optimizer.get("state_ids") or type(ids) is not list or len(ids) != len(adapter):
        raise _content_refused(code, "optimizer")
    if optimizer.get("steps") != [float(step)] or optimizer.get("finite") is not True:
        raise _content_refused(code, "optimizer")
    epoch = facts.get("scheduler_last_epoch")
    if type(epoch) is not int or epoch != step:
        raise _content_refused(code, "scheduler")
    keys = facts.get("rng_keys")
    if type(keys) is not list or not _RNG_KEYS.issubset(keys):
        raise _content_refused(code, "rng_state")


def _check_checkpoints(
    *,
    deadline: float,
    interpreter: str,
    checkpoints: Sequence[tuple[int, Path]],
    environment: Mapping[str, str],
    run_directory: Path,
    code: str,
) -> None:
    """Runs `checkpoint_check.py` (same environment and supervision, bounded) over `checkpoints`
    and judges every one; a child that fails or gives no verdict is `code` too."""
    report = run_directory / "checkpoint_check.log"
    report.unlink(missing_ok=True)  # never read an earlier check's verdict as this one's
    argv = [interpreter, "-I", str(CHECKPOINT_CHECK), *(str(path) for _step, path in checkpoints)]
    try:
        exit_code, _seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=report,
            seconds=_remaining(deadline, CHECKPOINT_CHECK_SECONDS),
        )
    except AxolotlRunError as error:
        _reraise_lease_lost(error)
        raise _content_refused(code, "check_timed_out") from None
    result: Any = None
    for line in reversed(report.read_text("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                result = None
            break
    verdicts = result.get("checkpoints") if type(result) is dict else None
    if exit_code != 0 or type(verdicts) is not dict:
        raise _content_refused(code, "no_verdict")
    for step, path in checkpoints:
        check_checkpoint_facts(verdicts.get(str(path)), step, code=code)


def trusted_resume_checkpoint(
    job_directory: Path,
    checkpoint: Path,
    training_config_sha256: str,
    *,
    config: Mapping[str, Any],
) -> Path:
    """`checkpoint` -- the exact path the resume config names -- is a checkpoint this supervisor
    published for this job (`<job>/output/checkpoint-N`, the only place it publishes), unchanged
    since: its files re-hash to the published manifest, and it was trained under the same
    resolved config. FTF-0713-P1: none of it is a symbolic link, and the publication's checkpoint
    hash manifest judges it full-resume eligible (`resume_eligibility`). FTF-0713-F1: the base the
    checkpoint was trained on (its manifest's `base_manifest_sha256`) is the base `config` names,
    as it is on disk now. FTF-0713-F2: the dataloader position the manifest recorded for the step
    (seed, sample packing, dataloader workers) is the compiled config's. Anything else is
    `resume_incompatible` (Section 17: never a silent restart)."""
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
    if _has_symbolic_link(checkpoint):
        raise _fail("resume_incompatible", "checkpoint_contains_a_symbolic_link")
    current = _publish(checkpoint, step)
    # Every file's name, size and sha256 as published (the manifest hash is a function of these).
    if [list(f) for f in current.files] != entries[0].get("files"):
        raise _fail("resume_incompatible", "checkpoint_changed_since_publication")
    eligible, reasons = resume_eligibility(document, step)
    if not eligible:
        raise _fail("resume_incompatible", f"not_full_resume_eligible_{reasons[0]}")
    # The manifest is whole and the publication's own here (resume_eligibility).
    manifest = document["manifest"]
    if not same_digest(
        manifest["model"]["base_manifest_sha256"],
        base_manifest_sha256(Path(config["base_model"])),
    ):
        raise _fail("resume_incompatible", "checkpoint_from_another_base")
    (entry,) = (e for e in manifest["checkpoints"] if e["step"] == step)
    position = entry["dataloader_position"]
    if any(
        type(position[key]) is not type(config.get(key)) or position[key] != config.get(key)
        for key in ("seed", "sample_packing", "dataloader_num_workers")
    ):
        raise _fail("resume_incompatible", "dataloader_position_differs_from_compiled_config")
    return checkpoint


@dataclass(frozen=True)
class PublishedState:
    """What a job's publication says about running it again (FTF-R003-P4, for a caller that may
    retry): `complete` when every published file is present and unchanged (nothing to do), else
    `resume_step`, the latest published checkpoint still intact below the published end."""

    generation: int
    complete: bool
    resume_step: int | None


def _intact(directory: Path, step: int | None, files: object) -> bool:
    if directory.is_symlink() or not directory.is_dir():
        return False
    try:
        current = _publish(directory, step)
    except OSError:
        return False
    return [list(f) for f in current.files] == files


def published_state(job_directory: Path, training_config_sha256: str) -> PublishedState | None:
    """The job's publication (`<job>/publication.json`) checked against its output: None when
    nothing was published. A publication of another training config, or one with no published
    checkpoint left intact to resume from, is `resume_incompatible` (Section 17: never a silent
    restart over published work)."""
    path = job_directory / "publication.json"
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text("ascii"))
        generation = int(document["generation"])
        artifact_files = document["artifact"]["files"]
        entries = sorted(
            ((int(c["step"]), c["files"]) for c in document["checkpoints"]), key=lambda e: e[0]
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise _fail("resume_incompatible", "publication_unreadable") from None
    if not same_digest(document.get("training_config_sha256"), training_config_sha256):
        raise _fail("resume_incompatible", "checkpoint_from_another_training_config")
    if not entries:
        raise _fail("resume_incompatible", "no_published_checkpoint")
    output = job_directory / "output"
    intact = [
        step for step, files in entries if _intact(output / f"checkpoint-{step}", step, files)
    ]
    if len(intact) == len(entries) and _intact(output, None, artifact_files):
        return PublishedState(generation=generation, complete=True, resume_step=None)
    below_end = [step for step in intact if step < entries[-1][0]]
    if not below_end:
        raise _fail("resume_incompatible", "no_intact_published_checkpoint_to_resume_from")
    return PublishedState(generation=generation, complete=False, resume_step=below_end[-1])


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
            job,
            Path(config["resume_from_checkpoint"]),
            compiled.training_config_sha256,
            config=compiled.config,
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
    gpus: Sequence[QualifiedGpu] = (),
    compiled_base_sha256: str | None = None,
) -> EngineRunReceipt:
    """Runs the pinned Axolotl release on one compiled job; see the module docstring. `gpus` are
    the GPUs FTF-0705 qualified, required for `device="cuda"` and refused for `device="cpu"`.
    `compiled_base_sha256` (FTF-R003-P4-F1: the base manifest the compile recorded) makes the
    launch-time base equal to it a precondition, checked before any child starts."""
    if device not in _ON_GPU:
        raise _fail("device_invalid", "device_must_be_cpu_or_cuda")
    gpus = tuple(gpus)
    indices = tuple(gpu.index for gpu in gpus)
    if _ON_GPU[device] != bool(gpus) or len(set(indices)) != len(indices):
        raise _fail("device_invalid", "cuda_runs_on_its_qualified_gpus_and_cpu_on_none")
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
    require_compiled_base(config, compiled_base_sha256)

    output_directory = Path(config["output_dir"])
    if "resume_from_checkpoint" not in config and output_directory.exists():
        raise _fail("output_directory_exists", "fresh_run_into_existing_output")
    run_directory = job_directory / "run"
    for sub in ("cwd", "home"):
        (run_directory / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="sovra-axl-"))
    environment = child_environment(
        run_directory, interpreter=interpreter, gpu_indices=indices, temporary=temporary
    )
    argv = [interpreter, "-I", "-m", ENTRY_MODULE, str(compiled.config_path)]
    try:
        if gpus:
            _observe_devices(
                interpreter=interpreter,
                gpus=gpus,
                environment=environment,
                run_directory=run_directory,
            )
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
            gpus=gpus,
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
    gpus: tuple[QualifiedGpu, ...],
    wall_clock_seconds: float,
    lock_sha256: str,
) -> EngineRunReceipt:
    gpu_indices = tuple(gpu.index for gpu in gpus)
    deadline = time.monotonic() + wall_clock_seconds
    resumed_from: int | None = None
    generation = 1
    # FTF-0708-P1: the base the trainer is handed, fixed before anything runs; it must be the same
    # after the run (`base_modified`), so nothing the trainer did changed the frozen base on disk.
    base_directory = Path(config["base_model"])
    base_before = base_manifest_sha256(base_directory)
    if "resume_from_checkpoint" in config:
        # `_check_inputs` already trusted this checkpoint's hashes and the publication naming it;
        # its contents are verified here, before anything is launched.
        resume_path = Path(config["resume_from_checkpoint"])
        resumed_from = int(resume_path.name.split("-")[1])
        _check_checkpoints(
            deadline=deadline,
            interpreter=interpreter,
            checkpoints=[(resumed_from, resume_path)],
            environment=environment,
            run_directory=run_directory,
            code="resume_incompatible",
        )
        previous = json.loads((job_directory / "publication.json").read_text("ascii"))
        generation = int(previous["generation"]) + 1
    # Before the trainer: the trainer's own tensors and gradients (nothing is launched or
    # quarantined when they are refused).
    preflight_loss, gradients, memory = _preflight(
        interpreter=interpreter,
        compiled=compiled,
        environment=environment,
        run_directory=run_directory,
        job_directory=job_directory,
        seconds=deadline - time.monotonic(),
        gpus=gpus,
    )
    try:
        code, seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=run_directory / "axolotl.log",
            seconds=deadline - time.monotonic(),
        )
        if code < 0:
            raise _fail("child_killed", "trainer_was_killed_by_a_signal")
        if code != 0:
            raise _fail("child_failed", "trainer_exited_non_zero")
        if not output_directory.is_dir():
            raise _fail("artifact_missing", "trainer_wrote_no_output")
        checkpoints, step, loss = verify_run_outputs(output_directory)
        if any(_has_symbolic_link(d) for d in (output_directory, *(p for _n, p in checkpoints))):
            raise _fail("partial_checkpoint", "output_contains_a_symbolic_link")
        metrics, eval_metrics = training_metrics(checkpoints[-1][1], step)
        _check_checkpoints(
            deadline=deadline,
            interpreter=interpreter,
            checkpoints=checkpoints,
            environment=environment,
            run_directory=run_directory,
            code="partial_checkpoint",
        )
        first_row = compiled.datasets[0].path.read_text("ascii").splitlines()[0]
        delta = _load_back(
            deadline=deadline,
            interpreter=interpreter,
            base_directory=base_directory,
            output_directory=output_directory,
            ids=json.loads(first_row)["input_ids"],
            environment=environment,
            run_directory=run_directory,
        )
        if not hmac.compare_digest(base_manifest_sha256(base_directory), base_before):
            raise _fail("base_modified", "base_files_changed_during_the_run")
    except BaseException as exc:
        _quarantine(job_directory, output_directory)
        if isinstance(exc, OSError):
            raise _fail("artifact_missing", "run_output_unreadable") from None
        raise

    artifact = _publish(output_directory, None)
    published = tuple(_publish(path, n) for n, path in checkpoints)
    try:
        manifest = build_manifest(
            training_config_sha256=compiled.training_config_sha256,
            config_sha256=compiled.config_sha256,
            component_lock_sha256=lock_sha256,
            dependency_tuple=compiled.dependency_tuple,
            base_manifest_sha256=base_before,
            datasets=compiled.datasets,
            config=compiled.config,
            checkpoints=[(c.step, c.files) for c in published if c.step is not None],
            artifact=artifact.files,
        )
    except ManifestError as exc:
        _quarantine(job_directory, output_directory)
        raise _fail(exc.code, exc.reason) from None
    document = {
        "generation": generation,
        "resumed_from_step": resumed_from,
        "training_config_sha256": compiled.training_config_sha256,
        "config_sha256": compiled.config_sha256,
        "component_lock_sha256": lock_sha256,
        "base_manifest_sha256": base_before,
        "artifact": {"manifest_sha256": artifact.manifest_sha256, "files": artifact.files},
        "checkpoints": [
            {"step": c.step, "manifest_sha256": c.manifest_sha256, "files": c.files}
            for c in published
        ],
        "manifest": dict(manifest.document),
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
        gpu_indices=gpu_indices,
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
        preflight_memory=memory,
        metrics=metrics,
        eval_metrics=eval_metrics,
        base_manifest_sha256=base_before,
        manifest_sha256=manifest.sha256,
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
    gpus: Sequence[QualifiedGpu] = (),
    compiled_base_sha256: str | None = None,
    fingerprint: tuple[str, str] | None = None,
) -> EngineRunReceipt:
    """Resumes a compiled job from its own published `checkpoint-<step>` (Section 17: exact resume
    under the same locked configuration): the checkpoint is trusted first
    (`trusted_resume_checkpoint`), then the same config plus `resume_from_checkpoint` is compiled
    and validated by the installed release, then supervised like any run (where the checkpoint
    is trusted again immediately before launch). The trainer restores the adapter, optimizer,
    scheduler and RNG state from the checkpoint; the publication's generation advances. With
    `fingerprint` (the recorded fingerprint and its tokenizer revision) the resume config is held
    to the prepared job's template and quantization (`template_or_quantization_changed`)."""
    checkpoint = job_directory / "output" / f"checkpoint-{step}"
    # The resumed run's base is the compiled one, checked before the resume config is written.
    require_compiled_base(compiled.config, compiled_base_sha256)
    trusted_resume_checkpoint(
        job_directory, checkpoint, compiled.training_config_sha256, config=compiled.config
    )
    resumed = compile_resume_config(compiled, job_directory=job_directory, checkpoint=checkpoint)
    if fingerprint is not None:
        # FTF-H014-P2: the resume config, as written, still has the prepared job's template and
        # quantization; a resume that would train on another is refused before it launches.
        try:
            require_same_fingerprint(resumed.config, *fingerprint)
        except AxolotlRunError:
            resumed.config_path.unlink(missing_ok=True)
            raise
    return supervise_axolotl_run(
        resumed,
        job_directory=job_directory,
        device=device,
        wall_clock_seconds=wall_clock_seconds,
        interpreter=interpreter,
        lock_path=lock_path,
        gpus=gpus,
        compiled_base_sha256=compiled_base_sha256,
    )
