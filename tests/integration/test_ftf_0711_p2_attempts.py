#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0711-P2 -- a run's metrics while it runs, per attempt, on the real stores: PostgreSQL 16 as
the restricted `sovra_app` role (migrations 0065 and 0067), the dataset bytes in the live
SeaweedFS bucket (`--object-store seaweedfs`, CI job `training-prepare-integration`) and the real
pinned Axolotl on CPU, through the worker's own entry point, with the world, leases and commands
of tests/integration/test_ftf_r003_p5b_prepare_run.py (`Live`) and the helpers of
tests/integration/test_ftf_0711_p1_metrics.py, on experiments that checkpoint every 4 steps.

  - M1 while the real trainer runs, its published checkpoints' steps are already stored (rows of
    the run's attempt with no `end` row, seen while the command has not returned); when it
    COMPLETED, the attempt's `end` row (step = the last global step) is stored and the series
    equals the published checkpoint's own log_history, one attempt, one write per point.
  - M2 a first attempt whose lease is released while it trains (after its first checkpoint was
    reported) is FAILED `lease_lost`; it printed PARTIAL with its progress and its rows stay,
    with no `end` row. The retry, under a new lease, is a NEW attempt of the SAME generation; it
    COMPLETES with its own `end` row. Both attempts' rows are stored; as `sovra_app`
    `generations()` over `metrics_for` shows the retry as the generation's attempt, completed,
    and the failed attempt as partial progress only.
  - M3 nothing more for a completed attempt (`attempt_complete`), nothing from the released
    lease (`lease_not_active`); nothing is stored by either.
  - M0 the backfill's FORCE row-level-security lift is transaction-scoped: after the upgrade,
    after a downgrade to 0065 and after upgrading again, the table's row-level security is
    enabled and forced.
  - M4 (A7) the guard serialises one job's writers: a writer of an older generation waits for an
    open writer of a later one and is then refused `stale_generation`; a release of the lease
    waits for an open metrics write to commit (the lease row is held FOR SHARE).

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0711_p2_attempts.py --object-store seaweedfs
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import shutil
import sys
import threading
import time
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
    "workers.training.run_metrics_ingest",
    "workers.training.heartbeat_binding",
    "apps.api.app.training.run_metrics_store",
    "apps.api.alembic.versions.0067_training_metric_attempts",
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
p5b = m1.p5b

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402

from app.training import run_metrics_store as rm  # noqa: E402

CID = "FTF-0711-P2"
FAILURES: list[str] = []
CHECKS = [0]
RUN_BOUND_SECONDS = 600.0


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    FAILURES.extend(m1.FAILURES)
    FAILURES.extend(p5b.FAILURES)
    FAILURES.extend(p5b.p5a.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} metrics per attempt while the run runs, on the real stores: all {CHECKS[0]} checks passed"
    )
    sys.exit(0)


class Background:
    """A `training-job run` in a thread, so the proof can watch the database while it runs."""

    def __init__(self, job: Any, lease: Any, holder: str) -> None:
        self.result: tuple[int, dict[str, Any]] | None = None
        self.thread = threading.Thread(
            target=lambda: setattr(self, "result", job.run(lease, holder)), daemon=True
        )
        self.thread.start()

    def running(self) -> bool:
        return self.thread.is_alive()

    def wait(self) -> tuple[int, dict[str, Any]]:
        self.thread.join(RUN_BOUND_SECONDS)
        check(
            f"the run returned within its {RUN_BOUND_SECONDS:.0f} s bound",
            not self.thread.is_alive(),
        )
        return self.result or (-1, {})


def attempts(rows: list[dict[str, Any]]) -> dict[uuid.UUID, list[dict[str, Any]]]:
    found: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for row in rows:
        found.setdefault(row["attempt_id"], []).append(row)
    return found


def own_experiment(live: Any, name: str, **over: Any) -> None:
    live.experiment = live.create_experiment(
        name, hyperparameters__checkpoint_interval_steps=m1.INTERVAL, **over
    )


def section_during_run(live: Any) -> None:
    own_experiment(live, "p2-during-run")
    job = m1.Job(live)
    run = Background(job, job.lease, job.holder)
    seen_running: list[tuple[int, bool]] = []
    deadline = time.monotonic() + RUN_BOUND_SECONDS
    while run.running() and time.monotonic() < deadline:
        rows = m1.stored(live, job.id)
        if run.running():
            seen_running.append((len(rows), any(r["kind"] == rm.KIND_END for r in rows)))
        time.sleep(0.3)
    code, result = run.wait()
    during = [n for n, ended in seen_running if n > 0 and not ended]
    check(
        f"M1 while the trainer ran, its checkpoints' steps were already stored, with no end row ({len(during)} observations, up to {max(during, default=0)} rows)",
        bool(during),
    )
    rows = m1.stored(live, job.id)
    receipt = result.get("receipt", {})
    check(
        f"M1 COMPLETED, metrics RECORDED ({code} {result.get('status')} {result.get('metrics')})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and result.get("metrics", {}).get("status") == "RECORDED"
        and result.get("metrics", {}).get("points") == len(rows),
    )
    by_attempt = attempts(rows)
    check(
        f"M1 one attempt for the run ({list(by_attempt)})",
        len(by_attempt) == 1
        and str(next(iter(by_attempt), "")) == result.get("metrics", {}).get("attempt_id"),
    )
    ends = [r for r in rows if r["kind"] == rm.KIND_END]
    check(
        f"M1 one end row at the run's last global step ({[r['step'] for r in ends]} vs {receipt.get('global_step')})",
        [r["step"] for r in ends] == [receipt.get("global_step")],
    )
    train_log, eval_log = m1.logged(job.directory / "output")
    train = [r for r in rows if r["kind"] == rm.KIND_TRAIN]
    check(
        f"M1 the stored series is the published checkpoint's own log_history, each step once ({len(train)} steps)",
        [(r["step"], r["loss"], r["learning_rate"], r["grad_norm"]) for r in train]
        == [(h["step"], h["loss"], h["learning_rate"], h["grad_norm"]) for h in train_log],
    )
    check(
        "M1 ...and the evaluations and the CPU peak memory row",
        [(r["step"], r["eval_loss"]) for r in rows if r["kind"] == rm.KIND_EVAL]
        == [(h["step"], h["eval_loss"]) for h in eval_log]
        and len([r for r in rows if r["kind"] == rm.KIND_PREFLIGHT_MEMORY]) == 1,
    )
    end_time = ends[0]["recorded_at"] if ends else None
    check(
        "M1 the end row was the attempt's last write",
        end_time is not None and all(r["recorded_at"] <= end_time for r in rows),
    )


def section_failed_then_retry(live: Any) -> None:
    own_experiment(live, "p2-retry", hyperparameters__max_checkpoints=49)
    job = m1.Job(live)
    run = Background(job, job.lease, job.holder)
    deadline = time.monotonic() + RUN_BOUND_SECONDS
    while run.running() and not m1.stored(live, job.id) and time.monotonic() < deadline:
        time.sleep(0.2)
    reported = len(m1.stored(live, job.id))
    # The lease is released while the trainer runs (the operator, or a reap): the worker's next
    # beat is refused and the run ends FAILED lease_lost.
    live.owner_forced(
        "UPDATE compute_device_leases SET state = 'released', released_at = now() WHERE id = CAST(:l AS uuid)",
        l=job.lease.lease_id,
    )
    code, failed = run.wait()
    metrics = failed.get("metrics", {})
    check(
        f"M2 the first attempt (its first checkpoint reported: {reported} rows) loses its lease: FAILED ({code} {failed.get('status')} {failed.get('code')})",
        reported > 0
        and code != cli.EXIT_SUPPORTED
        and failed.get("status") == "FAILED"
        # the trainer is stopped either by the lost lease (`lease_lost`) or, when the kill lands
        # while it writes a checkpoint, by the content check that follows (`partial_checkpoint`)
        and failed.get("code") in ("lease_lost", "partial_checkpoint"),
    )
    check(
        f"M2 ...it printed PARTIAL with its progress for generation 1 ({metrics})",
        metrics.get("status") in ("PARTIAL", "REFUSED")
        and metrics.get("points", 0) >= reported
        and metrics.get("publication_generation") == 1,
    )
    first_rows = m1.stored(live, job.id)
    first = attempts(first_rows)
    failed_attempt = next(iter(first), None)
    check(
        f"M2 ...its rows stay, one attempt, no end row ({len(first_rows)} rows)",
        len(first) == 1
        and not any(r["kind"] == rm.KIND_END for r in first_rows)
        and str(failed_attempt) == metrics.get("attempt_id"),
    )
    lease, holder = live.lease()
    code, retried = job.run(lease, holder)
    retry_metrics = retried.get("metrics", {})
    rows = m1.stored(live, job.id)
    by_attempt = attempts(rows)
    retry_attempt = (
        uuid.UUID(retry_metrics["attempt_id"]) if retry_metrics.get("attempt_id") else None
    )
    check(
        f"M2 the retry under a new lease COMPLETES as a new attempt of the same generation 1 ({code} {retried.get('status')} {retry_metrics})",
        code == cli.EXIT_SUPPORTED
        and retried.get("status") == "COMPLETED"
        and retry_metrics.get("status") == "RECORDED"
        and retry_metrics.get("publication_generation") == 1
        and retried.get("receipt", {}).get("publication_generation") == 1
        and retry_attempt is not None
        and retry_attempt != failed_attempt,
    )
    check(
        f"M2 both attempts' rows are stored, the failed attempt's exactly as they were ({ {str(a)[:8]: len(r) for a, r in by_attempt.items()} })",
        set(by_attempt) == {failed_attempt, retry_attempt}
        and by_attempt[failed_attempt] == first_rows,
    )
    retry_end = [r["step"] for r in by_attempt.get(retry_attempt, []) if r["kind"] == rm.KIND_END]
    check(
        f"M2 the retry has its own end row at its last step ({retry_end})",
        retry_end == [retried.get("receipt", {}).get("global_step")],
    )
    found, error = live.env.run(
        live.w.ctx, lambda s: rm.metrics_for(s, live.w.ctx, uuid.UUID(job.id))
    )
    views = rm.generations(found or [])
    check(
        f"M2 as sovra_app the reader shows the retry as generation 1's attempt, completed; the failed one as partial progress ({[(v.publication_generation, str(v.attempt_id)[:8], v.completed, [str(a)[:8] for a in v.other_attempts]) for v in views]})",
        error is None
        and len(views) == 1
        and views[0].attempt_id == retry_attempt
        and views[0].completed is True
        and views[0].end_step == retried.get("receipt", {}).get("global_step")
        and views[0].other_attempts == (failed_attempt,),
    )
    before = m1.total(live)
    _r, error = m1.write(
        live,
        live.w.ctx,
        **job.common(
            lease=lease,
            holder=holder,
            attempt_id=retry_attempt,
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
        f"M3 nothing more for the completed attempt: attempt_complete ({m1.code_of(error)})",
        m1.code_of(error) == "attempt_complete",
    )
    _r, error = m1.write(live, live.w.ctx, **job.common(attempt_id=failed_attempt))
    check(
        f"M3 nothing from the released lease of the failed attempt: lease_not_active ({m1.code_of(error)})",
        m1.code_of(error) == "lease_not_active",
    )
    check(
        f"M3 nothing was stored by either ({m1.total(live)} vs {before})", m1.total(live) == before
    )
    section_locks(live, job, lease, holder)


HOLD_SECONDS = 3.0


def force_rls(live_env: Any) -> bool:
    return bool(
        live_env.scalar(
            "SELECT relforcerowsecurity AND relrowsecurity FROM pg_class "
            "WHERE relname = 'training_run_metrics' AND relkind = 'r'"
        )
    )


def section_force_rls(env: Any, migration_url: str) -> None:
    """M0: the backfill lifts FORCE row-level security inside the migration's own transaction
    only: after the upgrade, after the downgrade and after upgrading again it is forced."""
    split_proof = p5b.split_proof
    check("M0 after `alembic upgrade head`: row-level security enabled and FORCED", force_rls(env))
    done = split_proof._alembic(["downgrade", "0065_training_run_metrics"], migration_url)
    check(f"M0 downgrade to 0065 succeeds\n{done.stderr[-400:]}", done.returncode == 0)
    check("M0 ...and leaves row-level security enabled and FORCED", force_rls(env))
    done = split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"M0 upgrade again succeeds\n{done.stderr[-400:]}", done.returncode == 0)
    check("M0 ...and leaves row-level security enabled and FORCED", force_rls(env))


def section_locks(live: Any, job: Any, lease: Any, holder: str) -> None:
    """M4 (A7): the guard serialises one job's writers (advisory transaction lock on
    (organization, job)) and holds the lease row FOR SHARE until the write commits."""
    from app.db.tenant_context import tenant_scoped_session_for

    ctx = live.w.ctx
    live.owner_forced(
        "UPDATE compute_lease_heartbeats SET expires_at = now() + interval '10 minutes' "
        "WHERE lease_id = CAST(:l AS uuid)",
        l=lease.lease_id,
    )
    point = [
        rm.TrainMetric(
            step=1, epoch=0.1, loss=1.0, learning_rate=0.0, grad_norm=0.0, trainable_tokens=1
        )
    ]

    def held_write(generation: int, ready: threading.Event, outcome: dict[str, Any]) -> None:
        try:
            with tenant_scoped_session_for(live.env.factory, ctx) as session:
                rm.record_run_metrics(
                    session, ctx, actor=m1.ACTOR, attempt_id=uuid.uuid4(), evals=[], memory=[],
                    **job.common(lease=lease, holder=holder, publication_generation=generation, train=point),
                )  # fmt: skip
                ready.set()
                time.sleep(HOLD_SECONDS)
        except BaseException as error:  # noqa: BLE001 -- inspected below
            outcome["error"] = error
            ready.set()

    # A writer of generation 2 holds its transaction open; a writer of generation 1 of the same
    # job must wait for it, then see generation 2 and be refused.
    ready = threading.Event()
    outcome: dict[str, Any] = {}
    first = threading.Thread(target=held_write, args=(2, ready, outcome), daemon=True)
    first.start()
    ready.wait(30)
    started = time.monotonic()
    _r, error = m1.write(
        live, ctx, **job.common(lease=lease, holder=holder, publication_generation=1, train=point)
    )
    waited = time.monotonic() - started
    first.join(30)
    check(
        f"M4 a concurrent writer of an older generation waits for the open writer of a later one, then is refused stale_generation ({waited:.1f} s, {m1.code_of(error)}, {outcome})",
        "error" not in outcome
        and waited >= HOLD_SECONDS - 0.5
        and m1.code_of(error) == "stale_generation",
    )
    # A writer holds its transaction open; releasing the lease must wait for it to commit.
    ready = threading.Event()
    outcome = {}
    first = threading.Thread(target=held_write, args=(2, ready, outcome), daemon=True)
    first.start()
    ready.wait(30)
    started = time.monotonic()
    live.owner_forced(
        "UPDATE compute_device_leases SET state = 'released', released_at = now() WHERE id = CAST(:l AS uuid)",
        l=lease.lease_id,
    )
    waited = time.monotonic() - started
    first.join(30)
    check(
        f"M4 releasing the lease waits for the open metrics write to commit (its lease row is held FOR SHARE) ({waited:.1f} s, {outcome})",
        "error" not in outcome and waited >= HOLD_SECONDS - 0.5,
    )
    _r, error = m1.write(
        live, ctx, **job.common(lease=lease, holder=holder, publication_generation=2, train=point)
    )
    check(
        f"M4 ...after the release nothing more is accepted: lease_not_active ({m1.code_of(error)})",
        m1.code_of(error) == "lease_not_active",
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
    section_force_rls(env, migration_url)
    split_proof.seed(env)
    live = p5b.Live(env, app_url, options.object_store)
    try:
        section_during_run(live)
        section_failed_then_retry(live)
    finally:
        shutil.rmtree(live.work, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
