"""Dataset source ingestion store (FTF-H012-P1; table `dataset_source_ingestions`, migration 0050).

The persistence half of ingesting an approved, non-upload dataset source. Rules:

- A row is only ever created from a connection that authorizes the purpose now
  (`authorize_dataset_source_purpose`, FTF-0500), is project-scoped through it, and is replayed
  per `(connection, Idempotency-Key)`: the same key with the same request fingerprint returns the
  existing row, a different fingerprint is `idempotency_key_reused`.
- One step runs at a time per ingestion: `claim_step` takes a lease (a fresh token, 5 minutes) and
  every later write is fenced by that token, so a second worker of the same row, or one whose lease
  expired, writes nothing (`ingestion_in_progress` / `lease_lost`).
- Every claim re-checks the grant: a revoked or narrowed connection is the terminal
  `source_revoked`, and an ingestion past its 24 h window is `ingestion_expired` (Section 67.5).
- `complete_ingestion` is the only way a completed row exists. It creates the upload session at the
  planned key and then the Dataset version through `record_upload_verified_and_create_dataset` --
  the only writer of `datasets` -- and pins the dataset by its whole lineage, in one transaction.
- Reads hide a `held_out_evaluation` ingestion from a caller that may not see it, identically to a
  missing id. Nothing here returns a storage key, a bucket or a source key.
"""

from __future__ import annotations

import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Integer,
    Select,
    String,
    UniqueConstraint,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.datasets.dataset_source_connection_crud import (
    DatasetSourceAuthorizationError,
    authorize_dataset_source_purpose,
)
from app.datasets.dataset_upload_store import (
    HELD_OUT_PURPOSE,
    Dataset,
    DatasetUploadSession,
    UploadActor,
    record_upload_verified_and_create_dataset,
)
from app.db.tenant_context import TenantContext

__all__ = [
    "INGESTION_TTL",
    "LEASE_TTL",
    "DatasetSourceIngestion",
    "IngestionCancelled",
    "IngestionKeyConflict",
    "IngestionStoreError",
    "claim_step",
    "commit_progress",
    "complete_ingestion",
    "create_ingestion",
    "extract_object_key",
    "find_ingestion_by_key",
    "finish_cancelled",
    "get_ingestion",
    "list_ingestions",
    "record_outcome",
    "release",
    "request_cancel",
]

INGESTION_TTL = timedelta(hours=24)  # Section 67.5: an unfinished upload expires after 24 h.
LEASE_TTL = timedelta(minutes=5)
MAX_PAGE_SIZE = 200
_KEY = re.compile(r"[A-Za-z0-9._:\-]{1,128}")
_RESOURCE = "dataset_source_ingestion"
_FINAL = frozenset({"completed", "failed", "cancelled"})
_HELD_OUT = frozenset({HELD_OUT_PURPOSE})
_JSON = JSON().with_variant(JSONB(), "postgresql")


class IngestionStoreError(Exception):
    """A stable, content-free refusal code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class IngestionCancelled(IngestionStoreError):
    """FTF-H012-P4: a cancel was requested; the step holding the lease must end the ingestion
    `cancelled` (`finish_cancelled`) instead of storing, releasing or completing it."""

    def __init__(self) -> None:
        super().__init__("ingestion_cancelled")


class IngestionKeyConflict(IngestionStoreError):
    """A concurrent create inserted the same idempotency key first."""

    def __init__(self) -> None:
        super().__init__("idempotency_key_conflict")


class DatasetSourceIngestion(Base):
    __tablename__ = "dataset_source_ingestions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    dataset_source_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    dataset_name: Mapped[str] = mapped_column(String(200), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(_JSON, nullable=False)
    snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_object_count: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_source_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    extract_content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    extract_encoding: Mapped[str] = mapped_column(String(16), nullable=False)
    part_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    extract_session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    extract_upload_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    watermark_json: Mapped[dict] = mapped_column(_JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    upload_session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dataset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # FTF-H012-P4 (0061): when a cancel was asked for; a `cancelled` row always has it, a
    # `completed` row never does.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "project_id",
            "dataset_source_connection_id",
            "idempotency_key",
            name="uq_dataset_source_ingestions_connection_key",
        ),
        UniqueConstraint(
            "extract_session_id", name="uq_dataset_source_ingestions_extract_session_id"
        ),
        UniqueConstraint("dataset_id", name="uq_dataset_source_ingestions_dataset_id"),
    )


def extract_object_key(row: DatasetSourceIngestion) -> str:
    """The planned upload session's own key shape (0024's `object_key_shape` CHECK), derived
    from ids only -- never from a source key or a caller string."""
    return (
        f"tenants/{row.organization_id}/projects/{row.project_id}"
        f"/uploads/{row.extract_session_id}/source"
    )


def _aware(moment: datetime) -> datetime:
    """SQLite returns naive datetimes; PostgreSQL returns aware ones. Both are UTC here."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _audit(
    session: Session,
    context: TenantContext,
    actor: UploadActor,
    action: str,
    row: object,
    **d: object,
) -> None:
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=action,
        resource_type=_RESOURCE,
        resource_id=str(getattr(row, "id")),  # noqa: B009
        request_id=actor.request_id,
        details={key: value for key, value in d.items()},
    )


def _fetch(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    *,
    for_update: bool,
    include_held_out: bool,
) -> DatasetSourceIngestion:
    statement = _hide_held_out(
        select(DatasetSourceIngestion).where(
            DatasetSourceIngestion.id == ingestion_id,
            DatasetSourceIngestion.project_id == project_id,
            DatasetSourceIngestion.dataset_source_connection_id == connection_id,
        ),
        include_held_out,
    )
    if for_update:
        statement = statement.with_for_update()
    row = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    if row is None:
        raise IngestionStoreError("not_found")
    return row


def _hide_held_out(
    statement: Select[tuple[DatasetSourceIngestion]], include_held_out: bool
) -> Select[tuple[DatasetSourceIngestion]]:
    """A caller without held-out access never reads a held-out row (Law 12): it is filtered in
    SQL, so to that caller the row does not exist."""
    if include_held_out:
        return statement
    return statement.where(DatasetSourceIngestion.purpose.not_in(_HELD_OUT))


def get_ingestion(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    include_held_out: bool,
) -> DatasetSourceIngestion:
    return _fetch(
        session,
        context,
        project_id,
        connection_id,
        ingestion_id,
        for_update=False,
        include_held_out=include_held_out,
    )


def list_ingestions(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    include_held_out: bool,
    limit: int,
) -> list[DatasetSourceIngestion]:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise IngestionStoreError("invalid_limit")
    statement = (
        select(DatasetSourceIngestion)
        .where(
            DatasetSourceIngestion.project_id == project_id,
            DatasetSourceIngestion.dataset_source_connection_id == connection_id,
        )
        .order_by(DatasetSourceIngestion.created_at.desc(), DatasetSourceIngestion.id)
    )
    statement = _hide_held_out(statement, include_held_out)
    rows = execute_tenant_scoped(session, context.organization_id, statement.limit(limit))
    return list(rows.scalars())


def find_ingestion_by_key(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    idempotency_key: str,
    request_sha256: str,
) -> DatasetSourceIngestion | None:
    """The replay of an earlier create with this key, or None. A different request under the
    same key is `idempotency_key_reused`."""
    statement = select(DatasetSourceIngestion).where(
        DatasetSourceIngestion.project_id == project_id,
        DatasetSourceIngestion.dataset_source_connection_id == connection_id,
        DatasetSourceIngestion.idempotency_key == idempotency_key,
    )
    row = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    if row is not None and not hmac.compare_digest(row.request_sha256, request_sha256):
        raise IngestionStoreError("idempotency_key_reused")
    return row


@dataclass(frozen=True)
class SnapshotRecord:
    """What a connector pinned, ready to be stored."""

    document: dict
    sha256: str
    object_count: int
    source_bytes: int
    captured_at: datetime
    content_type: str
    encoding: str
    initial_position: object


def create_ingestion(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    purpose: str,
    dataset_name: str,
    idempotency_key: str,
    request_sha256: str,
    snapshot: SnapshotRecord,
    part_size_bytes: int,
    now: datetime,
    actor: UploadActor,
) -> DatasetSourceIngestion:
    """Inserts a `capturing` row once the grant still authorizes the purpose. Raises
    `IngestionStoreError` (`idempotency_key_invalid`, `idempotency_key_reused`) or the FTF-0500
    authorization errors; on any raise nothing was written."""
    if not isinstance(idempotency_key, str) or _KEY.fullmatch(idempotency_key) is None:
        raise IngestionStoreError("idempotency_key_invalid")
    connection = authorize_dataset_source_purpose(
        session, context, project_id, connection_id, purpose
    )
    row = DatasetSourceIngestion(
        id=uuid.uuid4(),
        organization_id=context.organization_id,
        project_id=project_id,
        dataset_source_connection_id=connection_id,
        source_type=connection.source_type,
        purpose=purpose,
        dataset_name=dataset_name,
        idempotency_key=idempotency_key,
        request_sha256=request_sha256,
        snapshot_json=snapshot.document,
        snapshot_sha256=snapshot.sha256,
        snapshot_object_count=snapshot.object_count,
        snapshot_source_bytes=snapshot.source_bytes,
        captured_at=snapshot.captured_at,
        extract_content_type=snapshot.content_type,
        extract_encoding=snapshot.encoding,
        part_size_bytes=part_size_bytes,
        extract_session_id=uuid.uuid4(),
        extract_upload_id=None,
        watermark_json={
            "position": snapshot.initial_position,
            "skip": 0,
            "parts": [],
            "bytes_written": 0,
            "done": False,
        },
        status="capturing",
        created_by=actor.actor_id,
        created_at=now,
        expires_at=now + INGESTION_TTL,
        updated_at=now,
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError:
        # A concurrent create with the same key won; the caller's transaction rolls back and the
        # caller replays it through `find_ingestion_by_key`.
        raise IngestionKeyConflict() from None
    _audit(
        session,
        context,
        actor,
        "dataset_source_ingestion.create",
        row,
        project_id=str(project_id),
        dataset_source_connection_id=str(connection_id),
        purpose=purpose,
        snapshot_sha256=snapshot.sha256,
        object_count=snapshot.object_count,
    )
    session.flush()
    return row


def _finish(row: DatasetSourceIngestion, now: datetime, *, failed: bool, code: str) -> None:
    row.status = "failed" if failed else "blocked"
    if failed:
        row.failure_code, row.last_error = code, None
    else:
        row.last_error = code
    row.lease_token = None
    row.lease_expires_at = None
    row.updated_at = now


def claim_step(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    include_held_out: bool,
    now: datetime,
    actor: UploadActor,
) -> tuple[DatasetSourceIngestion, uuid.UUID | None]:
    """Locks the row and takes the lease. Returns `(row, token)`; `token` is None when there is
    nothing to run (the row is final, or this claim just failed it: expired or revoked)."""
    row = _fetch(
        session,
        context,
        project_id,
        connection_id,
        ingestion_id,
        for_update=True,
        include_held_out=include_held_out,
    )
    if row.status in _FINAL:
        return row, None
    if row.lease_expires_at is not None and _aware(row.lease_expires_at) > now:
        raise IngestionStoreError("ingestion_in_progress")
    if row.cancel_requested_at is not None:
        # FTF-H012-P4: a cancel whose step died. The claim takes the lease only so the caller
        # removes the extract and ends the row `cancelled` -- before any expiry or grant verdict.
        token = uuid.uuid4()
        row.lease_token = token
        row.lease_expires_at = now + LEASE_TTL
        row.updated_at = now
        session.flush()
        return row, token
    not_before = row.watermark_json.get("not_before")
    if isinstance(not_before, str) and now < datetime.fromisoformat(not_before):
        # FTF-H012-P4: the source asked to be left alone until then; no step calls it before.
        return row, None
    verdict = None
    if now >= _aware(row.expires_at):
        verdict = "ingestion_expired"
    else:
        try:
            authorize_dataset_source_purpose(
                session, context, project_id, connection_id, row.purpose
            )
        except DatasetSourceAuthorizationError:
            verdict = "source_revoked"
    if verdict is not None:
        _finish(row, now, failed=True, code=verdict)
        _audit(session, context, actor, "dataset_source_ingestion.fail", row, code=verdict)
        session.flush()
        return row, None
    token = uuid.uuid4()
    row.lease_token = token
    row.lease_expires_at = now + LEASE_TTL
    row.updated_at = now
    session.flush()
    return row, token


def _fenced(
    session: Session,
    context: TenantContext,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    *,
    cancelling: bool = False,
) -> DatasetSourceIngestion:
    """The leased row, locked. A requested cancel refuses every write but the cancel itself
    (`IngestionCancelled`): under this lock exactly one of completing and cancelling wins."""
    project_id, connection_id, ingestion_id = row_ids
    row = _fetch(
        session,
        context,
        project_id,
        connection_id,
        ingestion_id,
        for_update=True,
        include_held_out=True,
    )
    if row.lease_token != token or row.status in _FINAL:
        raise IngestionStoreError("lease_lost")
    if row.cancel_requested_at is not None and not cancelling:
        raise IngestionCancelled()
    return row


def commit_progress(
    session: Session,
    context: TenantContext,
    *,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    watermark: dict,
    upload_id: str,
    now: datetime,
) -> None:
    """Stores the watermark after a part, and renews the lease. Fenced by `token`."""
    row = _fenced(session, context, row_ids, token)
    row.watermark_json = watermark
    row.extract_upload_id = upload_id
    row.status = "capturing"
    row.last_error = None
    row.lease_expires_at = now + LEASE_TTL
    row.updated_at = now
    session.flush()


_PROGRESS_KEYS = ("position", "skip", "parts", "bytes_written", "done")
# FTF-H012-P4: the longest a source's back-off may park an ingestion (the connector refuses a
# longer one before it gets here); kept here too so a stored `not_before` is never further out.
MAX_NOT_BEFORE = timedelta(minutes=15)


def _stalled(
    current: dict, started: dict, now: datetime | None = None, retry_after: float | None = None
) -> dict:
    same = all(current.get(key) == started.get(key) for key in _PROGRESS_KEYS)
    count = int(current.get("stalled_steps", 0))
    if retry_after is None:
        count = count + 1 if same else 0
    elif not same:
        count = 0
    # A source's own back-off is not a stalled step: the count neither grows nor resets.
    watermark = {key: current[key] for key in _PROGRESS_KEYS}
    if "duplicates_total" in current:  # an ended export's count survives a blocked finalize
        watermark["duplicates_total"] = current["duplicates_total"]
    if count:
        watermark["stalled_steps"] = count
    if retry_after is not None and now is not None:
        wait = min(timedelta(seconds=max(0.0, retry_after)), MAX_NOT_BEFORE)
        watermark["not_before"] = (now + wait).astimezone(UTC).isoformat()
    return watermark


def record_outcome(
    session: Session,
    context: TenantContext,
    *,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    code: str,
    transient: bool,
    now: datetime,
    actor: UploadActor,
    stalled_from: dict | None = None,
    retry_after: float | None = None,
) -> DatasetSourceIngestion:
    """Ends the step: `blocked` with `last_error` (resumable) or `failed` with `failure_code`
    (final), releasing the lease. Fenced by `token`.

    `stalled_from` is the watermark the step started from (FTF-H012-P3-F1): a blocked step
    that stored nothing past it adds one to the watermark's `stalled_steps`, so repeated
    blocks on the same watermark are counted, never shown as progress."""
    row = _fenced(session, context, row_ids, token)
    if transient and stalled_from is not None:
        row.watermark_json = _stalled(row.watermark_json, stalled_from, now, retry_after)
    _finish(row, now, failed=not transient, code=code)
    _audit(
        session,
        context,
        actor,
        "dataset_source_ingestion.block" if transient else "dataset_source_ingestion.fail",
        row,
        code=code,
    )
    session.flush()
    return row


def release(
    session: Session,
    context: TenantContext,
    *,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    now: datetime,
) -> DatasetSourceIngestion:
    """Ends a step that made progress and is not finished yet."""
    row = _fenced(session, context, row_ids, token)
    row.lease_token = None
    row.lease_expires_at = None
    row.updated_at = now
    session.flush()
    return row


def complete_ingestion(
    session: Session,
    context: TenantContext,
    *,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    size_bytes: int,
    sha256: str,
    now: datetime,
    actor: UploadActor,
) -> DatasetSourceIngestion:
    """Creates the upload session at the planned key and the Dataset version, and completes the
    row, in the caller's transaction. Raises the FTF-0501 errors unchanged (a revoked grant is
    `DatasetSourceAuthorizationError`)."""
    row = _fenced(session, context, row_ids, token)
    upload = DatasetUploadSession(
        id=row.extract_session_id,
        organization_id=row.organization_id,
        project_id=row.project_id,
        dataset_source_connection_id=row.dataset_source_connection_id,
        purpose=row.purpose,
        object_key=extract_object_key(row),
        declared_size_bytes=size_bytes,
        max_bytes=size_bytes,
        declared_sha256=sha256,
        declared_content_type=row.extract_content_type,
        declared_encoding=row.extract_encoding,
        status="open",
        created_by=row.created_by,
        created_at=_aware(row.created_at),
        expires_at=_aware(row.expires_at),
        updated_at=now,
    )
    session.add(upload)
    session.flush()
    dataset: Dataset = record_upload_verified_and_create_dataset(
        session,
        context,
        project_id=row.project_id,
        upload_session_id=upload.id,
        dataset_name=row.dataset_name,
        verified_size_bytes=size_bytes,
        verified_sha256=sha256,
        verified_content_type=row.extract_content_type,
        now=now,
        actor=actor,
    )
    row.status = "completed"
    row.last_error = None
    row.content_sha256 = sha256
    row.upload_session_id = upload.id
    row.dataset_id = dataset.id
    row.dataset_version = dataset.version
    row.completed_at = now
    row.lease_token = None
    row.lease_expires_at = None
    row.updated_at = now
    _audit(
        session,
        context,
        actor,
        "dataset_source_ingestion.complete",
        row,
        dataset_id=str(dataset.id),
        content_sha256=sha256,
        size_bytes=size_bytes,
    )
    session.flush()
    return row


def request_cancel(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    include_held_out: bool,
    now: datetime,
    actor: UploadActor,
) -> tuple[DatasetSourceIngestion, bool]:
    """FTF-H012-P4: asks for a cancel. Returns `(row, ended)`: `ended` when the row is now
    `cancelled` (no step held it; the caller removes its partial extract), otherwise the step
    holding the lease ends it at its next page or part boundary. A final row, or a second cancel,
    is `ingestion_not_cancellable`; a row the caller may not see is `not_found`."""
    row = _fetch(
        session,
        context,
        project_id,
        connection_id,
        ingestion_id,
        for_update=True,
        include_held_out=include_held_out,
    )
    if row.status in _FINAL or row.cancel_requested_at is not None:
        raise IngestionStoreError("ingestion_not_cancellable")
    row.cancel_requested_at = now
    row.updated_at = now
    leased = row.lease_expires_at is not None and _aware(row.lease_expires_at) > now
    if not leased:
        _cancel(row, now)
    _audit(
        session,
        context,
        actor,
        "dataset_source_ingestion.cancel"
        if not leased
        else "dataset_source_ingestion.cancel_request",
        row,
    )
    session.flush()
    return row, not leased


def _cancel(row: DatasetSourceIngestion, now: datetime) -> None:
    row.status = "cancelled"
    row.last_error = None
    row.lease_token = None
    row.lease_expires_at = None
    row.completed_at = None
    row.updated_at = now


def finish_cancelled(
    session: Session,
    context: TenantContext,
    *,
    row_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    token: uuid.UUID,
    now: datetime,
    actor: UploadActor,
) -> DatasetSourceIngestion:
    """Ends a leased ingestion whose cancel was requested: `cancelled`, nothing published. The
    caller has removed its partial extract. Fenced by `token`."""
    row = _fenced(session, context, row_ids, token, cancelling=True)
    if row.cancel_requested_at is None:
        raise IngestionStoreError("lease_lost")
    _cancel(row, now)
    _audit(session, context, actor, "dataset_source_ingestion.cancel", row)
    session.flush()
    return row
