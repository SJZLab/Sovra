"""Source ingestion runner (FTF-H012-P1; FINE_TUNING_FACTORY_RELEASE_1.md Section 8.1 steps 1-4,
Section 65, Section 67.1, Section 67.3, Section 67.5).

`start_ingestion` pins an immutable snapshot of what the grant names and stores it;
`run_ingestion_step` advances the extract by a bounded number of parts and, once the source is
exhausted, turns it into a Dataset version. Between them a request, a worker or a process can die
at any point: the next step resumes from the committed watermark (`source_ingestion.py`), so no
source byte is omitted from or duplicated in the extract.

- The grant is the connection: its purpose is re-authorized on every step (FTF-0500), its endpoint,
  bucket and prefix are read from the secret manager (`resolve_secret_ref`, FTF-0202) and nothing
  else is read. Secret values exist only in this process's memory for the step; they are never
  stored, logged or returned.
- Only connectors that exist are offered: `s3`/`minio` (`source_s3.py`), `database`
  (PostgreSQL, `source_postgres.py`, FTF-H012-P2) and `api` / `agent_traces` /
  `production_conversations` (REST JSON, `source_rest.py`, FTF-H012-P3). An `upload` connection is
  `not_an_ingestion_source`; any other type is `connector_not_available` -- never a placeholder.
- Every S3 source request goes through `app.datasets.source_s3.SourceTransport` (the private
  boundary's `source` surface when `SOVRA_PRIVATE_BOUNDARY` is set, FTF-H006 otherwise); a database
  connection goes only to the address `source_postgres.resolve_source_address` validated under the
  same two rules. The
  Factory's own storage is the existing upload storage (`SOVRA_UPLOAD_S3_*`), whose client already
  routes through the boundary's `data` surface.
- A database extract is checked line by line against the rows, size and fingerprint the source
  computed when the ingestion started (`ExtractVerifier`); any difference is `source_changed`.
- The extract's SHA-256 is computed from the bytes the Factory stored, then the FTF-0501 finalize
  check (`verify_and_complete`: size, SHA-256, content sniff, XLSX safety) runs on it; a refusal
  there deletes the object and fails the ingestion with that reason.
- Outcomes are never converted (Law 17): an outage is `blocked` with its code and resumable; a
  verdict (source drift, a revoked grant, a refused object) is `failed` with its code, and the
  partial extract is removed best-effort.
- FTF-H012-P4: `cancel_ingestion` asks for a cancel. An ingestion no step holds ends `cancelled`
  at once; a running step ends it at its next page boundary (a REST source asks before every
  page) or part commit, whichever comes first: the partial extract is removed and nothing is
  published. Under the row lock exactly one of `completed` and `cancelled` wins. A source's
  back-off past the step's own wait ends the step `blocked` with `not_before` in the watermark.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import time
import urllib.error
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import psycopg
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretAccessDeniedError,
    SecretBackendError,
    SecretManagerError,
    resolve_secret_ref,
)
from packages.security.privacy_boundary import PrivateBoundary, runtime_private_boundary
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.datasets import dataset_source_ingestion_store as store
from app.datasets.dataset_source_connection_crud import (
    DatasetSourceAuthorizationError,
    authorize_dataset_source_purpose,
)
from app.datasets.dataset_upload_store import DatasetVersionConflictError, UploadActor
from app.datasets.direct_object_storage_upload import (
    UploadExpired,
    UploadIncomplete,
    UploadRejection,
    UploadStorageSettings,
    UploadStorageUnavailableError,
    UploadTarget,
    abort_upload,
    encodings_for,
    find_upload_id,
    verify_and_complete,
)
from app.datasets.source_ingestion import (
    EXTRACT_PART_BYTES,
    STEP_BUDGET_S,
    ExtractChunk,
    ExtractProgress,
    SourceIngestionError,
    StepClock,
    advance_extract,
)
from app.datasets.source_postgres import (
    POSTGRES_SOURCE_TYPES,
    ExtractVerifier,
    PostgresSourceGrant,
    parse_postgres_source_grant,
    postgres_extract_chunks,
    postgres_snapshot_from_json,
    resolve_source_address,
    snapshot_postgres_source,
)
from app.datasets.source_rest import (
    REST_SOURCE_TYPES,
    IngestionCancelledAtPage,
    RestSourceGrant,
    duplicates_dropped,
    parse_rest_source_grant,
    rest_extract_chunks,
    rest_policy,
    rest_snapshot_from_json,
    snapshot_rest_source,
)
from app.datasets.source_s3 import (
    S3_SOURCE_TYPES,
    S3SourceGrant,
    SourceTransport,
    parse_s3_source_grant,
    s3_extract_chunks,
    snapshot_from_json,
    snapshot_s3_source,
    source_policy,
)
from app.db.database_busy import (
    DATABASE_BUSY,
    DATABASE_BUSY_RETRY_AFTER_SECONDS,
    is_database_busy,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.services.storage_semantics_client import S3Error, S3ObjectChanged

__all__ = [
    "PRIVATE_NETWORKS_ENV",
    "IngestionRuntime",
    "cancel_ingestion",
    "ingestion_view",
    "parse_private_networks",
    "run_ingestion_step",
    "start_ingestion",
]

PRIVATE_NETWORKS_ENV = "SOVRA_DATASET_SOURCE_PRIVATE_NETWORKS"
_log = logging.getLogger(__name__)
MAX_PARTS_PER_STEP = 16
_INITIAL_POSITION: dict[str, object] = {"s3": [0, 0], "database": None, "rest": None}
_HASH_CHUNK = 1024**2

SessionFactory = Callable[[], Session]
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_private_networks(value: str | None) -> tuple[Network, ...]:
    """The deployment's allowlist of private source networks (comma-separated CIDRs). Unset is
    empty: a private source address is then refused by FTF-H006. A malformed entry raises
    `ValueError` (fail closed at configuration time)."""
    if value is None or not value or value.isspace():
        return ()
    return tuple(ipaddress.ip_network(item.strip()) for item in value.split(","))


@dataclass(frozen=True)
class IngestionRuntime:
    """Where the Factory stores extracts, how it reaches the secret manager and the sources."""

    storage: UploadStorageSettings
    secret_config: OpenBaoConfig
    private_networks: tuple[Network, ...] = ()
    boundary: PrivateBoundary | None = None
    part_bytes: int = EXTRACT_PART_BYTES
    max_parts_per_step: int = MAX_PARTS_PER_STEP
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    connect: Callable[..., Any] = psycopg.connect
    sleep: Callable[[float], None] = time.sleep
    # FTF-H012-P3-F1: one pin's or one step's source time (source_ingestion.STEP_BUDGET_S).
    step_budget_s: float = STEP_BUDGET_S

    @classmethod
    def from_env(cls) -> IngestionRuntime | None:
        """None when upload storage is not configured; raises `ValueError` /
        `SecretManagerConfigurationError` for a misconfiguration."""
        storage = UploadStorageSettings.from_env()
        if storage is None:
            return None
        return cls(
            storage=storage,
            secret_config=OpenBaoConfig.from_env(os.environ),
            private_networks=parse_private_networks(os.environ.get(PRIVATE_NETWORKS_ENV)),
            boundary=runtime_private_boundary(),
        )

    def step_clock(self) -> StepClock:
        """The time budget of one pin or one step, started now."""
        return StepClock(self.step_budget_s, sleep=self.sleep)

    def transport(self, grant: S3SourceGrant, clock: StepClock | None = None) -> SourceTransport:
        return SourceTransport(
            source_policy(grant, self.private_networks), self.boundary, clock or self.step_clock()
        )

    def rest_transport(
        self, grant: RestSourceGrant, clock: StepClock | None = None
    ) -> SourceTransport:
        return SourceTransport(
            rest_policy(grant, self.private_networks), self.boundary, clock or self.step_clock()
        )


def ingestion_view(row: store.DatasetSourceIngestion) -> dict[str, object]:
    """What a caller may see: identifiers, digests, counts, codes and times -- never a source key,
    a bucket, a storage key or a credential."""
    watermark = row.watermark_json
    return {
        "id": str(row.id),
        "project_id": str(row.project_id),
        "dataset_source_connection_id": str(row.dataset_source_connection_id),
        "source_type": row.source_type,
        "purpose": row.purpose,
        "dataset_name": row.dataset_name,
        "status": row.status,
        "failure_code": row.failure_code,
        "last_error": row.last_error,
        "snapshot_sha256": row.snapshot_sha256,
        "snapshot_object_count": row.snapshot_object_count,
        "snapshot_source_bytes": row.snapshot_source_bytes,
        "captured_at": store._aware(row.captured_at).isoformat(),
        "extract_content_type": row.extract_content_type,
        "extract_encoding": row.extract_encoding,
        "part_size_bytes": row.part_size_bytes,
        "parts_stored": len(watermark["parts"]),
        "extract_bytes_written": watermark["bytes_written"],
        # FTF-H012-P3-F1: steps in a row that ended blocked and stored nothing (0 once a part
        # is stored), so a source too slow to ingest never reads as progress.
        "stalled_steps": watermark.get("stalled_steps", 0),
        # FTF-H012-P4: the source's back-off (no step calls it before), a requested cancel, and
        # the exact duplicates a REST export dropped on its declared record key.
        "not_before": watermark.get("not_before"),
        "cancel_requested": row.cancel_requested_at is not None,
        "duplicates_dropped": watermark.get(
            "duplicates_total", duplicates_dropped(watermark["position"])
        ),
        "content_sha256": row.content_sha256,
        "dataset_id": str(row.dataset_id) if row.dataset_id else None,
        "dataset_version": row.dataset_version,
        "created_at": store._aware(row.created_at).isoformat(),
        "expires_at": store._aware(row.expires_at).isoformat(),
        "completed_at": store._aware(row.completed_at).isoformat() if row.completed_at else None,
    }


def _resolve(ref: str | None, runtime: IngestionRuntime) -> str:
    if ref is None:
        raise SourceIngestionError("source_config_invalid")
    try:
        return resolve_secret_ref(ref, config=runtime.secret_config)
    except (SecretAccessDeniedError, SecretBackendError):
        raise SourceIngestionError("secret_manager_unavailable", transient=True) from None
    except SecretManagerError:
        raise SourceIngestionError("source_credential_unavailable") from None


def _kind(source_type: str) -> str:
    """The connector for a connection type: `s3`, `database`, or a refusal."""
    if source_type in S3_SOURCE_TYPES:
        return "s3"
    if source_type in POSTGRES_SOURCE_TYPES:
        return "database"
    if source_type in REST_SOURCE_TYPES:
        return "rest"
    if source_type == "upload":
        raise store.IngestionStoreError("not_an_ingestion_source")
    raise store.IngestionStoreError("connector_not_available")


def _config(
    config_ref: str | None, credential_ref: str | None, runtime: IngestionRuntime
) -> tuple[object, str]:
    try:
        config = json.loads(_resolve(config_ref, runtime))
    except ValueError:
        raise SourceIngestionError("source_config_invalid") from None
    return config, _resolve(credential_ref, runtime)


def _grant(
    config_ref: str | None, credential_ref: str | None, runtime: IngestionRuntime
) -> S3SourceGrant:
    return parse_s3_source_grant(*_config(config_ref, credential_ref, runtime))


def _database(
    config_ref: str | None, credential_ref: str | None, runtime: IngestionRuntime
) -> tuple[PostgresSourceGrant, str]:
    grant = parse_postgres_source_grant(*_config(config_ref, credential_ref, runtime))
    return grant, resolve_source_address(grant, runtime.private_networks, runtime.boundary)


def _pin_database(grant: _Grant, encoding: str, runtime: IngestionRuntime) -> store.SnapshotRecord:
    database, address = _database(grant.config_ref, grant.credential_ref, runtime)
    pinned = snapshot_postgres_source(
        database, address, connect=runtime.connect, clock=runtime.clock, step=runtime.step_clock()
    )
    # The extract is the source's own UTF-8 JSON text.
    if encoding != "utf-8":
        raise SourceIngestionError("encoding_not_allowed")
    return store.SnapshotRecord(
        document=pinned.to_json(),
        sha256=pinned.manifest_sha256,
        object_count=pinned.row_count,
        source_bytes=pinned.extract_bytes,
        captured_at=datetime.fromisoformat(pinned.captured_at),
        content_type="application/jsonl",
        encoding=encoding,
        initial_position=_INITIAL_POSITION["database"],
    )


def _pin_s3(grant: _Grant, encoding: str, runtime: IngestionRuntime) -> store.SnapshotRecord:
    s3_grant = _grant(grant.config_ref, grant.credential_ref, runtime)
    snapshot = snapshot_s3_source(s3_grant, runtime.transport(s3_grant))
    if encoding not in encodings_for(snapshot.content_type):
        raise SourceIngestionError("encoding_not_allowed")
    return store.SnapshotRecord(
        document=snapshot.to_json(),
        sha256=snapshot.manifest_sha256,
        object_count=len(snapshot.objects),
        source_bytes=snapshot.total_bytes,
        captured_at=datetime.fromisoformat(snapshot.captured_at),
        content_type=snapshot.content_type,
        encoding=encoding,
        initial_position=_INITIAL_POSITION["s3"],
    )


def _rest(grant: _Grant, runtime: IngestionRuntime) -> RestSourceGrant:
    config, credential = _config(grant.config_ref, grant.credential_ref, runtime)
    return parse_rest_source_grant(config, credential, source_type=grant.source_type)


def _pin_rest(grant: _Grant, encoding: str, runtime: IngestionRuntime) -> store.SnapshotRecord:
    rest = _rest(grant, runtime)
    step = runtime.step_clock()
    pinned = snapshot_rest_source(
        rest, runtime.rest_transport(rest, step), clock=runtime.clock, step=step
    )
    # The extract is JSON written by this module: UTF-8.
    if encoding != "utf-8":
        raise SourceIngestionError("encoding_not_allowed")
    return store.SnapshotRecord(
        document=pinned.to_json(),
        sha256=pinned.manifest_sha256,
        # The full count is known only when the export completes (Section 67.1).
        object_count=pinned.first_page_records,
        source_bytes=0,
        captured_at=datetime.fromisoformat(pinned.captured_at),
        content_type="application/jsonl",
        encoding=encoding,
        initial_position=_INITIAL_POSITION["rest"],
    )


_PINS = {"s3": _pin_s3, "database": _pin_database, "rest": _pin_rest}


def _pin(grant: _Grant, encoding: str, runtime: IngestionRuntime) -> store.SnapshotRecord:
    """Pins what the grant names now; nothing is stored yet."""
    return _PINS[_kind(grant.source_type)](grant, encoding, runtime)


def _fingerprint(purpose: str, dataset_name: str, encoding: str) -> str:
    document = {"purpose": purpose, "dataset_name": dataset_name, "encoding": encoding}
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class _Grant:
    source_type: str
    config_ref: str | None
    credential_ref: str | None


def _connection(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    purpose: str,
) -> _Grant:
    connection = authorize_dataset_source_purpose(
        session, context, project_id, connection_id, purpose
    )
    return _Grant(
        connection.source_type,
        connection.connection_config_encrypted_ref,
        connection.credential_secret_ref,
    )


def start_ingestion(
    session_factory: SessionFactory,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    purpose: str,
    dataset_name: str,
    encoding: str,
    idempotency_key: str,
    runtime: IngestionRuntime,
    actor: UploadActor,
) -> tuple[dict[str, object], bool]:
    """Returns `(view, created)`. Raises `store.IngestionStoreError` (a refusal),
    `SourceIngestionError` (a source verdict, or a transient source condition) or the FTF-0500
    errors (not found, not granted); on any raise nothing was stored."""
    fingerprint = _fingerprint(purpose, dataset_name, encoding)

    def replay(session: Session) -> store.DatasetSourceIngestion | None:
        return store.find_ingestion_by_key(
            session,
            context,
            project_id=project_id,
            connection_id=connection_id,
            idempotency_key=idempotency_key,
            request_sha256=fingerprint,
        )

    with tenant_scoped_session_for(session_factory, context) as session:
        earlier = replay(session)
        if earlier is not None:
            return ingestion_view(earlier), False
        grant = _connection(session, context, project_id, connection_id, purpose)
    record = _pin(grant, encoding, runtime)
    try:
        with tenant_scoped_session_for(session_factory, context) as session:
            row = store.create_ingestion(
                session,
                context,
                project_id=project_id,
                connection_id=connection_id,
                purpose=purpose,
                dataset_name=dataset_name,
                idempotency_key=idempotency_key,
                request_sha256=fingerprint,
                snapshot=record,
                part_size_bytes=runtime.part_bytes,
                now=runtime.clock(),
                actor=actor,
            )
            return ingestion_view(row), True
    except store.IngestionKeyConflict:
        pass
    # A concurrent create with this key won: replay it (or refuse a different request).
    with tenant_scoped_session_for(session_factory, context) as session:
        earlier = replay(session)
        if earlier is None:
            raise store.IngestionKeyConflict()
        return ingestion_view(earlier), False


@dataclass(frozen=True)
class _Plan:
    ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID]
    token: uuid.UUID
    grant: _Grant
    key: str
    snapshot_json: dict
    snapshot_sha256: str
    captured_at: str
    watermark: dict
    upload_id: str | None
    content_type: str
    encoding: str
    part_size: int
    expires_at: datetime
    cancel_requested: bool = False


def _storage(call: Callable[[], object], operation: str) -> object:
    try:
        return call()
    except S3Error as exc:
        raise UploadStorageUnavailableError(
            f"{operation}: storage answered {exc.status_code} {exc.code}"
        ) from None
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise UploadStorageUnavailableError(f"{operation}: {type(exc).__name__}") from None


def _held_parts(stored: list[dict[str, str]]) -> set[tuple[int, int, str]]:
    try:
        return {
            (int(part["PartNumber"]), int(part["Size"]), str(part["ETag"]).strip('"'))
            for part in stored
        }
    except (KeyError, ValueError):
        raise UploadStorageUnavailableError("list_parts: malformed answer") from None


def _initial(plan: _Plan) -> object:
    """A fresh copy of where this connector's extract starts."""
    start = _INITIAL_POSITION[_kind(plan.grant.source_type)]
    return list(start) if isinstance(start, list) else start


def _ensure_upload(
    runtime: IngestionRuntime, plan: _Plan, progress: ExtractProgress
) -> tuple[str, ExtractProgress]:
    """The multipart upload holding exactly the committed parts. If storage lost it (or holds
    other parts), the extract restarts from the first source byte under a new upload."""
    client, bucket = runtime.storage.client(), runtime.storage.bucket
    current = plan.upload_id
    if current is not None:
        try:
            stored = client.list_parts(bucket, plan.key, current)
        except S3Error as exc:
            if exc.status_code != 404:
                raise UploadStorageUnavailableError(f"list_parts: {exc.status_code}") from None
            stored = None
        except (OSError, urllib.error.URLError, TimeoutError):
            raise UploadStorageUnavailableError("list_parts: unreachable") from None
        if stored is not None:
            held = _held_parts(stored)
            if all((n, size, etag) in held for n, size, etag in progress.parts):
                return current, progress
            _storage(lambda: client.abort_multipart_upload(bucket, plan.key, current), "abort")
    else:
        # A step that died before its first commit may have left an upload at this key: storage
        # is the record (FTF-0501), so it is reused from part 1 rather than orphaned.
        found = find_upload_id(client, runtime.storage, _target(plan, 1, "0" * 64))
        if found is not None:
            return found, ExtractProgress(position=_initial(plan))
    upload_id = str(
        _storage(
            lambda: client.create_multipart_upload(
                bucket, plan.key, content_type=plan.content_type
            ),
            "create_multipart_upload",
        )
    )
    return upload_id, ExtractProgress(position=_initial(plan))


def _stored_digest(
    runtime: IngestionRuntime, key: str, verifier: ExtractVerifier | None
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    client = runtime.storage.client()
    try:
        # FTF-0501-F4: Range windows, never one long GET the server ends (~10 s on SeaweedFS)
        for chunk in client.stream_object_windows(
            runtime.storage.bucket, key, chunk_size=_HASH_CHUNK
        ):
            digest.update(chunk)
            size += len(chunk)
            if verifier is not None:
                verifier.update(chunk)
    except S3ObjectChanged:
        # the stored extract changed while it was hashed: it is not what was written
        raise SourceIngestionError("extract_mismatch") from None
    except S3Error as exc:
        if exc.status_code == 404:
            raise SourceIngestionError("extract_lost") from None
        raise UploadStorageUnavailableError(f"get_object: {exc.status_code}") from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise UploadStorageUnavailableError("get_object: unreachable") from None
    if verifier is not None:
        verifier.finish()
    return size, digest.hexdigest()


def _target(plan: _Plan, size: int, sha256: str) -> UploadTarget:
    return UploadTarget(
        object_key=plan.key,
        declared_size_bytes=size,
        declared_sha256=sha256,
        declared_content_type=plan.content_type,
        expires_at=plan.expires_at,
        declared_encoding=plan.encoding,
    )


def _finalize(
    runtime: IngestionRuntime,
    plan: _Plan,
    upload_id: str,
    progress: ExtractProgress,
    verifier: ExtractVerifier | None,
) -> tuple[int, str]:
    """Completes the multipart upload (an earlier step may already have), hashes what storage
    holds and runs the FTF-0501 finalize check on it."""
    client, bucket = runtime.storage.client(), runtime.storage.bucket
    parts = [(cast(int, n), str(etag)) for n, _size, etag in progress.parts]
    try:
        client.complete_multipart_upload(bucket, plan.key, upload_id, parts)
    except S3Error as exc:
        if exc.status_code != 404:  # 404: already completed by an earlier step
            raise UploadStorageUnavailableError(f"complete: {exc.status_code}") from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise UploadStorageUnavailableError("complete: unreachable") from None
    size, sha256 = _stored_digest(runtime, plan.key, verifier)
    if size != progress.bytes_written:
        raise SourceIngestionError("extract_mismatch")
    try:
        verified = verify_and_complete(
            client, runtime.storage, _target(plan, size, sha256), now=runtime.clock()
        )
    except UploadIncomplete:
        raise SourceIngestionError("extract_lost") from None
    except UploadExpired:
        raise SourceIngestionError("ingestion_expired") from None
    return verified.size_bytes, verified.sha256


def _claim(
    session_factory: SessionFactory,
    context: TenantContext,
    ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    include_held_out: bool,
    runtime: IngestionRuntime,
    actor: UploadActor,
) -> tuple[_Plan | None, dict[str, object]]:
    project_id, connection_id, ingestion_id = ids
    with tenant_scoped_session_for(session_factory, context) as session:
        row, token = store.claim_step(
            session,
            context,
            project_id=project_id,
            connection_id=connection_id,
            ingestion_id=ingestion_id,
            include_held_out=include_held_out,
            now=runtime.clock(),
            actor=actor,
        )
        view = ingestion_view(row)
        if token is None:
            return None, view
        if row.cancel_requested_at is not None:
            # Ending a cancel reads no source: no grant check (a revoked grant cannot block it).
            grant = _Grant(row.source_type, None, None)
        else:
            grant = _connection(session, context, project_id, connection_id, row.purpose)
        return (
            _Plan(
                ids=ids,
                token=token,
                grant=grant,
                key=store.extract_object_key(row),
                snapshot_json=row.snapshot_json,
                snapshot_sha256=row.snapshot_sha256,
                captured_at=row.captured_at.isoformat(),
                watermark=row.watermark_json,
                upload_id=row.extract_upload_id,
                content_type=row.extract_content_type,
                encoding=row.extract_encoding,
                part_size=row.part_size_bytes,
                expires_at=store._aware(row.expires_at),
                cancel_requested=row.cancel_requested_at is not None,
            ),
            view,
        )


Chunks = Callable[[object], Iterator[ExtractChunk]]
Cancelled = Callable[[], bool]


def _rest_reader(
    plan: _Plan,
    runtime: IngestionRuntime,
    step: StepClock,
    cancelled: Cancelled,
    summary: dict[str, int] | None = None,
) -> tuple[Chunks, ExtractVerifier | None]:
    rest = _rest(plan.grant, runtime)
    pin = rest_snapshot_from_json(plan.snapshot_json, plan.snapshot_sha256, plan.captured_at)
    rest_transport = runtime.rest_transport(rest, step)

    def pages(position: object) -> Iterator[ExtractChunk]:
        return rest_extract_chunks(
            rest,
            pin,
            rest_transport,
            position,
            step=step,
            cancelled=cancelled,
            clock=runtime.clock,
            on_end=lambda dropped: None if summary is None else summary.update(dropped=dropped),
        )

    return pages, None


def _database_reader(
    plan: _Plan,
    runtime: IngestionRuntime,
    step: StepClock,
    cancelled: Cancelled,
    summary: dict[str, int] | None = None,
) -> tuple[Chunks, ExtractVerifier | None]:
    database, address = _database(plan.grant.config_ref, plan.grant.credential_ref, runtime)
    pinned = postgres_snapshot_from_json(plan.snapshot_json, plan.snapshot_sha256, plan.captured_at)

    def rows(position: object) -> Iterator[ExtractChunk]:
        return postgres_extract_chunks(
            database, pinned, address, position, connect=runtime.connect, step=step
        )

    return rows, ExtractVerifier(pinned)


def _s3_reader(
    plan: _Plan,
    runtime: IngestionRuntime,
    step: StepClock,
    cancelled: Cancelled,
    summary: dict[str, int] | None = None,
) -> tuple[Chunks, ExtractVerifier | None]:
    grant = _grant(plan.grant.config_ref, plan.grant.credential_ref, runtime)
    snapshot = snapshot_from_json(plan.snapshot_json, plan.snapshot_sha256, plan.captured_at)
    transport = runtime.transport(grant, step)

    def objects(position: object) -> Iterator[ExtractChunk]:
        return s3_extract_chunks(grant, snapshot, transport, position)

    return objects, None


_READERS: dict[
    str,
    Callable[
        [_Plan, IngestionRuntime, StepClock, Cancelled, dict[str, int] | None],
        tuple[Chunks, ExtractVerifier | None],
    ],
] = {
    "s3": _s3_reader,
    "database": _database_reader,
    "rest": _rest_reader,
}


def _reader(
    plan: _Plan,
    runtime: IngestionRuntime,
    step: StepClock,
    cancelled: Cancelled,
    summary: dict[str, int] | None = None,
) -> tuple[Chunks, ExtractVerifier | None]:
    """How this step reads the source, and how the stored extract is checked at the end;
    `summary` receives what a connector reports when its export ends."""
    return _READERS[_kind(plan.grant.source_type)](plan, runtime, step, cancelled, summary)


def _cancel_requested(
    session_factory: SessionFactory, context: TenantContext, ids: tuple[uuid.UUID, ...]
) -> Cancelled:
    """Asks the row, at a page boundary, whether a cancel was requested since the claim."""

    def asked() -> bool:
        project_id, connection_id, ingestion_id = ids
        with tenant_scoped_session_for(session_factory, context) as session:
            row = store.get_ingestion(
                session,
                context,
                project_id=project_id,
                connection_id=connection_id,
                ingestion_id=ingestion_id,
                include_held_out=True,
            )
            return row.cancel_requested_at is not None

    return asked


def _advance(
    session_factory: SessionFactory,
    context: TenantContext,
    plan: _Plan,
    runtime: IngestionRuntime,
    actor: UploadActor,
) -> dict[str, object]:
    if getattr(plan, "cancel_requested", False):
        # A cancel asked for while no step held the lease after all (it expired): end it now.
        raise store.IngestionCancelled()
    step = runtime.step_clock()
    summary: dict[str, int] = {}
    chunks_from, verifier = _reader(
        plan, runtime, step, _cancel_requested(session_factory, context, plan.ids), summary
    )
    progress = ExtractProgress.from_json(plan.watermark)
    client, bucket = runtime.storage.client(), runtime.storage.bucket
    if not progress.done:
        upload_id, progress = _ensure_upload(runtime, plan, progress)
    elif plan.upload_id is None:
        raise SourceIngestionError("watermark_invalid")
    else:
        upload_id = plan.upload_id

    def upload_part(number: int, data: bytes) -> str:
        return str(
            _storage(
                lambda: client.upload_part(bucket, plan.key, upload_id, number, data), "upload_part"
            )
        )

    def commit(current: ExtractProgress) -> None:
        if current.done and "dropped" in summary:
            current.duplicates_total = summary["dropped"]
        with tenant_scoped_session_for(session_factory, context) as session:
            store.commit_progress(
                session,
                context,
                row_ids=plan.ids,
                token=plan.token,
                watermark=current.to_json(),
                upload_id=str(upload_id),
                now=runtime.clock(),
            )

    progress = advance_extract(
        chunks_from,
        progress,
        part_bytes=plan.part_size,
        max_parts=runtime.max_parts_per_step,
        upload_part=upload_part,
        commit=commit,
        should_stop=step.past_soft_stop,
    )
    if not progress.done:
        with tenant_scoped_session_for(session_factory, context) as session:
            row = store.release(
                session, context, row_ids=plan.ids, token=plan.token, now=runtime.clock()
            )
            return ingestion_view(row)
    size, sha256 = _finalize(runtime, plan, str(upload_id), progress, verifier)
    with tenant_scoped_session_for(session_factory, context) as session:
        row = store.complete_ingestion(
            session,
            context,
            row_ids=plan.ids,
            token=plan.token,
            size_bytes=size,
            sha256=sha256,
            now=runtime.clock(),
            actor=actor,
        )
        return ingestion_view(row)


def run_ingestion_step(
    session_factory: SessionFactory,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    include_held_out: bool,
    runtime: IngestionRuntime,
    actor: UploadActor,
) -> dict[str, object]:
    """Runs one bounded step and returns the ingestion as it now stands. Raises
    `store.IngestionStoreError` only for `not_found`, `ingestion_in_progress` and `lease_lost`;
    every source or storage outcome is recorded on the row instead."""
    ids = (project_id, connection_id, ingestion_id)
    plan, view = _claim(session_factory, context, ids, include_held_out, runtime, actor)
    if plan is None:
        return view
    retry_after: float | None = None
    try:
        return _advance(session_factory, context, plan, runtime, actor)
    except (store.IngestionCancelled, IngestionCancelledAtPage):
        return _end_cancelled(session_factory, context, plan, runtime, actor)
    except SourceIngestionError as exc:
        code, transient, retry_after = exc.code, exc.transient, exc.retry_after
    except UploadStorageUnavailableError:
        code, transient = "storage_unavailable", True
    except UploadRejection as exc:
        code, transient = exc.reason, False
    except DatasetSourceAuthorizationError:
        code, transient = "source_revoked", False
    except DatasetVersionConflictError:
        code, transient = "dataset_version_conflict", True
    except Exception as exc:  # noqa: BLE001 -- a row is never left leased without a code (Law 17)
        # Only the exception's type is logged: its text may carry source content.
        _log.error("dataset source ingestion step failed: %s", type(exc).__name__)
        code, transient = "internal_error", True
        # FTF-LOOP-2-T-W: a busy database (a lock wait or, FTF-LOOP-2-T-F3/A1, a statement past
        # the API's bound, or no free pooled connection) is said as such, and retried after one
        # lock-wait bound -- still blocked and transient, never failed (Law 17).
        if is_database_busy(exc) or isinstance(exc, PoolTimeoutError):
            code, retry_after = DATABASE_BUSY, float(DATABASE_BUSY_RETRY_AFTER_SECONDS)
    if not transient:
        try:
            abort_upload(runtime.storage.client(), runtime.storage, _target(plan, 1, "0" * 64))
        except UploadStorageUnavailableError:
            pass  # the 24 h sweeper removes what is left (Section 67.5)
    try:
        with tenant_scoped_session_for(session_factory, context) as session:
            row = store.record_outcome(
                session,
                context,
                row_ids=plan.ids,
                token=plan.token,
                code=code,
                transient=transient,
                now=runtime.clock(),
                actor=actor,
                stalled_from=plan.watermark,
                retry_after=retry_after,
            )
            return ingestion_view(row)
    except store.IngestionCancelled:
        # A cancel requested while this step ran wins over the step's own outcome: the row ends
        # `cancelled` now, never left leased (FTF-H012-P4 review r1).
        return _end_cancelled(session_factory, context, plan, runtime, actor)


def _remove_extract(runtime: IngestionRuntime, plan_key: _Plan) -> None:
    try:
        abort_upload(runtime.storage.client(), runtime.storage, _target(plan_key, 1, "0" * 64))
    except UploadStorageUnavailableError:
        pass  # the 24 h sweeper removes what is left (Section 67.5); nothing is published


def _end_cancelled(
    session_factory: SessionFactory,
    context: TenantContext,
    plan: _Plan,
    runtime: IngestionRuntime,
    actor: UploadActor,
) -> dict[str, object]:
    """A requested cancel reached this step: remove the partial (or just completed) extract,
    then end the ingestion `cancelled`. No Dataset version exists for it."""
    _remove_extract(runtime, plan)
    with tenant_scoped_session_for(session_factory, context) as session:
        row = store.finish_cancelled(
            session, context, row_ids=plan.ids, token=plan.token, now=runtime.clock(), actor=actor
        )
        return ingestion_view(row)


# SQLSTATE of a CHECK constraint, and of the ingestion guard trigger (migrations 0050, 0061).
CHECK_VIOLATION = "23514"
# The refusals that mean "this row is already final" (migration 0061).
FINAL_ROW_REFUSALS = frozenset(
    {"tr_dataset_source_ingestions_update_guard_final", "ck_dataset_source_ingestions_cancel"}
)


def cancel_ingestion(
    session_factory: SessionFactory,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    ingestion_id: uuid.UUID,
    include_held_out: bool,
    runtime: IngestionRuntime | None,
    actor: UploadActor,
    now: datetime | None = None,
) -> dict[str, object]:
    """FTF-H012-P4: cancels an ingestion. Raises `store.IngestionStoreError`: `not_found` (no such
    row for this caller) or `ingestion_not_cancellable` (final, or already cancelled).

    The row lock in `store.request_cancel` decides the race with a completing step. Should the
    database still refuse the write because the row is already final -- the final-state trigger
    or `ck_dataset_source_ingestions_cancel`, SQLSTATE 23514 with one of `FINAL_ROW_REFUSALS` --
    it is the same typed refusal, never an untyped error (FTF-H012-P4-F1). Any other refusal
    (the frozen-column guard, another CHECK) propagates: it is a bug, not a race."""
    try:
        with tenant_scoped_session_for(session_factory, context) as session:
            row, ended = store.request_cancel(
                session,
                context,
                project_id=project_id,
                connection_id=connection_id,
                ingestion_id=ingestion_id,
                include_held_out=include_held_out,
                now=now or datetime.now(UTC),
                actor=actor,
            )
            view = ingestion_view(row)
            key = store.extract_object_key(row)
            expires_at = store._aware(row.expires_at)
            content_type, encoding = row.extract_content_type, row.extract_encoding
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if (
            getattr(exc.orig, "sqlstate", None) != CHECK_VIOLATION
            or getattr(diag, "constraint_name", None) not in FINAL_ROW_REFUSALS
        ):
            raise  # any other refusal is a bug to see, never a lost race
        raise store.IngestionStoreError("ingestion_not_cancellable") from exc
    if ended and runtime is not None:
        try:
            abort_upload(
                runtime.storage.client(),
                runtime.storage,
                UploadTarget(
                    object_key=key,
                    declared_size_bytes=1,
                    declared_sha256="0" * 64,
                    declared_content_type=content_type,
                    expires_at=expires_at,
                    declared_encoding=encoding,
                ),
            )
        except UploadStorageUnavailableError:
            pass  # the 24 h sweeper removes what is left; nothing was published
    return view
