"""The row locks `qualify_staging` takes (FTF-1008-P2): one organization-scoped row of a given
model, FOR UPDATE or FOR SHARE. Kept apart from the staging store so that no row lock is written
in a module that reads the gateway alias binding table: FTF-1006-P3a-F2 keeps that table's only
row lock on the registration path, and its static scan pins it per module. The store passes only
the staging and the serving deployment models here, never the binding."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.tenant_isolation_query_guards import execute_tenant_scoped

__all__ = ["locked_row"]


def locked_row(
    session: Session, organization_id: uuid.UUID, model: Any, row_id: uuid.UUID, *, share: bool
) -> Any:
    """The row `row_id` of `model` in this organization, locked FOR SHARE (`share`) or FOR UPDATE
    until the caller's transaction ends; None when the organization holds no such row."""
    statement = (
        select(model)
        .where(model.organization_id == organization_id, model.id == row_id)
        .with_for_update(read=share)
    )
    return execute_tenant_scoped(session, organization_id, statement).scalar_one_or_none()
