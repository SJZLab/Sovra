"""AUTO configuration rule table, version `auto_rules.v1` (FTF-0702;
FINE_TUNING_FACTORY_RELEASE_1.md Sections 14.1, 15.1-15.5).

This is the ONE place a training setting gets a default value. Section 14.1: "AUTO values must be
derived from a versioned rule engine, not magic constants scattered through code." The engine
(`workers/training/auto_config_rule_engine.py`) reads every value it chooses from `RULE_TABLE`, and
the schema's ADVANCED seed default (`training_config_schema.DEFAULT_SEED`) is this table's `seed`.
`tests/tasks/test_ftf_0702.py` fails if a training setting is given a literal default anywhere
else in the training code, and perturbs every entry here to prove the engine output follows it.

Pure data, stdlib only, immutable. Changing any value is a new rule-set version: the version string
is stored with every AUTO-resolved config together with a digest of the inputs, so an old config
always names the rules that produced it.

Section 15 numbers are copied as written: sequence buckets (the schema's `SEQUENCE_BUCKETS`), the
p95 rule, the epoch tiers (200-999: 4, 1,000-9,999: 3, >=10,000: 2), seed 3407, learning rate per
model family. The memory model (bytes per parameter, activation bytes per token, headroom) is this
version's own explicit, disclosed heuristic: it is what decides LoRA vs QLoRA "when VRAM is
constrained" (Section 15.1) and the micro batch, and it is versioned like every other rule.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

__all__ = ["RULE_SET_VERSION", "RULE_TABLE"]

RULE_SET_VERSION: Final = "auto_rules.v1"


def _frozen(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({k: _frozen(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_frozen(v) for v in value)
    return value


_LLAMA_STYLE_MODULES: Final = [
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
]

RULE_TABLE: Final[Mapping[str, Any]] = _frozen(
    {
        "version": RULE_SET_VERSION,
        # 15.1 method preference. Only methods the schema enables are ever candidates.
        # 15.1 LoRA "fits comfortably" when its peak estimate uses at most this share of usable
        # memory; otherwise QLoRA when it fits. Only methods the schema enables are candidates.
        "method": {"lora_comfortable_percent": 70},
        # Memory model, integer bytes. Weight bytes = parameters * numerator / 2.
        "memory": {
            "weight_bytes_per_param_x2": {"lora": 4, "qlora": 1},
            # adapter weights, gradients and optimizer state, as a share of weight bytes
            "overhead_percent": 20,
            # activation bytes per token per billion parameters
            "activation_bytes_per_token_per_billion": {
                "checkpointing": 98304,
                "no_checkpointing": 655360,
            },
            # share of the smallest qualified device's total memory the job may plan to use
            "usable_percent": 90,
        },
        # 15.2 sequence length: min(model limit, round_up_supported_bucket(p95)).
        "sequence_length": {"percentile": 95},
        # 15.3 epochs by number of accepted train records; fewer than the first tier is refused.
        "epochs": {"tiers": [[200, 4], [1000, 3], [10000, 2]]},
        # 15.4 adapter-tuning learning rate per model family (exact lower-case family name).
        "learning_rate": {
            "by_family": {
                "llama": "0.0002",
                "mistral": "0.0002",
                "qwen2": "0.0002",
                "gemma": "0.0001",
            }
        },
        "target_modules": {
            "by_family": {
                "llama": _LLAMA_STYLE_MODULES,
                "mistral": _LLAMA_STYLE_MODULES,
                "qwen2": _LLAMA_STYLE_MODULES,
                "gemma": _LLAMA_STYLE_MODULES,
            }
        },
        # 15.5
        "seed": 3407,
        "adapter": {"lora_rank": 16, "lora_alpha": 32, "lora_dropout": "0.05"},
        "precision": {"preferred_dtype": "bf16", "fallback_dtype": "fp16"},
        "quantization": {"lora": "none", "qlora": "nf4"},
        "optimizer": {"lora": "adamw_torch", "qlora": "paged_adamw_8bit"},
        "schedule": {
            "scheduler": "cosine",
            "warmup_ratio": "0.03",
            "weight_decay": "0",
            "max_grad_norm": "1",
        },
        "batch": {
            "micro_batch_candidates": [16, 8, 4, 2, 1],
            "target_effective_batch": 16,
        },
        "gradient_checkpointing": {"when_supported": True},
        "checkpoints": {"per_run": 10, "max_checkpoints": 3},
        # Out-of-memory retry ladder (Section 68.3: "Retry an OOM at most twice"). Allowed actions
        # only: halve the micro batch while doubling gradient accumulation (same effective batch),
        # then enable gradient checkpointing. Never the sequence length, never the data.
        "oom_retry": {"max_steps": 2},
    }
)
