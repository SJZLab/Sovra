"""Adapter reload records (FTF-0716-P4; migration 0075): the append-only record of each reload probe
of a factory adapter, and the one reader that decides from them.

A record binds what the adapter answered on one serving profile to the adapter version and digest,
the base version and digest, the probe prompt's sha256, the decoding parameters' sha256, the
profile and whether the run was simulated, with the status (`smoke_passed` / `smoke_failed`), the
largest logit change the adapter made (`max_logit_delta`, kept so a vanishing but positive change
stays visible) and, for a pass, both answers' sha256 and the adapted answer's token ids.

Rows are never changed or removed (the database refuses it); a later probe is a new row.

`latest_reload_record` is the reader. The NEWEST record of the exact binding decides (FTF-0716
amendment 1): it must be `smoke_passed`, or the answer is `latest_reload_failed`, however many
older records passed; it must not be simulated (`reload_record_simulated`: simulated evidence never
qualifies, amendment 2); no record at all is `no_reload_record`. A record of another profile, base
digest, prompt or decoding is not this binding's and is never read in its place.

A smoke record is never qualification: the status column admits only the two smoke values, and full
qualification is FTF-0611's sealed evaluation run, which writes nothing here.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import BigInteger, Boolean, DateTime, Float, Identity, String, func, select
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext

__all__ = [
    "READ_ERROR_CODES",
    "SMOKE_FAILED",
    "SMOKE_PASSED",
    "STATUSES",
    "AdapterReloadRecord",
    "AdapterReloadRecordError",
    "add_reload_record",
    "latest_reload_record",
]

SMOKE_PASSED: Final = "smoke_passed"
SMOKE_FAILED: Final = "smoke_failed"
STATUSES: Final = (SMOKE_PASSED, SMOKE_FAILED)
READ_ERROR_CODES: Final = ("latest_reload_failed", "no_reload_record", "reload_record_simulated")


class AdapterReloadRecordError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AdapterReloadRecord(Base):
    __tablename__ = "adapter_reload_records"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    base_model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    adapter_weights_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    base_weights_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    probe_prompt_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    decoding_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    serving_profile: Mapped[str] = mapped_column(String(64), nullable=False)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    max_logit_delta: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    answer_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_answer_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    answer_token_ids: Mapped[Any] = mapped_column(JSONB, nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def add_reload_record(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    base_model_version_id: uuid.UUID,
    adapter_weights_digest: str,
    base_weights_digest: str,
    probe_prompt_sha256: str,
    decoding_sha256: str,
    serving_profile: str,
    simulated: bool,
    status: str,
    failure_code: str | None,
    max_logit_delta: float | None,
    answer_sha256: str | None,
    base_answer_sha256: str | None,
    answer_token_ids: list[int] | None,
    created_by: str,
) -> AdapterReloadRecord:
    """Appends one record in the tenant (the database checks the binding against the registry and
    refuses anything but the two smoke statuses)."""
    record = AdapterReloadRecord(
        organization_id=context.organization_id,
        project_id=project_id,
        model_version_id=model_version_id,
        base_model_version_id=base_model_version_id,
        adapter_weights_digest=adapter_weights_digest,
        base_weights_digest=base_weights_digest,
        probe_prompt_sha256=probe_prompt_sha256,
        decoding_sha256=decoding_sha256,
        serving_profile=serving_profile,
        simulated=simulated,
        status=status,
        failure_code=failure_code,
        max_logit_delta=max_logit_delta,
        answer_sha256=answer_sha256,
        base_answer_sha256=base_answer_sha256,
        answer_token_ids=answer_token_ids,
        created_by=created_by,
    )
    session.add(record)
    session.flush()
    return record


def latest_reload_record(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    *,
    serving_profile: str,
    probe_prompt_sha256: str,
    decoding_sha256: str,
    base_weights_digest: str,
) -> AdapterReloadRecord:
    """The newest record of exactly this binding, when it is a non-simulated `smoke_passed`; else
    the typed refusal (see the module docstring)."""
    statement = (
        select(AdapterReloadRecord)
        .where(
            AdapterReloadRecord.organization_id == context.organization_id,
            AdapterReloadRecord.project_id == project_id,
            AdapterReloadRecord.model_version_id == model_version_id,
            AdapterReloadRecord.serving_profile == serving_profile,
            AdapterReloadRecord.probe_prompt_sha256 == probe_prompt_sha256,
            AdapterReloadRecord.decoding_sha256 == decoding_sha256,
            AdapterReloadRecord.base_weights_digest == base_weights_digest,
        )
        .order_by(AdapterReloadRecord.seq.desc())
        .limit(1)
    )
    newest: AdapterReloadRecord | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    if newest is None:
        raise AdapterReloadRecordError("no_reload_record")
    if newest.simulated is not False:
        raise AdapterReloadRecordError("reload_record_simulated")
    if newest.status != SMOKE_PASSED:
        raise AdapterReloadRecordError("latest_reload_failed")
    return newest
