#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0703-P2 real proof: recorded preflight calibrations on a live PostgreSQL 16, through the REAL
`create_app()` and the live auth path, as the restricted `sovra_app` role.

Migration 0053 runs (upgrade head, downgrade to 0052_compute_reconciliations by name, upgrade
head; exactly one head with 0053 on its chain). Then:

- catalog: ENABLE + FORCE row-level security, one non-allow-all `tenant_isolation` policy, SELECT +
  INSERT only for `sovra_app`, the insert guard and the immutability trigger;
- the REAL worker entry `python -m workers.training preflight-calibration` on this GPU-less runner:
  BLOCKED with the FTF-0705 code and BLOCKED_EXTERNAL, exit 3, no row;
- the worker flow on a SIMULATED GPU (CLAUDE.md "GPU evidence until release"): the FTF-0705
  validation result is a scripted SUPPORTED profile and the preflight probe a scripted report; the
  base artifact is really verified (FTF-0706, bucket double) and the measurement is really recorded
  through the tenant-scoped app-role session. Owed on real hardware: the PR body;
- the live estimate route: before the measurement the device is `calibration_unavailable`; after it
  the device is `measured` and the duration / cost minimum are numbers; a newer hardware profile
  with another driver makes it `calibration_stale`;
- tampering and isolation: the guard refuses a row at another config hash or project, UPDATE and
  DELETE are refused for `sovra_app` and the owner; organization 2 reads no row, cannot insert one
  for organization 1, and cannot record for organization 1's experiment (`not_found`).

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0703_p2_calibrations.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import collectors_guard  # noqa: E402  (FTF-TESTXMOD-F1)
import test_ftf_0519_p1_split_manifests as split_proof  # noqa: E402
import test_ftf_0701_routes as routes_proof  # noqa: E402
import test_ftf_0702_p2 as unit  # noqa: E402
import test_ftf_0702_p2_auto_inputs as autoproof  # noqa: E402
import test_ftf_0703_estimate as p1proof  # noqa: E402
import test_ftf_0706 as t6  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import preflight_calibration as pc  # noqa: E402
from workers.training import preflight_calibration_recording as rec  # noqa: E402
from workers.training.nvidia_environment_validation import CommandResult  # noqa: E402

from app.auth.rbac_middleware import Role  # noqa: E402
from app.training import auto_inputs_store as inputs_store  # noqa: E402
from app.training import preflight_calibration_store as store  # noqa: E402

CID = "FTF-0703-P2"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "training_preflight_calibrations"
ACTOR = inputs_store.RecordingActor("training-worker", "req-0703-p2")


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
        print(f"{CID} calibration real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} calibration real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def rows(env: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    return autoproof.rows(env, sql, **params)


def owner_fails(env: Any, sql: str, **params: Any) -> str | None:
    try:
        with env.owner.begin() as conn:
            conn.execute(text(sql), params)
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return None


class ScriptedProbe:
    """The SIMULATED GPU's preflight probe: answers the calibration argv with a scripted report for
    exactly the request it was given (never a production path)."""

    def __init__(self, tokens_per_second: int) -> None:
        self.tps = tokens_per_second
        self.calls: list[list[str]] = []

    def run(self, argv: Any, timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        args = json.loads(argv[4])
        tokens = args["micro_batch_size"] * args["max_seq_length"]
        elapsed = tokens * args["measured_steps"] * 1_000_000_000 // self.tps
        rate = tokens * args["measured_steps"] * 1_000_000_000 // elapsed
        report = {
            "ok": True,
            "device_name": unit.supported_profile().gpus[0].name,
            "torch_version": "2.4.0",
            "cuda_version": "12.4",
            "tokens_per_step": tokens,
            "measured_steps": args["measured_steps"],
            "elapsed_ns": elapsed,
            "tokens_per_second": rate,
            "peak_memory_bytes": 41 * 1024**3,
            "input_kind": pc.INPUT_KIND,
        }
        return CommandResult(0, json.dumps(report, sort_keys=True), "")


def section_catalog(env: Any) -> None:
    row = rows(
        env, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname=:t", t=TABLE
    )
    check(
        f"{TABLE}: RLS enabled and forced",
        row == [{"relrowsecurity": True, "relforcerowsecurity": True}],
    )
    policies = rows(
        env, "SELECT policyname, qual, with_check FROM pg_policies WHERE tablename=:t", t=TABLE
    )
    check(
        f"{TABLE}: one tenant_isolation policy, not allow-all ({policies})",
        len(policies) == 1
        and policies[0]["policyname"] == "tenant_isolation"
        and "app.current_organization_id" in (policies[0]["qual"] or "")
        and "app.current_organization_id" in (policies[0]["with_check"] or ""),
    )
    grants = {
        r["privilege_type"]
        for r in rows(
            env,
            "SELECT privilege_type FROM information_schema.role_table_grants WHERE table_name=:t AND grantee='sovra_app'",
            t=TABLE,
        )
    }
    check(
        f"{TABLE}: sovra_app has SELECT and INSERT only ({grants})", grants == {"SELECT", "INSERT"}
    )
    triggers = {
        r["tgname"]
        for r in rows(
            env,
            "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND NOT tgisinternal",
            t=TABLE,
        )
    }
    check(
        f"{TABLE}: guard and immutability triggers ({triggers})",
        triggers == {f"{TABLE}_immutable", f"{TABLE}_insert_guard"},
    )


def real_entry(env: Any, fx: Any, exp_id: str, app_url: str) -> None:
    work = tempfile.mkdtemp(prefix="ftf0703p2-entry-")
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full.update(
        {
            "SOVRA_DATABASE_URL": app_url,
            "SOVRA_TRAINING_WORKER_ID": "ci-runner-0703",
            "SOVRA_STORAGE_S3_SCHEME": "http",
            "SOVRA_STORAGE_S3_HOST": "127.0.0.1",
            "SOVRA_STORAGE_S3_PORT": "9",
            "SOVRA_STORAGE_S3_REGION": "us-east-1",
            "SOVRA_STORAGE_S3_ACCESS_KEY": "unused",
            "SOVRA_STORAGE_S3_SECRET_KEY": "unused",
            "SOVRA_STORAGE_S3_BUCKET": "unused",
        }
    )
    before = int(env.scalar(f"SELECT count(*) FROM {TABLE}") or 0)
    try:
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "workers.training",
                "preflight-calibration",
                "--organization-id",
                str(fx.ctx.organization_id),
                "--project-id",
                str(fx.project_id),
                "--experiment-id",
                exp_id,
                "--artifact-bucket",
                t6.BUCKET,
                "--tenant-key-prefix",
                "t/",
                "--device-index",
                "0",
                "--min-gpu-vram-gb",
                "16",
                "--min-free-storage-gb",
                "1",
                "--work-dir",
                work,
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
        f"the REAL preflight-calibration entry on this GPU-less runner: BLOCKED_EXTERNAL, exit 3 ({run.returncode} {run.stdout[-200:]} {run.stderr[-300:]})",
        run.returncode == 3
        and out.get("status") == "BLOCKED"
        and out.get("blocked_external") is True
        and out.get("code") in ("nvidia_smi_not_found", "gpu_absent", "driver_not_loaded"),
    )
    check(
        "...and it recorded nothing",
        int(env.scalar(f"SELECT count(*) FROM {TABLE}") or 0) == before,
    )


def simulated_run(env: Any, fx: Any, art: Any, exp_id: str, tps: int, profile: Any) -> Any:
    probe = ScriptedProbe(tps)
    work = Path(tempfile.mkdtemp(prefix="ftf0703p2-sim-"))
    try:
        with p1proof_patch(
            rec, {"validate_nvidia_environment": lambda requirements, host: profile}
        ):
            return (
                rec.run_preflight_calibration(
                    env.factory,
                    fx.ctx.organization_id,
                    project_id=fx.project_id,
                    experiment_id=uuid.UUID(exp_id),
                    device_index=0,
                    requirements_for=lambda dtype: dtype,
                    connection=t6.CONNECTION,
                    work_dir=work,
                    worker_id="simulated-gpu-worker",
                    request_id="req-sim",
                    host=probe,
                    fetch=art.store.fetch,
                ),
                probe,
                work,
            )
    finally:
        check("the simulated run left no verified file", list(work.iterdir()) == [])
        shutil.rmtree(work, ignore_errors=True)


class p1proof_patch:  # noqa: N801
    def __init__(self, module: Any, names: dict[str, Any]) -> None:
        self.module, self.names, self.saved = module, names, {}

    def __enter__(self) -> None:
        for k, v in self.names.items():
            self.saved[k] = getattr(self.module, k)
            setattr(self.module, k, v)

    def __exit__(self, *exc: Any) -> None:
        for k, v in self.saved.items():
            setattr(self.module, k, v)


def section_live(env: Any, client: Any, fx: Any, art: Any, app_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {}
    who = "org1:ml_engineer"
    cost = p1proof.cost_profile(fx)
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
        autoproof.auto_body(fx, art, "k-auto-p2", "fit_longest"),
    )
    check(f"an AUTO experiment is stored ({got.status})", got.status == 201)
    exp_id = (got.json or {}).get("id")
    state["exp"] = exp_id

    def estimate() -> dict[str, Any]:
        res = client.call(
            "POST",
            p1proof.estimate_path(fx),
            who,
            {"experiment_id": exp_id, "cost_profile_id": str(cost)},
        )
        return res.json or {}

    body = estimate()
    check(
        "before any measurement: the device is calibration_unavailable, the minimum unknown",
        body["devices"][0]["calibration"]
        == {"status": "unknown", "unknown_reason": "calibration_unavailable"}
        and body["devices"][0]["estimate"]["duration"]["min_seconds"] is None
        and body["calibration"]["status"] == "unknown",
    )
    first_sha = body["inputs_sha256"]

    real_entry(env, fx, exp_id, app_url)

    # SIMULATED GPU: scripted FTF-0705 profile + scripted preflight report; real verify + record.
    profile = unit.supported_profile()
    run, probe, work = simulated_run(env, fx, art, exp_id, 3000, profile)
    check(
        f"the simulated run recorded a measurement ({run.to_dict()})",
        run.calibration_id is not None and run.result.status == "MEASURED",
    )
    args = json.loads(probe.calls[0][4]) if probe.calls else {}
    cfg = rows(
        env,
        "SELECT config_json, config_sha256 FROM training_experiments WHERE id=:i",
        i=uuid.UUID(exp_id),
    )[0]
    check(
        "the probe was asked for the stored config's own shape on the verified artifact directory",
        args.get("max_seq_length") == cfg["config_json"]["hyperparameters"]["max_seq_length"]
        and args.get("micro_batch_size")
        == cfg["config_json"]["hyperparameters"]["micro_batch_size"]
        and args.get("lora_rank") == cfg["config_json"]["adapter"]["lora_rank"]
        and str(args.get("model_dir", "")).startswith(str(work)),
    )
    row = rows(env, f"SELECT * FROM {TABLE} WHERE id=:i", i=run.calibration_id)
    check(
        "the stored row is the measurement, bound to the experiment and its config hash",
        len(row) == 1
        and row[0]["organization_id"] == fx.ctx.organization_id
        and row[0]["experiment_id"] == uuid.UUID(exp_id)
        and row[0]["config_sha256"] == cfg["config_sha256"]
        and row[0]["device_uuid"] == profile.gpus[0].uuid
        and row[0]["tokens_per_second"] == run.result.tokens_per_second
        and row[0]["worker_id"] == "simulated-gpu-worker"
        and row[0]["probe_sha256"] == pc.CALIBRATION_PROBE_SHA256,
    )
    audits = rows(
        env,
        "SELECT details_json AS d FROM audit_events WHERE action='training_preflight_calibration.record'",
    )
    check(
        "one content-free audit row",
        len(audits) == 1
        and set(audits[0]["d"])
        == {"experiment_id", "config_sha256", "tokens_per_second", "report_sha256"},
    )

    body = estimate()
    dev = body["devices"][0]
    tokens = rows(
        env,
        "SELECT record_count FROM auto_token_statistics WHERE split_manifest_id=:m",
        m=fx.manifest_id,
    )[0]["record_count"]
    hyper = cfg["config_json"]["hyperparameters"]
    want_seconds = -(
        -tokens * hyper["max_seq_length"] * hyper["epochs"] // run.result.tokens_per_second
    )
    check(
        f"after the measurement: the device is measured ({dev['calibration']})",
        dev["calibration"]["status"] == "measured"
        and dev["calibration"]["calibration_id"] == str(run.calibration_id)
        and body["calibration"] == {"status": "measured", "measured_devices": 1, "devices": 1},
    )
    check(
        f"the duration minimum is records x seq x epochs / measured rate ({dev['estimate']['duration']['min_seconds']} vs {want_seconds})",
        dev["estimate"]["duration"]["min_seconds"] == want_seconds
        and dev["estimate"]["cost"]["min"] is not None,
    )
    check(
        "the measurement changed the inputs digest",
        body["inputs_sha256"] != first_sha
        and body["inputs"]["calibrations"][0]["calibration_id"] == str(run.calibration_id),
    )

    # A measurement of another config is refused by the store.
    other = replace(run.result, config_sha256="d" * 64)
    _, error = fx.run(
        lambda s: store.record_preflight_calibration(
            s,
            fx.ctx,
            project_id=fx.project_id,
            experiment_id=uuid.UUID(exp_id),
            measured=other,
            worker_id="w",
            actor=ACTOR,
        )
    )
    check(
        f"a measurement of another config: calibration_config_mismatch ({error})",
        isinstance(error, store.PreflightCalibrationError)
        and error.code == "calibration_config_mismatch",
    )

    # A newer profile with another driver: the measurement is stale.
    newer = replace(
        profile,
        gpus=tuple(replace(g, driver_version="560.1.1") for g in profile.gpus),
        driver_version="560.1.1",
    )
    _, error = fx.run(
        lambda s: inputs_store.record_hardware_profile(
            s, fx.ctx, result=newer, worker_id="worker-a100", actor=ACTOR
        )
    )
    check(f"a newer profile with another driver is recorded ({error})", error is None)
    body = estimate()
    check(
        f"another driver now: calibration_stale, the minimum unknown again ({body['devices'][0]['calibration']})",
        body["devices"][0]["calibration"]
        == {
            "status": "unknown",
            "unknown_reason": "calibration_stale",
            "calibration_id": str(run.calibration_id),
        }
        and body["devices"][0]["estimate"]["duration"]["min_seconds"] is None,
    )
    state["row"] = row[0] if row else None
    state["measured"] = run.result
    state["cfg"] = cfg
    return state


def section_tamper(env: Any, fx: Any, foreign: Any, state: dict[str, Any]) -> None:
    row = state["row"]
    if row is None:
        check("a stored row to tamper with", False)
        return
    cols = [c for c in row if c not in ("id", "recorded_at")]
    insert = f"INSERT INTO {TABLE} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"
    failed = owner_fails(env, insert, **{**row, "config_sha256": "e" * 64})
    check(
        f"the guard refuses a row at another config hash ({failed})",
        failed is not None
        and "a calibration names an experiment of its project at its config hash" in failed,
    )
    failed = owner_fails(
        env,
        insert,
        **{**row, "project_id": foreign.project_id, "organization_id": foreign.ctx.organization_id},
    )
    check(
        f"the guard refuses a row naming another organization's project for this experiment ({failed})",
        failed is not None,
    )
    # Same organization, another project: the guard alone refuses it (the experiment is visible to
    # this tenant, only its project differs).
    sibling = env.world("cal-0703-sibling").project_id
    failed = owner_fails(env, insert, **{**row, "project_id": sibling})
    check(
        f"owner: the guard refuses a row naming another project of the same organization ({failed})",
        failed is not None
        and "a calibration names an experiment of its project at its config hash" in failed,
    )

    def sibling_insert(session: Session) -> None:
        session.execute(text(insert), {**row, "project_id": sibling})

    _, error = fx.run(sibling_insert)
    check(
        f"sovra_app: the guard refuses a row naming another project of the same organization ({error})",
        error is not None
        and "a calibration names an experiment of its project at its config hash" in str(error),
    )
    _, error = fx.run(
        lambda s: store.record_preflight_calibration(
            s,
            fx.ctx,
            project_id=sibling,
            experiment_id=row["experiment_id"],
            measured=state["measured"],
            worker_id="w",
            actor=ACTOR,
        )
    )
    check(
        f"the store: the experiment under another project of the same organization is not_found ({error})",
        isinstance(error, store.PreflightCalibrationError) and error.code == "not_found",
    )
    for sql in (f"UPDATE {TABLE} SET tokens_per_second = 1", f"DELETE FROM {TABLE}"):
        _, error = fx.run(lambda s, sql=sql: s.execute(text(sql)))
        check(f"sovra_app: {sql} refused ({type(error).__name__})", error is not None)
        failed = owner_fails(env, sql)
        check(
            f"owner: {sql} refused by the immutability trigger",
            failed is not None and "training_preflight_calibration_immutable" in failed,
        )

    def count(session: Session) -> int:
        return int(session.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar() or 0)

    seen, error = foreign.run(count)
    check(f"organization 2 reads no row ({seen} {error})", error is None and seen == 0)

    def forge(session: Session) -> None:
        session.execute(text(insert), {**row, "id": uuid.uuid4()})

    _, error = foreign.run(forge)
    check(
        f"organization 2 cannot insert a row for organization 1: the guard cannot even see the experiment, RLS behind it ({error})",
        error is not None
        and (
            "row-level security" in str(error)
            or "a calibration names an experiment of its project at its config hash" in str(error)
        ),
    )
    measured = pc.MeasuredCalibration(
        config_sha256=row["config_sha256"],
        device_uuid=row["device_uuid"],
        device_name=row["device_name"],
        driver_version=row["driver_version"],
        cuda_version=row["cuda_version"],
        torch_version=row["torch_version"],
        tokens_per_second=row["tokens_per_second"],
        tokens_per_step=row["tokens_per_step"],
        measured_steps=row["measured_steps"],
        elapsed_ns=row["elapsed_ns"],
        peak_memory_bytes=row["peak_memory_bytes"],
        probe_sha256=row["probe_sha256"],
        report_sha256=row["report_sha256"],
        measured_at=datetime.now(UTC),
    )
    _, error = foreign.run(
        lambda s: store.record_preflight_calibration(
            s,
            foreign.ctx,
            project_id=fx.project_id,
            experiment_id=row["experiment_id"],
            measured=measured,
            worker_id="w",
            actor=ACTOR,
        )
    )
    check(
        f"organization 2 recording for organization 1's experiment: not_found ({error})",
        isinstance(error, store.PreflightCalibrationError) and error.code == "not_found",
    )
    facts, error = foreign.run(
        lambda s: store.current_calibrations(
            s, foreign.ctx, experiment_id=row["experiment_id"], config_sha256=row["config_sha256"]
        )
    )
    check(
        "organization 2 sees none of organization 1's calibrations", error is None and facts == []
    )


def main() -> None:
    global _GUARD
    _GUARD = collectors_guard.start(__file__)
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    owner = create_engine(migration_url)
    for args in (
        ["upgrade", "head"],
        ["downgrade", "0052_compute_reconciliations"],
        ["upgrade", "head"],
    ):
        result = split_proof._alembic(args, migration_url)
        check(f"alembic {' '.join(args)}\n{result.stdout}\n{result.stderr}", result.returncode == 0)
        if result.returncode != 0:
            _finish()
        with owner.connect() as conn:
            present = conn.execute(
                text("SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename=:t"),
                {"t": TABLE},
            ).scalar()
        check(
            f"after alembic {' '.join(args)}: the 0053 table {'absent' if args[0] == 'downgrade' else 'present'}",
            present == (0 if args[0] == "downgrade" else 1),
        )
    owner.dispose()
    heads = split_proof._alembic(["heads"], migration_url).stdout
    history = split_proof._alembic(["history"], migration_url).stdout
    check(
        f"exactly one Alembic head, with 0053 on its chain ({heads!r})",
        heads.count("(head)") == 1 and "-> 0053_preflight_calibrations" in history,
    )

    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    section_catalog(env)
    fx = autoproof.AutoFixture(env, "cal-0703")
    fx.budget()
    foreign = autoproof.AutoFixture(env, "cal-0703-foreign", org=2)
    foreign.budget()
    art = autoproof.Artifact(fx, "cal-base", unit.llama_files())
    with routes_proof.serve_real_app(app_url) as host:
        client = routes_proof.Client(host)
        with Session(env.owner) as session:
            for label, org in (("org1", env.org1), ("org2", env.org2)):
                subject = client.login(label, Role.ML_ENGINEER)
                routes_proof.membership_store.grant_membership(
                    session,
                    organization_id=org,
                    issuer=routes_proof.ISSUER,
                    subject=subject,
                    role=Role.ML_ENGINEER.value,
                )
            session.commit()
        state = section_live(env, client, fx, art, app_url)
    section_tamper(env, fx, foreign, state)
    _finish()


if __name__ == "__main__":
    main()
