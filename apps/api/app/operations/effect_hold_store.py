"""Restore effect holds: the durable pause of a restored system (FTF-1603-P1; migration 0074).

A system restored from a backup starts PAUSED. Its restored workflow history, leases, jobs and
deployments must not relaunch paid work, so `scripts/restore_automation.py` writes one hold per
organisation per restore before any worker is pointed at the restored database, and every entry
point that launches an effect reads the hold first.

- `assert_effects_released(session, organization_id)`: the gate. It raises `EffectsPaused`
  (`effects_paused_after_restore`) while the organisation has any hold that is not released. It
  reads in the caller's tenant-scoped session as `sovra_app`, which can read a hold and never
  write or clear one.
- `assert_effects_released_from_environment(environ, organization_id)`: the same gate for a
  command-line worker. With no `SOVRA_DATABASE_URL` the process has no database, so there is no
  hold it could read and the gate passes (a restored system always has a database; a worker with
  none cannot launch against it). A database that cannot be read is `EffectHoldUnreadable`
  (`effect_hold_unreadable`), a refusal: an unreadable hold is never taken as released.
- `place_hold` / `release_hold`: the restore operator's half (`sovra_restore_operator`). They run
  in one tenant-scoped transaction; the database refuses a second release and any other change.

A refusal carries its stable code only. Nothing here reads or returns customer content.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import DateTime, ForeignKey, String, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext, tenant_scoped_session_for

__all__ = [
    "CODE_EFFECTS_PAUSED",
    "CODE_HOLD_UNREADABLE",
    "EffectHold",
    "EffectHoldUnreadable",
    "EffectsPaused",
    "RestoreEffectHold",
    "active_holds",
    "assert_effects_released",
    "assert_effects_released_from_environment",
    "holds_of",
    "place_hold",
    "release_hold",
]

CODE_EFFECTS_PAUSED: Final = "effects_paused_after_restore"
CODE_HOLD_UNREADABLE: Final = "effect_hold_unreadable"
DATABASE_URL_ENV: Final = "SOVRA_DATABASE_URL"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")


class EffectsPaused(Exception):
    """The organisation is under a restore hold: nothing may be launched. Text is the code."""

    code = CODE_EFFECTS_PAUSED

    def __init__(self, organization_id: uuid.UUID, restore_ids: tuple[uuid.UUID, ...]) -> None:
        super().__init__(CODE_EFFECTS_PAUSED)
        self.organization_id = organization_id
        self.restore_ids = restore_ids


class EffectHoldUnreadable(Exception):
    """The hold could not be read, so it is not taken as released. Text is the code."""

    code = CODE_HOLD_UNREADABLE

    def __init__(self) -> None:
        super().__init__(CODE_HOLD_UNREADABLE)


class RestoreEffectHold(Base):
    __tablename__ = "restore_effect_holds"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id"), primary_key=True
    )
    restore_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    backup_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    release_evidence_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


@dataclass(frozen=True)
class EffectHold:
    organization_id: uuid.UUID
    restore_id: uuid.UUID
    backup_id: str
    released: bool
    released_by: str | None
    release_evidence_sha256: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "organization_id": str(self.organization_id),
            "restore_id": str(self.restore_id),
            "backup_id": self.backup_id,
            "released": self.released,
            "released_by": self.released_by,
            "release_evidence_sha256": self.release_evidence_sha256,
        }


def _view(row: RestoreEffectHold) -> EffectHold:
    return EffectHold(
        organization_id=row.organization_id,
        restore_id=row.restore_id,
        backup_id=row.backup_id,
        released=row.released_at is not None,
        released_by=row.released_by,
        release_evidence_sha256=row.release_evidence_sha256,
    )


def holds_of(session: Session, organization_id: uuid.UUID) -> list[EffectHold]:
    """Every hold of the organisation, released or not (the restore status read-back)."""
    statement = (
        select(RestoreEffectHold)
        .where(RestoreEffectHold.organization_id == organization_id)
        .order_by(RestoreEffectHold.created_at, RestoreEffectHold.restore_id)
    )
    rows = execute_tenant_scoped(session, organization_id, statement).scalars().all()
    return [_view(row) for row in rows]


def active_holds(session: Session, organization_id: uuid.UUID) -> list[EffectHold]:
    return [hold for hold in holds_of(session, organization_id) if not hold.released]


def assert_effects_released(session: Session, organization_id: uuid.UUID) -> None:
    """The gate: raise `EffectsPaused` while the organisation has an unreleased hold."""
    active = active_holds(session, organization_id)
    if active:
        raise EffectsPaused(organization_id, tuple(hold.restore_id for hold in active))


def assert_effects_released_from_environment(
    environ: Mapping[str, str],
    organization_id: uuid.UUID,
    *,
    session_factory: Callable[[], Session] | None = None,
) -> None:
    """The gate for a command-line worker (see the module text for the no-database case)."""
    if session_factory is None:
        url = environ.get(DATABASE_URL_ENV, "")
        if not url:
            return
        session_factory = _session_factory(url)
    try:
        with tenant_scoped_session_for(
            session_factory, TenantContext(organization_id=organization_id)
        ) as session:
            assert_effects_released(session, organization_id)
    except (OperationalError, InterfaceError, DBAPIError) as exc:
        raise EffectHoldUnreadable from exc


def _session_factory(url: str) -> Callable[[], Session]:
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard

    engine = create_platform_engine(url)
    install_tenant_pool_reset_guard(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def place_hold(
    session: Session,
    organization_id: uuid.UUID,
    *,
    restore_id: uuid.UUID,
    backup_id: str,
    actor: str,
) -> EffectHold:
    """Insert the organisation's hold for this restore (the restore operator role)."""
    row = RestoreEffectHold(
        organization_id=organization_id,
        restore_id=restore_id,
        backup_id=backup_id,
        created_by=actor,
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        raise EffectsPaused(organization_id, (restore_id,)) from exc
    session.refresh(row)
    return _view(row)


def release_hold(
    session: Session,
    organization_id: uuid.UUID,
    *,
    restore_id: uuid.UUID,
    actor: str,
    evidence_sha256: str,
) -> EffectHold:
    """Release one hold once, with the SHA-256 of the evidence that justified it."""
    if not _SHA256.fullmatch(evidence_sha256):
        raise ValueError("evidence_sha256 must be a lower-case SHA-256")
    statement = (
        update(RestoreEffectHold)
        .where(
            RestoreEffectHold.organization_id == organization_id,
            RestoreEffectHold.restore_id == restore_id,
            RestoreEffectHold.released_at.is_(None),
        )
        .values(
            released_at=datetime.now().astimezone(),
            released_by=actor,
            release_evidence_sha256=evidence_sha256,
        )
        .returning(RestoreEffectHold.restore_id)
    )
    found = execute_tenant_scoped(session, organization_id, statement).first()
    if found is None:
        raise ValueError("hold_not_active")
    held = [h for h in holds_of(session, organization_id) if h.restore_id == restore_id]
    return held[0]
