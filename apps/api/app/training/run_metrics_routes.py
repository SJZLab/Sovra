"""Training run metrics route (FTF-0711-P3; Sections 16, 17, 70, 77, 81; CAP-09).

One operation, declared in `packages/contracts/openapi/07-interface.yaml`:

- `GET /api/v1/organizations/{organization_id}/projects/{project_id}/training/runs/{job_id}/metrics`
  reads one training run's numeric metrics and its cost (`app.training.run_metrics_view`). The
  job is the run until a training-run table exists (FTF-0801). It writes nothing.

The route sits behind `require_role` (FTF-0104): the organization comes from the path, the role
from the caller's membership of that organization, and the tenant-scoped session from that
authorized context. Every member role may read (the training experiment routes' read rule). The
only query parameter is an optional `generation` (canonical decimal, 1..1000000); a repeated,
unknown or malformed one is 400 `invalid_body`. A missing run, a run of another project, of
another organization and a missing project are the same 404 `not_found`; a run with more stored
points than the bound is 422 `too_many_points` (ask for one `generation`).

Each answer logs one content-free `sovra.training.run_metrics` event: ids, counts and the elapsed
time; never a metric value or a cost amount.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth.rbac_middleware import (
    ALL_ROLES,
    AuthorizedContext,
    PrincipalResolver,
    RoleLookup,
    default_principal_resolver,
    default_role_lookup,
    require_role,
)
from app.auth.tenant_isolation_query_guards import TenantContextError
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.run_metrics_store import MAX_GENERATION
from app.training.run_metrics_view import RunMetricsViewError, read_run_metrics

__all__ = [
    "READ_ROLES",
    "RUN_METRICS_PATH",
    "build_run_metrics_router",
]

RUN_METRICS_PATH: Final = (
    "/api/v1/organizations/{organization_id}/projects/{project_id}"
    "/training/runs/{job_id}/metrics"
)
READ_ROLES: Final = ALL_ROLES
_QUERY_KEYS: Final = frozenset({"generation"})
_event_log = logging.getLogger("sovra.training.run_metrics")


def _invalid_body() -> HTTPException:
    return HTTPException(status_code=400, detail="invalid_body")


def _generation(request: Request) -> int | None:
    params = request.query_params
    keys = [key for key, _ in params.multi_items()]
    if len(keys) != len(set(keys)) or not set(keys) <= _QUERY_KEYS:
        raise _invalid_body()
    raw = params.get("generation")
    if raw is None:
        return None
    # canonical decimal digits only: no sign, no leading zero, no whitespace
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 7 or raw.startswith("0"):
        raise _invalid_body()
    value = int(raw)
    if not 1 <= value <= MAX_GENERATION:
        raise _invalid_body()
    return value


def build_run_metrics_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
) -> APIRouter:
    router = APIRouter()
    dependency = Depends(
        require_role(READ_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup)
    )

    @router.get(RUN_METRICS_PATH)
    async def run_metrics(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id  # the organization is the authorized context's, resolved from the path
        started = time.monotonic()
        generation = _generation(request)
        tenant_context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, tenant_context) as session:
                body = read_run_metrics(
                    session, tenant_context, project_id, job_id, generation=generation
                )
        except TenantContextError:
            raise HTTPException(status_code=404, detail="not_found") from None
        except RunMetricsViewError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from None
        _event_log.info(
            "training run metrics",
            extra={
                "event": "training.run_metrics",
                "organization_id": str(tenant_context.organization_id),
                "project_id": str(project_id),
                "job_id": str(job_id),
                "generations": len(body["generations"]),
                "points": sum(
                    len(g["train"]) + len(g["eval"]) + len(g["preflight_memory"])
                    for g in body["generations"]
                ),
                "leases": len(body["cost"]["leases"]) + len(body["cost"]["unreconciled_leases"]),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return JSONResponse(body)

    return router
