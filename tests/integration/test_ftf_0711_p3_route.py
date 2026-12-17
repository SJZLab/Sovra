#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0711-P3 -- the training run metrics read route on the REAL `create_app()` over PostgreSQL 16
as the restricted `sovra_app` role, through the live auth path (a signed session cookie ->
`SessionPrincipalResolver` -> the database membership lookup -> `require_role`; the server and
client of tests/integration/test_ftf_0701_routes.py), reading a REAL run's metrics: `training-job
prepare` then `training-job run` with the real pinned Axolotl on CPU and the dataset bytes in the
live SeaweedFS bucket (`--object-store seaweedfs`, CI job `training-prepare-integration`), with the
world, leases and commands of tests/integration/test_ftf_r003_p5b_prepare_run.py.

  - R1 every member role reads the run: 200, `TrainingRunMetrics`-valid; generation 1's attempt is
    the run's (the attempt with the larger epoch / later writes), COMPLETED at the run's last step,
    its points equal to the stored rows; an earlier partial attempt of the same generation is
    listed as `other_attempts`, never as the result.
  - R2 the cost before any ledger row: the run's lease is `unreconciled`, no amount, not settled.
    After real ledger rows written through the FTF-0807 store (a PENDING then a SETTLED
    reconciliation of that lease): the lease's LATEST row as recorded, its total, settled.
  - R3 another organization's member asking with its own organization gets the same 404
    `not_found` as a missing run and a missing project; asking under this organization's path is
    refused by the role gate; no session is 401.
  - R4 `generation` narrows; a generation with no points still answers (the run's leases); a
    malformed or unknown query parameter is 400 `invalid_body`.
  - R5 it writes nothing: every table the run touches has the same rows after the reads.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0711_p3_route.py --object-store seaweedfs
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "apps.api.app.training.run_metrics_routes",
    "apps.api.app.training.run_metrics_view",
    "apps.api.app.training.run_metrics_store",
    "apps.api.app.compute.cost_ledger_store",
    "apps.api.app.main",
    "workers.training.training_job",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


m1 = _load("ftf_0711_p1_live", "tests/integration/test_ftf_0711_p1_metrics.py")
web = _load("ftf_0701_routes_live", "tests/integration/test_ftf_0701_routes.py")
p5b = m1.p5b

import jsonschema  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402

from app.auth import membership_store  # noqa: E402
from app.auth.rbac_middleware import Role  # noqa: E402
from app.compute import cost_ledger_store as ledger  # noqa: E402
from app.costs.cost_profile_crud import ActorInfo, create_cost_profile  # noqa: E402
from app.db.tenant_context import tenant_scoped_session_for  # noqa: E402
from app.training import run_metrics_store as rm  # noqa: E402

CID = "FTF-0711-P3"
FAILURES: list[str] = []
CHECKS = [0]
SCHEMA = ROOT / "packages" / "contracts" / "jsonschema" / "07-domain.schema.json"
TABLES = (
    "training_run_metrics",
    "compute_lease_heartbeats",
    "compute_cost_ledger",
    "compute_cost_bindings",
    "audit_events",
)


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    for other in (m1, web, p5b, p5b.p5a):
        FAILURES.extend(other.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} the run metrics read route on the real app and stores: all {CHECKS[0]} checks passed"
    )
    sys.exit(0)


def validator() -> Any:
    defs = json.loads(SCHEMA.read_text(encoding="utf-8"))["$defs"]
    return jsonschema.Draft202012Validator(
        {"$ref": "#/$defs/TrainingRunMetrics", "$defs": defs},
        format_checker=jsonschema.FormatChecker(),
    )


def counts(live: Any) -> tuple[int, ...]:
    return tuple(int(live.env.scalar(f"SELECT count(*) FROM {t}") or 0) for t in TABLES)


def path(org: Any, project: Any, job: Any) -> str:
    return f"/api/v1/organizations/{org}/projects/{project}/training/runs/{job}/metrics"


def section_read(
    live: Any, client: Any, job: Any, receipt: dict[str, Any], partial: uuid.UUID
) -> dict[str, Any]:
    rows = m1.stored(live, job.id)
    run_attempt = next((r["attempt_id"] for r in rows if r["kind"] == rm.KIND_END), None)
    mine = [r for r in rows if r["attempt_id"] == run_attempt]
    target = path(live.org, live.project, job.id)
    check_schema = validator()
    body: dict[str, Any] = {}
    for role in Role:
        got = client.call("GET", target, f"org1:{role.value}")
        errors = (
            [e.message for e in check_schema.iter_errors(got.json)]
            if got.status == 200
            else ["not 200"]
        )
        check(
            f"R1 {role.value} reads the run: 200, TrainingRunMetrics-valid ({got.status} {got.detail} {errors[:1]})",
            got.status == 200 and not errors,
        )
        body = got.json if got.status == 200 else body
    gens = body.get("generations", [])
    gen = gens[0] if gens else {}
    check(
        f"R1 generation 1's attempt is the run's, COMPLETED at its last step; the earlier partial attempt is listed, not the result ({gen.get('attempt_id')}, {gen.get('completed')}, {gen.get('end_step')}, {gen.get('other_attempts')})",
        len(gens) == 1
        and gen.get("publication_generation") == 1
        and gen.get("attempt_id") == str(run_attempt)
        and gen.get("completed") is True
        and gen.get("end_step") == receipt.get("global_step")
        and gen.get("other_attempts") == [str(partial)],
    )
    train_rows = [r for r in mine if r["kind"] == rm.KIND_TRAIN]
    check(
        f"R1 its train points are the stored rows of that attempt, step by step ({len(gen.get('train', []))} vs {len(train_rows)})",
        gen.get("train")
        == [
            {
                "step": r["step"],
                "epoch": r["epoch"],
                "loss": r["loss"],
                "learning_rate": r["learning_rate"],
                "grad_norm": r["grad_norm"],
                "trainable_tokens": r["trainable_tokens"],
            }
            for r in train_rows
        ]
        and len(train_rows) == receipt.get("global_step"),
    )
    check(
        "R1 ...its evaluations and its CPU peak memory too",
        gen.get("eval")
        == [
            {"step": r["step"], "eval_loss": r["eval_loss"]}
            for r in mine
            if r["kind"] == rm.KIND_EVAL
        ]
        and gen.get("preflight_memory")
        == [
            {"device_index": r["device_index"], "peak_memory_bytes": r["peak_memory_bytes"]}
            for r in mine
            if r["kind"] == rm.KIND_PREFLIGHT_MEMORY
        ]
        and len(gen.get("preflight_memory", [])) == 1,
    )
    cost = body.get("cost", {})
    check(
        f"R2 before any ledger row: the run's lease is unreconciled, no amount, not settled ({cost})",
        cost.get("unreconciled_leases") == [job.lease.lease_id]
        and cost.get("leases") == []
        and cost.get("totals") == []
        and cost.get("settled") is False,
    )
    return body


def section_cost(live: Any, client: Any, job: Any) -> None:
    ctx = live.w.ctx
    lease = uuid.UUID(job.lease.lease_id)
    with tenant_scoped_session_for(live.env.factory, ctx) as session:
        profile = create_cost_profile(
            session, ctx, profile_type="local_hardware", label=f"p3-{uuid.uuid4().hex[:8]}", rate_unit="per_gpu_hour",
            rate_amount=Decimal("1.10"), currency="USD", source="proof worksheet",
            rate_recorded_at=datetime.now(UTC) - timedelta(days=1), expires_at=None,
            actor=ActorInfo("worker", "cost-proof", "req-cost-p3"),
        ).id  # fmt: skip
    with tenant_scoped_session_for(live.env.factory, ctx) as session:
        binding = ledger.bind_cost_profile(
            session,
            ctx,
            lease_id=lease,
            provider="local_nvidia",
            project_id=live.project,
            job_id=job.id,
            cost_profile_id=profile,
            gpu_count=1,
        )
        for status, accrued, settled, outstanding, reasons in (
            ("PENDING", Decimal("0.4200"), None, Decimal("0.4200"), ("bill_pending",)),
            ("SETTLED", Decimal("0.5500"), Decimal("0.5500"), Decimal("0.0000"), ()),
        ):
            ledger.append_cost_entry(
                session, ctx, binding, record_key=ledger.record_key_for(lease, {"status": status, "accrued": str(accrued)}),
                status=status, currency="USD", accrued_cost=accrued, settled_cost=settled, outstanding=outstanding,
                pending_reasons=reasons, basis="lifetime_and_meter", instance_seconds=60, cancelled=False,
                rate_profile_id=profile, components={},
            )  # fmt: skip
    got = client.call("GET", path(live.org, live.project, job.id), "org1:ml_engineer")
    cost = got.json.get("cost", {}) if got.status == 200 else {}
    entry = (cost.get("leases") or [{}])[0]
    check(
        f"R2 after a PENDING then a SETTLED reconciliation: the lease's LATEST row as recorded, its total, settled ({cost})",
        got.status == 200
        and (
            entry.get("lease_id"),
            entry.get("status"),
            entry.get("currency"),
            entry.get("accrued_cost"),
            entry.get("settled_cost"),
            entry.get("outstanding"),
            entry.get("pending_reasons"),
        )
        == (job.lease.lease_id, "SETTLED", "USD", "0.5500", "0.5500", "0.0000", [])
        and cost.get("unreconciled_leases") == []
        and cost.get("totals")
        == [{"currency": "USD", "accrued_cost": "0.5500", "outstanding": "0.0000"}]
        and cost.get("settled") is True,
    )
    check(
        "R2 ...and the answer is still TrainingRunMetrics-valid",
        got.status == 200 and validator().is_valid(got.json),
    )


def section_isolation(live: Any, client: Any, job: Any) -> None:
    own = client.call("GET", path(live.org, live.project, uuid.uuid4()), "org1:ml_engineer")
    check(
        f"R3 a missing run: 404 not_found ({own.status} {own.detail})",
        (own.status, own.detail) == (404, "not_found"),
    )
    missing_project = client.call("GET", path(live.org, uuid.uuid4(), job.id), "org1:ml_engineer")
    check(
        f"R3 the run under a missing project: the same 404 ({missing_project.status} {missing_project.raw!r})",
        missing_project.status == 404 and missing_project.raw == own.raw,
    )
    foreign = client.call("GET", path(live.env.org2, live.project, job.id), "org2:ml_engineer")
    check(
        f"R3 another organization's member, under its own organization: the same 404, byte for byte ({foreign.status} {foreign.raw!r})",
        foreign.status == 404 and foreign.raw == own.raw,
    )
    crossing = client.call("GET", path(live.org, live.project, job.id), "org2:ml_engineer")
    check(
        f"R3 another organization's member under this organization's path: refused by the role gate ({crossing.status} {crossing.detail})",
        crossing.status == 403,
    )
    anonymous = client.call("GET", path(live.org, live.project, job.id), None)
    check(f"R3 no session: 401 ({anonymous.status})", anonymous.status == 401)


def section_query(live: Any, client: Any, job: Any, body: dict[str, Any]) -> None:
    target = path(live.org, live.project, job.id)
    one = client.call("GET", f"{target}?generation=1", "org1:ml_engineer")
    check(
        "R4 ?generation=1: the same generation",
        one.status == 200 and one.json.get("generations") == body.get("generations"),
    )
    two = client.call("GET", f"{target}?generation=2", "org1:ml_engineer")
    check(
        f"R4 ?generation=2 (none recorded): an answer with no generations and the run's cost ({two.status})",
        two.status == 200
        and two.json.get("generations") == []
        and two.json.get("cost", {}).get("unreconciled_leases") == [job.lease.lease_id],
    )
    for query in (
        "generation=0",
        "generation=01",
        "generation=x",
        "limit=5",
        "generation=1&generation=1",
    ):
        got = client.call("GET", f"{target}?{query}", "org1:ml_engineer")
        check(
            f"R4 ?{query}: 400 invalid_body ({got.status} {got.detail})",
            (got.status, got.detail) == (400, "invalid_body"),
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object-store", choices=("standin", "seaweedfs"), default="standin")
    options = parser.parse_args()
    split_proof = p5b.split_proof
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    done = split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    live = p5b.Live(env, app_url, options.object_store)
    live.experiment = live.create_experiment(
        "p3-route", hyperparameters__checkpoint_interval_steps=m1.INTERVAL
    )
    try:
        job = m1.Job(live)
        # An earlier partial attempt of generation 1 under the run's lease (it never ended).
        partial = uuid.uuid4()
        point = rm.TrainMetric(
            step=1, epoch=0.1, loss=9.0, learning_rate=0.0, grad_norm=0.0, trainable_tokens=1
        )
        _r, error = m1.write(live, live.w.ctx, **job.common(attempt_id=partial, train=[point]))
        check(
            f"an earlier partial attempt of generation 1 is stored ({m1.code_of(error)})",
            error is None,
        )
        code, result = job.run()
        receipt = result.get("receipt", {})
        check(
            f"the run COMPLETED with its metrics RECORDED ({code} {result.get('status')} {result.get('metrics')})",
            code == cli.EXIT_SUPPORTED
            and result.get("status") == "COMPLETED"
            and result.get("metrics", {}).get("status") == "RECORDED",
        )
        with web.serve_real_app(app_url) as base:
            client = web.Client(base)
            with Session(env.owner) as session:
                for label, org, roles in (
                    ("org1", env.org1, tuple(Role)),
                    ("org2", env.org2, (Role.ML_ENGINEER,)),
                ):
                    for role in roles:
                        subject = client.login(label, role)
                        membership_store.grant_membership(
                            session,
                            organization_id=org,
                            issuer=web.ISSUER,
                            subject=subject,
                            role=role.value,
                        )
                session.commit()
            before = counts(live)
            body = section_read(live, client, job, receipt, partial)
            section_query(live, client, job, body)
            section_isolation(live, client, job)
            check(
                f"R5 the reads wrote nothing ({counts(live)} vs {before})", counts(live) == before
            )
            section_cost(live, client, job)
    finally:
        shutil.rmtree(live.work, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
