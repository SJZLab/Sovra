"""Shared source-ingestion contract (FTF-H012-P1; FINE_TUNING_FACTORY_RELEASE_1.md Section 8.1
step 1, Section 67.1, Section 67.3, Section 67.5).

Path refined from the packet's initial `packages/storage/source_*.py` owner paths to sit beside
the FTF-0500B/0500C connectors it composes (`apps/api/app/datasets/`), inside the repository's
SOURCE_ROOTS so the mutation gate and product_truth_check cover it.

Every concrete connector (S3 now; PostgreSQL and REST/trace in FTF-H012-P2/P3) turns one approved
source grant into ONE immutable, content-hashed extract in the Factory's own dataset storage, and
that extract becomes a Dataset version through the existing FTF-0501 path. Section 67.1: "use
source-supported snapshot or materialize an immutable content-hashed extract with disclosed capture
time". This module holds the parts every connector shares and nothing connector-specific:

- `SourceIngestionError` -- one stable, content-free `code`, and whether the condition is
  `transient`. A transient condition (an outage, a timeout, a truncated body) leaves an ingestion
  `blocked` and resumable; any other is a terminal `failed` verdict. Nothing here ever turns a
  failure into an empty success (Law 17).
- `ExtractChunk` / `ExtractProgress` -- the resume contract. A connector yields the extract bytes
  as chunks, each carrying the JSON-safe source `position` it starts at, and it can re-yield the
  exact same bytes from any such position (`chunks_from(position)`). The watermark is a position
  plus a byte `skip` inside the chunk that starts there, so a resumed run continues at the exact
  next byte: nothing is read twice into the extract and nothing is skipped.
- `advance_extract` -- cuts the chunk stream into fixed-size multipart parts, uploads at most
  `max_parts` per call and commits the watermark after every part. Every part but the last is
  exactly `part_bytes` (S3's own multipart rule), so a crash can lose at most the one part that was
  being filled, and the next call rebuilds it from the committed watermark.

This module never reads a database, a secret or a source; its callers inject `upload_part` and
`commit`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

__all__ = [
    "EXTRACT_PART_BYTES",
    "MAX_EXTRACT_BYTES",
    "MAX_STEP_WAIT_S",
    "MIN_PART_BYTES",
    "SOURCE_MIN_RATE_BPS",
    "SOURCE_RATE_WINDOW_S",
    "STEP_BUDGET_S",
    "ExtractChunk",
    "ExtractProgress",
    "SourceIngestionError",
    "StepClock",
    "advance_extract",
]

# S3's own minimum size for every multipart part but the last.
MIN_PART_BYTES = 5 * 1024**2
EXTRACT_PART_BYTES = 8 * 1024**2
# Section 67.3: the default source object limit (the same 10 GiB as an upload).
MAX_EXTRACT_BYTES = 10 * 1024**3

# FTF-H012-P3-F1 -- how long one step may read a source, and how slow a source may be. These are
# the only place the limits live; every connector reads them from here.
#   * STEP_BUDGET_S: one step's whole source work (and the pin's) -- under the 5-minute lease
#     (LEASE_TTL) with a 60 s margin. Past half of it a step ends after the part it is storing.
#   * SOURCE_MIN_RATE_BPS / SOURCE_RATE_WINDOW_S: an HTTP source (S3 window, REST page) that
#     sends less than 32 KiB/s on average over any 20 s span is cut.
# A source too slow for these limits cannot be ingested: each step ends `blocked` with
# `source_too_slow` and the row's `stalled_steps` counts the steps that stored nothing. A step
# must also store one whole part (EXTRACT_PART_BYTES, 8 MiB) inside STEP_BUDGET_S, so the
# floor in practice is about 35 KiB/s.
STEP_BUDGET_S = 240.0
SOURCE_MIN_RATE_BPS = 32 * 1024
SOURCE_RATE_WINDOW_S = 20.0
# FTF-H012-P4: the longest wait a step spends on its own clock for a source's back-off (a 429's
# Retry-After). A longer back-off ends the step `blocked` and the next step makes no source call
# before the source's time (the watermark's `not_before`).
MAX_STEP_WAIT_S = 5.0


class StepClock:
    """One step's source-time budget, on the monotonic clock from construction."""

    def __init__(
        self,
        budget_s: float = STEP_BUDGET_S,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._budget = float(budget_s)
        self._now = now
        self._sleep = sleep
        self._started = now()

    @property
    def budget_s(self) -> float:
        return self._budget

    def remaining(self) -> float:
        return self._budget - (self._now() - self._started)

    def require(self) -> float:
        """The time left, or `source_too_slow` when none is."""
        left = self.remaining()
        if left <= 0:
            raise SourceIngestionError("source_too_slow", transient=True)
        return left

    def past_soft_stop(self) -> bool:
        """Past half the budget: a step stores the part in hand and ends there."""
        return self.remaining() <= self._budget / 2

    def wait(self, seconds: float) -> bool:
        """FTF-H012-P4: spends `seconds` of this step's budget waiting (between requests, never
        inside one) when the wait is at most `MAX_STEP_WAIT_S` and the step keeps time left after
        it; otherwise waits nothing and returns False, so the caller ends the step instead."""
        if not 0 <= seconds <= MAX_STEP_WAIT_S or seconds >= self.remaining():
            return False
        self._sleep(seconds)
        return True


_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class SourceIngestionError(Exception):
    """A content-free, stable verdict. `transient` conditions are resumable (`blocked`); every
    other code is a terminal `failed`. The message is the code itself: a source error may carry a
    key, a URL or a value, so none of it is kept."""

    def __init__(
        self, code: str, *, transient: bool = False, retry_after: float | None = None
    ) -> None:
        if not isinstance(code, str) or _CODE.fullmatch(code) is None:
            raise ValueError("code must be a stable lowercase identifier")
        super().__init__(code)
        self.code = code
        self.transient = transient
        # FTF-H012-P4: seconds the source asked to be left alone (a 429's Retry-After), already
        # bounded by the connector; the step records it as the watermark's `not_before`.
        self.retry_after = retry_after


@dataclass(frozen=True)
class ExtractChunk:
    """Bytes of the extract that start exactly at source `position` (a JSON-safe value)."""

    data: bytes
    position: object


@dataclass
class ExtractProgress:
    """The committed watermark: the next extract byte is the `skip`-th byte of the chunk a
    connector yields first from `position`. `parts` are the uploaded parts as
    `[part_number, size, etag]`; `done` is true once the final part is stored."""

    position: object
    skip: int = 0
    parts: list[list[object]] = field(default_factory=list)
    bytes_written: int = 0
    done: bool = False
    # FTF-H012-P3-F1: consecutive steps that ended blocked without storing a part. Kept in the
    # watermark only while it is not 0, so a step that stores something drops it.
    stalled_steps: int = 0
    # FTF-H012-P4: the time (ISO 8601, UTC) before which no step calls the source -- a source's
    # own back-off. Kept only while set; a step that stores something drops it.
    not_before: str | None = None
    # FTF-H012-P4: records a connector dropped as exact duplicates over the whole export, set
    # with `done` (a REST export with a declared record key).
    duplicates_total: int | None = None

    def to_json(self) -> dict[str, object]:
        position = self.position
        # A connector's position may serialize itself when committed (FTF-H012-P4's REST state).
        to_json = getattr(position, "to_json", None)
        value: dict[str, object] = {
            "position": to_json() if callable(to_json) else position,
            "skip": self.skip,
            "parts": [list(part) for part in self.parts],
            "bytes_written": self.bytes_written,
            "done": self.done,
        }
        if self.stalled_steps:
            value["stalled_steps"] = self.stalled_steps
        if self.not_before is not None:
            value["not_before"] = self.not_before
        if self.duplicates_total is not None:
            value["duplicates_total"] = self.duplicates_total
        return value

    @classmethod
    def from_json(cls, value: object) -> ExtractProgress:
        """Refuses a watermark that is not exactly this shape: a damaged watermark can only
        restart nothing, never guess where the extract ended."""
        keys = {"position", "skip", "parts", "bytes_written", "done"}
        if not isinstance(value, dict) or not keys <= set(value) <= keys | _OPTIONAL_KEYS:
            raise SourceIngestionError("watermark_invalid")
        stalled = value.get("stalled_steps", 0)
        if type(stalled) is not int or stalled < 0 or ("stalled_steps" in value and not stalled):
            raise SourceIngestionError("watermark_invalid")
        not_before = value.get("not_before")
        if "not_before" in value and not _is_utc_instant(not_before):
            raise SourceIngestionError("watermark_invalid")
        duplicates = value.get("duplicates_total")
        if "duplicates_total" in value and (
            type(duplicates) is not int or duplicates < 0 or value["done"] is not True
        ):
            raise SourceIngestionError("watermark_invalid")
        skip, written, done, parts = (
            value["skip"],
            value["bytes_written"],
            value["done"],
            value["parts"],
        )
        if (
            type(skip) is not int
            or type(written) is not int
            or type(done) is not bool
            or skip < 0
            or written < 0
            or not isinstance(parts, list)
        ):
            raise SourceIngestionError("watermark_invalid")
        total = 0
        for number, part in enumerate(parts, start=1):
            if (
                not isinstance(part, list)
                or len(part) != 3
                or part[0] != number
                or type(part[1]) is not int
                or part[1] <= 0
                or not isinstance(part[2], str)
                or not part[2]
            ):
                raise SourceIngestionError("watermark_invalid")
            total += part[1]
        if total != written:
            raise SourceIngestionError("watermark_invalid")
        return cls(
            position=value["position"],
            skip=skip,
            parts=[list(part) for part in parts],
            bytes_written=written,
            done=done,
            stalled_steps=stalled,
            not_before=not_before,
            duplicates_total=duplicates,
        )


_OPTIONAL_KEYS = frozenset({"stalled_steps", "not_before", "duplicates_total"})


def _is_utc_instant(value: object) -> bool:
    """An ISO 8601 instant with a UTC offset, as `datetime.isoformat()` writes it."""
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    return moment.utcoffset() == timedelta(0)


def advance_extract(
    chunks_from: Callable[[object], Iterator[ExtractChunk]],
    progress: ExtractProgress,
    *,
    part_bytes: int,
    max_parts: int,
    upload_part: Callable[[int, bytes], str],
    commit: Callable[[ExtractProgress], None],
    max_bytes: int = MAX_EXTRACT_BYTES,
    should_stop: Callable[[], bool] = lambda: False,
) -> ExtractProgress:
    """Uploads up to `max_parts` further parts, committing after each, and returns the new
    progress (`done` once the source is exhausted and the last part is stored). A source that
    yields nothing at all is `source_empty`; an extract past `max_bytes` is `source_too_large`.
    Exceptions from the connector, `upload_part` or `commit` propagate unchanged: the last
    committed watermark is then still the truth."""
    if progress.done:
        return progress
    if part_bytes < MIN_PART_BYTES or max_parts < 1:
        raise ValueError("part_bytes must be at least 5 MiB and max_parts at least 1")
    pending = bytearray()
    skip = progress.skip
    uploaded = 0

    def store(data: bytes, position: object, offset: int, *, last: bool) -> None:
        number = len(progress.parts) + 1
        etag = upload_part(number, data)
        progress.parts.append([number, len(data), etag])
        progress.bytes_written += len(data)
        progress.position, progress.skip, progress.done = position, offset, last
        progress.stalled_steps = 0
        progress.not_before = None
        commit(progress)

    iterator = chunks_from(progress.position)
    try:
        for chunk in iterator:
            data = chunk.data
            index = min(skip, len(data))
            skip -= index
            while index < len(data):
                taken = data[index : index + part_bytes - len(pending)]
                pending += taken
                index += len(taken)
                if progress.bytes_written + len(pending) > max_bytes:
                    raise SourceIngestionError("source_too_large")
                if len(pending) == part_bytes:
                    store(bytes(pending), chunk.position, index, last=False)
                    pending.clear()
                    uploaded += 1
                    # `should_stop`: the step's time is half spent -- end on the part just stored.
                    if uploaded == max_parts or should_stop():
                        return progress
    finally:
        # A step that stops early must release the source connection it was reading.
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
    if skip:
        # The source ended before the committed watermark: what was already stored no longer
        # matches what the source yields.
        raise SourceIngestionError("source_changed")
    if pending:
        store(bytes(pending), progress.position, progress.skip, last=True)
    elif not progress.parts:
        raise SourceIngestionError("source_empty")
    else:
        progress.done = True
        commit(progress)
    return progress
