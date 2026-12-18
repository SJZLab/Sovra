"""Live routes for the approved immutable review export (FTF-R006-P4, Section 8-10, 65, 67,
77.5-77.6, 78.4, 80.1-80.4; the `/reviews/{id}/exports` family of Section 77.6):

    POST .../projects/{project_id}/reviews/{queue_id}/exports              create (Idempotency-Key)
    GET  .../projects/{project_id}/reviews/{queue_id}/exports              list (limit, after)
    GET  .../projects/{project_id}/reviews/{queue_id}/exports/{export_id}  one export

`{queue_id}` is a review queue (FTF-R006-P2): the review resource of Section 77.6. The work is the
certified FTF-R006-P3 store (`review_export_store.create_review_export`); this module only decides
who may call it and with what.

Identity. The acting identity and organisation come ONLY from the authenticated session
(`require_role`: the session principal and its DB-backed membership role for the path
organisation). The body is exactly `{"target_purpose", "dataset_name"}`: any other field (an
`actor_id`, `created_by`, `issuer`, `subject`, `organization_id`, `project_id` ...) is 400
`invalid_body`, never read. The export's `created_by` and every audit row carry the principal's
subject.

Roles. Reads: `DATASET_SOURCE_ROLES` (ml_engineer, workspace_admin, organization_admin). Create:
workspace_admin or organization_admin -- turning reviewed records into a new training-side dataset
version is the same class of decision as approving a split manifest or a field mapping, which
need the admin roles too (an ml_engineer is 403). Any other role is 403; no session is 401.

No existence leak. A queue or export of another organisation (the tenant-scoped session never sees
it), of another project, or of another queue is 404 `not_found`, byte-identical to a missing id.

Live dependencies, all resolved server-side, never from the request:
- the field mapping is the source dataset's approved FTF-H011 mapping (`resolve_approved_mapping`);
  the P3 re-read must reproduce every queued record hash with it, so a different mapping can only
  fail the export (`export_source_changed`), never change what is exported;
- the Argilla provisioning key and endpoint come from the queue scope's own FTF-R002 component
  binding (`argilla_review_scopes.component_binding_id`): an `internal_service` binding whose
  `approved_endpoint` is dialled through the guarded transport (https-only, internal ranges) and
  whose `secret_reference` is resolved from OpenBao at request time;
- object storage is `UploadStorageSettings.from_env()`.
A missing dependency is 503 with its code; nothing is written.

Outcomes (Law 17: an outage is never success). 201: a new completed export, completed by this
request. 200 `replayed: true`: the same Idempotency-Key and body again -- the stored outcome,
nothing called -- or a concurrent request with the same key that found it completed by another.
A refusal before the export row is claimed writes nothing. After the claim the row stays
visible: a verdict ends it
`failed` (409 with `detail` = its `failure_code` and the export), an outage leaves it `pending`
(503 with `detail` = its `last_error` and the export), resumable with the same key. The status of
every code is `ERROR_STATUS`, which `packages/contracts/openapi/05-interface.yaml` states too.

Revocation ruling (as P3 codes it): an accept by a reviewer who is later revoked (or leaves the
queue's scope) stays in every export completed before that, whose provenance rows can never change
(0046 triggers), and is not counted by any later export.

Drift after completion (`source_changed_since_export`). A completed export is immutable; a read
reports, computed at read time and never written, whether the queue has moved since: true when an
item of the queue is no longer `pending` (drift is sticky) or when the set of approving responses a
new export would use now -- (item, response, response sha256) over eligible reviewers -- differs
from the export's recorded provenance (a changed or new decision, a revoked or removed reviewer).
`source_change_reasons` names which. It is computed from Factory rows only, so a read never depends
on Argilla being up; an edit made directly in Argilla counts once reconciliation marks the item
drift. `null` for a pending or failed export.

Responses are built from an explicit allow-list: ids, purpose, names, status, codes, digests,
counts, timestamps. Never record content, a reviewer key, an object key or an Argilla body.
"""

from __future__ import annotations

import dataclasses
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from packages.integrations.argilla.client import ArgillaTransport
from packages.integrations.argilla.export import is_approved
from packages.integrations.argilla.review_mapping import ArgillaReviewApi
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretManagerConfigurationError,
    SecretManagerError,
    resolve_secret_ref,
)
from packages.security.outbound_guard import OutboundGuardError, resolve_and_validate
from packages.security.url_policy import (
    ConnectionPolicy,
    OutboundPolicyError,
    default_port_for_scheme,
    validate_url_shape,
)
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
from app.component_bindings.component_binding_crud import default_component_health_policy
from app.datasets.dataset_mapping_store import MappingStoreError, resolve_approved_mapping
from app.datasets.dataset_object_source import DatasetObjectStorage
from app.datasets.dataset_source_connection_routes import DATASET_SOURCE_ROLES
from app.datasets.dataset_upload_store import DatasetNotFoundError, get_dataset
from app.datasets.direct_object_storage_upload import UploadStorageSettings
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.reviews.argilla_threads import run_argilla_off_loop
from app.reviews.review_export_store import (
    CODES as EXPORT_CODES,
)
from app.reviews.review_export_store import (
    ReviewExportError,
    create_review_export,
)
from app.reviews.review_queue_store import QUEUE_PURPOSES

__all__ = [
    "ERROR_STATUS",
    "ArgillaBinding",
    "ArgillaEndpoint",
    "endpoint_of",
    "owner_api_of",
    "read_org_binding",
    "read_scope_binding",
    "require_binding_unchanged",
    "check_endpoint",
    "resolve_org_endpoint",
    "resolve_scope_endpoint",
    "WRITE_ROLES",
    "OwnerApiError",
    "build_review_export_router",
    "changed_reasons",
    "resolve_owner_api",
]

_COLLECTION_PATH = (
    "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews/{queue_id}/exports"
)
_ITEM_PATH = _COLLECTION_PATH + "/{export_id}"
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_MAX_BODY_BYTES = 16 * 1024
_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{8,128}")
_BODY_FIELDS: Final = frozenset({"target_purpose", "dataset_name"})
_ARGILLA_TIMEOUT_SECONDS = 30.0
WRITE_ROLES: frozenset[Role] = frozenset({Role.WORKSPACE_ADMIN, Role.ORGANIZATION_ADMIN})

# The transient P3 codes: the export row stays `pending` and the same key resumes it.
_PENDING_CODES: Final = frozenset(
    {"argilla_unavailable", "storage_unavailable", "source_unreadable", "dataset_version_conflict"}
)
# Codes this module adds: request shape, missing live dependencies, the mapping resolution.
_ROUTE_CODES: Final = frozenset(
    {
        "not_found",
        "invalid_body",
        "invalid_idempotency_key",
        "request_too_large",
        "invalid_limit",
        "invalid_after",
        "argilla_not_configured",
        "argilla_credential_unavailable",
        "argilla_capacity_exhausted",
        "argilla_binding_changed",
        "storage_not_configured",
        "mapping_not_found",
        "mapping_reapproval_required",
        "mapping_tampered",
    }
)
_NOT_FOUND_CODES: Final = frozenset(
    {"not_found", "queue_not_found", "export_not_found", "dataset_not_found"}
)
_BAD_REQUEST_CODES: Final = frozenset(
    {
        "invalid_body",
        "invalid_request",
        "invalid_idempotency_key",
        "invalid_limit",
        "invalid_after",
        "target_purpose_refused",
    }
)
_UNAVAILABLE_CODES: Final = _PENDING_CODES | frozenset(
    {
        "argilla_not_configured",
        "argilla_credential_unavailable",
        "argilla_capacity_exhausted",
        "storage_not_configured",
    }
)


def _status_for(code: str) -> int:
    if code in _NOT_FOUND_CODES:
        return 404
    if code in _BAD_REQUEST_CODES:
        return 400
    if code == "request_too_large":
        return 413
    if code in _UNAVAILABLE_CODES:
        return 503
    return 409


# Every code the routes can answer with, and its HTTP status. Contract: 05-interface.yaml
# (`x-review-export-error-status`); the task test fails if the two ever differ.
ERROR_STATUS: Final[Mapping[str, int]] = {
    code: _status_for(code) for code in sorted(EXPORT_CODES | _ROUTE_CODES)
}

# The FTF-H011 mapping refusals the export route can meet, by the code it answers with.
_MAPPING_CODES: Final[Mapping[str, str]] = {
    "dataset_not_found": "not_found",
    "purpose_not_authorized": "grant_changed",
    "mapping_not_found": "mapping_not_found",
    "mapping_tampered": "mapping_tampered",
    "source_unavailable": "storage_unavailable",
}

_EXPORT_COLUMNS = (
    "id, queue_id, project_id, idempotency_key, target_purpose, target_dataset_name, status, "
    "failure_code, last_error, read_sha256, content_sha256, record_count, dataset_id, "
    "dataset_version, export_mapping_sha256, created_by, created_at, updated_at, completed_at"
)
_UUID_FIELDS: Final = frozenset({"id", "queue_id", "project_id", "dataset_id"})
_TIME_FIELDS: Final = frozenset({"created_at", "updated_at", "completed_at"})


class OwnerApiError(Exception):
    """The Argilla provisioning client could not be built; `code` is a 503 route code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


PolicyFactory = Callable[[], ConnectionPolicy]
OpenBaoFactory = Callable[[], OpenBaoConfig | None]
StorageFactory = Callable[[], UploadStorageSettings | None]


def _default_policy() -> ConnectionPolicy:
    return default_component_health_policy(name="argilla-review-export")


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


@dataclass(frozen=True)
class ArgillaEndpoint:
    """One resolved Argilla binding: where to dial, under which policy, with the owner key.
    `repr` never shows the key."""

    binding_id: uuid.UUID
    url: str
    policy: ConnectionPolicy
    api_key: str = dataclasses.field(repr=False)

    def transport(self, api_key: str | None = None) -> ArgillaTransport:
        return ArgillaTransport(
            self.url,
            self.policy,
            api_key=self.api_key if api_key is None else api_key,
            timeout=_ARGILLA_TIMEOUT_SECONDS,
        )


def check_endpoint(url: str, policy: ConnectionPolicy) -> None:
    """Every check the dial would make, before anything is claimed: the URL shape, then real DNS
    with EVERY resolved address validated against the policy. A refused shape or address is a
    configuration fault (`argilla_not_configured`); a failed resolution is an outage
    (`argilla_unavailable`). Either way nothing is written and no key is spent. (The dial
    re-validates; a DNS answer that changes between here and the dial is still refused there.)"""
    try:
        # The shape check guarantees a host and a port (explicit or the scheme's default).
        parts = validate_url_shape(url, policy)
        port = parts.port or default_port_for_scheme(parts.scheme.lower())
        resolve_and_validate(str(parts.hostname), int(port or 0), policy)
    except OutboundPolicyError:
        raise OwnerApiError("argilla_not_configured") from None
    except OutboundGuardError:
        raise OwnerApiError("argilla_unavailable") from None


def _endpoint_of(
    row: Any, openbao_config: OpenBaoConfig | None, policy: ConnectionPolicy
) -> ArgillaEndpoint:
    """`row` is (binding id, deployment_mode, approved_endpoint, secret_reference)."""
    if row is None or row[1] != "internal_service" or not row[2] or not row[3]:
        raise OwnerApiError("argilla_not_configured")
    try:
        ArgillaTransport(row[2], policy, api_key=None, timeout=_ARGILLA_TIMEOUT_SECONDS)
    except ValueError:
        raise OwnerApiError("argilla_not_configured") from None
    check_endpoint(row[2], policy)
    if openbao_config is None:
        raise OwnerApiError("argilla_not_configured")
    try:
        api_key = resolve_secret_ref(row[3], config=openbao_config)
    except SecretManagerError:
        raise OwnerApiError("argilla_credential_unavailable") from None
    return ArgillaEndpoint(binding_id=row[0], url=row[2], policy=policy, api_key=api_key)


@dataclass(frozen=True)
class ArgillaBinding:
    """The FTF-R002 binding row an endpoint is resolved from (FTF-LOOP2N-1-F2). A handler reads it
    inside its database session, resolves it (DNS + OpenBao, `endpoint_of`) only after the session
    has closed, and re-reads it (`require_binding_unchanged`) before anything is written, so no
    pooled connection waits idle in a transaction on a peer."""

    binding_id: uuid.UUID
    deployment_mode: str
    approved_endpoint: str | None
    secret_reference: str | None
    scope_id: uuid.UUID | None  # None: the organization's binding (no review scope yet)


_SCOPE_BINDING_SQL = (
    "SELECT b.id, b.deployment_mode, b.approved_endpoint, b.secret_reference "
    "FROM argilla_review_scopes s JOIN component_bindings b "
    "ON b.organization_id = s.organization_id AND b.id = s.component_binding_id "
    "WHERE s.id = :scope AND b.component_key = 'argilla'"
)
_ORG_BINDING_SQL = (
    "SELECT id, deployment_mode, approved_endpoint, secret_reference "
    "FROM component_bindings WHERE organization_id = :org AND component_key = 'argilla'"
)


def _binding_of(row: Any, scope_id: uuid.UUID | None) -> ArgillaBinding | None:
    if row is None:
        return None
    return ArgillaBinding(
        binding_id=row[0],
        deployment_mode=row[1],
        approved_endpoint=row[2],
        secret_reference=row[3],
        scope_id=scope_id,
    )


def read_scope_binding(
    session: Session, context: TenantContext, *, scope_id: uuid.UUID
) -> ArgillaBinding | None:
    """One review scope's binding row; database only."""
    row = execute_tenant_scoped(
        session, context.organization_id, text(_SCOPE_BINDING_SQL), {"scope": scope_id}
    ).first()
    return _binding_of(row, scope_id)


def read_org_binding(session: Session, context: TenantContext) -> ArgillaBinding | None:
    """The organization's one Argilla binding row (unique per organization and component key),
    for a project that has no review scope yet; database only."""
    row = execute_tenant_scoped(
        session, context.organization_id, text(_ORG_BINDING_SQL), {"org": context.organization_id}
    ).first()
    return _binding_of(row, None)


def endpoint_of(
    binding: ArgillaBinding | None,
    *,
    openbao_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
) -> ArgillaEndpoint:
    """The endpoint `binding` names: the URL shape, real DNS and the OpenBao key. Called with no
    database session open. Raises `OwnerApiError` exactly as the in-session resolution did."""
    row = (
        None
        if binding is None
        else (
            binding.binding_id,
            binding.deployment_mode,
            binding.approved_endpoint,
            binding.secret_reference,
        )
    )
    return _endpoint_of(row, openbao_config, policy)


def require_binding_unchanged(
    session: Session, context: TenantContext, binding: ArgillaBinding
) -> None:
    """Re-read `binding` under a share lock (an edit in flight is waited for, not missed) and
    refuse with `argilla_binding_changed` when its endpoint, key reference, mode, or the binding
    a scope points at changed since it was read: nothing is then written anywhere."""
    if binding.scope_id is not None:
        sql, params = _SCOPE_BINDING_SQL + " FOR SHARE OF b", {"scope": binding.scope_id}
    else:
        sql, params = _ORG_BINDING_SQL + " FOR SHARE", {"org": context.organization_id}
    row = execute_tenant_scoped(session, context.organization_id, text(sql), params).first()
    if _binding_of(row, binding.scope_id) != binding:
        raise OwnerApiError("argilla_binding_changed")


def resolve_scope_endpoint(
    session: Session,
    context: TenantContext,
    *,
    scope_id: uuid.UUID,
    openbao_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
) -> ArgillaEndpoint:
    """The Argilla endpoint of one review scope, from that scope's own FTF-R002 binding."""
    return endpoint_of(
        read_scope_binding(session, context, scope_id=scope_id),
        openbao_config=openbao_config,
        policy=policy,
    )


def resolve_org_endpoint(
    session: Session,
    context: TenantContext,
    *,
    openbao_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
) -> ArgillaEndpoint:
    """The organization's one Argilla binding, for a project that has no review scope yet."""
    return endpoint_of(
        read_org_binding(session, context), openbao_config=openbao_config, policy=policy
    )


def owner_api_of(
    binding: ArgillaBinding | None,
    *,
    openbao_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
) -> ArgillaReviewApi:
    """The provisioning client `binding` names, resolved with no session open (FTF-LOOP2N-1-F2).
    Raises `OwnerApiError` as `resolve_owner_api` does."""
    return ArgillaReviewApi(
        endpoint_of(binding, openbao_config=openbao_config, policy=policy).transport()
    )


def resolve_owner_api(
    session: Session,
    context: TenantContext,
    *,
    scope_id: uuid.UUID,
    openbao_config: OpenBaoConfig | None,
    policy: ConnectionPolicy,
) -> ArgillaReviewApi:
    """The provisioning client of one review scope. Raises `OwnerApiError`
    (`argilla_not_configured` / `argilla_unavailable` / `argilla_credential_unavailable`), always
    before anything is claimed; the key is never returned or logged."""
    endpoint = resolve_scope_endpoint(
        session, context, scope_id=scope_id, openbao_config=openbao_config, policy=policy
    )
    return ArgillaReviewApi(endpoint.transport())


# ----------------------------------------------------------------------------------- reads


@dataclass(frozen=True)
class _Queue:
    id: uuid.UUID
    project_id: uuid.UUID
    dataset_id: uuid.UUID
    scope_id: uuid.UUID


def _queue_in_project(
    session: Session, context: TenantContext, project_id: uuid.UUID, queue_id: uuid.UUID
) -> _Queue:
    """The queue, only when it is this organisation's (RLS) AND this project's; else not_found."""
    row = execute_tenant_scoped(
        session,
        context.organization_id,
        text(
            "SELECT id, project_id, dataset_id, scope_id FROM review_queues "
            "WHERE id = :id AND project_id = :project"
        ),
        {"id": queue_id, "project": project_id},
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="not_found")
    return _Queue(*row)


def changed_reasons(
    *,
    item_statuses: list[str],
    responses: list[tuple[uuid.UUID, uuid.UUID, str, str, bool]],
    exported: set[tuple[uuid.UUID, uuid.UUID, str]],
) -> list[str]:
    """Pure V3 rule. `responses` holds (item_id, response_id, response_sha256, decision,
    eligible) for every current response of the queue; `exported` the export's recorded
    (item_id, response_id, response_sha256) provenance. Returns the reasons, empty when the queue
    would export exactly the same approvals again."""
    reasons: list[str] = []
    if any(status != "pending" for status in item_statuses):
        reasons.append("review_item_drift")
    by_item: dict[uuid.UUID, list[tuple[uuid.UUID, str, str, bool]]] = {}
    for item_id, response_id, sha, decision, eligible in responses:
        by_item.setdefault(item_id, []).append((response_id, sha, decision, eligible))
    current: set[tuple[uuid.UUID, uuid.UUID, str]] = set()
    for item_id, rows in by_item.items():
        if is_approved((decision, eligible) for _r, _s, decision, eligible in rows):
            current.update(
                (item_id, response_id, sha)
                for response_id, sha, decision, eligible in rows
                if decision == "accept" and eligible
            )
    if current != exported:
        reasons.append("approvals_changed")
    return reasons


def _source_change(
    session: Session, context: TenantContext, queue: _Queue, export_id: uuid.UUID
) -> list[str]:
    organization_id = context.organization_id
    statuses = [
        str(row[0])
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text("SELECT status FROM review_items WHERE queue_id = :queue"),
            {"queue": queue.id},
        )
    ]
    responses = [
        (row[0], row[1], str(row[2]), str(row[3]), bool(row[4]))
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT r.item_id, r.id, r.response_sha256, r.decision, "
                "(i.status = 'active' AND EXISTS (SELECT 1 FROM argilla_workspace_members m "
                "WHERE m.organization_id = r.organization_id AND m.scope_id = :scope "
                "AND m.identity_id = r.identity_id AND m.status = 'active')) AS eligible "
                "FROM review_responses r JOIN argilla_reviewer_identities i "
                "ON i.organization_id = r.organization_id AND i.id = r.identity_id "
                "WHERE r.queue_id = :queue"
            ),
            {"queue": queue.id, "scope": queue.scope_id},
        )
    ]
    exported = {
        (row[0], row[1], str(row[2]))
        for row in execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT item_id, response_id, response_sha256 FROM review_export_approvals "
                "WHERE export_id = :export"
            ),
            {"export": export_id},
        )
    }
    return changed_reasons(item_statuses=statuses, responses=responses, exported=exported)


def _serialize(row: Any, reasons: list[str] | None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for name, value in row._mapping.items():
        if value is not None and name in _UUID_FIELDS:
            value = str(value)
        elif value is not None and name in _TIME_FIELDS:
            value = value.isoformat()
        body[name] = value
    body["source_changed_since_export"] = None if reasons is None else bool(reasons)
    body["source_change_reasons"] = reasons
    return body


def _export_view(
    session: Session, context: TenantContext, queue: _Queue, row: Any
) -> dict[str, Any]:
    reasons = _source_change(session, context, queue, row.id) if row.status == "completed" else None
    return _serialize(row, reasons)


def _read_export(
    session: Session, context: TenantContext, queue: _Queue, *, export_id: uuid.UUID
) -> Any:
    return execute_tenant_scoped(
        session,
        context.organization_id,
        text(
            f"SELECT {_EXPORT_COLUMNS} FROM review_exports "
            "WHERE id = :id AND queue_id = :queue AND project_id = :project"
        ),
        {"id": export_id, "queue": queue.id, "project": queue.project_id},
    ).first()


def _list_exports(
    session: Session, context: TenantContext, queue: _Queue, *, after: uuid.UUID | None, limit: int
) -> list[Any]:
    clause = "" if after is None else "AND id > :after "
    return list(
        execute_tenant_scoped(
            session,
            context.organization_id,
            text(
                f"SELECT {_EXPORT_COLUMNS} FROM review_exports WHERE queue_id = :queue "
                f"AND project_id = :project {clause}ORDER BY id LIMIT :limit"
            ),
            {"queue": queue.id, "project": queue.project_id, "after": after, "limit": limit},
        ).all()
    )


def _read_by_key(session: Session, context: TenantContext, queue: _Queue, key: str) -> Any:
    return execute_tenant_scoped(
        session,
        context.organization_id,
        text(
            f"SELECT {_EXPORT_COLUMNS} FROM review_exports "
            "WHERE queue_id = :queue AND idempotency_key = :key"
        ),
        {"queue": queue.id, "key": key},
    ).first()


def _completed_by(
    session: Session, context: TenantContext, export_id: uuid.UUID, request_id: str
) -> bool:
    """True when THIS request completed the export: the store writes its completion audit row
    with the request id. A concurrent request that found the export already completed (it lost
    the race for the same key) did not, and reports a replay."""
    return (
        execute_tenant_scoped(
            session,
            context.organization_id,
            text(
                "SELECT 1 FROM audit_events WHERE action = 'review_export.completed' "
                "AND resource_type = 'review_export' AND resource_id = :export "
                "AND request_id = :request"
            ),
            {"export": str(export_id), "request": request_id},
        ).first()
        is not None
    )


# ---------------------------------------------------------------------------------- request


def _error(code: str, export: dict[str, Any] | None = None, **extra: Any) -> JSONResponse:
    """`code` must be one of `ERROR_STATUS`; anything else is answered as a 500
    `internal_error` (fail closed, never a guessed status)."""
    status = ERROR_STATUS.get(code)
    if status is None:
        code, status = "internal_error", 500
    body: dict[str, Any] = {"detail": code}
    if export is not None:
        body["export"] = export
    body.update(extra)
    return JSONResponse(body, status_code=status)


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if key is None or _KEY_PATTERN.fullmatch(key) is None:
        raise HTTPException(status_code=400, detail="invalid_idempotency_key")
    return key


async def _read_body(request: Request) -> tuple[str, str]:
    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="request_too_large")
    try:
        payload = strict_loads(raw, max_depth=4)
    except StrictJsonError as exc:
        raise HTTPException(status_code=400, detail="invalid_body") from exc
    if type(payload) is not dict or set(payload) != _BODY_FIELDS:
        raise HTTPException(status_code=400, detail="invalid_body")
    purpose, name = payload["target_purpose"], payload["dataset_name"]
    if type(purpose) is not str or type(name) is not str:
        raise HTTPException(status_code=400, detail="invalid_body")
    return purpose, name


def _parse_limit(request: Request) -> int:
    raw = request.query_params.get("limit")
    if raw is None:
        return _DEFAULT_LIMIT
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= _MAX_LIMIT:
        raise HTTPException(status_code=400, detail="invalid_limit")
    return int(raw)


def _parse_after(request: Request) -> uuid.UUID | None:
    raw = request.query_params.get("after")
    if raw is None:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_after") from exc


# ----------------------------------------------------------------------------------- router


def build_review_export_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
    openbao_factory: OpenBaoFactory = _default_openbao,
    storage_factory: StorageFactory = _default_storage,
    argilla_policy_factory: PolicyFactory = _default_policy,
) -> APIRouter:
    router = APIRouter()
    read_dependency = Depends(
        require_role(
            DATASET_SOURCE_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup
        )
    )
    write_dependency = Depends(
        require_role(WRITE_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup)
    )

    @router.get(_COLLECTION_PATH)
    async def list_exports(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = read_dependency,
    ) -> JSONResponse:
        del organization_id
        limit = _parse_limit(request)
        after = _parse_after(request)
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_in_project(session, context, project_id, queue_id)
                rows = _list_exports(session, context, queue, after=after, limit=limit)
                items = [_export_view(session, context, queue, row) for row in rows]
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        next_after = items[-1]["id"] if len(items) == limit else None
        return JSONResponse({"items": items, "next_after": next_after})

    @router.get(_ITEM_PATH)
    async def get_export(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        export_id: uuid.UUID,
        ctx: AuthorizedContext = read_dependency,
    ) -> JSONResponse:
        del organization_id
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_in_project(session, context, project_id, queue_id)
                row = _read_export(session, context, queue, export_id=export_id)
                if row is None:
                    raise HTTPException(status_code=404, detail="not_found")
                body = _export_view(session, context, queue, row)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        return JSONResponse(body)

    @router.post(_COLLECTION_PATH)
    async def create_export(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        ctx: AuthorizedContext = write_dependency,
    ) -> JSONResponse:
        del organization_id
        key = _idempotency_key(request)
        target_purpose, dataset_name = await _read_body(request)
        context = TenantContext.from_authorized_context(ctx)
        # FTF-LOOP1B2: only the body read runs on the loop; the rest (database, gateway, Argilla,
        # secret manager, storage) is one call off the loop -- on the Argilla handlers' own
        # bounded threads since FTF-LOOP2N-1-F1.
        return await run_argilla_off_loop(
            _create_export_off_loop,
            ctx,
            project_id,
            queue_id,
            key,
            target_purpose,
            dataset_name,
            context,
            org=ctx.organization_id,
            bulk=True,  # FTF-LOOP2N-1-F5: reads every item and response
        )

    def _create_export_off_loop(
        ctx: AuthorizedContext,
        project_id: uuid.UUID,
        queue_id: uuid.UUID,
        key: str,
        target_purpose: str,
        dataset_name: str,
        context: TenantContext,
    ) -> JSONResponse:
        actor_id = ctx.principal.subject
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                queue = _queue_in_project(session, context, project_id, queue_id)
                prior = _read_by_key(session, context, queue, key)
                if prior is not None and prior.status != "pending":
                    # The stored outcome: nothing is resolved or called again.
                    if (prior.target_purpose, prior.target_dataset_name) != (
                        target_purpose,
                        dataset_name,
                    ):
                        return _error("idempotency_key_reused")
                    view = _export_view(session, context, queue, prior)
                    if prior.status == "failed":
                        return _error(prior.failure_code, view, replayed=True)
                    return JSONResponse(dict(view, replayed=True))
                try:
                    dataset = get_dataset(
                        session,
                        context,
                        project_id=queue.project_id,
                        dataset_id=queue.dataset_id,
                        include_held_out=True,
                    )
                except DatasetNotFoundError:
                    return _error("not_found")
                if dataset.purpose not in QUEUE_PURPOSES:
                    return _error("sealed_purpose_refused")
                settings = storage_factory()
                if settings is None:
                    return _error("storage_not_configured")
                storage = DatasetObjectStorage(client=settings.client(), bucket=settings.bucket)
                try:
                    resolved = resolve_approved_mapping(
                        session,
                        context,
                        project_id=queue.project_id,
                        dataset_id=queue.dataset_id,
                        purpose=dataset.purpose,
                        storage=storage,
                        include_held_out=True,
                    )
                except MappingStoreError as exc:
                    return _error(_MAPPING_CODES.get(exc.code, "mapping_reapproval_required"))
                binding = read_scope_binding(session, context, scope_id=queue.scope_id)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        # FTF-LOOP2N-1-F2: DNS and OpenBao only once the session is closed, and the binding
        # re-read before the export writes anything.
        try:
            owner_api = owner_api_of(
                binding, openbao_config=openbao_factory(), policy=argilla_policy_factory()
            )
            assert binding is not None  # endpoint_of refuses a missing binding
            with tenant_scoped_session_for(session_factory, context) as session:
                require_binding_unchanged(session, context, binding)
        except OwnerApiError as exc:
            return _error(exc.code)

        failure: str | None = None
        request_id = uuid.uuid4().hex
        try:
            record = create_review_export(
                session_factory,
                context=context,
                queue_id=queue.id,
                idempotency_key=key,
                target_purpose=target_purpose,
                dataset_name=dataset_name,
                mapping=resolved.mapping,
                storage=storage,
                upload_storage=settings,
                owner_api=owner_api,
                actor_type="user",
                actor_id=actor_id,
                request_id=request_id,
            )
            export_id = record.id
        except ReviewExportError as exc:
            failure = exc.code
            export_id = None
        with tenant_scoped_session_for(session_factory, context) as session:
            row = (
                _read_export(session, context, queue, export_id=export_id)
                if export_id is not None
                else _read_by_key(session, context, queue, key)
            )
            outcome = None if row is None else _export_view(session, context, queue, row)
            ours = export_id is not None and _completed_by(session, context, export_id, request_id)
        if failure is not None:
            if failure == "queue_not_found":
                failure = "not_found"
            # A claimed export carries its row: it is `failed` with this code or `pending` with
            # this outage. A refusal before the claim wrote nothing, so a row under this key (an
            # earlier attempt) does not carry this code and is not shown.
            claimed = outcome is not None and failure in (
                outcome["failure_code"],
                outcome["last_error"],
            )
            return _error(failure, outcome if claimed else None)
        assert outcome is not None
        if outcome["status"] == "failed":
            return _error(outcome["failure_code"], outcome, replayed=True)
        if not ours:
            # Another request with the same key completed it first: the stored outcome.
            return JSONResponse(dict(outcome, replayed=True))
        return JSONResponse(dict(outcome, replayed=False), status_code=201)

    return router
