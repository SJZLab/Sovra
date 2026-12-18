#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0703-P1 real proof: the training estimate on a live PostgreSQL 16, through the REAL
`create_app()` and the live FTF-0103A auth path (signed session cookie, database membership
lookup, `require_role`), as the restricted `sovra_app` role. No migration is added; the database
is at the single head of main.

The inputs are written by their real owners: the FTF-0701 route stores the experiments, the
FTF-0702-P2 worker path records the model facts (from a verified private_s3 base artifact) and the
FTF-0510 token statistics of the locked manifest, the real `python -m workers.training
validate-environment --record-organization-id` records this GPU-less runner's BLOCKED profile,
`record_hardware_profile` records a SUPPORTED profile VALUE (an A100-80GB as test data: a profile
from a real GPU run is BLOCKED_EXTERNAL, the FTF-0705 owner action), FTF-0403 the budget policy and
its reservations, FTF-1301 the dated cost profiles and their verification.

In order, on the live route:
- no hardware profile recorded: BLOCKED `hardware_profile_unavailable`;
- the real BLOCKED profile of this runner: BLOCKED with the FTF-0705 code the validator printed,
  `blocked_external: true` (no NVIDIA GPU here), the paid start refused with that code;
- a SUPPORTED profile and an AUTO experiment resolved from the recorded inputs: ESTIMATED, the
  device estimate equal to FTF-0806's `estimate_compute` recomputed here from the rows read back
  as the owner, the dated rate with its id and effective date, the worst-case reservation, every
  unknown named, the AUTO inputs current; the same inputs twice give the same digest; nothing is
  written (no row, no audit event, no reservation);
- an unverified rate: `rate_verified: false` and blocked; an expired rate: BLOCKED
  `rate_profile_expired`; an ADVANCED experiment whose artifact has no recorded facts: the VRAM need
  unknown and blocked;
- a reservation that leaves less than the worst case: another digest, `matches_expected: false`,
  `estimate_inputs_changed` and `budget_headroom_exceeded`;
- a newer SUPPORTED profile with another driver: the AUTO inputs `changed: [hardware]` and the paid
  start blocked by `config_inputs_changed`;
- roles: viewer 403, organization admin 200, unauthenticated 401; isolation: a missing experiment,
  one of another organization and one under another project are the same 404; organization 2
  cannot use organization 1's path (403) and its cost profile is the same BLOCKED
  `rate_profile_unavailable` as a missing one.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0703_estimate.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import collectors_guard  # noqa: E402  (FTF-TESTXMOD-F1)
import test_ftf_0519_p1_split_manifests as split_proof  # noqa: E402
import test_ftf_0701_routes as routes_proof  # noqa: E402
import test_ftf_0702_p2 as unit  # noqa: E402
import test_ftf_0702_p2_auto_inputs as autoproof  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import compute_estimation as ce  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.auto_config_rule_engine import ModelFacts  # noqa: E402
from workers.training.auto_input_derivation import hardware_profile_from_dict  # noqa: E402
from workers.training.nvidia_environment_validation import blocked_by_gpu_absence  # noqa: E402
from workers.training.training_config_schema import (  # noqa: E402
    BudgetFacts,
    ResolvedTrainingConfig,
)

from app.auth.rbac_middleware import Role  # noqa: E402
from app.budget import budget_policy_crud  # noqa: E402
from app.costs import cost_profile_crud  # noqa: E402
from app.training import auto_inputs_store as inputs_store  # noqa: E402

CID = "FTF-0703"
FAILURES: list[str] = []
CHECKS = [0]
COST_ACTOR = cost_profile_crud.ActorInfo("user", "user-org-admin", "req-0703-cost")
BUDGET_ACTOR = budget_policy_crud.ActorInfo("user", "user-org-admin", "req-0703-bud")
ACTOR = inputs_store.RecordingActor("training-worker", "req-0703")


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}] {description}")


#: FTF-TESTXMOD-F1: started by main(); autoproof.record_all's checks record into
#: test_ftf_0702_p2_auto_inputs' collector, which this proof folds in here.
_GUARD: collectors_guard.CollectorsGuard | None = None


def _finish() -> None:
    # Fail closed: a guard that was never started (main() not run, or `global _GUARD` lost) is a
    # failure, never a silently skipped fold.
    if _GUARD is None:
        FAILURES.append(f"FAIL [{CID}] collectors guard not started (FTF-TESTXMOD-F1)")
    else:
        FAILURES.extend(_GUARD.foreign_failures())
    if FAILURES:
        print(f"{CID} training estimate real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} training estimate real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def rows(env: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    return autoproof.rows(env, sql, **params)


def estimate_path(fx: Any, project_id: Any = None) -> str:
    project = fx.project_id if project_id is None else project_id
    return f"/api/v1/organizations/{fx.ctx.organization_id}/projects/{project}/training/estimate"


def cost_profile(
    fx: Any,
    *,
    amount: str = "2.40",
    verified: bool = True,
    recorded: timedelta = timedelta(days=1),
    expires: timedelta | None = timedelta(days=30),
) -> uuid.UUID:
    now = datetime.now(UTC)

    def build(session: Any) -> uuid.UUID:
        row = cost_profile_crud.create_cost_profile(
            session,
            fx.ctx,
            profile_type="local_hardware",
            label=f"a100-{uuid.uuid4().hex[:6]}",
            rate_unit="per_gpu_hour",
            rate_amount=Decimal(amount),
            currency="USD",
            source="2026 on-prem TCO worksheet, A100 node",
            rate_recorded_at=now - recorded,
            expires_at=None if expires is None else now + expires,
            actor=COST_ACTOR,
        )
        if verified:
            cost_profile_crud.verify_cost_profile(session, fx.ctx, row.id, actor=COST_ACTOR)
        profile_id: uuid.UUID = row.id
        return profile_id

    profile_id, error = fx.run(build)
    if error is not None:
        raise error
    return profile_id


def counts(env: Any) -> tuple[Any, ...]:
    tables = ("training_experiments", "audit_events", "cost_profiles", "worker_hardware_profiles")
    reserved = env.scalar("SELECT coalesce(sum(reserved_amount), 0) FROM budget_policies")
    return (*(int(env.scalar(f"SELECT count(*) FROM {t}") or 0) for t in tables), reserved)


def independent(env: Any, fx: Any, body: dict[str, Any], exp_id: str, cost_id: uuid.UUID) -> Any:
    """FTF-0806's estimate of the first device, recomputed here from the rows read back as the
    owner (not through the module under test)."""
    exp = rows(env, "SELECT * FROM training_experiments WHERE id=:i", i=uuid.UUID(exp_id))[0]
    rate = rows(env, "SELECT * FROM cost_profiles WHERE id=:i", i=cost_id)[0]
    policy = rows(env, "SELECT * FROM budget_policies WHERE project_id=:p", p=fx.project_id)[0]
    hw = rows(
        env,
        "SELECT * FROM worker_hardware_profiles WHERE organization_id=:o ORDER BY recorded_at DESC, id DESC LIMIT 1",
        o=fx.ctx.organization_id,
    )[0]
    facts = rows(
        env,
        "SELECT * FROM auto_model_facts WHERE trainable_artifact_id=:a",
        a=exp["trainable_artifact_id"],
    )
    tokens = rows(
        env,
        "SELECT record_count FROM auto_token_statistics WHERE split_manifest_id=:m",
        m=exp["split_manifest_id"],
    )
    model = None
    if facts:
        f = facts[0]
        model = ModelFacts(
            artifact_id=str(f["trainable_artifact_id"]),
            weights_digest=f["weights_digest"].removeprefix("sha256:"),
            model_family=f["model_family"],
            parameter_count=f["parameter_count"],
            max_context_tokens=f["max_context_tokens"],
            method_support=tuple(f["method_support"]),
            quantization_support=tuple(f["quantization_support"]),
            supports_gradient_checkpointing=f["supports_gradient_checkpointing"],
        )
    devices = lp._inventory(hardware_profile_from_dict(hw["profile_json"])).devices
    return ce.estimate_compute(
        devices,
        ce.EstimateRequest(
            device_uuid=devices[0].uuid,
            config=ResolvedTrainingConfig(
                doc=exp["config_json"], config_sha256=exp["config_sha256"]
            ),
            rate_profile=ce.RateProfile(
                profile_id=str(rate["id"]),
                profile_type=rate["profile_type"],
                rate_unit=rate["rate_unit"],
                rate_amount=rate["rate_amount"],
                currency=rate["currency"],
                source=rate["source"],
                effective_at=rate["rate_recorded_at"],
                verified_at=rate["verified_at"],
                expires_at=rate["expires_at"],
            ),
            budget=BudgetFacts(
                policy_id=str(policy["id"]),
                row_version=policy["row_version"],
                currency=policy["currency"],
                scopes=tuple(policy["scopes_json"]),
                total=policy["total_amount"],
                reserved=policy["reserved_amount"],
            ),
            as_of=datetime.fromisoformat(body["as_of"]),
            model=model,
            train_record_count=tokens[0]["record_count"]
            if (tokens and model is not None)
            else None,
            throughput=None,
        ),
    )


def validate_environment(fx: Any, app_url: str) -> dict[str, Any]:
    work = tempfile.mkdtemp(prefix="ftf0703-validate-")
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full.update({"SOVRA_DATABASE_URL": app_url, "SOVRA_TRAINING_WORKER_ID": "ci-runner-0703"})
    try:
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "workers.training",
                "validate-environment",
                "--min-gpu-vram-gb",
                "16",
                "--precision",
                "bf16",
                "--min-free-storage-gb",
                "1",
                "--work-dir",
                work,
                "--record-organization-id",
                str(fx.ctx.organization_id),
            ],
            cwd=ROOT,
            env=full,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out = json.loads(run.stdout) if run.stdout.strip().startswith("{") else {}
    check(
        f"validate-environment --record-organization-id: BLOCKED on this GPU-less runner, recorded ({run.returncode} {run.stderr[-300:]})",
        run.returncode == 3 and out.get("status") == "BLOCKED" and "recorded_profile_id" in out,
    )
    return out


def section_live(env: Any, client: Any, fx: Any, art: Any, app_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {}
    who = "org1:ml_engineer"
    cost = cost_profile(fx)
    state["cost"] = cost

    # An ADVANCED experiment on the fixture's own artifact (no recorded facts for it).
    got = client.call(
        "POST", routes_proof.base_path(fx), who, routes_proof.post(fx, "exp-adv", "k-adv")
    )
    check(
        f"an ADVANCED experiment is stored ({got.status} {str(got.json)[:200]})", got.status == 201
    )
    adv = (got.json or {}).get("id")
    state["adv"] = adv

    def estimate(exp_id: str, cost_id: Any = cost, who_: str = who, **extra: Any) -> Any:
        body = {"experiment_id": exp_id, "cost_profile_id": str(cost_id), **extra}
        return client.call("POST", estimate_path(fx), who_, body)

    before = counts(env)
    got = estimate(adv)
    check(
        f"no hardware profile: 200 BLOCKED hardware_profile_unavailable, not external ({got.status} {str(got.json)[:300]})",
        got.status == 200
        and got.json["status"] == "BLOCKED"
        and got.json["blocked"]["code"] == "hardware_profile_unavailable"
        and got.json["blocked"]["blocked_external"] is False
        and got.json["devices"] == []
        and got.json["paid_start"]
        == {
            "allowed": False,
            "allowed_device_uuids": [],
            "reasons": ["hardware_profile_unavailable"],
        },
    )
    check("estimating wrote nothing", counts(env) == before)

    # The REAL worker entry on this runner: no NVIDIA GPU -> BLOCKED, recorded.
    has_gpu = shutil.which("nvidia-smi") is not None
    if not has_gpu:
        out = validate_environment(fx, app_url)
        profile = hardware_profile_from_dict(
            {k: v for k, v in out.items() if k != "recorded_profile_id"}
        )
        got = estimate(adv)
        check(
            f"the real BLOCKED profile: BLOCKED with the validator's FTF-0705 code {out.get('code')}, BLOCKED_EXTERNAL ({str(got.json)[:300]})",
            got.status == 200
            and got.json["status"] == "BLOCKED"
            and got.json["blocked"]
            == {"code": out["code"], "detail": out["detail"], "blocked_external": True}
            and blocked_by_gpu_absence(profile) is True
            and got.json["paid_start"]["reasons"] == [out["code"]]
            and got.json["devices"] == [],
        )

    # The worker records the model facts and token statistics; a SUPPORTED profile value.
    autoproof.record_all(env, fx, art)
    _, error = fx.run(
        lambda s: inputs_store.record_hardware_profile(
            s, fx.ctx, result=unit.supported_profile(), worker_id="worker-a100", actor=ACTOR
        )
    )
    check(f"a SUPPORTED profile value is recorded ({error})", error is None)
    got = client.call(
        "POST",
        routes_proof.base_path(fx),
        who,
        autoproof.auto_body(fx, art, "k-auto", "fit_longest"),
    )
    check(
        f"an AUTO experiment resolves from the recorded inputs (201) ({got.status} {str(got.json)[:200]})",
        got.status == 201,
    )
    auto_id = (got.json or {}).get("id")
    state["auto"] = auto_id

    before = counts(env)
    got = estimate(auto_id)
    body = got.json or {}
    check(
        f"AUTO experiment: 200 ESTIMATED ({got.status} {str(body)[:300]})",
        got.status == 200 and body.get("status") == "ESTIMATED",
    )
    want = independent(env, fx, body, auto_id, cost).to_dict()
    dev = (body.get("devices") or [{}])[0]
    check(
        "the device estimate is FTF-0806's estimate_compute over the stored rows, field for field",
        dev.get("estimate") == json.loads(json.dumps(want)),
    )
    est_ = dev.get("estimate") or {}
    check(
        "priced by the dated rate with its id and effective date, verified",
        est_.get("cost", {}).get("rate_profile_id") == str(cost)
        and body["rate_verified"] is True
        and body["inputs"]["rate_profile"]["profile_id"] == str(cost)
        and body["inputs"]["rate_profile"]["verified"] is True,
    )
    hyper = rows(
        env, "SELECT config_json FROM training_experiments WHERE id=:i", i=uuid.UUID(auto_id)
    )[0]["config_json"]
    worst = Decimal("2.40") * hyper["budget"]["max_wall_clock_seconds"] / 3600
    check(
        f"the worst case is the rate x the stored wall-clock cap ({est_.get('cost', {}).get('max')})",
        Decimal(est_["cost"]["max"]["amount"]) == worst.quantize(Decimal("0.0001"))
        and dev["reservation"]["worst_case_committed_cost"] == est_["cost"]["max"],
    )
    check(
        "the memory need is from the recorded model facts and fits the A100",
        est_["memory_fit"]["status"] == "fits",
    )
    check(
        "no measured throughput: the minimum is unknown, never zero",
        est_["duration"]["min_seconds"] is None
        and est_["cost"]["min"] is None
        and {"part": "duration.min", "reason": "throughput_unavailable"} in dev["unknowns"],
    )
    check(
        "the AUTO inputs it was resolved from are current",
        body["auto_inputs"] == {"status": "current", "changed": []},
    )
    check(
        "the only paid-start blocker is the stop-lag headroom (FTF-H018)",
        dev["paid_start"] == {"allowed": False, "reasons": ["stop_lag_headroom_unknown"]}
        and body["paid_start"]["reasons"] == [],
    )
    check(
        "the inputs name the stored config, facts, statistics and policy",
        body["inputs"]["config_sha256"]
        == rows(
            env, "SELECT config_sha256 FROM training_experiments WHERE id=:i", i=uuid.UUID(auto_id)
        )[0]["config_sha256"]
        and body["inputs"]["model_facts"]["artifact_id"] == str(art.id)
        and body["inputs"]["token_statistics"]["record_count"] >= 200
        and body["inputs"]["budget_policy"]["remaining"] == "1000.0000",
    )
    again = estimate(auto_id, expected_inputs_sha256=body["inputs_sha256"]).json
    check(
        "the same stored inputs again: the same digest, matches_expected true",
        again["inputs_sha256"] == body["inputs_sha256"]
        and again["matches_expected"] is True
        and again["devices"][0]["estimate"]["cost"] == est_["cost"],
    )
    check("estimating wrote nothing: no row, no audit event, no reservation", counts(env) == before)
    state["sha"] = body["inputs_sha256"]

    # An unverified rate, an expired rate.
    unverified = cost_profile(fx, verified=False)
    got = estimate(auto_id, unverified).json
    check(
        "an unverified rate: shown verified false and blocking",
        got["rate_verified"] is False
        and got["devices"][0]["paid_start"]["reasons"]
        == ["rate_profile_unverified", "stop_lag_headroom_unknown"],
    )
    expired = cost_profile(fx, recorded=timedelta(days=60), expires=-timedelta(days=1))
    got = estimate(auto_id, expired).json
    check(
        f"an expired rate: the device estimate BLOCKED rate_profile_expired, no cost ({str(got)[:200]})",
        got["devices"][0]["estimate"]["status"] == "BLOCKED"
        and got["devices"][0]["estimate"]["code"] == "rate_profile_expired"
        and got["devices"][0]["paid_start"]["reasons"] == ["rate_profile_expired"],
    )

    # The ADVANCED experiment: its artifact has no recorded facts -> VRAM need unknown.
    got = estimate(adv).json
    check(
        f"no recorded model facts: memory unknown and blocking ({str(got)[:200]})",
        got["status"] == "ESTIMATED"
        and got["devices"][0]["estimate"]["memory_fit"]["status"] == "unknown"
        and got["devices"][0]["paid_start"]["reasons"]
        == ["memory_fit_unknown", "stop_lag_headroom_unknown"]
        and got["inputs"]["model_facts"] is None
        and got["auto_inputs"]["status"] == "not_applicable",
    )

    # A reservation that leaves less than the worst case changes the inputs.
    _, error = fx.run(
        lambda s: budget_policy_crud.reserve_budget_allocation(
            s, fx.ctx, fx.project_id, amount=Decimal("999"), scope="training", actor=BUDGET_ACTOR
        )
    )
    check(f"999 of 1000 reserved ({error})", error is None)
    got = estimate(auto_id, expected_inputs_sha256=state["sha"]).json
    check(
        f"a changed budget: another digest, matches_expected false, both blockers ({got['paid_start']} {got['devices'][0]['paid_start']})",
        got["inputs_sha256"] != state["sha"]
        and got["matches_expected"] is False
        and got["paid_start"]["reasons"] == ["estimate_inputs_changed"]
        and got["devices"][0]["paid_start"]["reasons"]
        == ["budget_headroom_exceeded", "stop_lag_headroom_unknown"]
        and got["inputs"]["budget_policy"]["remaining"] == "1.0000",
    )
    _, error = fx.run(
        lambda s: budget_policy_crud.release_budget_allocation(
            s, fx.ctx, fx.project_id, amount=Decimal("999"), scope="training", actor=BUDGET_ACTOR
        )
    )
    check(f"the reservation is released ({error})", error is None)
    got = estimate(auto_id, expected_inputs_sha256=state["sha"]).json
    check(
        "released: the stored inputs are the first estimate's again, so is the digest (reproducible)",
        got["inputs"]["budget_policy"]["remaining"] == "1000.0000"
        and got["devices"][0]["paid_start"]["reasons"] == ["stop_lag_headroom_unknown"]
        and got["inputs_sha256"] == state["sha"]
        and got["matches_expected"] is True,
    )
    return state


def section_auto_changed(env: Any, client: Any, fx: Any, state: dict[str, Any]) -> None:
    _, error = fx.run(
        lambda s: inputs_store.record_hardware_profile(
            s, fx.ctx, result=unit.supported_profile(40960), worker_id="worker-a100-40", actor=ACTOR
        )
    )
    check(f"a newer SUPPORTED profile with another device is recorded ({error})", error is None)
    got = client.call(
        "POST",
        estimate_path(fx),
        "org1:ml_engineer",
        {"experiment_id": state["auto"], "cost_profile_id": str(state["cost"])},
    ).json
    check(
        f"the AUTO hardware changed since resolution: named and blocking ({got['auto_inputs']} {got['paid_start']})",
        got["auto_inputs"] == {"status": "changed", "changed": ["hardware"]}
        and got["paid_start"]["reasons"] == ["config_inputs_changed"]
        and got["paid_start"]["allowed_device_uuids"] == [],
    )


def section_access(env: Any, client: Any, fx: Any, foreign: Any, state: dict[str, Any]) -> None:
    body = {"experiment_id": state["auto"], "cost_profile_id": str(state["cost"])}
    for who, want in (
        ("org1:viewer", 403),
        ("org1:evaluator", 403),
        ("org1:organization_admin", 200),
    ):
        got = client.call("POST", estimate_path(fx), who, body)
        check(f"{who}: {want} ({got.status} {got.detail})", got.status == want)
    got = client.call("POST", estimate_path(fx), None, body)
    check(
        f"unauthenticated: 401 ({got.status})",
        (got.status, got.detail) == (401, "not_authenticated"),
    )
    got = client.call("POST", estimate_path(fx), "org2:ml_engineer", body)
    check(
        f"organization 2 on organization 1's path: 403 ({got.status} {got.detail})",
        (got.status, got.detail) == (403, "role_not_authorized"),
    )
    # An experiment of organization 2.
    foreign_cost = cost_profile(foreign)
    got = client.call(
        "POST",
        routes_proof.base_path(foreign),
        "org2:ml_engineer",
        routes_proof.post(foreign, "exp-f", "k-f"),
    )
    check(f"organization 2 stores its own experiment ({got.status})", got.status == 201)
    foreign_exp = (got.json or {}).get("id")
    answers = {}
    for label, exp_id, path in (
        ("a missing experiment", str(uuid.uuid4()), estimate_path(fx)),
        ("organization 2's experiment", foreign_exp, estimate_path(fx)),
        (
            "organization 1's experiment under organization 2's project id",
            state["auto"],
            estimate_path(fx, foreign.project_id),
        ),
    ):
        got = client.call(
            "POST",
            path,
            "org1:ml_engineer",
            {"experiment_id": exp_id, "cost_profile_id": str(state["cost"])},
        )
        answers[label] = (got.status, got.raw)
        check(
            f"{label}: 404 not_found ({got.status} {got.raw[:80]!r})",
            (got.status, got.json) == (404, {"detail": "not_found"}),
        )
    check("every not-found answer is byte-identical", len(set(answers.values())) == 1)
    got = client.call(
        "POST",
        estimate_path(foreign),
        "org2:ml_engineer",
        {"experiment_id": state["auto"], "cost_profile_id": str(foreign_cost)},
    )
    check(
        f"organization 2 asking for organization 1's experiment on its own path: 404 ({got.status})",
        (got.status, got.json) == (404, {"detail": "not_found"}),
    )
    foreign_rate = client.call(
        "POST",
        estimate_path(fx),
        "org1:ml_engineer",
        {"experiment_id": state["auto"], "cost_profile_id": str(foreign_cost)},
    ).json
    missing_rate = client.call(
        "POST",
        estimate_path(fx),
        "org1:ml_engineer",
        {"experiment_id": state["auto"], "cost_profile_id": str(uuid.uuid4())},
    ).json
    check(
        "organization 2's cost profile is the same BLOCKED rate_profile_unavailable as a missing one",
        foreign_rate["devices"][0]["estimate"]["code"] == "rate_profile_unavailable"
        and foreign_rate["inputs"]["rate_profile"] is None
        and {k: v for k, v in foreign_rate.items() if k != "as_of"}
        == {k: v for k, v in missing_rate.items() if k != "as_of"},
    )


def main() -> None:
    global _GUARD
    _GUARD = collectors_guard.start(__file__)
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    result = split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{result.stdout}\n{result.stderr}", result.returncode == 0)
    if result.returncode != 0:
        _finish()
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    fx = autoproof.AutoFixture(env, "est-0703")
    fx.budget()
    foreign = autoproof.AutoFixture(env, "est-0703-foreign", org=2)
    foreign.budget()
    art = autoproof.Artifact(fx, "est-base", unit.llama_files())
    with routes_proof.serve_real_app(app_url) as host:
        client = routes_proof.Client(host)
        with autoproof.Session(env.owner) as session:
            for label, org, roles in (
                (
                    "org1",
                    env.org1,
                    (Role.ML_ENGINEER, Role.VIEWER, Role.EVALUATOR, Role.ORGANIZATION_ADMIN),
                ),
                ("org2", env.org2, (Role.ML_ENGINEER,)),
            ):
                for role in roles:
                    subject = client.login(label, role)
                    routes_proof.membership_store.grant_membership(
                        session,
                        organization_id=org,
                        issuer=routes_proof.ISSUER,
                        subject=subject,
                        role=role.value,
                    )
            session.commit()
        state = section_live(env, client, fx, art, app_url)
        section_access(env, client, fx, foreign, state)
        section_auto_changed(env, client, fx, state)
    _finish()


if __name__ == "__main__":
    main()
