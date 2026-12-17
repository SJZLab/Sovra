"""A training run's numeric metrics (FTF-0711-P1, P2; migrations 0065 `training_run_metrics`,
0067 per attempt).

P2: every `training-job run` invocation is one attempt (`attempt_id`, chosen by the worker). It
writes while it runs (each published checkpoint's new steps) and, when it COMPLETED, a last write
with the remaining points and its `end` row (kind 4, step = the last global step). An attempt
with no `end` row is that attempt's partial progress; `generations` picks, per publication
generation, the latest attempt and says whether it completed. Once an attempt has its `end` row
the guard refuses anything more for it (`attempt_complete`).

`record_run_metrics` is called by `training-job run` (as `sovra_app`) for one job's completed run:
the trainer's per-step series, its evaluations and the preflight step's peak memory, all for one
publication generation, written in one transaction (all rows or none) under the lease the run
held, at that lease's holder and fencing epoch. The 0065 guard checks the lease again with the
database's own view -- active, not claimed for reaping, this holder and epoch, bound by its
heartbeat to this project and job, and no later generation of the job recorded -- and any refusal
is a typed `RunMetricsError`:

- `lease_not_found`, `lease_not_active`, `stale_epoch`, `not_this_job`, `stale_generation`,
  `attempt_complete` (the guard's codes);
- `invalid_request`: a value that is not a finite number in its bounds, a missing or extra field,
  a non-integer step -- refused here before anything is sent, and again by the table's CHECKs;
- `duplicate_point`: the same point of the same generation was already recorded (insert-only:
  never a replacement).

Content-free by construction: every value is an `int` or `float` (`bool` and every other type are
refused), and the table has no text column for a metric. `metrics_for` reads one job's series in
this organization (row-level security: another organization's job reads as empty).
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import BigInteger, DateTime, Float, Integer, SmallInteger, String, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.device_lease_store import DeviceLeaseActor
from app.db.tenant_context import TenantContext

__all__ = [
    "ERROR_CODES",
    "KIND_EVAL",
    "KIND_PREFLIGHT_MEMORY",
    "KIND_TRAIN",
    "TABLE",
    "EvalMetric",
    "GenerationView",
    "KIND_END",
    "MemoryMetric",
    "RunMetricsError",
    "RunMetricsRow",
    "StoredMetric",
    "TrainMetric",
    "generations",
    "metrics_for",
    "record_run_metrics",
    "stored",
]

TABLE: Final = "training_run_metrics"
KIND_TRAIN: Final = 1
KIND_EVAL: Final = 2
KIND_PREFLIGHT_MEMORY: Final = 3
KIND_END: Final = 4
CPU_DEVICE_INDEX: Final = -1
MAX_STEP: Final = 10_000_000
MAX_VALUE: Final = 1_000_000.0
MAX_TOKENS: Final = 10**15
MAX_MEMORY_BYTES: Final = 2**50
MAX_GENERATION: Final = 1_000_000
MAX_POINTS: Final = 200_000
_TRIGGER_CODE: Final = re.compile(
    r"training_metrics_(lease_not_found|lease_not_active|stale_epoch|not_this_job|stale_generation"
    r"|attempt_complete)"
)

ERROR_CODES: Final = {
    "invalid_request": "a metric, lease, holder, epoch or generation is malformed or out of range",
    "lease_not_found": "no lease with that id exists for this organization",
    "lease_not_active": "the lease is not active or is being reaped",
    "stale_epoch": "the lease is held by another holder or at another fencing epoch",
    "not_this_job": "the lease's heartbeat does not bind it to this project and job",
    "stale_generation": "a later publication generation of this job is already recorded",
    "duplicate_point": "this point of this attempt is already recorded",
    "attempt_complete": "this attempt already recorded its end; nothing more is accepted for it",
}


class RunMetricsError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RunMetricsRow(Base):
    __tablename__ = TABLE

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    publication_generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    kind: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    step: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_index: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    holder_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    fencing_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    epoch: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    loss: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    learning_rate: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    grad_norm: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    trainable_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    eval_loss: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    peak_memory_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class TrainMetric:
    step: int
    epoch: float
    loss: float
    learning_rate: float
    grad_norm: float
    trainable_tokens: int


@dataclass(frozen=True)
class EvalMetric:
    step: int
    eval_loss: float


@dataclass(frozen=True)
class MemoryMetric:
    """The preflight step's peak memory on one device: a GPU index, or `CPU_DEVICE_INDEX`."""

    device_index: int
    peak_memory_bytes: int


@dataclass(frozen=True)
class StoredMetric:
    publication_generation: int
    attempt_id: uuid.UUID
    kind: int
    step: int
    device_index: int
    fencing_epoch: int
    epoch: float | None
    loss: float | None
    learning_rate: float | None
    grad_norm: float | None
    trainable_tokens: int | None
    eval_loss: float | None
    peak_memory_bytes: int | None
    recorded_at: datetime


@dataclass(frozen=True)
class GenerationView:
    """One publication generation as a reader sees it: its latest attempt (the largest fencing
    epoch, then the latest write), whether that attempt COMPLETED (it has its `end` row) and its
    points; the other attempts of the generation are listed as partial progress, never as the
    generation's result."""

    publication_generation: int
    attempt_id: uuid.UUID
    completed: bool
    end_step: int | None
    points: tuple[StoredMetric, ...]
    other_attempts: tuple[uuid.UUID, ...]


def _int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _number(value: object, low: float, high: float, *, inclusive_high: bool = False) -> bool:
    if type(value) not in (int, float):
        return False
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number) or number < low:
        return False
    return number <= high if inclusive_high else number < high


def _train_ok(point: object) -> bool:
    return (
        type(point) is TrainMetric
        and _int(point.step, 1, MAX_STEP)
        and _number(point.epoch, 0.0, MAX_VALUE)
        and _number(point.loss, 0.0, MAX_VALUE)
        and _number(point.learning_rate, 0.0, 1.0, inclusive_high=True)
        and _number(point.grad_norm, 0.0, MAX_VALUE)
        and _int(point.trainable_tokens, 0, MAX_TOKENS - 1)
    )


def _eval_ok(point: object) -> bool:
    return (
        type(point) is EvalMetric
        # step 0 is the trainer's baseline evaluation, before the first optimizer step
        and _int(point.step, 0, MAX_STEP)
        and _number(point.eval_loss, 0.0, MAX_VALUE)
    )


def _memory_ok(point: object) -> bool:
    return (
        type(point) is MemoryMetric
        and _int(point.device_index, CPU_DEVICE_INDEX, 63)
        and _int(point.peak_memory_bytes, 1, MAX_MEMORY_BYTES - 1)
    )


def _check(
    project_id: object,
    job_id: object,
    lease_id: object,
    holder_ref: object,
    fencing_epoch: object,
    generation: object,
    attempt_id: object,
    end_step: object,
    train: Sequence[object],
    evals: Sequence[object],
    memory: Sequence[object],
) -> None:
    if (
        not all(isinstance(i, uuid.UUID) for i in (project_id, job_id, lease_id))
        or type(holder_ref) is not str
        or not holder_ref
        or len(holder_ref) > 128
        or not _int(fencing_epoch, 1, 2**63 - 1)
        or not _int(generation, 1, MAX_GENERATION)
        or not isinstance(attempt_id, uuid.UUID)
        or not (end_step is None or _int(end_step, 0, MAX_STEP))
        or len(train) + len(evals) + len(memory) > MAX_POINTS
        or not all(_train_ok(p) for p in train)
        or not all(_eval_ok(p) for p in evals)
        or not all(_memory_ok(p) for p in memory)
    ):
        raise RunMetricsError("invalid_request")


def record_run_metrics(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    lease_id: uuid.UUID,
    holder_ref: str,
    fencing_epoch: int,
    publication_generation: int,
    attempt_id: uuid.UUID,
    train: Iterable[TrainMetric],
    evals: Iterable[EvalMetric],
    memory: Iterable[MemoryMetric],
    actor: DeviceLeaseActor,
    end_step: int | None = None,
) -> int:
    """Writes one attempt's points (all or none) and returns how many rows; with `end_step`, the
    attempt's `end` row too, written after its points (the attempt COMPLETED). See the module."""
    train, evals, memory = list(train), list(evals), list(memory)
    _check(
        project_id,
        job_id,
        lease_id,
        holder_ref,
        fencing_epoch,
        publication_generation,
        attempt_id,
        end_step,
        train,
        evals,
        memory,
    )
    common: dict[str, Any] = {
        "organization_id": context.organization_id,
        "project_id": project_id,
        "job_id": job_id,
        "publication_generation": publication_generation,
        "attempt_id": attempt_id,
        "lease_id": lease_id,
        "holder_ref": holder_ref,
        "fencing_epoch": fencing_epoch,
    }
    rows = [
        RunMetricsRow(
            **common,
            kind=KIND_TRAIN,
            step=p.step,
            device_index=0,
            epoch=float(p.epoch),
            loss=float(p.loss),
            learning_rate=float(p.learning_rate),
            grad_norm=float(p.grad_norm),
            trainable_tokens=p.trainable_tokens,
        )
        for p in train
    ]
    rows += [
        RunMetricsRow(
            **common, kind=KIND_EVAL, step=p.step, device_index=0, eval_loss=float(p.eval_loss)
        )
        for p in evals
    ]
    rows += [
        RunMetricsRow(
            **common,
            kind=KIND_PREFLIGHT_MEMORY,
            step=0,
            device_index=p.device_index,
            peak_memory_bytes=p.peak_memory_bytes,
        )
        for p in memory
    ]
    end = (
        []
        if end_step is None
        else [RunMetricsRow(**common, kind=KIND_END, step=end_step, device_index=0)]
    )
    try:
        with session.begin_nested():
            session.add_all(rows)
            session.flush()
            # The end row after every point of the write: the guard refuses anything for an
            # attempt that already has one.
            session.add_all(end)
            session.flush()
    except IntegrityError as exc:
        found = _TRIGGER_CODE.search(str(exc.orig))
        if found is not None:
            raise RunMetricsError(found.group(1)) from None
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise RunMetricsError("duplicate_point") from None
        raise
    except DBAPIError as exc:
        found = _TRIGGER_CODE.search(str(exc.orig))
        if found is None:
            raise
        raise RunMetricsError(found.group(1)) from None
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action="training_run_metrics.record",
        resource_type="training_job",
        resource_id=str(job_id),
        request_id=actor.request_id,
        details={
            "publication_generation": publication_generation,
            "attempt_id": str(attempt_id),
            "fencing_epoch": fencing_epoch,
            "points": len(rows),
            "end": end_step is not None,
        },
    )
    return len(rows) + len(end)


def metrics_for(session: Session, context: TenantContext, job_id: uuid.UUID) -> list[StoredMetric]:
    """One job's recorded points in this organization, ordered by generation, attempt, kind, step
    and device. Another organization's job reads as having none (row-level security)."""
    if not isinstance(job_id, uuid.UUID):
        raise RunMetricsError("invalid_request")
    statement: Any = (
        select(RunMetricsRow)
        .where(
            RunMetricsRow.organization_id == context.organization_id,
            RunMetricsRow.job_id == job_id,
        )
        .order_by(
            RunMetricsRow.publication_generation,
            RunMetricsRow.attempt_id,
            RunMetricsRow.kind,
            RunMetricsRow.step,
            RunMetricsRow.device_index,
        )
    )
    rows = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    return [stored(r) for r in rows]


def stored(r: RunMetricsRow) -> StoredMetric:
    """One stored row as the numbers a reader gets (no identity beyond the attempt and epoch)."""
    return StoredMetric(
        publication_generation=r.publication_generation,
        attempt_id=r.attempt_id,
        kind=r.kind,
        step=r.step,
        device_index=r.device_index,
        fencing_epoch=r.fencing_epoch,
        epoch=r.epoch,
        loss=r.loss,
        learning_rate=r.learning_rate,
        grad_norm=r.grad_norm,
        trainable_tokens=r.trainable_tokens,
        eval_loss=r.eval_loss,
        peak_memory_bytes=r.peak_memory_bytes,
        recorded_at=r.recorded_at,
    )


def generations(points: Iterable[StoredMetric]) -> list[GenerationView]:
    """Per publication generation (ascending): its latest attempt -- the largest fencing epoch,
    then the latest write, then the attempt id (a total order) -- with that attempt's points,
    whether it COMPLETED (its `end` row) and the generation's other attempts (partial progress)."""
    by_generation: dict[int, dict[uuid.UUID, list[StoredMetric]]] = {}
    for point in points:
        by_generation.setdefault(point.publication_generation, {}).setdefault(
            point.attempt_id, []
        ).append(point)
    views = []
    for generation in sorted(by_generation):
        attempts = by_generation[generation]

        def rank(attempt: uuid.UUID, attempts: Any = attempts) -> tuple[int, datetime, str]:
            rows = attempts[attempt]
            return (
                max(r.fencing_epoch for r in rows),
                max(r.recorded_at for r in rows),
                str(attempt),
            )

        latest = max(attempts, key=rank)
        rows = attempts[latest]
        ends = [r.step for r in rows if r.kind == KIND_END]
        views.append(
            GenerationView(
                publication_generation=generation,
                attempt_id=latest,
                completed=bool(ends),
                end_step=ends[0] if ends else None,
                points=tuple(r for r in rows if r.kind != KIND_END),
                other_attempts=tuple(sorted((a for a in attempts if a != latest), key=str)),
            )
        )
    return views
