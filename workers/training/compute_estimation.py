"""Compute estimation (FTF-0806; FINE_TUNING_FACTORY_RELEASE_1.md Sections 18-19, 32, 70.3, 77.6;
CAP-09; Q11, Q13-Q15).

`estimate_compute` is the pure, deterministic body of the `local_nvidia` provider's Section 18
`estimate` operation (`LocalNvidiaProvider.estimate`). It reads REAL inputs only:

- the selected device, looked up by UUID in the provider's real inventory (FTF-0803), and it must
  be a qualified device;
- the resolved `training_config.v1` document (FTF-0701 / FTF-0702), whose stored sha256 must still
  match;
- the model facts (`ModelFacts`, FTF-0702) when they are recorded: memory fit uses FTF-0702's own
  memory rule (`_peak_bytes` and `RULE_TABLE["memory"]["usable_percent"]`), never a second formula;
- the DATED rate profile read from the FTF-1301 cost-profile store (`RateProfile.from_record`);
- the FTF-0403 budget policy facts (`BudgetFacts`), and, when declared, a measured throughput.

The result is a `ComputeEstimate` (always `kind: estimate`) with the memory fit, a duration range
and a cost range (each tied to the rate profile id and its effective date), the budget comparison
and the sha256 of every input; or a typed `BlockedEstimate`. Nothing here defaults a number:

- a missing, expired, not-yet-effective, zero or wrongly-typed rate is BLOCKED, never free;
- missing model facts make the memory fit `unknown`; a missing budget policy, a currency that does
  not match, or a missing throughput make that part `unknown`, never zero and never "within";
- the worst-case cost is the rate times the config's own wall-clock cap (what Section 70.3
  reserves); an estimate above the budget headroom is reported as exceeding it, never clipped.

An estimate is not a settlement (FTF-0807 owns actual cost): every amount is an `EstimatedMoney`,
which is not a `Decimal`, so a settlement boundary that takes a `Decimal` (for example
`AttemptCost.settled_cost`, FTF-1304) refuses it, and the 08 contract fixes `kind` to `estimate`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any, Literal

from workers.training.auto_config_rule_engine import ModelFacts, _peak_bytes
from workers.training.auto_config_rule_table import RULE_TABLE
from workers.training.nvidia_environment_validation import (
    BlockedEnvironment,
    SupportedNvidiaProfile,
    blocked_by_gpu_absence,
)
from workers.training.training_config_schema import (
    BudgetFacts,
    ResolvedTrainingConfig,
    verify_config_sha256,
)

if TYPE_CHECKING:
    from workers.training.local_nvidia_provider import InventoryDevice

__all__ = [
    "ESTIMATE_BLOCKED_CODES",
    "ESTIMATE_KIND",
    "ESTIMATE_RULE_VERSION",
    "MEMORY_FIT_STATUSES",
    "UNKNOWN_REASONS",
    "ESTIMATE_PROVIDERS",
    "BlockedEstimate",
    "ComputeEstimate",
    "DeviceDescriptor",
    "EstimateRequest",
    "EstimatedMoney",
    "RateProfile",
    "ThroughputObservation",
    "estimate_compute",
    "recorded_inventory",
    "recorded_profile_blocked",
    "estimate_on_device",
]

ESTIMATE_KIND = "estimate"
# The providers that produce a `DeviceDescriptor` (FTF-0806 local probe, FTF-0804 BYOC node pool).
ESTIMATE_PROVIDERS: tuple[str, ...] = ("local_nvidia", "byoc_kubernetes")
EstimateProvider = Literal["local_nvidia", "byoc_kubernetes"]
ESTIMATE_RULE_VERSION = "compute_estimate.v1"
# The local provider prices one device for the job's wall-clock time.
LOCAL_RATE_TYPE = "local_hardware"
LOCAL_RATE_UNIT = "per_gpu_hour"
SECONDS_PER_HOUR = 3600
MONEY_PLACES = Decimal("0.0001")
MEMORY_FIT_STATUSES: tuple[str, ...] = ("fits", "does_not_fit", "unknown")
LIMIT_STATUSES: tuple[str, ...] = ("within", "exceeds", "unknown")
ESTIMATE_BLOCKED_CODES: tuple[str, ...] = (
    "invalid_estimate_request",
    "config_integrity_failed",
    "device_not_in_inventory",
    "device_not_qualified",
    "model_facts_mismatch",
    "rate_profile_unavailable",
    "rate_profile_wrong_unit",
    "rate_profile_invalid",
    "rate_profile_zero",
    "rate_profile_not_yet_effective",
    "rate_profile_expired",
    "cpu_estimate_unsupported",
    "gpu_pool_heterogeneous",
)
UNKNOWN_REASONS: tuple[str, ...] = (
    "model_facts_unavailable",
    "method_not_in_memory_rules",
    "throughput_unavailable",
    "throughput_device_mismatch",
    "train_record_count_unavailable",
    "budget_policy_unavailable",
    "currency_mismatch",
    "device_memory_unavailable",
    "multi_device_memory_unmodelled",
    "throughput_device_count_unmodelled",
)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _money(amount: Decimal) -> Decimal:
    return amount.quantize(MONEY_PLACES, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class EstimatedMoney:
    """An estimated amount. Deliberately NOT a `Decimal`: it cannot be passed where a settled
    amount is expected."""

    amount: Decimal
    currency: str

    def to_dict(self) -> dict[str, str]:
        return {"amount": str(self.amount), "currency": self.currency}


@dataclass(frozen=True)
class RateProfile:
    """One dated rate observation of the FTF-1301 cost-profile store. `effective_at` is the row's
    `rate_recorded_at`: the date from which the rate applies."""

    profile_id: str
    profile_type: str
    rate_unit: str
    rate_amount: Decimal
    currency: str
    source: str
    effective_at: datetime
    verified_at: datetime | None
    expires_at: datetime | None

    @classmethod
    def from_record(cls, row: Any) -> RateProfile:
        """Map a stored `CostProfile` row field for field (no defaults)."""
        return cls(
            profile_id=str(row.id),
            profile_type=row.profile_type,
            rate_unit=row.rate_unit,
            rate_amount=row.rate_amount,
            currency=row.currency,
            source=row.source,
            effective_at=row.rate_recorded_at,
            verified_at=row.verified_at,
            expires_at=row.expires_at,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "profile_type": self.profile_type,
            "rate_unit": self.rate_unit,
            "rate_amount": str(self.rate_amount),
            "currency": self.currency,
            "source": self.source,
            "effective_at": _iso(self.effective_at),
            "verified": self.verified_at is not None,
            "verified_at": _iso(self.verified_at),
            "expires_at": _iso(self.expires_at),
        }


@dataclass(frozen=True)
class ThroughputObservation:
    """A measured training throughput on a named device model (declared, with its source)."""

    tokens_per_second: int
    device_name: str
    source: str
    measured_at: datetime

    def to_dict(self) -> dict[str, object]:
        return {
            "tokens_per_second": self.tokens_per_second,
            "device_name": self.device_name,
            "source": self.source,
            "measured_at": _iso(self.measured_at),
        }


@dataclass(frozen=True)
class DeviceDescriptor:
    """Provider-neutral facts about the device(s) one job would run on, and where they came from.

    `memory_total_bytes` and `memory_free_bytes` are per device; None means the provider could
    not read that fact from a real source (it is then `unknown`, never assumed). `block` is the
    estimate's `device` object and `facts` the device part of its input digest, both as the
    producing provider reports them."""

    provider: EstimateProvider
    name: str | None
    memory_total_bytes: int | None
    memory_free_bytes: int | None
    count: int
    source: str
    block: dict[str, object]
    facts: object

    @classmethod
    def from_inventory(cls, device: InventoryDevice) -> DeviceDescriptor:
        """One qualified local device, probed by nvidia-smi (FTF-0803)."""
        return cls(
            provider="local_nvidia",
            name=device.name,
            memory_total_bytes=device.memory_total_bytes,
            memory_free_bytes=device.memory_free_bytes,
            count=1,
            source="nvidia-smi",
            block={"index": device.index, "uuid": device.uuid, "name": device.name, "count": 1},
            facts=device.to_dict(),
        )


@dataclass(frozen=True)
class EstimateRequest:
    device_uuid: str
    config: ResolvedTrainingConfig
    rate_profile: RateProfile | None
    budget: BudgetFacts | None
    as_of: datetime
    model: ModelFacts | None = None
    train_record_count: int | None = None
    throughput: ThroughputObservation | None = None


@dataclass(frozen=True)
class BlockedEstimate:
    provider: EstimateProvider
    code: str
    detail: str
    blocked_external: bool
    kind: Literal["estimate"] = "estimate"
    status: Literal["BLOCKED"] = "BLOCKED"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "provider": self.provider,
            "status": self.status,
            "code": self.code,
            "detail": self.detail,
            "blocked_external": self.blocked_external,
        }


@dataclass(frozen=True)
class ComputeEstimate:
    provider: EstimateProvider
    device: dict[str, object]
    memory_fit: dict[str, object]
    duration: dict[str, object]
    cost_min: EstimatedMoney | None
    cost_max: EstimatedMoney
    cost_unknown_reason: str | None
    rate_profile: RateProfile
    budget: dict[str, object]
    config_sha256: str
    inputs_sha256: str
    as_of: datetime
    kind: Literal["estimate"] = "estimate"
    status: Literal["ESTIMATED"] = "ESTIMATED"

    def to_dict(self) -> dict[str, object]:
        rate = self.rate_profile
        return {
            "kind": self.kind,
            "provider": self.provider,
            "status": self.status,
            "rule_version": ESTIMATE_RULE_VERSION,
            "as_of": _iso(self.as_of),
            "device": self.device,
            "memory_fit": self.memory_fit,
            "duration": self.duration,
            "cost": {
                "min": None if self.cost_min is None else self.cost_min.to_dict(),
                "max": self.cost_max.to_dict(),
                "unknown_reason": self.cost_unknown_reason,
                "rate_profile_id": rate.profile_id,
                "rate_effective_at": _iso(rate.effective_at),
            },
            "rate_profile": rate.to_dict(),
            "budget": self.budget,
            "config_sha256": self.config_sha256,
            "inputs_sha256": self.inputs_sha256,
        }


def _blocked(
    code: str, detail: str, provider: EstimateProvider = "local_nvidia"
) -> BlockedEstimate:
    return BlockedEstimate(provider=provider, code=code, detail=detail, blocked_external=False)


def _check_rate(
    rate: RateProfile | None, as_of: datetime, provider: EstimateProvider
) -> RateProfile | BlockedEstimate:
    if rate is None:
        return _blocked("rate_profile_unavailable", "no dated rate profile was found", provider)
    if rate.profile_type != LOCAL_RATE_TYPE or rate.rate_unit != LOCAL_RATE_UNIT:
        return _blocked(
            "rate_profile_wrong_unit",
            f"rate {rate.profile_id} is {rate.profile_type}/{rate.rate_unit}, "
            f"local compute needs {LOCAL_RATE_TYPE}/{LOCAL_RATE_UNIT}",
            provider,
        )
    if type(rate.rate_amount) is not Decimal or not rate.rate_amount.is_finite():
        return _blocked(
            "rate_profile_invalid", f"rate {rate.profile_id} is not a finite amount", provider
        )
    if rate.rate_amount <= 0:
        return _blocked(
            "rate_profile_zero",
            f"rate {rate.profile_id} is zero; local compute is not free",
            provider,
        )
    if rate.effective_at > as_of:
        return _blocked(
            "rate_profile_not_yet_effective",
            f"rate {rate.profile_id} is effective from {_iso(rate.effective_at)}",
            provider,
        )
    if rate.expires_at is not None and rate.expires_at <= as_of:
        return _blocked(
            "rate_profile_expired",
            f"rate {rate.profile_id} expired at {_iso(rate.expires_at)}",
            provider,
        )
    return rate


def _memory_fit(device: DeviceDescriptor, doc: Any, model: ModelFacts | None) -> dict[str, object]:
    memory = RULE_TABLE["memory"]
    total = device.memory_total_bytes
    fit: dict[str, object] = {
        "rule": f"{ESTIMATE_RULE_VERSION}:auto_config.memory",
        "usable_bytes": None,
        "device_memory_total_bytes": total,
        "device_memory_free_bytes": device.memory_free_bytes,
        "required_bytes": None,
        "unknown_reason": None,
    }
    if total is None:
        return {**fit, "status": "unknown", "unknown_reason": "device_memory_unavailable"}
    usable = total * memory["usable_percent"] // 100
    fit["usable_bytes"] = usable
    method = doc["method"]
    if model is None:
        return {**fit, "status": "unknown", "unknown_reason": "model_facts_unavailable"}
    if method not in memory["weight_bytes_per_param_x2"]:
        return {**fit, "status": "unknown", "unknown_reason": "method_not_in_memory_rules"}
    hyper = doc["hyperparameters"]
    required = _peak_bytes(
        method,
        model.parameter_count,
        hyper["micro_batch_size"] * hyper["max_seq_length"],
        hyper["gradient_checkpointing"],
    )
    if required <= usable:
        return {**fit, "status": "fits", "required_bytes": required}
    if device.count > 1:
        # FTF-0702's memory rule is for one device; how a job shards over several is not modelled.
        return {
            **fit,
            "status": "unknown",
            "required_bytes": required,
            "unknown_reason": "multi_device_memory_unmodelled",
        }
    return {**fit, "status": "does_not_fit", "required_bytes": required}


def _expected_seconds(
    device: DeviceDescriptor, doc: Any, request: EstimateRequest
) -> tuple[int | None, str | None]:
    throughput = request.throughput
    if throughput is None:
        return None, "throughput_unavailable"
    if throughput.device_name != device.name:
        return None, "throughput_device_mismatch"
    if device.count != 1:
        # A throughput is measured on one device; multi-device scaling is not assumed.
        return None, "throughput_device_count_unmodelled"
    if request.train_record_count is None:
        return None, "train_record_count_unavailable"
    hyper = doc["hyperparameters"]
    tokens = request.train_record_count * hyper["max_seq_length"] * hyper["epochs"]
    return -(-tokens // throughput.tokens_per_second), None


def _limit(
    cost: EstimatedMoney, bound: tuple[Decimal, str] | None, missing: str
) -> dict[str, object]:
    if bound is None:
        return {"status": "unknown", "limit": None, "unknown_reason": missing}
    limit, currency = bound
    shown = {"amount": str(limit), "currency": currency}
    if currency != cost.currency:
        return {"status": "unknown", "limit": shown, "unknown_reason": "currency_mismatch"}
    status = "exceeds" if cost.amount > limit else "within"
    return {"status": status, "limit": shown, "unknown_reason": None}


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _well_formed(request: object) -> bool:
    if type(request) is not EstimateRequest:
        return False
    count = request.train_record_count
    throughput = request.throughput
    return (
        type(request.device_uuid) is str
        and type(request.config) is ResolvedTrainingConfig
        and isinstance(request.as_of, datetime)
        and request.as_of.tzinfo is not None
        and (count is None or (type(count) is int and count > 0))
        and (
            throughput is None
            or (type(throughput.tokens_per_second) is int and throughput.tokens_per_second > 0)
        )
    )


def estimate_compute(
    devices: Sequence[InventoryDevice], request: EstimateRequest
) -> ComputeEstimate | BlockedEstimate:
    """Estimate one job on one selected device of a real inventory. Pure and deterministic."""
    if not _well_formed(request):
        return _blocked("invalid_estimate_request", "the estimate request is malformed")
    config = request.config
    if not verify_config_sha256(config):
        return _blocked("config_integrity_failed", "the training config does not match its sha256")
    device = next((d for d in devices if d.uuid == request.device_uuid), None)
    if device is None:
        return _blocked("device_not_in_inventory", "the selected device is not in the inventory")
    if not device.qualified:
        return _blocked("device_not_qualified", f"device {device.index} is not qualified")
    return _estimate(DeviceDescriptor.from_inventory(device), request)


_TRIMMED_TEXT = re.compile(r"\S(?:.*\S)?")


def _trimmed_text(value: object) -> bool:
    """A non-empty one-line string with no surrounding whitespace."""
    return type(value) is str and _TRIMMED_TEXT.fullmatch(value) is not None


def _well_formed_device(device: object) -> bool:
    if type(device) is not DeviceDescriptor:
        return False
    sizes = (device.memory_total_bytes, device.memory_free_bytes)
    return (
        device.provider in ESTIMATE_PROVIDERS
        and (device.name is None or _trimmed_text(device.name))
        and all(size is None or (type(size) is int and size > 0) for size in sizes)
        and type(device.count) is int
        and device.count > 0
        and _trimmed_text(device.source)
        and type(device.block) is dict
    )


def estimate_on_device(
    device: DeviceDescriptor, request: EstimateRequest
) -> ComputeEstimate | BlockedEstimate:
    """Estimate one job on the device(s) a provider has already selected and described (the
    FTF-0804 BYOC node pool). `request.device_uuid` is not read: the descriptor is the device.
    Pure and deterministic."""
    named = getattr(device, "provider", None)
    provider: EstimateProvider = "byoc_kubernetes" if named == "byoc_kubernetes" else "local_nvidia"
    if not _well_formed_device(device):
        return _blocked("invalid_estimate_request", "the device descriptor is malformed", provider)
    if not _well_formed(request):
        return _blocked("invalid_estimate_request", "the estimate request is malformed", provider)
    if not verify_config_sha256(request.config):
        return _blocked(
            "config_integrity_failed", "the training config does not match its sha256", provider
        )
    return _estimate(device, request)


def _estimate(
    device: DeviceDescriptor, request: EstimateRequest
) -> ComputeEstimate | BlockedEstimate:
    config = request.config
    doc = config.doc
    model = request.model
    if model is not None and model.artifact_id != doc["base"]["trainable_artifact_id"]:
        return _blocked(
            "model_facts_mismatch", "the model facts belong to another artifact", device.provider
        )
    rate = _check_rate(request.rate_profile, request.as_of, device.provider)
    if isinstance(rate, BlockedEstimate):
        return rate

    max_seconds = doc["budget"]["max_wall_clock_seconds"]
    expected, unknown = _expected_seconds(device, doc, request)
    duration = {
        "min_seconds": expected,
        "max_seconds": max_seconds,
        "max_rule": "budget.max_wall_clock_seconds",
        "unknown_reason": unknown,
        "exceeds_wall_clock_cap": None if expected is None else expected > max_seconds,
    }
    # The rate is per GPU-hour, and every device of the job is held for its whole duration.
    hourly = rate.rate_amount * device.count
    cost_max = EstimatedMoney(_money(hourly * max_seconds / SECONDS_PER_HOUR), rate.currency)
    cost_min = (
        None
        if expected is None
        else EstimatedMoney(
            _money(hourly * min(expected, max_seconds) / SECONDS_PER_HOUR), rate.currency
        )
    )
    budget = request.budget
    job_limit = doc["budget"]
    budget_block: dict[str, object] = {
        "policy_id": None if budget is None else budget.policy_id,
        "policy_headroom": _limit(
            cost_max,
            None if budget is None else (budget.total - budget.reserved, budget.currency),
            "budget_policy_unavailable",
        ),
        "job_max_cost": _limit(
            cost_max,
            (Decimal(job_limit["max_cost"]), job_limit["currency"]),
            "budget_policy_unavailable",
        ),
    }
    inputs = {
        "device": device.facts,
        "config_sha256": config.config_sha256,
        "rate_profile": rate.to_dict(),
        "budget": None
        if budget is None
        else [
            budget.policy_id,
            budget.row_version,
            budget.currency,
            str(budget.total),
            str(budget.reserved),
        ],
        "model": None
        if model is None
        else [model.artifact_id, model.weights_digest, model.parameter_count],
        "train_record_count": request.train_record_count,
        "throughput": None if request.throughput is None else request.throughput.to_dict(),
        "as_of": _iso(request.as_of),
        "rule_version": ESTIMATE_RULE_VERSION,
    }
    return ComputeEstimate(
        provider=device.provider,
        device=dict(device.block),
        memory_fit=_memory_fit(device, doc, model),
        duration=duration,
        cost_min=cost_min,
        cost_max=cost_max,
        cost_unknown_reason=unknown,
        rate_profile=rate,
        budget=budget_block,
        config_sha256=config.config_sha256,
        inputs_sha256=_digest(inputs),
        as_of=request.as_of,
    )


# ---------------------------------------------------------------------------------------------
# A RECORDED FTF-0705 profile (FTF-0703: the API estimates on what the worker recorded; it never
# probes the machine itself)
# ---------------------------------------------------------------------------------------------


def recorded_profile_blocked(
    profile: SupportedNvidiaProfile | BlockedEnvironment,
) -> BlockedEstimate | None:
    """The typed BLOCKED estimate of a recorded BLOCKED profile: its own FTF-0705 code and
    detail, BLOCKED_EXTERNAL exactly when the machine has no NVIDIA GPU (the rule
    `LocalNvidiaProvider.estimate_now` applies to a live probe). None for a SUPPORTED profile."""
    if type(profile) is BlockedEnvironment:
        return BlockedEstimate(
            provider="local_nvidia",
            code=profile.code,
            detail=profile.detail,
            blocked_external=blocked_by_gpu_absence(profile),
        )
    return None


def recorded_inventory(
    profile: SupportedNvidiaProfile | BlockedEnvironment,
) -> tuple[InventoryDevice, ...]:
    """The inventory of a recorded SUPPORTED profile, built by the provider's own mapping
    (qualified = in `qualified_device_indices`). Anything else is a `ValueError`."""
    if type(profile) is not SupportedNvidiaProfile:
        raise ValueError("only a SUPPORTED profile has an inventory")
    # Imported here: the provider module imports this one.
    from workers.training.local_nvidia_provider import _inventory

    return _inventory(profile).devices
