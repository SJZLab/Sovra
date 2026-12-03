"""FTF-R004-P5 -- record one Inspect bridge run as an EvaluationRun (Sections 6.18, 6.19, 66.5).

`record_bridge_run` composes the persistence step under the existing Inspect bridge:

    FTF-R004-P3 `BridgeRunResult`
      -> FTF-R004-P4 `normalize_bridge_run` (log hash, complete accounting, business-state
         re-check, sealed-data guard)
      -> `EvaluationRunInput` (plain values: the API process never loads `inspect_ai`)
      -> `app.evaluation.evaluation_run_store.record_evaluation_run` in a tenant-scoped session
         opened only AFTER normalization, through the caller's session factory (the store
         re-validates everything and derives the counts itself).

Ordering is the FTF-R004-P3 network guard's caller contract: normalization re-checks business
state under `_NetworkGuard`, which refuses to start while the process holds any connected
non-local socket -- a database connection included. So the composer never receives an open
`Session`: it normalizes first, with no connection open, and only then calls `open_session()`.
A live caller runs the bridge and this composer on an engine with no open connections
(`NullPool`, or `engine.dispose()` first); called with a pooled or open connection, it is refused
with `BridgeError` `outbound_call_blocked` and nothing is written.

The compatibility tuple is the run's pinned `RuntimeAttestation` fingerprints (Section 66.5; the
observation time is not a fingerprint and is left out) plus the pinned Inspect version and, since
FTF-R004-P6, `inspect_ai_lock_sha256`: the sha256 of the inspect_ai ComponentVersionLock entry the
bridge verified at run start (`component_lock.lock_entry_sha256`).

The pattern -- a worker module calling a tenant-scoped `apps/api` store with a `Session` and the
caller's `TenantContext` -- is the one `case_adapter.load_locked_development_suite` already uses to
read the suite and its cases.

Wired (FTF-0614-P2): `workers.evaluation.job_runner.run_development_suite` calls this from the
evaluation worker entry `python -m workers.evaluation run-development-suite`, with the case artifact
references it wrote and the configured artifact bucket.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import fields

from sqlalchemy.orm import Session

from app.db.tenant_context import TenantContext
from app.evaluation.evaluation_run_store import (
    ArtifactReference,
    CaseResultInput,
    CaseTermination,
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
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import (
    CODE_INVALID_REQUEST,
    BridgeError,
    BridgeRunResult,
)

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
# Opens the tenant-scoped session the store writes in, e.g.
# `lambda: tenant_scoped_session_for(factory, context)`; called only after normalization.
SessionOpener = Callable[[], AbstractContextManager[Session]]


def compatibility_tuple(
    result: BridgeRunResult, model_evidence: Mapping[str, str | None] | None = None
) -> tuple[tuple[str, str | None], ...]:
    """The run's pinned identity. FTF-0614-P3-F1: `model_evidence` adds what the run did with a
    model (the route it used, or None, and its model request counts); a key that would replace
    an attested one is refused, never merged over it."""
    attestation = result.pinned_attestation
    view: dict[str, str | None] = {
        f.name: getattr(attestation, f.name) for f in fields(attestation)
    }
    del view[_NOT_A_FINGERPRINT]  # the observation time is not a fingerprint
    view[INSPECT_VERSION_KEY] = result.inspect_version
    view[INSPECT_LOCK_KEY] = result.inspect_ai_lock_sha256
    evidence = dict(model_evidence or {})
    if evidence.keys() & view.keys():
        raise BridgeError(CODE_INVALID_REQUEST, "model evidence key")
    view.update(evidence)
    return tuple(sorted(view.items()))


def run_input(
    result: BridgeRunResult,
    normalized: NormalizedRun,
    *,
    project_id: uuid.UUID,
    purpose: str,
    model_version_id: uuid.UUID | None,
    baseline_catalog_entry_id: uuid.UUID | None,
    case_artifacts: Mapping[str, Mapping[str, ArtifactReference]] | None = None,
    model_evidence: Mapping[str, str | None] | None = None,
    case_terminations: Mapping[str, CaseTermination] | None = None,
) -> EvaluationRunInput:
    artifacts = case_artifacts or {}
    return EvaluationRunInput(
        project_id=project_id,
        suite_id=uuid.UUID(normalized.suite_id),
        purpose=purpose,
        model_version_id=model_version_id,
        baseline_catalog_entry_id=baseline_catalog_entry_id,
        bridge_run_id=normalized.run_id,
        log_sha256=normalized.log_sha256,
        blocking_codes=normalized.blocking_codes,
        compatibility_tuple=compatibility_tuple(result, model_evidence),
        cases=tuple(
            CaseResultInput(
                case_id=uuid.UUID(case.case_id),
                category=case.category,
                **dict(artifacts.get(case.case_id, {})),
                termination=(case_terminations or {}).get(case.case_id),
            )
            for case in normalized.cases
        ),
    )


def record_bridge_run(
    open_session: SessionOpener,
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
    case_artifacts: Mapping[str, Mapping[str, ArtifactReference]] | None = None,
    artifact_bucket: str | None = None,
    model_evidence: Mapping[str, str | None] | None = None,
    case_terminations: Mapping[str, CaseTermination] | None = None,
) -> RecordedRun:
    """Normalizes one P3 run (P4 refusals propagate as `ResultReaderError`; a connection open
    while it runs, as `BridgeError` `outbound_call_blocked`), then opens the session through
    `open_session` and records it (store refusals propagate as `EvaluationRunError`). The
    session is never opened when normalization fails. The project is the suite's own."""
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
        case_artifacts=case_artifacts,
        model_evidence=model_evidence,
        case_terminations=case_terminations,
    )
    # FTF-0614-P2: case artifact references are recorded only against the configured bucket
    extra = {"artifact_bucket": artifact_bucket} if case_artifacts else {}
    with open_session() as session:
        return recorder(session, context, record, actor=actor, **extra)
