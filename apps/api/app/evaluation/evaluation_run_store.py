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

Case termination (FTF-0615 S3, `0060_case_termination`): a case may carry a `CaseTermination` --
why it ended (`termination_reason`, the runner's closed outcome set), what the runner could see of
the run's tool backend (`tool_loop_detection`: `active`, `state_unobservable` -- calls seen, no
state -- or `calls_unobserved` -- no call seen at all), the steps it used
(`steps_used`, in `step_unit`: `model_turn` for a model-driven case, `tool_dispatch` -- one real
tool call -- for a model-less one; Section 25's step is one iteration of the runtime loop) and
how many real tool calls retried a call that had raised (`retries`; NULL, never a fabricated 0,
when no call is seen). `steps_used` is never aggregated or compared across `step_unit` values, and
a `reported_tool_call` count is the adapter's own unverified claim. `steps_used` is NULL where no
count exists -- a `calls_unobserved` case that was invoked and returned no result
(`adapter_exception`, `case_deadline_exceeded`, `adapter_contract_violation`, or an assistant
loop that raised): it reported nothing, and 0 would be invented. A NULL `steps_used` is excluded
from steps per task, with the denominator stated (FTF-0618). It is the queryable source
of truth for why a case ended (loop rate, retry rate, steps per task, FTF-0618):
a loop, a step-limit end, a policy refusal and the model's own refusal all classify REFUSAL and
all score `model_fail`, so no rate of "model refusals" may be computed from the category or the
classification alone. Each status admits a closed set of reasons (FTF-0615 S4): `pass` only
`completed`, and a loop or a step-limit end is only ever a `model_fail` (Section 69.2: a
runaway is a failed outcome, never cancelled or an infrastructure error). The reason, detection
and unit are set together or not at all, and steps with them except where no count exists; a run
recorded before the migration has none, and its result document (and `result_sha256`) is
unchanged.

Case artifacts (FTF-0614-P1, Section 6.19 `raw_output_uri encrypted` / `tool_trace_uri`): a case
may carry an `ArtifactReference` for its raw model output and for its tool trace -- the `s3://`
reference and the sha256 of an object the evaluation worker already wrote (encrypted) under the
organization's FTF-H003 key prefix, never the content. The store refuses (`invalid_evaluation_run`)
a reference that is not exactly `s3://<bucket>/organizations/<this organization>/
evaluation-case-artifacts/<this case>/<file>`, a digest that is not hex sha256, and any reference
on a `not_run` case, and (FTF-0614-P2) a reference outside the configured `artifact_bucket`
the caller passes; the case-artifact migration enforces the rest in the database. A reference
is part of the case's `result_document` entry only when present, so runs recorded before that
migration keep their `result_sha256`.

`result_sha256` is the sha256 of the canonical JSON (sorted keys, compact separators, ASCII) of
`result_document(run, cases)`. It is not a signature (no key): every read recomputes it from the
stored columns and case rows and refuses `evaluation_run_integrity_failed` instead of serving a
row that no longer matches it.

`get_evaluation_engine_evidence` is the restricted engine-evidence view (Section 77.6). For a
`final_qualification` row it returns identity, status and digests only -- never counts, the
compatibility tuple, a case row or a case artifact reference -- whatever the caller's role
(Section 30 final-test protection, enforced independently of vendor access). Case artifact
references (raw output, tool trace) are served only to `ARTIFACT_READ_ROLES` (the roles that run
evaluations or build the model: evaluator, ml_engineer, workspace_admin, organization_admin);
for an approver or a viewer, or when no role is given, the case rows carry no reference and the
view says `case_artifacts_restricted: true`.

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

from packages.storage.tenant_policy import validate_object_key_belongs_to_tenant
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
    "ARTIFACT_KINDS",
    "CaseTermination",
    "TERMINATION_COLUMNS",
    "TERMINATION_REASONS",
    "TOOL_LOOP_DETECTION",
    "STEP_UNITS",
    "ARTIFACT_READ_ROLES",
    "ARTIFACT_RESOURCE_TYPE",
    "ARTIFACT_URI_PATTERN",
    "CATEGORIES",
    "PURPOSES",
    "RESULT_SCHEMA",
    "STORE_ERROR_CODES",
    "WRITER_ROLES",
    "ArtifactReference",
    "CaseResultInput",
    "EvaluationCaseResult",
    "EvaluationRun",
    "EvaluationRunActor",
    "EvaluationRunError",
    "EvaluationRunInput",
    "RecordedRun",
    "ReplayableRun",
    "canonical_sha256",
    "find_replayable_run",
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
# category -> whether the case ran (a case that never ran has no output or trace)
_RAN: Final[Mapping[str, bool]] = {category: category != "not_run" for category in _SCORE}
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
# roles that may see where a case's raw output and tool trace are stored (Section 45)
ARTIFACT_READ_ROLES: Final = frozenset(
    {"evaluator", "ml_engineer", "workspace_admin", "organization_admin"}
)
RESULT_SCHEMA: Final = "sovra.evaluation_run.result.v1"
_HEX64: Final = re.compile(r"[0-9a-f]{64}")
_BRIDGE_RUN_ID: Final = re.compile(r"[\x21-\x7e]{1,128}")
_COMPAT_KEY: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_COMPAT_ENTRIES: Final = 32
_MAX_COMPAT_VALUE: Final = 512
_RESOURCE: Final = "evaluation_run"
ARTIFACT_KINDS: Final = ("raw_output", "tool_trace")
# FTF-0615 S3: why a case ended -- the evaluation runner's closed outcome set (job_runner.OUTCOMES)
TERMINATION_REASONS: Final = (
    "completed",
    "error",
    "preflight_refused",
    "tool_policy_denied",
    "tool_policy_violation",
    "max_steps_exceeded",
    "unreported_tool_call",
    "reported_call_not_observed",
    "case_deadline_exceeded",
    "run_deadline_exceeded",
    "cancelled",
    "adapter_exception",
    "adapter_contract_violation",
    "halted_after_hung_case",
    "halted_after_policy_violation",
    "model_request_failed",
    "loop_detected",
)
# for the run's tool backend: calls and state seen / calls seen, state not / no call seen at all
TOOL_LOOP_DETECTION: Final = ("active", "state_unobservable", "calls_unobserved")
# what one step is (Section 25: one iteration of the runtime loop): a model turn, or, for a
# model-less case, one real tool call
STEP_UNITS: Final = ("tool_dispatch", "model_turn", "reported_tool_call")
# each validated value's role is looked up, never re-compared as a string: once a value is in its
# closed set, a case- or whitespace-tolerant comparison could not differ, so none is written
_UNOBSERVED: Final = {"active": False, "state_unobservable": False, "calls_unobserved": True}
_REPORTS: Final = {"tool_dispatch": False, "model_turn": False, "reported_tool_call": True}
_TURNS: Final = {"tool_dispatch": False, "model_turn": True, "reported_tool_call": False}
_DISPATCHES: Final = {"tool_dispatch": True, "model_turn": False, "reported_tool_call": False}
# FTF-0615 S4: the reasons each status admits (one mapping; a status missing here admits none).
# - `pass` only `completed`: a case the runner ended for any other reason never passed;
# - `model_fail` the scored failures of the agent itself: its own error result, a call outside
#   the tool policy, and the two runaways (Section 69.2: a loop or a step-limit end is a failed
#   outcome, never cancelled or an infrastructure error -- so no other status admits them);
# - every other status any reason but a runaway: the bridge can end a case as a timeout, a
#   cancellation or an infrastructure error whatever the runner made of it.
_RUNAWAYS: Final = frozenset({"loop_detected", "max_steps_exceeded"})
_NOT_A_RUNAWAY: Final = frozenset(TERMINATION_REASONS) - _RUNAWAYS
_REASONS_BY_STATUS: Final[Mapping[str, frozenset[str]]] = {
    "pass": frozenset({"completed"}),
    "model_fail": frozenset({"error", "tool_policy_violation"}) | _RUNAWAYS,
    "tool_fail": _NOT_A_RUNAWAY,
    "infra_error": _NOT_A_RUNAWAY,
    "timeout": _NOT_A_RUNAWAY,
    "cancelled": _NOT_A_RUNAWAY,
    "not_run": _NOT_A_RUNAWAY,
}
_MAX_STEPS_STORED: Final = 1_000_000
# the reasons of a case that was invoked and returned no AdapterInvokeResult
_NO_RESULT: Final = {
    "adapter_exception": True,
    "case_deadline_exceeded": True,
    "adapter_contract_violation": True,
}
# an assistant loop that raised was invoked with no result too (the runner knows which)
_MAY_LACK_RESULT: Final = {**_NO_RESULT, "loop_detected": True}
TERMINATION_COLUMNS: Final = (
    "termination_reason",
    "tool_loop_detection",
    "steps_used",
    "step_unit",
    "retries",
)
# the FTF-H003 `resource_type` segment of every case-artifact key (the migration checks it too)
ARTIFACT_RESOURCE_TYPE: Final = "evaluation-case-artifacts"
_UUID_TEXT: Final = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ARTIFACT_URI_PATTERN: Final = re.compile(
    r"s3://(?P<bucket>[a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/"
    rf"(?P<key>organizations/(?P<organization>{_UUID_TEXT})/{ARTIFACT_RESOURCE_TYPE}/"
    rf"(?P<case>{_UUID_TEXT})/[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}})"
)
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
class ArtifactReference:
    """Where one encrypted case artifact was written, and the sha256 of its plaintext."""

    uri: str
    sha256: str


@dataclass(frozen=True)
class CaseTermination:
    """Why a case ended, and how (FTF-0615 S3; see the module docstring)."""

    reason: str
    tool_loop_detection: str
    steps_used: int | None  # None: no count exists (see the module docstring)
    step_unit: str
    retries: int | None  # None exactly when calls are unobserved (unknown, never a fabricated 0)


@dataclass(frozen=True)
class CaseResultInput:
    case_id: uuid.UUID
    category: str
    raw_output: ArtifactReference | None = None
    tool_trace: ArtifactReference | None = None
    termination: CaseTermination | None = None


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
    raw_output_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_output_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tool_trace_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    tool_trace_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    termination_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tool_loop_detection: Mapped[str | None] = mapped_column(String(24), nullable=True)
    steps_used: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    retries: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class RecordedRun:
    run: EvaluationRun
    replayed: bool


@dataclass(frozen=True)
class ReplayableRun:
    """FTF-0615 F2-C: a recorded run a retry under the same bridge run id may report instead of
    running again, with its case rows (both verified against `result_sha256`)."""

    run: EvaluationRun
    cases: tuple[EvaluationCaseResult, ...]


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


def _artifact_columns(case: EvaluationCaseResult) -> dict[str, str | None]:
    return {
        f"{kind}_{part}": getattr(case, f"{kind}_{part}")
        for kind in ARTIFACT_KINDS
        for part in ("uri", "sha256")
    }


def _termination_columns(case: EvaluationCaseResult) -> dict[str, Any]:
    return {column: getattr(case, column) for column in TERMINATION_COLUMNS}


def _case_document(case: EvaluationCaseResult) -> dict[str, Any]:
    document = {
        "case_id": str(case.case_id),
        "status": case.status,
        "score": case.score,
        "failure_reason": case.failure_reason,
        "latency_ms": case.latency_ms,
        "input_tokens": case.input_tokens,
        "output_tokens": case.output_tokens,
        "inference_cost": _text(case.inference_cost),
    }
    # present only when set: a run recorded before the case-artifact migration keeps its
    # result_sha256, and a reference added, removed or changed later no longer matches it
    document.update({k: v for k, v in _artifact_columns(case).items() if v is not None})
    # FTF-0615 S3, the same rule: a run recorded before the termination columns keeps its hash
    document.update({k: v for k, v in _termination_columns(case).items() if v is not None})
    return document


def _by_case_id(document: Mapping[str, Any]) -> str:
    return str(document["case_id"])


def canonical_sha256(document: Mapping[str, Any]) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _verified(run: EvaluationRun, cases: Sequence[EvaluationCaseResult]) -> EvaluationRun:
    """The row, only if its stored columns and case rows still hash to its `result_sha256` and
    every case's status admits its stored termination reason (FTF-0615 F1: a self-consistent row,
    its hash rewritten with it, is still refused for a pair outside `_REASONS_BY_STATUS`)."""
    recomputed = canonical_sha256(result_document(run, cases))
    stored = run.result_sha256
    if type(stored) is not str or not hmac.compare_digest(recomputed.encode(), stored.encode()):
        raise _fail("evaluation_run_integrity_failed")
    for case in cases:
        reason = case.termination_reason
        # a run recorded before the termination columns has none; any stored reason is read
        # against its status's closed set exactly as on write (a status missing admits none)
        if reason is not None and reason not in _REASONS_BY_STATUS.get(case.status, frozenset()):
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


def _artifact(reference: object, case_id: uuid.UUID) -> tuple[str, str] | None:
    """A case artifact reference as (uri, sha256), or None. Its shape and its case segment are
    checked here; its organization segment is checked against the caller's tenant by
    `_require_artifact_tenant`."""
    if reference is None:
        return None
    if type(reference) is not ArtifactReference or not _is_hex64(reference.sha256):
        raise _fail("invalid_evaluation_run")
    uri = reference.uri
    # the pattern bounds the length (at most 311 characters, under the 512 column)
    if type(uri) is not str:
        raise _fail("invalid_evaluation_run")
    match = ARTIFACT_URI_PATTERN.fullmatch(uri)
    if match is None or match.group("case") != str(case_id):
        raise _fail("invalid_evaluation_run")
    return uri, reference.sha256


_Artifacts = dict[str, tuple[str, str] | None]


def _termination(termination: object, category: str) -> dict[str, Any]:
    """A case's termination as its five columns (all None when the run carried none)."""
    if termination is None:
        return dict.fromkeys(TERMINATION_COLUMNS)
    if type(termination) is not CaseTermination:
        raise _fail("invalid_evaluation_run")
    reason, detection = termination.reason, termination.tool_loop_detection
    steps, unit, retries = termination.steps_used, termination.step_unit, termination.retries
    # the reason is read against its status's closed set once, exactly (no trimmed or re-cased
    # form): a reason the status does not admit, or no reason at all, is refused here
    admitted = _REASONS_BY_STATUS.get(category, frozenset())
    if type(reason) is not str or reason not in admitted:
        raise _fail("invalid_evaluation_run")  # e.g. a pass that did not complete, a runaway
    if detection not in TOOL_LOOP_DETECTION:
        raise _fail("invalid_evaluation_run")
    if unit not in STEP_UNITS:
        raise _fail("invalid_evaluation_run")
    unobserved, reports = _UNOBSERVED[detection], _REPORTS[unit]
    # a reported count only where the runner sees no call; there, reported calls or (S4) turns
    if reports is not unobserved and not _TURNS[unit]:
        raise _fail("invalid_evaluation_run")
    # retries are unknown exactly when no call is seen: never a fabricated 0
    if (retries is None) is not unobserved:
        raise _fail("invalid_evaluation_run")
    no_result = _NO_RESULT.get(reason, False)
    if steps is None:
        # no count exists only where the adapter reported nothing because it was invoked and
        # returned no result: on the unobserved backend, for a reason that has no result (an
        # assistant loop that raised is one too); everywhere else the count is known
        if not reports or not _MAY_LACK_RESULT.get(reason, False):
            raise _fail("invalid_evaluation_run")
    elif type(steps) is not int or not 0 <= steps <= _MAX_STEPS_STORED:
        raise _fail("invalid_evaluation_run")
    elif reports and no_result:
        raise _fail("invalid_evaluation_run")  # an invoked case with no result reported no count
    if retries is not None and (type(retries) is not int or not 0 <= retries <= _MAX_STEPS_STORED):
        raise _fail("invalid_evaluation_run")
    if _DISPATCHES[unit] and retries is not None and steps is not None and retries > steps:
        raise _fail("invalid_evaluation_run")  # a retry is a tool dispatch
    return dict(zip(TERMINATION_COLUMNS, (reason, detection, steps, unit, retries), strict=True))


def _case_categories(
    cases: object,
) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, _Artifacts], dict[uuid.UUID, dict[str, Any]]]:
    if type(cases) is not tuple or not cases:
        raise _fail("invalid_evaluation_run")
    out: dict[uuid.UUID, str] = {}
    artifacts: dict[uuid.UUID, _Artifacts] = {}
    terminations: dict[uuid.UUID, dict[str, Any]] = {}
    for case in cases:
        if type(case) is not CaseResultInput or type(case.case_id) is not uuid.UUID:
            raise _fail("invalid_evaluation_run")
        if case.category not in _SCORE or case.case_id in out:
            raise _fail("invalid_evaluation_run")
        refs = {kind: _artifact(getattr(case, kind), case.case_id) for kind in ARTIFACT_KINDS}
        if not _RAN[case.category] and any(ref is not None for ref in refs.values()):
            raise _fail("invalid_evaluation_run")  # a case that never ran has no output
        terminations[case.case_id] = _termination(case.termination, case.category)
        out[case.case_id] = case.category
        artifacts[case.case_id] = refs
    return out, artifacts, terminations


def _require_artifact_tenant(
    context: TenantContext,
    artifacts: Mapping[uuid.UUID, _Artifacts],
    artifact_bucket: object,
) -> None:
    """Every reference is under the caller's own organization prefix (FTF-H003 key policy) in the
    configured evaluation artifact bucket (FTF-0614-P2). A reference recorded without a configured
    bucket is refused: there is no bucket it could be checked against."""
    for refs in artifacts.values():
        for ref in refs.values():
            if ref is None:
                continue
            if type(artifact_bucket) is not str or not ref[0].startswith(
                f"s3://{artifact_bucket}/"
            ):
                raise _fail("invalid_evaluation_run")
            match = ARTIFACT_URI_PATTERN.fullmatch(ref[0])
            if match is None or not validate_object_key_belongs_to_tenant(
                match.group("key"), context.organization_id
            ):
                raise _fail("invalid_evaluation_run")


@dataclass(frozen=True)
class _Checked:
    purpose: str
    compatibility: dict[str, str | None]
    categories: dict[uuid.UUID, str]
    artifacts: dict[uuid.UUID, _Artifacts]
    blocking_codes: list[str]
    terminations: dict[uuid.UUID, dict[str, Any]]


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
    categories, artifacts, terminations = _case_categories(record.cases)
    incomplete = any(_SCORE[category] is None for category in categories.values())
    blocking = [_INCOMPLETE_RUN] if incomplete else []
    if type(record.blocking_codes) is not tuple or list(record.blocking_codes) != blocking:
        raise _fail("invalid_evaluation_run")
    return record, _Checked(
        record.purpose, compatibility, categories, artifacts, blocking, terminations
    )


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
    return _locked_hash(session, context, record.project_id, record.suite_id, purpose)


def _locked_hash(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    suite_id: uuid.UUID,
    purpose: str,
) -> str:
    suite = _scalar(
        session,
        context,
        select(EvaluationSuite.status, EvaluationSuite.purpose).where(
            EvaluationSuite.organization_id == context.organization_id,
            EvaluationSuite.project_id == project_id,
            EvaluationSuite.id == suite_id,
        ),
    )
    if suite is None:
        raise _fail("suite_not_in_project")
    plan = _scalar(
        session,
        context,
        select(EvaluationSuiteSamplePlan.suite_sha256).where(
            EvaluationSuiteSamplePlan.organization_id == context.organization_id,
            EvaluationSuiteSamplePlan.suite_id == suite_id,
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


def _artifact_fields(refs: _Artifacts) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for kind in ARTIFACT_KINDS:
        ref = refs[kind]
        out[f"{kind}_uri"] = None if ref is None else ref[0]
        out[f"{kind}_sha256"] = None if ref is None else ref[1]
    return out


# FTF-0615-F2C-A: the keys a retry's identity names, each compared with the stored compatibility
# tuple (the adapter's source fingerprint, the model route and its connection, the run settings'
# digest). A retry naming any other set is a caller error; a stored run that lacks one of them is
# never the same run.
REPLAY_IDENTITY_KEYS: Final = frozenset(
    {"source_fingerprint", "model_route", "model_route_connection_id", "run_settings_sha256"}
)


def find_replayable_run(
    session: Session,
    context: TenantContext,
    *,
    actor: EvaluationRunActor,
    project_id: uuid.UUID,
    bridge_run_id: str,
    suite_id: uuid.UUID,
    purpose: str,
    model_version_id: uuid.UUID | None,
    baseline_catalog_entry_id: uuid.UUID | None,
    identity: Mapping[str, str | None],
) -> ReplayableRun | None:
    """FTF-0615 F2-C: the run already recorded under `bridge_run_id` in the caller's own
    organization and project, for a retry to report instead of running again; None when there is
    none. The caller must be one that may record a run (`actor_not_permitted` otherwise), exactly
    as on write. The row and its case rows are returned only once they verify
    (`evaluation_run_integrity_failed` otherwise). The retry must be the same run: the same suite
    at the hash it is locked at now, the same purpose, the same target, and the same value for
    every key of `identity` in the stored compatibility tuple (the adapter's source fingerprint,
    the model route and its connection, the run settings' digest); any difference, or a key the
    stored run does not hold, is `evaluation_run_conflict`. `identity` names exactly
    `REPLAY_IDENTITY_KEYS` (`invalid_evaluation_run` otherwise, before any read)."""
    if actor.role not in WRITER_ROLES:
        raise _fail("actor_not_permitted")
    if type(bridge_run_id) is not str or _BRIDGE_RUN_ID.fullmatch(bridge_run_id) is None:
        raise _fail("invalid_evaluation_run")
    if not isinstance(identity, Mapping) or set(identity) != REPLAY_IDENTITY_KEYS:
        raise _fail("invalid_evaluation_run")
    existing = _find_by_bridge_run(session, context, project_id, bridge_run_id)
    if existing is None:
        return None
    cases = _case_rows(session, context, existing)
    _verified(existing, cases)
    stored = dict(existing.compatibility_tuple or {})
    same = (
        existing.suite_id == suite_id
        and existing.purpose == purpose
        and existing.model_version_id == model_version_id
        and existing.baseline_catalog_entry_id == baseline_catalog_entry_id
        # F2C-A: every (key, value) present AND equal in the stored tuple -- a key the stored run
        # lacks never reads as a stored None
        and identity.items() <= stored.items()
        and existing.suite_sha256 == _locked_hash(session, context, project_id, suite_id, purpose)
    )
    if not same:
        raise _fail("evaluation_run_conflict")
    return ReplayableRun(run=existing, cases=tuple(cases))


def record_evaluation_run(
    session: Session,
    context: TenantContext,
    record: EvaluationRunInput,
    *,
    actor: EvaluationRunActor,
    artifact_bucket: str | None = None,
) -> RecordedRun:
    """Persists one normalized run, or replays it, or refuses. See the module docstring."""
    if actor.role not in WRITER_ROLES:
        raise _fail("actor_not_permitted")
    record, checked = _checked(record)
    _require_artifact_tenant(context, checked.artifacts, artifact_bucket)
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
            **_artifact_fields(checked.artifacts[case_id]),
            **checked.terminations[case_id],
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


def _case_view(case: EvaluationCaseResult, *, with_artifacts: bool) -> dict[str, Any]:
    view = {
        "case_id": str(case.case_id),
        "status": case.status,
        "score": case.score,
        "failure_reason": case.failure_reason,
        "latency_ms": case.latency_ms,
        "input_tokens": case.input_tokens,
        "output_tokens": case.output_tokens,
        "inference_cost": _text(case.inference_cost),
        # FTF-0615 S3: why the case ended (None for a run recorded before it was stored)
        **_termination_columns(case),
    }
    if with_artifacts:
        view.update(_artifact_columns(case))
    return view


def _full_view(
    run: EvaluationRun, cases: Sequence[EvaluationCaseResult], *, with_artifacts: bool
) -> dict[str, Any]:
    return {
        **_identity(run),
        "final_test_restricted": False,
        "case_artifacts_restricted": not with_artifacts,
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
        "cases": sorted(
            (_case_view(case, with_artifacts=with_artifacts) for case in cases), key=_by_case_id
        ),
    }


def get_evaluation_engine_evidence(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    role: str | None = None,
) -> dict[str, Any]:
    """The verified engine-evidence view of one run of the caller's own organization and project.
    A missing id, an id of another project and an id of another organization are the same
    `not_found`. A final-qualification run shows identity, status and digests only. Case artifact
    references are included only for a `role` in `ARTIFACT_READ_ROLES` (default: none)."""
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
    with_artifacts = role is not None and str(getattr(role, "value", role)) in ARTIFACT_READ_ROLES
    return _full_view(run, cases, with_artifacts=with_artifacts)
