#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0711-P1 -- a training run's numeric metrics on the real stores: PostgreSQL 16 as the
restricted `sovra_app` role (migration 0065 `training_run_metrics`, its guard and CHECKs), the
dataset bytes in the live SeaweedFS bucket (`--object-store seaweedfs`, CI job
`training-prepare-integration`), and the real pinned Axolotl on CPU, started through the worker's
own entry point (`workers.training.__main__.main`) with tests/integration/
test_ftf_r003_p5b_prepare_run.py's world, leases and commands (its `Live`), on an experiment that
checkpoints every 4 steps.

  - L1 prepare then run: COMPLETED; the command prints `metrics` RECORDED for generation 1; the
    stored rows are exactly the published final checkpoint's own log_history (every step 1..N:
    epoch, loss, learning rate, gradient norm; every evaluation's validation loss), rising
    supervised-token counts, and one CPU peak-memory row (device -1); every row bound to the
    run's lease, holder, fencing epoch, project and job.
  - L2 row-level security as `sovra_app`: this organization reads the series through
    `metrics_for`; another organization reads none; the application role can neither UPDATE nor
    DELETE a row.
  - L3 the database refuses, as `sovra_app`, each typed: another fencing epoch or holder
    (`stale_epoch`), a released lease (`lease_not_active`), an unknown lease (`lease_not_found`),
    a lease bound to another job (`not_this_job`), the same point again (`duplicate_point`); and,
    as the migration owner with the guard off, a NaN loss, an infinite loss, a step of another
    kind's shape and a text value (CHECK and type errors). Nothing is stored by any of them.
  - L4 a refused write never changes the run: a job whose metrics already hold a later generation
    runs to COMPLETED, its receipt is whole, and `metrics` is REFUSED `metrics_stale_generation`
    with no row written.
  - L5 a resume after a kill right after checkpoint 4 writes generation 2 (its own steps) and
    leaves every generation-1 row exactly as it was; a generation-1 write after that is
    `stale_generation`.
  - L6 only the job's current worker generation reports: the replaced worker's lease, still
    active and beating, is `stale_epoch` for a later and for the current generation; the current
    lease with an expired heartbeat, and claimed for reaping, is `lease_not_active`. Nothing is
    stored by any of them.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0711_p1_metrics.py --object-store seaweedfs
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
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "workers.training.__main__",
    "workers.training.training_job",
    "workers.training.heartbeat_binding",
    "apps.api.app.training.run_metrics_store",
    "apps.api.alembic.versions.0065_training_run_metrics",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p5b = _load("ftf_r003_p5b_live", "tests/integration/test_ftf_r003_p5b_prepare_run.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402

from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.training import run_metrics_store as rm  # noqa: E402

CID = "FTF-0711-P1"
FAILURES: list[str] = []
CHECKS = [0]
RESUME_STEP = 4
INTERVAL = 4
TABLE = "training_run_metrics"
ACTOR = DeviceLeaseActor(
    actor_type="worker", actor_id="training-worker", request_id="req-0711-live"
)


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    FAILURES.extend(p5b.FAILURES)
    FAILURES.extend(p5b.p5a.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} numeric metric reporting on the real stores: all {CHECKS[0]} checks passed")
    sys.exit(0)


# ---- reading ---------------------------------------------------------------------------------
def stored(live: Any, job_id: str) -> list[dict[str, Any]]:
    """Every row of the job, as the migration owner sees them (no row-level security)."""
    return [
        dict(r._mapping)
        for r in live.env.rows(
            f"SELECT * FROM {TABLE} WHERE job_id = CAST(:j AS uuid) "
            "ORDER BY publication_generation, kind, step, device_index",
            j=job_id,
        )
    ]


def total(live: Any) -> int:
    return int(live.env.scalar(f"SELECT count(*) FROM {TABLE}") or 0)


def checkpoint_steps(output: Path) -> list[int]:
    return sorted(
        int(p.name.removeprefix("checkpoint-"))
        for p in output.iterdir()
        if p.is_dir() and p.name.startswith("checkpoint-")
    )


def logged(output: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The published final checkpoint's own log_history, read independently of the command."""
    last = max(checkpoint_steps(output))
    history = json.loads((output / f"checkpoint-{last}" / "trainer_state.json").read_text())[
        "log_history"
    ]
    return [h for h in history if "loss" in h], [h for h in history if "eval_loss" in h]


_POINT = rm.TrainMetric(
    step=1, epoch=0.1, loss=1.0, learning_rate=0.001, grad_norm=1.0, trainable_tokens=10
)


def write(live: Any, ctx: TenantContext, **over: Any) -> tuple[Any, BaseException | None]:
    """One `record_run_metrics` as `sovra_app` in `ctx`'s tenant session."""
    kwargs: dict[str, Any] = {
        "train": [
            rm.TrainMetric(
                step=1, epoch=0.1, loss=1.0, learning_rate=0.001, grad_norm=1.0, trainable_tokens=10
            )
        ],
        "evals": [],
        "memory": [],
        "actor": ACTOR,
        # FTF-0711-P2: every write belongs to one attempt; a fresh one unless the case names it
        "attempt_id": uuid.uuid4(),
    }
    kwargs.update(over)
    return live.env.run(ctx, lambda s: rm.record_run_metrics(s, ctx, **kwargs))


def code_of(error: BaseException | None) -> str | None:
    return (
        error.code
        if isinstance(error, rm.RunMetricsError)
        else (type(error).__name__ if error else None)
    )


# ---- the job ---------------------------------------------------------------------------------
class Job:
    def __init__(self, live: Any) -> None:
        self.live = live
        self.id = str(uuid.uuid4())
        self.lease, self.holder = live.lease()
        code, prepared = live.prepare(self.lease, self.holder, self.id)
        check(
            f"prepare on the real stores: PREPARED ({code} {prepared})",
            code == cli.EXIT_SUPPORTED and prepared.get("status") == "PREPARED",
        )
        self.directory = Path(prepared["job_directory"])
        self.digest = prepared["inputs_sha256"]

    def run(self, lease: Any = None, holder: str | None = None) -> tuple[int, dict[str, Any]]:
        code: int
        result: dict[str, Any]
        code, result = self.live.run(
            lease or self.lease, holder or self.holder, self.id, str(self.directory), self.digest
        )
        return code, result

    def common(self, lease: Any = None, holder: str | None = None, **over: Any) -> dict[str, Any]:
        lease = lease or self.lease
        return {
            "project_id": self.live.project,
            "job_id": uuid.UUID(self.id),
            "lease_id": uuid.UUID(lease.lease_id),
            "holder_ref": holder or self.holder,
            "fencing_epoch": lease.fencing_epoch,
            "publication_generation": 1,
            **over,
        }


# ---- sections --------------------------------------------------------------------------------
def section_run(job: Job) -> None:
    live = job.live
    code, result = job.run()
    receipt = result.get("receipt", {})
    steps = receipt.get("global_step")
    check(
        f"L1 run: COMPLETED on cpu by the real pinned Axolotl ({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and isinstance(steps, int)
        and steps > INTERVAL,
    )
    train_log, eval_log = logged(job.directory / "output")
    rows = stored(live, job.id)
    train = [r for r in rows if r["kind"] == rm.KIND_TRAIN]
    evals = [r for r in rows if r["kind"] == rm.KIND_EVAL]
    memory = [r for r in rows if r["kind"] == rm.KIND_PREFLIGHT_MEMORY]
    check(
        f"L1 the command printed metrics RECORDED for generation 1, {len(rows)} points ({result.get('metrics')})",
        result.get("metrics")
        == {
            "status": "RECORDED",
            "points": len(rows),
            "publication_generation": 1,
            "attempt_id": str(rows[0]["attempt_id"]) if rows else None,
        },
    )
    check(
        f"L1 one train row per step 1..{steps}, equal to the checkpoint's own log_history",
        [r["step"] for r in train] == list(range(1, (steps or 0) + 1))
        and [(r["step"], r["epoch"], r["loss"], r["learning_rate"], r["grad_norm"]) for r in train]
        == [
            (h["step"], h["epoch"], h["loss"], h["learning_rate"], h["grad_norm"])
            for h in train_log
        ],
    )
    tokens = [r["trainable_tokens"] for r in train]
    check(
        f"L1 the supervised-token counts rise on every step ({tokens[:3]}...)",
        bool(tokens)
        and all(b > a for a, b in zip(tokens, tokens[1:], strict=False))
        and tokens[0] > 0,
    )
    check(
        f"L1 one eval row per logged evaluation ({len(evals)} vs {len(eval_log)})",
        [(r["step"], r["eval_loss"]) for r in evals]
        == [(h["step"], h["eval_loss"]) for h in eval_log],
    )
    check(
        f"L1 one preflight-memory row for the CPU child, device -1, a positive peak ({[(r['device_index'], r['peak_memory_bytes']) for r in memory]})",
        len(memory) == 1
        and memory[0]["device_index"] == -1
        and memory[0]["step"] == 0
        and memory[0]["peak_memory_bytes"] > 0,
    )
    check(
        "L1 every row is bound to the run's lease, holder, fencing epoch, project, job and generation 1, stamped by the database",
        rows
        and all(
            (
                str(r["organization_id"]),
                str(r["project_id"]),
                str(r["lease_id"]),
                r["holder_ref"],
                r["fencing_epoch"],
                r["publication_generation"],
            )
            == (
                str(live.org),
                str(live.project),
                job.lease.lease_id,
                job.holder,
                job.lease.fencing_epoch,
                1,
            )
            and r["recorded_at"] is not None
            for r in rows
        ),
    )
    check(
        f"L1 receipt and metrics agree on the generation ({receipt.get('publication_generation')})",
        receipt.get("publication_generation") == 1,
    )


def section_isolation(job: Job) -> None:
    live, env = job.live, job.live.env
    own, error = env.run(live.w.ctx, lambda s: rm.metrics_for(s, live.w.ctx, uuid.UUID(job.id)))
    count = len(stored(live, job.id))
    check(
        f"L2 as sovra_app this organization reads the job's {count} points ({None if own is None else len(own)}, {error})",
        error is None and own is not None and len(own) == count,
    )
    other, error = env.run(env.ctx2, lambda s: rm.metrics_for(s, env.ctx2, uuid.UUID(job.id)))
    check(f"L2 another organization reads none ({other}, {error})", error is None and other == [])
    seen, error = env.run(
        env.ctx2, lambda s: s.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
    )
    check(
        f"L2 another organization's session sees no row of the table at all ({seen})",
        error is None and seen == 0,
    )
    for verb in ("UPDATE training_run_metrics SET loss = 0", "DELETE FROM training_run_metrics"):
        _r, error = env.run(live.w.ctx, lambda s, v=verb: s.execute(text(v)))
        check(
            f"L2 the application role cannot `{verb.split()[0]}` ({type(error).__name__ if error else None})",
            error is not None and "permission denied" in str(error).lower(),
        )
    check("L2 ...and the rows are unchanged", len(stored(live, job.id)) == count)


def section_refusals(job: Job) -> None:
    live = job.live
    ctx = live.w.ctx
    before = total(live)
    cases = [
        (
            "another fencing epoch",
            "stale_epoch",
            job.common(fencing_epoch=job.lease.fencing_epoch + 1, publication_generation=9),
        ),
        (
            "another holder",
            "stale_epoch",
            job.common(holder="holder-someone-else", publication_generation=9),
        ),
        (
            "an unknown lease",
            "lease_not_found",
            {**job.common(publication_generation=9), "lease_id": uuid.uuid4()},
        ),
        ("another job on this lease", "not_this_job", job.common(job_id=uuid.uuid4())),
        (
            "the same point twice in one attempt's write",
            "duplicate_point",
            job.common(train=[_POINT, _POINT]),
        ),
    ]
    for label, code, kwargs in cases:
        _r, error = write(live, ctx, **kwargs)
        check(f"L3 as sovra_app, {label}: {code} ({code_of(error)})", code_of(error) == code)
    released, released_holder = live.lease()
    live.leases.release(
        uuid.UUID(released.lease_id),
        holder_ref=released_holder,
        fencing_epoch=released.fencing_epoch,
    )
    _r, error = write(
        live, ctx, **job.common(lease=released, holder=released_holder, job_id=uuid.uuid4())
    )
    check(
        f"L3 as sovra_app, a released lease: lease_not_active ({code_of(error)})",
        code_of(error) == "lease_not_active",
    )
    other_ctx = live.env.ctx2
    _r, error = write(live, other_ctx, **job.common(publication_generation=9))
    check(
        f"L3 another organization's session, this organization's lease: lease_not_found ({code_of(error)})",
        code_of(error) == "lease_not_found",
    )
    check(
        f"L3 nothing was stored by any refusal ({total(live)} vs {before})", total(live) == before
    )

    columns = (
        "organization_id, project_id, job_id, publication_generation, kind, step, device_index, "
        "lease_id, holder_ref, fencing_epoch, epoch, loss, learning_rate, grad_norm, trainable_tokens, "
        "attempt_id"
    )
    params = {
        "o": live.org, "p": live.project, "j": job.id, "l": job.lease.lease_id,
        "h": job.holder, "e": job.lease.fencing_epoch,
    }  # fmt: skip
    for label, values in (
        ("a NaN loss", "0.1, 'NaN'::float8, 0.001, 1.0, 10"),
        ("an infinite loss", "0.1, 'Infinity'::float8, 0.001, 1.0, 10"),
        ("a learning rate above 1", "0.1, 1.0, 1.5, 1.0, 10"),
        ("a train row without its gradient norm", "0.1, 1.0, 0.001, NULL, 10"),
        ("a train row without its loss", "0.1, NULL, 0.001, 1.0, 10"),
        ("a train row without its token count", "0.1, 1.0, 0.001, 1.0, NULL"),
        ("a text value in the loss column", "0.1, 'the secret prompt', 0.001, 1.0, 10"),
    ):
        sql = (
            f"INSERT INTO {TABLE} ({columns}) VALUES (CAST(:o AS uuid), CAST(:p AS uuid), "
            f"CAST(:j AS uuid), 7, 1, 1, 0, CAST(:l AS uuid), :h, :e, {values}, gen_random_uuid())"
        )
        try:
            live.owner_forced(sql, **params)
        except Exception as refused:  # noqa: BLE001 -- the database's own CHECK or type error
            check(
                f"L3 as the owner with the guard off, {label}: refused by the table ({type(refused).__name__})",
                "check" in str(refused).lower() or "invalid input syntax" in str(refused).lower(),
            )
        else:
            check(
                f"L3 as the owner with the guard off, {label}: refused by the table (stored)", False
            )
    check(f"L3 ...nothing stored ({total(live)} vs {before})", total(live) == before)


def section_status_unchanged(live: Any) -> None:
    # Its own experiment: a job directory is keyed by what is compiled, so a second job of the
    # same experiment would answer ALREADY_PREPARED.
    first = live.experiment
    live.experiment = live.create_experiment(
        "p1-metrics-refused",
        hyperparameters__checkpoint_interval_steps=INTERVAL,
        hyperparameters__max_checkpoints=49,
    )
    try:
        job = Job(live)
    finally:
        live.experiment = first
    # A later generation of this job is already recorded (forced as the owner, guard off): the
    # run's own generation-1 report is an older generation's.
    live.owner_forced(
        f"INSERT INTO {TABLE} (organization_id, project_id, job_id, publication_generation, kind, "
        "step, device_index, lease_id, holder_ref, fencing_epoch, eval_loss, attempt_id) VALUES ("
        "CAST(:o AS uuid), CAST(:p AS uuid), CAST(:j AS uuid), 5, 2, 1, 0, CAST(:l AS uuid), :h, :e, 1.0, "
        "gen_random_uuid())",
        o=live.org, p=live.project, j=job.id, l=job.lease.lease_id, h=job.holder, e=job.lease.fencing_epoch,
    )  # fmt: skip
    code, result = job.run()
    receipt = result.get("receipt", {})
    check(
        f"L4 a run whose metrics are refused: COMPLETED, exit 0, metrics REFUSED metrics_stale_generation ({code} {result.get('status')} {result.get('metrics')})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and result.get("metrics", {}).get("status") == "REFUSED"
        and result.get("metrics", {}).get("code") == "metrics_stale_generation",
    )
    check(
        "L4 ...its receipt is whole: steps, publication, both manifest hashes",
        receipt.get("global_step", 0) > 0
        and receipt.get("publication_generation") == 1
        and receipt.get("manifest_sha256")
        and receipt.get("base_manifest_sha256")
        and (job.directory / "publication.json").is_file(),
    )
    rows = stored(live, job.id)
    check(
        f"L4 ...and no generation-1 row was written ({[(r['publication_generation'], r['kind']) for r in rows]})",
        [r["publication_generation"] for r in rows] == [5],
    )


def section_replaced(job: Job, current: tuple[Any, str]) -> None:
    """L6: the worker generation is the job's newest lease, beating and not reaped. Each state is
    set on the real heartbeat rows as the migration owner (guards off), then written as
    `sovra_app` through the store; nothing is stored by any of them."""
    live = job.live
    lease, holder = current
    hb = "compute_lease_heartbeats"
    before = total(live)
    point = [
        rm.TrainMetric(
            step=777, epoch=1.0, loss=1.0, learning_rate=0.0, grad_norm=0.0, trainable_tokens=1
        )
    ]
    # The replaced worker's lease still beats (its heartbeat is pushed into the future), is not
    # reaped and is held at its own holder and epoch: a newer lease is bound to the same job.
    live.owner_forced(
        f"UPDATE {hb} SET expires_at = now() + interval '10 minutes' WHERE lease_id = CAST(:l AS uuid)",
        l=job.lease.lease_id,
    )
    _r, error = write(live, live.w.ctx, **job.common(publication_generation=3, train=point))
    check(
        f"L6 a replaced worker (its lease active and beating, a newer lease bound to the job): stale_epoch ({code_of(error)})",
        code_of(error) == "stale_epoch",
    )
    _r, error = write(live, live.w.ctx, **job.common(publication_generation=2, train=point))
    check(
        f"L6 ...nor into the current generation the newer lease wrote ({code_of(error)})",
        code_of(error) == "stale_epoch",
    )
    # The current lease's heartbeat expired (not yet reaped): a worker that stopped beating.
    live.owner_forced(
        f"UPDATE {hb} SET expires_at = now() - interval '1 second' WHERE lease_id = CAST(:l AS uuid)",
        l=lease.lease_id,
    )
    _r, error = write(
        live,
        live.w.ctx,
        **job.common(lease=lease, holder=holder, publication_generation=3, train=point),
    )
    check(
        f"L6 the current lease with an expired heartbeat: lease_not_active ({code_of(error)})",
        code_of(error) == "lease_not_active",
    )
    # The current lease claimed for reaping (its heartbeat otherwise live).
    live.owner_forced(
        f"UPDATE {hb} SET expires_at = now() + interval '10 minutes', reaped_at = now(), "
        "reap_request_id = 'req-reap-0711' WHERE lease_id = CAST(:l AS uuid)",
        l=lease.lease_id,
    )
    _r, error = write(
        live,
        live.w.ctx,
        **job.common(lease=lease, holder=holder, publication_generation=3, train=point),
    )
    check(
        f"L6 the current lease claimed for reaping: lease_not_active ({code_of(error)})",
        code_of(error) == "lease_not_active",
    )
    check(
        f"L6 nothing was stored by any of them ({total(live)} vs {before})", total(live) == before
    )


def section_resume(job: Job) -> tuple[Any, str]:
    live = job.live
    before = stored(live, job.id)
    output = job.directory / "output"
    for step in checkpoint_steps(output):
        if step > RESUME_STEP:
            shutil.rmtree(output / f"checkpoint-{step}")
    for path in output.iterdir():
        if path.is_file():
            path.unlink()
    lease, holder = live.lease()
    code, result = job.run(lease, holder)
    receipt = result.get("receipt", {})
    check(
        f"L5 after a kill right after checkpoint 4: resumed, generation 2, metrics RECORDED for generation 2 ({code} {result.get('metrics')})",
        code == cli.EXIT_SUPPORTED
        and receipt.get("resumed_from_step") == RESUME_STEP
        and receipt.get("publication_generation") == 2
        and result.get("metrics", {}).get("status") == "RECORDED"
        and result.get("metrics", {}).get("publication_generation") == 2,
    )
    after = stored(live, job.id)
    first = [r for r in after if r["publication_generation"] == 1]
    second = [r for r in after if r["publication_generation"] == 2]
    check(f"L5 every generation-1 row is exactly as it was ({len(first)} rows)", first == before)
    train_log, _evals = logged(output)
    train2 = [r for r in second if r["kind"] == rm.KIND_TRAIN]
    check(
        f"L5 generation 2 holds the resumed run's own series, bound to its own lease ({len(train2)} steps)",
        train2
        and [(r["step"], r["loss"]) for r in train2] == [(h["step"], h["loss"]) for h in train_log]
        and all(
            str(r["lease_id"]) == lease.lease_id and r["fencing_epoch"] == lease.fencing_epoch
            for r in second
        ),
    )
    _r, error = write(
        live,
        live.w.ctx,
        **job.common(
            lease=lease,
            holder=holder,
            publication_generation=1,
            train=[
                rm.TrainMetric(
                    step=999,
                    epoch=1.0,
                    loss=1.0,
                    learning_rate=0.0,
                    grad_norm=0.0,
                    trainable_tokens=1,
                )
            ],
        ),
    )
    check(
        f"L5 a generation-1 write after generation 2 exists: stale_generation ({code_of(error)})",
        code_of(error) == "stale_generation",
    )
    check("L5 ...nothing stored", stored(live, job.id) == after)
    return lease, holder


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
        "p1-metrics-experiment", hyperparameters__checkpoint_interval_steps=INTERVAL
    )
    try:
        job = Job(live)
        section_run(job)
        if not FAILURES:
            section_isolation(job)
            section_refusals(job)
            section_status_unchanged(live)
            current = section_resume(job)
            section_replaced(job, current)
    finally:
        shutil.rmtree(live.work, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
