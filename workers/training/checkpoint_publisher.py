"""In-run checkpoint publication (FTF-0712-P3; FINE_TUNING_FACTORY_RELEASE_1.md Section 17).

`CheckpointPublisher` runs inside `training_job.run_compiled_job`'s beating window, beside the
metrics ingest (`watching()`), and publishes each `output/checkpoint-<N>` the trainer writes:

1. only once its files are stable: the same names, sizes and modification times on two
   consecutive polls (a directory still being written is never published), in step order;
2. only after the FTF-0713 checks pass on it: the content check (`content_check`, the
   supervisor's `checkpoint_check.py` judge, `partial_checkpoint` on refusal) and its manifest
   entry (`entry_for`, `checkpoint_manifest`'s own entry from the files as hashed);
3. `atomic_checkpoints.publish_checkpoint` (manifest v2: the generation and that entry, signed),
   one file at a time through the object store (a file over the cap is
   `checkpoint_shard_too_large`, never silently skipped), then the database pointer
   (`advance_pointer` through `pointer`, compare-and-swap on the previous head).

A directory that changes or disappears while it is published (Axolotl's `save_total_limit` rotates
old checkpoints away) is a failed publication of that step (`checkpoint_changed_during_publish`):
never a crash, never a pointer row. A stable checkpoint that is not a plain directory of plain
files is `checkpoint_not_plain_files`, and any other error while a step is published is
`checkpoint_publish_failed`; either way the next step is still published. No publication starts
once the lease is lost (`lease_lost`), and the pointer is never advanced after it. A failure never
advances the pointer and is reported in the outcome (`outcome()`), which never changes the run's
status: `PUBLISHED` (every stable checkpoint published), `PARTIAL` (some published, one or more
failed), `FAILED` (none published, one or more failed), `NONE` (nothing to publish). Codes are
content-free.

After the trainer exits, its last checkpoints are published by the publisher's own thread while the
run's thread keeps the lease beating (`supervisor.wait_beating`), bounded by `final_seconds`: a
publication still running then is `checkpoint_publisher_stuck` and is abandoned (it advances no
pointer afterwards); a lease lost meanwhile is `lease_lost`. Neither changes the run's status.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from workers.training import atomic_checkpoints as ac
from workers.training.adapters.axolotl_adapter.supervisor import AxolotlRunError, wait_beating
from workers.training.checkpoint_object_store import checkpoint_prefix

__all__ = [
    "CheckpointPublisher",
    "CheckpointsOutcome",
    "CheckpointsUnconfigured",
    "PointerPort",
    "PointerRefused",
    "read_through_pointer",
]

_CHECKPOINT: Final = re.compile(r"checkpoint-([1-9][0-9]{0,8})")
FINAL_SECONDS: Final = 3600.0
DEFAULT_MAX_SHARD_BYTES: Final = 1 << 30

Snapshot = tuple[tuple[str, int, int], ...]
# A checkpoint directory that is not a plain directory of plain files (a subdirectory, a link):
# never published, and reported once it is stable (`checkpoint_not_plain_files`).
_NOT_PLAIN: Final[Snapshot] = (("", -1, -1),)


class _Joined:
    """The publisher thread as `wait_beating` waits on it."""

    def __init__(self, thread: threading.Thread) -> None:
        self._thread = thread

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout)
        if self._thread.is_alive():
            # wait_beating judges its own deadlines; the timeout here is never read
            raise subprocess.TimeoutExpired("checkpoint-publisher", 0.0)
        return 0


@dataclass(frozen=True)
class CheckpointsUnconfigured:
    """Why the run has no checkpoint publishing; `training-job run` is then BLOCKED
    `checkpoint_storage_unconfigured` with this reason, before the lease is read."""

    reason: str


class PointerRefused(Exception):
    """The database refused to advance the pointer; `code` is the store's stable code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PointerPort(Protocol):
    def head_sha256(self) -> str | None: ...

    def advance(
        self,
        *,
        generation: int,
        step: int,
        manifest_prefix: str,
        manifest_sha256: str,
        previous_manifest_sha256: str | None,
    ) -> None: ...


@dataclass(frozen=True)
class CheckpointsOutcome:
    status: str
    last_step: int | None = None
    code: str | None = None
    published: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


class _Failed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _snapshot(directory: Path) -> Snapshot | None:
    """The directory's plain files (name, size, mtime); None when it is gone; `_NOT_PLAIN` when it
    is a link or holds anything but plain files."""
    try:
        if directory.is_symlink():
            return _NOT_PLAIN
        rows = []  # not a directory (or gone): iterdir raises OSError, None
        for entry in directory.iterdir():
            info = entry.lstat()
            if not entry.is_file() or entry.is_symlink():
                return _NOT_PLAIN
            rows.append((entry.name, info.st_size, info.st_mtime_ns))
    except OSError:
        return None
    return tuple(sorted(rows))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _Shards(Mapping[str, bytes]):
    """The checkpoint's files as the protocol's shards, read one at a time when taken; each must
    still be the file that was hashed."""

    def __init__(self, directory: Path, files: Sequence[tuple[str, int, str]], cap: int) -> None:
        self._directory = directory
        self._files = {name: (size, sha) for name, size, sha in files}
        self._cap = cap

    def __getitem__(self, name: str) -> bytes:
        size, sha = self._files[name]
        if size > self._cap:
            raise _Failed("checkpoint_shard_too_large")
        data = (self._directory / name).read_bytes()  # gone: OSError, the step's failure
        if len(data) != size or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), sha):
            raise _Failed("checkpoint_changed_during_publish")
        return data

    def __iter__(self) -> Iterator[str]:
        return iter(self._files)

    def __len__(self) -> int:
        return len(self._files)


def read_through_pointer(
    *,
    store: ac.ObjectStore,
    manifest_prefix: str,
    manifest_sha256: str | None,
    run_id: str,
    min_epoch: int,
    signing_key: bytes,
) -> ac.ResumableCheckpoint:
    """The one way a published checkpoint is read: the manifest the database pointer names, at the
    pointer's prefix, whose bytes must hash to the pointer's sha (binding note 2026-12-09) -- never
    a manifest found by listing, never one without a pointer row (`no_pointer`)."""
    if manifest_sha256 is None:
        raise ac.CheckpointRefused("no_pointer")
    return ac.read_checkpoint(
        store=store,
        prefix=manifest_prefix,
        run_id=run_id,
        min_epoch=min_epoch,
        signing_key=signing_key,
        expected_manifest_sha256=manifest_sha256,
    )


class CheckpointPublisher:
    """Publishes one run's checkpoints; see the module docstring."""

    def __init__(
        self,
        *,
        store: ac.ObjectStore,
        pointer: PointerPort,
        signing_key: bytes,
        organization_id: uuid.UUID,
        job_id: uuid.UUID,
        attempt_id: uuid.UUID,
        generation: int,
        fencing_epoch: int,
        output_directory: Path,
        entry_for: Callable[[int, Sequence[tuple[str, int, str]]], Mapping[str, Any]],
        content_check: Callable[[int, Path], None],
        lease_alive: Callable[[], bool],
        poll_seconds: float,
        max_shard_bytes: int = DEFAULT_MAX_SHARD_BYTES,
        final_seconds: float = FINAL_SECONDS,
    ) -> None:
        self._store = store
        self._pointer = pointer
        self._key = signing_key
        self._org = organization_id
        self._job = job_id
        self._attempt = attempt_id
        self._generation = generation
        self._epoch = fencing_epoch
        self._output = output_directory
        self._entry_for = entry_for
        self._content_check = content_check
        self._lease_alive = lease_alive
        self._poll = poll_seconds
        self._cap = max_shard_bytes
        self._final = final_seconds
        self._lock = threading.Lock()  # one poll at a time
        self._state = threading.Lock()  # the outcome; never held across an upload
        self._abandoned = False
        self._seen: dict[int, Snapshot] = {}
        self._done: set[int] = set()
        self._previous: str | None = None
        self._started = False
        self.last_step: int | None = None
        self.published = 0
        self.failure: str | None = None

    # -- one pass ------------------------------------------------------------------------------
    def poll(self) -> None:
        """Publishes, in step order, every checkpoint that is stable since the previous poll."""
        with self._lock:
            if not self._started:
                try:
                    self._previous = self._pointer.head_sha256()
                except Exception:  # noqa: BLE001 -- an unreadable head publishes nothing
                    self._fail("pointer_unavailable")
                    self._done.update(self._steps())
                    return
                self._started = True
            for step in self._steps():
                if step in self._done:
                    continue
                now = _snapshot(self._output / f"checkpoint-{step}")
                if now is None or not now:
                    self._seen.pop(step, None)
                    continue
                if self._seen.get(step) != now:
                    self._seen[step] = now
                    continue  # stable only once two polls agree
                self._done.add(step)
                if now == _NOT_PLAIN:
                    self._fail("checkpoint_not_plain_files")
                    continue
                if not self._lease_alive():
                    self._fail("lease_lost")
                    continue
                try:
                    self._publish(step, now)
                except _Failed as failed:
                    self._fail(failed.code)
                except OSError:
                    # a file gone while it was hashed or read (rotated away): the step's failure
                    self._fail("checkpoint_changed_during_publish")
                except Exception:  # noqa: BLE001 -- the step's failure, never the thread's end
                    self._fail("checkpoint_publish_failed")

    def _steps(self) -> list[int]:
        try:
            names = [entry.name for entry in self._output.iterdir()]
        except OSError:
            return []
        return sorted(int(m.group(1)) for n in names if (m := _CHECKPOINT.fullmatch(n)))

    def _fail(self, code: str) -> None:
        with self._state:
            if self.failure is None:
                self.failure = code

    def _abandon(self, code: str) -> None:
        with self._state:
            self._abandoned = True
            if self.failure is None:
                self.failure = code

    def _publish(self, step: int, snapshot: Snapshot) -> None:
        directory = self._output / f"checkpoint-{step}"
        try:
            self._content_check(step, directory)
        except Exception as refused:  # noqa: BLE001 -- the judge's refusal is the step's failure
            if _snapshot(directory) != snapshot:
                raise _Failed("checkpoint_changed_during_publish") from None
            raise _Failed(str(getattr(refused, "code", "partial_checkpoint"))) from None
        # a file changed after it was hashed is caught when it is read (`_Shards`) and by the
        # snapshot taken after the upload
        files = tuple((name, size, _sha256_file(directory / name)) for name, size, _t in snapshot)
        entry = self._entry_for(step, files)
        prefix = checkpoint_prefix(self._org, self._job, self._generation, self._attempt, step)
        try:
            published = ac.publish_checkpoint(
                store=self._store,
                prefix=prefix,
                run_id=str(self._job),
                step=step,
                epoch=self._epoch,
                shards=_Shards(directory, files, self._cap),
                signing_key=self._key,
                generation=self._generation,
                checkpoint=entry,
            )
        except ac.CheckpointPublishError as refused:
            raise _Failed(refused.code) from None
        if _snapshot(directory) != snapshot:
            # rotated or rewritten while it was uploaded: the objects stay as unreferenced
            # leftovers, the pointer never names them
            raise _Failed("checkpoint_changed_during_publish")
        if not self._lease_alive():
            raise _Failed("lease_lost")
        with self._state:
            if self._abandoned:
                # the outcome was already reported without it: never a pointer row after that
                raise _Failed("checkpoint_publisher_stuck")
            try:
                self._pointer.advance(
                    generation=self._generation,
                    step=step,
                    manifest_prefix=prefix,
                    manifest_sha256=published.manifest_sha256,
                    previous_manifest_sha256=self._previous,
                )
            except PointerRefused as refused:
                raise _Failed(refused.code) from None
            except Exception:  # noqa: BLE001 -- an unreachable database advances nothing
                raise _Failed("pointer_unavailable") from None
            self._previous = published.manifest_sha256
            self.last_step = step
            self.published += 1

    # -- while the run runs ----------------------------------------------------------------------
    @contextlib.contextmanager
    def watching(self) -> Iterator[CheckpointPublisher]:
        """Polls in a thread while the block runs (the trainer); after it, the same thread
        publishes what the trainer wrote last while this thread keeps the lease beating."""
        stop = threading.Event()
        context = contextvars.copy_context()

        def loop() -> None:
            # Only the run's own thread beats: a check child started here is recorded for the
            # lease (the trainer-record hook is inherited) but never beats itself.
            from workers.training.worker_heartbeat import RUN_HEARTBEAT

            RUN_HEARTBEAT.set(None)
            while not stop.wait(self._poll):
                self.poll()
            # the trainer has exited: what it wrote last is stable now
            for _ in range(2):
                if self._abandoned:
                    return
                self.poll()

        thread = threading.Thread(
            target=lambda: context.run(loop), name="checkpoint-publisher", daemon=True
        )
        thread.start()
        try:
            yield self
        finally:
            stop.set()
            try:
                wait_beating(_Joined(thread), self._final, time.monotonic())
            except subprocess.TimeoutExpired:
                self._abandon("checkpoint_publisher_stuck")
            except AxolotlRunError as lost:
                # the lease is gone (the run's own next beat reports it): publish nothing more
                self._abandon(lost.code)

    def outcome(self) -> CheckpointsOutcome:
        with self._state:
            if self.failure is None:
                status = "PUBLISHED" if self.published else "NONE"
            else:
                status = "PARTIAL" if self.published else "FAILED"
            return CheckpointsOutcome(
                status=status,
                last_step=self.last_step,
                code=self.failure,
                published=self.published,
            )
