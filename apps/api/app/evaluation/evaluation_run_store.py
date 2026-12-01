"""Evaluation runs, their case results and the engine-evidence read view (FTF-R004-P5; Sections
6.18, 6.19, 30, 65.1, 77.6).

`record_evaluation_run` persists one normalized Inspect bridge run (FTF-R004-P3 `BridgeRunResult`
normalized by FTF-R004-P4 `normalize_bridge_run`). The caller hands over a plain
`EvaluationRunInput`; this module never imports `inspect_ai` (the API process must not load it).
Everything is re-validated here, in the caller's one transaction:

1. The actor's role (Section 45: an evaluator, a workspace admin or an organization admin runs
   an evaluation).
2. Shape: a known purpose; exactly one target; hex digests; a printable bridge run id; a
   non-empty compatibility tuple; every case once, with a category of the closed P4 set; the
   blocking codes are exactly the ones the categories imply (`incomplete_run` when any case is
   `cancelled` or `not_run`).
3. A `final_qualification` run is refused (`final_qualification_requires_sealed_run`): the sealed
   final run is FTF-H020's, after the candidate freeze, and does not exist yet.
4. The project is the caller's own; the suite is in it, `locked` with a recorded suite hash, and
   of `development` purpose (a development or runtime-probe run never reads a final suite); the
   target model version is the project's own, or the baseline catalog entry is the
   organization's own.
5. Complete accounting: the case ids are exactly the suite's cases.
6. Counts, the critical-failure count and the independent-group count are derived here from the
   stored cases (`critical`, `group_key`), never taken from the caller.
7. Idempotency on (project, bridge run id): the same log and the same result (which includes the
   recording actor) replay the stored row; anything else under the same bridge run id is
   `evaluation_run_conflict`.

Per case: `score` is 1 for `pass`, 0 for a scored failure (`model_fail`, `tool_fail`,
`infra_error`, `timeout`) and NULL for `cancelled` / `not_run` (nothing was scored);
`failure_reason` is the category code for every non-pass case and NULL for `pass` (content-free).
Cost, latency, token counts, the uncertainty method and the candidate freeze are not carried by a
P4 run and stay NULL: nothing is invented.

`result_sha256` is the sha256 of the canonical JSON (sorted keys, compact separators, ASCII) of
`result_document(run, cases)`. It is not a signature (no key): every read recomputes it from the
stored columns and case rows and refuses `evaluation_run_integrity_failed` instead of serving a
row that no longer matches it.

`get_evaluation_engine_evidence` is the restricted engine-evidence view (Section 77.6). For a
`final_qualification` row it returns identity, status and digests only -- never counts, the
compatibility tuple or a case row -- whatever the caller's role (Section 30 final-test
protection, enforced independently of vendor access).

Every refusal is an `EvaluationRunError` whose text is its stable code only. A database error that
is not the idempotency race propagates as itself (Law 17).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import DateTime, Integer, Numeric, String, select
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.evaluation.evaluation_case_store import EvaluationCaseRecord
from app.evaluation.evaluation_suite_sample_plan_schema import EvaluationSuiteSamplePlan
from app.evaluation.evaluation_suite_schema import EvaluationSuite
from app.litellm.model_catalog_mapping_store import ModelCatalogEntryRecord
from app.model_versions.model_version_schema import ModelVersion
from app.projects.project_schema import Project

__all__ = [
    "CATEGORIES",
    "PURPOSES",
    "RESULT_SCHEMA",
    "STORE_ERROR_CODES",
    "WRITER_ROLES",
    "CaseResultInput",
    "EvaluationCaseResult",
    "EvaluationRun",
    "EvaluationRunActor",
    "EvaluationRunError",
    "EvaluationRunInput",
    "RecordedRun",
    "canonical_sha256",
    "get_evaluation_engine_evidence",
    "record_evaluation_run",
    "result_document",
]

CATEGORIES: Final = (
    "pass",
    "model_fail",
    "tool_fail",
    "infra_error",
    "timeout",
    "cancelled",
    "not_run",
)
# category -> score (None: nothing was scored)
_SCORE: Final[Mapping[str, int | None]] = {
    "pass": 1,
    "model_fail": 0,
    "tool_fail": 0,
    "infra_error": 0,
    "timeout": 0,
    "cancelled": None,
    "not_run": None,
}
_INCOMPLETE: Final = frozenset({"cancelled", "not_run"})
_INCOMPLETE_RUN: Final = "incomplete_run"
PURPOSES: Final = ("development", "final_qualification", "runtime_probe")
# purposes whose run is sealed: refused on write in P5, redacted on read
_SEALED: Final[Mapping[str, bool]] = {"final_qualification": True}
# run purpose -> the only suite purpose it may run (final content is sealed behind FTF-H020)
_SUITE_PURPOSE: Final[Mapping[str, str]] = {
    "development": "development",
    "runtime_probe": "development",
}
WRITER_ROLES: Final = frozenset({"evaluator", "workspace_admin", "organization_admin"})
RESULT_SCHEMA: Final = "sovra.evaluation_run.result.v1"
_HEX64: Final = re.compile(r"[0-9a-f]{64}")
_BRIDGE_RUN_ID: Final = re.compile(r"[\x21-\x7e]{1,128}")
_COMPAT_KEY: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_COMPAT_ENTRIES: Final = 32
_MAX_COMPAT_VALUE: Final = 512
_RESOURCE: Final = "evaluation_run"
_AUDIT_ACTION: Final = "evaluation_run.record"

STORE_ERROR_CODES: Final[Mapping[str, int]] = {
    "not_found": 404,
    "actor_not_permitted": 403,
    "invalid_evaluation_run": 400,
    "final_qualification_requires_sealed_run": 409,
    "suite_not_in_project": 409,
    "suite_not_locked": 409,
    "suite_purpose_mismatch": 409,
    "target_not_in_project": 409,
    "incomplete_case_accounting": 409,
    "evaluation_run_conflict": 409,
    "evaluation_run_integrity_failed": 500,
}

_JSON = JSONB().with_variant(JSON(), "sqlite")


class EvaluationRunError(Exception):
    """A refusal with a stable `code` and HTTP `status`; the text is the code and nothing else."""

    def __init__(self, code: str) -> None:
        if code not in STORE_ERROR_CODES:
            raise ValueError("unknown evaluation run error code")
        super().__init__(code)
        self.code = code
        self.status = STORE_ERROR_CODES[code]


@dataclass(frozen=True)
class EvaluationRunActor:
    """`actor_id` and `role` come from the authenticated principal or the worker's own identity,
    never from a request body."""

    actor_type: str
    actor_id: str
    role: str
    request_id: str


@dataclass(frozen=True)
class CaseResultInput:
    case_id: uuid.UUID
    category: str


@dataclass(frozen=True)
class EvaluationRunInput:
    """One normalized bridge run, as plain values (no Inspect type)."""

    project_id: uuid.UUID
    suite_id: uuid.UUID
    purpose: str
    model_version_id: uuid.UUID | None
    baseline_catalog_entry_id: uuid.UUID | None
    bridge_run_id: str
    log_sha256: str
    blocking_codes: tuple[str, ...]
    compatibility_tuple: tuple[tuple[str, str | None], ...]
    cases: tuple[CaseResultInput, ...]


class EvaluationRun(Base):
    """One recorded evaluation run (`0041_evaluation_runs.py`)."""

    __tablename__ = "evaluation_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    suite_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    baseline_catalog_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    log_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    suite_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    bridge_run_id: Mapped[str] = mapped_column(String(128), nullable=False)
    total_cases: Mapped[int] = mapped_column(Integer, nullable=False)
    passed_cases: Mapped[int] = mapped_column(Integer, nullable=False)
    failed_cases: Mapped[int] = mapped_column(Integer, nullable=False)
    critical_failures: Mapped[int] = mapped_column(Integer, nullable=False)
    task_denominator: Mapped[int] = mapped_column(Integer, nullable=False)
    independent_group_count: Mapped[int] = mapped_column(Integer, nullable=False)
    uncertainty_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_freeze_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    latency_p50_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_p95_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_p99_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    compatibility_tuple: Mapped[dict[str, Any]] = mapped_column(_JSON, nullable=False)
    blocking_codes: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EvaluationCaseResult(Base):
    """One case of a recorded run (`0041_evaluation_runs.py`)."""

    __tablename__ = "evaluation_case_results"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    evaluation_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    case_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inference_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class RecordedRun:
    run: EvaluationRun
    replayed: bool


def _fail(code: str) -> EvaluationRunError:
    return EvaluationRunError(code)


# ------------------------------------------------------------------ the result digest


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def result_document(run: EvaluationRun, cases: Sequence[EvaluationCaseResult]) -> dict[str, Any]:
    """Everything a run serves, as canonical values. `id` and `created_at` are the database's and
    are not part of it; every other column of the run and of each case row is."""
    return {
        "schema": RESULT_SCHEMA,
        "organization_id": str(run.organization_id),
        "project_id": str(run.project_id),
        "suite_id": str(run.suite_id),
        "suite_sha256": run.suite_sha256,
        "purpose": run.purpose,
        "status": run.status,
        "model_version_id": _text(run.model_version_id),
        "baseline_catalog_entry_id": _text(run.baseline_catalog_entry_id),
        "bridge_run_id": run.bridge_run_id,
        "log_sha256": run.log_sha256,
        "total_cases": run.total_cases,
        "passed_cases": run.passed_cases,
        "failed_cases": run.failed_cases,
        "critical_failures": run.critical_failures,
        "task_denominator": run.task_denominator,
        "independent_group_count": run.independent_group_count,
        "blocking_codes": run.blocking_codes,
        "compatibility_tuple": run.compatibility_tuple,
        "started_at": _text(run.started_at),
        "finished_at": _text(run.finished_at),
        "uncertainty_method": run.uncertainty_method,
        "candidate_freeze_id": _text(run.candidate_freeze_id),
        "cost": _text(run.cost),
        "latency_p50_ms": run.latency_p50_ms,
        "latency_p95_ms": run.latency_p95_ms,
        "latency_p99_ms": run.latency_p99_ms,
        "created_by": run.created_by,
        "cases": sorted((_case_document(case) for case in cases), key=_by_case_id),
    }


def _case_document(case: EvaluationCaseResult) -> dict[str, Any]:
    return {
        "case_id": str(case.case_id),
        "status": case.status,
        "score": case.score,
        "failure_reason": case.failure_reason,
        "latency_ms": case.latency_ms,
        "input_tokens": case.input_tokens,
        "output_tokens": case.output_tokens,
        "inference_cost": _text(case.inference_cost),
    }


def _by_case_id(document: Mapping[str, Any]) -> str:
    return str(document["case_id"])


def canonical_sha256(document: Mapping[str, Any]) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _verified(run: EvaluationRun, cases: Sequence[EvaluationCaseResult]) -> EvaluationRun:
    """The row, only if its stored columns and case rows still hash to its `result_sha256`."""
    recomputed = canonical_sha256(result_document(run, cases))
    stored = run.result_sha256
    if type(stored) is not str or not hmac.compare_digest(recomputed.encode(), stored.encode()):
        raise _fail("evaluation_run_integrity_failed")
    return run


# ------------------------------------------------------------------ input shape


def _is_hex64(value: object) -> bool:
    return type(value) is str and _HEX64.fullmatch(value) is not None


def _compatibility(pairs: object) -> dict[str, str | None]:
    if type(pairs) is not tuple or not 1 <= len(pairs) <= _MAX_COMPAT_ENTRIES:
        raise _fail("invalid_evaluation_run")
    out: dict[str, str | None] = {}
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise _fail("invalid_evaluation_run")
        key, value = pair
        if type(key) is not str or _COMPAT_KEY.fullmatch(key) is None:
            raise _fail("invalid_evaluation_run")
        if value is not None and (
            type(value) is not str or not 1 <= len(value) <= _MAX_COMPAT_VALUE
        ):
            raise _fail("invalid_evaluation_run")
        out[key] = value
    if len(out) != len(pairs):  # a repeated key
        raise _fail("invalid_evaluation_run")
    return out


def _case_categories(cases: object) -> dict[uuid.UUID, str]:
    if type(cases) is not tuple or not cases:
        raise _fail("invalid_evaluation_run")
    out: dict[uuid.UUID, str] = {}
    for case in cases:
        if type(case) is not CaseResultInput or type(case.case_id) is not uuid.UUID:
            raise _fail("invalid_evaluation_run")
        if case.category not in _SCORE or case.case_id in out:
            raise _fail("invalid_evaluation_run")
        out[case.case_id] = case.category
    return out


@dataclass(frozen=True)
class _Checked:
    purpose: str
    compatibility: dict[str, str | None]
    categories: dict[uuid.UUID, str]
    blocking_codes: list[str]


def _checked(record: object) -> tuple[EvaluationRunInput, _Checked]:
    if type(record) is not EvaluationRunInput:
        raise _fail("invalid_evaluation_run")
    if _SEALED.get(record.purpose, False):
        raise _fail("final_qualification_requires_sealed_run")
    if record.purpose not in PURPOSES:
        raise _fail("invalid_evaluation_run")
    for value in (record.project_id, record.suite_id):
        if type(value) is not uuid.UUID:
            raise _fail("invalid_evaluation_run")
    targets = [
        t for t in (record.model_version_id, record.baseline_catalog_entry_id) if t is not None
    ]
    if len(targets) != 1 or type(targets[0]) is not uuid.UUID:
        raise _fail("invalid_evaluation_run")
    bridge_run_id = record.bridge_run_id
    if type(bridge_run_id) is not str or _BRIDGE_RUN_ID.fullmatch(bridge_run_id) is None:
        raise _fail("invalid_evaluation_run")
    if not _is_hex64(record.log_sha256):
        raise _fail("invalid_evaluation_run")
    compatibility = _compatibility(record.compatibility_tuple)
    categories = _case_categories(record.cases)
    incomplete = any(category in _INCOMPLETE for category in categories.values())
    blocking = [_INCOMPLETE_RUN] if incomplete else []
    if type(record.blocking_codes) is not tuple or list(record.blocking_codes) != blocking:
        raise _fail("invalid_evaluation_run")
    return record, _Checked(record.purpose, compatibility, categories, blocking)


# ------------------------------------------------------------------ server-side facts


def _scalar(session: Session, context: TenantContext, statement: Any) -> Any:
    return execute_tenant_scoped(session, context.organization_id, statement).first()


def _require_project(session: Session, context: TenantContext, project_id: uuid.UUID) -> None:
    statement = select(Project.id).where(
        Project.organization_id == context.organization_id, Project.id == project_id
    )
    if _scalar(session, context, statement) is None:
        raise _fail("not_found")


def _locked_suite_sha256(
    session: Session, context: TenantContext, record: EvaluationRunInput, purpose: str
) -> str:
    """The hash the suite was locked at. The suite must be in the project, locked, and of the
    purpose the run may read."""
    suite = _scalar(
        session,
        context,
        select(EvaluationSuite.status, EvaluationSuite.purpose).where(
            EvaluationSuite.organization_id == context.organization_id,
            EvaluationSuite.project_id == record.project_id,
            EvaluationSuite.id == record.suite_id,
        ),
    )
    if suite is None:
        raise _fail("suite_not_in_project")
    plan = _scalar(
        session,
        context,
        select(EvaluationSuiteSamplePlan.suite_sha256).where(
            EvaluationSuiteSamplePlan.organization_id == context.organization_id,
            EvaluationSuiteSamplePlan.suite_id == record.suite_id,
        ),
    )
    if suite[0] != "locked" or plan is None or not _is_hex64(plan[0]):
        raise _fail("suite_not_locked")
    if suite[1] != _SUITE_PURPOSE[purpose]:
        raise _fail("suite_purpose_mismatch")
    return str(plan[0])


def _require_target(session: Session, context: TenantContext, record: EvaluationRunInput) -> None:
    if record.model_version_id is not None:
        statement = select(ModelVersion.id).where(
            ModelVersion.organization_id == context.organization_id,
            ModelVersion.project_id == record.project_id,
            ModelVersion.id == record.model_version_id,
        )
    else:
        statement = select(ModelCatalogEntryRecord.id).where(
            ModelCatalogEntryRecord.organization_id == context.organization_id,
            ModelCatalogEntryRecord.id == record.baseline_catalog_entry_id,
        )
    if _scalar(session, context, statement) is None:
        raise _fail("target_not_in_project")


def _suite_cases(
    session: Session, context: TenantContext, record: EvaluationRunInput
) -> dict[uuid.UUID, tuple[bool, str]]:
    statement = select(
        EvaluationCaseRecord.id, EvaluationCaseRecord.critical, EvaluationCaseRecord.group_key
    ).where(
        EvaluationCaseRecord.organization_id == context.organization_id,
        EvaluationCaseRecord.project_id == record.project_id,
        EvaluationCaseRecord.suite_id == record.suite_id,
    )
    rows = execute_tenant_scoped(session, context.organization_id, statement).all()
    return {row[0]: (bool(row[1]), str(row[2])) for row in rows}


def _find_by_bridge_run(
    session: Session, context: TenantContext, project_id: uuid.UUID, bridge_run_id: str
) -> EvaluationRun | None:
    statement = select(EvaluationRun).where(
        EvaluationRun.organization_id == context.organization_id,
        EvaluationRun.project_id == project_id,
        EvaluationRun.bridge_run_id == bridge_run_id,
    )
    found: EvaluationRun | None = (
        execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    )
    return found


def _case_rows(
    session: Session, context: TenantContext, run: EvaluationRun
) -> list[EvaluationCaseResult]:
    statement = select(EvaluationCaseResult).where(
        EvaluationCaseResult.organization_id == context.organization_id,
        EvaluationCaseResult.project_id == run.project_id,
        EvaluationCaseResult.evaluation_run_id == run.id,
    )
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars())


def _replay_or_conflict(
    session: Session, context: TenantContext, existing: EvaluationRun, candidate: EvaluationRun
) -> RecordedRun:
    same = hmac.compare_digest(
        existing.log_sha256.encode(), candidate.log_sha256.encode()
    ) and hmac.compare_digest(existing.result_sha256.encode(), candidate.result_sha256.encode())
    if not same:
        raise _fail("evaluation_run_conflict")
    return RecordedRun(
        run=_verified(existing, _case_rows(session, context, existing)), replayed=True
    )


# ------------------------------------------------------------------ record


def record_evaluation_run(
    session: Session,
    context: TenantContext,
    record: EvaluationRunInput,
    *,
    actor: EvaluationRunActor,
) -> RecordedRun:
    """Persists one normalized run, or replays it, or refuses. See the module docstring."""
    if actor.role not in WRITER_ROLES:
        raise _fail("actor_not_permitted")
    record, checked = _checked(record)
    _require_project(session, context, record.project_id)
    suite_sha256 = _locked_suite_sha256(session, context, record, checked.purpose)
    _require_target(session, context, record)
    suite_cases = _suite_cases(session, context, record)
    if set(suite_cases) != set(checked.categories):
        raise _fail("incomplete_case_accounting")

    now = datetime.now(UTC)
    passed = sum(1 for category in checked.categories.values() if _SCORE[category] == 1)
    total = len(checked.categories)
    run = EvaluationRun(
        id=uuid.uuid4(),
        organization_id=context.organization_id,
        project_id=record.project_id,
        suite_id=record.suite_id,
        model_version_id=record.model_version_id,
        baseline_catalog_entry_id=record.baseline_catalog_entry_id,
        purpose=checked.purpose,
        status="blocked" if checked.blocking_codes else "completed",
        started_at=None,
        finished_at=None,
        log_sha256=record.log_sha256,
        suite_sha256=suite_sha256,
        bridge_run_id=record.bridge_run_id,
        total_cases=total,
        passed_cases=passed,
        failed_cases=total - passed,
        critical_failures=sum(
            1
            for case_id, category in checked.categories.items()
            if _SCORE[category] != 1 and suite_cases[case_id][0]
        ),
        task_denominator=total,
        independent_group_count=len({group for _, group in suite_cases.values()}),
        uncertainty_method=None,
        candidate_freeze_id=None,
        cost=None,
        latency_p50_ms=None,
        latency_p95_ms=None,
        latency_p99_ms=None,
        compatibility_tuple=checked.compatibility,
        blocking_codes=checked.blocking_codes,
        created_by=actor.actor_id,
        created_at=now,
    )
    cases = [
        EvaluationCaseResult(
            id=uuid.uuid4(),
            organization_id=context.organization_id,
            project_id=record.project_id,
            evaluation_run_id=run.id,
            case_id=case_id,
            status=category,
            score=_SCORE[category],
            failure_reason=None if _SCORE[category] == 1 else category,
            latency_ms=None,
            input_tokens=None,
            output_tokens=None,
            inference_cost=None,
            created_at=now,
        )
        for case_id, category in sorted(checked.categories.items(), key=lambda item: str(item[0]))
    ]
    run.result_sha256 = canonical_sha256(result_document(run, cases))

    existing = _find_by_bridge_run(session, context, record.project_id, record.bridge_run_id)
    if existing is not None:
        return _replay_or_conflict(session, context, existing, run)
    try:
        with session.begin_nested():
            session.add(run)
            session.flush()
            session.add_all(cases)
            session.flush()
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if getattr(diag, "constraint_name", None) != "uq_evaluation_runs_bridge_run":
            raise
        raced = _find_by_bridge_run(session, context, record.project_id, record.bridge_run_id)
        if raced is None:
            raise
        return _replay_or_conflict(session, context, raced, run)
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        action=_AUDIT_ACTION,
        resource_type=_RESOURCE,
        resource_id=str(run.id),
        request_id=actor.request_id,
        # Content-free: ids, status, counts and digests only.
        details={
            "project_id": str(run.project_id),
            "suite_id": str(run.suite_id),
            "purpose": run.purpose,
            "status": run.status,
            "total_cases": run.total_cases,
            "result_sha256": run.result_sha256,
            "log_sha256": run.log_sha256,
        },
    )
    return RecordedRun(run=run, replayed=False)


# ------------------------------------------------------------------ the engine-evidence view


def _identity(run: EvaluationRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "organization_id": str(run.organization_id),
        "project_id": str(run.project_id),
        "suite_id": str(run.suite_id),
        "purpose": run.purpose,
        "status": run.status,
        "result_sha256": run.result_sha256,
        "log_sha256": run.log_sha256,
        "suite_sha256": run.suite_sha256,
    }


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _case_view(case: EvaluationCaseResult) -> dict[str, Any]:
    return {
        "case_id": str(case.case_id),
        "status": case.status,
        "score": case.score,
        "failure_reason": case.failure_reason,
        "latency_ms": case.latency_ms,
        "input_tokens": case.input_tokens,
        "output_tokens": case.output_tokens,
        "inference_cost": _text(case.inference_cost),
    }


def _full_view(run: EvaluationRun, cases: Sequence[EvaluationCaseResult]) -> dict[str, Any]:
    return {
        **_identity(run),
        "final_test_restricted": False,
        "model_version_id": _text(run.model_version_id),
        "baseline_catalog_entry_id": _text(run.baseline_catalog_entry_id),
        "bridge_run_id": run.bridge_run_id,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "total_cases": run.total_cases,
        "passed_cases": run.passed_cases,
        "failed_cases": run.failed_cases,
        "critical_failures": run.critical_failures,
        "task_denominator": run.task_denominator,
        "independent_group_count": run.independent_group_count,
        "blocking_codes": list(run.blocking_codes),
        "compatibility_tuple": dict(run.compatibility_tuple),
        "uncertainty_method": run.uncertainty_method,
        "candidate_freeze_id": _text(run.candidate_freeze_id),
        "cost": _text(run.cost),
        "latency_p50_ms": run.latency_p50_ms,
        "latency_p95_ms": run.latency_p95_ms,
        "latency_p99_ms": run.latency_p99_ms,
        "created_by": run.created_by,
        "created_at": _iso(run.created_at),
        "cases": sorted((_case_view(case) for case in cases), key=_by_case_id),
    }


def get_evaluation_engine_evidence(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
) -> dict[str, Any]:
    """The verified engine-evidence view of one run of the caller's own organization and project.
    A missing id, an id of another project and an id of another organization are the same
    `not_found`. A final-qualification run shows identity, status and digests only."""
    statement = select(EvaluationRun).where(
        EvaluationRun.organization_id == context.organization_id,
        EvaluationRun.project_id == project_id,
        EvaluationRun.id == run_id,
    )
    run = execute_tenant_scoped(session, context.organization_id, statement).scalars().first()
    if run is None:
        raise _fail("not_found")
    cases = _case_rows(session, context, run)
    _verified(run, cases)
    if _SEALED.get(run.purpose, False):
        return {**_identity(run), "final_test_restricted": True}
    return _full_view(run, cases)
