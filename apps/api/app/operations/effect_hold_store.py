"""Restore effect holds (FTF-1603-P1; migration 0074).

After a restore into a clean system, one hold per organisation per restore id keeps every effect
(a lease, a training run, a BYOC submit, a serving start or registration, a development suite with
a route) from launching until the restore operator releases it. The restored workflow history,
leases and serving records are data; they never relaunch paid jobs by themselves.

- `assert_effects_released(session, context)`: the gate every effect entry point calls. It raises
  `EffectsPausedAfterRestore` (code `effects_paused_after_restore`) while ANY hold of the
  organisation is `held`. It reads through the caller's tenant-scoped transaction, so another
  organisation's hold is invisible; a database fault propagates (a missed read is never a pass).
- `hold_organizations` / `release_hold` / `holds_for`: the restore operator's writes and reads.
  They run on the privileged restore connection (the one that runs `pg_restore`); `sovra_app`
  holds SELECT only on the table, so a worker can neither insert nor release a hold.

Live callers: `scripts/restore_automation.py` (writes), and the effect entry points listed above
(`assert_effects_released`, through `workers/common/effect_gate.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import DateTime, String, func, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext

__all__ = [
    "EFFECTS_PAUSED_CODE",
    "EffectsPausedAfterRestore",
    "RestoreEffectHold",
    "assert_effects_released",
    "hold_organizations",
    "holds_for",
    "release_hold",
]

EFFECTS_PAUSED_CODE: Final = "effects_paused_after_restore"


class EffectsPausedAfterRestore(Exception):
    """An effect was refused because a restore hold is still `held`; the text is the code."""

    def __init__(self, restore_ids: Sequence[uuid.UUID]) -> None:
        super().__init__(EFFECTS_PAUSED_CODE)
        self.code = EFFECTS_PAUSED_CODE
        self.restore_ids = tuple(restore_ids)


class RestoreEffectHold(Base):
    __tablename__ = "restore_effect_holds"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    restore_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by: Mapped[str | None] = mapped_column(String(200), nullable=True)


@dataclass(frozen=True)
class HoldRow:
    organization_id: uuid.UUID
    restore_id: uuid.UUID
    state: str


def assert_effects_released(session: Session, context: TenantContext) -> None:
    """Raise `EffectsPausedAfterRestore` while the organisation holds any `held` row."""
    statement = select(RestoreEffectHold.restore_id).where(
        RestoreEffectHold.organization_id == context.organization_id,
        RestoreEffectHold.state == "held",
    )
    held = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    if held:
        raise EffectsPausedAfterRestore(sorted(held, key=str))


def hold_organizations(
    session: Session, restore_id: uuid.UUID, organization_ids: Iterable[uuid.UUID], *, actor: str
) -> list[uuid.UUID]:
    """Insert one `held` row per organisation, all in the caller's transaction (all or none).

    The restore operator's call, on the privileged connection. An empty organisation list is
    refused: a restore that held nobody would look paused and pause nothing."""
    ids = sorted(set(organization_ids), key=str)
    if not ids:
        raise ValueError("a restore hold needs at least one organization")
    for organization_id in ids:
        session.add(
            RestoreEffectHold(
                id=uuid.uuid4(),
                organization_id=organization_id,
                restore_id=restore_id,
                state="held",
                created_by=actor,
            )
        )
    session.flush()
    return ids


def release_hold(
    session: Session, restore_id: uuid.UUID, organization_id: uuid.UUID, *, actor: str
) -> bool:
    """Release one organisation's hold of one restore; False when it is not `held`."""
    found: Any = session.execute(
        select(RestoreEffectHold).where(
            RestoreEffectHold.organization_id == organization_id,
            RestoreEffectHold.restore_id == restore_id,
            RestoreEffectHold.state == "held",
        )
    ).scalar_one_or_none()
    if found is None:
        return False
    found.state = "released"
    found.released_at = func.now()
    found.released_by = actor
    session.flush()
    return True


def holds_for(session: Session, restore_id: uuid.UUID) -> list[HoldRow]:
    """Every organisation's hold of one restore (the operator's `restore status`)."""
    rows = session.execute(
        select(
            RestoreEffectHold.organization_id, RestoreEffectHold.restore_id, RestoreEffectHold.state
        )
        .where(RestoreEffectHold.restore_id == restore_id)
        .order_by(RestoreEffectHold.organization_id)
    ).all()
    return [HoldRow(r[0], r[1], r[2]) for r in rows]
