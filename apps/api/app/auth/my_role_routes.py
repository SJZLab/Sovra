"""The caller's own role in an organization, read for one of its projects (FTF-0520-P2a; Section
6.4 roles, Sections 45, 65.1).

    GET /api/v1/organizations/{organization_id}/projects/{project_id}/my-role -> {"role": "<role>"}

Why it exists: a screen decides what to RENDER from the role the server will apply (an admin-only
control is not shown to a role the API refuses). It never authorizes anything itself: every effect
route keeps its own `require_role` check, and a UI that renders a control anyway still gets that
route's 403.

Identity. The principal comes ONLY from the authenticated session (the same `principal_resolver`
every router receives) and the role ONLY from the same `role_lookup` `require_role` uses, for the
organization in the path. No request value names a person or a role; the response carries the
caller's own role and nothing else, never a member list.

Not found, never distinguishable. A caller with no membership in the organization, an
organization that does not exist or is someone else's, and a project that is missing, belongs to
another organization or is not visible under the caller's tenant context all answer the same
404 `{"detail": "not_found"}`, byte-identical. An unauthenticated caller is 401
`not_authenticated` (the same answer `require_role` gives). A malformed organization id is the
same 404 as a missing one (the guard resolves it first); a malformed project id is FastAPI's 422.

The guard is a `require_role`-shaped dependency (its closure holds `allowed` and `role_lookup`,
which FTF-0103A's and FTF-1504's route introspection read) admitting all six roles; it differs
from `require_role` only in answering 404 instead of 403 for no membership.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth.rbac_middleware import (
    AuthorizedContext,
    PrincipalResolver,
    Role,
    RoleLookup,
    TenantResolutionError,
    default_principal_resolver,
    default_role_lookup,
    lookup_role_or_outage,
    organization_id_from_path,
)
from app.auth.tenant_isolation_query_guards import TenantContextError
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.projects.project_crud import ProjectNotFoundError, get_project

__all__ = ["MY_ROLE_PATH", "build_my_role_router"]

MY_ROLE_PATH = "/api/v1/organizations/{organization_id}/projects/{project_id}/my-role"
_ALL_ROLES: frozenset[Role] = frozenset(Role)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="not_found")


def _member_of_path_organization(
    *,
    principal_resolver: PrincipalResolver,
    role_lookup: RoleLookup,
) -> Callable[[Request], AuthorizedContext]:
    allowed = _ALL_ROLES
    resolve_organization_id = organization_id_from_path()

    # LOOP-0: a plain `def` (it awaits nothing): FastAPI runs it in the threadpool, so its role
    # lookup -- a database query -- never runs on the event loop.
    def _dependency(request: Request) -> AuthorizedContext:
        principal = principal_resolver(request)
        if principal is None:
            raise HTTPException(status_code=401, detail="not_authenticated")
        try:
            organization_id = resolve_organization_id(request)
        except TenantResolutionError as exc:
            raise _not_found() from exc
        # FTF-LOOP-0-F1: a database outage during the lookup is a typed 503, never a 500.
        role = lookup_role_or_outage(
            role_lookup, principal.issuer, principal.subject, organization_id
        )
        if role is None or role not in allowed:
            # No membership is indistinguishable from a missing or foreign organization.
            raise _not_found()
        return AuthorizedContext(principal=principal, organization_id=organization_id, role=role)

    return _dependency


def build_my_role_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
) -> APIRouter:
    router = APIRouter()
    dependency = Depends(
        _member_of_path_organization(principal_resolver=principal_resolver, role_lookup=role_lookup)
    )

    @router.get(MY_ROLE_PATH)
    async def my_role(
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id  # the guard already bound the caller to the path's organization
        context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, context) as session:
                get_project(session, context, project_id)
        except (ProjectNotFoundError, TenantContextError) as exc:
            raise _not_found() from exc
        return JSONResponse({"role": ctx.role.value})

    return router
