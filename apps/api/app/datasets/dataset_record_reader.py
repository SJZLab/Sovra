"""Reads a stored dataset version's accepted records (FTF-R003-P5a).

The one reader of a dataset version's canonical records, shared by the review queue
(`app.reviews.review_queue_store`) and the training mount (`workers.training.training_data_mount`).
It is the loop the review queue used to own, moved here unchanged:

  1. the stored object is opened through `open_dataset_source` (its verified size, sha256 and
     content type, held-out datasets included: the caller decides what it may read);
  2. the content type's importer (FTF-0506) streams it through the approved mapping, with the
     project's live tool schemas, the shared limits and `validate_instance`;
  3. each accepted record is yielded with its batch position: the ordinal among the accepted
     candidates (FTF-0511/0516; rejected rows and blank lines do not count), so
     `record_id = "{dataset_id}:{batch_position}"` is the id FTF-0519's split rows use;
  4. after the last record the reader drains the stream, so the size and sha256 are verified at
     the end; a caller that stops early never reaches that check and must not treat what it read
     as the whole version.

A source that cannot be opened, or whose content type has no importer, is
`DatasetRecordReadError("source_unreadable")`; the importer's own `ImportAborted` propagates
unchanged (callers map its failure code). Nothing is written.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy.orm import Session
from workers.data.dataset_mapping_review import _EVENTS_BY_CONTENT_TYPE
from workers.data.import_common import (
    DEFAULT_LIMITS,
    AcceptedRecord,
    BlankLine,
    ChunkReader,
    ImportLimits,
    ImportMapping,
    RowMappingError,
    RowRejection,
    apply_mapping,
)

from app.datasets.dataset_mapping_service import _live_tool_schemas
from app.datasets.dataset_object_source import (
    DatasetObjectStorage,
    DatasetSourceInconsistentError,
    open_dataset_source,
)
from app.datasets.dataset_upload_store import DatasetNotFoundError, UploadSessionNotFoundError
from app.db.tenant_context import TenantContext
from app.services.json_schema_tool_validation import validate_instance

__all__ = [
    "DatasetRecord",
    "DatasetRecordReadError",
    "DatasetRecords",
    "read_dataset_records",
]

SOURCE_UNREADABLE: Final = "source_unreadable"


class DatasetRecordReadError(Exception):
    """A typed refusal; `code` is static (`source_unreadable`)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DatasetRecord:
    """One accepted record: its id and batch position, the importer's own record number
    (`source_index`, which also counts rejected rows), the mapping's group key, the FTF-0506
    normalized hash and canonical content (`messages`, ...), and the raw row's lineage hash
    (`record_sha256`, FTF-0511's exact-duplicate key; FTF-0513-F1b)."""

    record_id: str
    batch_position: int
    source_index: int
    group_key: str | None
    normalized_sha256: str
    content: Mapping[str, Any]
    record_sha256: str


@dataclass(frozen=True)
class DatasetRecords:
    """An opened version: its verified sha256, the tool schemas its records were validated
    against, and the records (a one-shot iterator: the size and sha256 are verified when it is
    exhausted)."""

    dataset_sha256: str
    tool_schemas: Mapping[str, Mapping[str, Any]]
    records: Iterator[DatasetRecord]


def read_dataset_records(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    mapping: ImportMapping,
    storage: DatasetObjectStorage,
    open_source: Callable[..., Any] = open_dataset_source,
    tool_schemas_of: Callable[..., Mapping[str, Mapping[str, Any]]] = _live_tool_schemas,
    limits: ImportLimits = DEFAULT_LIMITS,
) -> DatasetRecords:
    """Opens `dataset_id` of `project_id` (this organization's, row-level security) and returns
    its accepted records in order; see the module docstring. `open_source`, `tool_schemas_of` and
    `limits` are the same functions and limits by default; the review queue passes its own module
    references to them, so what it reads is decided where it always was."""
    try:
        source = open_source(
            session,
            context,
            project_id=project_id,
            dataset_id=dataset_id,
            include_held_out=True,
            storage=storage,
        )
    except (DatasetNotFoundError, DatasetSourceInconsistentError, UploadSessionNotFoundError):
        raise DatasetRecordReadError(SOURCE_UNREADABLE) from None
    events_fn = _EVENTS_BY_CONTENT_TYPE.get(source.verified_content_type)
    if events_fn is None:
        raise DatasetRecordReadError(SOURCE_UNREADABLE)
    group_keys: list[str | None] = []

    def observe(row: Any, headers: Any) -> None:
        # The importer calls this once per row reaching `apply_mapping`, before that row's
        # event; the group key is read the same way FTF-0506 reads it.
        try:
            group_keys.append(
                apply_mapping(
                    dataclasses.replace(mapping, row_observer=None), row, headers=headers
                ).group_key
            )
        except RowMappingError:
            group_keys.append(None)

    observed = dataclasses.replace(mapping, row_observer=observe)
    reader = ChunkReader(
        source.chunks,
        expected_size=source.expected_size,
        expected_sha256=source.expected_sha256,
        limits=limits,
    )
    tool_schemas = tool_schemas_of(session, context, project_id)
    stream = events_fn(
        reader,
        observed,
        verified_content_type=source.verified_content_type,
        dataset_sha256=source.expected_sha256,
        limits=limits,
        tool_schemas=tool_schemas,
        tool_argument_validator=validate_instance,
    )

    def records() -> Iterator[DatasetRecord]:
        accepted = 0
        for event in stream:
            if isinstance(event, BlankLine | RowRejection):
                group_keys.clear()
                continue
            assert isinstance(event, AcceptedRecord)  # the importers yield only these three
            key = group_keys.pop() if group_keys else None
            group_keys.clear()
            candidate = event.candidate
            # Batch position (FTF-0511/0516): the ordinal among the accepted candidates handed
            # to the detectors. `record_index` also counts rejected rows, so it is only the
            # importer's own record number (the group id and record id formulas use it).
            position = accepted
            accepted += 1
            source_index = candidate["record_index"]
            assert type(source_index) is int
            content = candidate["content"]
            assert isinstance(content, Mapping)
            normalized = candidate["normalized_sha256"]
            assert isinstance(normalized, str)
            raw = candidate["record_sha256"]
            assert isinstance(raw, str)
            yield DatasetRecord(
                record_id=f"{dataset_id}:{position}",
                batch_position=position,
                source_index=source_index,
                group_key=key,
                normalized_sha256=normalized,
                content=content,
                record_sha256=raw,
            )
        for _ in reader:  # drain: size and sha256 are verified when the stream ends
            pass

    return DatasetRecords(
        dataset_sha256=source.expected_sha256,
        tool_schemas=tool_schemas,
        records=records(),
    )
