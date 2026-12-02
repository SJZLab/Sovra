"""Approved immutable export of a review queue into a new canonical dataset version
(FTF-R006-P3, Section 8-10, 65, 67, 77.5-77.6, 78.4, 80.1-80.4).

Backed by `review_exports` / `review_export_approvals` (`0046_review_exports.py`), the P2 queue
tables and the P1b identity tables. Argilla is read only through
`packages/integrations/argilla/review_mapping.py` with the provisioning key; the approval rule,
the exported line and the read digest are `packages/integrations/argilla/export.py`. The new
dataset version is written ONLY through the existing certified dataset path: an upload session
on the source dataset's own `upload` connection (`create_upload_session`), the bytes stored at
that session's key and verified by `verify_and_complete` (FTF-0501), and the version created by
`record_upload_verified_and_create_dataset` -- the only writer of `datasets`. There is no second
dataset writer here. Dataset versions are immutable (SELECT / INSERT only), and so is a completed
export (0046 trigger).

`create_review_export`, in order:

1. Refusals that write nothing: `invalid_request`; `queue_not_found`; `queue_not_ready`;
   `dataset_not_found`; `sealed_purpose_refused` (the source is not a review purpose -- the final
   suite and the baseline are never queued or exported); `target_purpose_refused` (the target is
   not `training` / `validation` / `candidate_development`); `split_role_conflict` (FTF-0519's
   `pinned_role_for_purpose`: a `candidate_development` source can only be exported as
   `candidate_development` and a free source never into a pinned evaluation role);
   `grant_changed` (the source connection no longer authorizes the source purpose, re-checked
   live through FTF-0500); `purpose_not_granted` (it does not authorize the TARGET purpose: the
   export is written on the source's own connection, so a source permission is never expanded to
   training); `quality_not_clear` (Section 78.4 poison/PII revalidation: the source's current
   resolved quality report fails `assert_clear_for_split`, or `assert_clear_for_training` for a
   training target; a missing report is not clear).
2. The export row is claimed per (queue, idempotency key). A replay of a `completed` or `failed`
   key returns that row and calls nothing; a `pending` one (an earlier outage) is resumed.
3. One database transaction holds the export row (`FOR UPDATE NOWAIT`: a concurrent run of the
   same key is `export_in_progress`), every item of the queue (`FOR SHARE`, so no response write
   can interleave) and every responding identity and active membership (`FOR SHARE`, so a revoke
   waits for the export). In it: every record and response is listed from Argilla; any drift (the
   P2 rules: an edited, replaced or missing record, an unmapped, untracked, changed or missing
   response, a record the Factory never queued, or an item already `drift`) fails the export.
   Approved records are selected by `export.is_approved` over ELIGIBLE responses (identity active
   and an active member of the queue's scope now). The source bytes are re-read through FTF-0502-P1
   (sha verified) and must give exactly the queued records again. Law 12: no approved record's
   normalized hash may be in any locked FTF-0519 `final_qualification` role in the organization
   (`sealed_content_refused`), nor in a locked role of the other role class in the project
   (`split_role_conflict`: development content into training or the reverse). A completed export
   of the same read into the same purpose is `duplicate_export`. The canonical JSONL is written
   and verified through the upload path; Argilla is listed AGAIN and must still give the same read
   digest (`export_source_changed` otherwise); the quality verdict is re-read in the same
   transaction (`quality_not_clear`, terminal); then the dataset version, the provenance rows and
   the completion commit together.

A failure after the claim leaves the row visible (Law 17): `failed` with its `failure_code` for a
verdict (drift, changed source, nothing approved, sealed content, a rejected object, a revoked
grant), or `pending` with `last_error` for an outage (`argilla_unavailable`,
`storage_unavailable`, `source_unreadable`, `dataset_version_conflict`), resumable with the same
key. Either way the transaction rolled back, so no dataset row, upload session or provenance row
exists, and the stored object is deleted best-effort. Roles are not decided here: the route layer
(FTF-R006-P4) maps `DATASET_SOURCE_ROLES` to the authenticated principal before calling in.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from packages.integrations.argilla.client import ArgillaClientError, ArgillaUnavailableError
from packages.integrations.argilla.export import (
    EXPORT_CONTENT_TYPE,
    EXPORT_MAPPING_DOCUMENT,
    EXPORT_PURPOSES,
    Approval,
    ReadItem,
    ReadResponse,
    canonical_sha256,
    export_line,
    is_approved,
    read_sha256,
)
from packages.integrations.argilla.review_mapping import ArgillaReviewApi, ArgillaReviewRecord
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from workers.data.immutable_split_manifest import (
    DEVELOPMENT_ROLES,
    TRAINING_ROLES,
    excluded_positions_sha256,
    pinned_role_for_purpose,
)
from workers.data.import_common import ImportMapping
from workers.data.quality_issue_engine import (
    QualityBlockedError,
    assert_clear_for_split,
    assert_clear_for_training,
)

from app.auth.audit_event_writer import write_audit_event
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped, tenant_scoped_session
from app.datasets.dataset_object_source import DatasetObjectStorage
from app.datasets.dataset_quality_store import (
    QualityReportNotFoundError,
    excluded_batch_positions,
    load_resolved_quality_report,
)
from app.datasets.dataset_source_connection_crud import (
    DatasetSourceAuthorizationError,
    DatasetSourceConnectionNotFoundError,
    authorize_dataset_source_purpose,
)
from app.datasets.dataset_upload_store import (
    DATASET_NAME_MAX_LENGTH,
    MAX_UPLOAD_BYTES,
    DatasetNotFoundError,
    DatasetVersionConflictError,
    UploadActor,
    UploadSessionNotFoundError,
    create_upload_session,
    get_dataset,
    get_upload_session,
    record_upload_verified_and_create_dataset,
)
from app.datasets.direct_object_storage_upload import (
    UploadExpired,
    UploadIncomplete,
    UploadRejection,
    UploadStorageSettings,
    UploadStorageUnavailableError,
    UploadTarget,
    abort_upload,
    verify_and_complete,
)
from app.db.tenant_context import TenantContext
from app.reviews.review_queue_store import (
    QUEUE_PURPOSES,
    ReviewQueueError,
    _clean_text,
    _drift_reason,
    _queue_of,
    _QueueItem,
    _read_queue_items,
)

__all__ = [
    "CODES",
    "EXPORT_MAPPING_SHA256",
    "ReviewExportError",
    "ReviewExportRecord",
    "create_review_export",
    "get_review_export",
    "locked_role_verdict",
    "target_verdict",
]

EXPORT_MAPPING_SHA256 = canonical_sha256(EXPORT_MAPPING_DOCUMENT)
_RESOURCE = "review_export"
_SOURCE_CODES = {"source_unreadable": "source_unreadable"}
# FTF-0519 role -> its role class (an exact lookup: any other role is the sealed final suite).
_ROLE_CLASS = {
    **{role: TRAINING_ROLES for role in TRAINING_ROLES},
    **{role: DEVELOPMENT_ROLES for role in DEVELOPMENT_ROLES},
}
_LOCK_NOT_AVAILABLE = "55P03"
_TERMINAL = frozenset(
    {
        "review_item_drift",
        "export_source_drift",
        "export_source_changed",
        "no_approved_records",
        "sealed_content_refused",
        "split_role_conflict",
        "duplicate_export",
        "export_too_large",
        "storage_rejected",
        "grant_changed",
        "argilla_rejected",
        "quality_not_clear",
    }
)
_TRANSIENT = frozenset(
    {"argilla_unavailable", "storage_unavailable", "source_unreadable", "dataset_version_conflict"}
)
CODES = frozenset(
    {
        "invalid_request",
        "queue_not_found",
        "queue_not_ready",
        "dataset_not_found",
        "sealed_purpose_refused",
        "target_purpose_refused",
        "purpose_not_granted",
        "idempotency_key_reused",
        "export_in_progress",
        "export_not_found",
    }
    | _TERMINAL
    | _TRANSIENT
)


class ReviewExportError(Exception):
    """`code` is one of `CODES`; the message is the code alone (never content or a key)."""

    def __init__(self, code: str) -> None:
        if code not in CODES:
            raise ValueError("unknown review export error code")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReviewExportRecord:
    id: uuid.UUID
    queue_id: uuid.UUID
    idempotency_key: str
    target_purpose: str
    target_dataset_name: str
    status: str
    failure_code: str | None
    last_error: str | None
    read_sha256: str | None
    content_sha256: str | None
    record_count: int | None
    dataset_id: uuid.UUID | None
    dataset_version: int | None
    export_mapping_sha256: str


_EXPORT_COLUMNS = (
    "id, queue_id, idempotency_key, target_purpose, target_dataset_name, status, failure_code, "
    "last_error, read_sha256, content_sha256, record_count, dataset_id, dataset_version, "
    "export_mapping_sha256"
)
_QUEUE_COLUMNS = (
    "id, project_id, dataset_id, scope_id, argilla_dataset_id, argilla_dataset_name, "
    "quality_report_id, quality_report_sha256, excluded_positions_sha256, "
    "queue_snapshot_sha256, record_count, schema_version, status"
)


class _Stop(Exception):  # noqa: N818 - internal control flow carrying a code
    """`transient` is decided once, here, by exact membership: an outage stays `pending`
    (resumable), every other code ends the export `failed`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.transient = code in _TRANSIENT


def _export_of(row: Any) -> ReviewExportRecord:
    return ReviewExportRecord(*row)


def get_review_export(
    session_factory: Callable[[], Session], *, context: TenantContext, export_id: uuid.UUID
) -> ReviewExportRecord:
    if not isinstance(export_id, uuid.UUID):
        raise ReviewExportError("invalid_request")
    with tenant_scoped_session(session_factory, context.organization_id) as session:
        row = execute_tenant_scoped(
            session,
            context.organization_id,
            text(f"SELECT {_EXPORT_COLUMNS} FROM review_exports WHERE id = :id"),
            {"id": export_id},
        ).first()
    if row is None:
        raise ReviewExportError("export_not_found")
    return _export_of(row)


# ------------------------------------------------------------------------------ refusals


def target_verdict(source_purpose: str, target_purpose: str) -> str | None:
    """`target_purpose_refused` unless the target is an export purpose; then FTF-0519's
    `pinned_role_for_purpose`: a source pinned to an evaluation role stays in it, and a free
    (training / validation) source never moves into a pinned role (`split_role_conflict`)."""
    if target_purpose not in EXPORT_PURPOSES:
        return "target_purpose_refused"
    if pinned_role_for_purpose(source_purpose) != pinned_role_for_purpose(target_purpose):
        return "split_role_conflict"
    return None


def locked_role_verdict(role: str, same_project: bool, target_purpose: str) -> str | None:
    """Law 12 for one locked FTF-0519 role that already holds an exported record's content: a
    role outside train / validation / development_eval (the final suite) is never exported from
    any project; within the project, content never crosses between the training roles and the
    development role."""
    role_class = _ROLE_CLASS.get(role)
    if role_class is None:
        return "sealed_content_refused"
    target_class = DEVELOPMENT_ROLES if pinned_role_for_purpose(target_purpose) else TRAINING_ROLES
    if same_project and role_class is not target_class:
        return "split_role_conflict"
    return None


def _quality_clear(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    target_purpose: str,
) -> bool:
    """Section 78.4: an approved export revalidates the poison/PII checks. The source's CURRENT
    resolved quality report (FTF-0517/0518) must be clear for a split, and for training when the
    target is training. A missing report is not clear."""
    try:
        report = load_resolved_quality_report(
            session, context, project_id=project_id, dataset_id=dataset_id, include_held_out=True
        )
        assert_clear_for_split(report)
        if target_purpose == "training":
            assert_clear_for_training(report)
    except (QualityReportNotFoundError, QualityBlockedError):
        return False
    return True


def _preflight(
    session: Session, context: TenantContext, queue_id: uuid.UUID, target_purpose: str
) -> tuple[Any, uuid.UUID, str]:
    """Every refusal that needs no Argilla call; nothing is written. Returns the queue, the source
    dataset's upload connection and the source purpose."""
    organization_id = context.organization_id
    row = execute_tenant_scoped(
        session,
        organization_id,
        text(f"SELECT {_QUEUE_COLUMNS} FROM review_queues WHERE id = :id"),
        {"id": queue_id},
    ).first()
    if row is None:
        raise ReviewExportError("queue_not_found")
    queue = _queue_of(organization_id, row)
    if queue.status != "ready" or queue.argilla_dataset_id is None:
        raise ReviewExportError("queue_not_ready")
    try:
        dataset = get_dataset(
            session,
            context,
            project_id=queue.project_id,
            dataset_id=queue.dataset_id,
            include_held_out=True,
        )
    except DatasetNotFoundError:
        raise ReviewExportError("dataset_not_found") from None
    if dataset.purpose not in QUEUE_PURPOSES:
        raise ReviewExportError("sealed_purpose_refused")
    verdict = target_verdict(dataset.purpose, target_purpose)
    if verdict is not None:
        raise ReviewExportError(verdict)
    try:
        upload = get_upload_session(session, context, queue.project_id, dataset.upload_session_id)
        connection_id = upload.dataset_source_connection_id
        authorize_dataset_source_purpose(
            session, context, queue.project_id, connection_id, dataset.purpose
        )
    except (
        DatasetSourceAuthorizationError,
        DatasetSourceConnectionNotFoundError,
        UploadSessionNotFoundError,
    ):
        raise ReviewExportError("grant_changed") from None
    try:
        authorize_dataset_source_purpose(
            session, context, queue.project_id, connection_id, target_purpose
        )
    except DatasetSourceAuthorizationError:
        raise ReviewExportError("purpose_not_granted") from None
    if not _quality_clear(session, context, queue.project_id, queue.dataset_id, target_purpose):
        raise ReviewExportError("quality_not_clear")
    return queue, connection_id, dataset.purpose


def _claim(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    queue: Any,
    idempotency_key: str,
    target_purpose: str,
    dataset_name: str,
    actor_id: str,
) -> ReviewExportRecord:
    with tenant_scoped_session(session_factory, organization_id) as session:
        execute_tenant_scoped(
            session,
            organization_id,
            text(
                "INSERT INTO review_exports (organization_id, project_id, queue_id, "
                "idempotency_key, target_purpose, target_dataset_name, export_mapping_sha256, "
                "created_by) VALUES (:org, :project, :queue, :key, :purpose, :name, :mapping, "
                ":actor) ON CONFLICT (organization_id, queue_id, idempotency_key) DO NOTHING"
            ),
            {
                "org": organization_id,
                "project": queue.project_id,
                "queue": queue.id,
                "key": idempotency_key,
                "purpose": target_purpose,
                "name": dataset_name,
                "mapping": EXPORT_MAPPING_SHA256,
                "actor": actor_id,
            },
        )
        row = execute_tenant_scoped(
            session,
            organization_id,
            text(
                f"SELECT {_EXPORT_COLUMNS} FROM review_exports "
                "WHERE queue_id = :queue AND idempotency_key = :key"
            ),
            {"queue": queue.id, "key": idempotency_key},
        ).one()
    record = _export_of(row)
    if (record.target_purpose, record.target_dataset_name) != (target_purpose, dataset_name):
        raise ReviewExportError("idempotency_key_reused")
    return record


# ------------------------------------------------------------------------------- the read


@dataclass(frozen=True)
class _Read:
    digest: str
    approved: dict[str, list[tuple[Approval, uuid.UUID, uuid.UUID]]]
    items: list[dict[str, Any]]


def _read_argilla(
    owner_api: ArgillaReviewApi, dataset_id: str
) -> dict[str | None, ArgillaReviewRecord]:
    try:
        records = owner_api.list_records(dataset_id)
    except ArgillaUnavailableError:
        raise _Stop("argilla_unavailable") from None
    except ArgillaClientError:
        raise _Stop("argilla_rejected") from None
    return {record.external_id: record for record in records}


def _read(
    session: Session,
    organization_id: uuid.UUID,
    queue: Any,
    owner_api: ArgillaReviewApi,
) -> _Read:
    items = [
        dict(row._mapping)
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT id, record_id, batch_position, group_id, record_sha256, fields_sha256, "
                "status, argilla_record_id FROM review_items WHERE queue_id = :queue "
                "ORDER BY batch_position FOR SHARE"
            ),
            {"queue": queue.id},
        )
    ]
    responses = [
        dict(row._mapping)
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT r.id, r.item_id, r.identity_id, r.decision, r.response_sha256, "
                "r.argilla_response_id, i.argilla_user_id, i.status AS identity_status, "
                "i.argilla_user_deleted_at IS NOT NULL AS user_deleted "
                "FROM review_responses r JOIN argilla_reviewer_identities i "
                "ON i.organization_id = r.organization_id AND i.id = r.identity_id "
                "WHERE r.queue_id = :queue ORDER BY r.id FOR SHARE OF r, i"
            ),
            {"queue": queue.id},
        )
    ]
    members = {
        row[0]
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT identity_id FROM argilla_workspace_members "
                "WHERE scope_id = :scope AND status = 'active' FOR SHARE"
            ),
            {"scope": queue.scope_id},
        )
    }
    mapped_users = {
        row[0]: str(row[1])
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT argilla_user_id, id FROM argilla_reviewer_identities "
                "WHERE organization_id = :org"
            ),
            {"org": organization_id},
        )
    }
    if any(item["status"] != "pending" for item in items):
        raise _Stop("review_item_drift")
    by_external = _read_argilla(owner_api, queue.argilla_dataset_id)
    if by_external.keys() - {item["record_id"] for item in items}:
        raise _Stop("export_source_drift")  # a record the Factory never queued
    by_item: dict[uuid.UUID, list[Mapping[str, Any]]] = {}
    for response in responses:
        by_item.setdefault(response["item_id"], []).append(response)
    read_items: list[ReadItem] = []
    approved: dict[str, list[tuple[Approval, uuid.UUID, uuid.UUID]]] = {}
    for item in items:
        record = by_external.get(item["record_id"])
        rows = by_item.get(item["id"], [])
        # What Argilla is still expected to hold: every recorded response whose reviewer's real
        # Argilla user was not deleted by a revoke (P2 `_item_responses`).
        expected = {
            str(r["identity_id"]): {
                "argilla_response_id": r["argilla_response_id"],
                "response_sha256": r["response_sha256"],
            }
            for r in rows
            if not r["user_deleted"]
        }
        if _drift_reason(item, record, expected, mapped_users) is not None:
            raise _Stop("export_source_drift")
        assert record is not None  # a missing record is drift above
        read_items.append(
            ReadItem(
                record_id=item["record_id"],
                record_sha256=item["record_sha256"],
                argilla_record_id=record.id,
                status=item["status"],
                responses=tuple(
                    ReadResponse(
                        id=r.id,
                        user_id=r.user_id,
                        submitted=r.submitted,
                        decision=r.decision,
                        rationale_sha256=hashlib.sha256(
                            (r.rationale or "").encode("utf-8")
                        ).hexdigest(),
                    )
                    for r in record.responses
                ),
            )
        )

        def eligible(row: Mapping[str, Any]) -> bool:
            return row["identity_status"] == "active" and row["identity_id"] in members

        if is_approved((r["decision"], eligible(r)) for r in rows):
            approved[item["record_id"]] = [
                (
                    Approval(
                        identity_id=str(r["identity_id"]),
                        argilla_user_id=r["argilla_user_id"],
                        argilla_response_id=r["argilla_response_id"],
                        response_sha256=r["response_sha256"],
                    ),
                    r["id"],
                    r["identity_id"],
                )
                for r in rows
                if r["decision"] == "accept" and eligible(r)
            ]
    digest = read_sha256(
        queue_id=str(queue.id),
        queue_snapshot_sha256=queue.queue_snapshot_sha256,
        argilla_dataset_id=queue.argilla_dataset_id,
        items=read_items,
        approved=approved.keys(),
    )
    return _Read(digest=digest, approved=approved, items=items)


def _source_items(
    session: Session,
    context: TenantContext,
    queue: Any,
    items: Sequence[Mapping[str, Any]],
    mapping: ImportMapping,
    storage: DatasetObjectStorage,
) -> dict[str, _QueueItem]:
    """The source re-read through FTF-0502-P1: it must give exactly the queued records again."""
    excluded = excluded_batch_positions(
        session,
        context,
        project_id=queue.project_id,
        dataset_id=queue.dataset_id,
        include_held_out=True,
    )
    if excluded_positions_sha256(excluded) != queue.excluded_positions_sha256:
        raise _Stop("export_source_changed")
    try:
        read = _read_queue_items(
            session,
            context,
            project_id=queue.project_id,
            dataset_id=queue.dataset_id,
            mapping=mapping,
            storage=storage,
            excluded=frozenset(excluded),
            keep_content=True,
        )
    except ReviewQueueError as exc:
        # An unreadable source is an outage (resumable); any other refusal of the re-read means
        # the bytes no longer give the queued records.
        raise _Stop(_SOURCE_CODES.get(exc.code, "export_source_changed")) from None
    by_id = {item.record_id: item for item in read}
    if by_id.keys() != {item["record_id"] for item in items}:
        raise _Stop("export_source_changed")
    for item in items:
        found = by_id[item["record_id"]]
        if (found.record_sha256, found.group_id, found.fields_sha256) != (
            item["record_sha256"],
            item["group_id"],
            item["fields_sha256"],
        ):
            raise _Stop("export_source_changed")
    return by_id


def _check_split_isolation(
    session: Session,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    target_purpose: str,
    hashes: list[str],
) -> None:
    """Law 12 against every locked FTF-0519 manifest: sealed final content is never exported (any
    project of the organization), and content locked in the other role class of this project
    (development <-> training) never crosses over."""
    for role, manifest_project in execute_tenant_scoped(
        session,
        organization_id,
        text(
            "SELECT DISTINCT a.role, m.project_id FROM dataset_split_assignments a "
            "JOIN dataset_split_manifests m ON m.organization_id = a.organization_id "
            "AND m.id = a.manifest_id WHERE a.organization_id = :org "
            "AND m.status = 'locked' AND a.normalized_sha256 = ANY(:hashes) "
            "ORDER BY a.role, m.project_id"
        ),
        {"org": organization_id, "hashes": hashes},
    ):
        verdict = locked_role_verdict(role, manifest_project == project_id, target_purpose)
        if verdict is not None:
            raise _Stop(verdict)


# ------------------------------------------------------------------------------ the write


def _write_object(settings: UploadStorageSettings, target: UploadTarget, body: bytes) -> None:
    client = settings.client()
    try:
        client.put_object(settings.bucket, target.object_key, body)
    except Exception:  # noqa: BLE001 - any storage failure is the same visible outage
        raise _Stop("storage_unavailable") from None
    try:
        verify_and_complete(client, settings, target)
    except UploadRejection:
        raise _Stop("storage_rejected") from None
    except (UploadStorageUnavailableError, UploadIncomplete, UploadExpired):
        raise _Stop("storage_unavailable") from None


def _abort_best_effort(settings: UploadStorageSettings, target: UploadTarget) -> None:
    try:
        abort_upload(settings.client(), settings, target)
    except Exception:  # noqa: BLE001, S110 - the outage is already the reported failure
        pass


def _run(
    session_factory: Callable[[], Session],
    context: TenantContext,
    *,
    export: ReviewExportRecord,
    queue: Any,
    connection_id: uuid.UUID,
    mapping: ImportMapping,
    storage: DatasetObjectStorage,
    upload_storage: UploadStorageSettings,
    owner_api: ArgillaReviewApi,
    actor: UploadActor,
    written: list[UploadTarget],
) -> ReviewExportRecord:
    organization_id = context.organization_id
    with tenant_scoped_session(session_factory, organization_id) as session:
        try:
            locked = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    f"SELECT {_EXPORT_COLUMNS} FROM review_exports WHERE id = :id "
                    "FOR UPDATE NOWAIT"
                ),
                {"id": export.id},
            ).one()
        except OperationalError as exc:
            if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                raise ReviewExportError("export_in_progress") from None
            raise
        current = _export_of(locked)
        if current.status != "pending":
            return current
        read = _read(session, organization_id, queue, owner_api)
        if not read.approved:
            raise _Stop("no_approved_records")
        duplicate = execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT 1 FROM review_exports WHERE queue_id = :queue AND status = 'completed' "
                "AND target_purpose = :purpose AND read_sha256 = :digest"
            ),
            {"queue": queue.id, "purpose": export.target_purpose, "digest": read.digest},
        ).first()
        if duplicate is not None:
            raise _Stop("duplicate_export")
        sources = _source_items(session, context, queue, read.items, mapping, storage)
        exported = [item for item in read.items if item["record_id"] in read.approved]
        _check_split_isolation(
            session,
            organization_id,
            queue.project_id,
            export.target_purpose,
            sorted({item["record_sha256"] for item in exported}),
        )
        lines: list[bytes] = []
        for item in exported:
            source = sources[item["record_id"]]
            assert source.content is not None  # keep_content=True
            lines.append(
                export_line(
                    content=source.content,
                    group_id=item["group_id"],
                    record_id=item["record_id"],
                    record_sha256=item["record_sha256"],
                    approvals=[a for a, _r, _i in read.approved[item["record_id"]]],
                )
            )
        body = b"".join(lines)
        if len(body) > MAX_UPLOAD_BYTES:
            raise _Stop("export_too_large")
        content_sha256 = hashlib.sha256(body).hexdigest()
        try:
            opened = create_upload_session(
                session,
                context,
                project_id=queue.project_id,
                connection_id=connection_id,
                purpose=export.target_purpose,
                declared_size_bytes=len(body),
                declared_sha256=content_sha256,
                declared_content_type=EXPORT_CONTENT_TYPE,
                max_bytes=len(body),
                actor=actor,
            )
        except (DatasetSourceAuthorizationError, DatasetSourceConnectionNotFoundError):
            raise _Stop("grant_changed") from None
        target = UploadTarget(
            object_key=opened.object_key,
            declared_size_bytes=opened.declared_size_bytes,
            declared_sha256=opened.declared_sha256,
            declared_content_type=opened.declared_content_type,
            expires_at=opened.expires_at,
            declared_encoding=opened.declared_encoding,
        )
        written.append(target)
        _write_object(upload_storage, target, body)
        # Drift between read and write: Argilla must still hold exactly what was read. Any
        # difference, drift included, is a change after the read.
        try:
            again = _read(session, organization_id, queue, owner_api)
        except _Stop as stop:
            if stop.transient:
                raise
            raise _Stop("export_source_changed") from None
        if again != read:
            raise _Stop("export_source_changed")
        # The quality verdict is re-read in the transaction that writes the version: a report
        # that turned blocking after the pre-claim check ends the export `failed`.
        if not _quality_clear(
            session, context, queue.project_id, queue.dataset_id, export.target_purpose
        ):
            raise _Stop("quality_not_clear")
        try:
            dataset = record_upload_verified_and_create_dataset(
                session,
                context,
                project_id=queue.project_id,
                upload_session_id=opened.id,
                dataset_name=export.target_dataset_name,
                verified_size_bytes=len(body),
                verified_sha256=content_sha256,
                verified_content_type=EXPORT_CONTENT_TYPE,
                actor=actor,
            )
        except DatasetSourceAuthorizationError:
            raise _Stop("grant_changed") from None
        except DatasetVersionConflictError:
            raise _Stop("dataset_version_conflict") from None
        for position, (item, line) in enumerate(zip(exported, lines, strict=True)):
            line_sha = hashlib.sha256(line).hexdigest()
            for approval, response_id, identity_id in read.approved[item["record_id"]]:
                execute_tenant_scoped(
                    session,
                    organization_id,
                    text(
                        "INSERT INTO review_export_approvals (organization_id, export_id, "
                        "queue_id, item_id, response_id, identity_id, record_id, record_sha256, "
                        "line_position, line_sha256, decision, response_sha256, "
                        "argilla_response_id, argilla_user_id) VALUES (:org, :export, :queue, "
                        ":item, :response, :identity, :record_id, :record_sha, :position, "
                        ":line_sha, 'accept', :response_sha, :argilla_response, :argilla_user)"
                    ),
                    {
                        "org": organization_id,
                        "export": export.id,
                        "queue": queue.id,
                        "item": item["id"],
                        "response": response_id,
                        "identity": identity_id,
                        "record_id": item["record_id"],
                        "record_sha": item["record_sha256"],
                        "position": position,
                        "line_sha": line_sha,
                        "response_sha": approval.response_sha256,
                        "argilla_response": approval.argilla_response_id,
                        "argilla_user": approval.argilla_user_id,
                    },
                )
        try:
            row = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE review_exports SET status = 'completed', last_error = NULL, "
                    "read_sha256 = :read, content_sha256 = :content, record_count = :count, "
                    "upload_session_id = :upload, dataset_id = :dataset, "
                    "dataset_version = :version, completed_at = now(), updated_at = now() "
                    f"WHERE id = :id AND status = 'pending' RETURNING {_EXPORT_COLUMNS}"
                ),
                {
                    "read": read.digest,
                    "content": content_sha256,
                    "count": len(exported),
                    "upload": opened.id,
                    "dataset": dataset.id,
                    "version": dataset.version,
                    "id": export.id,
                },
            ).one()
        except IntegrityError:
            # The partial unique index: a concurrent export of the same read won.
            raise _Stop("duplicate_export") from None
        write_audit_event(
            session,
            organization_id=organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action="review_export.completed",
            resource_type=_RESOURCE,
            resource_id=str(export.id),
            request_id=actor.request_id,
            details={
                "queue_id": str(queue.id),
                "dataset_id": str(dataset.id),
                "target_purpose": export.target_purpose,
                "record_count": len(exported),
                "read_sha256": read.digest,
                "content_sha256": content_sha256,
            },
        )
        session.flush()
        return _export_of(row)


def _record_stop(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    export_id: uuid.UUID,
    stop: _Stop,
    actor: UploadActor,
) -> None:
    """A verdict ends the export `failed`; an outage keeps it `pending` with `last_error`."""
    code = stop.code
    with tenant_scoped_session(session_factory, organization_id) as session:
        if not stop.transient:
            changed = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE review_exports SET status = 'failed', failure_code = :code, "
                    "updated_at = now() WHERE id = :id AND status = 'pending' RETURNING id"
                ),
                {"code": code, "id": export_id},
            ).first()
            if changed is not None:
                write_audit_event(
                    session,
                    organization_id=organization_id,
                    actor_type=actor.actor_type,
                    actor_id=actor.actor_id,
                    action="review_export.failed",
                    resource_type=_RESOURCE,
                    resource_id=str(export_id),
                    request_id=actor.request_id,
                    details={"failure_code": code},
                )
        else:
            execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE review_exports SET last_error = :code, updated_at = now() "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {"code": code, "id": export_id},
            )


def create_review_export(
    session_factory: Callable[[], Session],
    *,
    context: TenantContext,
    queue_id: uuid.UUID,
    idempotency_key: str,
    target_purpose: str,
    dataset_name: str,
    mapping: ImportMapping,
    storage: DatasetObjectStorage,
    upload_storage: UploadStorageSettings,
    owner_api: ArgillaReviewApi,
    actor_type: str,
    actor_id: str,
    request_id: str,
) -> ReviewExportRecord:
    """Exports the approved records of one ready queue into a new immutable dataset version of
    `target_purpose` named `dataset_name` (see the module docstring). `mapping` is the mapping the
    queue was built with; the re-read must reproduce every queued record hash, so a different one
    is `export_source_changed`. Raises `ReviewExportError`; a failure after the claim is also
    stored on the export row."""
    if (
        not isinstance(queue_id, uuid.UUID)
        or not isinstance(mapping, ImportMapping)
        or not isinstance(storage, DatasetObjectStorage)
        or not isinstance(upload_storage, UploadStorageSettings)
        or not isinstance(owner_api, ArgillaReviewApi)
        or type(target_purpose) is not str
    ):
        raise ReviewExportError("invalid_request")
    try:
        idempotency_key = _clean_text(idempotency_key, 128)
        dataset_name = _clean_text(dataset_name, DATASET_NAME_MAX_LENGTH)
        actor = UploadActor(
            _clean_text(actor_type, 32), _clean_text(actor_id, 200), _clean_text(request_id, 128)
        )
    except ReviewQueueError:
        raise ReviewExportError("invalid_request") from None
    organization_id = context.organization_id
    with tenant_scoped_session(session_factory, organization_id) as session:
        queue, connection_id, _source_purpose = _preflight(
            session, context, queue_id, target_purpose
        )
    export = _claim(
        session_factory,
        organization_id,
        queue=queue,
        idempotency_key=idempotency_key,
        target_purpose=target_purpose,
        dataset_name=dataset_name,
        actor_id=actor.actor_id,
    )
    if export.status != "pending":
        return export
    written: list[UploadTarget] = []
    try:
        return _run(
            session_factory,
            context,
            export=export,
            queue=queue,
            connection_id=connection_id,
            mapping=mapping,
            storage=storage,
            upload_storage=upload_storage,
            owner_api=owner_api,
            actor=actor,
            written=written,
        )
    except _Stop as stop:
        for target in written:
            _abort_best_effort(upload_storage, target)
        _record_stop(session_factory, organization_id, export.id, stop, actor)
        raise ReviewExportError(stop.code) from None
    except BaseException:
        # Anything unexpected rolled the transaction back too: never leave the bytes behind.
        for target in written:
            _abort_best_effort(upload_storage, target)
        raise
