"""FTF-R004-P5 -- record one Inspect bridge run as an EvaluationRun (Sections 6.18, 6.19, 66.5).

`record_bridge_run` composes the persistence step under the existing Inspect bridge:

    FTF-R004-P3 `BridgeRunResult`
      -> FTF-R004-P4 `normalize_bridge_run` (log hash, complete accounting, business-state
         re-check, sealed-data guard)
      -> `EvaluationRunInput` (plain values: the API process never loads `inspect_ai`)
      -> `app.evaluation.evaluation_run_store.record_evaluation_run` in the caller's tenant-scoped
         session (the store re-validates everything and derives the counts itself).

The compatibility tuple is the run's pinned `RuntimeAttestation` fingerprints (Section 66.5; the
observation time is not a fingerprint and is left out) plus the pinned Inspect version and, since
FTF-R004-P6, `inspect_ai_lock_sha256`: the sha256 of the inspect_ai ComponentVersionLock entry the
bridge verified at run start (`component_lock.lock_entry_sha256`).

The pattern -- a worker module calling a tenant-scoped `apps/api` store with the caller's
`Session` and `TenantContext` -- is the one `case_adapter.load_locked_development_suite` already
uses to read the suite and its cases.

UNWIRED: no evaluation job runner exists yet; FTF-0614 owns calling this from the evaluation job.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import fields

from sqlalchemy.orm import Session

from app.db.tenant_context import TenantContext
from app.evaluation.evaluation_run_store import (
    CaseResultInput,
    EvaluationRunActor,
    EvaluationRunInput,
    RecordedRun,
    record_evaluation_run,
)
from app.target_connectors.production_faithful_target_agent_harness_contract import (
    RuntimeAdapterProtocol,
)
from workers.evaluation.adapters.inspect_adapter.case_adapter import SuiteCaseSet
from workers.evaluation.adapters.inspect_adapter.result_reader import (
    NormalizedRun,
    normalize_bridge_run,
)
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import BridgeRunResult

__all__ = [
    "INSPECT_LOCK_KEY",
    "INSPECT_VERSION_KEY",
    "compatibility_tuple",
    "record_bridge_run",
    "run_input",
]

INSPECT_VERSION_KEY = "inspect_version"
INSPECT_LOCK_KEY = "inspect_ai_lock_sha256"
_NOT_A_FINGERPRINT = "observed_at_epoch_seconds"

Recorder = Callable[..., RecordedRun]


def compatibility_tuple(result: BridgeRunResult) -> tuple[tuple[str, str | None], ...]:
    attestation = result.pinned_attestation
    view: dict[str, str | None] = {
        f.name: getattr(attestation, f.name) for f in fields(attestation)
    }
    del view[_NOT_A_FINGERPRINT]  # the observation time is not a fingerprint
    view[INSPECT_VERSION_KEY] = result.inspect_version
    view[INSPECT_LOCK_KEY] = result.inspect_ai_lock_sha256
    return tuple(sorted(view.items()))


def run_input(
    result: BridgeRunResult,
    normalized: NormalizedRun,
    *,
    project_id: uuid.UUID,
    purpose: str,
    model_version_id: uuid.UUID | None,
    baseline_catalog_entry_id: uuid.UUID | None,
) -> EvaluationRunInput:
    return EvaluationRunInput(
        project_id=project_id,
        suite_id=uuid.UUID(normalized.suite_id),
        purpose=purpose,
        model_version_id=model_version_id,
        baseline_catalog_entry_id=baseline_catalog_entry_id,
        bridge_run_id=normalized.run_id,
        log_sha256=normalized.log_sha256,
        blocking_codes=normalized.blocking_codes,
        compatibility_tuple=compatibility_tuple(result),
        cases=tuple(
            CaseResultInput(case_id=uuid.UUID(case.case_id), category=case.category)
            for case in normalized.cases
        ),
    )


def record_bridge_run(
    session: Session,
    context: TenantContext,
    result: BridgeRunResult,
    case_set: SuiteCaseSet,
    adapter: RuntimeAdapterProtocol,
    *,
    purpose: str,
    actor: EvaluationRunActor,
    model_version_id: uuid.UUID | None = None,
    baseline_catalog_entry_id: uuid.UUID | None = None,
    approved_judge_routes: Iterable[str] = (),
    recorder: Recorder = record_evaluation_run,
) -> RecordedRun:
    """Normalizes one P3 run (P4 refusals propagate as `ResultReaderError`) and records it
    (store refusals propagate as `EvaluationRunError`). The project is the suite's own."""
    normalized = normalize_bridge_run(
        result, case_set, adapter, approved_judge_routes=approved_judge_routes
    )
    record = run_input(
        result,
        normalized,
        project_id=uuid.UUID(case_set.project_id),
        purpose=purpose,
        model_version_id=model_version_id,
        baseline_catalog_entry_id=baseline_catalog_entry_id,
    )
    return recorder(session, context, record, actor=actor)
