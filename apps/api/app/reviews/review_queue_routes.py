"""Live routes for the review queue, its items and reviewer responses (FTF-R006-P5a, Section
8-10, 65, 67, 77.6, 78.4; the `/projects/{id}/reviews` and `/reviews/{id}/responses` families
of Section 77.6):

    POST .../projects/{project_id}/reviews                          queue a dataset version
    GET  .../projects/{project_id}/reviews                          queues (limit, after)
    GET  .../projects/{project_id}/reviews/{queue_id}               one queue
    GET  .../projects/{project_id}/reviews/{queue_id}/items         items (limit, after_position)
    POST .../projects/{project_id}/reviews/{queue_id}/responses     a reviewer's decision
    POST .../projects/{project_id}/reviews/{queue_id}/reconcile     authenticated polling of Argilla
    POST .../projects/{project_id}/reviews/reviewers/sync           re-sync reviewer memberships

The work is the certified FTF-R006-P1b/P2 stores (`argilla_identity_store`,
`review_queue_store`); this module decides who may call them and with what, and is their live
caller.

Identity. The acting principal and organisation come ONLY from the authenticated session. The
reviewer of a response is the session's issuer and subject; no body field names a person. Every
body is an exact field set; any other field is 400 `invalid_body`.

Roles. Queue creation, reads and responses: `DATASET_SOURCE_ROLES` (ml_engineer,
workspace_admin, organization_admin) -- review is ordinary data work, and the export that turns
a review into training data (FTF-R006-P4) is admin-only. Reconcile and reviewer sync:
workspace_admin / organization_admin. A queue of another organisation or project is 404
`not_found`, byte-identical to a missing one.

Live callers this module adds:
- every response first converges the reviewer's Argilla identity and workspace membership to
  the role the session holds NOW (`ensure_reviewer_identity`, `sync_workspace_membership`), so a
  narrowed or removed role is applied before the write, never after; a revoked identity is
  refused (403 `reviewer_revoked`) and, if its Argilla-side revocation is still pending
  (`revocation_pending`), that revocation is finished first;
- `reviewers/sync` re-runs that convergence for every reviewer of the project's scope against
  the current membership table, and finishes every pending revocation -- the re-run the P1b store
  asks for whenever a member's role changes;
- `reconcile` is the authenticated reconciled polling of Section 78.4 (no webhooks): it marks
  every drifted item, which blocks export.

A response needs the dataset's values: a role that would see the item text masked is refused
(403 `reviewer_not_authorized`), so no decision is ever made blind.

Item text. An item's review text is read from Argilla at request time (never stored by the
Factory) and shown only to a role that may see the dataset's values under the FTF-H011 rule
(`dataset_visibility`): otherwise it is `{"masked": true, "chars": n}`. Argilla down is 503
`argilla_unavailable`; never an empty or invented text (Law 17).

Errors are `{"detail": "<code>"}` with the status in `ERROR_STATUS`
(05-interface.yaml `x-review-queue-error-status`); an unknown code is 500 `internal_error`.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from packages.integrations.argilla.client import (
    ArgillaClient,
    ArgillaClientError,
    ArgillaUnavailableError,
)
from packages.integrations.argilla.review_mapping import FIELD_NAME, ArgillaReviewApi
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretManagerConfigurationError,
    SecretManagerError,
)
from packages.security.url_policy import ConnectionPolicy
from sqlalchemy import text
from sqlalchemy.orm import Session
from workers.data.import_common import StrictJsonError, strict_loads

from app.auth.rbac_middleware import (
    AuthorizedContext,
    PrincipalResolver,
    Role,
    RoleLookup,
    default_principal_resolver,
    default_role_lookup,
    require_role,
)
from app.auth.tenant_isolation_query_guards import TenantContextError, execute_tenant_scoped
from app.datasets.dataset_mapping_store import (
    MappingStoreError,
    dataset_visibility,
    resolve_approved_mapping,
)
from app.datasets.dataset_object_source import DatasetObjectStorage
from app.datasets.dataset_source_connection_routes import DATASET_SOURCE_ROLES
from app.datasets.dataset_upload_store import DatasetNotFoundError, get_dataset
from app.datasets.direct_object_storage_upload import UploadStorageSettings
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.reviews import argilla_identity_store as identities
from app.reviews.argilla_threads import run_argilla_off_loop
from app.reviews.review_export_routes import (
    ArgillaBinding,
    ArgillaEndpoint,
    OwnerApiError,
    endpoint_of,
    read_org_binding,
    read_scope_binding,
    require_binding_unchanged,
)
from app.reviews.review_queue_store import (
    CODES as QUEUE_CODES,
)
from app.reviews.review_queue_store import (
    ReviewQueueError,
    create_review_queue,
    reconcile_review_queue,
    submit_review_response,
)

__all__ = ["ERROR_STATUS", "ADMIN_ROLES", "build_review_queue_router"]

_BASE = "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews"
_QUEUE = _BASE + "/{queue_id}"
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_MAX_ITEMS_LIMIT = 50  # each item's text is one Argilla read
_MAX_BODY_BYTES = 16 * 1024
ADMIN_ROLES: frozenset[Role] = frozenset({Role.WORKSPACE_ADMIN, Role.ORGANIZATION_ADMIN})
_QUEUE_FIELDS: Final = frozenset({"dataset_id"})
_RESPONSE_REQUIRED: Final = frozenset({"record_id", "decision", "expected_version"})
_RESPONSE_OPTIONAL: Final = frozenset({"rationale"})
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_ROUTE_CODES: Final = frozenset(
    {
        "not_found",
        "invalid_body",
        "request_too_large",
        "invalid_limit",
        "invalid_after",
        "reviewer_revoked",
        "reviewer_identity_orphaned",
        "argilla_capacity_exhausted",
        "argilla_binding_changed",
        "argilla_not_configured",
        "argilla_credential_unavailable",
        "storage_not_configured",
        "storage_unavailable",
        "mapping_not_found",
        "mapping_reapproval_required",
        "mapping_tampered",
    }
)
_NOT_FOUND: Final = frozenset(
    {"not_found", "queue_not_found", "review_item_not_found", "dataset_not_found"}
)
_BAD_REQUEST: Final = frozenset(
    {"invalid_body", "invalid_request", "invalid_limit", "invalid_after"}
)
_FORBIDDEN: Final = frozenset({"reviewer_not_authorized", "reviewer_revoked"})
_UNAVAILABLE: Final = frozenset(
    {
        "argilla_unavailable",
        "argilla_not_configured",
        "argilla_credential_unavailable",
        "storage_not_configured",
        "storage_unavailable",
        "source_unreadable",
        "argilla_capacity_exhausted",
    }
)


def _status_for(code: str) -> int:
    if code in _NOT_FOUND:
        return 404
    if code in _BAD_REQUEST:
        return 400
    if code in _FORBIDDEN:
        return 403
    if code == "request_too_large":
        return 413
    if code in _UNAVAILABLE:
        return 503
    return 409


ERROR_STATUS: Final[Mapping[str, int]] = {
    code: _status_for(code) for code in sorted(QUEUE_CODES | _ROUTE_CODES)
}
_MAPPING_CODES: Final[Mapping[str, str]] = {
    "dataset_not_found": "not_found",
    "purpose_not_authorized": "grant_changed",
    "mapping_not_found": "mapping_not_found",
    "mapping_tampered": "mapping_tampered",
    "source_unavailable": "storage_unavailable",
}
_QUEUE_COLUMNS = (
    "id, project_id, dataset_id, dataset_name, dataset_purpose, dataset_version, scope_id, "
    "record_count, schema_version, status, queue_snapshot_sha256, quality_report_id, "
    "quality_report_sha256, created_by, created_at, updated_at"
)
_UUID_FIELDS: Final = frozenset({"id", "project_id", "dataset_id", "scope_id", "quality_report_id"})
_TIME_FIELDS: Final = frozenset({"created_at", "updated_at"})

PolicyFactory = Callable[[], ConnectionPolicy]
OpenBaoFactory = Callable[[], OpenBaoConfig | None]
StorageFactory = Callable[[], UploadStorageSettings | None]


def _error(code: str, **extra: Any) -> JSONResponse:
    status = ERROR_STATUS.get(code)
    if status is None:
        code, status = "internal_error", 500
    return JSONResponse({"detail": code, **extra}, status_code=status)


def _argilla_code(exc: ArgillaClientError) -> str:
    return "argilla_unavailable" if isinstance(exc, ArgillaUnavailableError) else "argilla_rejected"


def _default_policy() -> ConnectionPolicy:
    from app.component_bindings.component_binding_crud import default_component_health_policy

    return default_component_health_policy(name="argilla-review-queue")


def _default_openbao() -> OpenBaoConfig | None:
    try:
        return OpenBaoConfig.from_env(os.environ)
    except SecretManagerConfigurationError:
        return None


def _default_storage() -> UploadStorageSettings | None:
    try:
        return UploadStorageSettings.from_env()
    except ValueError:
        return None


# ----------------------------------------------------------------------------------- reads


def _serialize_queue(row: Any) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for name, value in row._mapping.items():
        if value is not None and name in _UUID_FIELDS:
            value = str(value)
        elif value is not None and name in _TIME_FIELDS:
            value = value.isoformat()
        body[name] = value
    return body


def _queue_row(
    session: Session, context: TenantContext, project_id: uuid.UUID, queue_id: uuid.UUID
) -> Any:
    row = execute_tenant_scoped(
        session,
        context.organization_id,
        text(
            f"SELECT {_QUEUE_COLUMNS} FROM review_queues WHERE id = :id AND project_id = :project"
        ),
        {"id": queue_id, "project": project_id},
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="not_found")
    return row


def _item_exists(
    session: Session, context: TenantContext, queue_id: uuid.UUID, record_id: str
) -> bool:
    """The record is an item of THIS queue (already resolved within the path's project)."""
    return (
        execute_tenant_scoped(
            session,
            context.organization_id,
            text("SELECT 1 FROM review_items WHERE queue_id = :queue AND record_id = :record"),
            {"queue": queue_id, "record": record_id},
        ).first()
        is not None
    )


def _scope_record(session: Session, context: TenantContext, scope_id: uuid.UUID) -> Any:
    row = execute_tenant_scoped(
        session,
        context.organization_id,
        text(
            "SELECT id, project_id, component_binding_id, argilla_workspace_id, "
            "argilla_workspace_name FROM argilla_review_scopes WHERE id = :scope"
        ),
        {"scope": scope_id},
    ).one()
    return identities.ReviewScopeRecord(
        id=row[0],
        organization_id=context.organization_id,
        project_id=row[1],
        component_binding_id=row[2],
        argilla_workspace_id=row[3],
        argilla_workspace_name=row[4],
    )


def _parse_int(
    request: Request, name: str, default: int | None, low: int, high: int, code: str
) -> Any:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not (raw.isascii() and raw.isdigit()) or not low <= int(raw) <= high:
        raise HTTPException(status_code=400, detail=code)
    return int(raw)


def _parse_after(request: Request) -> uuid.UUID | None:
    raw = request.query_params.get("after")
    if raw is None:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_after") from exc


async def _body(
    request: Request, required: frozenset[str], optional: frozenset[str] = frozenset()
) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="request_too_large")
    try:
        payload = strict_loads(raw, max_depth=4)
    except StrictJsonError as exc:
        raise HTTPException(status_code=400, detail="invalid_body") from exc
    if type(payload) is not dict:
        raise HTTPException(status_code=400, detail="invalid_body")
    keys = set(payload)
    if not required <= keys or not keys <= required | optional:
        raise HTTPException(status_code=400, detail="invalid_body")
    return payload


# ----------------------------------------------------------------------------------- router


def build_review_queue_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
    openbao_factory: OpenBaoFactory = _default_openbao,
    storage_factory: StorageFactory = _default_storage,
    argilla_policy_factory: PolicyFactory = _default_policy,
) -> APIRouter:
    router = APIRouter()
    data_dependency = Depends(
        require_role(
            DATASET_SOURCE_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup
        )
    )
    admin_dependency = Depends(
        require_role(ADMIN_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup)
    )

    # FTF-LOOP2N-1-F2: a handler reads its binding row inside its session and resolves it (DNS,
    # OpenBao) only after the session has closed; one that writes re-reads the row first.
    def resolve_binding(binding: ArgillaBinding | None) -> ArgillaEndpoint:
        return endpoint_of(
            binding, openbao_config=openbao_factory(), policy=argilla_policy_factory()
        )

    def resolve_for_write(
        context: TenantContext, binding: ArgillaBinding | None
    ) -> ArgillaEndpoint:
        endpoint = resolve_binding(binding)
        assert binding is not None  # endpoint_of refuses a missing binding
        with tenant_scoped_session_for(session_factory, context) as session:
            require_binding_unchanged(session, context, binding)
        return endpoint

    # -- queues -----------------------------------------------------------------------------

    @router.post(_BASE)
    async def create_queue(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ctx: AuthorizedContext = data_dependency,
    ) -> JSONResponse:
        del organization_id
        payload = await _body(request, _QUEUE_FIELDS)
        raw_id = payload["dataset_id"]
        if type(raw_id) is not str or _ID_RE.fullmatch(raw_id) is None:
            return _error("invalid_body")
        dataset_id = uuid.UUID(raw_id)
        context = TenantContext.from_authorized_context(ctx)
        # FTF-LOOP1B2: only the body read runs on the loop; the rest (database, gateway, Argilla,
        # secret manager, storage) is one call off the loop -- on the Argilla handlers' own
        # bounded threads since FTF-LOOP2N-1-F1.
        return await run_argilla_off_loop(
            _create_queue_off_loop,
            ctx,
            project_id,
            dataset_id,
            context,
            org=ctx.organization_id,
            bulk=True,  # FTF-LOOP2N-1-F5: one Argilla record per item
        )

    def _create_queue_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        context: TenantContext,
    ) -> JSONResponse:
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                try:
                    _include, _reveal = dataset_visibility(
                        session,
                        context,
                        project_id=project_id,
                        dataset_id=dataset_id,
                        role=ctx.role.value,
                    )
                    dataset = get_dataset(
                        session,
                        context,
                        project_id=project_id,
                        dataset_id=dataset_id,
                        include_held_out=True,
                    )
                except (MappingStoreError, DatasetNotFoundError):
                    return _error("not_found")
                prior = execute_tenant_scoped(
                    session,
                    context.organization_id,
                    text(
                        "SELECT id, status FROM review_queues "
                        "WHERE project_id = :project AND dataset_id = :dataset"
                    ),
                    {"project": project_id, "dataset": dataset_id},
                ).first()
                if prior is not None and prior[1] == "ready":
                    row = _queue_row(session, context, project_id, prior[0])
                    return JSONResponse(dict(_serialize_queue(row), replayed=True))
                settings = storage_factory()
                if settings is None:
                    return _error("storage_not_configured")
                storage = DatasetObjectStorage(client=settings.client(), bucket=settings.bucket)
                try:
                    resolved = resolve_approved_mapping(
                        session,
                        context,
                        project_id=project_id,
                        dataset_id=dataset_id,
                        purpose=dataset.purpose,
                        storage=storage,
                        include_held_out=True,
                    )
                except MappingStoreError as exc:
                    return _error(_MAPPING_CODES.get(exc.code, "mapping_reapproval_required"))
                binding = read_org_binding(session, context)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        try:
            endpoint = resolve_for_write(context, binding)
        except OwnerApiError as exc:
            return _error(exc.code)
        try:
            identities.ensure_review_scope(
                session_factory,
                organization_id=context.organization_id,
                project_id=project_id,
                component_binding_id=endpoint.binding_id,
                client=_owner_client(endpoint),
            )
            queue = create_review_queue(
                session_factory,
                context=context,
                project_id=project_id,
                dataset_id=dataset_id,
                mapping=resolved.mapping,
                storage=storage,
                owner_api=ArgillaReviewApi(endpoint.transport()),
                actor_type="user",
                actor_id=ctx.principal.subject,
                request_id=uuid.uuid4().hex,
            )
        except ReviewQueueError as exc:
            return _error(exc.code)
        except ArgillaClientError as exc:
            return _error(_argilla_code(exc))
        with tenant_scoped_session_for(session_factory, context) as session:
            row = _queue_row(session, context, project_id, queue.id)
            body = _serialize_queue(row)
        return JSONResponse(
            dict(body, replayed=prior is not None), status_code=201 if prior is None else 200
        )

    @router.get(_BASE)
    async def list_queues(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ctx: AuthorizedContext = data_dependency,
    ) -> JSONResponse:
        del organization_id
        limit = _parse_int(request, "limit", _DEFAULT_LIMIT, 1, _MAX_LIMIT, "invalid_limit")
        after = _parse_after(request)
        context = TenantContext.from_authorized_context(ctx)
        clause = "" if after is None else "AND id > :after "
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                rows = execute_tenant_scoped(
                    session,
                    context.organization_id,
                    text(
                        f"SELECT {_QUEUE_COLUMNS} FROM review_queues WHERE project_id = :project "
                        f"{clause}ORDER BY id LIMIT :limit"
                    ),
                    {"project": project_id, "after": after, "limit": limit},
                ).all()
                items = [_serialize_queue(row) for row in rows]
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        next_after = items[-1]["id"] if len(items) == limit else None
        return JSONResponse({"items": items, "next_after": next_after})

    @router.get(_QUEUE)
    async def get_queue(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = data_dependency,
    ) -> JSONResponse:
        del organization_id
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                body = _serialize_queue(_queue_row(session, context, project_id, queue_id))
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        return JSONResponse(body)

    # -- items ------------------------------------------------------------------------------

    @router.get(_QUEUE + "/items")
    # FTF-LOOP2N-1-F1: its Argilla, OpenBao and DNS calls run on the Argilla handlers' own
    # bounded threads (was a plain def on the shared threadpool since FTF-LOOP1A).
    async def list_items(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = data_dependency,
    ) -> JSONResponse:
        del organization_id
        limit = _parse_int(request, "limit", _MAX_ITEMS_LIMIT, 1, _MAX_ITEMS_LIMIT, "invalid_limit")
        after = _parse_int(request, "after_position", -1, 0, 10**9, "invalid_after")
        return await run_argilla_off_loop(
            _list_items_off_loop, ctx, project_id, queue_id, limit, after, org=ctx.organization_id
        )

    def _list_items_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        limit: int,
        after: int,
    ) -> JSONResponse:
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_row(session, context, project_id, queue_id)
                try:
                    _include, reveal = dataset_visibility(
                        session,
                        context,
                        project_id=project_id,
                        dataset_id=queue.dataset_id,
                        role=ctx.role.value,
                    )
                except MappingStoreError:
                    return _error("not_found")
                rows = execute_tenant_scoped(
                    session,
                    context.organization_id,
                    text(
                        "SELECT i.id, i.record_id, i.batch_position, i.status, i.drift_reason, "
                        "i.record_sha256, i.argilla_record_id, r.decision, r.rationale, "
                        "r.row_version FROM review_items i LEFT JOIN review_responses r "
                        "ON r.organization_id = i.organization_id AND r.item_id = i.id "
                        "AND r.identity_id = (SELECT id FROM argilla_reviewer_identities "
                        "WHERE organization_id = :org AND issuer = :issuer AND subject = :subject) "
                        "WHERE i.queue_id = :queue AND i.batch_position > :after "
                        "ORDER BY i.batch_position LIMIT :limit"
                    ),
                    {
                        "org": context.organization_id,
                        "issuer": ctx.principal.issuer,
                        "subject": ctx.principal.subject,
                        "queue": queue.id,
                        "after": after,
                        "limit": limit,
                    },
                ).all()
                binding = read_scope_binding(session, context, scope_id=queue.scope_id)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        try:
            endpoint = resolve_binding(binding)  # a read: no re-check (FTF-LOOP2N-1-F2)
        except OwnerApiError as exc:
            return _error(exc.code)
        api = ArgillaReviewApi(endpoint.transport())
        items: list[dict[str, Any]] = []
        for row in rows:
            entry: dict[str, Any] = {
                "id": str(row.id),
                "record_id": row.record_id,
                "batch_position": row.batch_position,
                "status": row.status,
                "drift_reason": row.drift_reason,
                "record_sha256": row.record_sha256,
                "my_response": None
                if row.decision is None
                else {
                    "decision": row.decision,
                    "rationale": row.rationale,
                    "row_version": row.row_version,
                },
            }
            content: Any = None
            if row.argilla_record_id is not None:
                try:
                    record = api.get_record(row.argilla_record_id)
                except ArgillaClientError as exc:
                    return _error(_argilla_code(exc))
                value = record.fields.get(FIELD_NAME)
                content = value if type(value) is str else None
            if content is not None and not reveal:
                content = {"masked": True, "chars": len(content)}
            entry["text"] = content
            items.append(entry)
        next_after = items[-1]["batch_position"] if len(items) == limit else None
        return JSONResponse({"items": items, "next_after_position": next_after})

    # -- responses --------------------------------------------------------------------------

    @router.post(_QUEUE + "/responses")
    async def respond(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = data_dependency,
    ) -> JSONResponse:
        del organization_id
        payload = await _body(request, _RESPONSE_REQUIRED, _RESPONSE_OPTIONAL)
        record_id, decision = payload["record_id"], payload["decision"]
        rationale, expected = payload.get("rationale", ""), payload["expected_version"]
        if (
            type(record_id) is not str
            or type(decision) is not str
            or type(rationale) is not str
            or type(expected) is not int
        ):
            return _error("invalid_body")
        # FTF-LOOP2N-1: only the body read and its type checks run on the loop; the database,
        # DNS, OpenBao and Argilla work is one call on the Argilla handlers' own bounded threads.
        return await run_argilla_off_loop(
            _respond_off_loop,
            ctx,
            project_id,
            queue_id,
            record_id,
            decision,
            rationale,
            expected,
            org=ctx.organization_id,
        )

    def _respond_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        record_id: str,
        decision: str,
        rationale: str,
        expected: int,
    ) -> JSONResponse:
        context = TenantContext.from_authorized_context(ctx)
        issuer, subject = ctx.principal.issuer, ctx.principal.subject
        openbao_config = openbao_factory()
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_row(session, context, project_id, queue_id)
                if not _item_exists(session, context, queue.id, record_id):
                    # Refused before the binding, the secret or any Argilla call: a record of
                    # another queue, project or organisation answers exactly like one never
                    # issued (FTF-1504 drives this slot).
                    return _error("review_item_not_found")
                try:
                    _include, reveal = dataset_visibility(
                        session,
                        context,
                        project_id=project_id,
                        dataset_id=queue.dataset_id,
                        role=ctx.role.value,
                    )
                except MappingStoreError:
                    return _error("not_found")
                if not reveal:
                    # A decision feeds the approved export: a reviewer who may only see masked
                    # text never decides blind.
                    return _error("reviewer_not_authorized")
                binding = read_scope_binding(session, context, scope_id=queue.scope_id)
                scope = _scope_record(session, context, queue.scope_id)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        try:
            endpoint = resolve_for_write(context, binding)
        except OwnerApiError as exc:
            return _error(exc.code)
        assert openbao_config is not None  # endpoint_of refuses a missing OpenBao
        assert binding is not None  # endpoint_of refuses a missing binding
        snapshot: ArgillaBinding = binding
        client = _owner_client(endpoint)
        try:
            refused = _converge_reviewer(
                session_factory,
                context=context,
                issuer=issuer,
                subject=subject,
                role=ctx.role,
                scope=scope,
                client=client,
                openbao_config=openbao_config,
            )
            if refused is not None:
                return _error(refused)
            record = submit_review_response(
                session_factory,
                context=context,
                queue_id=queue.id,
                record_id=record_id,
                issuer=issuer,
                subject=subject,
                decision=decision,
                rationale=rationale,
                expected_version=expected,
                owner_api=ArgillaReviewApi(endpoint.transport()),
                reviewer_api_factory=lambda key: ArgillaReviewApi(endpoint.transport(key)),
                openbao_config=openbao_config,
                request_id=uuid.uuid4().hex,
                # FTF-LOOP2N-1-F2: the binding re-read inside the response's own write
                # transaction, share-locked until the Argilla write commits.
                before_write=lambda write: require_binding_unchanged(write, context, snapshot),
            )
        except OwnerApiError as exc:
            return _error(exc.code)
        except ReviewQueueError as exc:
            return _error(exc.code)
        except ArgillaClientError as exc:
            return _error(_argilla_code(exc))
        except SecretManagerError:
            return _error("argilla_credential_unavailable")
        except identities.ReviewerIdentityOrphanedError:
            return _error("reviewer_identity_orphaned")
        except identities.ArgillaIdentityError:
            return _error("reviewer_not_authorized")
        body = {
            "id": str(record.id),
            "queue_id": str(record.queue_id),
            "item_id": str(record.item_id),
            "record_id": record_id,
            "decision": record.decision,
            "rationale": record.rationale,
            "response_sha256": record.response_sha256,
            "row_version": record.row_version,
        }
        return JSONResponse(body, status_code=201 if record.row_version == 1 else 200)

    # -- reconcile and reviewer sync (admin) --------------------------------------------------

    @router.post(_QUEUE + "/reconcile")
    # FTF-LOOP2N-1-F1: its Argilla, OpenBao and DNS calls run on the Argilla handlers' own
    # bounded threads (was a plain def on the shared threadpool since FTF-LOOP1A).
    async def reconcile(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = admin_dependency,
    ) -> JSONResponse:
        del organization_id
        return await run_argilla_off_loop(
            _reconcile_off_loop, ctx, project_id, queue_id, org=ctx.organization_id, bulk=True
        )

    def _reconcile_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
    ) -> JSONResponse:
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_row(session, context, project_id, queue_id)
                binding = read_scope_binding(session, context, scope_id=queue.scope_id)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        try:
            endpoint = resolve_for_write(context, binding)
        except OwnerApiError as exc:
            return _error(exc.code)
        try:
            findings = reconcile_review_queue(
                session_factory,
                context=context,
                queue_id=queue.id,
                owner_api=ArgillaReviewApi(endpoint.transport()),
                actor_type="user",
                actor_id=ctx.principal.subject,
                request_id=uuid.uuid4().hex,
            )
        except ReviewQueueError as exc:
            return _error(exc.code)
        return JSONResponse(
            {
                "queue_id": str(queue.id),
                "drift": [
                    {
                        "item_id": None if f.item_id is None else str(f.item_id),
                        "record_id": f.record_id,
                        "reason": f.reason,
                    }
                    for f in findings
                ],
            }
        )

    @router.post(_BASE + "/reviewers/sync")
    # FTF-LOOP2N-1-F1: its Argilla, OpenBao and DNS calls run on the Argilla handlers' own
    # bounded threads (was a plain def on the shared threadpool since FTF-LOOP1A).
    async def sync_reviewers(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ctx: AuthorizedContext = admin_dependency,
    ) -> JSONResponse:
        del organization_id
        return await run_argilla_off_loop(
            _sync_reviewers_off_loop, ctx, project_id, org=ctx.organization_id, bulk=True
        )

    def _sync_reviewers_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
    ) -> JSONResponse:
        context = TenantContext.from_authorized_context(ctx)
        openbao_config = openbao_factory()
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                scope_id = execute_tenant_scoped(
                    session,
                    context.organization_id,
                    text("SELECT id FROM argilla_review_scopes WHERE project_id = :project"),
                    {"project": project_id},
                ).scalar()
                if scope_id is None:
                    return _error("not_found")
                binding = read_scope_binding(session, context, scope_id=scope_id)
                scope = _scope_record(session, context, scope_id)
                reviewers = execute_tenant_scoped(
                    session,
                    context.organization_id,
                    text(
                        "SELECT DISTINCT i.issuer, i.subject, i.id, i.status "
                        "FROM argilla_workspace_members m JOIN argilla_reviewer_identities i "
                        "ON i.organization_id = m.organization_id AND i.id = m.identity_id "
                        "WHERE m.scope_id = :scope ORDER BY i.issuer, i.subject"
                    ),
                    {"scope": scope_id},
                ).all()
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        try:
            endpoint = resolve_for_write(context, binding)
        except OwnerApiError as exc:
            return _error(exc.code)
        assert openbao_config is not None
        client = _owner_client(endpoint)
        counts = {"members": 0, "removed": 0, "revocations_completed": 0, "revoked": 0}
        try:
            for issuer, subject, identity_id, status in reviewers:
                if status != "active":
                    if identities.revocation_pending(
                        session_factory,
                        organization_id=context.organization_id,
                        identity_id=identity_id,
                    ):
                        identities.revoke_reviewer_identity(
                            session_factory,
                            organization_id=context.organization_id,
                            issuer=issuer,
                            subject=subject,
                            client=client,
                        )
                        counts["revocations_completed"] += 1
                    else:
                        counts["revoked"] += 1
                    continue
                role = role_lookup(issuer, subject, context.organization_id)
                refused = _converge_reviewer(
                    session_factory,
                    context=context,
                    issuer=issuer,
                    subject=subject,
                    role=role,
                    scope=scope,
                    client=client,
                    openbao_config=openbao_config,
                )
                counts["members" if refused is None else "removed"] += 1
        except ArgillaClientError as exc:
            # Law 17: an outage mid-sync stays visible; what already converged is reported.
            return _error(_argilla_code(exc), progress=counts)
        except SecretManagerError:
            return _error("argilla_credential_unavailable", progress=counts)
        except identities.ReviewerIdentityOrphanedError:
            return _error("reviewer_identity_orphaned", progress=counts)
        return JSONResponse({"scope_id": str(scope_id), **counts})

    return router


def _owner_client(endpoint: ArgillaEndpoint) -> ArgillaClient:
    return ArgillaClient(endpoint.url, endpoint.policy, api_key=endpoint.api_key, timeout=30.0)


def _converge_reviewer(
    session_factory: Callable[[], Session],
    *,
    context: TenantContext,
    issuer: str,
    subject: str,
    role: Role | None,
    scope: Any,
    client: ArgillaClient,
    openbao_config: OpenBaoConfig,
) -> str | None:
    """Brings one principal's Argilla identity and this scope's membership to what `role`
    entitles NOW. Returns a refusal code, or None when the principal is an active member after
    it. A revoked identity is never reactivated; its pending Argilla-side revocation is
    finished first."""
    entitled = role is not None and role in DATASET_SOURCE_ROLES
    try:
        if entitled:
            identity = identities.ensure_reviewer_identity(
                session_factory,
                organization_id=context.organization_id,
                issuer=issuer,
                subject=subject,
                client=client,
                openbao_config=openbao_config,
            )
        else:
            with tenant_scoped_session_for(session_factory, context) as session:
                found = identities._identity_row(  # noqa: SLF001 - the store's own reader
                    session, context.organization_id, issuer, subject
                )
            if found is None or found.status != "active":
                # Never entitled and never provisioned (or already revoked): nothing to converge.
                return "reviewer_not_authorized"
            identity = found
    except identities.ReviewerIdentityRevokedError:
        with tenant_scoped_session_for(session_factory, context) as session:
            identity_id = execute_tenant_scoped(
                session,
                context.organization_id,
                text(
                    "SELECT id FROM argilla_reviewer_identities WHERE organization_id = :org "
                    "AND issuer = :issuer AND subject = :subject"
                ),
                {"org": context.organization_id, "issuer": issuer, "subject": subject},
            ).scalar()
        if identity_id is not None and identities.revocation_pending(
            session_factory, organization_id=context.organization_id, identity_id=identity_id
        ):
            identities.revoke_reviewer_identity(
                session_factory,
                organization_id=context.organization_id,
                issuer=issuer,
                subject=subject,
                client=client,
            )
        return "reviewer_revoked"
    identities.sync_workspace_membership(
        session_factory,
        organization_id=context.organization_id,
        issuer=issuer,
        subject=subject,
        role=role if entitled else None,
        scope=scope,
        identity=identity,
        client=client,
    )
    return None if entitled else "reviewer_not_authorized"
