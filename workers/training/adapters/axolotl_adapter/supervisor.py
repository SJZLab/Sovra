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
  7. publication: only now are the checkpoint and artifact files hashed and one manifest
     (`<job>/publication.json`, written to a temporary file then renamed) records them.
     A failed run publishes nothing; its output directory is moved to `<job>/quarantine/`.

Leases, heartbeats and spend (Section 70) -- disclosed remainder: the device lease (FTF-0803-P2),
heartbeat and fencing epoch (FTF-0802) and the durable workflow (FTF-0801) are not built. This
supervisor enforces the job's own wall-clock budget and returns measured wall-clock time; it holds
no lease and writes no workflow state. The `EngineRunReceipt` is what those owners will record.

The run is local: `device="cuda"` launches with exactly the GPUs the worker validated (FTF-0705),
and only after a probe child in the trainer's own environment observed those GPUs
(`device_probe.py`; a CPU fallback or another card is `gpu_unavailable`, blocked); it is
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
    same_digest,
)
from workers.training.process_identity import identity_of
from workers.training.worker_heartbeat import RUN_HEARTBEAT, RUN_TRAINER_RECORD

__all__ = [
    "AXOLOTL_RUN_ERROR_CODES",
    "REQUIRED_CHECKPOINT_FILES",
    "AxolotlRunError",
    "EngineRunReceipt",
    "PublishedFiles",
    "QualifiedGpu",
    "child_environment",
    "supervise_axolotl_run",
    "trusted_resume_checkpoint",
    "verify_run_outputs",
]

STATE_FAILED: Final = "failed"
STATE_BLOCKED: Final = "blocked"
ENTRY_MODULE: Final = "axolotl.cli.train"
LOAD_CHECK: Final = Path(__file__).resolve().with_name("load_check.py")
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
    "checkpoint_missing",
    "child_failed",
    "child_killed",
    "component_lock_mismatch",
    "config_file_tampered",
    "config_url_refused",
    "dataset_file_tampered",
    "device_invalid",
    "gpu_unavailable",
    "lease_lost",
    "non_finite_loss",
    "output_directory_exists",
    "partial_checkpoint",
    "prepared_cache_present",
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


def _beat_until(beat: Callable[[], bool], lease_deadline: float) -> bool:
    """One beat in its own thread, waited for at most until the lease deadline: a beat that hangs
    (a stalled database) is a lost lease at the deadline, never a trainer kept running past it."""
    outcome: list[bool] = []
    thread = threading.Thread(target=lambda: outcome.append(beat()), daemon=True)
    thread.start()
    thread.join(max(0.0, lease_deadline - time.monotonic()))
    return outcome == [True]


def _wait(process: subprocess.Popen[bytes], seconds: float, started: float) -> int:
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
    except AxolotlRunError:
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
    gpus: Sequence[QualifiedGpu] = (),
) -> EngineRunReceipt:
    """Runs the pinned Axolotl release on one compiled job; see the module docstring. `gpus` are
    the GPUs FTF-0705 qualified, required for `device="cuda"` and refused for `device="cpu"`."""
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
            gpu_indices=indices,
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
    gpu_indices: tuple[int, ...],
    wall_clock_seconds: float,
    lock_sha256: str,
) -> EngineRunReceipt:
    try:
        code, seconds = _run_child(
            argv,
            environment=environment,
            cwd=run_directory / "cwd",
            log_path=run_directory / "axolotl.log",
            seconds=wall_clock_seconds,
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
        "generation": 1,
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
    )
