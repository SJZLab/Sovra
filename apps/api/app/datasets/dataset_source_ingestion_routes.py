"""Live dataset source ingestion routes (FTF-H012-P1; Section 8.1 step 1, 9, 45, 65, 67.1, 67.5):

    POST .../dataset-sources/{connection_id}/ingestions                   pin a snapshot (keyed)
    GET  .../dataset-sources/{connection_id}/ingestions                   list (limit <= 200)
    GET  .../dataset-sources/{connection_id}/ingestions/{ingestion_id}    read one
    POST .../dataset-sources/{connection_id}/ingestions/{ingestion_id}/run  advance one bounded step
    POST .../dataset-sources/{connection_id}/ingestions/{ingestion_id}/cancel  cancel (FTF-H012-P4)

Role gating is `DATASET_SOURCE_ROLES`. `ml_engineer` may not start a `held_out_evaluation`
ingestion (403 `purpose_forbidden`) and sees one as the same 404 as a missing id (Section 9/69.1).

Create answers 201 with the ingestion (200 for a replay of the same key and request), or 400
`invalid_body` | `idempotency_key_required` | `idempotency_key_invalid`; 403 `purpose_not_granted`;
404 `not_found`; 409 `connector_not_available` (no shipped connector for this source type yet) |
`not_an_ingestion_source` (an upload connection) | `idempotency_key_reused`; 422 with the source
verdict (`source_config_invalid`, `cross_tenant_prefix`, `versioning_disabled`,
`snapshot_unstable`, `source_empty`, `source_too_large`, `unsupported_object_type`,
`unsupported_multi_object_format`, `encoding_not_allowed`, `source_outside_boundary`,
`source_refused_by_policy`, `source_credential_unavailable`, `source_unexpected_response`); 503
`source_unavailable` | `source_too_slow` | `secret_manager_unavailable` | `storage_not_configured`.

Run answers 200 with the ingestion as it now stands -- `capturing` (more to do), `blocked` (an
outage: `last_error`, resumable by running again), `completed` (`dataset_id`) or `failed`
(`failure_code`) -- or 404, 409 `ingestion_in_progress` | `lease_lost`, 503
`storage_not_configured`. A step's source work is bounded (FTF-H012-P3-F1): 240 s per step, and an
HTTP source body at no less than 32 KiB/s over 20 s (source_ingestion.STEP_BUDGET_S,
SOURCE_MIN_RATE_BPS); a source slower than that blocks every step as `source_too_slow` and the
row's `stalled_steps` counts the steps that stored nothing.
Cancel (FTF-H012-P4, the same roles as starting one) answers 200 with the ingestion: `cancelled`
when no step held it, otherwise `cancel_requested: true` and the running step ends it `cancelled`
at its next page boundary; nothing partial is ever published. 404 `not_found` (another project's
or organization's ingestion, or a held-out one `ml_engineer` cannot see), 409
`ingestion_not_cancellable` (completed, failed, cancelled, or a cancel already requested). A source
that asks to back off past a step's own wait leaves the ingestion `blocked` with
`source_rate_limited` and `not_before`; running it earlier answers it unchanged. Errors are
`{"detail": "<stable_code>"}`. No response carries a source key, a bucket, an endpoint, a storage
key or a credential.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from packages.litellm_client.secret_manager_integration import SecretManagerConfigurationError
from sqlalchemy.orm import Session

from app.auth.rbac_middleware import (
    AuthorizedContext,
    PrincipalResolver,
    Role,
    RoleLookup,
    default_principal_resolver,
    default_role_lookup,
    require_role,
)
from app.auth.tenant_isolation_query_guards import TenantContextError
from app.datasets import dataset_source_ingestion_store as store
from app.datasets.dataset_source_connection_crud import (
    DatasetSourceAuthorizationError,
    DatasetSourceConnectionNotFoundError,
    ProjectNotFoundError,
)
from app.datasets.dataset_source_connection_routes import DATASET_SOURCE_ROLES
from app.datasets.dataset_source_connection_schema import ALLOWED_PURPOSES
from app.datasets.dataset_source_ingestion_service import (
    IngestionRuntime,
    cancel_ingestion,
    ingestion_view,
    run_ingestion_step,
    start_ingestion,
)
from app.datasets.dataset_upload_store import (
    DATASET_NAME_MAX_LENGTH,
    HELD_OUT_PURPOSE,
    UploadActor,
)
from app.datasets.direct_object_storage_upload import DEFAULT_TEXT_ENCODING
from app.datasets.source_ingestion import SourceIngestionError
from app.db.tenant_context import TenantContext, tenant_scoped_session_for

__all__ = ["build_dataset_source_ingestion_router"]

_COLLECTION_PATH = (
    "/api/v1/organizations/{organization_id}/projects/{project_id}"
    "/dataset-sources/{connection_id}/ingestions"
)
_ITEM_PATH = _COLLECTION_PATH + "/{ingestion_id}"
_RUN_PATH = _ITEM_PATH + "/run"
_CANCEL_PATH = _ITEM_PATH + "/cancel"
_MAX_BODY_BYTES = 16 * 1024
_FIELDS = frozenset({"purpose", "dataset_name"})
_OPTIONAL = frozenset({"encoding"})
_HELD_OUT = frozenset({HELD_OUT_PURPOSE})
_REFUSAL_STATUS = {
    "connector_not_available": 409,
    "not_an_ingestion_source": 409,
    "idempotency_key_reused": 409,
    "idempotency_key_conflict": 409,
    "ingestion_in_progress": 409,
    "ingestion_not_cancellable": 409,
    "lease_lost": 409,
    "idempotency_key_invalid": 400,
    "invalid_limit": 400,
    "not_found": 404,
}

RuntimeFactory = Callable[[], IngestionRuntime | None]


def _default_runtime_factory() -> IngestionRuntime | None:
    try:
        return IngestionRuntime.from_env()
    except (ValueError, SecretManagerConfigurationError) as exc:
        raise HTTPException(status_code=503, detail="storage_not_configured") from exc


def _runtime(factory: RuntimeFactory) -> IngestionRuntime:
    runtime = factory()
    if runtime is None:
        raise HTTPException(status_code=503, detail="storage_not_configured")
    return runtime


def _may_see_held_out(ctx: AuthorizedContext) -> bool:
    return ctx.role is not Role.ML_ENGINEER


def _actor(ctx: AuthorizedContext) -> UploadActor:
    return UploadActor(
        actor_type="user", actor_id=ctx.principal.subject, request_id=uuid.uuid4().hex
    )


def _refusal(exc: store.IngestionStoreError) -> HTTPException:
    return HTTPException(status_code=_REFUSAL_STATUS.get(exc.code, 409), detail=exc.code)


def _source_verdict(exc: SourceIngestionError) -> HTTPException:
    return HTTPException(status_code=503 if exc.transient else 422, detail=exc.code)


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="request_too_large")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="invalid_body") from exc
    if not isinstance(payload, dict) or not _FIELDS <= set(payload) <= _FIELDS | _OPTIONAL:
        raise HTTPException(status_code=400, detail="invalid_body")
    purpose, name = payload["purpose"], payload["dataset_name"]
    encoding = payload.get("encoding", DEFAULT_TEXT_ENCODING)
    if (
        not isinstance(purpose, str)
        or purpose not in ALLOWED_PURPOSES
        or not isinstance(name, str)
        or not name
        or name != name.strip()
        or len(name) > DATASET_NAME_MAX_LENGTH
        or not isinstance(encoding, str)
    ):
        raise HTTPException(status_code=400, detail="invalid_body")
    return {"purpose": purpose, "dataset_name": name, "encoding": encoding}


def build_dataset_source_ingestion_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
    runtime_factory: RuntimeFactory = _default_runtime_factory,
) -> APIRouter:
    router = APIRouter()
    dependency = Depends(
        require_role(
            DATASET_SOURCE_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup
        )
    )

    @router.post(_COLLECTION_PATH, status_code=201)
    async def create(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id
        key = request.headers.get("idempotency-key")
        if key is None:
            raise HTTPException(status_code=400, detail="idempotency_key_required")
        body = await _body(request)
        if body["purpose"] in _HELD_OUT and not _may_see_held_out(ctx):
            raise HTTPException(status_code=403, detail="purpose_forbidden")
        # Pinning reads the source and the database synchronously: off the event loop, so
        # one slow source never stalls every other request (FTF-H012-P4-F1).
        return await run_in_threadpool(_start, key, body, project_id, connection_id, ctx)

    def _start(
        key: str,
        body: dict[str, Any],
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        ctx: AuthorizedContext,
    ) -> JSONResponse:
        runtime = _runtime(runtime_factory)
        try:
            view, created = start_ingestion(
                session_factory,
                TenantContext.from_authorized_context(ctx),
                project_id=project_id,
                connection_id=connection_id,
                idempotency_key=key,
                runtime=runtime,
                actor=_actor(ctx),
                **body,
            )
        except (
            ProjectNotFoundError,
            DatasetSourceConnectionNotFoundError,
            TenantContextError,
        ) as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        except DatasetSourceAuthorizationError as exc:
            raise HTTPException(status_code=403, detail="purpose_not_granted") from exc
        except store.IngestionStoreError as exc:
            raise _refusal(exc) from exc
        except SourceIngestionError as exc:
            raise _source_verdict(exc) from exc
        return JSONResponse(view, status_code=201 if created else 200)

    # The handlers below are plain `def`: FastAPI runs them in its threadpool, so a step's
    # source and database work (up to 240 s) never blocks the event loop (FTF-H012-P4-F1).
    @router.get(_COLLECTION_PATH)
    def list_all(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        limit: int = 50,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                rows = store.list_ingestions(
                    session,
                    context,
                    project_id=project_id,
                    connection_id=connection_id,
                    include_held_out=_may_see_held_out(ctx),
                    limit=limit,
                )
                items = [ingestion_view(row) for row in rows]
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        except store.IngestionStoreError as exc:
            raise _refusal(exc) from exc
        return JSONResponse({"items": items})

    @router.get(_ITEM_PATH)
    def read_one(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        ingestion_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                row = store.get_ingestion(
                    session,
                    context,
                    project_id=project_id,
                    connection_id=connection_id,
                    ingestion_id=ingestion_id,
                    include_held_out=_may_see_held_out(ctx),
                )
                view = ingestion_view(row)
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        except store.IngestionStoreError as exc:
            raise _refusal(exc) from exc
        return JSONResponse(view)

    @router.post(_RUN_PATH)
    def run(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        ingestion_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id
        runtime = _runtime(runtime_factory)
        try:
            view = run_ingestion_step(
                session_factory,
                TenantContext.from_authorized_context(ctx),
                project_id=project_id,
                connection_id=connection_id,
                ingestion_id=ingestion_id,
                include_held_out=_may_see_held_out(ctx),
                runtime=runtime,
                actor=_actor(ctx),
            )
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        except store.IngestionStoreError as exc:
            raise _refusal(exc) from exc
        return JSONResponse(view)

    @router.post(_CANCEL_PATH)
    def cancel(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        ingestion_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id
        try:
            runtime = runtime_factory()
        except HTTPException:
            runtime = None  # misconfigured storage never blocks a cancel
        try:
            view = cancel_ingestion(
                session_factory,
                TenantContext.from_authorized_context(ctx),
                project_id=project_id,
                connection_id=connection_id,
                ingestion_id=ingestion_id,
                include_held_out=_may_see_held_out(ctx),
                # Storage removes the partial extract; without it the 24 h sweeper does.
                runtime=runtime,
                actor=_actor(ctx),
            )
        except TenantContextError as exc:
            raise HTTPException(status_code=404, detail="not_found") from exc
        except store.IngestionStoreError as exc:
            raise _refusal(exc) from exc
        return JSONResponse(view)

    return router
