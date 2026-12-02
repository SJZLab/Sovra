"""Training estimate route (FTF-0703-P1; Sections 14, 18-19, 70.3, 77).

One operation, declared in `packages/contracts/openapi/07-interface.yaml`:

- `POST /api/v1/organizations/{organization_id}/projects/{project_id}/training/estimate`
  estimates one saved training experiment (`app.training.training_estimate`). It writes nothing
  and reserves nothing: POST only because the request names inputs in a body.

The route sits behind `require_role` (FTF-0104): the organization comes from the path, the role
from the caller's membership of that organization, and the tenant-scoped session from that
authorized context. Callers are the roles that may save a training experiment (the ML engineer and
the organization admin), the people who would start it. The body is exactly
`{experiment_id, cost_profile_id}` plus an optional `expected_inputs_sha256`, in at most 4 KiB of
strict JSON; anything else is 400 `invalid_body`. A missing experiment, one of another project and
one of another organization are the same 404 `not_found`; a missing or foreign cost profile is the
same BLOCKED `rate_profile_unavailable` estimate.

Each answer logs one content-free `sovra.training.estimate` event: ids, status, the inputs digest
and the elapsed time; never a rate, a budget amount or a configuration value.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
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
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.training_estimate import TrainingEstimateError, estimate_training
from app.training.training_experiment_store import STORE_ERROR_CODES

__all__ = [
    "ESTIMATE_PATH",
    "ESTIMATE_ROLES",
    "MAX_BODY_BYTES",
    "build_training_estimate_router",
]

ESTIMATE_PATH: Final = (
    "/api/v1/organizations/{organization_id}/projects/{project_id}/training/estimate"
)
MAX_BODY_BYTES: Final = 4 * 1024
ESTIMATE_ROLES: Final = frozenset({Role.ML_ENGINEER, Role.ORGANIZATION_ADMIN})
_REQUIRED_KEYS: Final = frozenset({"experiment_id", "cost_profile_id"})
_OPTIONAL_KEYS: Final = frozenset({"expected_inputs_sha256"})
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_event_log = logging.getLogger("sovra.training.estimate")


def _invalid_body() -> HTTPException:
    return HTTPException(status_code=400, detail="invalid_body")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _canonical_uuid(value: object) -> uuid.UUID:
    """A canonical lowercase hyphenated UUID string, nothing else."""
    if type(value) is not str:
        raise _invalid_body()
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise _invalid_body() from None
    if str(parsed) != value:
        raise _invalid_body()
    return parsed


async def _read_body(request: Request) -> tuple[uuid.UUID, uuid.UUID, str | None]:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise _invalid_body()
    try:
        payload = json.loads(
            raw, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError):
        raise _invalid_body() from None
    if type(payload) is not dict:
        raise _invalid_body()
    keys = set(payload)
    if not _REQUIRED_KEYS <= keys or not keys <= _REQUIRED_KEYS | _OPTIONAL_KEYS:
        raise _invalid_body()
    expected = payload.get("expected_inputs_sha256")
    if "expected_inputs_sha256" in payload and (
        type(expected) is not str or _SHA256.fullmatch(expected) is None
    ):
        raise _invalid_body()
    return (
        _canonical_uuid(payload["experiment_id"]),
        _canonical_uuid(payload["cost_profile_id"]),
        expected,
    )


def _now() -> datetime:
    return datetime.now(UTC)


def build_training_estimate_router(
    session_factory: Callable[[], Session],
    *,
    principal_resolver: PrincipalResolver = default_principal_resolver,
    role_lookup: RoleLookup = default_role_lookup,
    now: Callable[[], datetime] = _now,
) -> APIRouter:
    router = APIRouter()
    dependency = Depends(
        require_role(
            ESTIMATE_ROLES,
            principal_resolver=principal_resolver,
            role_lookup=role_lookup,
            oversize_error=(400, "invalid_body"),
        )
    )

    @router.post(ESTIMATE_PATH)
    async def estimate(
        request: Request,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ctx: AuthorizedContext = dependency,
    ) -> JSONResponse:
        del organization_id  # the organization is the authorized context's, resolved from the path
        started = time.monotonic()
        experiment_id, cost_profile_id, expected = await _read_body(request)
        tenant_context = TenantContext.from_authorized_context(ctx)
        try:
            with tenant_scoped_session_for(session_factory, tenant_context) as session:
                body = estimate_training(
                    session,
                    tenant_context,
                    project_id,
                    experiment_id=experiment_id,
                    cost_profile_id=cost_profile_id,
                    expected_inputs_sha256=expected,
                    now=now,
                )
        except TenantContextError:
            raise HTTPException(status_code=404, detail="not_found") from None
        except TrainingEstimateError as exc:
            status = STORE_ERROR_CODES.get(exc.code, 500)
            raise HTTPException(status_code=status, detail=exc.code) from None
        _event_log.info(
            "training estimate",
            extra={
                "event": "training.estimate",
                "organization_id": str(tenant_context.organization_id),
                "project_id": str(project_id),
                "experiment_id": str(experiment_id),
                "status": body["status"],
                "paid_start_allowed": body["paid_start"]["allowed"],
                "inputs_sha256": body["inputs_sha256"],
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return JSONResponse(body)

    return router
