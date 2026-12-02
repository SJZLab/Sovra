"""The engine-evidence read view of one evaluation run (FTF-R004-P5; Sections 6.18, 6.19, 30,
45, 65.1, 77.6).

Exactly one operation, declared in `packages/contracts/openapi/06-interface.yaml`:

- `GET /api/v1/organizations/{organization_id}/projects/{project_id}/evaluations/
  {evaluation_run_id}/engine-evidence` -- the verified run record with its case results, or, for
  a `final_qualification` run, its identity, status and digests only (Section 77.6: "enforce
  final-test visibility independently of vendor access").

It sits behind `require_role` with the readers of the evaluation-suite GET
(`EVALUATION_SUITE_READ_ROLES`). All domain work is `app.evaluation.evaluation_run_store`; a
refusal is `{"detail": code}` with the store's own status, and a missing id, an id of another
project and an id of another organization are the same 404 `not_found`. There is no write route:
runs are recorded by the evaluation worker (FTF-0614 owns the job runner). The caller's role is
passed to the store, which serves case artifact references (raw output, tool trace; FTF-0614-P1)
only to `ARTIFACT_READ_ROLES`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Final

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth.rbac_middleware import (
    AuthorizedContext,
    PrincipalResolver,
    RoleLookup,
    default_principal_resolver,
    default_role_lookup,
    require_role,
)
from app.auth.tenant_isolation_query_guards import TenantContextError
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.evaluation.evaluation_run_store import (
    EvaluationRunError,
    get_evaluation_engine_evidence,
)
from app.evaluation.evaluation_suite_routes import EVALUATION_SUITE_READ_ROLES

__all__ = ["ENGINE_EVIDENCE_PATH", "READ_ROLES", "build_evaluation_run_router"]

ENGINE_EVIDENCE_PATH: Final = (
    "/api/v1/organizations/{organization_id}/projects/{project_id}"
    "/evaluations/{evaluation_run_id}/engine-evidence"
)
READ_ROLES: Final = EVALUATION_SUITE_READ_ROLES


def build_evaluation_run_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
) -> APIRouter:
    router = APIRouter()
    read_dependency = Depends(
        require_role(READ_ROLES, principal_resolver=principal_resolver, role_lookup=role_lookup)
    )

    @router.get(ENGINE_EVIDENCE_PATH)
    async def get_engine_evidence(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        evaluation_run_id: uuid.UUID,
        ctx: AuthorizedContext = read_dependency,
    ) -> JSONResponse:
        del organization_id  # the organization is the authorized context's, resolved from the path
        tenant_context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, tenant_context) as session:
                body = get_evaluation_engine_evidence(
                    session, tenant_context, project_id, evaluation_run_id, role=ctx.role.value
                )
        except TenantContextError:
            raise HTTPException(status_code=404, detail="not_found") from None
        except EvaluationRunError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from None
        return JSONResponse(body)

    return router
