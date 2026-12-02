"""Recorded preflight calibrations (FTF-0703-P2; migration 0053).

The training worker measures a real preflight on one GPU for one stored experiment version
(`workers/training/preflight_calibration.py`) and records it here, through the same tenant-scoped
app-role database path it records its AUTO inputs with (FTF-0702-P2): no worker-to-API network path
exists yet (FTF-0801), and this invents none.

- `record_preflight_calibration` stores one `MeasuredCalibration` for an experiment of the caller's
  own organization and project, only when the measurement was taken with exactly that experiment's
  stored configuration (`config_sha256`); the database insert guard checks the same again. One
  content-free audit row per record.
- `current_calibrations` returns, for one experiment at one `config_sha256`, the newest measurement
  of each device (explicit organization predicate, row-level security underneath).

Every refusal is a `PreflightCalibrationError` whose text is its stable code only.
"""

from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import BigInteger, DateTime, Integer, String, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, Session, mapped_column
from workers.training.preflight_calibration import (
    CALIBRATION_PROBE_SHA256,
    MAX_STORED_INT,
    MeasuredCalibration,
)

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.training.auto_inputs_store import RecordingActor
from app.training.training_experiment_store import (
    TrainingExperimentError,
    get_training_experiment,
)

__all__ = [
    "CalibrationFact",
    "PreflightCalibrationError",
    "TrainingPreflightCalibration",
    "current_calibrations",
    "record_preflight_calibration",
]

_MAX_TEXT: Final = 200
# tokens_per_step and measured_steps are INTEGER columns.
MAX_INT32: Final = 2**31 - 1
_HEX = frozenset("0123456789abcdef")


class PreflightCalibrationError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TrainingPreflightCalibration(Base):
    __tablename__ = "training_preflight_calibrations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    experiment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    device_uuid: Mapped[str] = mapped_column(String(128), nullable=False)
    device_name: Mapped[str] = mapped_column(String(200), nullable=False)
    driver_version: Mapped[str] = mapped_column(String(64), nullable=False)
    cuda_version: Mapped[str] = mapped_column(String(64), nullable=False)
    torch_version: Mapped[str] = mapped_column(String(64), nullable=False)
    tokens_per_second: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tokens_per_step: Mapped[int] = mapped_column(Integer, nullable=False)
    measured_steps: Mapped[int] = mapped_column(Integer, nullable=False)
    elapsed_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    peak_memory_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    probe_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    report_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(200), nullable=False)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(200), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class CalibrationFact:
    """One recorded measurement, as the estimate reads it."""

    calibration_id: str
    device_uuid: str
    device_name: str
    driver_version: str
    tokens_per_second: int
    peak_memory_bytes: int
    measured_at: datetime

    def to_dict(self) -> dict[str, object]:
        return {
            "calibration_id": self.calibration_id,
            "device_uuid": self.device_uuid,
            "device_name": self.device_name,
            "driver_version": self.driver_version,
            "tokens_per_second": self.tokens_per_second,
            "peak_memory_bytes": self.peak_memory_bytes,
            "measured_at": self.measured_at.isoformat(),
        }


def _fail(code: str) -> PreflightCalibrationError:
    return PreflightCalibrationError(code)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _text_ok(value: object, limit: int) -> bool:
    return type(value) is str and 0 < len(value) <= limit and value.isprintable()


def _hex64(value: object) -> bool:
    return type(value) is str and len(value) == 64 and set(value) <= _HEX


def _measured_ok(m: object) -> bool:
    if type(m) is not MeasuredCalibration:
        return False
    numbers = (m.tokens_per_second, m.tokens_per_step, m.measured_steps, m.elapsed_ns)
    return (
        all(type(n) is int and 0 < n <= MAX_STORED_INT for n in (*numbers, m.peak_memory_bytes))
        and m.tokens_per_step <= MAX_INT32
        and m.measured_steps <= MAX_INT32
        and _hex64(m.config_sha256)
        and _hex64(m.report_sha256)
        and _hex64(m.probe_sha256)
        and hmac.compare_digest(m.probe_sha256, CALIBRATION_PROBE_SHA256)
        and _text_ok(m.device_uuid, 128)
        and _text_ok(m.device_name, _MAX_TEXT)
        and all(_text_ok(v, 64) for v in (m.driver_version, m.cuda_version, m.torch_version))
        and isinstance(m.measured_at, datetime)
        and m.measured_at.tzinfo is not None
    )


def record_preflight_calibration(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    measured: MeasuredCalibration,
    worker_id: str,
    actor: RecordingActor,
) -> TrainingPreflightCalibration:
    """Store one measurement of the caller's own experiment, taken with its stored config."""
    if (
        type(actor) is not RecordingActor
        or not _text_ok(actor.actor_id, _MAX_TEXT)
        or not _text_ok(actor.request_id, _MAX_TEXT)
    ):
        raise _fail("invalid_actor")
    if not _text_ok(worker_id, _MAX_TEXT):
        raise _fail("invalid_worker_id")
    if not _measured_ok(measured):
        raise _fail("invalid_calibration")
    try:
        experiment = get_training_experiment(session, context, project_id, experiment_id)
    except TrainingExperimentError as refused:
        raise _fail(refused.code) from None
    if not hmac.compare_digest(measured.config_sha256, experiment.config_sha256):
        raise _fail("calibration_config_mismatch")
    row = TrainingPreflightCalibration(
        organization_id=context.organization_id,
        project_id=experiment.project_id,
        experiment_id=experiment.id,
        config_sha256=measured.config_sha256,
        device_uuid=measured.device_uuid,
        device_name=measured.device_name,
        driver_version=measured.driver_version,
        cuda_version=measured.cuda_version,
        torch_version=measured.torch_version,
        tokens_per_second=measured.tokens_per_second,
        tokens_per_step=measured.tokens_per_step,
        measured_steps=measured.measured_steps,
        elapsed_ns=measured.elapsed_ns,
        peak_memory_bytes=measured.peak_memory_bytes,
        probe_sha256=measured.probe_sha256,
        report_sha256=measured.report_sha256,
        worker_id=worker_id,
        measured_at=measured.measured_at,
        recorded_by=actor.actor_id,
        recorded_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type="worker",
        actor_id=actor.actor_id,
        action="training_preflight_calibration.record",
        resource_type="training_preflight_calibration",
        resource_id=str(row.id),
        request_id=actor.request_id,
        # Content-free: ids, hashes and the measured numbers only.
        details={
            "experiment_id": str(experiment.id),
            "config_sha256": measured.config_sha256,
            "tokens_per_second": measured.tokens_per_second,
            "report_sha256": measured.report_sha256,
        },
    )
    return row


def current_calibrations(
    session: Session,
    context: TenantContext,
    *,
    experiment_id: uuid.UUID,
    config_sha256: str,
) -> list[CalibrationFact]:
    """The newest measurement of each device for this experiment at exactly this config."""
    statement: Any = (
        select(TrainingPreflightCalibration)
        .where(
            TrainingPreflightCalibration.organization_id == context.organization_id,
            TrainingPreflightCalibration.experiment_id == experiment_id,
            TrainingPreflightCalibration.config_sha256 == config_sha256,
        )
        .order_by(
            TrainingPreflightCalibration.measured_at.desc(),
            TrainingPreflightCalibration.id.desc(),
        )
    )
    rows = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    newest: dict[str, CalibrationFact] = {}
    for row in rows:
        if row.device_uuid in newest:
            continue
        newest[row.device_uuid] = CalibrationFact(
            calibration_id=str(row.id),
            device_uuid=row.device_uuid,
            device_name=row.device_name,
            driver_version=row.driver_version,
            tokens_per_second=row.tokens_per_second,
            peak_memory_bytes=row.peak_memory_bytes,
            measured_at=_aware(row.measured_at),
        )
    return sorted(newest.values(), key=lambda fact: fact.device_uuid)
