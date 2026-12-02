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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

__all__ = [
    "EXTRACT_PART_BYTES",
    "MAX_EXTRACT_BYTES",
    "MIN_PART_BYTES",
    "ExtractChunk",
    "ExtractProgress",
    "SourceIngestionError",
    "advance_extract",
]

# S3's own minimum size for every multipart part but the last.
MIN_PART_BYTES = 5 * 1024**2
EXTRACT_PART_BYTES = 8 * 1024**2
# Section 67.3: the default source object limit (the same 10 GiB as an upload).
MAX_EXTRACT_BYTES = 10 * 1024**3

_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class SourceIngestionError(Exception):
    """A content-free, stable verdict. `transient` conditions are resumable (`blocked`); every
    other code is a terminal `failed`. The message is the code itself: a source error may carry a
    key, a URL or a value, so none of it is kept."""

    def __init__(self, code: str, *, transient: bool = False) -> None:
        if not isinstance(code, str) or _CODE.fullmatch(code) is None:
            raise ValueError("code must be a stable lowercase identifier")
        super().__init__(code)
        self.code = code
        self.transient = transient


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

    def to_json(self) -> dict[str, object]:
        return {
            "position": self.position,
            "skip": self.skip,
            "parts": [list(part) for part in self.parts],
            "bytes_written": self.bytes_written,
            "done": self.done,
        }

    @classmethod
    def from_json(cls, value: object) -> ExtractProgress:
        """Refuses a watermark that is not exactly this shape: a damaged watermark can only
        restart nothing, never guess where the extract ended."""
        if not isinstance(value, dict) or set(value) != {
            "position",
            "skip",
            "parts",
            "bytes_written",
            "done",
        }:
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
        )


def advance_extract(
    chunks_from: Callable[[object], Iterator[ExtractChunk]],
    progress: ExtractProgress,
    *,
    part_bytes: int,
    max_parts: int,
    upload_part: Callable[[int, bytes], str],
    commit: Callable[[ExtractProgress], None],
    max_bytes: int = MAX_EXTRACT_BYTES,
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
                    if uploaded == max_parts:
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
