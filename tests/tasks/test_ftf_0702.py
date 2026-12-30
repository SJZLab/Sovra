#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,unused-ignore"
# ruff: noqa: E501  -- fault patches quote production source lines verbatim
"""FTF-0702 -- AUTO config rule engine: negative-test proof.

Acceptance: "Deterministic versioned AUTO rules use actual model/hardware/tokens and show resolved
settings." Negative: "No scattered silent defaults, unsupported method recommendation or unapproved
data truncation during OOM retry."

Parts (criterion ids in brackets):

R  rules [FTF-0702-R]: each input moves the output the way Section 15 says (p95 bucket and model
   limit, LoRA vs QLoRA by memory, micro batch / accumulation, bf16 vs fp16, epoch tiers, learning
   rate and target modules per family, checkpoint cadence, seed 3407); every resolved setting has
   exactly one explanation naming a rule of the table and the value it chose.
D  determinism and versioning [FTF-0702-D]: the same inputs give byte-identical output across
   calls and PYTHONHASHSEED values; the rule-set version and the sha256 of the inputs are stored;
   any single input change changes the digest; an unknown rule version is refused.
B  blocked, never guessed [FTF-0702-B] (Law 17): missing model facts, hardware profile or token
   statistics, a stale binding, an unsupported family, too small a dataset, too little memory --
   each a typed refusal with no config. The REAL FTF-0705 validator on this GPU-less machine gives
   BLOCKED, and AUTO refuses `auto_hardware_profile_blocked`.
T  tokens [FTF-0702-T]: token statistics come from a REAL FTF-0510 analysis (a real fast tokenizer
   and chat template) of the train records; an alias-only analysis is refused.
N1 no scattered defaults [FTF-0702-N1]: an AST scan of every training module finds no literal
   default for a training setting outside the rule table; every leaf of the rule table, perturbed,
   changes the engine's output in some scenario (so nothing is hard-coded beside it, and nothing
   in the table is dead).
N2 no unsupported method [FTF-0702-N2]: `full_sft` / `seq_cls_lora` are never recommended, even
   when the model "supports" them; an AUTO request cannot name a method.
N3 no unapproved truncation [FTF-0702-N3]: records over the p95 bucket refuse with the truncation
   impact; `fit_longest` only lengthens; the OOM ladder only halves the micro batch while doubling
   accumulation (same effective batch) or enables checkpointing, never the sequence length or the
   data; every step is in the stored, shown plan; an exhausted ladder is refused.
A  API [FTF-0702-A]: through the real FTF-0701 router and store, an AUTO request returns 201 with
   the resolved config, the per-setting explanations, the rule-set version, the inputs digest and
   the OOM plan, before anything runs; GET returns the same document; with the production default
   provider AUTO is a typed 409; fact refusals keep their FTF-0701 precedence.
W  wiring [FTF-0702-W]: `resolve_auto_training_config` has a non-test caller on the live path.
F  fault injection [FTF-0702-F]: module copies with each protection removed are run through the
   same predicates, and each turns RED.

Hardware inputs are typed fixtures carrying real device values (memory sizes as nvidia-smi reports
them for A100 80GB, L4, T4 and smaller cards): test data for the pure engine, never a simulated GPU
in the product path. Run directly: python3 tests/tasks/test_ftf_0702.py (exit 0 = all pass).
"""

from __future__ import annotations

import ast
import contextlib
import copy
import functools
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import sqlalchemy  # noqa: E402
import sqlalchemy.pool  # noqa: E402
import test_ftf_0701_p2 as p2  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from tokenizers import Tokenizer, models, pre_tokenizers, processors, trainers  # noqa: E402
from workers.data.tokenization_analysis import (  # noqa: E402
    ApproximateAliasTokenizer,
    ChatTemplateFastTokenizer,
    analyze_tokenization,
)
from workers.training import auto_config_rule_engine as engine  # noqa: E402
from workers.training import auto_config_rule_table as table  # noqa: E402
from workers.training import training_config_schema as schema  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    BlockedEnvironment,
    EnvironmentRequirements,
    GpuDevice,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.training import auto_inputs_store as inputs_store  # noqa: E402
from app.training import training_experiment_routes as routes  # noqa: E402
from app.training import training_experiment_store as store  # noqa: E402

CID = "FTF-0702"
FAILURES: list[str] = []
CHECKS = [0]
ENGINE_PATH = ROOT / "workers" / "training" / "auto_config_rule_engine.py"
TABLE_PATH = ROOT / "workers" / "training" / "auto_config_rule_table.py"
SCHEMA_PATH = ROOT / "workers" / "training" / "training_config_schema.py"
STORE_PATH = ROOT / "apps" / "api" / "app" / "training" / "training_experiment_store.py"
MIB = 1024 * 1024


QUIET = [False]


def check(criterion: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"[{criterion}] {description}")
        if not QUIET[0]:
            print(f"FAIL [{criterion}] {description}")


def load_copy(path: Path, name: str, patches: list[tuple[str, str]]) -> ModuleType:
    """A module copy with each `old` replaced (exactly once) by `new`."""
    source = path.read_text(encoding="utf-8")
    for old, new in patches:
        if source.count(old) != 1:
            raise AssertionError(f"patch text occurs {source.count(old)} times: {old!r}")
        source = source.replace(old, new)
    tmp = Path(tempfile.mkdtemp(prefix="ftf0702_")) / f"{name}.py"
    tmp.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, tmp)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    if path == ENGINE_PATH:
        # Share the input/output types, so fixtures built with the real classes are the copy's.
        for shared in (
            "ModelFacts",
            "HardwareFacts",
            "TokenStatistics",
            "AutoInputs",
            "AutoConfigBlocked",
        ):
            setattr(mod, shared, getattr(engine, shared))
    return mod


# ---------------------------------------------------------------------------------------------
# Fixtures (typed test data)
# ---------------------------------------------------------------------------------------------

ARTIFACT = "11111111-0000-4000-8000-000000000001"
WEIGHTS = "ab" * 32
FROZEN = "f" * 64
REVISION = "rev1"
TOK_SHA, TPL_SHA = "c" * 64, "d" * 64
PARAMS_7B = 6_738_415_616


def gpu(memory_mib: int, cc: tuple[int, int] = (8, 0), index: int = 0) -> GpuDevice:
    return GpuDevice(
        index=index,
        name="NVIDIA test device",
        uuid=f"GPU-{index:08d}-0000-0000-0000-000000000000",
        driver_version="550.54.15",
        memory_total_bytes=memory_mib * MIB,
        memory_free_bytes=memory_mib * MIB,
        compute_capability=cc,
    )


def profile(
    memory_mib: int, *, bf16: bool = True, devices: tuple[GpuDevice, ...] | None = None
) -> SupportedNvidiaProfile:
    gpus = devices if devices is not None else (gpu(memory_mib),)
    return SupportedNvidiaProfile(
        status="SUPPORTED",
        host_profile="linux",
        in_container=True,
        driver_version="550.54.15",
        cuda_version="12.4",
        torch_version="2.4.0",
        gpus=gpus,
        qualified_device_indices=tuple(g.index for g in gpus),
        bf16_supported=bf16,
        storage_path="/srv/sovra",
        storage_free_bytes=500 * 1024 * MIB,
        object_store_bucket="sovra-artifacts",
        probes=(),
    )


A100_80GB = profile(81920)
L4_24GB = profile(23034)
T4_16GB = profile(15360, bf16=False)
GPU_8GB = profile(8192)
GPU_6GB = profile(6144)
GPU_4GB = profile(4096)


def model(**over: Any) -> engine.ModelFacts:
    values: dict[str, Any] = {
        "artifact_id": ARTIFACT,
        "weights_digest": WEIGHTS,
        "model_family": "llama",
        "parameter_count": PARAMS_7B,
        "max_context_tokens": 4096,
        "method_support": ("lora", "qlora"),
        "quantization_support": ("nf4",),
        "supports_gradient_checkpointing": True,
    }
    values.update(over)
    return engine.ModelFacts(**values)


def nearest_rank(sorted_values: list[int], percentile: int) -> int:
    n = len(sorted_values)
    return sorted_values[min(n, max(1, -(-percentile * n // 100))) - 1]


def tokens_for(lengths: list[int], **over: Any) -> engine.TokenStatistics:
    """Statistics computed here independently of the engine."""
    ordered = sorted(lengths)
    values: dict[str, Any] = {
        "frozen_manifest_sha256": FROZEN,
        "tokenizer_revision": REVISION,
        "tokenizer_json_sha256": TOK_SHA,
        "chat_template_sha256": TPL_SHA,
        "record_count": len(ordered),
        "p95_tokens": nearest_rank(ordered, 95),
        "max_tokens": ordered[-1],
        "records_over": tuple(sum(1 for t in ordered if t > b) for b in schema.SEQUENCE_BUCKETS),
    }
    values.update(over)
    return engine.TokenStatistics(**values)


def lengths(count: int, top: int = 1900) -> list[int]:
    """`count` record lengths, every one <= `top`, p95 in (1024, 2048]."""
    return [100 + (i * 37) % 900 for i in range(count - count // 10)] + [top] * (count // 10)


def inputs(
    hw: Any = A100_80GB, m: Any = None, t: Any = None, count: int = 1200
) -> engine.AutoInputs:
    return engine.AutoInputs(
        model=model() if m is None else m,
        hardware=hw,
        tokens=tokens_for(lengths(count)) if t is None else t,
    )


def run(
    ai: engine.AutoInputs, *, count: int = 1200, policy: str = "p95_bucket", mod: Any = engine
) -> Any:
    return mod.resolve_auto(
        ai,
        artifact_id=ARTIFACT,
        weights_digest=WEIGHTS,
        frozen_manifest_sha256=FROZEN,
        tokenizer_revision=REVISION,
        train_count=count,
        sequence_length_policy=policy,
    )


def outcome(fn: Callable[[], Any]) -> Any:
    """A comparable outcome: the canonical resolution, or the refusal code (and impact)."""
    try:
        res = fn()
    except schema.TrainingConfigError as exc:
        return ("refused", exc.code, dict(getattr(exc, "impact", {}) or {}))
    except Exception as exc:  # noqa: BLE001
        return ("raised", type(exc).__name__)
    return (
        "resolved",
        schema.canonical_config_json({"sections": res.sections, "record": res.record}),
    )


def code(fn: Callable[[], Any]) -> str | None:
    out = outcome(fn)
    return out[1] if out[0] != "resolved" else None


def hyper(res: Any) -> dict[str, Any]:
    return dict(res.sections["hyperparameters"])


# ---------------------------------------------------------------------------------------------
# R: the rules use the actual inputs
# ---------------------------------------------------------------------------------------------


def rules_suite(mod: Any = engine) -> None:
    res = run(inputs(), mod=mod)
    h = hyper(res)
    check(
        "FTF-0702-R",
        "A100 80GB, 7B llama: LoRA (fits comfortably)",
        res.sections["method"] == "lora",
    )
    check(
        "FTF-0702-R",
        "A100: bf16, no quantization, adamw_torch",
        dict(res.sections["precision"]) == {"compute_dtype": "bf16", "quantization": "none"}
        and h["optimizer"] == "adamw_torch",
    )
    check(
        "FTF-0702-R",
        "A100: micro batch 16, accumulation 1",
        (h["micro_batch_size"], h["gradient_accumulation_steps"]) == (16, 1),
    )
    check("FTF-0702-R", "p95 1900 -> bucket 2048", h["max_seq_length"] == 2048)
    check("FTF-0702-R", "1200 records -> 3 epochs", h["epochs"] == 3)
    check("FTF-0702-R", "llama learning rate 0.0002", h["learning_rate"] == "0.0002")
    check("FTF-0702-R", "seed 3407", h["seed"] == 3407 and schema.DEFAULT_SEED == 3407)
    check(
        "FTF-0702-R",
        "checkpoint interval = ceil(ceil(1200/16)*3/10) = 23, keep 3",
        (h["checkpoint_interval_steps"], h["max_checkpoints"]) == (23, 3),
    )
    check(
        "FTF-0702-R",
        "schedule: cosine, warmup 0.03, weight decay 0, grad norm 1, checkpointing on",
        (h["scheduler"], h["warmup_ratio"], h["weight_decay"], h["max_grad_norm"])
        == ("cosine", "0.03", "0", "1")
        and h["gradient_checkpointing"] is True,
    )
    check(
        "FTF-0702-R",
        "adapter: rank 16, alpha 32, dropout 0.05, the seven llama projections",
        dict(res.sections["adapter"])
        == {
            "lora_rank": 16,
            "lora_alpha": 32,
            "lora_dropout": "0.05",
            "target_modules": (
                "q_proj",
                "k_proj",
                "v_proj",
                "o_proj",
                "gate_proj",
                "up_proj",
                "down_proj",
            ),
        },
    )
    # hardware moves the method, precision and batch
    l4 = run(inputs(L4_24GB), mod=mod)
    check(
        "FTF-0702-R",
        "L4 24GB: QLoRA nf4 paged_adamw_8bit, micro 8 x accumulation 2",
        l4.sections["method"] == "qlora"
        and l4.sections["precision"]["quantization"] == "nf4"
        and hyper(l4)["optimizer"] == "paged_adamw_8bit"
        and (hyper(l4)["micro_batch_size"], hyper(l4)["gradient_accumulation_steps"]) == (8, 2),
    )
    t4 = run(inputs(T4_16GB), mod=mod)
    check(
        "FTF-0702-R",
        "T4 16GB without bf16: QLoRA, fp16, micro 4 x accumulation 4",
        t4.sections["method"] == "qlora"
        and t4.sections["precision"]["compute_dtype"] == "fp16"
        and (hyper(t4)["micro_batch_size"], hyper(t4)["gradient_accumulation_steps"]) == (4, 4),
    )
    small = run(inputs(GPU_6GB), mod=mod)
    check(
        "FTF-0702-R",
        "6GB: QLoRA micro 1 x accumulation 16",
        (hyper(small)["micro_batch_size"], hyper(small)["gradient_accumulation_steps"]) == (1, 16),
    )
    two = profile(0, devices=(gpu(81920, index=0), gpu(23034, index=1)))
    check(
        "FTF-0702-R",
        "two qualified devices: the smallest one's memory is the budget",
        run(inputs(two), mod=mod).sections["method"] == "qlora",
    )
    # model facts move it
    check(
        "FTF-0702-R",
        "a 1B model on an L4 fits comfortably: LoRA",
        run(inputs(L4_24GB, model(parameter_count=1_100_000_000)), mod=mod).sections["method"]
        == "lora",
    )
    check(
        "FTF-0702-R",
        "a model without QLoRA support that fits L4 only uncomfortably: LoRA",
        run(inputs(L4_24GB, model(method_support=("lora",))), mod=mod).sections["method"] == "lora",
    )
    check(
        "FTF-0702-R",
        "qlora without nf4 support is not a candidate",
        code(lambda: run(inputs(GPU_8GB, model(quantization_support=())), mod=mod))
        == "auto_insufficient_gpu_memory",
    )
    capped = run(inputs(m=model(max_context_tokens=2048)), mod=mod)
    check("FTF-0702-R", "model limit 2048 keeps 2048", hyper(capped)["max_seq_length"] == 2048)
    short = run(inputs(t=tokens_for([300] * 1200)), mod=mod)
    check("FTF-0702-R", "p95 300 -> bucket 1024", hyper(short)["max_seq_length"] == 1024)
    for fam, lr in (("mistral", "0.0002"), ("qwen2", "0.0002"), ("gemma", "0.0001")):
        check(
            "FTF-0702-R",
            f"{fam} learning rate {lr}",
            hyper(run(inputs(m=model(model_family=fam)), mod=mod))["learning_rate"] == lr,
        )
    no_gc = run(inputs(m=model(supports_gradient_checkpointing=False)), mod=mod)
    check(
        "FTF-0702-R",
        "no checkpointing support -> off",
        hyper(no_gc)["gradient_checkpointing"] is False,
    )
    for count, epochs in ((200, 4), (999, 4), (1000, 3), (9999, 3), (10000, 2), (40000, 2)):
        got = hyper(run(inputs(t=tokens_for(lengths(count))), count=count, mod=mod))["epochs"]
        check("FTF-0702-R", f"{count} records -> {epochs} epochs", got == epochs)
    # explanations: one per setting, value equal, rule of the table
    settings = {e["setting"]: e for e in res.record["settings"]}
    flat: dict[str, Any] = {"method": res.sections["method"]}
    for section in ("precision", "hyperparameters", "adapter"):
        for key, value in res.sections[section].items():
            flat[f"{section}.{key}"] = value
    check(
        "FTF-0702-R",
        "one explanation per resolved setting",
        set(settings) == set(flat) and len(settings) == len(res.record["settings"]),
    )
    check(
        "FTF-0702-R",
        "each explanation shows the chosen value",
        all(settings[k]["value"] == v for k, v in flat.items()),
    )
    check(
        "FTF-0702-R",
        "each explanation names a rule of the versioned table",
        all(e["rule"].split(".")[0] in table.RULE_TABLE for e in res.record["settings"]),
    )
    check(
        "FTF-0702-R",
        "the method explanation shows the memory it compared",
        settings["method"]["inputs"]["reason"] == "fits_comfortably"
        and settings["method"]["inputs"]["required_bytes"]
        < settings["method"]["inputs"]["usable_bytes"],
    )


# ---------------------------------------------------------------------------------------------
# D: determinism and versioning
# ---------------------------------------------------------------------------------------------

_HASHSEED_SCRIPT = (
    "import sys;sys.path.insert(0,sys.argv[1]);sys.path.insert(0,sys.argv[1]+'/apps/api');"
    "sys.path.insert(0,sys.argv[1]+'/tests/tasks');"
    "import os;os.environ['FTF_0702_NO_MAIN']='1';"
    "import test_ftf_0702 as t;"
    "print(t.outcome(lambda: t.run(t.inputs(t.L4_24GB)))[1])"
)


def determinism_suite() -> None:
    a = outcome(lambda: run(inputs()))
    b = outcome(lambda: run(inputs()))
    check("FTF-0702-D", "same inputs, byte-identical output", a == b and a[0] == "resolved")
    seen = set()
    for seed in ("0", "1", "4242"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "FTF_0702_NO_MAIN": "1"}
        out = subprocess.run(
            [sys.executable, "-c", _HASHSEED_SCRIPT, str(ROOT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        seen.add(out.stdout.strip() if out.returncode == 0 else f"rc={out.returncode}")
    check(
        "FTF-0702-D",
        "identical across PYTHONHASHSEED 0/1/4242",
        len(seen) == 1 and seen.pop().startswith("{"),
    )
    res = run(inputs())
    rec = res.record
    expected = hashlib.sha256(
        schema.canonical_config_json(
            {"rule_set_version": "auto_rules.v1", **rec["inputs"]}
        ).encode()
    ).hexdigest()
    check(
        "FTF-0702-D",
        "rule-set version stored",
        rec["rule_set_version"] == "auto_rules.v1" == table.RULE_TABLE["version"],
    )
    check(
        "FTF-0702-D",
        "inputs_sha256 is the sha256 of version + inputs",
        rec["inputs_sha256"] == expected,
    )
    variants = {
        "parameter count": inputs(m=model(parameter_count=PARAMS_7B + 1)),
        "context limit": inputs(m=model(max_context_tokens=8192)),
        "family": inputs(m=model(model_family="mistral")),
        "device memory": inputs(profile(81921)),
        "driver": inputs(
            SupportedNvidiaProfile(**{**A100_80GB.__dict__, "driver_version": "550.54.16"})
        ),
        "p95": inputs(t=tokens_for(lengths(1200), p95_tokens=1899)),
        "tokenizer digest": inputs(t=tokens_for(lengths(1200), tokenizer_json_sha256="e" * 64)),
    }
    for label, ai in variants.items():
        check(
            "FTF-0702-D",
            f"changing {label} changes inputs_sha256",
            run(ai).record["inputs_sha256"] != rec["inputs_sha256"],
        )
    check(
        "FTF-0702-D",
        "the policy is an input",
        run(inputs(), policy="fit_longest").record["inputs_sha256"] != rec["inputs_sha256"],
    )


# ---------------------------------------------------------------------------------------------
# B: blocked, never guessed (Law 17)
# ---------------------------------------------------------------------------------------------


def blocked_suite(mod: Any = engine) -> None:
    cases = {
        "no model facts": (
            engine.AutoInputs(None, A100_80GB, tokens_for(lengths(1200))),
            1200,
            "auto_model_facts_unavailable",
        ),
        "model facts of another artifact": (
            inputs(m=model(artifact_id="2" * 8 + ARTIFACT[8:])),
            1200,
            "auto_model_facts_unavailable",
        ),
        "model facts of other weights": (
            inputs(m=model(weights_digest="cd" * 32)),
            1200,
            "auto_model_facts_unavailable",
        ),
        "family outside the rules": (
            inputs(m=model(model_family="falcon")),
            1200,
            "auto_model_family_unsupported",
        ),
        "no hardware profile": (
            engine.AutoInputs(model(), None, tokens_for(lengths(1200))),
            1200,
            "auto_hardware_profile_unavailable",
        ),
        "no token statistics": (
            engine.AutoInputs(model(), A100_80GB, None),
            1200,
            "auto_token_statistics_unavailable",
        ),
        "tokens of another manifest": (
            inputs(t=tokens_for(lengths(1200), frozen_manifest_sha256="0" * 64)),
            1200,
            "auto_token_statistics_stale",
        ),
        "tokens of another tokenizer revision": (
            inputs(t=tokens_for(lengths(1200), tokenizer_revision="rev2")),
            1200,
            "auto_token_statistics_stale",
        ),
        "tokens of another record count": (inputs(), 1201, "auto_token_statistics_stale"),
        "199 records": (inputs(t=tokens_for(lengths(199))), 199, "auto_dataset_too_small"),
        "4GB device": (inputs(GPU_4GB), 1200, "auto_insufficient_gpu_memory"),
        "model limit under every bucket": (
            inputs(m=model(max_context_tokens=512)),
            1200,
            "auto_sequence_length_unsupported",
        ),
        "inconsistent statistics": (
            inputs(t=tokens_for(lengths(1200), records_over=(0, 0, 0, 0, 0))),
            1200,
            "invalid_facts",
        ),
        "not a model facts object": (
            engine.AutoInputs(
                {"artifact_id": ARTIFACT},  # type: ignore[arg-type]
                A100_80GB,
                tokens_for(lengths(1200)),
            ),
            1200,
            "invalid_facts",
        ),
    }
    for label, (ai, count, want) in cases.items():
        got = outcome(functools.partial(run, ai, count=count, mod=mod))
        check(
            "FTF-0702-B", f"{label} -> {want} (no config)", got[0] == "refused" and got[1] == want
        )
    blocked = BlockedEnvironment(
        status="BLOCKED",
        failed_probe="nvidia_smi",
        code="nvidia_smi_missing",
        detail="",
        failed_probes=("nvidia_smi",),
        probes=(),
    )
    check(
        "FTF-0702-B",
        "a BLOCKED profile -> auto_hardware_profile_blocked",
        code(lambda: run(inputs(blocked), mod=mod)) == "auto_hardware_profile_blocked",
    )
    small = outcome(lambda: run(inputs(t=tokens_for(lengths(150))), count=150, mod=mod))
    check(
        "FTF-0702-B",
        "too small shows the minimum",
        small[2] == {"train_count": 150, "minimum": 200},
    )


def _report(totals: list[int], *, exact: bool = True) -> Any:
    conversations = tuple(SimpleNamespace(exact=exact, total_token_count=t) for t in totals)
    return SimpleNamespace(
        conversations=conversations,
        issues=(),
        tokenizer_json_sha256=TOK_SHA,
        chat_template_sha256=TPL_SHA,
    )


def edges_suite() -> None:
    """Exact types and every boundary the rules compare on."""
    refused = {
        "a float parameter count": inputs(m=model(parameter_count=7.0e9)),
        "a bool parameter count": inputs(m=model(parameter_count=True)),
        "method support as a list": inputs(m=model(method_support=["lora"])),
        "quantization support of non-strings": inputs(m=model(quantization_support=(4,))),
        "a non-bool checkpointing flag": inputs(m=model(supports_gradient_checkpointing=1)),
        "a dict instead of a profile": inputs({"status": "SUPPORTED"}),
        "a SUPPORTED profile whose status says BLOCKED": inputs(
            SupportedNvidiaProfile(**{**A100_80GB.__dict__, "status": "BLOCKED"})
        ),
        "a device with 0 bytes": inputs(profile(0)),
        "a non-bool bf16 flag": inputs(
            SupportedNvidiaProfile(**{**A100_80GB.__dict__, "bf16_supported": "yes"})
        ),
        "a float p95": inputs(t=tokens_for(lengths(1200), p95_tokens=1900.0)),
        "p95 above max": inputs(t=tokens_for([100] * 1200, p95_tokens=200)),
        "records_over not a tuple": inputs(
            t=tokens_for(lengths(1200), records_over=[120, 0, 0, 0, 0])
        ),
        "records_over above the count": inputs(
            t=tokens_for(lengths(1200), records_over=(1201, 0, 0, 0, 0))
        ),
        "records_over increasing": inputs(
            t=tokens_for([5000] * 1200, records_over=(1199, 1200, 1200, 0, 0))
        ),
    }
    for label, ai in refused.items():
        check(
            "FTF-0702-E",
            f"{label} -> invalid_facts",
            code(functools.partial(run, ai)) == "invalid_facts",
        )
    for label, devices, qualified in (
        ("no qualified device", (gpu(81920),), ()),
        ("a qualified index with no device", (gpu(81920),), (0, 5)),
    ):
        prof = SupportedNvidiaProfile(
            **{**A100_80GB.__dict__, "gpus": devices, "qualified_device_indices": qualified}
        )
        check(
            "FTF-0702-E",
            f"{label} -> auto_hardware_profile_blocked",
            code(functools.partial(run, inputs(prof))) == "auto_hardware_profile_blocked",
        )
    shown = run(inputs()).record["inputs"]["hardware"]
    check(
        "FTF-0702-E",
        "the recorded hardware inputs are the profile's own values",
        dict(shown)
        == {
            "device_count": 1,
            "min_device_memory_bytes": 81920 * MIB,
            "bf16_supported": True,
            "driver_version": "550.54.15",
            "cuda_version": "12.4",
        },
    )
    two = profile(0, devices=(gpu(81920, index=0), gpu(81920, index=1)))
    check(
        "FTF-0702-E",
        "two qualified devices are recorded as 2",
        run(inputs(two)).record["inputs"]["hardware"]["device_count"] == 2,
    )
    # every record over the first bucket: records_over[0] == record_count is valid
    all_long = run(inputs(t=tokens_for([1500] * 1200)))
    check(
        "FTF-0702-E",
        "every record over 1024 -> 2048, accepted",
        hyper(all_long)["max_seq_length"] == 2048,
    )
    # exactly a bucket: not over it, rounds to it
    exact = run(inputs(t=tokens_for([1024] * 1200)))
    check(
        "FTF-0702-E",
        "records of exactly 1024 tokens fit the 1024 bucket",
        hyper(exact)["max_seq_length"] == 1024,
    )
    stats = engine.token_statistics_from_report(
        _report([1024] * 3 + [2048]), frozen_manifest_sha256=FROZEN, tokenizer_revision=REVISION
    )
    check(
        "FTF-0702-E",
        "a record of exactly a bucket is not counted over it",
        stats.records_over == (1, 0, 0, 0, 0) and stats.max_tokens == 2048,
    )
    check(
        "FTF-0702-E",
        "a zero-token conversation in a report -> invalid_facts",
        code(
            lambda: engine.token_statistics_from_report(
                _report([0, 10]), frozen_manifest_sha256=FROZEN, tokenizer_revision=REVISION
            )
        )
        == "invalid_facts",
    )
    check(
        "FTF-0702-E",
        "an inexact conversation in a report -> auto_token_statistics_unavailable",
        code(
            lambda: engine.token_statistics_from_report(
                _report([10], exact=False),
                frozen_manifest_sha256=FROZEN,
                tokenizer_revision=REVISION,
            )
        )
        == "auto_token_statistics_unavailable",
    )
    # a model limit that is exactly a bucket keeps that bucket available
    capped = outcome(
        functools.partial(
            run, inputs(m=model(max_context_tokens=2048), t=tokens_for([900] * 1100 + [3000] * 100))
        )
    )
    check(
        "FTF-0702-E",
        "limit 2048, p95 3000: 2048 selected, 100 over -> decision required",
        capped[:2] == ("refused", "auto_sequence_length_decision_required")
        and capped[2]["selected_max_seq_length"] == 2048
        and capped[2]["records_over"] == 100,
    )
    huge = outcome(
        functools.partial(
            run, inputs(m=model(max_context_tokens=32768), t=tokens_for([20000] * 1200))
        )
    )
    check(
        "FTF-0702-E",
        "p95 above every bucket: capped at 16384, never truncated silently",
        huge[:2] == ("refused", "auto_sequence_length_decision_required")
        and huge[2]["selected_max_seq_length"] == 16384
        and huge[2]["fit_longest_max_seq_length"] == 0,
    )
    check(
        "FTF-0702-E",
        "a policy outside the two -> invalid_facts",
        code(functools.partial(run, inputs(), policy="P95_BUCKET")) == "invalid_facts",
    )


def _gpu_with_usable(usable: int) -> SupportedNvidiaProfile:
    """A device whose usable budget (total * usable_percent // 100) is exactly `usable`."""
    pct = table.RULE_TABLE["memory"]["usable_percent"]
    total = next(
        t
        for t in range(usable * 100 // pct - 2, usable * 100 // pct + 200)
        if t * pct // 100 == usable
    )
    dev = GpuDevice(0, "NVIDIA test device", "GPU-0", "550.54.15", total, total, (8, 0))
    return SupportedNvidiaProfile(
        **{**A100_80GB.__dict__, "gpus": (dev,), "qualified_device_indices": (0,)}
    )


def boundaries_suite() -> None:
    """`<=` budgets: a peak exactly equal to the usable budget fits."""
    ckpt = True
    need_q = engine._peak_bytes("qlora", PARAMS_7B, 2048, ckpt)
    got = run(inputs(_gpu_with_usable(need_q)))
    check(
        "FTF-0702-E",
        "QLoRA whose peak equals the budget is chosen",
        got.sections["method"] == "qlora" and hyper(got)["micro_batch_size"] == 1,
    )
    need_l = engine._peak_bytes("lora", PARAMS_7B, 2048, ckpt)
    got = run(inputs(_gpu_with_usable(need_l), model(method_support=("lora",))))
    check(
        "FTF-0702-E",
        "LoRA (no QLoRA support) whose peak equals the budget is chosen",
        got.sections["method"] == "lora",
    )
    need_16 = engine._peak_bytes("lora", PARAMS_7B, 16 * 2048, ckpt)
    got = run(inputs(_gpu_with_usable(need_16)))
    check(
        "FTF-0702-E",
        "micro batch 16 whose peak equals the budget is chosen",
        hyper(got)["micro_batch_size"] == 16,
    )
    # accumulation may reach exactly the schema's maximum on a retry
    big = table._frozen(
        {
            **_thaw(table.RULE_TABLE),
            "batch": {"micro_batch_candidates": [16, 8, 4, 2, 1], "target_effective_batch": 8192},
        }
    )
    saved = engine.RULE_TABLE
    engine.RULE_TABLE = big  # type: ignore[misc]
    try:
        plan = run(inputs()).record["oom_retry_plan"]
    finally:
        engine.RULE_TABLE = saved  # type: ignore[misc]
    check(
        "FTF-0702-E",
        "a retry may double accumulation up to exactly 1024, never past it",
        [(s["micro_batch_size"], s["gradient_accumulation_steps"]) for s in plan] == [(8, 1024)],
    )
    # family names are exact; a family must have both its learning rate and its modules
    for fam in ("Llama", " llama", "llama "):
        check(
            "FTF-0702-E",
            f"family {fam!r} is not normalized into a rule",
            code(functools.partial(run, inputs(m=model(model_family=fam))))
            == "auto_model_family_unsupported",
        )
    half = table._frozen(
        {**_thaw(table.RULE_TABLE), "target_modules": {"by_family": {"llama": ["q_proj"]}}}
    )
    engine.RULE_TABLE = half  # type: ignore[misc]
    try:
        missing = code(functools.partial(run, inputs(m=model(model_family="gemma"))))
    finally:
        engine.RULE_TABLE = saved  # type: ignore[misc]
    check(
        "FTF-0702-E",
        "a family with a learning rate but no modules -> unsupported",
        missing == "auto_model_family_unsupported",
    )
    # the AUTO request envelope
    body = {
        "schema_version": "training_config.v1",
        "mode": "auto",
        "auto_rule_version": "auto_rules.v1",
        "sequence_length_policy": "p95_bucket",
    }
    for label, over, want in (
        ("mode advanced", {"mode": "advanced"}, "invalid_mode"),
        ("no rule version", {"auto_rule_version": None}, "invalid_mode"),
        ("a malformed rule version", {"auto_rule_version": "auto rules"}, "invalid_mode"),
        ("an upper-case policy", {"sequence_length_policy": "FIT_LONGEST"}, "invalid_body"),
        ("a padded policy", {"sequence_length_policy": " p95_bucket"}, "invalid_body"),
    ):
        full = {**{k: copy.deepcopy(p2.BASE_BODY[k]) for k in engine.USER_KEYS}, **body, **over}
        check(
            "FTF-0702-E",
            f"AUTO envelope: {label} -> {want}",
            code(functools.partial(engine.parse_auto_training_config_request, full)) == want,
        )
    valid = {**{k: copy.deepcopy(p2.BASE_BODY[k]) for k in engine.USER_KEYS}, **body}
    check(
        "FTF-0702-E",
        "the valid envelope parses, keeping its policy",
        engine.parse_auto_training_config_request(valid).doc["sequence_length_policy"]
        == "p95_bucket",
    )
    check(
        "FTF-0702-E",
        "not a request object at all -> invalid_body",
        code(
            functools.partial(
                engine.resolve_auto_training_config, object(), None, engine.NO_RECORDED_AUTO_INPUTS
            )
        )
        == "invalid_body",
    )
    check(
        "FTF-0702-E",
        "the policies are exactly the two",
        engine.SEQUENCE_LENGTH_POLICIES == ("p95_bucket", "fit_longest"),
    )
    check(
        "FTF-0702-E",
        "a request object that is not one -> invalid_body",
        code(
            functools.partial(
                engine.resolve_auto_training_config,
                engine.AutoTrainingConfigRequest(doc=5),
                None,
                engine.NO_RECORDED_AUTO_INPUTS,
            )
        )
        == "invalid_body",  # type: ignore[arg-type]
    )
    check(
        "FTF-0702-E",
        "a request doc with a bad policy -> invalid_body",
        code(
            functools.partial(
                engine.resolve_auto_training_config,
                engine.AutoTrainingConfigRequest(doc={**body, "sequence_length_policy": "x"}),
                None,
                engine.NO_RECORDED_AUTO_INPUTS,
            )
        )
        == "invalid_body",  # type: ignore[arg-type]
    )
    # apply_oom_retry arguments
    res = run(inputs())
    doc = {
        "mode": "auto",
        "hyperparameters": schema._thaw(res.sections["hyperparameters"]),
        "auto_resolution": schema._thaw(res.record),
    }
    for bad in (0, -1, True, 1.0):
        check(
            "FTF-0702-E",
            f"apply_oom_retry({bad!r}) -> invalid_body",
            code(functools.partial(engine.apply_oom_retry, doc, bad)) == "invalid_body",
        )
    check(
        "FTF-0702-E",
        "an ADVANCED document carrying a plan has no AUTO retry",
        code(functools.partial(engine.apply_oom_retry, {**doc, "mode": "advanced"}, 1))
        == "auto_rule_version_unknown",
    )
    check(
        "FTF-0702-E",
        "a document with no record has no AUTO retry",
        code(functools.partial(engine.apply_oom_retry, {"mode": "auto"}, 1))
        == "auto_rule_version_unknown",
    )
    # the rule table is deeply immutable
    rt = table.RULE_TABLE
    check(
        "FTF-0702-E",
        "the rule table is deeply immutable (mappings are read-only, lists are tuples)",
        type(rt) is MappingProxyType
        and type(rt["memory"]) is MappingProxyType
        and type(rt["memory"]["weight_bytes_per_param_x2"]) is MappingProxyType
        and type(rt["epochs"]["tiers"]) is tuple
        and type(rt["epochs"]["tiers"][0]) is tuple
        and type(rt["target_modules"]["by_family"]["llama"]) is tuple,
    )


def store_regression_suite() -> None:
    """Law 15: this PR changes the FTF-0701 store, so its certified store proof runs here too."""
    before = len(p2.FAILURES)
    for part in (
        p2.part_s_constants,
        p2.part_s_create,
        p2.part_s_authorization,
        p2.part_s_request_values,
        p2.part_s_idempotency,
        p2.part_s_facts,
        p2.part_s_conflicts,
        p2.part_s_reads,
        p2.part_s_leak,
    ):
        part()
    new = p2.FAILURES[before:]
    check("FTF-0702-S", f"the FTF-0701-P2 store proof still holds: {new[:5]}", new == [])


def real_hardware_suite() -> None:
    """The REAL FTF-0705 validator on this machine (CI has no NVIDIA GPU)."""
    with tempfile.TemporaryDirectory() as tmp:
        real = validate_nvidia_environment(
            EnvironmentRequirements(
                min_gpu_vram_gb=24,
                require_bf16=True,
                storage_path=tmp,
                min_free_storage_bytes=1,
                object_store=None,
            )
        )
    if real.status == "SUPPORTED":
        print("NOTE: a real NVIDIA GPU is present; the BLOCKED real-path check does not apply here")
        check(
            "FTF-0702-B",
            "a real SUPPORTED profile resolves",
            outcome(lambda: run(inputs(real)))[0] in ("resolved", "refused"),
        )
        return
    check(
        "FTF-0702-B",
        "the real validator on this GPU-less machine is BLOCKED",
        type(real) is BlockedEnvironment,
    )
    got = outcome(lambda: run(inputs(real)))
    check(
        "FTF-0702-B",
        "real BLOCKED profile -> typed refusal, never a config",
        got[:2] == ("refused", "auto_hardware_profile_blocked"),
    )


# ---------------------------------------------------------------------------------------------
# T: token statistics from a real FTF-0510 analysis
# ---------------------------------------------------------------------------------------------

_CORPUS = [
    "the order has shipped today",
    "please cancel the pending order",
    "lookup order one two three",
] * 20
_TEMPLATE = "{% for message in messages %}<|{{ message['role'] }}|>{{ message['content'] }}{{ eos_token }}\n{% endfor %}"


def _real_tokenizers(tmp: str) -> tuple[ChatTemplateFastTokenizer, ApproximateAliasTokenizer]:
    tok = Tokenizer(models.BPE(unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.train_from_iterator(_CORPUS, trainers.BpeTrainer(vocab_size=200, special_tokens=["[UNK]"]))
    tok.add_special_tokens(["<s>", "</s>"])
    tok.post_processor = processors.TemplateProcessing(
        single="<s> $A", special_tokens=[("<s>", tok.token_to_id("<s>"))]
    )
    path = os.path.join(tmp, "tokenizer.json")
    tok.save(path)
    exact = ChatTemplateFastTokenizer.from_resolved_files(
        path,
        {"chat_template": _TEMPLATE, "bos_token": "<s>", "eos_token": "</s>"},
        expected_tokenizer_json_sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        expected_chat_template_sha256=hashlib.sha256(_TEMPLATE.encode()).hexdigest(),
    )
    return exact, ApproximateAliasTokenizer(tok, alias_label="alias")


def _record(words: int) -> dict[str, Any]:
    text = " ".join(["order"] * words)
    messages = [
        {"role": "user", "content": [{"type": "text", "text": text}]},
        {"role": "assistant", "content": [{"type": "text", "text": "shipped"}]},
    ]
    return {"record_index": words, "content": {"messages": messages, "metadata": {}}}


REAL_STATS: list[engine.TokenStatistics] = []


def real_tokens_suite() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        exact, alias = _real_tokenizers(tmp)
        words = [50 + (i * 53) % 700 for i in range(1104)] + [1500] * 96
        records = [_record(w) for w in words]
        report = analyze_tokenization(records, tokenizer=exact, max_sequence_length=16384)
        stats = engine.token_statistics_from_report(
            report, frozen_manifest_sha256=FROZEN, tokenizer_revision=REVISION
        )
        totals = sorted(c.total_token_count for c in report.conversations)
        check(
            "FTF-0702-T",
            "the real analysis is exact with pinned digests",
            report.certifies_training_fit,
        )
        check(
            "FTF-0702-T",
            "statistics are the analysis's own totals (count, nearest-rank p95, max, over-bucket counts)",
            stats.record_count == 1200
            and stats.p95_tokens == nearest_rank(totals, 95)
            and stats.max_tokens == totals[-1]
            and stats.records_over
            == tuple(sum(1 for t in totals if t > b) for b in schema.SEQUENCE_BUCKETS)
            and stats.tokenizer_json_sha256 == report.tokenizer_json_sha256,
        )
        res = run(inputs(t=stats))
        want = next(b for b in schema.SEQUENCE_BUCKETS if b >= stats.p95_tokens)
        check(
            "FTF-0702-T",
            "the real p95 decides the sequence length",
            hyper(res)["max_seq_length"] == want,
        )
        REAL_STATS.append(stats)
        approx = analyze_tokenization(records[:10], tokenizer=alias, max_sequence_length=16384)
        check(
            "FTF-0702-T",
            "an alias-only analysis is refused",
            code(
                lambda: engine.token_statistics_from_report(
                    approx, frozen_manifest_sha256=FROZEN, tokenizer_revision=REVISION
                )
            )
            == "auto_token_statistics_unavailable",
        )


# ---------------------------------------------------------------------------------------------
# N1: no scattered defaults
# ---------------------------------------------------------------------------------------------

SETTINGS = (
    set(schema.HYPERPARAMETER_KEYS)
    | set(schema.HYPERPARAMETER_OPTIONAL)
    | set(schema.ADAPTER_KEYS)
    | set(schema.PRECISION_KEYS)
    | {"method"}
)


def _setting_name(name: str) -> bool:
    low = name.lower()
    return low in SETTINGS or (low.startswith("default_") and low[len("default_") :] in SETTINGS)


_VALUE_WORDS = frozenset(
    (
        *schema.SCHEDULERS,
        *schema.OPTIMIZERS,
        *schema.COMPUTE_DTYPES,
        *schema.QUANTIZATIONS,
        *schema.METHODS,
    )
)
_DECIMAL_TEXT = re.compile(r"[0-9]+(\.[0-9]+)?")


def _value_constant(node: ast.AST, in_list: bool = False) -> bool:
    if not isinstance(node, ast.Constant) or type(node.value) is bool:
        return False
    if type(node.value) in (int, float):
        return True
    if type(node.value) is str:
        text = node.value
        return in_list or text in _VALUE_WORDS or _DECIMAL_TEXT.fullmatch(text) is not None
    return False


def _literal(node: ast.AST | None) -> bool:
    """Whether a value expression carries a literal setting value anywhere a default could hide:
    the value itself, either branch of `x if c else y`, an operand of `and`/`or` or arithmetic,
    an argument of a call (`int("16")`, `max(3, 0)`), the fallback of `.get(key, fallback)`, or a
    list element. Subscript keys (`RULE_TABLE["seed"]`) and `.get` keys are lookups, not values."""
    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return _value_constant(node)
    if isinstance(node, ast.List | ast.Set):  # a tuple here is a (min, max) bound, never a value
        return any(_value_constant(e, in_list=True) or _literal(e) for e in node.elts)
    if isinstance(node, ast.IfExp):
        return _literal(node.body) or _literal(node.orelse)
    if isinstance(node, ast.BoolOp):
        return any(_literal(v) for v in node.values)
    if isinstance(node, ast.BinOp):
        return _literal(node.left) or _literal(node.right)
    if isinstance(node, ast.UnaryOp):
        return _literal(node.operand)
    if isinstance(node, ast.Subscript):
        return _literal(node.value)
    if isinstance(node, ast.Call):
        args = list(node.args)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            args = args[1:]
        return (
            any(_literal(a) for a in args)
            or any(_literal(k.value) for k in node.keywords)
            or (isinstance(node.func, ast.Attribute) and _literal(node.func.value))
        )
    return False


def _target_name(target: ast.AST) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    if (
        isinstance(target, ast.Subscript)
        and isinstance(target.slice, ast.Constant)
        and type(target.slice.value) is str
    ):
        return target.slice.value
    return None


def default_findings(source: str, label: str) -> list[str]:
    """Literal values bound to a training-setting name: an assignment, an annotated assignment,
    a keyword argument, a dict entry or a parameter default."""
    out: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _literal(node.value):
            for target in node.targets:
                name = _target_name(target)
                if name is not None and _setting_name(name):
                    out.append(f"{label}:{node.lineno} {name}")
        elif (
            isinstance(node, ast.AnnAssign | ast.AugAssign)
            and _literal(node.value)
            # an ORM column declaration (`x: Mapped[str] = mapped_column(String(32))`) is a type
            and not (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.annotation, ast.Subscript)
                and isinstance(node.annotation.value, ast.Name)
                and node.annotation.value.id == "Mapped"
            )
        ):
            name = _target_name(node.target)
            if name is not None and _setting_name(name):
                out.append(f"{label}:{node.lineno} {name}")
        elif (
            isinstance(node, ast.keyword)
            and node.arg
            and _setting_name(node.arg)
            and _literal(node.value)
        ):
            out.append(f"{label}:{node.value.lineno} {node.arg}=")
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and type(key.value) is str
                    and _setting_name(key.value)
                    and _literal(value)
                ):
                    out.append(f"{label}:{key.lineno} '{key.value}':")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = args.posonlyargs + args.args
            for arg, default in zip(
                positional[len(positional) - len(args.defaults) :], args.defaults, strict=True
            ):
                if _setting_name(arg.arg) and _literal(default):
                    out.append(f"{label}:{node.lineno} {arg.arg} default")
            for arg, kw in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                if _setting_name(arg.arg) and _literal(kw):
                    out.append(f"{label}:{node.lineno} {arg.arg} default")
    return out


def training_sources() -> dict[str, str]:
    files = sorted((ROOT / "workers" / "training").glob("*.py")) + sorted(
        (ROOT / "apps" / "api" / "app" / "training").glob("*.py")
    )
    return {
        str(f.relative_to(ROOT)): f.read_text(encoding="utf-8")
        for f in files
        if f.resolve() != TABLE_PATH.resolve()
    }


def _thaw(value: Any) -> Any:
    if hasattr(value, "items"):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple | list):
        return [_thaw(v) for v in value]
    return value


def _leaves(value: Any, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _leaves(v, (*path, k))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _leaves(v, (*path, i))]
    return [path]


def _perturbations(value: Any) -> list[Any]:
    if type(value) is bool:
        return [not value]
    if type(value) is int:
        return [value * 2 + 1, value // 2]
    if type(value) is str:
        try:
            return [str(Decimal(value) + Decimal("0.01")), value + "x"]
        except ArithmeticError:
            return [value + "x"]
    return [None]


def _scenarios(mod: Any) -> list[Callable[[], Any]]:
    def scen(
        ai: engine.AutoInputs, count: int = 1200, policy: str = "p95_bucket"
    ) -> Callable[[], Any]:
        return lambda: run(ai, count=count, policy=policy, mod=mod)

    return [
        scen(inputs()),
        scen(inputs(L4_24GB)),
        scen(inputs(T4_16GB)),
        scen(inputs(GPU_8GB)),
        scen(inputs(GPU_6GB)),
        scen(inputs(t=tokens_for(lengths(250))), 250),
        scen(inputs(t=tokens_for(lengths(15000))), 15000),
        scen(inputs(m=model(model_family="mistral"))),
        scen(inputs(m=model(model_family="qwen2"))),
        scen(inputs(m=model(model_family="gemma"))),
        scen(inputs(m=model(supports_gradient_checkpointing=False))),
        scen(inputs(L4_24GB, model(method_support=("lora",)))),
    ]


def explanations_match(fn: Callable[[], Any]) -> bool:
    """A resolution's shown explanation values equal its stored values (a refusal has none)."""
    try:
        res = fn()
    except Exception:  # noqa: BLE001
        return True
    flat: dict[str, Any] = {"method": res.sections["method"]}
    for section in ("precision", "hyperparameters", "adapter"):
        for key, value in res.sections[section].items():
            flat[f"{section}.{key}"] = value
    shown = {e["setting"]: e["value"] for e in res.record["settings"]}
    return shown == flat


def table_coverage_findings(mod: Any, rule_table: Any) -> list[str]:
    """Every leaf of the rule table, perturbed, must change the output of some scenario.
    Returns the leaves that changed nothing (hard-coded beside the table, or dead)."""
    plain = _thaw(rule_table)
    baseline = [outcome(s) for s in _scenarios(mod)]
    dead: list[str] = []
    saved = mod.RULE_TABLE
    try:
        for path in _leaves(plain):
            if path == ("version",):
                continue
            node = plain
            for part in path[:-1]:
                node = node[part]
            original = node[path[-1]]
            moved = False
            for new in _perturbations(original):
                changed = copy.deepcopy(plain)
                target = changed
                for part in path[:-1]:
                    target = target[part]
                target[path[-1]] = new
                mod.RULE_TABLE = table._frozen(changed)
                got = [outcome(s) for s in _scenarios(mod)]
                for scenario in _scenarios(mod):
                    if not explanations_match(scenario):
                        dead.append("explanation != stored value under " + "/".join(map(str, path)))
                        break
                if got != baseline:
                    moved = True
                    break
            if not moved:
                dead.append("/".join(map(str, path)))
    finally:
        mod.RULE_TABLE = saved
    return dead


def no_defaults_suite() -> None:
    found = [f for label, src in training_sources().items() for f in default_findings(src, label)]
    check(
        "FTF-0702-N1",
        f"no literal training-setting default outside the rule table: {found}",
        found == [],
    )
    check(
        "FTF-0702-N1",
        "the scan covers the engine, the schema, the store and the routes",
        {
            "workers/training/auto_config_rule_engine.py",
            "workers/training/training_config_schema.py",
            "apps/api/app/training/training_experiment_store.py",
            "apps/api/app/training/training_experiment_routes.py",
        }
        <= set(training_sources()),
    )
    dead = table_coverage_findings(engine, table.RULE_TABLE)
    check("FTF-0702-N1", f"every rule-table leaf drives the output: dead={dead}", dead == [])
    check(
        "FTF-0702-N1",
        "the schema's ADVANCED seed default is the table's",
        schema.DEFAULT_SEED is table.RULE_TABLE["seed"],
    )


# ---------------------------------------------------------------------------------------------
# N2: never an unsupported method
# ---------------------------------------------------------------------------------------------


def method_suite(mod: Any = engine) -> None:
    only_reserved = inputs(m=model(method_support=("full_sft", "seq_cls_lora")))
    check(
        "FTF-0702-N2",
        "a model supporting only full_sft/seq_cls_lora -> auto_no_supported_method",
        code(lambda: run(only_reserved, mod=mod)) == "auto_no_supported_method",
    )
    mixed = inputs(GPU_4GB, model(method_support=("full_sft", "lora", "qlora", "seq_cls_lora")))
    check(
        "FTF-0702-N2",
        "even when nothing enabled fits, a reserved method is never chosen",
        code(lambda: run(mixed, mod=mod)) == "auto_insufficient_gpu_memory",
    )
    methods = {
        run(
            inputs(hw, model(method_support=("full_sft", "lora", "qlora", "seq_cls_lora"))), mod=mod
        ).sections["method"]
        for hw in (A100_80GB, L4_24GB, T4_16GB, GPU_8GB, GPU_6GB)
    }
    check(
        "FTF-0702-N2",
        f"only enabled methods are chosen: {methods}",
        methods <= set(schema.ENABLED_METHODS) and methods == {"lora", "qlora"},
    )


# ---------------------------------------------------------------------------------------------
# N3: never an unapproved truncation; the OOM ladder
# ---------------------------------------------------------------------------------------------


def truncation_suite(mod: Any = engine) -> None:
    long_tail = tokens_for([900] * 1100 + [3000] * 100)  # p95 3000 -> 4096 bucket; none over it
    ok = run(inputs(t=long_tail), mod=mod)
    check(
        "FTF-0702-N3",
        "p95 bucket with no record over it resolves",
        hyper(ok)["max_seq_length"] == 4096,
    )
    over = tokens_for([900] * 1150 + [3000] * 50)  # p95 900 -> 1024; 50 records over
    got = outcome(lambda: run(inputs(t=over), mod=mod))
    check(
        "FTF-0702-N3",
        "records over the p95 bucket: refused with the truncation impact, no config",
        got[:2] == ("refused", "auto_sequence_length_decision_required")
        and got[2]
        == {
            "selected_max_seq_length": 1024,
            "records_over": 50,
            "max_tokens": 3000,
            "model_max_context_tokens": 4096,
            "fit_longest_max_seq_length": 4096,
        },
    )
    fit = run(inputs(t=over), policy="fit_longest", mod=mod)
    check(
        "FTF-0702-N3",
        "fit_longest lengthens to cover the longest record",
        hyper(fit)["max_seq_length"] == 4096,
    )
    beyond = tokens_for([900] * 1150 + [6000] * 50)
    got = outcome(lambda: run(inputs(t=beyond), policy="fit_longest", mod=mod))
    check(
        "FTF-0702-N3",
        "fit_longest beyond the model limit: refused, never truncated",
        got[:2] == ("refused", "auto_sequence_length_decision_required")
        and got[2]["fit_longest_max_seq_length"] == 0
        and got[2]["records_over"] == 50,
    )


def oom_findings(mod: Any) -> list[str]:
    """Walk the whole stored ladder of several resolutions through `apply_oom_retry`."""
    out: list[str] = []
    walked = 0
    for hw in (A100_80GB, L4_24GB, T4_16GB, GPU_6GB):
        for m in (model(), model(supports_gradient_checkpointing=False)):
            try:
                res = run(inputs(hw, m), mod=mod)
            except schema.TrainingConfigError:
                continue  # nothing resolved, nothing to retry
            walked += len(res.record["oom_retry_plan"])
            doc = {
                "mode": "auto",
                "hyperparameters": schema._thaw(res.sections["hyperparameters"]),
                "data": {"train": {"split_manifest_id": "x"}},
                "auto_resolution": schema._thaw(res.record),
            }
            before = json.dumps(doc, sort_keys=True)
            base = doc["hyperparameters"]
            plan = doc["auto_resolution"]["oom_retry_plan"]
            if len(plan) > 2:
                out.append("more than two OOM retries (Section 68.3)")
            if not plan and base["micro_batch_size"] > 1:
                out.append("a ladder is missing")
            prev = base
            for k, step in enumerate(plan, start=1):
                new, shown = mod.apply_oom_retry(doc, k)
                changed = {key for key in new if new[key] != base[key]}
                if not changed <= {
                    "micro_batch_size",
                    "gradient_accumulation_steps",
                    "gradient_checkpointing",
                }:
                    out.append(f"step {k} changed {sorted(changed)}")
                if new["max_seq_length"] != base["max_seq_length"]:
                    out.append("sequence length changed")
                if shown != step or step["step"] != k:
                    out.append("the applied step is not the shown step")
                if step["rule"] == "oom_retry.halve_micro_batch":
                    if (
                        new["micro_batch_size"] * new["gradient_accumulation_steps"]
                        != base["micro_batch_size"] * base["gradient_accumulation_steps"]
                    ):
                        out.append("effective batch changed (records per update dropped)")
                    if new["micro_batch_size"] >= prev["micro_batch_size"]:
                        out.append("micro batch did not shrink")
                elif not (
                    step["rule"] == "oom_retry.enable_gradient_checkpointing"
                    and new["gradient_checkpointing"]
                    and not prev["gradient_checkpointing"]
                ):
                    out.append(f"unknown or empty step {step['rule']}")
                prev = new
            if (
                code(functools.partial(mod.apply_oom_retry, doc, len(plan) + 1))
                != "auto_oom_retry_exhausted"
            ):
                out.append("an exhausted ladder is not refused")
            if json.dumps(doc, sort_keys=True) != before:
                out.append("the stored document (data) was modified")
    if walked < 6:
        out.append(f"only {walked} ladder steps walked")
    return out


def oom_suite() -> None:
    found = oom_findings(engine)
    check("FTF-0702-N3", f"OOM retries never touch sequence length or data: {found}", found == [])
    res = run(inputs())
    plan = res.record["oom_retry_plan"]
    check(
        "FTF-0702-N3",
        "A100 ladder, at most two retries (Section 68.3): 16x1 -> 8x2 -> 4x4 (shown in full)",
        [(s["micro_batch_size"], s["gradient_accumulation_steps"]) for s in plan]
        == [(8, 2), (4, 4)],
    )
    no_gc = run(inputs(A100_80GB, model(supports_gradient_checkpointing=False)))
    check(
        "FTF-0702-N3",
        "a model without checkpointing support never gets it enabled by a retry",
        no_gc.record["oom_retry_plan"]
        and all(
            s["rule"] == "oom_retry.halve_micro_batch" and s["gradient_checkpointing"] is False
            for s in no_gc.record["oom_retry_plan"]
        ),
    )
    check(
        "FTF-0702-N3",
        "a non-AUTO document has no ladder",
        code(lambda: engine.apply_oom_retry({"mode": "advanced"}, 1))
        == "auto_rule_version_unknown",
    )


# ---------------------------------------------------------------------------------------------
# A: the API, through the real router and store
# ---------------------------------------------------------------------------------------------


class Captured:
    """An AutoInputsProvider holding typed fixture values, bound to the world's ids."""

    def __init__(self, ai: engine.AutoInputs) -> None:
        self.ai = ai
        self.calls: list[dict[str, str]] = []

    def auto_inputs(self, **kwargs: str) -> engine.AutoInputs:
        self.calls.append(kwargs)
        return self.ai


def _client(world: Any, provider: Any) -> TestClient:
    principal = AuthenticatedPrincipal(issuer="https://idp.example", subject="user-ml-1")

    @contextlib.contextmanager
    def session_for(factory: Any, ctx: Any) -> Iterator[Any]:
        del factory, ctx
        yield world.session

    routes.tenant_scoped_session_for = session_for  # type: ignore[assignment, unused-ignore]
    app = FastAPI()
    extra = {} if provider is None else {"auto_inputs": provider}
    app.include_router(
        routes.build_training_experiment_router(
            object(),  # type: ignore[arg-type, unused-ignore]
            principal_resolver=lambda request: principal,
            role_lookup=lambda issuer, subject, org: Role.ML_ENGINEER,
            **extra,
        )
    )
    return TestClient(app)


def auto_body(world: Any, **over: Any) -> dict[str, Any]:
    full = world.body()
    body = {k: full[k] for k in full if k not in engine.ENGINE_OWNED_KEYS}
    body.update(
        {
            "mode": "auto",
            "auto_rule_version": "auto_rules.v1",
            "sequence_length_policy": "p95_bucket",
        }
    )
    body.update(over)
    return body


PRECEDENCE_FAULT_HELD: list[bool] = []


def precedence_cases(world: Any) -> list[tuple[str, dict[str, Any], int, str]]:
    held = {**world.body()["data"]}
    held["train"] = {"split_manifest_id": str(world.manifest_id), "role": "heldout_test"}
    other = str(uuid.uuid4())
    return [
        (
            "held-out train source",
            auto_body(world, data=held),
            403,
            "heldout_training_source_denied",
        ),
        (
            "unknown artifact",
            auto_body(world, base={**world.body()["base"], "trainable_artifact_id": other}),
            409,
            "artifact_not_trainable",
        ),
    ]


def precedence_holds(world: Any, path: str) -> bool:
    """Fault F13: the engine without its pre-rules fact pass; the predicate must turn RED."""
    stripped = load_copy(
        ENGINE_PATH,
        "ftf0702_no_fact_pass",
        [
            (
                "    resolve_training_config(\n        TrainingConfigRequest(doc=_freeze(_advanced_body(doc, _schema_probe()))), facts\n    )\n",
                "",
            )
        ],
    )
    saved = store.resolve_auto_training_config
    store.resolve_auto_training_config = stripped.resolve_auto_training_config
    try:
        default = _client(world, None)
        ok = True
        for label, cfg_body, status, detail in precedence_cases(world):
            r = default.post(
                path, json={"name": "auto-f", "idempotency_key": "f-" + label, "config": cfg_body}
            )
            ok = ok and r.status_code == status and r.json() == {"detail": detail}
        return ok
    finally:
        store.resolve_auto_training_config = saved


def _threadsafe_sqlite(url: str) -> Any:
    # The routes run in the test client's worker thread: one shared in-memory connection.
    return sqlalchemy.create_engine(
        url, connect_args={"check_same_thread": False}, poolclass=sqlalchemy.pool.StaticPool
    )


def api_suite() -> None:
    saved = routes.tenant_scoped_session_for, p2.create_engine
    saved_guard = inputs_store.execute_tenant_scoped
    p2.create_engine = _threadsafe_sqlite  # type: ignore[assignment, unused-ignore]
    try:
        with p2.sqlite_world() as world:
            # FTF-0702-P2: the production default provider reads the recorded AUTO input tables
            # (empty here) in the request's session, through the same tenant passthrough.
            inputs_store.Base.metadata.create_all(
                world.session.get_bind(),
                tables=[
                    inputs_store.AutoModelFactsRow.__table__,  # type: ignore[list-item]
                    inputs_store.AutoTokenStatisticsRow.__table__,  # type: ignore[list-item]
                    inputs_store.WorkerHardwareProfileRow.__table__,  # type: ignore[list-item]
                ],
            )
            inputs_store.execute_tenant_scoped = p2.passthrough
            world.roles[0].record_count = 1200
            stats = REAL_STATS[0] if REAL_STATS else tokens_for(lengths(1200))
            stats = engine.TokenStatistics(
                **{**stats.__dict__, "frozen_manifest_sha256": p2.SHA_FROZEN}
            )
            ai = engine.AutoInputs(
                model(artifact_id=str(world.artifact.id), weights_digest=p2.WEIGHTS), L4_24GB, stats
            )
            provider = Captured(ai)
            client = _client(world, provider)
            path = (
                f"/api/v1/organizations/{p2.ORG1}/projects/{world.project_id}/training/experiments"
            )
            r = client.post(
                path, json={"name": "auto-a", "idempotency_key": "k1", "config": auto_body(world)}
            )
            body = r.json()
            check(
                "FTF-0702-A",
                f"AUTO create -> 201 ({r.status_code} {body if r.status_code != 201 else ''})",
                r.status_code == 201,
            )
            cfg = body.get("config", {})
            res = engine.resolve_auto(
                ai,
                artifact_id=str(world.artifact.id),
                weights_digest=p2.WEIGHTS,
                frozen_manifest_sha256=p2.SHA_FROZEN,
                tokenizer_revision="rev1",
                train_count=1200,
                sequence_length_policy="p95_bucket",
            )
            check(
                "FTF-0702-A",
                "the response shows mode auto, the rule-set version and every resolved setting",
                cfg.get("mode") == "auto"
                and cfg.get("auto_rule_version") == "auto_rules.v1"
                and body.get("method") == cfg.get("method") == res.sections["method"] == "qlora"
                and cfg.get("hyperparameters") == schema._thaw(res.sections["hyperparameters"])
                and cfg.get("adapter") == schema._thaw(res.sections["adapter"])
                and cfg.get("precision") == schema._thaw(res.sections["precision"]),
            )
            shown = cfg.get("auto_resolution", {})
            check(
                "FTF-0702-A",
                "the response shows each explanation, the inputs digest and the OOM plan",
                shown == schema._thaw(res.record)
                and len(shown.get("settings", []))
                == 1
                + len(schema.PRECISION_KEYS)
                + len(schema.HYPERPARAMETER_KEYS)
                + 1
                + len(schema.ADAPTER_KEYS)
                and shown.get("oom_retry_plan"),
            )
            check(
                "FTF-0702-A",
                "config_sha256 covers the AUTO record",
                body.get("config_sha256") == schema.compute_config_sha256(cfg),
            )
            check(
                "FTF-0702-A",
                "the provider was asked for the artifact, digest, manifest and revision the facts read",
                provider.calls[-1]
                == {
                    "artifact_id": str(world.artifact.id),
                    "weights_digest": p2.WEIGHTS,
                    "split_manifest_id": str(world.manifest_id),
                    "frozen_manifest_sha256": p2.SHA_FROZEN,
                    "tokenizer_revision": "rev1",
                },
            )
            got = client.get(f"{path}/{body.get('id')}")
            check(
                "FTF-0702-A",
                "GET returns the same resolved AUTO document",
                got.status_code == 200 and got.json().get("config") == cfg,
            )
            again = client.post(
                path, json={"name": "auto-b", "idempotency_key": "k2", "config": auto_body(world)}
            )
            check(
                "FTF-0702-A",
                "same inputs, same config_sha256 (deterministic)",
                again.json().get("config_sha256") == body.get("config_sha256"),
            )
            replay = client.post(
                path, json={"name": "auto-a", "idempotency_key": "k1", "config": auto_body(world)}
            )
            check(
                "FTF-0702-A",
                "idempotent replay of an AUTO create -> 200",
                replay.status_code == 200 and replay.json().get("id") == body.get("id"),
            )
            refusals = {
                "an engine-owned key in an AUTO request": (
                    auto_body(world, method="full_sft"),
                    400,
                    "invalid_body",
                ),
                "hyperparameters in an AUTO request": (
                    auto_body(world, hyperparameters={}),
                    400,
                    "invalid_body",
                ),
                "unknown policy": (
                    auto_body(world, sequence_length_policy="truncate"),
                    400,
                    "invalid_body",
                ),
                "unknown rule version": (
                    auto_body(world, auto_rule_version="auto_rules.v9"),
                    409,
                    "auto_rule_version_unknown",
                ),
                "bad currency still 400 first": (
                    auto_body(
                        world,
                        budget={"max_cost": "1", "currency": "usd", "max_wall_clock_seconds": 60},
                    ),
                    400,
                    "invalid_currency",
                ),
                "held-out role still 403": (
                    auto_body(
                        world,
                        data={
                            **world.body()["data"],
                            "train": {
                                "split_manifest_id": str(world.manifest_id),
                                "role": "heldout_test",
                            },
                        },
                    ),
                    403,
                    "heldout_training_source_denied",
                ),
            }
            for i, (label, (cfg_body, status, detail)) in enumerate(refusals.items()):
                r = client.post(
                    path, json={"name": "auto-x", "idempotency_key": f"r{i}", "config": cfg_body}
                )
                check(
                    "FTF-0702-A",
                    f"{label} -> {status} {detail} ({r.status_code} {r.text[:80]})",
                    r.status_code == status and r.json() == {"detail": detail},
                )
            # Facts before the provider: with NO recorded inputs (the production default), the
            # FTF-0701 refusals still win, and the provider is never asked for a refused request.
            asked = len(provider.calls)
            default = _client(world, None)
            for label, cfg_body, status, detail in precedence_cases(world):
                r = default.post(
                    path, json={"name": "auto-p", "idempotency_key": label, "config": cfg_body}
                )
                check(
                    "FTF-0702-A",
                    f"default provider: {label} -> {status} {detail} ({r.status_code} {r.text[:80]})",
                    r.status_code == status and r.json() == {"detail": detail},
                )
                r = _client(world, provider).post(
                    path,
                    json={"name": "auto-p", "idempotency_key": label + "-c", "config": cfg_body},
                )
                check(
                    "FTF-0702-A",
                    f"recording provider: {label} -> {status} {detail}",
                    r.status_code == status and r.json() == {"detail": detail},
                )
            check(
                "FTF-0702-A",
                "the provider is not asked for a request the facts refuse",
                len(provider.calls) == asked,
            )
            PRECEDENCE_FAULT_HELD.append(precedence_holds(world, path))
            world.artifact.status = "registered"
            r = client.post(
                path,
                json={"name": "auto-x", "idempotency_key": "r-art", "config": auto_body(world)},
            )
            check(
                "FTF-0702-A",
                "facts first: an artifact not ready -> artifact_not_trainable",
                r.json() == {"detail": "artifact_not_trainable"},
            )
            world.artifact.status = "ready"
            r = default.post(
                path,
                json={"name": "auto-x", "idempotency_key": "r-def", "config": auto_body(world)},
            )
            check(
                "FTF-0702-A",
                "the production default provider: typed 409 auto_model_facts_unavailable, no row",
                r.status_code == 409 and r.json() == {"detail": "auto_model_facts_unavailable"},
            )
            blocked_hw = Captured(engine.AutoInputs(ai.model, None, stats))
            r = _client(world, blocked_hw).post(
                path, json={"name": "auto-x", "idempotency_key": "r-hw", "config": auto_body(world)}
            )
            check(
                "FTF-0702-A",
                "no hardware profile -> 409 auto_hardware_profile_unavailable",
                r.json() == {"detail": "auto_hardware_profile_unavailable"},
            )
            check(
                "FTF-0702-A",
                "refusals store nothing (3 rows: two creates + none refused)",
                world.count() == 2,
            )
            adv = client.post(
                path, json={"name": "adv", "idempotency_key": "adv", "config": world.body()}
            )
            check(
                "FTF-0702-A",
                "ADVANCED is unchanged: 201, no auto_resolution",
                adv.status_code == 201 and "auto_resolution" not in adv.json()["config"],
            )
    finally:
        routes.tenant_scoped_session_for, p2.create_engine = saved
        inputs_store.execute_tenant_scoped = saved_guard


def wiring_suite() -> None:
    callers = find_callers("resolve_auto_training_config", SOURCE_ROOTS)
    check(
        "FTF-0702-W",
        f"resolve_auto_training_config has a live non-test caller: {callers}",
        any(c.endswith("apps/api/app/training/training_experiment_store.py") for c in callers),
    )
    src = (ROOT / "apps" / "api" / "app" / "main.py").read_text(encoding="utf-8")
    check(
        "FTF-0702-W",
        "main.py mounts the training experiment router",
        "build_training_experiment_router(" in src,
    )


# ---------------------------------------------------------------------------------------------
# F: fault injection -- each protection removed turns its predicate RED
# ---------------------------------------------------------------------------------------------


def _red(label: str, predicate: Callable[[], bool]) -> None:
    try:
        held = predicate()
    except Exception as exc:  # noqa: BLE001  # a crash is a detection too
        held = False
        if os.environ.get("FTF_0702_DEBUG"):
            print(f"fault {label!r} crashed: {type(exc).__name__}: {exc}")
    check("FTF-0702-F", f"fault '{label}' is detected (RED)", not held)


def fault_suite() -> None:
    schema_src = SCHEMA_PATH.read_text(encoding="utf-8")
    engine_src = ENGINE_PATH.read_text(encoding="utf-8")
    store_src = STORE_PATH.read_text(encoding="utf-8")
    _red(
        "schema seed default as a literal",
        lambda: default_findings(schema_src.replace('RULE_TABLE["seed"]', "3407"), "s") == [],
    )
    _red(
        "engine seed hard-coded",
        lambda: default_findings(
            engine_src.replace('seed = RULE_TABLE["seed"]', "seed = 3407"), "e"
        )
        == [],
    )
    _red(
        "store defaults a learning rate",
        lambda: default_findings(store_src + '\nDEFAULT_LEARNING_RATE = "0.0002"\n', "st") == [],
    )
    _red("a dict default in a route", lambda: default_findings('x = {"epochs": 3}', "r") == [])
    _red(
        "a parameter default",
        lambda: default_findings("def f(*, lora_rank=16):\n    pass\n", "p") == [],
    )
    for label, text in {
        "G1 an if-expression default": 'quantization = "nf4" if method == "qlora" else "none"',
        "G2 a call-wrapped default": 'x = {"lora_rank": int("16")}',
        "G3 a .get fallback": 'optimizer = RULE_TABLE["optimizer"].get(method, "adamw_torch")',
        "G4 an or-fallback": 'x = {"warmup_ratio": schedule.get("warmup_ratio") or "0.03"}',
        "G5 a max() default": 'x = {"max_checkpoints": max(3, 0)}',
        "F36 a conditional literal": 'x = {"lora_rank": 16 if adapter_rule else 0}',
        "a list default": 'x = {"target_modules": ["q_proj"]}',
        "an attribute default": "self.learning_rate = '0.0002'",
        "a subscript default": 'hyper["seed"] = 3407',
    }.items():
        _red(label, functools.partial(lambda text: default_findings(text, "g") == [], text))
    for label, old, new in (
        (
            "G2 engine ignores the table's rank",
            '"lora_rank": adapter_rule["lora_rank"],',
            '"lora_rank": int("16"),',
        ),
        (
            "G5 engine ignores the table's checkpoint count",
            '"max_checkpoints": checkpoints["max_checkpoints"],',
            '"max_checkpoints": max(3, 0),',
        ),
    ):
        copied = load_copy(ENGINE_PATH, "ftf0702_" + label[:2].lower(), [(old, new)])
        _red(
            label,
            functools.partial(lambda m: table_coverage_findings(m, table.RULE_TABLE) == [], copied),
        )
    three = table._frozen({**_thaw(table.RULE_TABLE), "oom_retry": {"max_steps": 3}})
    saved_table = engine.RULE_TABLE
    engine.RULE_TABLE = three  # type: ignore[misc]
    try:
        _red("a third OOM retry", lambda: oom_findings(engine) == [])
    finally:
        engine.RULE_TABLE = saved_table  # type: ignore[misc]
    check(
        "FTF-0702-F",
        "fault F13 (no fact pass before the rules) is detected (RED)",
        PRECEDENCE_FAULT_HELD == [False],
    )

    hard_seed = load_copy(
        ENGINE_PATH, "ftf0702_hard_seed", [('    seed = RULE_TABLE["seed"]\n', "    seed = 3407\n")]
    )
    _red(
        "engine ignores the table's seed",
        lambda: table_coverage_findings(hard_seed, table.RULE_TABLE) == [],
    )
    dead_table = table._frozen({**_thaw(table.RULE_TABLE), "unused": {"x": 5}})
    _red("a dead rule-table entry", lambda: table_coverage_findings(engine, dead_table) == [])

    reserved = load_copy(
        ENGINE_PATH,
        "ftf0702_reserved",
        [
            (
                "candidates = [m for m in ENABLED_METHODS if m in model.method_support]",
                "candidates = [m for m in ('full_sft', *ENABLED_METHODS) if m in model.method_support]",
            )
        ],
    )
    _red("full_sft admitted as a candidate", lambda: (method_suite_ok(reserved)))

    over = load_copy(
        ENGINE_PATH, "ftf0702_over", [("    if over > 0:\n", "    if over > 10**9:\n")]
    )
    _red("records over the bucket silently truncated", lambda: truncation_ok(over))
    shrink = load_copy(
        ENGINE_PATH,
        "ftf0702_shrink",
        [
            (
                "        hyper[key] = step[key]\n    return",
                '        hyper[key] = step[key]\n    hyper["max_seq_length"] //= 2\n    return',
            )
        ],
    )
    _red("an OOM retry halves the sequence length", lambda: oom_findings(shrink) == [])
    drop = load_copy(
        ENGINE_PATH,
        "ftf0702_drop",
        [
            (
                "micro, accumulation = micro // 2, accumulation * 2",
                "micro, accumulation = micro // 2, accumulation",
            )
        ],
    )
    _red("an OOM retry drops records per update", lambda: oom_findings(drop) == [])
    blind = load_copy(
        ENGINE_PATH,
        "ftf0702_blind",
        [
            (
                '    if profile is None:\n        raise _fail("auto_hardware_profile_unavailable")\n',
                "    if profile is None:\n        profile = SupportedNvidiaProfile('SUPPORTED', 'linux', False, '', '', '', (), (), True, '/', 1, '', ())\n",
            )
        ],
    )
    _red("a missing hardware profile guessed", lambda: blocked_ok(blind))
    blocked_guess = load_copy(
        ENGINE_PATH,
        "ftf0702_blocked_guess",
        [
            (
                '    if type(profile) is BlockedEnvironment:\n        raise _fail("auto_hardware_profile_blocked")\n',
                "",
            )
        ],
    )
    _red("a BLOCKED profile treated as SUPPORTED", lambda: blocked_ok(blocked_guess))
    stale = load_copy(
        ENGINE_PATH, "ftf0702_stale", [("        or tokens.record_count != train_count\n", "")]
    )
    _red("token statistics of another record count accepted", lambda: blocked_ok(stale))
    nondeterministic = load_copy(
        ENGINE_PATH,
        "ftf0702_nondet",
        [
            (
                '        "inputs_sha256": _digest({"rule_set_version": RULE_SET_VERSION, **recorded_inputs}),',
                '        "inputs_sha256": _digest({"rule_set_version": RULE_SET_VERSION, **recorded_inputs, "n": __import__("uuid").uuid4().hex}),',
            )
        ],
    )
    _red(
        "a non-deterministic digest",
        lambda: outcome(lambda: run(inputs(), mod=nondeterministic))
        == outcome(lambda: run(inputs(), mod=nondeterministic)),
    )
    for label, patches in {
        "LoRA chosen regardless of memory": [
            ('    if "lora" in need and need["lora"] <= comfortable:', '    if "lora" in need:')
        ],
        "bf16 chosen without hardware support": [
            (
                'dtype_rule["preferred_dtype"] if hardware.bf16_supported else dtype_rule["fallback_dtype"]',
                'dtype_rule["preferred_dtype"]',
            )
        ],
        "p95 ignored": [
            (
                "    cap = _round_up_bucket(tokens.p95_tokens) or SEQUENCE_BUCKETS[-1]",
                "    cap = SEQUENCE_BUCKETS[-1]",
            )
        ],
    }.items():
        mod = load_copy(ENGINE_PATH, "ftf0702_" + str(abs(hash(label)) % 10**6), patches)
        _red(label, functools.partial(rules_ok, mod))


def _quiet(fn: Callable[[], None]) -> bool:
    before = len(FAILURES)
    QUIET[0] = True
    try:
        fn()
        ok = len(FAILURES) == before
    finally:
        QUIET[0] = False
        del FAILURES[before:]
    return ok


def method_suite_ok(mod: Any) -> bool:
    return _quiet(lambda: method_suite(mod))


def truncation_ok(mod: Any) -> bool:
    return _quiet(lambda: truncation_suite(mod))


def blocked_ok(mod: Any) -> bool:
    return _quiet(lambda: blocked_suite(mod))


def rules_ok(mod: Any) -> bool:
    return _quiet(lambda: rules_suite(mod))


def main() -> int:
    rules_suite()
    determinism_suite()
    blocked_suite()
    edges_suite()
    boundaries_suite()
    store_regression_suite()
    real_hardware_suite()
    real_tokens_suite()
    no_defaults_suite()
    method_suite()
    truncation_suite()
    oom_suite()
    api_suite()
    wiring_suite()
    fault_suite()
    if FAILURES:
        for failure in FAILURES:
            print(f"FAILED {failure}")
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks")
        return 1
    print(f"OK {CID}: {CHECKS[0]} checks")
    return 0


if __name__ == "__main__" and os.environ.get("FTF_0702_NO_MAIN") != "1":
    sys.exit(main())
