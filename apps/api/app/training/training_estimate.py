"""Training estimate (FTF-0703-P1; FINE_TUNING_FACTORY_RELEASE_1.md Sections 14, 18-19, 70.3, 77;
CAP-09; Q10, Q13).

`estimate_training` answers "what would this saved training experiment cost, how long could it
run, does it fit, and may it start as paid work" from STORED inputs only, read in the caller's
one tenant-scoped session:

- the experiment (FTF-0701), whose stored config must still hash to its `config_sha256`;
- the model facts and token statistics the training worker recorded for the experiment's base
  artifact and locked split manifest, and the organization's latest unexpired hardware profile
  (FTF-0702-P2 `RecordedAutoInputs`: model facts come from the store, never from the caller);
- the project's budget policy (FTF-0403) and the dated cost profile (FTF-1301) the caller names.

The numbers are FTF-0806's `estimate_compute`, run once per device of the recorded inventory.
Nothing here defaults a number (Laws 11 and 17): no recorded hardware profile, a BLOCKED profile
(BLOCKED_EXTERNAL when the machine has no NVIDIA GPU, with the FTF-0705 code), a missing, expired
or zero rate, missing model facts and a missing measured throughput each come back as a typed
BLOCKED or `unknown` part with its reason.

`paid_start` is the admission verdict a paid start consumes (Section 70.3): it is allowed only
when nothing it depends on is unknown. An unverified rate (`rate_verified: false`, shown
explicitly), an unknown or non-fitting memory need, a budget headroom that is unknown or smaller
than the worst-case committed cost (a negative remaining budget included), a job cost cap below
that worst case, the stop-lag headroom (FTF-H018, not built yet, so always `unknown` here), AUTO
inputs that changed since the config was resolved, or an estimate whose inputs no longer match the
one the caller saw, each block it with a stable reason.

An estimate is never a commitment or a settlement: it writes nothing, reserves nothing, and every
amount is FTF-0806's `EstimatedMoney`. It records what it was computed from (`inputs`) and their
digest `inputs_sha256`, which excludes the time of asking: the same stored inputs give the same
digest and the same numbers; a changed input gives another digest, and a caller that sends the
digest it saw (`expected_inputs_sha256`) gets `matches_expected: false` and a blocked paid start.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, cast

from sqlalchemy.orm import Session
from workers.training.auto_config_rule_engine import (
    AutoInputs,
    ModelFacts,
    TokenStatistics,
    hardware_facts_from_profile,
)
from workers.training.auto_input_derivation import HardwareResult
from workers.training.compute_estimation import (
    BlockedEstimate,
    ComputeEstimate,
    EstimateRequest,
    RateProfile,
    ThroughputObservation,
    estimate_compute,
    recorded_inventory,
    recorded_profile_blocked,
)
from workers.training.training_config_schema import (
    BudgetFacts,
    ResolvedTrainingConfig,
    TrainingConfigError,
)

from app.artifacts.artifact_crud import ArtifactNotFoundError, get_artifact
from app.budget.budget_policy_crud import BudgetPolicyNotFoundError, get_budget_policy
from app.costs.cost_profile_crud import CostProfileNotFoundError, get_cost_profile
from app.db.tenant_context import TenantContext
from app.training.auto_inputs_store import RecordedAutoInputs
from app.training.preflight_calibration_store import CalibrationFact, current_calibrations
from app.training.training_experiment_store import (
    TrainingExperimentError,
    get_training_experiment,
)

__all__ = [
    "ESTIMATOR_VERSION",
    "PAID_START_REASONS",
    "StoredInputs",
    "TrainingEstimateError",
    "build_training_estimate",
    "estimate_training",
    "load_stored_inputs",
]

ESTIMATOR_VERSION: Final = "training_estimate.v1"
_SHA_PREFIX: Final = "sha256:"
# Every reason a paid start can be refused with, in the order they are reported.
PAID_START_REASONS: Final = (
    "estimate_inputs_changed",
    "config_inputs_changed",
    "rate_profile_unverified",
    "memory_fit_unknown",
    "memory_does_not_fit",
    "budget_headroom_unknown",
    "budget_headroom_exceeded",
    "job_max_cost_unknown",
    "job_max_cost_exceeded",
    "stop_lag_headroom_unknown",
)
# A memory fit that blocks a paid start, and its reason ("fits" is the only admitting status).
_FIT_REASONS: Final = MappingProxyType(
    {"unknown": "memory_fit_unknown", "does_not_fit": "memory_does_not_fit"}
)
# The device-level BLOCKED code when no worker recorded a hardware profile, or it expired.
HARDWARE_PROFILE_UNAVAILABLE: Final = "hardware_profile_unavailable"


class TrainingEstimateError(Exception):
    """A refusal before anything is estimated; the text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class StoredInputs:
    """Everything one estimate is computed from, as read from the stores."""

    experiment_id: str
    experiment_version: int
    config: ResolvedTrainingConfig
    auto: AutoInputs
    rate: RateProfile | None
    rate_row_version: int | None
    budget: BudgetFacts | None
    calibrations: tuple[CalibrationFact, ...] = ()


# ------------------------------------------------------------------ reading the stores


def _rate(session: Session, context: TenantContext, profile_id: uuid.UUID) -> Any:
    try:
        return get_cost_profile(session, context, profile_id)
    except CostProfileNotFoundError:
        return None


def _budget(session: Session, context: TenantContext, project_id: uuid.UUID) -> BudgetFacts | None:
    try:
        policy = get_budget_policy(session, context, project_id)
    except BudgetPolicyNotFoundError:
        return None
    return BudgetFacts(
        policy_id=str(policy.id),
        row_version=policy.row_version,
        currency=policy.currency,
        scopes=tuple(policy.scopes_json),
        total=policy.total_amount,
        reserved=policy.reserved_amount,
    )


def _bare_digest(session: Session, context: TenantContext, artifact_id: uuid.UUID) -> str:
    """The artifact's current weights digest without its `sha256:` prefix; "" when the artifact
    is gone or has no digest, so no recorded model facts can match it."""
    try:
        digest = get_artifact(session, context, artifact_id).weights_digest
    except ArtifactNotFoundError:
        return ""
    if type(digest) is not str or not digest.startswith(_SHA_PREFIX):
        return ""
    return digest[len(_SHA_PREFIX) :]


def load_stored_inputs(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    *,
    experiment_id: uuid.UUID,
    cost_profile_id: uuid.UUID,
    now: Callable[[], datetime],
) -> StoredInputs:
    """Read every input in the caller's tenant-scoped session. A missing experiment, one of
    another project and one of another organization are the same `not_found`; a missing or
    foreign cost profile is the same `None` (the estimate is then BLOCKED, never free)."""
    try:
        experiment = get_training_experiment(session, context, project_id, experiment_id)
    except TrainingExperimentError as refused:
        raise TrainingEstimateError(refused.code) from None
    doc = experiment.config_json
    digest = _bare_digest(session, context, experiment.trainable_artifact_id)
    auto = RecordedAutoInputs(session, context, now=now).auto_inputs(
        artifact_id=str(experiment.trainable_artifact_id),
        weights_digest=digest,
        split_manifest_id=str(experiment.split_manifest_id),
        frozen_manifest_sha256=experiment.frozen_manifest_sha256,
        tokenizer_revision=doc["tokenizer"]["revision"],
    )
    row = _rate(session, context, cost_profile_id)
    return StoredInputs(
        experiment_id=str(experiment.id),
        experiment_version=experiment.version,
        config=ResolvedTrainingConfig(doc=doc, config_sha256=experiment.config_sha256),
        auto=auto,
        rate=None if row is None else RateProfile.from_record(row),
        rate_row_version=None if row is None else row.row_version,
        budget=_budget(session, context, project_id),
        calibrations=tuple(
            current_calibrations(
                session,
                context,
                experiment_id=experiment.id,
                config_sha256=experiment.config_sha256,
            )
        ),
    )


# ------------------------------------------------------------------ what it was computed from


def _model_view(model: ModelFacts | None) -> dict[str, Any] | None:
    """The FTF-0702 `auto_resolution.inputs.model` shape of the recorded facts."""
    if model is None:
        return None
    return {
        "artifact_id": model.artifact_id,
        "weights_digest": model.weights_digest,
        "model_family": model.model_family,
        "parameter_count": model.parameter_count,
        "max_context_tokens": model.max_context_tokens,
        "method_support": sorted(model.method_support),
        "quantization_support": sorted(model.quantization_support),
        "supports_gradient_checkpointing": model.supports_gradient_checkpointing,
    }


def _hardware_view(hardware: HardwareResult | None) -> Any:
    """The FTF-0702 `auto_resolution.inputs.hardware` shape; None when AUTO could not use it."""
    try:
        facts = hardware_facts_from_profile(hardware)
    except TrainingConfigError:
        return None
    return {
        "device_count": facts.device_count,
        "min_device_memory_bytes": facts.min_device_memory_bytes,
        "bf16_supported": facts.bf16_supported,
        "driver_version": facts.driver_version,
        "cuda_version": facts.cuda_version,
    }


def _tokens_view(tokens: TokenStatistics | None) -> dict[str, Any] | None:
    """The FTF-0702 `auto_resolution.inputs.tokens` shape of the recorded statistics."""
    if tokens is None:
        return None
    return {
        "frozen_manifest_sha256": tokens.frozen_manifest_sha256,
        "tokenizer_revision": tokens.tokenizer_revision,
        "tokenizer_json_sha256": tokens.tokenizer_json_sha256,
        "chat_template_sha256": tokens.chat_template_sha256,
        "record_count": tokens.record_count,
        "p95_tokens": tokens.p95_tokens,
        "max_tokens": tokens.max_tokens,
        "records_over": list(tokens.records_over),
    }


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _plain(value: object) -> object:
    """A JSON value with every mapping a dict and every sequence a list (a resolved document can
    hold frozen mappings and tuples; the stored one holds dicts and lists)."""
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _auto_inputs_state(doc: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    """For an AUTO config: which of the inputs it was resolved from differ from the stores now
    (Law 15: a changed input invalidates it visibly). An ADVANCED config has none."""
    if doc["mode"] != "auto":
        return {"status": "not_applicable", "changed": []}
    recorded = doc["auto_resolution"]["inputs"]
    changed = [
        part
        for part in ("model", "hardware", "tokens")
        if _plain(recorded[part]) != _plain(current[part])
    ]
    return {"status": "changed" if changed else "current", "changed": changed}


def _hardware_sha256(hardware: HardwareResult | None) -> Any:
    return None if hardware is None else _digest(hardware.to_dict())


def _budget_view(budget: BudgetFacts | None) -> dict[str, Any] | None:
    if budget is None:
        return None
    return {
        "policy_id": budget.policy_id,
        "row_version": budget.row_version,
        "currency": budget.currency,
        "total": str(budget.total),
        "reserved": str(budget.reserved),
        "remaining": str(budget.total - budget.reserved),
    }


def _rate_view(stored: StoredInputs) -> dict[str, Any] | None:
    if stored.rate is None:
        return None
    return {**stored.rate.to_dict(), "row_version": stored.rate_row_version}


# ------------------------------------------------------------------ the estimate


def _hardware_blocked(hardware: HardwareResult | None) -> Any:
    """The typed BLOCKED answer when the recorded inventory cannot be estimated on; None when
    it is a SUPPORTED profile."""
    if hardware is None:
        return {
            "code": HARDWARE_PROFILE_UNAVAILABLE,
            "detail": "no unexpired hardware profile is recorded for this organization",
            "blocked_external": False,
        }
    refused = recorded_profile_blocked(hardware)
    if refused is not None:
        return {
            "code": refused.code,
            "detail": refused.detail,
            "blocked_external": refused.blocked_external,
        }
    return None


def _limit_reason(value: object, unknown: str, exceeded: str) -> list[str]:
    limit = cast(Mapping[str, Any], value)
    if limit["status"] == "unknown":
        return [unknown]
    if limit["status"] == "exceeds":
        return [exceeded]
    return []


def _device_paid_start(estimate: ComputeEstimate | BlockedEstimate) -> dict[str, Any]:
    """The reasons this device's estimate blocks a paid start (empty = allowed)."""
    if type(estimate) is BlockedEstimate:
        return {"allowed": False, "reasons": [estimate.code]}
    assert type(estimate) is ComputeEstimate
    reasons: list[str] = []
    if estimate.rate_profile.verified_at is None:
        reasons.append("rate_profile_unverified")
    fit_reason = _FIT_REASONS.get(str(estimate.memory_fit["status"]))
    if fit_reason is not None:
        reasons.append(fit_reason)
    budget = estimate.budget
    reasons += _limit_reason(
        budget["policy_headroom"], "budget_headroom_unknown", "budget_headroom_exceeded"
    )
    reasons += _limit_reason(
        budget["job_max_cost"], "job_max_cost_unknown", "job_max_cost_exceeded"
    )
    # Section 70.3 reserves the worst case PLUS stop-lag headroom; that control is FTF-H018's
    # and does not exist yet, so the headroom is unknown and no paid start is admitted.
    reasons.append("stop_lag_headroom_unknown")
    return {"allowed": not reasons, "reasons": reasons}


def _unknowns(estimate: ComputeEstimate) -> list[dict[str, str]]:
    """Every part of one device's estimate that is not a number, with its reason."""
    parts: list[dict[str, str]] = []
    if estimate.memory_fit["status"] == "unknown":
        parts.append({"part": "memory_fit", "reason": str(estimate.memory_fit["unknown_reason"])})
    if estimate.duration["min_seconds"] is None:
        parts.append({"part": "duration.min", "reason": str(estimate.duration["unknown_reason"])})
    if estimate.cost_min is None:
        parts.append({"part": "cost.min", "reason": str(estimate.cost_unknown_reason)})
    for key in ("policy_headroom", "job_max_cost"):
        limit = cast(Mapping[str, Any], estimate.budget[key])
        if limit["status"] == "unknown":
            parts.append({"part": f"budget.{key}", "reason": str(limit["unknown_reason"])})
    parts.append(
        {"part": "reservation.stop_lag_headroom", "reason": "stop_lag_controls_unavailable"}
    )
    return parts


def _device_entry(estimate: ComputeEstimate | BlockedEstimate) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "estimate": estimate.to_dict(),
        "paid_start": _device_paid_start(estimate),
    }
    if type(estimate) is ComputeEstimate:
        entry["unknowns"] = _unknowns(estimate)
        entry["reservation"] = {
            "worst_case_committed_cost": estimate.cost_max.to_dict(),
            "rule": "rate x budget.max_wall_clock_seconds",
            "stop_lag_headroom": {
                "status": "unknown",
                "unknown_reason": "stop_lag_controls_unavailable",
            },
        }
    return entry


def _calibration_for(
    device: Any, facts: tuple[CalibrationFact, ...]
) -> tuple[dict[str, Any], ThroughputObservation | None]:
    """The recorded measurement of this very device (same UUID) at this experiment's config, used
    only while the device still has the model and driver it was measured with (Law 15)."""
    fact = next((f for f in facts if f.device_uuid == device.uuid), None)
    if fact is None:
        return {"status": "unknown", "unknown_reason": "calibration_unavailable"}, None
    if fact.device_name != device.name or fact.driver_version != device.driver_version:
        return {
            "status": "unknown",
            "unknown_reason": "calibration_stale",
            "calibration_id": fact.calibration_id,
        }, None
    throughput = ThroughputObservation(
        tokens_per_second=fact.tokens_per_second,
        device_name=fact.device_name,
        source=f"preflight_calibration:{fact.calibration_id}",
        measured_at=fact.measured_at,
    )
    return {
        "status": "measured",
        "calibration_id": fact.calibration_id,
        "tokens_per_second": fact.tokens_per_second,
        "peak_memory_bytes": fact.peak_memory_bytes,
        "measured_at": fact.measured_at.isoformat(),
    }, throughput


def _calibration_summary(devices: list[dict[str, Any]]) -> dict[str, Any]:
    measured = sum(1 for entry in devices if entry["calibration"]["status"] == "measured")
    if measured == 0:
        status = "unknown"
    elif measured == len(devices):
        status = "measured"
    else:
        status = "partial"
    return {"status": status, "measured_devices": measured, "devices": len(devices)}


def build_training_estimate(
    stored: StoredInputs,
    *,
    as_of: datetime,
    expected_inputs_sha256: str | None,
) -> dict[str, Any]:
    """The estimate of one stored experiment. Pure: the same `stored` gives the same body except
    `as_of` (and a rate that expired or became effective in between)."""
    auto = stored.auto
    doc = stored.config.doc
    current = {
        "model": _model_view(auto.model),
        "hardware": _hardware_view(auto.hardware),
        "tokens": _tokens_view(auto.tokens),
    }
    inputs = {
        "experiment_id": stored.experiment_id,
        "experiment_version": stored.experiment_version,
        "config_sha256": stored.config.config_sha256,
        "auto_rule_version": doc["auto_rule_version"],
        "model_facts": current["model"],
        "token_statistics": current["tokens"],
        "hardware_profile_sha256": _hardware_sha256(auto.hardware),
        "rate_profile": _rate_view(stored),
        "budget_policy": _budget_view(stored.budget),
        "calibrations": [fact.to_dict() for fact in stored.calibrations],
    }
    inputs_sha256 = _digest({"estimator_version": ESTIMATOR_VERSION, **inputs})
    matches = (
        None
        if expected_inputs_sha256 is None
        else hmac.compare_digest(expected_inputs_sha256.encode(), inputs_sha256.encode())
    )
    auto_state = _auto_inputs_state(doc, current)
    global_reasons: list[str] = []
    if matches is False:
        global_reasons.append("estimate_inputs_changed")
    if auto_state["status"] == "changed":
        global_reasons.append("config_inputs_changed")

    blocked = _hardware_blocked(auto.hardware)
    devices: list[dict[str, Any]] = []
    if blocked is None:
        assert auto.hardware is not None
        inventory = recorded_inventory(auto.hardware)
        tokens = auto.tokens
        for device in inventory:
            calibration, throughput = _calibration_for(device, stored.calibrations)
            request = EstimateRequest(
                device_uuid=device.uuid,
                config=stored.config,
                rate_profile=stored.rate,
                budget=stored.budget,
                as_of=as_of,
                model=auto.model,
                train_record_count=None if tokens is None else tokens.record_count,
                throughput=throughput,
            )
            entry = _device_entry(estimate_compute(inventory, request))
            devices.append({**entry, "calibration": calibration})
    allowed = [
        entry["estimate"]["device"]["uuid"] for entry in devices if entry["paid_start"]["allowed"]
    ]
    if blocked is not None:
        global_reasons.insert(0, blocked["code"])
    admitted = [] if global_reasons else allowed
    return {
        "kind": "estimate",
        "estimator_version": ESTIMATOR_VERSION,
        "status": "BLOCKED" if blocked is not None else "ESTIMATED",
        "blocked": blocked,
        "as_of": as_of.isoformat(),
        "inputs": inputs,
        "inputs_sha256": inputs_sha256,
        "matches_expected": matches,
        "auto_inputs": auto_state,
        "rate_verified": None if stored.rate is None else stored.rate.verified_at is not None,
        "calibration": _calibration_summary(devices),
        "devices": devices,
        "paid_start": {
            "allowed": bool(admitted),
            "allowed_device_uuids": admitted,
            "reasons": global_reasons,
        },
    }


def estimate_training(
    session: Session,
    context: TenantContext,
    project_id: uuid.UUID,
    *,
    experiment_id: uuid.UUID,
    cost_profile_id: uuid.UUID,
    expected_inputs_sha256: str | None,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """Read the stored inputs, then estimate. One `now()` is the time of the whole estimate."""
    as_of = now()
    stored = load_stored_inputs(
        session,
        context,
        project_id,
        experiment_id=experiment_id,
        cost_profile_id=cost_profile_id,
        now=lambda: as_of,
    )
    return build_training_estimate(
        stored, as_of=as_of, expected_inputs_sha256=expected_inputs_sha256
    )
