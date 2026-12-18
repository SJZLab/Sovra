"""A run's numeric metrics while it runs and when it ends (FTF-0711-P2; `training_run_metrics`,
migrations 0065 and 0067).

One `MetricsIngest` serves one `training-job run` invocation: one attempt (`attempt_id`, a fresh
uuid) of one publication generation, under the lease the run holds, at its holder and fencing
epoch.

- While the trainer runs (`watching()`, a thread inside the lease's beating window), every
  `poll_seconds` it reads each `<job>/output/checkpoint-N` it has not reported yet through
  FTF-0708-P1's strict parser (`training_metrics(checkpoint, N)`: the trainer's own log_history,
  numbers only, steps 1..N contiguous and finite). A checkpoint whose `trainer_state.json` cannot
  be read yet -- the trainer is still writing it -- is skipped and read again at the next poll;
  nothing is ever guessed. Only points not reported before are written.
- When the run COMPLETED, `finish(receipt)` -- called before the beater stops, so the lease is
  still beating (the end-of-run write cannot lose a race with its own expiry) -- writes the
  receipt's remaining steps and evaluations, the preflight peak memory and the attempt's `end`
  row (step = the last global step), all in one write.
- A refusal (`stale_epoch`, `lease_not_active`, `attempt_complete`, ...), a database or
  transport fault (`metrics_store_unavailable`: an OperationalError or InterfaceError of the
  driver or an OSError, its class logged, never its content) or any other
  error (`metrics_internal_error`) stops the attempt's reporting; it is reported as `metrics`
  (REFUSED / FAILED, typed, content-free) and never changes the run's status, exit code or
  receipt. A run that FAILED keeps what it reported
  (PARTIAL: that attempt's progress, never the generation's result).
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import InterfaceError, OperationalError

from workers.training import worker_heartbeat as wh
from workers.training.adapters.axolotl_adapter.supervisor import (
    AxolotlRunError,
    EngineRunReceipt,
    training_metrics,
)

__all__ = ["CPU_DEVICE_INDEX", "JOIN_SECONDS", "MetricsIngest", "metric_points"]

# Device index of the CPU child's peak resident set (`run_metrics_store.CPU_DEVICE_INDEX`).
CPU_DEVICE_INDEX: Final = -1
# How long `watching()` waits for an in-flight poll to end (each store call is itself bounded by
# the store's 5 s statement timeout); past it the attempt reports `metrics_ingest_stuck`.
JOIN_SECONDS: Final = 30.0
_LOG: Final = logging.getLogger(__name__)
_CHECKPOINT: Final = re.compile(r"checkpoint-([1-9][0-9]{0,8})")

TrainPoint = tuple[int, float, float, float, float, int]
EvalPoint = tuple[int, float]
MemoryPoint = tuple[int, int]


def metric_points(
    receipt: EngineRunReceipt,
) -> tuple[list[TrainPoint], list[EvalPoint], list[MemoryPoint]]:
    """The receipt's numbers only, as the trainer logged them and FTF-0708-P1's strict parser
    accepted them (`training_metrics`): every value is an int or a float, never text."""
    train = [
        (p.step, p.epoch, p.loss, p.learning_rate, p.grad_norm, p.trainable_tokens)
        for p in receipt.metrics
    ]
    evals = [(p.step, p.eval_loss) for p in receipt.eval_metrics]
    peaks = receipt.preflight_memory.peak_bytes
    device = receipt.preflight_memory.device
    if device == "cuda":
        # per qualified GPU, in the order of the receipt's GPU indices
        memory = [(index, peak) for index, peak in zip(receipt.gpu_indices, peaks, strict=True)]
    elif device == "cpu":
        memory = [(CPU_DEVICE_INDEX, peak) for peak in peaks]
    else:
        # exactly "cuda" or "cpu": any other spelling is never guessed into a device index
        raise ValueError("preflight_memory_device_unknown")
    return train, evals, memory


class MetricsIngest:
    def __init__(
        self,
        store: Any,
        *,
        lease_id: uuid.UUID,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        holder_ref: str,
        fencing_epoch: int,
        publication_generation: int,
        output_directory: Path,
        poll_seconds: float,
        attempt_id: uuid.UUID | None = None,
        read_checkpoint: Callable[[Path, int], tuple[Sequence[Any], Sequence[Any]]] = (
            training_metrics
        ),
    ) -> None:
        self._store = store
        self._ids = {
            "project_id": project_id,
            "job_id": job_id,
            "holder_ref": holder_ref,
            "fencing_epoch": fencing_epoch,
            "publication_generation": publication_generation,
        }
        self._lease_id = lease_id
        self.attempt_id = attempt_id or uuid.uuid4()
        self.publication_generation = publication_generation
        self._output = output_directory
        self._poll_seconds = poll_seconds
        self._read = read_checkpoint
        self._lock = threading.Lock()
        self.last_step = 0
        self.eval_steps: set[int] = set()
        self.points = 0
        self.writes = 0
        self.stopped: dict[str, Any] | None = None

    # -- writing ----------------------------------------------------------------------------
    def _write(
        self,
        train: Sequence[TrainPoint],
        evals: Sequence[EvalPoint],
        memory: Sequence[MemoryPoint] = (),
        end_step: int | None = None,
    ) -> None:
        """Writes the points not reported before (all or none); a refusal or a fault stops the
        attempt's reporting."""
        new_train = [p for p in train if p[0] > self.last_step]
        new_evals = [e for e in evals if e[0] not in self.eval_steps]
        if self.stopped is not None:
            return
        if not new_train and not new_evals and not memory and end_step is None:
            return
        try:
            written = self._store.record_run_metrics(
                self._lease_id,
                **self._ids,
                attempt_id=self.attempt_id,
                train=new_train,
                evals=new_evals,
                memory=list(memory),
                end_step=end_step,
            )
        except wh.HeartbeatRefused as refused:
            self.stopped = {"status": "REFUSED", "code": f"metrics_{refused.code}"}
            return
        except (OperationalError, InterfaceError, OSError) as fault:
            # A9: the database or the connection to it (an operational or interface error of the
            # driver, or the socket) -- the class only, never its content. Any other database
            # error (a ProgrammingError, an IntegrityError such as a foreign key) is a defect of
            # this worker or its schema, never an outage: it falls through to
            # metrics_internal_error below (FTF-0711-P2 certification, P2-A1).
            _LOG.warning("run metrics store unavailable: %s", type(fault).__name__)
            self.stopped = {"status": "FAILED", "code": "metrics_store_unavailable"}
            return
        except Exception as fault:  # noqa: BLE001 -- reported, never a changed run status
            # Not a store outage: a defect in this worker, named as one.
            _LOG.error("run metrics write failed: %s", type(fault).__name__)
            self.stopped = {"status": "FAILED", "code": "metrics_internal_error"}
            return
        if new_train:
            self.last_step = max(p[0] for p in new_train)
        self.eval_steps.update(e[0] for e in new_evals)
        self.points += int(written)
        self.writes += 1

    def poll(self) -> None:
        """One pass over the published checkpoints not reported yet, in step order."""
        with self._lock:
            if self.stopped is not None or not self._output.is_dir():
                return
            steps = []
            for entry in self._output.iterdir():
                found = _CHECKPOINT.fullmatch(entry.name)
                if found and entry.is_dir() and not entry.is_symlink():
                    steps.append((int(found.group(1)), entry))
            for step, path in sorted(steps):
                if step <= self.last_step:
                    continue
                if (path / "trainer_state.json").is_symlink():
                    # The trainer writes a regular file: a link could point at another job's
                    # numbers. Never followed; the run's own content check refuses it at the end.
                    continue
                try:
                    points, evals = self._read(path, step)
                except AxolotlRunError:
                    # still being written (or not a whole log yet): read again next poll
                    continue
                except Exception as fault:  # noqa: BLE001 -- reported, never a changed run status
                    _LOG.error("run metrics read failed: %s", type(fault).__name__)
                    self.stopped = {"status": "FAILED", "code": "metrics_internal_error"}
                    return
                self._write(
                    [
                        (p.step, p.epoch, p.loss, p.learning_rate, p.grad_norm, p.trainable_tokens)
                        for p in points
                    ],
                    [(e.step, e.eval_loss) for e in evals],
                )
                if self.stopped is not None:
                    return

    @contextlib.contextmanager
    def watching(self) -> Iterator[MetricsIngest]:
        """Polls in a thread while the block runs (the trainer); stops it, bounded, after."""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(self._poll_seconds):
                self.poll()

        thread = threading.Thread(target=loop, name="run-metrics-ingest", daemon=True)
        thread.start()
        try:
            yield self
        finally:
            stop.set()
            thread.join(JOIN_SECONDS)
            if thread.is_alive() and self.stopped is None:
                self.stopped = {"status": "FAILED", "code": "metrics_ingest_stuck"}

    # -- the attempt's end ------------------------------------------------------------------
    def finish(self, receipt: EngineRunReceipt) -> dict[str, Any]:
        """The COMPLETED run's last write: its remaining steps and evaluations, the preflight
        peak memory and the attempt's `end` row. Call it inside the beating window."""
        with self._lock:
            if receipt.publication_generation != self.publication_generation:
                # The run published another generation than the one reported under: never an
                # end row for a generation this attempt did not produce.
                if self.stopped is None:
                    self.stopped = {"status": "FAILED", "code": "metrics_generation_mismatch"}
            else:
                try:
                    train, evals, memory = metric_points(receipt)
                except ValueError:
                    if self.stopped is None:
                        self.stopped = {"status": "FAILED", "code": "metrics_series_invalid"}
                else:
                    self._write(train, evals, memory, end_step=receipt.global_step)
            if self.stopped is not None:
                return {**self.stopped, **self._progress()}
            return {"status": "RECORDED", **self._progress()}

    def partial(self) -> dict[str, Any] | None:
        """What a run that did not complete reported: its progress (PARTIAL), or why it stopped;
        None when it reported nothing."""
        if self.stopped is not None:
            return {**self.stopped, **self._progress()}
        if self.points == 0:
            return None
        return {"status": "PARTIAL", **self._progress()}

    def _progress(self) -> dict[str, Any]:
        return {
            "points": self.points,
            "publication_generation": self.publication_generation,
            "attempt_id": str(self.attempt_id),
        }
