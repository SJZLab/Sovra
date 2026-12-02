#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0703-P1 negative-test proof: the training estimate API. No database or network: the pure
estimate over typed fixture inputs, the store reader with recording stand-ins, and the real
router on a real ASGI test client (the stored path over PostgreSQL 16 through the real
`create_app()` is `tests/integration/test_ftf_0703_estimate.py`).

U  estimate [FTF-0703-U]: per device of the recorded inventory, FTF-0806's own `estimate_compute`
   (independently recomputed and compared field for field); the dated rate with its id, effective
   date and verified flag; duration and cost ranges with every unknown part named; the Section
   70.3 reservation (worst case = rate x wall-clock cap) with the stop-lag headroom unknown.
N  negative acceptance [FTF-0703-N]: no hardware profile, a BLOCKED profile (BLOCKED_EXTERNAL
   exactly when the machine has no NVIDIA GPU, with its FTF-0705 code), a missing / expired /
   zero rate, missing model facts (unknown VRAM need), a memory need that does not fit, no budget
   policy, a negative remaining budget, a job cost cap below the worst case and an unverified rate
   each block the paid start with a stable reason; never a zero, never "within", never free.
I  inputs [FTF-0703-I]: what the estimate was computed from, its digest without the time of
   asking (same inputs -> same digest and numbers; each changed input -> another digest),
   `expected_inputs_sha256` -> `matches_expected` and a blocked paid start, AUTO inputs that
   changed since the config was resolved -> `config_inputs_changed` naming the part.
L  loader [FTF-0703-L]: one tenant-scoped session, the experiment by project, model facts and
   token statistics from the FTF-0702 stores keyed by the artifact's CURRENT digest (never a
   caller's facts), the budget policy and the cost profile mapped field for field; missing ones
   are None, a refused experiment is its code.
R  route [FTF-0703-R]: the 6-role truth table, unauthenticated 401, the strict 4 KiB body,
   identical 404s, the store codes with their statuses, the tenant context from the authorized
   context, a content-free event log.
C  contract [FTF-0703-C]: `07-interface.yaml` declares exactly the router's operation with its
   request, responses and schemas; real estimates validate against `TrainingEstimate`; the paid
   start reasons equal the module's.
W  wiring [FTF-0703-W]: `main.py` mounts the router with the shared resolver and lookup; the real
   `create_app()` serves the operation behind authentication; product_truth_check finds main.py.
F  fault-injected copies of the module, each turning this suite RED.

Run: `uv run python3 tests/tasks/test_ftf_0703.py`
"""

from __future__ import annotations

import ast
import contextlib
import copy
import json
import logging
import os
import re
import sys
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import jsonschema  # noqa: E402
import referencing  # noqa: E402
import test_ftf_0702 as t702  # noqa: E402
import test_ftf_0806 as t806  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from workers.training import auto_config_rule_engine as engine  # noqa: E402
from workers.training import compute_estimation as ce  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import training_config_schema as schema  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    BlockedEnvironment,
    ProbeOutcome,
)

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.budget.budget_policy_crud import BudgetPolicyNotFoundError  # noqa: E402
from app.costs.cost_profile_crud import CostProfileNotFoundError  # noqa: E402
from app.training import training_estimate as est  # noqa: E402
from app.training import training_estimate_routes as routes  # noqa: E402
from app.training.training_experiment_store import TrainingExperimentError  # noqa: E402

CID = "FTF-0703"
FAILURES: list[str] = []
CHECKS = [0]
MODULE_PATH = ROOT / "apps" / "api" / "app" / "training" / "training_estimate.py"
MAIN_PATH = ROOT / "apps" / "api" / "app" / "main.py"
SCHEMA_PATH = ROOT / "packages" / "contracts" / "jsonschema" / "07-domain.schema.json"
SCHEMA_08_PATH = ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json"
OPENAPI_PATH = ROOT / "packages" / "contracts" / "openapi" / "07-interface.yaml"
ESTIMATE = "/api/v1/organizations/{organization_id}/projects/{project_id}/training/estimate"
NOW = t806.NOW
ART, MAN = t806.ART, t806.MAN
EXP_ID = "e7777777-7777-4777-8777-777777777777"
ORG = uuid.UUID("0a000000-0000-4000-8000-00000000000a")
ORG2 = uuid.UUID("0b000000-0000-4000-8000-00000000000b")
PROJECT = uuid.UUID("0c000000-0000-4000-8000-00000000000c")
COST_ID = uuid.UUID(t806.RATE_ID)
A100 = t702.profile(81920)
A100_UUID = A100.gpus[0].uuid


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


# ---------------------------------------------------------------------------------------------
# Fixtures: real FTF-0701 / FTF-0702 resolutions over typed facts
# ---------------------------------------------------------------------------------------------


def facts(**budget_over: Any) -> schema.TrainingConfigFacts:
    return schema.TrainingConfigFacts(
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
        budget=t806.budget(reserved=Decimal("0"), **budget_over),
    )


def tokens(**over: Any) -> engine.TokenStatistics:
    values = {"frozen_manifest_sha256": "a" * 64, "tokenizer_revision": "rev1"}
    values.update(over)
    return t702.tokens_for(t702.lengths(1200), **values)


def auto_inputs(**over: Any) -> engine.AutoInputs:
    values: dict[str, Any] = {"model": t806.model(), "hardware": A100, "tokens": tokens()}
    values.update(over)
    return engine.AutoInputs(**values)


class Provider:
    def __init__(self, ai: engine.AutoInputs) -> None:
        self.ai = ai

    def auto_inputs(self, **_: str) -> engine.AutoInputs:
        return self.ai


def auto_config(**body_over: Any) -> schema.ResolvedTrainingConfig:
    """A real FTF-0702 AUTO resolution (the engine over the same typed inputs)."""
    full = t806.body(**body_over)
    body = {k: v for k, v in full.items() if k not in engine.ENGINE_OWNED_KEYS}
    body.update(
        {
            "mode": "auto",
            "auto_rule_version": "auto_rules.v1",
            "sequence_length_policy": "fit_longest",
        }
    )
    request = engine.parse_auto_training_config_request(body)
    return engine.resolve_auto_training_config(request, facts(), Provider(auto_inputs()))


def stored(**over: Any) -> est.StoredInputs:
    values: dict[str, Any] = {
        "experiment_id": EXP_ID,
        "experiment_version": 3,
        "config": t806.resolved(),
        "auto": auto_inputs(),
        "rate": t806.rate(),
        "rate_row_version": 2,
        "budget": t806.budget(),
    }
    values.update(over)
    return est.StoredInputs(**values)


def build(m: Any = est, s: Any = None, *, as_of: Any = NOW, expected: Any = None) -> dict[str, Any]:
    return m.build_training_estimate(
        stored() if s is None else s, as_of=as_of, expected_inputs_sha256=expected
    )


def independent(s: est.StoredInputs, device_uuid: str, as_of: Any = NOW) -> Any:
    """FTF-0806's estimate of one device, computed here from the same stored inputs."""
    inventory = lp._inventory(s.auto.hardware).devices
    return ce.estimate_compute(
        inventory,
        ce.EstimateRequest(
            device_uuid=device_uuid,
            config=s.config,
            rate_profile=s.rate,
            budget=s.budget,
            as_of=as_of,
            model=s.auto.model,
            train_record_count=None if s.auto.tokens is None else s.auto.tokens.record_count,
            throughput=None,
        ),
    )


def device_reasons(body: dict[str, Any], index: int = 0) -> list[str]:
    return body["devices"][index]["paid_start"]["reasons"]


def blocked_env(code: str) -> BlockedEnvironment:
    return BlockedEnvironment(
        status="BLOCKED",
        failed_probe="nvidia_smi",
        code=code,
        detail=f"probe failed: {code}",
        failed_probes=("nvidia_smi",),
        probes=(ProbeOutcome(probe="nvidia_smi", status="failed", code=code),),
    )


# ---------------------------------------------------------------------------------------------
# U: the estimate
# ---------------------------------------------------------------------------------------------


def part_u(m: Any = est) -> None:
    s = stored()
    body = build(m, s)
    check(
        "U1",
        f"one ESTIMATED answer of kind estimate ({body.get('status')})",
        body["status"] == "ESTIMATED" and body["kind"] == "estimate" and body["blocked"] is None,
    )
    check(
        "U1",
        "estimator version and time of asking",
        body["estimator_version"] == "training_estimate.v1" and body["as_of"] == NOW.isoformat(),
    )
    want = independent(s, A100_UUID).to_dict()
    check(
        "U2",
        "the device estimate is FTF-0806's estimate_compute of the recorded device, field for field",
        len(body["devices"]) == 1 and body["devices"][0]["estimate"] == want,
    )
    got = body["devices"][0]["estimate"]
    check(
        "U2",
        "priced by the dated rate with its id and effective date",
        got["cost"]["rate_profile_id"] == t806.RATE_ID
        and got["cost"]["rate_effective_at"] == (NOW - timedelta(days=30)).isoformat(),
    )
    check(
        "U2",
        "the worst case is the rate x the config's wall-clock cap (2.40 x 2h)",
        got["cost"]["max"] == {"amount": "4.8000", "currency": "USD"},
    )
    check(
        "U2",
        "the memory need comes from the stored model facts (7B on 80 GB fits)",
        got["memory_fit"]["status"] == "fits" and got["memory_fit"]["required_bytes"] > 0,
    )
    check(
        "U3",
        "no measured throughput: duration and cost minimum unknown, never zero",
        got["duration"]["min_seconds"] is None
        and got["cost"]["min"] is None
        and got["duration"]["max_seconds"] == 7200,
    )
    check(
        "U3",
        "calibration is shown as unknown with its reason",
        body["calibration"] == {"status": "unknown", "measured_devices": 0, "devices": 1}
        and body["devices"][0]["calibration"]
        == {"status": "unknown", "unknown_reason": "calibration_unavailable"},
    )
    check(
        "U3",
        f"every part that is not a number is named with its reason ({body['devices'][0].get('unknowns')})",
        body["devices"][0]["unknowns"]
        == [
            {"part": "duration.min", "reason": "throughput_unavailable"},
            {"part": "cost.min", "reason": "throughput_unavailable"},
            {"part": "reservation.stop_lag_headroom", "reason": "stop_lag_controls_unavailable"},
        ],
    )
    check(
        "U4",
        "the Section 70.3 reservation: worst-case committed cost, its rule, stop-lag headroom unknown",
        body["devices"][0]["reservation"]
        == {
            "worst_case_committed_cost": {"amount": "4.8000", "currency": "USD"},
            "rule": "rate x budget.max_wall_clock_seconds",
            "stop_lag_headroom": {
                "status": "unknown",
                "unknown_reason": "stop_lag_controls_unavailable",
            },
        },
    )
    check(
        "U5",
        f"everything known but the stop-lag headroom: that alone blocks ({device_reasons(body)})",
        body["devices"][0]["paid_start"]
        == {"allowed": False, "reasons": ["stop_lag_headroom_unknown"]},
    )
    check(
        "U5",
        "no device admitted, no global reason",
        body["paid_start"] == {"allowed": False, "allowed_device_uuids": [], "reasons": []},
    )
    check(
        "U6",
        "the verified flag is explicit",
        body["rate_verified"] is True and got["rate_profile"]["verified"] is True,
    )
    two = t702.profile(81920, devices=(t702.gpu(81920, index=0), t702.gpu(15360, index=1)))
    s2 = stored(auto=auto_inputs(hardware=two))
    body2 = build(m, s2)
    check(
        "U7",
        "one entry per device of the recorded inventory, in inventory order",
        [d["estimate"]["device"]["uuid"] for d in body2["devices"]] == [g.uuid for g in two.gpus],
    )
    check(
        "U7",
        "each device priced and fitted on its own memory (the 15 GB one does not fit)",
        body2["devices"][1]["estimate"] == independent(s2, two.gpus[1].uuid).to_dict()
        and body2["devices"][1]["estimate"]["memory_fit"]["status"] == "does_not_fit",
    )
    check(
        "U7",
        "...and only that device's paid start says so",
        device_reasons(body2, 0) == ["stop_lag_headroom_unknown"]
        and device_reasons(body2, 1) == ["memory_does_not_fit", "stop_lag_headroom_unknown"],
    )
    unqualified = replace(two, qualified_device_indices=(0,))
    body3 = build(m, stored(auto=auto_inputs(hardware=unqualified)))
    check(
        "U8",
        "a device the profile did not qualify is BLOCKED device_not_qualified",
        body3["devices"][1]["estimate"]["status"] == "BLOCKED"
        and device_reasons(body3, 1) == ["device_not_qualified"]
        and "unknowns" not in body3["devices"][1]
        and "reservation" not in body3["devices"][1],
    )


# ---------------------------------------------------------------------------------------------
# N: negative acceptance -- blocked, never invented cheap
# ---------------------------------------------------------------------------------------------


def part_recorded() -> None:
    """The two FTF-0806 helpers the API estimates through (it never names a GPU-probe module)."""
    for code, external in (("nvidia_smi_not_found", True), ("insufficient_vram", False)):
        check(
            "N0",
            f"a recorded BLOCKED {code} is FTF-0806's typed BlockedEstimate, external={external}",
            ce.recorded_profile_blocked(blocked_env(code))
            == ce.BlockedEstimate(
                provider="local_nvidia",
                code=code,
                detail=f"probe failed: {code}",
                blocked_external=external,
            ),
        )
    check("N0", "a SUPPORTED profile is not blocked", ce.recorded_profile_blocked(A100) is None)
    check(
        "N0",
        "the inventory of a SUPPORTED profile is the provider's own mapping",
        ce.recorded_inventory(A100) == lp._inventory(A100).devices,
    )
    for label, value in (("BLOCKED", blocked_env("gpu_absent")), ("absent", None)):
        try:
            ce.recorded_inventory(value)
        except ValueError:
            refused = True
        else:
            refused = False
        check("N0", f"a {label} profile has no inventory (ValueError)", refused)
    api = (ROOT / "apps" / "api").rglob("*.py")
    leaks = [
        str(f.relative_to(ROOT))
        for f in api
        if any(
            mod in f.read_text(encoding="utf-8")
            for mod in ("local_nvidia_provider", "nvidia_environment_validation")
        )
    ]
    check(
        "N0", f"apps/api names no provider or GPU-probe module (FTF-0803 D18): {leaks}", leaks == []
    )


def part_n(m: Any = est) -> None:
    body = build(m, stored(auto=auto_inputs(hardware=None)))
    check(
        "N1",
        "no recorded hardware profile: BLOCKED hardware_profile_unavailable, not external",
        body["status"] == "BLOCKED"
        and body["blocked"]
        == {
            "code": "hardware_profile_unavailable",
            "detail": "no unexpired hardware profile is recorded for this organization",
            "blocked_external": False,
        },
    )
    check(
        "N1",
        "...no device estimate and the paid start names the code",
        body["devices"] == []
        and body["paid_start"]
        == {
            "allowed": False,
            "allowed_device_uuids": [],
            "reasons": ["hardware_profile_unavailable"],
        },
    )
    for code, external in (
        ("nvidia_smi_not_found", True),
        ("gpu_absent", True),
        ("driver_not_loaded", True),
        ("insufficient_vram", False),
    ):
        body = build(m, stored(auto=auto_inputs(hardware=blocked_env(code))))
        check(
            "N2",
            f"a BLOCKED profile {code}: BLOCKED with that FTF-0705 code, blocked_external={external}",
            body["status"] == "BLOCKED"
            and body["blocked"]
            == {"code": code, "detail": f"probe failed: {code}", "blocked_external": external}
            and body["devices"] == []
            and body["paid_start"]["reasons"][0] == code,
        )
    for label, rate, code in (
        ("missing", None, "rate_profile_unavailable"),
        ("expired", t806.rate(expires_at=NOW - timedelta(seconds=1)), "rate_profile_expired"),
        ("zero", t806.rate(rate_amount=Decimal("0")), "rate_profile_zero"),
        (
            "not yet effective",
            t806.rate(effective_at=NOW + timedelta(days=1)),
            "rate_profile_not_yet_effective",
        ),
        ("wrong unit", t806.rate(rate_unit="per_token"), "rate_profile_wrong_unit"),
    ):
        body = build(m, stored(rate=rate, rate_row_version=None if rate is None else 2))
        dev = body["devices"][0]
        check(
            "N3",
            f"rate {label}: the device estimate is BLOCKED {code}, no cost shown",
            dev["estimate"]["status"] == "BLOCKED"
            and dev["estimate"]["code"] == code
            and "cost" not in dev["estimate"]
            and "reservation" not in dev,
        )
        check(
            "N3",
            f"rate {label}: the paid start is blocked by {code}",
            dev["paid_start"] == {"allowed": False, "reasons": [code]},
        )
    check(
        "N3",
        "no rate: rate_verified is null, not true",
        build(m, stored(rate=None, rate_row_version=None))["rate_verified"] is None,
    )
    body = build(m, stored(rate=t806.rate(verified_at=None)))
    check(
        "N4",
        "an unverified rate is used only flagged verified false, and blocks the paid start",
        body["rate_verified"] is False
        and body["devices"][0]["estimate"]["rate_profile"]["verified"] is False
        and device_reasons(body) == ["rate_profile_unverified", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(auto=auto_inputs(model=None)))
    dev = body["devices"][0]
    check(
        "N5",
        "no model facts: the VRAM need is unknown, never 'fits'",
        dev["estimate"]["memory_fit"]["status"] == "unknown"
        and dev["estimate"]["memory_fit"]["required_bytes"] is None,
    )
    check(
        "N5",
        "...named as an unknown part and blocking the paid start",
        dev["unknowns"][0] == {"part": "memory_fit", "reason": "model_facts_unavailable"}
        and dev["paid_start"]["reasons"] == ["memory_fit_unknown", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(auto=auto_inputs(hardware=t702.profile(15360))))
    check(
        "N6",
        "a memory need above the usable VRAM blocks: memory_does_not_fit",
        device_reasons(body) == ["memory_does_not_fit", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(budget=None))
    dev = body["devices"][0]
    check(
        "N7",
        "no budget policy: headroom unknown (never within) and blocking",
        dev["estimate"]["budget"]["policy_headroom"]["status"] == "unknown"
        and dev["paid_start"]["reasons"] == ["budget_headroom_unknown", "stop_lag_headroom_unknown"]
        and {"part": "budget.policy_headroom", "reason": "budget_policy_unavailable"}
        in dev["unknowns"]
        and body["inputs"]["budget_policy"] is None,
    )
    body = build(m, stored(budget=t806.budget(total=Decimal("10"), reserved=Decimal("12"))))
    check(
        "N8",
        "a negative remaining budget blocks: budget_headroom_exceeded",
        device_reasons(body) == ["budget_headroom_exceeded", "stop_lag_headroom_unknown"]
        and body["inputs"]["budget_policy"]["remaining"] == "-2",
    )
    body = build(m, stored(budget=t806.budget(total=Decimal("100"), reserved=Decimal("96"))))
    check(
        "N8",
        "a remaining budget below the worst case (4 < 4.80) blocks",
        device_reasons(body) == ["budget_headroom_exceeded", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(budget=t806.budget(total=Decimal("100"), reserved=Decimal("95.2"))))
    check(
        "N8",
        "exactly the worst case remaining (4.80) is within",
        device_reasons(body) == ["stop_lag_headroom_unknown"],
    )
    body = build(m, stored(budget=t806.budget(currency="EUR")))
    check(
        "N9",
        "a budget in another currency is unknown, not compared",
        device_reasons(body) == ["budget_headroom_unknown", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(rate=t806.rate(currency="EUR")))
    check(
        "N9",
        "a rate in another currency than the job cap: both limits unknown",
        device_reasons(body)
        == ["budget_headroom_unknown", "job_max_cost_unknown", "stop_lag_headroom_unknown"]
        and {"part": "budget.job_max_cost", "reason": "currency_mismatch"}
        in body["devices"][0]["unknowns"],
    )
    body = build(m, stored(config=t806.resolved(**{"budget.max_cost": "4"})))
    check(
        "N10",
        "a job cost cap below the worst case blocks: job_max_cost_exceeded",
        device_reasons(body) == ["job_max_cost_exceeded", "stop_lag_headroom_unknown"],
    )
    body = build(m, stored(config=t806.resolved(**{"budget.max_cost": "4.8"})))
    check(
        "N10",
        "a job cost cap equal to the worst case is within",
        device_reasons(body) == ["stop_lag_headroom_unknown"],
    )
    worst = build(
        m,
        stored(
            rate=t806.rate(verified_at=None),
            budget=t806.budget(total=Decimal("1"), reserved=Decimal("2")),
            auto=auto_inputs(model=None),
            config=t806.resolved(**{"budget.max_cost": "1"}),
        ),
    )
    check(
        "N11",
        f"every reason in the fixed order ({device_reasons(worst)})",
        device_reasons(worst)
        == [
            "rate_profile_unverified",
            "memory_fit_unknown",
            "budget_headroom_exceeded",
            "job_max_cost_exceeded",
            "stop_lag_headroom_unknown",
        ],
    )
    check(
        "N11",
        "every reported reason is a declared one",
        set(device_reasons(worst)) <= set(est.PAID_START_REASONS),
    )
    amounts = [d["estimate"]["cost"]["max"]["amount"] for d in build(m)["devices"]]
    check("N12", "no estimate is free", all(Decimal(a) > 0 for a in amounts))


# ---------------------------------------------------------------------------------------------
# I: what it was computed from
# ---------------------------------------------------------------------------------------------


def part_i(m: Any = est) -> None:
    s = stored()
    body = build(m, s)
    inputs = body["inputs"]
    check(
        "I1",
        "the inputs name the config version, model facts, token statistics, hardware, rate and budget",
        inputs["experiment_id"] == EXP_ID
        and inputs["experiment_version"] == 3
        and inputs["config_sha256"] == s.config.config_sha256
        and inputs["auto_rule_version"] is None
        and inputs["model_facts"]["artifact_id"] == ART
        and inputs["model_facts"]["parameter_count"] == t806.PARAMS_7B
        and inputs["token_statistics"]["record_count"] == 1200
        and inputs["hardware_profile_sha256"] == est._digest(A100.to_dict())
        and inputs["rate_profile"] == {**t806.rate().to_dict(), "row_version": 2}
        and inputs["budget_policy"]
        == {
            "policy_id": t806.POLICY,
            "row_version": 3,
            "currency": "USD",
            "total": "100",
            "reserved": "80",
            "remaining": "20",
        }
        and inputs["calibrations"] == [],
    )
    check(
        "I1",
        "the digest is over the estimator version and those inputs",
        body["inputs_sha256"]
        == est._digest({"estimator_version": "training_estimate.v1", **inputs}),
    )
    later = build(m, s, as_of=NOW + timedelta(hours=3))
    check(
        "I2",
        "the same stored inputs later: the same digest and the same numbers",
        later["inputs_sha256"] == body["inputs_sha256"]
        and later["devices"][0]["estimate"]["cost"] == body["devices"][0]["estimate"]["cost"]
        and later["as_of"] != body["as_of"],
    )
    variants = {
        "config": stored(config=t806.resolved(**{"budget.max_wall_clock_seconds": 3600})),
        "experiment version": stored(experiment_version=4),
        "rate amount": stored(rate=t806.rate(rate_amount=Decimal("2.41"))),
        "rate row version": stored(rate_row_version=3),
        "rate verification": stored(rate=t806.rate(verified_at=None)),
        "budget reserved": stored(budget=t806.budget(reserved=Decimal("81"))),
        "budget row version": stored(budget=t806.budget(row_version=4)),
        "model facts": stored(auto=auto_inputs(model=t806.model(parameter_count=7_000_000_000))),
        "token statistics": stored(auto=auto_inputs(tokens=tokens(p95_tokens=1999))),
        "hardware profile": stored(auto=auto_inputs(hardware=t702.profile(40960))),
        "no hardware": stored(auto=auto_inputs(hardware=None)),
    }
    for label, variant in variants.items():
        check(
            "I3",
            f"a changed {label} gives another digest",
            build(m, variant)["inputs_sha256"] != body["inputs_sha256"],
        )
    same = build(m, s, expected=body["inputs_sha256"])
    check(
        "I4",
        "the digest the caller saw still matches: matches_expected true, nothing added",
        same["matches_expected"] is True and same["paid_start"]["reasons"] == [],
    )
    check("I4", "no expected digest: matches_expected null", body["matches_expected"] is None)
    for label, variant in (
        ("upper-case", body["inputs_sha256"].upper()),
        ("space-padded", " " + body["inputs_sha256"]),
    ):
        got = build(m, s, expected=variant)
        check(
            "I4",
            f"a {label} copy of the digest is not the digest (byte-exact)",
            got["matches_expected"] is False
            and got["paid_start"]["reasons"] == ["estimate_inputs_changed"],
        )
    stale = build(m, variants["budget reserved"], expected=body["inputs_sha256"])
    check(
        "I5",
        "a changed input after the caller's estimate: matches_expected false, paid start blocked",
        stale["matches_expected"] is False
        and stale["paid_start"]
        == {"allowed": False, "allowed_device_uuids": [], "reasons": ["estimate_inputs_changed"]},
    )
    check(
        "I6",
        "an ADVANCED config has no AUTO inputs to compare",
        body["auto_inputs"] == {"status": "not_applicable", "changed": []},
    )
    cfg = auto_config()
    check(
        "I6",
        "the fixture is a real AUTO resolution",
        cfg.doc["mode"] == "auto" and cfg.doc["auto_rule_version"] == "auto_rules.v1",
    )
    auto_body = build(m, stored(config=cfg))
    check(
        "I7",
        f"the AUTO inputs it was resolved from are the stores' now: current ({auto_body['auto_inputs']})",
        auto_body["auto_inputs"] == {"status": "current", "changed": []}
        and auto_body["paid_start"]["reasons"] == []
        and auto_body["inputs"]["auto_rule_version"] == "auto_rules.v1",
    )
    changes = {
        "model": auto_inputs(model=t806.model(parameter_count=7_000_000_000)),
        "hardware": auto_inputs(hardware=replace(A100, driver_version="560.1")),
        "tokens": auto_inputs(tokens=tokens(max_tokens=1950)),
    }
    for part, ai in changes.items():
        got = build(m, stored(config=cfg, auto=ai))
        check(
            "I8",
            f"AUTO {part} changed since resolution: named, and the paid start blocked",
            got["auto_inputs"] == {"status": "changed", "changed": [part]}
            and got["paid_start"]["reasons"] == ["config_inputs_changed"]
            and got["paid_start"]["allowed_device_uuids"] == [],
        )
    gone = build(m, stored(config=cfg, auto=auto_inputs(model=None, tokens=None)))
    check(
        "I8",
        "AUTO facts and statistics no longer recorded: both named",
        gone["auto_inputs"] == {"status": "changed", "changed": ["model", "tokens"]},
    )
    gone = build(
        m,
        stored(config=cfg, auto=auto_inputs(hardware=blocked_env("gpu_absent"))),
        expected="0" * 64,
    )
    check(
        "I8",
        "AUTO hardware now BLOCKED: BLOCKED first, then the stale digest and the changed inputs",
        gone["auto_inputs"]["changed"] == ["hardware"]
        and gone["paid_start"]["reasons"]
        == ["gpu_absent", "estimate_inputs_changed", "config_inputs_changed"],
    )


# ---------------------------------------------------------------------------------------------
# L: the store reader
# ---------------------------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []


def _loader_world(state: dict[str, Any]) -> tuple[Recorder, dict[str, Any]]:
    rec = Recorder()

    def get_exp(session, context, project_id, experiment_id):
        rec.calls.append(("experiment", session, context, project_id, experiment_id))
        if isinstance(state["experiment"], Exception):
            raise state["experiment"]
        return state["experiment"]

    def get_art(session, context, artifact_id):
        rec.calls.append(("artifact", session, context, artifact_id))
        if state["artifact"] is None:
            raise est.ArtifactNotFoundError(str(artifact_id))
        return state["artifact"]

    class Inputs:
        def __init__(self, session, context, *, now):
            rec.calls.append(("inputs", session, context, now()))

        def auto_inputs(self, **ask):
            rec.calls.append(("ask", ask))
            return state["auto"]

    def get_policy(session, context, project_id):
        rec.calls.append(("policy", session, context, project_id))
        if state["policy"] is None:
            raise BudgetPolicyNotFoundError(str(project_id))
        return state["policy"]

    def get_profile(session, context, profile_id):
        rec.calls.append(("profile", session, context, profile_id))
        if state["profile"] is None:
            raise CostProfileNotFoundError(str(profile_id))
        return state["profile"]

    def calibrations(session, context, *, experiment_id, config_sha256):
        rec.calls.append(("calibrations", session, context, experiment_id, config_sha256))
        return state.get("calibrations", [])

    return rec, {
        "current_calibrations": calibrations,
        "get_training_experiment": get_exp,
        "get_artifact": get_art,
        "RecordedAutoInputs": Inputs,
        "get_budget_policy": get_policy,
        "get_cost_profile": get_profile,
    }


@contextlib.contextmanager
def patched(module: ModuleType, names: dict[str, Any]) -> Iterator[None]:
    saved = {name: getattr(module, name) for name in names}
    for name, value in names.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


def part_l(m: Any = est) -> None:
    cfg = t806.resolved()
    rate = t806.rate()
    state: dict[str, Any] = {
        "experiment": SimpleNamespace(
            id=uuid.UUID(EXP_ID),
            version=5,
            config_json=cfg.doc,
            config_sha256=cfg.config_sha256,
            trainable_artifact_id=uuid.UUID(ART),
            split_manifest_id=uuid.UUID(MAN),
            frozen_manifest_sha256="a" * 64,
        ),
        "artifact": SimpleNamespace(weights_digest="sha256:" + "b" * 64),
        "auto": auto_inputs(),
        "policy": SimpleNamespace(
            id=uuid.UUID(t806.POLICY),
            row_version=3,
            currency="USD",
            scopes_json=["training"],
            total_amount=Decimal("100"),
            reserved_amount=Decimal("80"),
        ),
        "profile": SimpleNamespace(
            id=COST_ID,
            profile_type=rate.profile_type,
            rate_unit=rate.rate_unit,
            rate_amount=rate.rate_amount,
            currency=rate.currency,
            source=rate.source,
            rate_recorded_at=rate.effective_at,
            verified_at=rate.verified_at,
            expires_at=rate.expires_at,
            row_version=7,
        ),
    }
    ctx = SimpleNamespace(organization_id=ORG)
    rec, names = _loader_world(state)
    load = lambda: m.load_stored_inputs(  # noqa: E731
        "session",
        ctx,
        PROJECT,
        experiment_id=uuid.UUID(EXP_ID),
        cost_profile_id=COST_ID,
        now=lambda: NOW,
    )
    with patched(m, names):
        out = load()
        check(
            "L1",
            f"every read in the caller's one session, the experiment by its project ({[c[0] for c in rec.calls]})",
            rec.calls
            == [
                ("experiment", "session", ctx, PROJECT, uuid.UUID(EXP_ID)),
                ("artifact", "session", ctx, uuid.UUID(ART)),
                ("inputs", "session", ctx, NOW),
                (
                    "ask",
                    {
                        "artifact_id": ART,
                        "weights_digest": "b" * 64,
                        "split_manifest_id": MAN,
                        "frozen_manifest_sha256": "a" * 64,
                        "tokenizer_revision": "rev1",
                    },
                ),
                ("profile", "session", ctx, COST_ID),
                ("policy", "session", ctx, PROJECT),
                ("calibrations", "session", ctx, uuid.UUID(EXP_ID), cfg.config_sha256),
            ],
        )
        check(
            "L2",
            "mapped field for field: experiment, stored config, recorded inputs, rate (effective_at = rate_recorded_at) and budget",
            out
            == est.StoredInputs(
                experiment_id=EXP_ID,
                experiment_version=5,
                config=cfg,
                auto=state["auto"],
                rate=rate,
                rate_row_version=7,
                budget=t806.budget(),
            ),
        )
        rec.calls.clear()
        state["artifact"] = None
        load()
        check(
            "L3",
            "the artifact is gone: no digest, so no recorded facts can match",
            rec.calls[3][1]["weights_digest"] == "",
        )
        rec.calls.clear()
        state["artifact"] = SimpleNamespace(weights_digest=None)
        load()
        check("L3", "the artifact has no digest: the same", rec.calls[3][1]["weights_digest"] == "")
        rec.calls.clear()
        state["artifact"] = SimpleNamespace(weights_digest="md5:" + "b" * 64)
        load()
        check(
            "L3", "a digest that is not sha256: the same", rec.calls[3][1]["weights_digest"] == ""
        )
        state["artifact"] = SimpleNamespace(weights_digest="sha256:" + "b" * 64)
        state["policy"], state["profile"] = None, None
        out = load()
        check(
            "L4",
            "no budget policy -> None, no cost profile -> None (never a default)",
            out.budget is None and out.rate is None and out.rate_row_version is None,
        )
        state["experiment"] = TrainingExperimentError("not_found")
        try:
            load()
        except m.TrainingEstimateError as exc:
            check(
                "L5",
                "a refused experiment is that code",
                exc.code == "not_found" and str(exc) == "not_found",
            )
        else:
            check("L5", "a refused experiment is that code", False)
        state["experiment"] = TrainingExperimentError("config_integrity_failed")
        try:
            load()
        except m.TrainingEstimateError as exc:
            check(
                "L5",
                "a config that no longer hashes to its sha256 is config_integrity_failed",
                exc.code == "config_integrity_failed",
            )
        else:
            check(
                "L5",
                "a config that no longer hashes to its sha256 is config_integrity_failed",
                False,
            )

    # estimate_training: one clock read is the time of the whole estimate.
    times = [NOW, NOW + timedelta(hours=1)]
    seen: list[Any] = []

    def fake_load(session, context, project_id, **kw):
        seen.append(
            (session, context, project_id, kw["experiment_id"], kw["cost_profile_id"], kw["now"]())
        )
        return stored()

    with patched(m, {"load_stored_inputs": fake_load}):
        body = m.estimate_training(
            "s",
            ctx,
            PROJECT,
            experiment_id=uuid.UUID(EXP_ID),
            cost_profile_id=COST_ID,
            expected_inputs_sha256=build()["inputs_sha256"],
            now=lambda: times.pop(0),
        )
    check(
        "L6",
        "estimate_training reads the clock once and passes that time to the reader",
        seen == [("s", ctx, PROJECT, uuid.UUID(EXP_ID), COST_ID, NOW)]
        and body["as_of"] == NOW.isoformat()
        and len(times) == 1,
    )
    check(
        "L6",
        "...and the caller's expected digest to the estimate",
        body["matches_expected"] is True,
    )


# ---------------------------------------------------------------------------------------------
# R: the route
# ---------------------------------------------------------------------------------------------


class Route:
    def __init__(self, mod: ModuleType) -> None:
        self.mod = mod
        self.role: Role | None = Role.ML_ENGINEER
        self.authenticated = True
        self.calls: list[dict[str, Any]] = []
        self.sessions: list[Any] = []
        self.outcome: Any = None

    def client(self) -> TestClient:
        principal = AuthenticatedPrincipal(issuer="https://idp.example", subject="user-0703")

        def resolver(request: Any) -> Any:
            return principal if self.authenticated else None

        def lookup(issuer: str, subject: str, org: uuid.UUID) -> Role | None:
            return self.role if org == ORG else None

        app = FastAPI()
        app.include_router(
            self.mod.build_training_estimate_router(
                lambda: None, principal_resolver=resolver, role_lookup=lookup, now=lambda: NOW
            )
        )
        return TestClient(app)

    def install(self) -> dict[str, Any]:
        @contextlib.contextmanager
        def session_for(factory: Any, context: Any) -> Iterator[Any]:
            self.sessions.append(context)
            yield "the-session"

        def estimate_training(session, context, project_id, **kw):
            self.calls.append(
                {"session": session, "context": context, "project_id": project_id, **kw}
            )
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return build()

        return {"tenant_scoped_session_for": session_for, "estimate_training": estimate_training}


def path(org: uuid.UUID = ORG, project: uuid.UUID = PROJECT) -> str:
    return f"/api/v1/organizations/{org}/projects/{project}/training/estimate"


def good() -> dict[str, Any]:
    return {"experiment_id": EXP_ID, "cost_profile_id": str(COST_ID)}


def route_suite(mod: ModuleType) -> None:
    r = Route(mod)
    with patched(mod, r.install()):
        plain = FastAPI()
        plain.include_router(
            mod.build_training_estimate_router(
                lambda: None,
                principal_resolver=lambda request: AuthenticatedPrincipal(
                    issuer="https://idp.example", subject="user-0703"
                ),
                role_lookup=lambda issuer, subject, org: Role.ML_ENGINEER,
            )
        )
        TestClient(plain).post(path(), json=good())
        clock = r.calls[-1]["now"]() if r.calls else None
        check(
            "R1",
            f"the production clock is the real time, time-zone aware ({clock})",
            isinstance(clock, datetime)
            and clock.tzinfo is not None
            and abs((clock - datetime.now(UTC)).total_seconds()) < 60,
        )
        r.calls.clear()
        client = r.client()
        res = client.post(path(), json=good())
        check(
            "R1",
            f"an ML engineer gets the estimate ({res.status_code})",
            res.status_code == 200 and res.json() == json.loads(json.dumps(build())),
        )
        call = r.calls[-1]
        check(
            "R1",
            "the store gets the authorized organization, the path project, the body ids and the route's clock",
            call["session"] == "the-session"
            and call["context"].organization_id == ORG
            and r.sessions[-1].organization_id == ORG
            and call["project_id"] == PROJECT
            and call["experiment_id"] == uuid.UUID(EXP_ID)
            and call["cost_profile_id"] == COST_ID
            and call["expected_inputs_sha256"] is None
            and call["now"]() == NOW,
        )
        res = client.post(path(), json={**good(), "expected_inputs_sha256": "a" * 64})
        check(
            "R1",
            "the optional expected digest is passed through",
            res.status_code == 200 and r.calls[-1]["expected_inputs_sha256"] == "a" * 64,
        )
        for role in Role:
            r.role = role
            before = len(r.calls)
            res = client.post(path(), json=good())
            allowed = role in (Role.ML_ENGINEER, Role.ORGANIZATION_ADMIN)
            want = (200, None) if allowed else (403, "role_not_authorized")
            got = (res.status_code, None if res.status_code == 200 else res.json().get("detail"))
            check(
                "R2",
                f"role {role.value}: {want} ({got})",
                got == want and len(r.calls) == before + (1 if allowed else 0),
            )
        r.role = Role.ML_ENGINEER
        res = client.post(path(ORG2), json=good())
        check(
            "R2",
            f"another organization's path: 403, nothing estimated ({res.status_code})",
            res.status_code == 403,
        )
        r.authenticated = False
        res = client.post(path(), json=good())
        check(
            "R3",
            f"unauthenticated: 401 ({res.status_code})",
            res.status_code == 401 and res.json() == {"detail": "not_authenticated"},
        )
        r.authenticated = True
        before = len(r.calls)
        bad_bodies: list[tuple[str, Any]] = [
            ("not an object", "[]"),
            ("empty", "{}"),
            ("no cost profile", json.dumps({"experiment_id": EXP_ID})),
            ("no experiment", json.dumps({"cost_profile_id": str(COST_ID)})),
            ("an extra key", json.dumps({**good(), "rate": "0"})),
            ("an upper-case uuid", json.dumps({**good(), "experiment_id": EXP_ID.upper()})),
            (
                "an unhyphenated uuid",
                json.dumps({**good(), "experiment_id": EXP_ID.replace("-", "")}),
            ),
            ("a braced uuid", json.dumps({**good(), "cost_profile_id": "{" + str(COST_ID) + "}"})),
            ("not a uuid", json.dumps({**good(), "experiment_id": "x"})),
            ("a number id", json.dumps({**good(), "experiment_id": 7})),
            ("a null id", json.dumps({**good(), "cost_profile_id": None})),
            ("a short digest", json.dumps({**good(), "expected_inputs_sha256": "a" * 63})),
            ("an upper-case digest", json.dumps({**good(), "expected_inputs_sha256": "A" * 64})),
            (
                "a digest with a newline",
                json.dumps({**good(), "expected_inputs_sha256": "a" * 64 + "\n"}),
            ),
            ("a null digest", json.dumps({**good(), "expected_inputs_sha256": None})),
            (
                "a duplicate key",
                f'{{"experiment_id": "{EXP_ID}", "experiment_id": "{EXP_ID}", "cost_profile_id": "{COST_ID}"}}',
            ),
            (
                "NaN",
                f'{{"experiment_id": "{EXP_ID}", "cost_profile_id": "{COST_ID}", "x": NaN}}',
            ),
            ("not JSON", "{"),
            ("over 4 KiB", json.dumps({**good(), "pad": "x" * 4096})),
        ]
        for label, raw in bad_bodies:
            res = client.post(path(), content=raw, headers={"content-type": "application/json"})
            check(
                "R4",
                f"{label}: 400 invalid_body ({res.status_code} {res.text[:80]})",
                (res.status_code, res.json()) == (400, {"detail": "invalid_body"}),
            )
        check("R4", "no refused body reached the store", len(r.calls) == before)
        exactly = json.dumps({**good(), "expected_inputs_sha256": "a" * 64})
        for size, want in ((4096, 200), (4097, 400)):
            padded = exactly[:-1] + " " * (size - len(exactly)) + "}"
            res = client.post(path(), content=padded, headers={"content-type": "application/json"})
            check(
                "R4",
                f"a valid body of {size} bytes (white space padded): {want} ({res.status_code})",
                len(padded) == size and res.status_code == want,
            )
        res = client.post(path(), json=["experiment_id", "cost_profile_id"])
        check(
            "R4",
            f"a list naming the keys is not an object: 400 ({res.status_code})",
            (res.status_code, res.json()) == (400, {"detail": "invalid_body"}),
        )
        res = client.post(
            path(),
            content=f'{{"experiment_id": NaN, "cost_profile_id": "{COST_ID}"}}',
            headers={"content-type": "application/json"},
        )
        check(
            "R4",
            f"NaN as an id value: 400 ({res.status_code})",
            (res.status_code, res.json()) == (400, {"detail": "invalid_body"}),
        )
        for code, status in (
            ("not_found", 404),
            ("config_integrity_failed", 500),
            ("something_new", 500),
        ):
            r.outcome = est.TrainingEstimateError(code)
            res = client.post(path(), json=good())
            check(
                "R5",
                f"store code {code}: {status} with that code only",
                (res.status_code, res.json()) == (status, {"detail": code}),
            )
        r.outcome = TenantContextError("no tenant")
        res = client.post(path(), json=good())
        check(
            "R5",
            "a tenant context refusal is the same 404 not_found",
            (res.status_code, res.json()) == (404, {"detail": "not_found"}),
        )
        r.outcome = None
        records: list[logging.LogRecord] = []

        class Grab(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        logger = logging.getLogger("sovra.training.estimate")
        handler = Grab()
        logger.addHandler(handler)
        old_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            client.post(path(), json=good())
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        body = build()
        event = (
            {
                k: getattr(records[0], k, None)
                for k in (
                    "event",
                    "organization_id",
                    "project_id",
                    "experiment_id",
                    "status",
                    "paid_start_allowed",
                    "inputs_sha256",
                )
            }
            if records
            else {}
        )
        check(
            "R6",
            f"one content-free event per answer ({event})",
            len(records) == 1
            and event
            == {
                "event": "training.estimate",
                "organization_id": str(ORG),
                "project_id": str(PROJECT),
                "experiment_id": EXP_ID,
                "status": "ESTIMATED",
                "paid_start_allowed": False,
                "inputs_sha256": body["inputs_sha256"],
            }
            and type(getattr(records[0], "elapsed_ms", None)) is int
            and "2.40" not in json.dumps({k: str(v) for k, v in vars(records[0]).items()}),
        )


# ---------------------------------------------------------------------------------------------
# C: the contract
# ---------------------------------------------------------------------------------------------


def _registry() -> tuple[referencing.Registry, str]:
    d07 = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    d08 = json.loads(SCHEMA_08_PATH.read_text(encoding="utf-8"))
    registry = referencing.Registry().with_resources(
        [(d["$id"], referencing.Resource.from_contents(d)) for d in (d07, d08)]
    )
    return registry, d07["$id"]


def valid(name: str, value: Any) -> bool:
    registry, base = _registry()
    validator = jsonschema.Draft202012Validator(
        {"$ref": f"{base}#/$defs/{name}"},
        registry=registry,
        format_checker=jsonschema.FormatChecker(),
    )
    return not list(validator.iter_errors(json.loads(json.dumps(value))))


def part_c() -> None:
    root = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    paths = root["paths"]
    estimate_ops = {
        (p, mth)
        for p, item in paths.items()
        for mth in item
        if "/estimate" in p and mth != "parameters"
    }
    router = routes.build_training_estimate_router(lambda: None)
    mounted = {
        (rt.path, mth.lower())
        for rt in router.routes
        for mth in rt.methods
        if mth not in ("HEAD", "OPTIONS")
    }
    check(
        "C1",
        f"the contract declares exactly the router's one estimate operation ({estimate_ops})",
        estimate_ops == mounted == {(ESTIMATE, "post")} and routes.ESTIMATE_PATH == ESTIMATE,
    )
    item = paths[ESTIMATE]
    check(
        "C1",
        "path parameters are the organization and project uuids",
        [(p["name"], p["in"], p["required"], p["schema"]) for p in item["parameters"]]
        == [
            (n, "path", True, {"type": "string", "format": "uuid"})
            for n in ("organization_id", "project_id")
        ],
    )
    op = item["post"]
    check("C1", "operation id", op["operationId"] == "estimateTraining")
    check(
        "C1",
        "the request body is the closed estimate request",
        op["requestBody"]
        == {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/TrainingEstimateRequest"}
                }
            },
        },
    )
    check(
        "C1",
        "200 is the estimate, every refusal the shared Refused / NotAuthenticated",
        op["responses"]["200"]["content"]["application/json"]["schema"]
        == {"$ref": "#/components/schemas/TrainingEstimate"}
        and {c: op["responses"][c] for c in op["responses"] if c != "200"}
        == {
            "400": {"$ref": "#/components/responses/Refused"},
            "401": {"$ref": "#/components/responses/NotAuthenticated"},
            "403": {"$ref": "#/components/responses/Refused"},
            "404": {"$ref": "#/components/responses/Refused"},
            "500": {"$ref": "#/components/responses/Refused"},
        },
    )
    comps = root["components"]["schemas"]
    check(
        "C1",
        "the component schemas ref the domain schema",
        all(
            comps[n] == {"$ref": f"./../jsonschema/07-domain.schema.json#/$defs/{n}"}
            for n in ("TrainingEstimateRequest", "TrainingEstimate")
        ),
    )
    defs = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["$defs"]
    check(
        "C2",
        "the declared paid-start reasons are the module's",
        defs["PaidStartReason"]["enum"] == list(est.PAID_START_REASONS),
    )
    check(
        "C2",
        "the request schema keys are the route's",
        set(defs["TrainingEstimateRequest"]["properties"])
        == routes._REQUIRED_KEYS | routes._OPTIONAL_KEYS
        and set(defs["TrainingEstimateRequest"]["required"]) == routes._REQUIRED_KEYS,
    )
    check(
        "C2",
        "a valid request validates; an extra key does not",
        valid("TrainingEstimateRequest", good())
        and valid("TrainingEstimateRequest", {**good(), "expected_inputs_sha256": "a" * 64})
        and not valid("TrainingEstimateRequest", {**good(), "x": 1})
        and not valid("TrainingEstimateRequest", {**good(), "expected_inputs_sha256": "A" * 64}),
    )
    samples = {
        "estimated": build(),
        "two devices": build(
            s=stored(
                auto=auto_inputs(
                    hardware=t702.profile(
                        81920, devices=(t702.gpu(81920, index=0), t702.gpu(15360, index=1))
                    )
                )
            )
        ),
        "no profile": build(s=stored(auto=auto_inputs(hardware=None))),
        "blocked profile": build(s=stored(auto=auto_inputs(hardware=blocked_env("gpu_absent")))),
        "no rate": build(s=stored(rate=None, rate_row_version=None)),
        "no budget": build(s=stored(budget=None)),
        "nothing remaining": build(
            s=stored(budget=t806.budget(total=Decimal("2"), reserved=Decimal("2")))
        ),
        "no model": build(s=stored(auto=auto_inputs(model=None, tokens=None))),
        "auto changed": build(
            s=stored(
                config=auto_config(), auto=auto_inputs(hardware=replace(A100, driver_version="1"))
            ),
            expected="0" * 64,
        ),
    }
    for label, sample in samples.items():
        check(
            "C3",
            f"the {label} estimate validates against TrainingEstimate",
            valid("TrainingEstimate", sample),
        )
    broken = copy.deepcopy(samples["estimated"])
    broken["devices"][0]["estimate"]["cost"]["max"]["amount"] = "free"
    check("C3", "the schema refuses a non-numeric cost", not valid("TrainingEstimate", broken))
    broken = copy.deepcopy(samples["estimated"])
    broken["extra"] = True
    check("C3", "the schema refuses an undeclared key", not valid("TrainingEstimate", broken))
    desc = root["info"]["description"]
    check(
        "C4",
        "the contract text names FTF-0703 as the estimate's owner and no longer lists it as undeclared",
        "FTF-0703-P1" in desc and "(`/training/estimate`," not in desc,
    )


# ---------------------------------------------------------------------------------------------
# W: wiring
# ---------------------------------------------------------------------------------------------


def part_w() -> None:
    import test_ftf_0701 as t701

    main = MAIN_PATH.read_text(encoding="utf-8")
    check(
        "W1",
        "main.py imports the router factory",
        "from app.training.training_estimate_routes import build_training_estimate_router\n"
        in main,
    )
    check(
        "W1",
        "main.py mounts it once with the shared resolver and lookup",
        len(
            re.findall(
                r"app\.include_router\(\s*build_training_estimate_router\(\s*session_factory, principal_resolver=principal_resolver, role_lookup=role_lookup\s*\)\s*\)",
                main,
            )
        )
        == 1
        and main.count("build_training_estimate_router") == 2,
    )
    callers = find_callers("build_training_estimate_router", SOURCE_ROOTS)
    check(
        "W1",
        f"the live caller is main.py ({callers})",
        any(str(c).endswith("apps/api/app/main.py") for c in callers),
    )
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    check(
        "W2",
        "the estimate is FTF-0806's estimate_compute and FTF-0702's recorded inputs, not a second formula",
        {"estimate_compute", "RecordedAutoInputs", "get_cost_profile", "get_budget_policy"}
        <= imported,
    )
    env = t701._full_app_env()
    added = set(env) - set(os.environ)
    old = {k: os.environ[k] for k in env if k in os.environ}
    os.environ.update(env)
    try:
        import app.main as main_module

        app = main_module.create_app()
    finally:
        for key in added:
            os.environ.pop(key, None)
        os.environ.update(old)
    client = TestClient(app)
    res = client.post(path(), json=good())
    check(
        "W3",
        f"the real app serves the estimate behind authentication ({res.status_code} {res.text[:80]})",
        res.status_code == 401 and res.json() == {"detail": "not_authenticated"},
    )
    res = client.get(path())
    check("W3", f"...and only as POST ({res.status_code})", res.status_code == 405)


# ---------------------------------------------------------------------------------------------
# F: fault-injected copies
# ---------------------------------------------------------------------------------------------


def load_copy(patches: list[tuple[str, str]], name: str) -> ModuleType:
    source = MODULE_PATH.read_text(encoding="utf-8")
    for old, new in patches:
        if source.count(old) != 1:
            raise AssertionError(f"{name}: patch text occurs {source.count(old)} times: {old!r}")
        source = source.replace(old, new)
    module = ModuleType(f"fault_{name}")
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, f"<{name}>", "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules[module.__name__]
    # The copy's own classes would never compare equal to the real ones: share them, so only the
    # injected fault can make a check fail.
    module.StoredInputs = est.StoredInputs
    module.TrainingEstimateError = est.TrainingEstimateError
    return module


FAULTS: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "unverified_rate_admitted",
        [('        reasons.append("rate_profile_unverified")\n', "        pass\n")],
    ),
    (
        "unknown_vram_admitted",
        [('{"unknown": "memory_fit_unknown", ', "{")],
    ),
    (
        "negative_budget_admitted",
        [('if limit["status"] == "exceeds":', 'if limit["status"] == "never":')],
    ),
    ("stop_lag_ignored", [('    reasons.append("stop_lag_headroom_unknown")\n', "")]),
    (
        "blocked_profile_not_external",
        [('"blocked_external": refused.blocked_external,', '"blocked_external": False,')],
    ),
    (
        "no_profile_estimates_nothing_silently",
        [
            (
                "    if hardware is None:\n        return {",
                "    if hardware is None and False:\n        return {",
            )
        ],
    ),
    (
        "time_in_digest",
        [
            (
                '_digest({"estimator_version": ESTIMATOR_VERSION, **inputs})',
                '_digest({"estimator_version": ESTIMATOR_VERSION, "as_of": str(as_of), **inputs})',
            )
        ],
    ),
    (
        "budget_not_in_inputs",
        [('"budget_policy": _budget_view(stored.budget),', '"budget_policy": None,')],
    ),
    ("expected_ignored", [("    if matches is False:\n", "    if matches is None and False:\n")]),
    (
        "auto_hardware_not_compared",
        [
            (
                'for part in ("model", "hardware", "tokens")',
                'for part in ("model", "tokens")',
            )
        ],
    ),
    ("caller_digest_trusted", [("    return digest[len(_SHA_PREFIX) :]\n", "    return digest\n")]),
    (
        "throughput_invented",
        [
            (
                "                throughput=throughput,\n",
                "                throughput=ThroughputObservation(1, device.name, 'guess', as_of),\n",
            )
        ],
    ),
]


def run_parts(m: ModuleType) -> list[str]:
    start = len(FAILURES)
    for part in (part_u, part_n, part_i, part_l):
        try:
            part(m)
        except Exception as exc:  # noqa: BLE001
            FAILURES.append(f"FAIL [{CID}-F] {part.__name__} raised {type(exc).__name__}: {exc}")
    found = FAILURES[start:]
    del FAILURES[start:]
    return found


def part_f() -> None:
    for name, patches in FAULTS:
        extra = (
            [
                (
                    "    ThroughputObservation,\n",
                    "    ThroughputObservation,\n",
                )
            ]
            if name == "throughput_invented"
            else []
        )
        fault = load_copy(patches + extra, name)
        caught = run_parts(fault)
        check("F", f"fault {name} turns the suite RED ({len(caught)} failures)", len(caught) > 0)


def main() -> None:
    logging.disable(logging.NOTSET)
    part_u()
    part_recorded()
    part_n()
    part_i()
    part_l()
    route_suite(routes)
    part_c()
    part_w()
    part_f()
    if FAILURES:
        print(f"{CID} training estimate proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} training estimate proof: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
