"""A training run's numeric metrics and cost, as a reader sees them (FTF-0711-P3).

`read_run_metrics` answers `GET .../projects/{project_id}/training/runs/{job_id}/metrics` for one
job of one project in the caller's organization (the job is the run until a training-run table
exists). Everything is read in the caller's one tenant-scoped unit of work as `sovra_app`, so
row-level security decides what an id can see:

- the project must be this organization's, and the job must be known in it -- recorded metrics,
  a lease heartbeat bound to (project, job), or an actual-cost ledger row of (project, job).
  Anything else -- a missing job, a job of another project, of another organization, or a missing
  project -- is the same `not_found`;
- `generations`: per publication generation, the latest attempt (`run_metrics_store.generations`:
  largest fencing epoch, then latest write), `completed` only when that attempt recorded its `end`
  row, its train / eval / preflight-memory points (numbers only), and the generation's other
  attempts as partial progress, never as its result. An optional `generation` narrows it to one;
- `cost`: projected from the FTF-0807 actual-cost ledger, never stored with the metrics and never
  computed here: for every lease the job ran under, that lease's latest ledger row (PENDING or
  SETTLED, its currency and amounts as recorded, its pending reasons). A lease with no ledger row
  yet is listed as `unreconciled` -- never a zero cost. Totals are per currency, and only over the
  leases that have a row.

Bounded: more than `MAX_POINTS` stored points for the request is `too_many_points` (narrow it to
one `generation`); more than `MAX_LEASES` leases is `too_many_leases`. Never a silent truncation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.compute.cost_ledger_store import ComputeCostLedgerEntry
from app.compute.lease_heartbeat_store import LeaseHeartbeatRow
from app.db.tenant_context import TenantContext
from app.projects.project_schema import Project
from app.training import run_metrics_store as rm

__all__ = [
    "ERROR_CODES",
    "MAX_LEASES",
    "MAX_POINTS",
    "RunMetricsViewError",
    "read_run_metrics",
]

MAX_POINTS: Final = 200_000
MAX_LEASES: Final = 1_000
ERROR_CODES: Final = {
    "not_found": 404,
    "invalid_request": 400,
    "too_many_points": 422,
    "too_many_leases": 422,
}


class RunMetricsViewError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = ERROR_CODES[code]


@dataclass(frozen=True)
class _Scope:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    job_id: uuid.UUID


def _rows(session: Session, context: TenantContext, statement: Any) -> list[Any]:
    return list(execute_tenant_scoped(session, context.organization_id, statement).all())


def _project_exists(session: Session, context: TenantContext, project_id: uuid.UUID) -> bool:
    statement = select(Project.id).where(
        Project.organization_id == context.organization_id, Project.id == project_id
    )
    return bool(_rows(session, context, statement))


def _points(
    session: Session, context: TenantContext, scope: _Scope, generation: int | None
) -> list[rm.StoredMetric]:
    row = rm.RunMetricsRow
    conditions = [
        row.organization_id == scope.organization_id,
        row.project_id == scope.project_id,
        row.job_id == scope.job_id,
    ]
    if generation is not None:
        conditions.append(row.publication_generation == generation)
    statement: Any = (
        select(row)
        .where(*conditions)
        .order_by(row.publication_generation, row.attempt_id, row.kind, row.step, row.device_index)
        .limit(MAX_POINTS + 1)
    )
    found = execute_tenant_scoped(session, context.organization_id, statement).scalars().all()
    if len(found) > MAX_POINTS:
        raise RunMetricsViewError("too_many_points")
    return [rm.stored(r) for r in found]


def _leases(session: Session, context: TenantContext, scope: _Scope) -> set[uuid.UUID]:
    """Every lease the job ran under: bound to (project, job) by its heartbeat, named by a
    metrics row of the job, or charged to (project, job) in the cost ledger."""
    leases: set[uuid.UUID] = set()
    beats = select(LeaseHeartbeatRow.lease_id).where(
        LeaseHeartbeatRow.organization_id == scope.organization_id,
        LeaseHeartbeatRow.project_id == scope.project_id,
        LeaseHeartbeatRow.job_id == scope.job_id,
    )
    metrics = (
        select(rm.RunMetricsRow.lease_id)
        .where(
            rm.RunMetricsRow.organization_id == scope.organization_id,
            rm.RunMetricsRow.project_id == scope.project_id,
            rm.RunMetricsRow.job_id == scope.job_id,
        )
        .distinct()
    )
    ledger = (
        select(ComputeCostLedgerEntry.lease_id)
        .where(
            ComputeCostLedgerEntry.organization_id == scope.organization_id,
            ComputeCostLedgerEntry.project_id == scope.project_id,
            ComputeCostLedgerEntry.job_id == str(scope.job_id),
        )
        .distinct()
    )
    for statement in (beats, metrics, ledger):
        leases.update(r[0] for r in _rows(session, context, statement.limit(MAX_LEASES + 1)))
        if len(leases) > MAX_LEASES:
            raise RunMetricsViewError("too_many_leases")
    return leases


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _cost(
    session: Session, context: TenantContext, scope: _Scope, leases: set[uuid.UUID]
) -> dict[str, Any]:
    """Each lease's LATEST ledger row charged to THIS run (organization, project, job): a row the
    lease carries for another job or project is never this run's cost (FTF-0711-P3 advisory A2),
    so a lease with no row of its own here is unreconciled. No lease at all is never settled."""
    entries: list[dict[str, Any]] = []
    unreconciled: list[str] = []
    totals: dict[str, dict[str, Decimal]] = {}
    for lease in sorted(leases, key=str):
        statement = (
            select(ComputeCostLedgerEntry)
            .where(
                ComputeCostLedgerEntry.organization_id == context.organization_id,
                ComputeCostLedgerEntry.project_id == scope.project_id,
                ComputeCostLedgerEntry.job_id == str(scope.job_id),
                ComputeCostLedgerEntry.lease_id == lease,
            )
            .order_by(ComputeCostLedgerEntry.seq.desc())
            .limit(1)
        )
        latest = (
            execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
        )
        if latest is None:
            unreconciled.append(str(lease))
            continue
        entries.append(
            {
                "lease_id": str(lease),
                "status": latest.status,
                "currency": latest.currency,
                "accrued_cost": _money(latest.accrued_cost),
                "settled_cost": _money(latest.settled_cost),
                "outstanding": _money(latest.outstanding),
                "pending_reasons": list(latest.pending_reasons),
                "recorded_at": latest.recorded_at.isoformat(),
            }
        )
        if latest.currency is not None:
            total = totals.setdefault(
                latest.currency, {"accrued_cost": Decimal(0), "outstanding": Decimal(0)}
            )
            total["accrued_cost"] += latest.accrued_cost
            total["outstanding"] += latest.outstanding
    return {
        "source": "compute_cost_ledger",
        "leases": entries,
        "unreconciled_leases": unreconciled,
        "settled": bool(entries)
        and not unreconciled
        and all(e["status"] == "SETTLED" for e in entries),
        "totals": [
            {
                "currency": currency,
                "accrued_cost": _money(amounts["accrued_cost"]),
                "outstanding": _money(amounts["outstanding"]),
            }
            for currency, amounts in sorted(totals.items())
        ],
    }


def _generation_body(view: rm.GenerationView) -> dict[str, Any]:
    train, evals, memory = [], [], []
    for p in view.points:
        if p.kind == rm.KIND_TRAIN:
            train.append(
                {
                    "step": p.step,
                    "epoch": p.epoch,
                    "loss": p.loss,
                    "learning_rate": p.learning_rate,
                    "grad_norm": p.grad_norm,
                    "trainable_tokens": p.trainable_tokens,
                }
            )
        elif p.kind == rm.KIND_EVAL:
            evals.append({"step": p.step, "eval_loss": p.eval_loss})
        elif p.kind == rm.KIND_PREFLIGHT_MEMORY:
            memory.append(
                {"device_index": p.device_index, "peak_memory_bytes": p.peak_memory_bytes}
            )
    return {
        "publication_generation": view.publication_generation,
        "attempt_id": str(view.attempt_id),
        "completed": view.completed,
        "end_step": view.end_step,
        "train": train,
        "eval": evals,
        "preflight_memory": memory,
        "other_attempts": [str(a) for a in view.other_attempts],
    }


def read_run_metrics(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    generation: int | None = None,
) -> dict[str, Any]:
    """The run's metrics and cost (see the module). Raises `RunMetricsViewError`."""
    if not isinstance(project_id, uuid.UUID) or not isinstance(job_id, uuid.UUID):
        raise RunMetricsViewError("invalid_request")
    if generation is not None and (
        type(generation) is not int or not 1 <= generation <= rm.MAX_GENERATION
    ):
        raise RunMetricsViewError("invalid_request")
    if not _project_exists(session, context, project_id):
        raise RunMetricsViewError("not_found")
    scope = _Scope(context.organization_id, project_id, job_id)
    points = _points(session, context, scope, generation)
    leases = _leases(session, context, scope)
    if not points and not leases:
        raise RunMetricsViewError("not_found")
    return {
        "job_id": str(job_id),
        "project_id": str(project_id),
        "generations": [_generation_body(v) for v in rm.generations(points)],
        "cost": _cost(session, context, scope, leases),
    }
