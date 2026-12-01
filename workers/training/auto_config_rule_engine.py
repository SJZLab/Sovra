"""AUTO configuration rule engine (FTF-0702; FINE_TUNING_FACTORY_RELEASE_1.md Sections 13, 14.1,
15.1-15.5, 16 step 9, 68.3, 70, 77.3).

A pure, deterministic, versioned function. Inputs are real facts only:

- the approved model facts (`ModelFacts`: family, parameter count, context limit, the methods and
  quantization the model supports), bound to the trainable artifact id and weights digest the
  FTF-0701 facts read from the certified artifact record;
- the hardware profile FTF-0705's `validate_nvidia_environment` returned (`SupportedNvidiaProfile`
  or `BlockedEnvironment`);
- the dataset's real token statistics (`TokenStatistics`, built from an FTF-0510
  `TokenizationAnalysisReport` with `token_statistics_from_report`), bound to the frozen split
  manifest and the tokenizer revision.

The output is a fully resolved, typed `training_config.v1` document (mode `auto`) plus an
`auto_resolution` block: per setting, the value, the rule that chose it and the inputs it read;
the rule-set version; the inputs themselves and their sha256; and the full out-of-memory retry
ladder, so a user sees every value AUTO chose, and every retry it may take, before anything runs.
The same inputs and rule-set version always give byte-identical output.

Every value comes from `RULE_TABLE` (`auto_config_rule_table.py`); nothing here defaults a training
setting. A fact that is missing, blocked, stale or outside the rules is a typed refusal
(`TrainingConfigError` with a stable `auto_*` code, `AutoConfigBlocked` when there is an impact to
show), never a guessed config (Law 17). AUTO never truncates or drops data: when records exceed the
selected sequence length it refuses with the truncation impact unless the request chose
`fit_longest`, which only ever lengthens the sequence. The out-of-memory ladder may only halve the
micro batch while doubling gradient accumulation, then enable gradient checkpointing; it never
touches the sequence length or the data.

Not decided here, disclosed: a method the schema does not enable (`full_sft`, `seq_cls_lora`) is
never a candidate; training uses one device (the smallest qualified device's memory is the
budget); turn-aware truncation and record exclusion are not AUTO choices (ADVANCED mode or the
dataset tasks).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from workers.training.auto_config_rule_table import RULE_SET_VERSION, RULE_TABLE
from workers.training.nvidia_environment_validation import (
    BlockedEnvironment,
    SupportedNvidiaProfile,
)
from workers.training.training_config_schema import (
    _AUTO_RULE,
    _SHA256,
    COMPUTE_DTYPES,
    ENABLED_METHODS,
    LIMITS,
    OPTIMIZERS,
    QUANTIZATIONS,
    SCHEDULERS,
    SEQUENCE_BUCKETS,
    TOP_KEYS,
    ResolvedTrainingConfig,
    TrainingConfigError,
    TrainingConfigFacts,
    TrainingConfigRequest,
    _exact_keys,
    _freeze,
    _same,
    _thaw,
    compute_config_sha256,
    parse_training_config_request,
    resolve_training_config,
)

if TYPE_CHECKING:  # the FTF-0510 module needs `tokenizers`/`jinja2`; only its shape is read here
    from workers.data.tokenization_analysis import TokenizationAnalysisReport

__all__ = [
    "AUTO_TOP_KEYS",
    "ENGINE_OWNED_KEYS",
    "NO_RECORDED_AUTO_INPUTS",
    "RULE_SET_VERSION",
    "SEQUENCE_LENGTH_POLICIES",
    "USER_KEYS",
    "AutoConfigBlocked",
    "AutoInputs",
    "AutoInputsProvider",
    "AutoResolution",
    "AutoTrainingConfigRequest",
    "HardwareFacts",
    "ModelFacts",
    "NoRecordedAutoInputs",
    "OomRetryStep",
    "TokenStatistics",
    "apply_oom_retry",
    "hardware_facts_from_profile",
    "is_auto_request",
    "parse_auto_training_config_request",
    "resolve_auto",
    "resolve_auto_training_config",
    "token_statistics_from_report",
]

ENGINE_OWNED_KEYS: Final = ("method", "precision", "hyperparameters", "adapter")
SEQUENCE_LENGTH_POLICIES: Final = ("p95_bucket", "fit_longest")
USER_KEYS: Final = tuple(sorted(set(TOP_KEYS) - set(ENGINE_OWNED_KEYS), key=TOP_KEYS.index))
# whether each policy may lengthen the sequence to cover the longest record
_FIT_LONGEST: Final = MappingProxyType({"p95_bucket": False, "fit_longest": True})
AUTO_TOP_KEYS: Final = (
    *USER_KEYS,
    "sequence_length_policy",
)
_MAX_INT: Final = 2**63 - 1
_BILLION: Final = 1_000_000_000


class AutoConfigBlocked(TrainingConfigError):
    """A typed AUTO refusal that also carries what the user must see to decide (for example the
    truncation impact). The message is still the code only."""

    def __init__(self, code: str, impact: Mapping[str, int]) -> None:
        super().__init__(code)
        self.impact: Mapping[str, int] = _freeze(dict(impact))


def _fail(code: str) -> TrainingConfigError:
    return TrainingConfigError(code)


def _int_ok(value: object, low: int = 0, high: int = _MAX_INT) -> bool:
    return type(value) is int and low <= value <= high


def _str_tuple(value: object) -> bool:
    return type(value) is tuple and all(type(v) is str for v in value)


# ---------------------------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelFacts:
    """Section 13 capability facts of one trainable artifact (bound to its id and digest)."""

    artifact_id: str
    weights_digest: str
    model_family: str
    parameter_count: int
    max_context_tokens: int
    method_support: tuple[str, ...]
    quantization_support: tuple[str, ...]
    supports_gradient_checkpointing: bool


@dataclass(frozen=True)
class HardwareFacts:
    """The facts AUTO reads from an FTF-0705 SUPPORTED profile: qualified devices only."""

    device_count: int
    min_device_memory_bytes: int
    bf16_supported: bool
    driver_version: str
    cuda_version: str


@dataclass(frozen=True)
class TokenStatistics:
    """Real token lengths of the accepted train records, bound to the frozen manifest and the
    tokenizer revision they were measured with. `records_over` holds, for every supported
    sequence bucket in order, how many records are longer than that bucket."""

    frozen_manifest_sha256: str
    tokenizer_revision: str
    tokenizer_json_sha256: str
    chat_template_sha256: str
    record_count: int
    p95_tokens: int
    max_tokens: int
    records_over: tuple[int, ...]


@dataclass(frozen=True)
class AutoInputs:
    model: ModelFacts | None
    hardware: SupportedNvidiaProfile | BlockedEnvironment | None
    tokens: TokenStatistics | None


class AutoInputsProvider(Protocol):
    """Where the create flow gets the AUTO inputs that are not rows it reads itself."""

    def auto_inputs(
        self,
        *,
        artifact_id: str,
        weights_digest: str,
        split_manifest_id: str,
        frozen_manifest_sha256: str,
        tokenizer_revision: str,
    ) -> AutoInputs: ...


class NoRecordedAutoInputs:
    """The API's provider today: no task records a worker hardware profile, model architecture
    facts or token statistics where the API can read them (Section 70.2 keeps GPU access in the
    training worker), so every input is unavailable and AUTO is a typed refusal on this path."""

    def auto_inputs(
        self,
        *,
        artifact_id: str,
        weights_digest: str,
        split_manifest_id: str,
        frozen_manifest_sha256: str,
        tokenizer_revision: str,
    ) -> AutoInputs:
        del artifact_id, weights_digest, split_manifest_id, frozen_manifest_sha256
        del tokenizer_revision
        return AutoInputs(model=None, hardware=None, tokens=None)


NO_RECORDED_AUTO_INPUTS: Final = NoRecordedAutoInputs()


def hardware_facts_from_profile(
    profile: SupportedNvidiaProfile | BlockedEnvironment | None,
) -> HardwareFacts:
    """The qualified-device facts of a SUPPORTED profile; anything else is a typed refusal."""
    if profile is None:
        raise _fail("auto_hardware_profile_unavailable")
    if type(profile) is BlockedEnvironment:
        raise _fail("auto_hardware_profile_blocked")
    if type(profile) is not SupportedNvidiaProfile or not _same(profile.status, "SUPPORTED"):
        raise _fail("invalid_facts")
    qualified = set(profile.qualified_device_indices)
    devices = [g for g in profile.gpus if g.index in qualified]
    if not devices or len(devices) != len(qualified):
        raise _fail("auto_hardware_profile_blocked")
    memory = [g.memory_total_bytes for g in devices]
    if not all(_int_ok(m, 1) for m in memory) or type(profile.bf16_supported) is not bool:
        raise _fail("invalid_facts")
    return HardwareFacts(
        device_count=len(devices),
        min_device_memory_bytes=min(memory),
        bf16_supported=profile.bf16_supported,
        driver_version=str(profile.driver_version),
        cuda_version=str(profile.cuda_version),
    )


def _nearest_rank(sorted_values: list[int], percentile: int) -> int:
    n = len(sorted_values)
    rank = min(n, max(1, -(-percentile * n // 100)))
    return sorted_values[rank - 1]


def token_statistics_from_report(
    report: TokenizationAnalysisReport,
    *,
    frozen_manifest_sha256: str,
    tokenizer_revision: str,
) -> TokenStatistics:
    """Token statistics from a real FTF-0510 analysis of the train records. Only an analysis made
    with the exact selected tokenizer and template, with no issue and both pinned digests, counts;
    an alias-only or failed analysis is `auto_token_statistics_unavailable`."""
    conversations = report.conversations
    tok_sha, tpl_sha = report.tokenizer_json_sha256, report.chat_template_sha256
    if (
        not conversations
        or report.issues
        or any(c.exact is not True for c in conversations)
        or type(tok_sha) is not str
        or _SHA256.fullmatch(tok_sha) is None
        or type(tpl_sha) is not str
        or _SHA256.fullmatch(tpl_sha) is None
    ):
        raise _fail("auto_token_statistics_unavailable")
    totals = sorted(c.total_token_count for c in conversations)
    if not all(_int_ok(t, 1) for t in totals):
        raise _fail("invalid_facts")
    percentile = RULE_TABLE["sequence_length"]["percentile"]
    return TokenStatistics(
        frozen_manifest_sha256=frozen_manifest_sha256,
        tokenizer_revision=tokenizer_revision,
        tokenizer_json_sha256=tok_sha,
        chat_template_sha256=tpl_sha,
        record_count=len(totals),
        p95_tokens=_nearest_rank(totals, percentile),
        max_tokens=totals[-1],
        records_over=tuple(sum(1 for t in totals if t > b) for b in SEQUENCE_BUCKETS),
    )


def _check_model(model: ModelFacts | None, artifact_id: str, weights_digest: str) -> ModelFacts:
    if model is None:
        raise _fail("auto_model_facts_unavailable")
    ok = (
        type(model) is ModelFacts
        and type(model.model_family) is str
        and _int_ok(model.parameter_count, 1)
        and _int_ok(model.max_context_tokens, 1)
        and _str_tuple(model.method_support)
        and _str_tuple(model.quantization_support)
        and type(model.supports_gradient_checkpointing) is bool
    )
    if not ok:
        raise _fail("invalid_facts")
    if not _same(model.artifact_id, artifact_id) or not _same(model.weights_digest, weights_digest):
        raise _fail("auto_model_facts_unavailable")
    return model


def _check_tokens(
    tokens: TokenStatistics | None, frozen: str, revision: str, train_count: int
) -> TokenStatistics:
    if tokens is None:
        raise _fail("auto_token_statistics_unavailable")
    over = tokens.records_over if type(tokens) is TokenStatistics else None
    ok = (
        type(tokens) is TokenStatistics
        and _int_ok(tokens.record_count, 1)
        and _int_ok(tokens.p95_tokens, 1)
        and _int_ok(tokens.max_tokens, 1)
        and tokens.p95_tokens <= tokens.max_tokens
        and type(over) is tuple
        and len(over) == len(SEQUENCE_BUCKETS)
        and all(_int_ok(n, 0, tokens.record_count) for n in over)
        # a record is over a bucket exactly when the longest record is
        and all(
            (n > 0) == (tokens.max_tokens > b) for n, b in zip(over, SEQUENCE_BUCKETS, strict=True)
        )
        and all(a >= b for a, b in zip(over, over[1:], strict=False))
    )
    if not ok:
        raise _fail("invalid_facts")
    if (
        not _same(tokens.frozen_manifest_sha256, frozen)
        or not _same(tokens.tokenizer_revision, revision)
        or tokens.record_count != train_count
    ):
        raise _fail("auto_token_statistics_stale")
    return tokens


# ---------------------------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OomRetryStep:
    step: int
    rule: str
    micro_batch_size: int
    gradient_accumulation_steps: int
    gradient_checkpointing: bool


@dataclass(frozen=True)
class AutoResolution:
    """The engine's choice: the four engine-owned sections and the `auto_resolution` record."""

    sections: Mapping[str, Any]
    record: Mapping[str, Any]


def _round_up_bucket(tokens: int) -> int | None:
    return next((b for b in SEQUENCE_BUCKETS if b >= tokens), None)


def _peak_bytes(method: str, params: int, tokens_in_flight: int, checkpointing: bool) -> int:
    memory = RULE_TABLE["memory"]
    weights = params * memory["weight_bytes_per_param_x2"][method] // 2
    overhead = weights * memory["overhead_percent"] // 100
    per_token = memory["activation_bytes_per_token_per_billion"][
        "checkpointing" if checkpointing else "no_checkpointing"
    ]
    activations = per_token * params * tokens_in_flight // _BILLION
    return weights + overhead + activations


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def _explain(setting: str, value: Any, rule: str, **inputs: Any) -> dict[str, Any]:
    return {
        "setting": setting,
        "value": value,
        "rule": rule,
        "inputs": dict(sorted(inputs.items())),
    }


def _sequence_length(
    tokens: TokenStatistics, model: ModelFacts, fit_longest_policy: bool
) -> tuple[int, dict[str, Any]]:
    limit = model.max_context_tokens
    fitting = [b for b in SEQUENCE_BUCKETS if b <= limit]
    if not fitting:
        raise _fail("auto_sequence_length_unsupported")
    longest = _round_up_bucket(tokens.max_tokens)
    fit_longest = longest if longest is not None and longest <= limit else 0
    if fit_longest_policy:
        if fit_longest == 0:
            raise AutoConfigBlocked(
                "auto_sequence_length_decision_required",
                {
                    "selected_max_seq_length": 0,
                    "records_over": tokens.records_over[SEQUENCE_BUCKETS.index(fitting[-1])],
                    "max_tokens": tokens.max_tokens,
                    "model_max_context_tokens": limit,
                    "fit_longest_max_seq_length": 0,
                },
            )
        return fit_longest, _explain(
            "hyperparameters.max_seq_length",
            fit_longest,
            "sequence_length.fit_longest",
            max_tokens=tokens.max_tokens,
            model_max_context_tokens=limit,
        )
    # min(model_limit, round_up_supported_bucket(p95)), kept on a supported bucket: the largest
    # bucket within the model limit that does not exceed the p95 bucket (a p95 above every bucket
    # is capped by the largest one).
    cap = _round_up_bucket(tokens.p95_tokens) or SEQUENCE_BUCKETS[-1]
    selected = max(b for b in fitting if b <= cap)
    over = tokens.records_over[SEQUENCE_BUCKETS.index(selected)]
    if over > 0:
        raise AutoConfigBlocked(
            "auto_sequence_length_decision_required",
            {
                "selected_max_seq_length": selected,
                "records_over": over,
                "max_tokens": tokens.max_tokens,
                "model_max_context_tokens": limit,
                "fit_longest_max_seq_length": fit_longest,
            },
        )
    return selected, _explain(
        "hyperparameters.max_seq_length",
        selected,
        "sequence_length.p95_bucket",
        p95_tokens=tokens.p95_tokens,
        percentile=RULE_TABLE["sequence_length"]["percentile"],
        model_max_context_tokens=limit,
        records_over=over,
    )


def _choose_method(
    model: ModelFacts, hardware: HardwareFacts, seq: int, checkpointing: bool
) -> tuple[str, int, dict[str, Any]]:
    candidates = [m for m in ENABLED_METHODS if m in model.method_support]
    quant = RULE_TABLE["quantization"]
    candidates = [
        m for m in candidates if quant[m] == "none" or quant[m] in model.quantization_support
    ]
    if not candidates:
        raise _fail("auto_no_supported_method")
    usable = hardware.min_device_memory_bytes * RULE_TABLE["memory"]["usable_percent"] // 100
    comfortable = usable * RULE_TABLE["method"]["lora_comfortable_percent"] // 100
    params = model.parameter_count
    need = {m: _peak_bytes(m, params, seq, checkpointing) for m in candidates}
    if "lora" in need and need["lora"] <= comfortable:
        method, reason = "lora", "fits_comfortably"
    elif "qlora" in need and need["qlora"] <= usable:
        method, reason = "qlora", "memory_constrained"
    elif "lora" in need and need["lora"] <= usable:
        method, reason = "lora", "fits_without_qlora_support"
    else:
        raise AutoConfigBlocked(
            "auto_insufficient_gpu_memory",
            {"usable_bytes": usable, "required_bytes": min(need.values())},
        )
    return (
        method,
        usable,
        _explain(
            "method",
            method,
            "method.lora_comfortable_percent",
            reason=reason,
            candidates=list(candidates),
            parameter_count=params,
            usable_bytes=usable,
            required_bytes=need[method],
        ),
    )


def _oom_ladder(
    micro: int, accumulation: int, checkpointing: bool, supports: bool
) -> list[OomRetryStep]:
    steps: list[OomRetryStep] = []
    max_accumulation = LIMITS["gradient_accumulation_steps"][1]
    while len(steps) < RULE_TABLE["oom_retry"]["max_steps"]:
        if micro > 1 and accumulation * 2 <= max_accumulation:
            micro, accumulation = micro // 2, accumulation * 2
            rule = "oom_retry.halve_micro_batch"
        elif not checkpointing and supports:
            checkpointing, rule = True, "oom_retry.enable_gradient_checkpointing"
        else:
            break
        steps.append(OomRetryStep(len(steps) + 1, rule, micro, accumulation, checkpointing))
    return steps


def resolve_auto(
    inputs: AutoInputs,
    *,
    artifact_id: str,
    weights_digest: str,
    frozen_manifest_sha256: str,
    tokenizer_revision: str,
    train_count: int,
    sequence_length_policy: str,
) -> AutoResolution:
    """Apply `RULE_TABLE` to real inputs. Check order (fixed): model facts, model family,
    hardware, token statistics, dataset size, sequence length, method and memory."""
    fit_longest_policy = _FIT_LONGEST.get(sequence_length_policy)
    if type(inputs) is not AutoInputs or fit_longest_policy is None:
        raise _fail("invalid_facts")
    model = _check_model(inputs.model, artifact_id, weights_digest)
    family = model.model_family
    lr_table = RULE_TABLE["learning_rate"]["by_family"]
    modules_table = RULE_TABLE["target_modules"]["by_family"]
    if family not in lr_table or family not in modules_table:
        raise _fail("auto_model_family_unsupported")
    hardware = hardware_facts_from_profile(inputs.hardware)
    tokens = _check_tokens(inputs.tokens, frozen_manifest_sha256, tokenizer_revision, train_count)
    tiers = RULE_TABLE["epochs"]["tiers"]
    if train_count < tiers[0][0]:
        raise AutoConfigBlocked(
            "auto_dataset_too_small", {"train_count": train_count, "minimum": tiers[0][0]}
        )

    explanations: list[dict[str, Any]] = []
    seq, why = _sequence_length(tokens, model, fit_longest_policy)
    explanations.append(why)

    checkpointing = bool(
        model.supports_gradient_checkpointing
        and RULE_TABLE["gradient_checkpointing"]["when_supported"]
    )
    method, usable, why = _choose_method(model, hardware, seq, checkpointing)
    explanations.append(why)
    explanations.append(
        _explain(
            "hyperparameters.gradient_checkpointing",
            checkpointing,
            "gradient_checkpointing.when_supported",
            supports_gradient_checkpointing=model.supports_gradient_checkpointing,
        )
    )

    params = model.parameter_count
    micro = next(
        m
        for m in RULE_TABLE["batch"]["micro_batch_candidates"]
        if m == 1 or _peak_bytes(method, params, m * seq, checkpointing) <= usable
    )
    explanations.append(
        _explain(
            "hyperparameters.micro_batch_size",
            micro,
            "batch.micro_batch_candidates",
            max_seq_length=seq,
            usable_bytes=usable,
            required_bytes=_peak_bytes(method, params, micro * seq, checkpointing),
        )
    )
    target = RULE_TABLE["batch"]["target_effective_batch"]
    accumulation = max(1, _ceil_div(target, micro))
    explanations.append(
        _explain(
            "hyperparameters.gradient_accumulation_steps",
            accumulation,
            "batch.target_effective_batch",
            micro_batch_size=micro,
            target_effective_batch=target,
        )
    )

    dtype_rule = RULE_TABLE["precision"]
    dtype = (
        dtype_rule["preferred_dtype"] if hardware.bf16_supported else dtype_rule["fallback_dtype"]
    )
    explanations.append(
        _explain(
            "precision.compute_dtype",
            dtype,
            "precision.preferred_dtype" if hardware.bf16_supported else "precision.fallback_dtype",
            bf16_supported=hardware.bf16_supported,
        )
    )
    quantization = RULE_TABLE["quantization"][method]
    explanations.append(
        _explain("precision.quantization", quantization, "quantization." + method, method=method)
    )

    epochs = next(e for threshold, e in reversed(tiers) if train_count >= threshold)
    explanations.append(
        _explain("hyperparameters.epochs", epochs, "epochs.tiers", train_count=train_count)
    )
    learning_rate = lr_table[family]
    explanations.append(
        _explain(
            "hyperparameters.learning_rate",
            learning_rate,
            "learning_rate.by_family",
            model_family=family,
        )
    )
    optimizer = RULE_TABLE["optimizer"][method]
    explanations.append(
        _explain("hyperparameters.optimizer", optimizer, "optimizer." + method, method=method)
    )
    schedule = RULE_TABLE["schedule"]
    for key in ("scheduler", "warmup_ratio", "weight_decay", "max_grad_norm"):
        explanations.append(_explain("hyperparameters." + key, schedule[key], "schedule." + key))
    seed = RULE_TABLE["seed"]
    explanations.append(_explain("hyperparameters.seed", seed, "seed"))

    checkpoints = RULE_TABLE["checkpoints"]
    total_steps = _ceil_div(train_count, micro * accumulation) * epochs
    interval = min(
        LIMITS["checkpoint_interval_steps"][1],
        max(1, _ceil_div(total_steps, checkpoints["per_run"])),
    )
    explanations.append(
        _explain(
            "hyperparameters.checkpoint_interval_steps",
            interval,
            "checkpoints.per_run",
            total_steps=total_steps,
        )
    )
    explanations.append(
        _explain(
            "hyperparameters.max_checkpoints",
            checkpoints["max_checkpoints"],
            "checkpoints.max_checkpoints",
        )
    )
    adapter_rule = RULE_TABLE["adapter"]
    for key in ("lora_rank", "lora_alpha", "lora_dropout"):
        explanations.append(_explain("adapter." + key, adapter_rule[key], "adapter." + key))
    modules = list(modules_table[family])
    explanations.append(
        _explain("adapter.target_modules", modules, "target_modules.by_family", model_family=family)
    )

    ladder = _oom_ladder(micro, accumulation, checkpointing, model.supports_gradient_checkpointing)
    sections = {
        "method": method,
        "precision": {"compute_dtype": dtype, "quantization": quantization},
        "hyperparameters": {
            "learning_rate": learning_rate,
            "epochs": epochs,
            "warmup_ratio": schedule["warmup_ratio"],
            "scheduler": schedule["scheduler"],
            "optimizer": optimizer,
            "weight_decay": schedule["weight_decay"],
            "max_grad_norm": schedule["max_grad_norm"],
            "max_seq_length": seq,
            "micro_batch_size": micro,
            "gradient_accumulation_steps": accumulation,
            "gradient_checkpointing": checkpointing,
            "seed": seed,
            "checkpoint_interval_steps": interval,
            "max_checkpoints": checkpoints["max_checkpoints"],
        },
        "adapter": {
            "lora_rank": adapter_rule["lora_rank"],
            "lora_alpha": adapter_rule["lora_alpha"],
            "lora_dropout": adapter_rule["lora_dropout"],
            "target_modules": modules,
        },
    }
    recorded_inputs = {
        "model": {
            "artifact_id": model.artifact_id,
            "weights_digest": model.weights_digest,
            "model_family": family,
            "parameter_count": params,
            "max_context_tokens": model.max_context_tokens,
            "method_support": sorted(model.method_support),
            "quantization_support": sorted(model.quantization_support),
            "supports_gradient_checkpointing": model.supports_gradient_checkpointing,
        },
        "hardware": {
            "device_count": hardware.device_count,
            "min_device_memory_bytes": hardware.min_device_memory_bytes,
            "bf16_supported": hardware.bf16_supported,
            "driver_version": hardware.driver_version,
            "cuda_version": hardware.cuda_version,
        },
        "tokens": {
            "frozen_manifest_sha256": tokens.frozen_manifest_sha256,
            "tokenizer_revision": tokens.tokenizer_revision,
            "tokenizer_json_sha256": tokens.tokenizer_json_sha256,
            "chat_template_sha256": tokens.chat_template_sha256,
            "record_count": tokens.record_count,
            "p95_tokens": tokens.p95_tokens,
            "max_tokens": tokens.max_tokens,
            "records_over": list(tokens.records_over),
        },
        "train_count": train_count,
        "sequence_length_policy": sequence_length_policy,
    }
    record = {
        "rule_set_version": RULE_SET_VERSION,
        "inputs": recorded_inputs,
        "inputs_sha256": _digest({"rule_set_version": RULE_SET_VERSION, **recorded_inputs}),
        "settings": sorted(explanations, key=lambda e: e["setting"]),
        "oom_retry_plan": [
            {
                "step": s.step,
                "rule": s.rule,
                "micro_batch_size": s.micro_batch_size,
                "gradient_accumulation_steps": s.gradient_accumulation_steps,
                "gradient_checkpointing": s.gradient_checkpointing,
            }
            for s in ladder
        ],
    }
    return AutoResolution(sections=_freeze(sections), record=_freeze(record))


def _digest(value: Any) -> str:
    text = json.dumps(_thaw(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


# ---------------------------------------------------------------------------------------------
# The AUTO request and its resolution through the FTF-0701 resolver
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoTrainingConfigRequest:
    """A shape-valid AUTO request: the user-owned sections, no engine-owned one."""

    doc: Mapping[str, Any]


def is_auto_request(body: object) -> bool:
    """An AUTO request names mode `auto` and carries none of the engine-owned sections."""
    return (
        type(body) is dict
        and all(type(k) is str for k in body)
        and _same(body.get("mode"), "auto")
        and not body.keys() & set(ENGINE_OWNED_KEYS)
    )


def _schema_probe() -> dict[str, Any]:
    """Engine-owned sections at the schema's own lower bounds and first enum members. Used ONLY
    so the user-owned sections and the server facts are judged by the one FTF-0701 parser and
    resolver, in their fixed order, before the rules run; never stored, never returned (the
    second pass replaces every value with the engine's)."""
    low = {name: bounds[0] for name, bounds in LIMITS.items() if type(bounds) is tuple}
    return {
        "method": ENABLED_METHODS[0],
        "precision": {"compute_dtype": COMPUTE_DTYPES[0], "quantization": QUANTIZATIONS[0]},
        "hyperparameters": {
            "learning_rate": low["learning_rate"],
            "epochs": low["epochs"],
            "warmup_ratio": low["warmup_ratio"],
            "scheduler": SCHEDULERS[0],
            "optimizer": OPTIMIZERS[0],
            "weight_decay": low["weight_decay"],
            "max_grad_norm": LIMITS["max_grad_norm_exclusive_min"][1],
            "max_seq_length": SEQUENCE_BUCKETS[0],
            "micro_batch_size": low["micro_batch_size"],
            "gradient_accumulation_steps": low["gradient_accumulation_steps"],
            "gradient_checkpointing": False,
            "checkpoint_interval_steps": low["checkpoint_interval_steps"],
            "max_checkpoints": low["max_checkpoints"],
        },
        "adapter": {
            "lora_rank": low["lora_rank"],
            "lora_alpha": low["lora_alpha"],
            "lora_dropout": low["lora_dropout"],
            "target_modules": list(TOP_KEYS[:1]),  # any valid identifier
        },
    }


def _advanced_body(user: Mapping[str, Any], engine: Mapping[str, Any]) -> dict[str, Any]:
    body = {k: _thaw(user[k]) for k in USER_KEYS}
    body.update({"mode": "advanced", "auto_rule_version": None})
    body.update({k: _thaw(engine[k]) for k in ENGINE_OWNED_KEYS})
    return body


def parse_auto_training_config_request(body: object) -> AutoTrainingConfigRequest:
    """Shape of an AUTO request (400s only): exact keys, mode `auto`, a rule-version string, a
    sequence-length policy, then every user-owned section through the FTF-0701 parser."""
    top = _exact_keys(body, AUTO_TOP_KEYS)
    rule = top["auto_rule_version"]
    if (
        not _same(top["mode"], "auto")
        or type(rule) is not str
        or _AUTO_RULE.fullmatch(rule) is None
    ):
        raise _fail("invalid_mode")
    policy = top["sequence_length_policy"]
    if type(policy) is not str or policy not in SEQUENCE_LENGTH_POLICIES:
        raise _fail("invalid_body")
    parsed = parse_training_config_request(_advanced_body(top, _schema_probe())).doc
    doc = {k: _thaw(parsed[k]) for k in USER_KEYS}
    doc.update({"mode": "auto", "auto_rule_version": rule, "sequence_length_policy": policy})
    return AutoTrainingConfigRequest(doc=_freeze(doc))


def resolve_auto_training_config(
    request: AutoTrainingConfigRequest, facts: TrainingConfigFacts, provider: AutoInputsProvider
) -> ResolvedTrainingConfig:
    """Resolve an AUTO request. Order (fixed): request shape; known rule-set version; every
    FTF-0701 role and fact check; only then the provider is asked for the AUTO inputs of the
    verified artifact and manifest; the rules; the FTF-0701 resolver again on the chosen values.
    The stored document is mode `auto` with the `auto_resolution` record, hashed as a whole."""
    try:
        doc = parse_auto_training_config_request(_thaw(request.doc)).doc
    except TrainingConfigError:
        raise
    except Exception:  # noqa: BLE001  # not a request object, or a hostile/cyclic doc
        raise _fail("invalid_body") from None
    if not _same(doc["auto_rule_version"], RULE_SET_VERSION):
        raise _fail("auto_rule_version_unknown")
    # Roles and facts, judged by the FTF-0701 resolver before any rule runs.
    resolve_training_config(
        TrainingConfigRequest(doc=_freeze(_advanced_body(doc, _schema_probe()))), facts
    )
    art, split = facts.artifact, facts.split
    inputs = provider.auto_inputs(
        artifact_id=art.artifact_id,
        weights_digest=art.weights_digest,
        split_manifest_id=split.manifest_id,
        frozen_manifest_sha256=split.frozen_sha256,
        tokenizer_revision=art.base_revision,
    )
    resolution = resolve_auto(
        inputs,
        artifact_id=art.artifact_id,
        weights_digest=art.weights_digest,
        frozen_manifest_sha256=split.frozen_sha256,
        tokenizer_revision=art.base_revision,
        train_count=split.train_count,
        sequence_length_policy=doc["sequence_length_policy"],
    )
    chosen = parse_training_config_request(_advanced_body(doc, resolution.sections))
    resolved = resolve_training_config(chosen, facts)
    final = {
        **_thaw(resolved.doc),
        "mode": "auto",
        "auto_rule_version": RULE_SET_VERSION,
        "auto_resolution": _thaw(resolution.record),
    }
    frozen = _freeze(final)
    return ResolvedTrainingConfig(doc=frozen, config_sha256=compute_config_sha256(frozen))


# ---------------------------------------------------------------------------------------------
# Out-of-memory retry (by rule, recorded, never data or sequence length)
# ---------------------------------------------------------------------------------------------


def apply_oom_retry(
    doc: Mapping[str, Any], failed_attempts: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The hyperparameters for the next attempt after `failed_attempts` out-of-memory failures,
    and the step record to show, taken from the ladder stored in the resolved AUTO document.
    Only micro batch, gradient accumulation and gradient checkpointing change; an exhausted ladder
    is `auto_oom_retry_exhausted` (the run fails visibly, it is never shrunk further)."""
    if not _int_ok(failed_attempts, 1):
        raise _fail("invalid_body")
    record = doc.get("auto_resolution") if isinstance(doc, Mapping) else None
    if not isinstance(record, Mapping) or not _same(doc.get("mode"), "auto"):
        raise _fail("auto_rule_version_unknown")
    plan = record["oom_retry_plan"]
    if failed_attempts > len(plan):
        raise _fail("auto_oom_retry_exhausted")
    step = plan[failed_attempts - 1]
    hyper = dict(_thaw(doc["hyperparameters"]))
    for key in ("micro_batch_size", "gradient_accumulation_steps", "gradient_checkpointing"):
        hyper[key] = step[key]
    return hyper, dict(_thaw(step))
