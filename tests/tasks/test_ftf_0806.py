#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,operator"
# ruff: noqa: E501  -- fault patches quote production source lines verbatim
"""FTF-0806 -- Compute estimation: negative-test proof (no database server, no GPU, no network).

Acceptance: "Estimate selected real instance/GPU allocation with memory fit and dated rate
profile." Negative: "Unknown capacity or budget minimum is not assumed zero/free; estimates are
distinguished from settlement."

Parts (criterion ids in brackets):

E  estimate [FTF-0806-E]: one selected device of the provider's real inventory shape, a resolved
   training_config.v1 (FTF-0701 parser + resolver), FTF-0702 model facts and a dated per-GPU-hour
   rate give the memory fit by FTF-0702's own memory rule (numbers recomputed here from RULE_TABLE),
   a duration range (measured throughput .. the config's wall-clock cap) and a cost range priced
   by the rate, each carrying the rate profile id and its effective date; the inputs digest is
   deterministic and moves with every input.
U  unknown is never zero or free [FTF-0806-U]: no rate, a wrong-unit rate, a zero rate, a rate not
   yet effective and an expired rate are each BLOCKED with their date; missing model facts make the
   memory fit `unknown`; no budget policy or a currency mismatch make the budget `unknown`; no
   throughput / no record count / a throughput of another device make the minimum `unknown`; no
   amount is ever zero.
B  budgets [FTF-0806-B]: the FTF-0403 policy headroom (total - reserved) and the job's max_cost are
   consulted; an estimate above either is `exceeds` with the full, unclipped amount.
S  not a settlement [FTF-0806-S]: every result is `kind: estimate`; amounts are `EstimatedMoney`,
   not Decimal, so FTF-1304's settlement boundary (`AttemptCost.settled_cost`) refuses them; the
   08 contract refuses an estimate dressed as a settlement.
P  provider [FTF-0806-P]: `LocalNvidiaProvider.estimate` re-probes the machine through FTF-0705's
   recorded host; a BLOCKED machine is a typed BlockedEstimate (blocked_external when there is no
   GPU stack), never a guessed estimate; an unknown or unqualified device is refused; malformed
   requests and a tampered config are refused.
C  contract [FTF-0806-C]: 08-domain enums equal the module constants; every real result validates
   against 08-domain and tampered ones do not; 08-interface declares `estimate` (owner FTF-0806).
W  wiring [FTF-0806-W]: `python -m workers.training compute-estimate` (worker entry) reads the
   stored inputs, calls the provider's `estimate` and prints the typed result (exit 0 / 3 / 2);
   `estimate_compute` and `LocalNvidiaProvider.estimate` have non-test callers.
D  binding [FTF-0806-D]: `load_estimate_inputs` maps the stored experiment, budget policy and cost
   profile field for field inside one tenant-scoped unit of work; a missing policy / profile is
   None (unknown / BLOCKED), a refused experiment is a ValueError naming its code.
F  fault injection [FTF-0806-F]: module copies with each negative-clause protection removed are run
   through the same predicates, and each turns RED.

Device values are typed fixtures carrying real nvidia-smi values (A100 80GB, T4 16GB): test data
for the pure estimate, never a simulated GPU on the product path. The live GPU path (a real device
under `compute-estimate`) is BLOCKED_EXTERNAL here: CI has no NVIDIA GPU.
Run directly: python3 tests/tasks/test_ftf_0806.py (exit 0 = all pass).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib.util
import io
import json
import os
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0803 as t3  # noqa: E402  (FTF-0803's provider fixtures and schema validator)
from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from workers.training import __main__ as entry  # noqa: E402
from workers.training import compute_estimation as ce  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import nvidia_environment_validation as nv  # noqa: E402
from workers.training import training_config_schema as schema  # noqa: E402
from workers.training.auto_config_rule_engine import ModelFacts  # noqa: E402
from workers.training.auto_config_rule_table import RULE_TABLE  # noqa: E402

CID = "FTF-0806"
FAILURES: list[str] = []
CHECKS = [0]
MIB = 1024 * 1024
GIB = 1024**3
MODULE_PATH = ROOT / "workers" / "training" / "compute_estimation.py"
SCHEMA_PATH = ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json"
OPENAPI_PATH = ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


# ---------------------------------------------------------------------------------------------
# Fixtures (typed test data)
# ---------------------------------------------------------------------------------------------

ART = "a1111111-1111-4111-8111-111111111111"
MAN = "b2222222-2222-4222-8222-222222222222"
POLICY = "44444444-4444-4444-8444-444444444444"
RATE_ID = "55555555-5555-4555-8555-555555555555"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PARAMS_7B = 6_738_415_616
A100_UUID = "GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab"


def device(**over: Any) -> lp.InventoryDevice:
    values: dict[str, Any] = {
        "index": 0,
        "name": "NVIDIA A100-SXM4-80GB",
        "uuid": A100_UUID,
        "driver_version": "535.104.05",
        "memory_total_bytes": 81920 * MIB,
        "memory_free_bytes": 81000 * MIB,
        "compute_capability": (8, 0),
        "qualified": True,
    }
    values.update(over)
    return lp.InventoryDevice(**values)


T4 = device(
    index=1,
    name="Tesla T4",
    uuid="GPU-1b2c3d4e-0000-1111-2222-0123456789ab",
    memory_total_bytes=15360 * MIB,
    memory_free_bytes=15100 * MIB,
    compute_capability=(7, 5),
)


def body(**over: Any) -> dict[str, Any]:
    b: dict[str, Any] = {
        "schema_version": "training_config.v1",
        "mode": "advanced",
        "auto_rule_version": None,
        "method": "lora",
        "base": {
            "trainable_artifact_id": ART,
            "model_catalog_entry_id": None,
            "catalog_version": None,
        },
        "tokenizer": {"source": "base_artifact", "revision": "rev1"},
        "template": {"source": "base_artifact", "loss_policy": "assistant_only", "packing": False},
        "data": {
            "train": {"split_manifest_id": MAN, "role": "train"},
            "validation": {"split_manifest_id": MAN, "role": "validation"},
            "frozen_manifest_sha256": "a" * 64,
        },
        "precision": {"compute_dtype": "bf16", "quantization": "none"},
        "hyperparameters": {
            "learning_rate": "0.0002",
            "epochs": 3,
            "warmup_ratio": "0.03",
            "scheduler": "cosine",
            "optimizer": "adamw_torch",
            "weight_decay": "0.01",
            "max_grad_norm": "1",
            "max_seq_length": 2048,
            "micro_batch_size": 2,
            "gradient_accumulation_steps": 8,
            "gradient_checkpointing": True,
            "checkpoint_interval_steps": 100,
            "max_checkpoints": 3,
        },
        "adapter": {
            "lora_rank": 16,
            "lora_alpha": 32,
            "lora_dropout": "0.05",
            "target_modules": ["q_proj", "v_proj"],
        },
        "budget": {"max_cost": "10.5", "currency": "USD", "max_wall_clock_seconds": 7200},
    }
    for path, value in over.items():
        node = b
        *parents, leaf = path.split(".")
        for p in parents:
            node = node[p]
        node[leaf] = value
    return b


def budget(**over: Any) -> schema.BudgetFacts:
    values: dict[str, Any] = {
        "policy_id": POLICY,
        "row_version": 3,
        "currency": "USD",
        "scopes": ("training",),
        "total": Decimal("100"),
        "reserved": Decimal("80"),
    }
    values.update(over)
    return schema.BudgetFacts(**values)


def resolved(**over: Any) -> schema.ResolvedTrainingConfig:
    """A real FTF-0701 resolution (parser + resolver), never a hand-built document."""
    facts = schema.TrainingConfigFacts(
        artifact=schema.ArtifactFacts(
            artifact_id=ART,
            status="ready",
            capability="trainable_open_weight",
            weights_digest="b" * 64,
            base_revision="rev1",
            license_accepted=True,
        ),
        split=schema.SplitFacts(
            manifest_id=MAN,
            manifest_version=2,
            status="locked",
            frozen_sha256="a" * 64,
            hash_verified=True,
            quality_report_current=True,
            grants_current=True,
            train_count=1200,
            validation_count=100,
            train_role_sha256="b" * 64,
            validation_role_sha256="c" * 64,
        ),
        security_profile="standard",
        budget=budget(reserved=Decimal("0")),
    )
    return schema.resolve_training_config(schema.parse_training_config_request(body(**over)), facts)


def model(**over: Any) -> ModelFacts:
    values: dict[str, Any] = {
        "artifact_id": ART,
        "weights_digest": "b" * 64,
        "model_family": "llama",
        "parameter_count": PARAMS_7B,
        "max_context_tokens": 4096,
        "method_support": ("lora", "qlora"),
        "quantization_support": ("nf4",),
        "supports_gradient_checkpointing": True,
    }
    values.update(over)
    return ModelFacts(**values)


def rate(m: Any = ce, **over: Any) -> Any:
    values: dict[str, Any] = {
        "profile_id": RATE_ID,
        "profile_type": "local_hardware",
        "rate_unit": "per_gpu_hour",
        "rate_amount": Decimal("2.40"),
        "currency": "USD",
        "source": "2026 on-prem TCO worksheet, A100 node",
        "effective_at": NOW - timedelta(days=30),
        "verified_at": NOW - timedelta(days=1),
        "expires_at": NOW + timedelta(days=60),
    }
    values.update(over)
    return m.RateProfile(**values)


def throughput(m: Any = ce, **over: Any) -> Any:
    values: dict[str, Any] = {
        "tokens_per_second": 2048,
        "device_name": "NVIDIA A100-SXM4-80GB",
        "source": "FTF-0806 fixture: measured run",
        "measured_at": NOW - timedelta(days=2),
    }
    values.update(over)
    return m.ThroughputObservation(**values)


_DEFAULT = object()


def request(m: Any = ce, **over: Any) -> Any:
    values: dict[str, Any] = {
        "device_uuid": A100_UUID,
        "config": over.pop("config", None) or resolved(),
        "rate_profile": rate(m),
        "budget": budget(),
        "as_of": NOW,
        "model": model(),
        "train_record_count": 1200,
        "throughput": throughput(m),
    }
    values.update(over)
    return m.EstimateRequest(**values)


def est(m: Any = ce, devices: Any = None, **over: Any) -> Any:
    return m.estimate_compute(tuple(devices or (device(), T4)), request(m, **over))


def blocked_code(result: Any) -> str | None:
    return result.code if getattr(result, "status", None) == "BLOCKED" else None


def peak(params: int, tokens: int, checkpointing: bool, method: str = "lora") -> int:
    """FTF-0702's memory rule, recomputed here from RULE_TABLE numbers."""
    mem = RULE_TABLE["memory"]
    weights = params * mem["weight_bytes_per_param_x2"][method] // 2
    act = mem["activation_bytes_per_token_per_billion"][
        "checkpointing" if checkpointing else "no_checkpointing"
    ]
    return (
        weights + weights * mem["overhead_percent"] // 100 + act * params * tokens // 1_000_000_000
    )


# ---------------------------------------------------------------------------------------------
# E: the estimate
# ---------------------------------------------------------------------------------------------


def part_e() -> None:
    r = est()
    check("E1", "an estimate is produced", isinstance(r, ce.ComputeEstimate))
    d = r.to_dict()
    check(
        "E2",
        "kind estimate, status ESTIMATED, provider",
        (d["kind"], d["status"], d["provider"]) == ("estimate", "ESTIMATED", "local_nvidia"),
    )
    check(
        "E3",
        "the selected device of the inventory",
        d["device"] == {"index": 0, "uuid": A100_UUID, "name": "NVIDIA A100-SXM4-80GB", "count": 1},
    )
    need = peak(PARAMS_7B, 2 * 2048, True)
    usable = 81920 * MIB * 90 // 100
    fit = d["memory_fit"]
    check(
        "E4",
        f"memory fit by FTF-0702's rule (need {need}, usable {usable})",
        fit["status"] == "fits" and fit["required_bytes"] == need and fit["usable_bytes"] == usable,
    )
    check(
        "E5",
        "memory fit carries the device's real total and free memory and its rule",
        fit["device_memory_total_bytes"] == 81920 * MIB
        and fit["device_memory_free_bytes"] == 81000 * MIB
        and fit["rule"] == "compute_estimate.v1:auto_config.memory"
        and fit["unknown_reason"] is None,
    )
    t = d["duration"]
    expected = -(-1200 * 2048 * 3 // 2048)
    check(
        "E6",
        f"duration min from throughput ({expected}s), max = the config's wall-clock cap",
        t["min_seconds"] == expected
        and t["max_seconds"] == 7200
        and t["max_rule"] == "budget.max_wall_clock_seconds"
        and t["unknown_reason"] is None
        and t["exceeds_wall_clock_cap"] is False,
    )
    c = d["cost"]
    check(
        "E7",
        "cost max = rate x wall-clock cap (2.40 x 2h)",
        c["max"] == {"amount": "4.8000", "currency": "USD"},
    )
    check(
        "E8",
        "cost min = rate x expected duration, rounded up",
        c["min"]
        == {
            "amount": str(
                (Decimal("2.40") * expected / 3600).quantize(
                    Decimal("0.0001"), rounding="ROUND_CEILING"
                )
            ),
            "currency": "USD",
        }
        and c["unknown_reason"] is None,
    )
    check(
        "E9",
        "the cost names the rate profile id and its effective date",
        c["rate_profile_id"] == RATE_ID
        and c["rate_effective_at"] == (NOW - timedelta(days=30)).isoformat(),
    )
    rp = d["rate_profile"]
    check(
        "E10",
        "the dated rate profile is shown whole",
        rp["effective_at"] == (NOW - timedelta(days=30)).isoformat()
        and rp["expires_at"] == (NOW + timedelta(days=60)).isoformat()
        and rp["verified"] is True
        and rp["source"].startswith("2026")
        and rp["rate_amount"] == "2.40",
    )
    unverified = est(rate_profile=rate(verified_at=None)).to_dict()["rate_profile"]
    check(
        "E11",
        "an unverified rate is flagged, not hidden",
        unverified["verified"] is False and unverified["verified_at"] is None,
    )
    check(
        "E12",
        "the config sha256 and the as-of time are recorded",
        d["config_sha256"] == resolved().config_sha256 and d["as_of"] == NOW.isoformat(),
    )
    check(
        "E13",
        "same inputs -> same digest",
        est().inputs_sha256 == r.inputs_sha256 and len(r.inputs_sha256) == 64,
    )
    variants = {
        "device": est(devices=(device(memory_free_bytes=80000 * MIB),)),
        "config": est(config=resolved(**{"hyperparameters.epochs": 2})),
        "rate": est(rate_profile=rate(rate_amount=Decimal("2.41"))),
        "budget": est(budget=budget(reserved=Decimal("81"))),
        "model": est(model=model(parameter_count=PARAMS_7B + 1)),
        "count": est(train_record_count=1201),
        "throughput": est(throughput=throughput(tokens_per_second=2049)),
        "throughput_device": est(throughput=throughput(device_name="Tesla T4")),
        "throughput_source": est(throughput=throughput(source="another measured run")),
        "throughput_measured_at": est(throughput=throughput(measured_at=NOW - timedelta(days=3))),
        "as_of": est(as_of=NOW + timedelta(seconds=1)),
        "no_model": est(model=None),
        "no_budget": est(budget=None),
        "no_throughput": est(throughput=None),
    }
    for name, v in variants.items():
        check(
            "E14", f"a changed {name} changes the inputs digest", v.inputs_sha256 != r.inputs_sha256
        )
    slow = est(throughput=throughput(tokens_per_second=10)).to_dict()["duration"]
    check(
        "E15",
        "an expected duration over the cap is flagged, and the cost is bounded by the cap",
        slow["exceeds_wall_clock_cap"] is True
        and slow["min_seconds"] == 1200 * 2048 * 3 // 10
        and est(throughput=throughput(tokens_per_second=10)).to_dict()["cost"]["min"]["amount"]
        == "4.8000",
    )
    exact = est(
        throughput=throughput(tokens_per_second=1024),
        **{"config": resolved(**{"budget.max_wall_clock_seconds": 7200})},
    ).to_dict()["duration"]
    check(
        "E16",
        "an expected duration exactly at the cap is not over it",
        exact["min_seconds"] == 7200 and exact["exceeds_wall_clock_cap"] is False,
    )
    odd = est(throughput=throughput(tokens_per_second=7)).to_dict()["duration"]["min_seconds"]
    check("E17", "the expected duration rounds up", odd == -(-1200 * 2048 * 3 // 7))
    small = est(devices=(T4,), device_uuid=T4.uuid, throughput=None).to_dict()["memory_fit"]
    check(
        "E18",
        "7B LoRA on a T4 16GB does not fit, with the numbers",
        small["status"] == "does_not_fit"
        and small["required_bytes"] == need
        and small["usable_bytes"] == 15360 * MIB * 90 // 100,
    )
    nockpt = est(config=resolved(**{"hyperparameters.gradient_checkpointing": False})).to_dict()[
        "memory_fit"
    ]
    check(
        "E19",
        "checkpointing off uses the no-checkpointing activation rule",
        nockpt["required_bytes"] == peak(PARAMS_7B, 2 * 2048, False),
    )
    q = est(
        config=resolved(
            method="qlora",
            **{"precision.quantization": "nf4", "hyperparameters.optimizer": "paged_adamw_8bit"},
        )
    ).to_dict()["memory_fit"]
    check(
        "E20",
        "QLoRA uses its own weight bytes",
        q["required_bytes"] == peak(PARAMS_7B, 2 * 2048, True, "qlora"),
    )
    usable_exact = need * 100 // 90 + 100
    edge = device(memory_total_bytes=usable_exact)
    on_edge = ce.estimate_compute((edge,), request()).to_dict()["memory_fit"]
    check(
        "E21",
        "required == usable still fits (boundary)",
        on_edge["status"] == ("fits" if need <= usable_exact * 90 // 100 else "does_not_fit"),
    )
    exact_dev = device(memory_total_bytes=need * 100 // 90 + (0 if (need * 100) % 90 == 0 else 1))
    while exact_dev.memory_total_bytes * 90 // 100 < need:
        exact_dev = device(memory_total_bytes=exact_dev.memory_total_bytes + 1)
    at = ce.estimate_compute((exact_dev,), request()).to_dict()["memory_fit"]
    below = ce.estimate_compute(
        (device(memory_total_bytes=exact_dev.memory_total_bytes - 2),), request()
    ).to_dict()["memory_fit"]
    check(
        "E22",
        "fits at usable == required, does not fit just below",
        at["status"] == "fits" and below["status"] == "does_not_fit",
    )
    picks = est(devices=(T4, device()), device_uuid=A100_UUID).to_dict()["device"]["uuid"]
    check("E23", "the selected device is the one named, whatever the order", picks == A100_UUID)


# ---------------------------------------------------------------------------------------------
# U: unknown is never zero or free
# ---------------------------------------------------------------------------------------------


def part_u() -> None:
    check(
        "U1",
        "no rate profile -> BLOCKED rate_profile_unavailable",
        blocked_code(est(rate_profile=None)) == "rate_profile_unavailable",
    )
    check(
        "U2",
        "a provider token rate -> BLOCKED wrong unit",
        blocked_code(est(rate_profile=rate(profile_type="provider"))) == "rate_profile_wrong_unit",
    )
    check(
        "U3",
        "a per-hour (not per-GPU-hour) rate -> BLOCKED wrong unit",
        blocked_code(est(rate_profile=rate(rate_unit="per_hour"))) == "rate_profile_wrong_unit",
    )
    check(
        "U4",
        "a zero rate -> BLOCKED rate_profile_zero, never free",
        blocked_code(est(rate_profile=rate(rate_amount=Decimal("0")))) == "rate_profile_zero",
    )
    check(
        "U4b",
        "the smallest positive rate is accepted",
        isinstance(est(rate_profile=rate(rate_amount=Decimal("0.0000000001"))), ce.ComputeEstimate),
    )
    future = est(rate_profile=rate(effective_at=NOW + timedelta(seconds=1)))
    check(
        "U5",
        "a rate not yet effective -> BLOCKED with its date",
        blocked_code(future) == "rate_profile_not_yet_effective"
        and (NOW + timedelta(seconds=1)).isoformat() in future.detail,
    )
    check(
        "U6",
        "a rate effective exactly now is used",
        isinstance(est(rate_profile=rate(effective_at=NOW)), ce.ComputeEstimate),
    )
    expired = est(rate_profile=rate(expires_at=NOW))
    check(
        "U7",
        "a rate expiring exactly now -> BLOCKED expired with its date",
        blocked_code(expired) == "rate_profile_expired" and NOW.isoformat() in expired.detail,
    )
    check(
        "U8",
        "a rate expiring later is used; no expiry is used",
        isinstance(
            est(rate_profile=rate(expires_at=NOW + timedelta(seconds=1))), ce.ComputeEstimate
        )
        and isinstance(est(rate_profile=rate(expires_at=None)), ce.ComputeEstimate),
    )
    m = est(model=None).to_dict()["memory_fit"]
    check(
        "U9",
        "no model facts -> memory fit unknown, no required bytes",
        m["status"] == "unknown"
        and m["unknown_reason"] == "model_facts_unavailable"
        and m["required_bytes"] is None,
    )
    full = resolved()
    doc = (
        copy.deepcopy(schema._thaw(full.doc))
        if hasattr(schema, "_thaw")
        else json.loads(json.dumps(full.doc))
    )
    doc["method"] = "full_sft"
    other = schema.ResolvedTrainingConfig(doc=doc, config_sha256=schema.compute_config_sha256(doc))
    m2 = est(config=other).to_dict()["memory_fit"]
    check(
        "U10",
        "a method outside the memory rules -> unknown",
        m2["status"] == "unknown"
        and m2["unknown_reason"] == "method_not_in_memory_rules"
        and m2["required_bytes"] is None,
    )
    doc["method"] = " LORA"
    cased = schema.ResolvedTrainingConfig(doc=doc, config_sha256=schema.compute_config_sha256(doc))
    m3 = est(config=cased).to_dict()["memory_fit"]
    check(
        "U10b",
        "a method is matched exactly (no case or whitespace folding)",
        m3["status"] == "unknown" and m3["unknown_reason"] == "method_not_in_memory_rules",
    )
    for tag, over, reason in (
        ("U11", {"throughput": None}, "throughput_unavailable"),
        ("U12", {"throughput": throughput(device_name="Tesla T4")}, "throughput_device_mismatch"),
        ("U13", {"train_record_count": None}, "train_record_count_unavailable"),
    ):
        d = est(**over).to_dict()
        check(
            tag,
            f"{reason} -> minimum duration and cost unknown (null), never zero",
            d["duration"]["min_seconds"] is None
            and d["cost"]["min"] is None
            and d["duration"]["unknown_reason"] == reason
            and d["cost"]["unknown_reason"] == reason
            and d["duration"]["exceeds_wall_clock_cap"] is None
            and d["cost"]["max"]["amount"] == "4.8000",
        )
    nb = est(budget=None).to_dict()["budget"]
    check(
        "U14",
        "no budget policy -> headroom unknown, never within",
        nb["policy_id"] is None
        and nb["policy_headroom"]
        == {"status": "unknown", "limit": None, "unknown_reason": "budget_policy_unavailable"},
    )
    eur = est(budget=budget(currency="EUR")).to_dict()["budget"]["policy_headroom"]
    check(
        "U15",
        "a policy in another currency -> unknown currency_mismatch (no FX guess)",
        eur["status"] == "unknown"
        and eur["unknown_reason"] == "currency_mismatch"
        and eur["limit"] == {"amount": "20", "currency": "EUR"},
    )
    job = est(rate_profile=rate(currency="EUR"), budget=budget(currency="EUR")).to_dict()["budget"]
    check(
        "U16",
        "a job max_cost in another currency -> unknown currency_mismatch",
        job["job_max_cost"]["status"] == "unknown"
        and job["job_max_cost"]["unknown_reason"] == "currency_mismatch"
        and job["policy_headroom"]["status"] == "within",
    )
    amounts = [
        est(**o).to_dict()["cost"]
        for o in ({}, {"throughput": None}, {"budget": None}, {"model": None})
    ]
    check(
        "U17",
        "no estimate amount is ever zero",
        all(
            Decimal(c["max"]["amount"]) > 0
            and (c["min"] is None or Decimal(c["min"]["amount"]) > 0)
            for c in amounts
        ),
    )


# ---------------------------------------------------------------------------------------------
# B: budgets
# ---------------------------------------------------------------------------------------------


def part_r() -> None:
    """Rounding: an estimated amount is rounded UP, so a positive rate is never priced at zero
    and a cost just above a limit is never rounded down into it."""
    tiny = est(
        rate_profile=rate(rate_amount=Decimal("0.000001")),
        config=resolved(**{"budget.max_wall_clock_seconds": 60}),
        throughput=throughput(tokens_per_second=10**9),
    ).to_dict()["cost"]
    check(
        "R1",
        "a tiny positive rate is never priced at zero (max)",
        tiny["max"]["amount"] == "0.0001",
    )
    check(
        "R2",
        "a tiny positive rate is never priced at zero (min)",
        tiny["min"]["amount"] == "0.0001",
    )
    flip = est(
        rate_profile=rate(rate_amount=Decimal("0.0066")),
        config=resolved(**{"budget.max_wall_clock_seconds": 60}),
        budget=budget(total=Decimal("0.0001"), reserved=Decimal("0")),
    ).to_dict()
    check(
        "R3",
        "0.00011 rounds up to 0.0002 and exceeds a 0.0001 headroom (never rounded down into it)",
        flip["cost"]["max"]["amount"] == "0.0002"
        and flip["budget"]["policy_headroom"]["status"] == "exceeds",
    )
    for tag, bad in (("R4", Decimal("NaN")), ("R5", Decimal("Infinity")), ("R6", 2.4)):
        check(
            tag,
            f"a non-finite or non-Decimal rate ({bad!r}) -> BLOCKED rate_profile_invalid",
            blocked_code(est(rate_profile=rate(rate_amount=bad))) == "rate_profile_invalid",
        )


def part_b() -> None:
    d = est().to_dict()["budget"]
    check(
        "B1",
        "within headroom (4.80 <= 100 - 80)",
        d["policy_id"] == POLICY
        and d["policy_headroom"]
        == {
            "status": "within",
            "limit": {"amount": "20", "currency": "USD"},
            "unknown_reason": None,
        },
    )
    check(
        "B2",
        "within the job max_cost (4.80 <= 10.5)",
        d["job_max_cost"]
        == {
            "status": "within",
            "limit": {"amount": "10.5", "currency": "USD"},
            "unknown_reason": None,
        },
    )
    over = est(budget=budget(reserved=Decimal("97"))).to_dict()
    check(
        "B3",
        "above headroom (4.80 > 3) -> exceeds, the cost not clipped",
        over["budget"]["policy_headroom"]["status"] == "exceeds"
        and over["cost"]["max"]["amount"] == "4.8000"
        and over["budget"]["policy_headroom"]["limit"]["amount"] == "3",
    )
    at = est(budget=budget(reserved=Decimal("95.2"))).to_dict()["budget"]["policy_headroom"][
        "status"
    ]
    check("B4", "exactly at the headroom is within", at == "within")
    pricey = est(rate_profile=rate(rate_amount=Decimal("6"))).to_dict()
    check(
        "B5",
        "above the job max_cost (12 > 10.5) -> exceeds, not clipped",
        pricey["budget"]["job_max_cost"]["status"] == "exceeds"
        and pricey["cost"]["max"]["amount"] == "12.0000",
    )
    full = est(budget=budget(reserved=Decimal("100"))).to_dict()["budget"]["policy_headroom"]
    check(
        "B6",
        "a fully reserved policy (headroom 0) -> exceeds, never free",
        full["status"] == "exceeds" and full["limit"]["amount"] == "0",
    )


# ---------------------------------------------------------------------------------------------
# S: an estimate is not a settlement
# ---------------------------------------------------------------------------------------------


def _settles(amount: Any) -> bool:
    from app.services.cost_per_success_calculator import AttemptCost

    try:
        AttemptCost(request_id="r1", outcome="pass", settled_cost=amount)
    except Exception:  # noqa: BLE001
        return False
    return True


def part_s() -> None:
    r = est()
    blocked = est(rate_profile=None)
    check(
        "S1",
        "estimate and blocked estimate are both kind estimate",
        r.to_dict()["kind"] == "estimate" and blocked.to_dict()["kind"] == "estimate",
    )
    check(
        "S2",
        "amounts are EstimatedMoney, not Decimal",
        type(r.cost_max) is ce.EstimatedMoney
        and not isinstance(r.cost_max, Decimal)
        and not isinstance(r.cost_min, Decimal),
    )
    check(
        "S3",
        "FTF-1304's settlement boundary refuses an estimated amount",
        not _settles(r.cost_max) and not _settles(r.cost_min),
    )
    check(
        "S3b", "...and accepts a real Decimal (the check discriminates)", _settles(Decimal("4.80"))
    )
    defs = json.loads(SCHEMA_PATH.read_text())["$defs"]
    d = r.to_dict()
    for tag, mutate in (
        ("S4", lambda x: x.update(kind="settlement")),
        ("S5", lambda x: x.update(settled_cost="4.8")),
        ("S6", lambda x: x["cost"].update(settled="4.8")),
    ):
        bad = copy.deepcopy(d)
        mutate(bad)
        check(
            tag,
            "08-domain refuses an estimate dressed as a settlement",
            not t3.validate(defs["EstimateResult"], defs, bad),
        )


# ---------------------------------------------------------------------------------------------
# P: the provider
# ---------------------------------------------------------------------------------------------


def part_p(tmp: Path) -> None:
    root = tmp / "approved-p"
    work = root / "w"
    work.mkdir(parents=True)
    real = os.path.realpath(work)
    prov = t3.provider(str(work), (str(root),), t3.host_for(real))
    check(
        "P1",
        "estimate is a coroutine on the provider",
        asyncio.iscoroutinefunction(lp.LocalNvidiaProvider.estimate),
    )
    r = asyncio.run(prov.estimate(request()))
    check(
        "P2",
        f"AVAILABLE machine -> estimate on the probed device (got {getattr(r, 'code', r)!r})",
        isinstance(r, ce.ComputeEstimate) and r.device["uuid"] == A100_UUID,
    )
    check(
        "P3",
        "device memory comes from the probe",
        isinstance(r, ce.ComputeEstimate)
        and r.memory_fit["device_memory_free_bytes"] == 81000 * MIB,
    )
    h = t3.host_for(real)
    del h.commands["nvidia-smi"]
    b = asyncio.run(t3.provider(str(work), (str(root),), h).estimate(request()))
    check(
        "P4",
        "no GPU stack -> BlockedEstimate, blocked_external, the probe's code",
        isinstance(b, ce.BlockedEstimate)
        and b.blocked_external is True
        and b.code == "nvidia_smi_not_found"
        and b.kind == "estimate",
    )
    h2 = t3.host_for(real)
    h2.commands["nvidia-smi"] = nv.CommandResult(
        0, t3.t5.SMI_A100.replace("535.104.05", "470.57.02"), ""
    )
    b2 = t3.provider(str(work), (str(root),), h2).estimate_now(request())
    check(
        "P5",
        "a BLOCKED machine with a GPU (old driver) -> BlockedEstimate, not external",
        isinstance(b2, ce.BlockedEstimate)
        and b2.blocked_external is False
        and b2.code == "driver_incompatible"
        and "470.57.02" in b2.detail,
    )
    b3 = t3.provider(str(tmp), (str(root),), t3.host_for(real)).estimate_now(request())
    check(
        "P6",
        "an unapproved work dir -> BlockedEstimate",
        isinstance(b3, ce.BlockedEstimate) and b3.code == "local_path_not_approved",
    )
    check(
        "P7",
        "an unknown device -> device_not_in_inventory",
        blocked_code(prov.estimate_now(request(device_uuid="GPU-nope")))
        == "device_not_in_inventory",
    )
    # FTF-0705-F1: a two-card machine whose torch probe sees the same two cards (A100, T400).
    h3 = t3.two_device_host(real)
    two = t3.provider(str(work), (str(root),), h3)
    inv = two.validate_now()
    t400 = next((x.uuid for x in getattr(inv, "devices", ()) if not x.qualified), None)
    check(
        "P8",
        "an unqualified device of the inventory -> device_not_qualified",
        t400 is not None
        and blocked_code(two.estimate_now(request(device_uuid=t400))) == "device_not_qualified",
    )
    # invalid requests
    for tag, bad in (
        ("P9", "not a request"),
        ("P10", request(device_uuid=7)),
        ("P11", request(as_of=NOW.replace(tzinfo=None))),
        ("P12", request(as_of="2026-12-01")),
        ("P13", request(train_record_count=0)),
        ("P14", request(train_record_count=True)),
        ("P15", request(throughput=throughput(tokens_per_second=0))),
        ("P16", request(throughput=throughput(tokens_per_second=1.5))),
        ("P17", request(config={"doc": {}})),
    ):
        check(
            tag,
            "a malformed request -> invalid_estimate_request",
            blocked_code(ce.estimate_compute((device(),), bad)) == "invalid_estimate_request",
        )
    check(
        "P18",
        "the smallest well-formed counts are accepted",
        isinstance(
            est(train_record_count=1, throughput=throughput(tokens_per_second=1)),
            ce.ComputeEstimate,
        ),
    )
    cfg = resolved()
    tampered = schema.ResolvedTrainingConfig(doc=cfg.doc, config_sha256="0" * 64)
    check(
        "P19",
        "a config that no longer matches its sha256 -> config_integrity_failed",
        blocked_code(est(config=tampered)) == "config_integrity_failed",
    )
    check(
        "P20",
        "model facts of another artifact -> model_facts_mismatch",
        blocked_code(est(model=model(artifact_id="a2222222-1111-4111-8111-111111111111")))
        == "model_facts_mismatch",
    )
    check(
        "P20b",
        "the model artifact id is matched exactly (no case folding)",
        blocked_code(est(model=model(artifact_id=ART.upper()))) == "model_facts_mismatch",
    )
    check(
        "P21",
        "every blocked code is a declared one",
        {blocked_code(x) for x in (est(rate_profile=None), est(model=model(artifact_id="x")))}
        <= set(ce.ESTIMATE_BLOCKED_CODES),
    )
    bd = est(rate_profile=None).to_dict()
    check(
        "P22",
        "a blocked estimate shows its code and detail",
        bd
        == {
            "kind": "estimate",
            "provider": "local_nvidia",
            "status": "BLOCKED",
            "code": "rate_profile_unavailable",
            "detail": "no dated rate profile was found",
            "blocked_external": False,
        },
    )


# ---------------------------------------------------------------------------------------------
# C: contract
# ---------------------------------------------------------------------------------------------


def part_c(tmp: Path) -> None:
    defs = json.loads(SCHEMA_PATH.read_text())["$defs"]
    check(
        "C1",
        "EstimateBlockedCode equals module",
        defs["EstimateBlockedCode"]["enum"] == list(ce.ESTIMATE_BLOCKED_CODES),
    )
    check(
        "C2",
        "EstimateUnknownReason equals module",
        defs["EstimateUnknownReason"]["enum"] == list(ce.UNKNOWN_REASONS),
    )
    check(
        "C3",
        "MemoryFitStatus equals module",
        defs["MemoryFitStatus"]["enum"] == list(ce.MEMORY_FIT_STATUSES),
    )
    check(
        "C4",
        "kind and rule version consts",
        defs["EstimateKind"]["const"] == ce.ESTIMATE_KIND
        and defs["ComputeEstimate"]["properties"]["rule_version"]["const"]
        == ce.ESTIMATE_RULE_VERSION,
    )
    er = defs["EstimateResult"]
    reals = [
        est(),
        est(model=None),
        est(budget=None),
        est(throughput=None),
        est(rate_profile=rate(verified_at=None, expires_at=None)),
        est(budget=budget(currency="EUR")),
    ]
    for i, x in enumerate(reals):
        check(
            "C5",
            f"a real estimate validates against 08-domain ({i})",
            t3.validate(er, defs, x.to_dict()),
        )
    root = tmp / "approved-c"
    (root / "w").mkdir(parents=True)
    h = t3.host_for(os.path.realpath(root / "w"))
    del h.commands["nvidia-smi"]
    blocked_real = [
        est(rate_profile=None),
        est(rate_profile=rate(expires_at=NOW)),
        t3.provider(str(root / "w"), (str(root),), h).estimate_now(request()),
    ]
    for i, x in enumerate(blocked_real):
        check("C6", f"a real blocked estimate validates ({i})", t3.validate(er, defs, x.to_dict()))
    base = est().to_dict()
    for tag, mutate in (
        ("C7", lambda d: d.update(status="SETTLED")),
        ("C8", lambda d: d["memory_fit"].update(status="probably")),
        ("C9", lambda d: d["cost"]["max"].update(amount="-1")),
        ("C10", lambda d: d["device"].update(count=2)),
        ("C11", lambda d: d["duration"].update(unknown_reason="guessed")),
        ("C12", lambda d: d["rate_profile"].update(rate_unit="per_input_token")),
        ("C13", lambda d: d.pop("inputs_sha256")),
        ("C14", lambda d: d["budget"]["policy_headroom"].update(status="free")),
    ):
        bad = copy.deepcopy(base)
        mutate(bad)
        check(tag, "a tampered estimate is refused", not t3.validate(er, defs, bad))
    api = yaml.safe_load(OPENAPI_PATH.read_text())
    op = api["x-compute-provider"]["operations"].get("estimate", {})
    check(
        "C15",
        "08-interface declares estimate with its result union, owner FTF-0806",
        op.get("result", "").endswith("EstimateResult") and op.get("owner") == "FTF-0806",
    )
    local = api["x-compute-provider"]["providers"]["local_nvidia"]
    check(
        "C16",
        "the declared estimate module and entry exist",
        (ROOT / local["estimate_module"]).is_file()
        and local["estimate_worker_entry"] == "python -m workers.training compute-estimate",
    )
    check("C17", "zero HTTP paths (internal worker contract only)", api["paths"] == {})


# ---------------------------------------------------------------------------------------------
# W: wiring through the worker entry
# ---------------------------------------------------------------------------------------------


def _run_entry(
    argv: list[str], env: dict[str, str], host: Any, loader: Any
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        saved = entry._stored_inputs_loader
        if loader is not None:
            entry._stored_inputs_loader = lambda environ: loader
        try:
            code = entry.main(argv, env, host)
        finally:
            entry._stored_inputs_loader = saved
    return code, out.getvalue(), err.getvalue()


def part_w(tmp: Path) -> None:
    root = tmp / "approved-w"
    work = root / "w"
    work.mkdir(parents=True)
    real = os.path.realpath(work)
    env = {
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(root),
        "SOVRA_TRAINING_WORK_DIR": str(work),
        "SOVRA_STORAGE_S3_BUCKET": "sovra-artifacts",
        "SOVRA_STORAGE_S3_ENDPOINT": "http://minio:9000",
    }
    org, proj, exp, cp = (str(uuid.uuid4()) for _ in range(4))
    seen: list[Any] = []

    def loader(organization_id: Any, **ids: Any) -> Any:
        seen.append((organization_id, ids))
        return SimpleNamespace(config=resolved(), budget=budget(), rate_profile=rate())

    facts = tmp / "facts.json"
    facts.write_text(
        json.dumps(
            {
                "model": {
                    **{k: v for k, v in model().__dict__.items()},
                    "method_support": ["lora", "qlora"],
                    "quantization_support": ["nf4"],
                },
                "train_record_count": 1200,
                "throughput": {
                    "tokens_per_second": 2048,
                    "device_name": "NVIDIA A100-SXM4-80GB",
                    "source": "measured",
                    "measured_at": "2026-11-29T00:00:00+00:00",
                },
            }
        )
    )
    argv = [
        "compute-estimate",
        "--organization-id",
        org,
        "--project-id",
        proj,
        "--experiment-id",
        exp,
        "--cost-profile-id",
        cp,
        "--device-uuid",
        A100_UUID,
        "--min-free-storage-gb",
        "1",
    ]
    host = t3.host_for(real)
    original_probe = entry.probe_from_environment
    entry.probe_from_environment = lambda environ: t3.t5.Store()
    try:
        code, out, err = _run_entry([*argv, "--declared-facts", str(facts)], env, host, loader)
        d = json.loads(out) if out else {}
        check(
            "W1",
            f"compute-estimate exits 0 with the estimate (err {err!r})",
            code == 0 and d.get("kind") == "estimate" and d.get("status") == "ESTIMATED",
        )
        check(
            "W2",
            "the stored inputs are read for the canonical ids",
            seen
            and seen[-1]
            == (
                uuid.UUID(org),
                {
                    "project_id": uuid.UUID(proj),
                    "experiment_id": uuid.UUID(exp),
                    "cost_profile_id": uuid.UUID(cp),
                },
            ),
        )
        check(
            "W3",
            "declared facts reach the estimate (memory fit, minimum duration)",
            d.get("memory_fit", {}).get("status") == "fits"
            and d.get("duration", {}).get("min_seconds") == 3600,
        )
        code, out, _ = _run_entry(argv, env, host, loader)
        d = json.loads(out) if out else {}
        check(
            "W4",
            "without declared facts the parts are unknown, still exit 0",
            code == 0
            and d["memory_fit"]["status"] == "unknown"
            and d["duration"]["min_seconds"] is None,
        )
        check(
            "W5",
            "the entry stamps a real, timezone-aware as_of",
            d.get("as_of", "").endswith("+00:00"),
        )
        code, out, _ = _run_entry(
            [*argv[:-4], "--device-uuid", "GPU-nope", "--min-free-storage-gb", "1"],
            env,
            host,
            loader,
        )
        check(
            "W6",
            "a BLOCKED estimate exits 3",
            code == 3 and json.loads(out)["code"] == "device_not_in_inventory",
        )
        hb = t3.host_for(real)
        del hb.commands["nvidia-smi"]
        code, out, _ = _run_entry(argv, env, hb, loader)
        check(
            "W7",
            "no GPU -> BLOCKED exit 3, blocked_external",
            code == 3 and json.loads(out)["blocked_external"] is True,
        )
        for tag, args, note in (
            ("W8", [a if a != org else org.upper() for a in argv], "a non-canonical id"),
            ("W9", [a if a != proj else "nope" for a in argv], "a malformed id"),
            ("W10", [*argv, "--declared-facts", str(tmp / "missing.json")], "a missing facts file"),
        ):
            code, out, err = _run_entry(args, env, host, loader)
            check(
                tag,
                f"{note} is a usage error (exit 2)",
                code == 2 and out == "" and "USAGE_ERROR" in err,
            )
        for i, bad in enumerate(
            (
                [1],
                {"extra": 1},
                {"model": {"artifact_id": ART}},
                {"model": {**json.loads(facts.read_text())["model"], "parameter_count": 0}},
                {"model": {**json.loads(facts.read_text())["model"], "parameter_count": "7b"}},
                {"throughput": {"tokens_per_second": 1}},
                {
                    "throughput": {
                        **json.loads(facts.read_text())["throughput"],
                        "measured_at": "2026-11-29T00:00:00",
                    }
                },
            )
        ):
            f = tmp / f"bad{i}.json"
            f.write_text(json.dumps(bad))
            code, out, err = _run_entry([*argv, "--declared-facts", str(f)], env, host, loader)
            check("W11", f"malformed declared facts {i} are a usage error", code == 2 and out == "")
        only_count = tmp / "count.json"
        only_count.write_text(json.dumps({"train_record_count": 5}))
        code, out, _ = _run_entry([*argv, "--declared-facts", str(only_count)], env, host, loader)
        check(
            "W12",
            "a partial facts file is accepted (model unknown)",
            code == 0 and json.loads(out)["memory_fit"]["status"] == "unknown",
        )
        tiny = tmp / "tiny.json"
        tiny.write_text(
            json.dumps({"model": {**json.loads(facts.read_text())["model"], "parameter_count": 1}})
        )
        code, out, _ = _run_entry([*argv, "--declared-facts", str(tiny)], env, host, loader)
        check(
            "W12b",
            "the smallest positive parameter count is accepted",
            code == 0 and json.loads(out)["memory_fit"]["status"] == "fits",
        )

        def refusing(organization_id: Any, **ids: Any) -> Any:
            raise ValueError("training experiment refused: not_found")

        code, out, err = _run_entry(argv, env, host, refusing)
        check(
            "W13",
            "a refused experiment is a usage error naming its code",
            code == 2 and "not_found" in err,
        )
        code, out, err = _run_entry(
            argv,
            {k: v for k, v in env.items() if k != "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS"},
            host,
            loader,
        )
        check(
            "W14",
            "no approved roots -> BLOCKED exit 3",
            code == 3 and json.loads(out)["code"] == "no_approved_local_roots",
        )
        code, out, err = _run_entry(argv, env, host, None)
        check(
            "W15",
            "with no loader injected, the database binding is used (no URL -> usage error)",
            code == 2 and "SOVRA_DATABASE_URL" in err,
        )
    finally:
        entry.probe_from_environment = original_probe
    for symbol in ("estimate_compute", "estimate"):
        callers = [c for c in find_callers(symbol, SOURCE_ROOTS) if "test" not in c]
        check(
            "W16",
            f"{symbol} has a non-test caller on the live path ({callers})",
            any(c.endswith(("local_nvidia_provider.py", "__main__.py")) for c in callers),
        )


# ---------------------------------------------------------------------------------------------
# D: the database binding (getters replaced; the tenant-scoped unit of work is the real one's shape)
# ---------------------------------------------------------------------------------------------


def part_d() -> None:
    from workers.training import compute_estimate_binding as binding

    from app.budget.budget_policy_crud import BudgetPolicyNotFoundError
    from app.costs.cost_profile_crud import CostProfileNotFoundError
    from app.training.training_experiment_store import TrainingExperimentError

    org, proj, exp, cp = (uuid.uuid4() for _ in range(4))
    cfg = resolved()
    calls: list[Any] = []
    row = SimpleNamespace(
        id=uuid.UUID(RATE_ID),
        profile_type="local_hardware",
        rate_unit="per_gpu_hour",
        rate_amount=Decimal("2.40"),
        currency="USD",
        source="worksheet",
        rate_recorded_at=NOW - timedelta(days=3),
        verified_at=None,
        expires_at=NOW + timedelta(days=3),
    )
    policy = SimpleNamespace(
        id=uuid.UUID(POLICY),
        row_version=4,
        currency="USD",
        scopes_json=["training"],
        total_amount=Decimal("50"),
        reserved_amount=Decimal("5"),
    )
    state = {
        "policy": policy,
        "profile": row,
        "experiment": SimpleNamespace(config_json=cfg.doc, config_sha256=cfg.config_sha256),
    }

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        calls.append(("session", factory, context.organization_id))
        yield "session"

    def get_exp(session: Any, context: Any, project_id: Any, experiment_id: Any) -> Any:
        calls.append(("experiment", session, context.organization_id, project_id, experiment_id))
        if isinstance(state["experiment"], Exception):
            raise state["experiment"]
        return state["experiment"]

    def get_policy(session: Any, context: Any, project_id: Any) -> Any:
        calls.append(("policy", session, project_id))
        if state["policy"] is None:
            raise BudgetPolicyNotFoundError(str(project_id))
        return state["policy"]

    def get_profile(session: Any, context: Any, profile_id: Any) -> Any:
        calls.append(("profile", session, profile_id))
        if state["profile"] is None:
            raise CostProfileNotFoundError(str(profile_id))
        return state["profile"]

    saved = (
        binding.tenant_scoped_session_for,
        binding.get_training_experiment,
        binding.get_budget_policy,
        binding.get_cost_profile,
    )
    (
        binding.tenant_scoped_session_for,
        binding.get_training_experiment,
        binding.get_budget_policy,
        binding.get_cost_profile,
    ) = scoped, get_exp, get_policy, get_profile
    try:
        out = binding.load_estimate_inputs(
            "factory", org, project_id=proj, experiment_id=exp, cost_profile_id=cp
        )
        check(
            "D1",
            "one tenant-scoped unit of work for the organization, all reads inside it",
            calls[0] == ("session", "factory", org)
            and calls[1:]
            == [
                ("experiment", "session", org, proj, exp),
                ("policy", "session", proj),
                ("profile", "session", cp),
            ],
        )
        check("D2", "the stored config is mapped as is", out.config == cfg)
        check(
            "D3",
            "the budget policy is mapped field for field",
            out.budget
            == schema.BudgetFacts(
                policy_id=POLICY,
                row_version=4,
                currency="USD",
                scopes=("training",),
                total=Decimal("50"),
                reserved=Decimal("5"),
            ),
        )
        check(
            "D4",
            "the cost profile is mapped field for field (effective_at = rate_recorded_at)",
            out.rate_profile
            == ce.RateProfile(
                profile_id=RATE_ID,
                profile_type="local_hardware",
                rate_unit="per_gpu_hour",
                rate_amount=Decimal("2.40"),
                currency="USD",
                source="worksheet",
                effective_at=NOW - timedelta(days=3),
                verified_at=None,
                expires_at=NOW + timedelta(days=3),
            ),
        )
        state["policy"], state["profile"] = None, None
        out = binding.load_estimate_inputs(
            "factory", org, project_id=proj, experiment_id=exp, cost_profile_id=cp
        )
        check(
            "D5",
            "no policy -> None, no profile -> None (never a default)",
            out.budget is None and out.rate_profile is None,
        )
        check(
            "D6",
            "...and the estimate then reports them unknown / BLOCKED",
            blocked_code(est(rate_profile=out.rate_profile)) == "rate_profile_unavailable",
        )
        state["experiment"] = TrainingExperimentError("not_found")
        try:
            binding.load_estimate_inputs(
                "factory", org, project_id=proj, experiment_id=exp, cost_profile_id=cp
            )
        except ValueError as exc:
            check(
                "D7",
                "a refused experiment is a ValueError naming its code",
                "not_found" in str(exc),
            )
        else:
            check("D7", "a refused experiment is a ValueError naming its code", False)
    finally:
        (
            binding.tenant_scoped_session_for,
            binding.get_training_experiment,
            binding.get_budget_policy,
            binding.get_cost_profile,
        ) = saved
    try:
        binding.session_factory_from_environment({})
    except ValueError as exc:
        check("D8", "no database URL is refused", "SOVRA_DATABASE_URL" in str(exc))
    else:
        check("D8", "no database URL is refused", False)
    factory = binding.session_factory_from_environment({"SOVRA_DATABASE_URL": "sqlite://"})
    check(
        "D9",
        "a URL gives a session factory bound to it",
        str(factory.kw["bind"].url) == "sqlite://",
    )


# ---------------------------------------------------------------------------------------------
# F: fault injection -- each protection removed turns its clause RED
# ---------------------------------------------------------------------------------------------


def load_copy(patches: list[tuple[str, str]], name: str) -> ModuleType:
    text = MODULE_PATH.read_text()
    for old, new in patches:
        if text.count(old) != 1:
            raise AssertionError(f"patch target not found exactly once: {old!r}")
        text = text.replace(old, new)
    spec = importlib.util.spec_from_loader(name, loader=None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    exec(compile(text, str(MODULE_PATH), "exec"), module.__dict__)  # noqa: S102
    return module


def clauses(m: Any) -> dict[str, bool]:
    """The negative clauses, as predicates over a module (True = the clause holds)."""

    def e(**over: Any) -> Any:
        return m.estimate_compute((device(), T4), request(m, **over))

    def d(**over: Any) -> dict[str, Any]:
        return e(**over).to_dict()

    def code(**over: Any) -> Any:
        r = e(**over)
        return r.code if getattr(r, "status", None) == "BLOCKED" else None

    return {
        "missing rate -> BLOCKED": code(rate_profile=None) == "rate_profile_unavailable",
        "zero rate -> BLOCKED": code(rate_profile=rate(m, rate_amount=Decimal("0")))
        == "rate_profile_zero",
        "wrong unit -> BLOCKED": code(rate_profile=rate(m, rate_unit="per_hour"))
        == "rate_profile_wrong_unit",
        "not-yet-effective -> BLOCKED": code(
            rate_profile=rate(m, effective_at=NOW + timedelta(days=1))
        )
        == "rate_profile_not_yet_effective",
        "expired -> BLOCKED": code(rate_profile=rate(m, expires_at=NOW)) == "rate_profile_expired",
        "no model -> memory unknown": d(model=None)["memory_fit"]["status"] == "unknown",
        "no throughput -> min unknown": d(throughput=None)["duration"]["min_seconds"] is None,
        "no budget -> unknown": d(budget=None)["budget"]["policy_headroom"]["status"] == "unknown",
        "currency mismatch -> unknown": d(budget=budget(currency="EUR"))["budget"][
            "policy_headroom"
        ]["status"]
        == "unknown",
        "above headroom -> exceeds": d(budget=budget(reserved=Decimal("99")))["budget"][
            "policy_headroom"
        ]["status"]
        == "exceeds",
        "not clipped": d(budget=budget(reserved=Decimal("99")))["cost"]["max"]["amount"]
        == "4.8000",
        "not a settlement": not _settles(e().cost_max),
        "kind estimate": d()["kind"] == "estimate" and d(rate_profile=None)["kind"] == "estimate",
        "unknown device refused": code(device_uuid="GPU-nope") == "device_not_in_inventory",
        "rounded up, never to zero": m.estimate_compute(
            (device(),),
            request(
                m,
                rate_profile=rate(m, rate_amount=Decimal("0.000001")),
                config=resolved(**{"budget.max_wall_clock_seconds": 60}),
            ),
        ).to_dict()["cost"]["max"]["amount"]
        == "0.0001",
        "unqualified device refused": m.estimate_compute(
            (device(qualified=False),), request(m)
        ).status
        == "BLOCKED",
    }


FAULTS: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "F1",
        "missing rate -> BLOCKED",
        [
            (
                '    if rate is None:\n        return _blocked("rate_profile_unavailable"',
                '    if rate is None and False:\n        return _blocked("rate_profile_unavailable"',
            )
        ],
    ),
    (
        "F2",
        "zero rate -> BLOCKED",
        [("    if rate.rate_amount <= 0:", "    if rate.rate_amount < 0:")],
    ),
    (
        "F3",
        "wrong unit -> BLOCKED",
        [
            (
                "rate.profile_type != LOCAL_RATE_TYPE or rate.rate_unit != LOCAL_RATE_UNIT",
                "rate.profile_type != LOCAL_RATE_TYPE",
            )
        ],
    ),
    (
        "F4",
        "not-yet-effective -> BLOCKED",
        [("    if rate.effective_at > as_of:", "    if False:")],
    ),
    ("F5", "expired -> BLOCKED", [("rate.expires_at <= as_of", "rate.expires_at < as_of")]),
    (
        "F6",
        "no model -> memory unknown",
        [
            (
                '    if model is None:\n        return {**fit, "status": "unknown"',
                '    if model is None:\n        return {**fit, "status": "fits"',
            )
        ],
    ),
    (
        "F7",
        "no throughput -> min unknown",
        [('        return None, "throughput_unavailable"', "        return 0, None")],
    ),
    (
        "F8",
        "no budget -> unknown",
        [
            (
                '        return {"status": "unknown", "limit": None, "unknown_reason": missing}',
                '        return {"status": "within", "limit": None, "unknown_reason": None}',
            )
        ],
    ),
    (
        "F9",
        "currency mismatch -> unknown",
        [("    if currency != cost.currency:", "    if False:")],
    ),
    (
        "F10",
        "above headroom -> exceeds",
        [('    status = "exceeds" if cost.amount > limit else "within"', '    status = "within"')],
    ),
    (
        "F11",
        "not clipped",
        [
            (
                "    cost_max = EstimatedMoney(_money(hourly * max_seconds / SECONDS_PER_HOUR), rate.currency)",
                "    cost_max = EstimatedMoney(min(_money(hourly * max_seconds / SECONDS_PER_HOUR), Decimal(job_limit_cap)), rate.currency)",
            ),
            (
                "    hourly = rate.rate_amount * device.count\n",
                "    hourly = rate.rate_amount * device.count\n    job_limit_cap = '1'\n",
            ),
        ],
    ),
    (
        "F12",
        "not a settlement",
        [
            (
                "class EstimatedMoney:",
                "class EstimatedMoney(Decimal):  # type: ignore[misc]\n    def __new__(cls, amount, currency):\n        obj = Decimal.__new__(cls, amount)\n        object.__setattr__(obj, 'currency', currency)\n        return obj\n\n    def __init__(self, amount, currency):\n        pass\n\n    @property\n    def amount(self):\n        return Decimal(self)\n\n\nclass _Unused:",
            ),
            ("@dataclass(frozen=True)\nclass EstimatedMoney", "class EstimatedMoney"),
        ],
    ),
    (
        "F13",
        "kind estimate",
        [
            (
                '    kind: Literal["estimate"] = "estimate"\n    status: Literal["BLOCKED"] = "BLOCKED"',
                '    kind: Literal["estimate"] = "settlement"\n    status: Literal["BLOCKED"] = "BLOCKED"',
            )
        ],
    ),
    (
        "F14",
        "unknown device refused",
        [
            (
                "    device = next((d for d in devices if d.uuid == request.device_uuid), None)",
                "    device = next((d for d in devices if d.uuid == request.device_uuid), devices[0])",
            )
        ],
    ),
    ("F15", "unqualified device refused", [("    if not device.qualified:", "    if False:")]),
    (
        "F16",
        "rounded up, never to zero",
        [
            ("rounding=ROUND_CEILING)", "rounding=ROUND_HALF_EVEN)"),
            (
                "from decimal import ROUND_CEILING, Decimal",
                "from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal",
            ),
        ],
    ),
]


def part_f() -> None:
    baseline = clauses(ce)
    check(
        "F0",
        f"every clause holds on the real module ({[k for k, v in baseline.items() if not v]})",
        all(baseline.values()),
    )
    for tag, clause, patches in FAULTS:
        try:
            mutant = load_copy(patches, f"ce_fault_{tag}")
            result = clauses(mutant)[clause]
        except AssertionError as exc:
            check(tag, f"fault patch applies: {exc}", False)
            continue
        except Exception:  # noqa: BLE001  -- a crash is a RED clause too
            result = False
        check(tag, f"removing the protection turns '{clause}' RED", result is False)


def main() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        part_e()
        part_u()
        part_r()
        part_b()
        part_s()
        part_p(tmp)
        part_c(tmp)
        part_w(tmp)
        part_d()
        part_f()
    if t3.FAILURES:
        FAILURES.extend(t3.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FAILED {CID}: {len(FAILURES)} of {CHECKS[0]} checks")
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
