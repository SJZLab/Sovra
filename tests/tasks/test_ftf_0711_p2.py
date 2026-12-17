#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,assignment,attr-defined"
"""FTF-0711-P2: a run's metrics while it runs, per attempt, and the attempt that completed
(`workers/training/run_metrics_ingest.py`, the wiring in `training_job.run_compiled_job`,
`apps/api/app/training/run_metrics_store.py`, migration 0067). No database: the real PostgreSQL
half is tests/integration/test_ftf_0711_p2_attempts.py.

  - G the ingest on real checkpoint files: a checkpoint whose trainer_state.json is being written
    (truncated) is skipped and ingested at the next poll; only points not reported before are
    written; a checkpoint below the last reported step, a symlink and a non-checkpoint entry are
    never read; a refusal or a store fault stops the attempt's reporting; `finish` writes the
    remaining points, the memory and the end row, never an end row for another generation;
    `partial` reports a failed attempt's progress; `watching` polls in a thread and stops,
    bounded (`metrics_ingest_stuck` past the bound);
  - H through `training-job run`'s entry point (a staged stand-in trainer: checkpoint 4 first,
    the rest later): points are written WHILE the trainer runs, before it ends; the end row is
    written before the lease's beating stops (A6); a run that loses its lease after checkpoint 4
    is FAILED and prints its PARTIAL progress; the retry of the same generation is a new attempt
    that COMPLETES with its own end row; status, exit code and receipt never depend on metrics;
  - I `generations`: per generation the latest attempt (largest fencing epoch, then latest write),
    completed only with its end row, the others listed as partial progress;
  - J the store: an attempt id is required; the end row is flushed after the points; the guard's
    `attempt_complete` is typed; the audit says whether the write ended the attempt;
  - K migration 0067 as alembic renders it offline: the attempt joins the key, the backfill runs
    with FORCE row-level security lifted for that statement only and forced again, the end kind's
    CHECK, the guard's `attempt_complete`, the downgrade; RLS, policy and grants unchanged.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p4_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py"
)
assert _spec is not None and _spec.loader is not None
p4: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p4_task"] = p4
_spec.loader.exec_module(p4)  # helpers only; its suites do not run
t3, t2 = p4.t3, p4.t2

from sqlalchemy.exc import (  # noqa: E402
    DataError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
)
from workers.training import __main__ as cli  # noqa: E402
from workers.training import run_metrics_ingest as ri  # noqa: E402
from workers.training import training_job as tj  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402

from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.training import run_metrics_store as rm  # noqa: E402

CID = "FTF-0711-P2"
FAILURES: list[str] = []
ORG = uuid.UUID(p4.ORG)
PROJECT = uuid.UUID(p4.PROJECT)
JOB = uuid.UUID(p4.JOB)
LEASE = uuid.UUID(p4.LEASE)
ATTEMPT = uuid.UUID("77777777-7777-4777-8777-777777777777")
ACTOR = DeviceLeaseActor(actor_type="worker", actor_id="training-worker", request_id="req-0711-p2")


def check(label: str, description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {label} {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# --- G: the ingest on real files ----------------------------------------------------------------
class Writes:
    """The store's `record_run_metrics` as the ingest calls it; `refuse` / `fault` answer instead."""

    def __init__(
        self,
        refuse: str | None = None,
        fault: bool = False,
        delay: float = 0.0,
        defect: bool = False,
        error: BaseException | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.refuse, self.fault, self.delay, self.defect = refuse, fault, delay, defect
        self.error = error

    def record_run_metrics(self, lease_id: uuid.UUID, **kwargs: Any) -> int:
        if self.delay:
            time.sleep(self.delay)
        if self.refuse is not None:
            raise wh.HeartbeatRefused(self.refuse)
        if self.fault:
            raise OperationalError("INSERT", {}, Exception("server closed the connection"))
        if self.defect:
            raise TypeError("a defect in the worker")
        if self.error is not None:
            raise self.error
        self.calls.append({"lease_id": lease_id, **kwargs})
        end = 1 if kwargs.get("end_step") is not None else 0
        return len(kwargs["train"]) + len(kwargs["evals"]) + len(kwargs["memory"]) + end


def ingest(store: Any, output: Path, **over: Any) -> ri.MetricsIngest:
    kwargs: dict[str, Any] = {
        "lease_id": LEASE, "project_id": PROJECT, "job_id": JOB, "holder_ref": "holder-1",
        "fencing_epoch": 7, "publication_generation": 1, "output_directory": output,
        "poll_seconds": 0.05, "attempt_id": ATTEMPT,
    }  # fmt: skip
    kwargs.update(over)
    return ri.MetricsIngest(store, **kwargs)


def synthetic() -> Path:
    """A real trainer-shaped output: checkpoints 4 and 8 with their trainer_state.json."""
    out: Path = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    return out


def steps_of(calls: list[dict[str, Any]]) -> list[int]:
    return [p[0] for c in calls for p in c["train"]]


def part_g_poll_orders() -> None:
    """FTF-0711-F1 (the FTF-0711-P1 D5 flake): the stored evaluations are the final checkpoint's
    logged evaluations, each step once, whether or not a watcher poll lands between two
    checkpoints. Both orders are forced: (A) a poll while only checkpoint 4 is published, then
    checkpoint 8, a poll and the end; (B) both published, no poll, then the end."""
    source = synthetic()
    final = json.loads((source / "checkpoint-8" / "trainer_state.json").read_text())["log_history"]
    logged_evals = [(h["step"], h["eval_loss"]) for h in final if "eval_loss" in h]
    receipt = SimpleNamespace(
        publication_generation=1,
        global_step=8,
        metrics=tuple(
            SimpleNamespace(
                step=h["step"],
                epoch=h["epoch"],
                loss=h["loss"],
                learning_rate=h["learning_rate"],
                grad_norm=h["grad_norm"],
                trainable_tokens=h["tokens/trainable"],
            )
            for h in final
            if "loss" in h
        ),
        eval_metrics=tuple(SimpleNamespace(step=s, eval_loss=v) for s, v in logged_evals),
        gpu_indices=(),
        preflight_memory=SimpleNamespace(device="cpu", peak_bytes=(321,)),
    )

    def stored_evals(store: Writes) -> list[tuple[int, float]]:
        return [tuple(e) for c in store.calls for e in c["evals"]]  # type: ignore[misc]

    for order, mid_poll in (("A (a poll between checkpoints)", True), ("B (no poll)", False)):
        output = t3.scratch("ord") / "output"
        output.mkdir(parents=True)
        shutil.copytree(source / "checkpoint-4", output / "checkpoint-4")
        store = Writes()
        run = ingest(store, output)
        if mid_poll:
            run.poll()
        shutil.copytree(source / "checkpoint-8", output / "checkpoint-8")
        if mid_poll:
            run.poll()
        ended = run.finish(receipt)
        evals = stored_evals(store)
        check(
            "G18",
            f"order {order}: the stored evaluations are the final checkpoint's logged ones, each step "
            f"once ({evals} vs {logged_evals}; {ended.get('status')}, {len(store.calls)} writes)",
            evals == logged_evals
            and len({s for s, _v in evals}) == len(evals)
            and ended.get("status") == "RECORDED"
            and (len(store.calls) == 3) is mid_poll,
        )
    check(
        "G19",
        f"the fixture's log_history is cumulative: checkpoint 8 logs both evaluations ({logged_evals})",
        logged_evals == [(4, 4.1), (8, 4.1)],
    )


def part_g_ingest() -> None:
    source = synthetic()
    output = t3.scratch("out") / "output"
    output.mkdir(parents=True)
    shutil.copytree(source / "checkpoint-4", output / "checkpoint-4")
    shutil.copytree(source / "checkpoint-8", output / "checkpoint-8")
    whole = (output / "checkpoint-8" / "trainer_state.json").read_text()
    (output / "checkpoint-8" / "trainer_state.json").write_text(whole[: len(whole) // 2])
    (output / "checkpoint-99").symlink_to(output / "checkpoint-4")
    (output / "checkpoint-x").mkdir()
    (output / "notes.txt").write_text("not a checkpoint")
    store = Writes()
    run = ingest(store, output)
    run.poll()
    check(
        "G1",
        f"the first poll writes checkpoint 4's steps 1..4 only ({steps_of(store.calls)})",
        steps_of(store.calls) == [1, 2, 3, 4],
    )
    check(
        "G2",
        "...under the attempt, lease, holder, epoch, project, job and generation, with no end row",
        len(store.calls) == 1
        and (
            store.calls[0]["attempt_id"],
            store.calls[0]["lease_id"],
            store.calls[0]["holder_ref"],
            store.calls[0]["fencing_epoch"],
        )
        == (ATTEMPT, LEASE, "holder-1", 7)
        and (
            store.calls[0]["project_id"],
            store.calls[0]["job_id"],
            store.calls[0]["publication_generation"],
        )
        == (PROJECT, JOB, 1)
        and store.calls[0]["end_step"] is None
        and store.calls[0]["memory"] == [],
    )
    check(
        "G3",
        "the truncated checkpoint 8 was skipped, never guessed",
        run.last_step == 4 and run.stopped is None,
    )
    (output / "checkpoint-8" / "trainer_state.json").write_text(whole)
    run.poll()
    check(
        "G4",
        f"the next poll ingests checkpoint 8's new steps only, 5..8 ({steps_of(store.calls)})",
        steps_of(store.calls) == list(range(1, 9)) and len(store.calls) == 2,
    )
    logged = json.loads(whole)["log_history"]
    train = [p for c in store.calls for p in c["train"]]
    check(
        "G5",
        "every point is the trainer's own logged numbers, in order",
        [(p[0], p[1], p[2], p[3], p[4]) for p in train]
        == [
            (h["step"], h["epoch"], h["loss"], h["learning_rate"], h["grad_norm"])
            for h in logged
            if "loss" in h
        ],
    )
    evals = [e for c in store.calls for e in c["evals"]]
    logged_evals = sorted(
        {
            (h["step"], h["eval_loss"])
            for name in ("checkpoint-4", "checkpoint-8")
            for h in json.loads((output / name / "trainer_state.json").read_text())["log_history"]
            if "eval_loss" in h
        }
    )
    check(
        "G6",
        f"every evaluation any checkpoint logged is written once, in step order ({evals})",
        evals == logged_evals and len({e[0] for e in evals}) == len(evals),
    )
    run.poll()
    check("G7", "a poll with nothing new writes nothing", len(store.calls) == 2)
    check(
        "G8",
        f"the progress counts every written row ({run.points})",
        run.points == len(train) + len(evals) and run.writes == 2,
    )
    check(
        "G9",
        f"partial() of an attempt that has not ended: PARTIAL with its progress ({run.partial()})",
        run.partial()
        == {
            "status": "PARTIAL",
            "points": run.points,
            "publication_generation": 1,
            "attempt_id": str(ATTEMPT),
        },
    )
    check(
        "G10",
        "partial() of an attempt that reported nothing: None",
        ingest(Writes(), output).partial() is None,
    )
    # a missing output directory is nothing to read, not an error
    missing = ingest(Writes(), t3.scratch("none") / "output")
    missing.poll()
    check(
        "G11",
        "no output directory yet: nothing read, nothing written",
        missing.points == 0 and missing.stopped is None,
    )

    # finish: the remaining points, the memory and the end row, in one write
    receipt = SimpleNamespace(
        publication_generation=1, global_step=8, metrics=(), eval_metrics=(), gpu_indices=(),
        preflight_memory=SimpleNamespace(device="cpu", peak_bytes=(321,)),
    )  # fmt: skip
    receipt.metrics = tuple(
        SimpleNamespace(
            step=p[0],
            epoch=p[1],
            loss=p[2],
            learning_rate=p[3],
            grad_norm=p[4],
            trainable_tokens=p[5],
        )
        for p in train
    )
    receipt.eval_metrics = tuple(SimpleNamespace(step=e[0], eval_loss=e[1]) for e in evals)
    result = run.finish(receipt)
    last = store.calls[-1]
    check(
        "G12",
        f"finish writes the memory and the end row and no point already written ({result})",
        len(store.calls) == 3
        and last["train"] == []
        and last["evals"] == []
        and last["memory"] == [(-1, 321)]
        and last["end_step"] == 8
        and result
        == {
            "status": "RECORDED",
            "points": run.points,
            "publication_generation": 1,
            "attempt_id": str(ATTEMPT),
        },
    )
    fresh = ingest(Writes(), output)
    fresh_store = fresh._store
    fresh.finish(receipt)
    check(
        "G13",
        "finish on an attempt that wrote nothing during the run writes the whole series with its end",
        len(fresh_store.calls) == 1
        and steps_of(fresh_store.calls) == list(range(1, 9))
        and fresh_store.calls[0]["end_step"] == 8,
    )
    other = ingest(Writes(), output, publication_generation=2)
    mismatch = other.finish(receipt)
    check(
        "G14",
        f"a receipt of another generation: FAILED metrics_generation_mismatch, no end row ({mismatch})",
        mismatch["status"] == "FAILED"
        and mismatch["code"] == "metrics_generation_mismatch"
        and other._store.calls == [],
    )
    bad = SimpleNamespace(
        **{**receipt.__dict__, "preflight_memory": SimpleNamespace(device="CUDA", peak_bytes=(1,))}
    )
    odd = ingest(Writes(), output)
    check(
        "G15",
        "a receipt with an unknown device: FAILED metrics_series_invalid, nothing written",
        odd.finish(bad)["code"] == "metrics_series_invalid" and odd._store.calls == [],
    )

    for label, store_, code in (
        ("a refusal", Writes(refuse="stale_epoch"), "metrics_stale_epoch"),
        ("a store fault", Writes(fault=True), "metrics_store_unavailable"),
        ("a defect that is not a store fault", Writes(defect=True), "metrics_internal_error"),
        # P2-A1 (FTF-0711-P2 certification): only the driver's operational / interface errors
        # and the socket are a store outage; any other database error is this worker's defect.
        (
            "an InterfaceError (the connection)",
            Writes(error=InterfaceError("INSERT", {}, Exception("connection already closed"))),
            "metrics_store_unavailable",
        ),
        (
            "an OSError (the socket)",
            Writes(error=ConnectionResetError("reset by peer")),
            "metrics_store_unavailable",
        ),
        (
            "a ProgrammingError (a defect, not an outage)",
            Writes(error=ProgrammingError("INSERT", {}, Exception("column does not exist"))),
            "metrics_internal_error",
        ),
        (
            "a foreign-key IntegrityError (a defect, not an outage)",
            Writes(
                error=IntegrityError("INSERT", {}, Exception("violates foreign key constraint"))
            ),
            "metrics_internal_error",
        ),
        (
            "a DataError (a defect, not an outage)",
            Writes(error=DataError("INSERT", {}, Exception("value out of range"))),
            "metrics_internal_error",
        ),
    ):
        stopped = ingest(store_, output)
        stopped.poll()
        stopped.poll()
        ended = stopped.finish(receipt)
        check(
            "G16",
            f"{label} stops the attempt's reporting: {code}, nothing more is written, finish reports it ({ended})",
            stopped.stopped is not None
            and stopped.stopped["code"] == code
            and store_.calls == []
            and ended["code"] == code
            and ended["points"] == 0,
        )
        check(
            "G17",
            f"...and partial() reports it too ({stopped.partial()})",
            (stopped.partial() or {}).get("code") == code,
        )

    # watching: polls in a thread while the block runs, stops after
    staged = t3.scratch("staged") / "output"
    watcher = ingest(Writes(), staged)
    with watcher.watching():
        staged.mkdir(parents=True)
        shutil.copytree(source / "checkpoint-4", staged / "checkpoint-4")
        deadline = time.monotonic() + 5
        while watcher.last_step < 4 and time.monotonic() < deadline:
            time.sleep(0.02)
        seen_inside = watcher.last_step
    shutil.copytree(source / "checkpoint-8", staged / "checkpoint-8")
    time.sleep(0.3)
    check(
        "G18",
        f"watching() ingests a checkpoint that appears while the block runs ({seen_inside})",
        seen_inside == 4,
    )
    check("G19", "...and polls no more once the block ended", watcher.last_step == 4)
    real_join = ri.JOIN_SECONDS
    ri.JOIN_SECONDS = 0.1  # type: ignore[misc]
    try:
        slow = ingest(Writes(delay=1.0), staged, poll_seconds=0.01)
        with slow.watching():
            time.sleep(0.1)
    finally:
        ri.JOIN_SECONDS = real_join  # type: ignore[misc]
    check(
        "G20",
        f"a poll that outlives the bound: FAILED metrics_ingest_stuck ({slow.stopped})",
        slow.stopped == {"status": "FAILED", "code": "metrics_ingest_stuck"},
    )
    time.sleep(1.2)
    part_g_branches(source)


def part_g_branches(source: Path) -> None:
    """Each branch of the ingest's skip and stop logic, observed on its own."""
    output = t3.scratch("both") / "output"
    output.mkdir(parents=True)
    for name in ("checkpoint-4", "checkpoint-8"):
        shutil.copytree(source / name, output / name)
    reads: list[int] = []

    def counted(path: Path, step: int) -> Any:
        reads.append(step)
        return ri.training_metrics(path, step)

    store = Writes()
    run = ingest(store, output, read_checkpoint=counted)
    run.poll()
    check(
        "G21",
        f"one poll with two whole checkpoints reports both, 1..8 ({steps_of(store.calls)})",
        steps_of(store.calls) == list(range(1, 9)) and reads == [4, 8],
    )
    run.poll()
    check("G22", f"a checkpoint already reported is never read again ({reads})", reads == [4, 8])
    calls = len(store.calls)
    old_train = [p for c in store.calls for p in c["train"]]
    old_evals = [e for c in store.calls for e in c["evals"]]
    run._write(old_train, old_evals)
    check("G23", "a write of nothing new sends nothing", len(store.calls) == calls)
    run._write([], [], memory=[(-1, 5)])
    check(
        "G24",
        "memory alone is written",
        len(store.calls) == calls + 1 and store.calls[-1]["memory"] == [(-1, 5)],
    )
    run._write([], [], end_step=8)
    check(
        "G25",
        "an end row alone is written",
        len(store.calls) == calls + 2 and store.calls[-1]["end_step"] == 8,
    )
    fresh = Writes()
    single = ingest(fresh, output)
    single._write([(1, 0.5, 2.0, 0.001, 1.0, 10)], [])
    single._write([], [(0, 3.0)])
    check(
        "G26",
        f"new steps alone, then a new evaluation alone, are each written ({[(steps_of([c]), c['evals']) for c in fresh.calls]})",
        len(fresh.calls) == 2
        and steps_of(fresh.calls[:1]) == [1]
        and fresh.calls[1]["evals"] == [(0, 3.0)],
    )
    # A refusal at the first checkpoint: the second is never read, and nothing is ever written
    # again for the attempt even once the store would accept.
    reads.clear()
    refusing = Writes(refuse="stale_epoch")
    stopped = ingest(refusing, output, read_checkpoint=counted)
    stopped.poll()
    check("G27", f"after a refusal the poll reads no further checkpoint ({reads})", reads == [4])
    refusing.refuse = None
    stopped._write([(9, 1.0, 1.0, 0.0, 0.0, 99)], [], memory=[(-1, 1)], end_step=9)
    check(
        "G28",
        "a stopped attempt writes nothing more, even when the store would accept",
        refusing.calls == [] and stopped.stopped is not None,
    )
    # A trainer_state.json that is a symbolic link is never followed.
    linked = t3.scratch("link") / "output"
    (linked / "checkpoint-4").mkdir(parents=True)
    for item in (source / "checkpoint-4").iterdir():
        if item.name != "trainer_state.json":
            shutil.copy(item, linked / "checkpoint-4" / item.name)
    (linked / "checkpoint-4" / "trainer_state.json").symlink_to(
        source / "checkpoint-4" / "trainer_state.json"
    )
    reads.clear()
    follow = ingest(Writes(), linked, read_checkpoint=counted)
    follow.poll()
    check(
        "G29",
        f"a symlinked trainer_state.json is never read ({reads})",
        reads == [] and follow._store.calls == [] and follow.stopped is None,
    )

    def deep(path: Path, step: int) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    broken = ingest(Writes(), output, read_checkpoint=deep)
    broken.poll()
    check(
        "G30",
        f"any other read error stops reporting as metrics_internal_error, never escapes ({broken.stopped})",
        broken.stopped == {"status": "FAILED", "code": "metrics_internal_error"},
    )
    for spelling in ("CUDA", " cuda", "gpu", "CPU"):
        receipt = SimpleNamespace(
            metrics=(),
            eval_metrics=(),
            gpu_indices=(0,),
            preflight_memory=SimpleNamespace(device=spelling, peak_bytes=(100,)),
        )
        try:
            ri.metric_points(receipt)
        except ValueError:
            check("G31", f"a device spelled {spelling!r} is refused, never guessed", True)
        else:
            check("G31", f"a device spelled {spelling!r} is refused, never guessed", False)
    check(
        "G32",
        "training_job's receipt mapping is the ingest's",
        tj._metric_points is ri.metric_points,
    )


# --- H: through `training-job run` --------------------------------------------------------------
def staged_trainer(source: Path, out: Path, record: Path, pause: float) -> str:
    """The FTF-R003-P3 stand-in, but checkpoint 4 is published first and the rest `pause` seconds
    later, so a checkpoint exists while the trainer still runs."""
    stub_preflight = f'exec {sys.executable} {t2.PREFLIGHT_STUB} "$3"'
    stub_checkpoints = f'shift 2; exec {sys.executable} {t2.CHECKPOINT_STUB} "$@"'
    body = (
        f'case "$2" in *preflight_step.py) {stub_preflight};;\n'
        f"  *checkpoint_check.py) {stub_checkpoints};; esac\n"
        + f'if [ "$2" = "-m" ]; then echo "$@" >> {record}/launches; mkdir -p {out}; '
        + f"cp -r {source}/checkpoint-4 {out}/; touch {record}/ckpt4; sleep {pause}; "
        + f"cp -r {source}/. {out}/; touch {record}/done; exit 0; fi\n"
        + f"touch {record}/load-check\ncat {t3.load_report()}\nexit 0\n"
    )
    script: str = t3.script(body)
    return script


class Timeline(p4.Store):
    """The heartbeat store, recording when each metrics write and each beat happen."""

    def __init__(self, record: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.record = record
        self.events: list[tuple[str, Any]] = []

    def record_run_metrics(self, lease_id: uuid.UUID, **written: Any) -> int:
        self.events.append(("write", (written.get("end_step"), (self.record / "done").exists())))
        return int(super().record_run_metrics(lease_id, **written))


def part_h_run() -> None:
    source = synthetic()
    _comp, job, digest = p4.compiled()
    record = t3.scratch("rec")
    store = Timeline(record)
    real_beating = wh.beating

    @contextlib.contextmanager
    def beating(*args: Any, **kwargs: Any) -> Any:
        with real_beating(*args, **kwargs) as value:
            yield value
            store.events.append(("beating_ends", None))

    wh.beating = beating
    try:
        code, result = p4.run_command(
            job,
            digest,
            store=store,
            interpreter=staged_trainer(source, job / "output", record, 3.0),
        )
    finally:
        wh.beating = real_beating
    writes = [e for e in store.events if e[0] == "write"]
    check(
        "H1",
        f"a COMPLETED run with metrics RECORDED ({code} {result.get('status')} {result.get('metrics')})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and result.get("metrics", {}).get("status") == "RECORDED",
    )
    check(
        "H2",
        f"points were written while the trainer still ran, before its last checkpoint existed ({writes})",
        any(end is None and not done for end, done in (w[1] for w in writes)),
    )
    order = [e[0] for e in store.events if e[0] in ("write", "beating_ends")]
    ends = [i for i, e in enumerate(store.events) if e[0] == "write" and e[1][0] is not None]
    stop = [i for i, e in enumerate(store.events) if e[0] == "beating_ends"]
    check(
        "H3",
        f"the end row was written before the lease's beating stopped (A6) ({order})",
        len(ends) == 1 and len(stop) == 1 and ends[0] < stop[0],
    )
    calls = store.metrics_written
    first_attempt = calls[0][1]["attempt_id"]
    check(
        "H4",
        "one attempt for the whole run; the end row is its last write, at the run's last step",
        len({c[1]["attempt_id"] for c in calls}) == 1
        and calls[-1][1]["end_step"] == result.get("receipt", {}).get("global_step")
        and sorted(p[0] for c in calls for p in c[1]["train"]) == list(range(1, 9)),
    )
    check(
        "H5",
        f"the printed attempt is the stored one ({result.get('metrics', {}).get('attempt_id')})",
        result.get("metrics", {}).get("attempt_id") == str(first_attempt),
    )

    # A first attempt that loses its lease after checkpoint 4; the retry of the same generation.
    source = synthetic()
    _comp, job, digest = p4.compiled()
    record = t3.scratch("rec")
    losing = p4.Store(fail_after=3)
    code, failed = p4.run_command(
        job, digest, store=losing, interpreter=staged_trainer(source, job / "output", record, 8.0)
    )
    partial = failed.get("metrics", {})
    check(
        "H6",
        f"the first attempt loses its lease after checkpoint 4: FAILED lease_lost, metrics PARTIAL with its progress ({code} {failed.get('code')} {partial})",
        code != cli.EXIT_SUPPORTED
        and failed.get("status") == "FAILED"
        and failed.get("code") == "lease_lost"
        and partial.get("status") == "PARTIAL"
        and partial.get("points", 0) >= 4
        and partial.get("publication_generation") == 1,
    )
    lost_writes = getattr(losing, "metrics_written", [])
    check(
        "H7",
        "...its writes carry no end row",
        lost_writes and all(w[1]["end_step"] is None for w in lost_writes),
    )
    shutil.rmtree(job / "output", ignore_errors=True)
    retry_store = p4.Store()
    code, retried = p4.run_command(
        job,
        digest,
        store=retry_store,
        interpreter=staged_trainer(source, job / "output", t3.scratch("rec"), 0.1),
    )
    retry_writes = retry_store.metrics_written
    check(
        "H8",
        f"the retry of the same generation is a new attempt that COMPLETES with its own end row ({retried.get('metrics')})",
        retried.get("status") == "COMPLETED"
        and retried.get("metrics", {}).get("status") == "RECORDED"
        and retried.get("metrics", {}).get("publication_generation") == 1
        and {w[1]["attempt_id"] for w in retry_writes}
        == {uuid.UUID(retried["metrics"]["attempt_id"])}
        and uuid.UUID(retried["metrics"]["attempt_id"]) != lost_writes[0][1]["attempt_id"]
        and retry_writes[-1][1]["end_step"] == retried.get("receipt", {}).get("global_step"),
    )


# --- I: which attempt is the generation's -------------------------------------------------------
def part_i_generations() -> None:
    t0 = datetime(2026, 12, 9, tzinfo=UTC)

    def point(
        gen: int, attempt: uuid.UUID, epoch: int, kind: int, step: int, at: int
    ) -> rm.StoredMetric:
        return rm.StoredMetric(
            publication_generation=gen, attempt_id=attempt, kind=kind, step=step, device_index=0,
            fencing_epoch=epoch, epoch=None, loss=1.0 if kind == rm.KIND_TRAIN else None,
            learning_rate=None, grad_norm=None, trainable_tokens=None, eval_loss=None,
            peak_memory_bytes=None, recorded_at=t0 + timedelta(seconds=at),
        )  # fmt: skip

    failed, retry, later, older = (uuid.UUID(int=i) for i in (1, 2, 3, 4))
    points = [
        point(1, failed, 5, rm.KIND_TRAIN, 1, 1),
        point(1, failed, 5, rm.KIND_TRAIN, 2, 2),
        point(1, retry, 6, rm.KIND_TRAIN, 1, 3),
        point(1, retry, 6, rm.KIND_END, 1, 4),
        point(2, later, 7, rm.KIND_TRAIN, 1, 5),
        point(2, older, 7, rm.KIND_TRAIN, 1, 1),
        point(2, older, 7, rm.KIND_END, 1, 2),
    ]
    views = rm.generations(reversed(points))
    check(
        "I1",
        f"one view per generation, ascending ({[v.publication_generation for v in views]})",
        [v.publication_generation for v in views] == [1, 2],
    )
    one = views[0]
    check(
        "I2",
        "generation 1: the retry (the larger fencing epoch) is the generation's attempt, COMPLETED with its end step; the failed attempt is partial progress",
        one.attempt_id == retry
        and one.completed is True
        and one.end_step == 1
        and one.other_attempts == (failed,)
        and [p.step for p in one.points] == [1]
        and all(p.kind != rm.KIND_END for p in one.points),
    )
    two = views[1]
    check(
        "I3",
        "generation 2, same epoch: the attempt written last is the generation's, and it has no end row -- NOT completed, even though an older attempt completed",
        two.attempt_id == later
        and two.completed is False
        and two.end_step is None
        and two.other_attempts == (older,),
    )
    tie = [
        point(3, uuid.UUID(int=9), 1, rm.KIND_TRAIN, 1, 1),
        point(3, uuid.UUID(int=8), 1, rm.KIND_TRAIN, 1, 1),
    ]
    check(
        "I4",
        "a full tie is broken by the attempt id, the same answer in any order",
        rm.generations(tie)[0].attempt_id
        == rm.generations(list(reversed(tie)))[0].attempt_id
        == uuid.UUID(int=9),
    )
    check("I5", "no points: no generations", rm.generations([]) == [])


# --- J: the store -------------------------------------------------------------------------------
class Session:
    def __init__(self, flush_error: BaseException | None = None) -> None:
        self.flush_error = flush_error
        self.flushes: list[list[Any]] = []
        self.pending: list[Any] = []
        self.added: list[Any] = []

    @contextlib.contextmanager
    def begin_nested(self) -> Any:
        yield self

    def add_all(self, rows: list[Any]) -> None:
        self.pending.extend(rows)

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        if self.flush_error is not None and self.pending:
            raise self.flush_error
        self.flushes.append(self.pending)
        self.pending = []


def store_write(session: Session, **over: Any) -> int:
    kwargs: dict[str, Any] = {
        "project_id": PROJECT, "job_id": JOB, "lease_id": LEASE, "holder_ref": "holder-1",
        "fencing_epoch": 7, "publication_generation": 1, "attempt_id": ATTEMPT,
        "train": [rm.TrainMetric(step=1, epoch=0.5, loss=2.5, learning_rate=0.001, grad_norm=1.25, trainable_tokens=40)],
        "evals": [], "memory": [], "actor": ACTOR,
    }  # fmt: skip
    kwargs.update(over)
    written: int = rm.record_run_metrics(session, TenantContext(organization_id=ORG), **kwargs)
    return written


def part_j_store() -> None:
    session = Session()
    written = store_write(session, end_step=8)
    rows = [r for f in session.flushes for r in f]
    check(
        "J1",
        f"the points are flushed first, the end row alone after them ({[[r.kind for r in f] for f in session.flushes]})",
        written == 2
        and [[r.kind for r in f] for f in session.flushes] == [[rm.KIND_TRAIN], [rm.KIND_END]]
        and session.flushes[1][0].step == 8
        and all(r.attempt_id == ATTEMPT for r in rows),
    )
    end = session.flushes[1][0]
    check(
        "J2",
        "the end row carries the attempt's identity and no metric value",
        (
            end.device_index,
            end.epoch,
            end.loss,
            end.learning_rate,
            end.grad_norm,
            end.trainable_tokens,
            end.eval_loss,
            end.peak_memory_bytes,
        )
        == (0, None, None, None, None, None, None, None)
        and (end.lease_id, end.holder_ref, end.fencing_epoch, end.publication_generation)
        == (LEASE, "holder-1", 7, 1),
    )
    check(
        "J3",
        f"the audit says the write ended the attempt ({session.added[0].details_json})",
        session.added[0].details_json
        == {
            "publication_generation": 1,
            "attempt_id": str(ATTEMPT),
            "fencing_epoch": 7,
            "points": 1,
            "end": True,
        },
    )
    plain = Session()
    check(
        "J4",
        "without end_step: one flush of points, an empty second one, no end row",
        store_write(plain) == 1
        and [[r.kind for r in f] for f in plain.flushes] == [[rm.KIND_TRAIN], []],
    )
    for label, over in {
        "no attempt id": {"attempt_id": None},
        "an attempt id as a string": {"attempt_id": str(ATTEMPT)},
        "a negative end step": {"end_step": -1},
        "an end step above the bound": {"end_step": rm.MAX_STEP + 1},
        "a bool end step": {"end_step": True},
        "a float end step": {"end_step": 8.0},
    }.items():
        try:
            store_write(Session(), **over)
        except rm.RunMetricsError as error:
            check("J5", f"{label}: invalid_request ({error.code})", error.code == "invalid_request")
        else:
            check("J5", f"{label}: invalid_request (got no refusal)", False)
    check(
        "J6",
        "an end step of 0 and of the bound are accepted",
        store_write(Session(), end_step=0) == 2
        and store_write(Session(), end_step=rm.MAX_STEP) == 2,
    )

    class Orig(Exception):
        sqlstate = "23514"

    try:
        store_write(
            Session(IntegrityError("INSERT", {}, Orig("ERROR: training_metrics_attempt_complete"))),
            end_step=3,
        )
    except rm.RunMetricsError as error:
        check(
            "J7",
            f"the guard's attempt_complete is typed ({error.code})",
            error.code == "attempt_complete",
        )
    else:
        check("J7", "the guard's attempt_complete is typed (got none)", False)


# --- K: migration 0067, as alembic renders it offline -------------------------------------------
def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check("K0", f"alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


def part_k_migration() -> None:
    up = alembic_sql("upgrade", "0065_training_run_metrics:0067_training_metric_attempts")
    down = alembic_sql("downgrade", "0067_training_metric_attempts:0065_training_run_metrics")
    table = "training_run_metrics"
    add = up.find(f"ALTER TABLE {table} ADD COLUMN attempt_id UUID")
    lift = up.find(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    fill = up.find(f"UPDATE {table} m SET attempt_id = g.attempt_id")
    force = up.find(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    required = up.find(f"ALTER TABLE {table} ALTER COLUMN attempt_id SET NOT NULL")
    check(
        "K1",
        f"the backfill runs with FORCE lifted for that statement only, forced again before anything else ({[add, lift, fill, force, required]})",
        0 <= add < lift < fill < force < required and up.count("NO FORCE ROW LEVEL SECURITY") == 1,
    )
    check(
        "K2",
        "one attempt per (organization, job, generation) for the rows already there",
        "gen_random_uuid() AS attempt_id" in up
        and "GROUP BY organization_id, job_id, publication_generation) g" in up,
    )
    check(
        "K3",
        "the attempt joins the primary key",
        f"ALTER TABLE {table} ADD CONSTRAINT pk_training_run_metrics PRIMARY KEY (organization_id, job_id, publication_generation, attempt_id, kind, step, device_index)"
        in up,
    )
    check(
        "K4",
        "the end kind: step 0..the bound, device 0, every metric column NULL; the other kinds unchanged",
        "kind = 4 AND step BETWEEN 0 AND 10000000 AND device_index = 0 AND epoch IS NULL AND loss IS NULL AND learning_rate IS NULL AND grad_norm IS NULL AND trainable_tokens IS NULL AND eval_loss IS NULL AND peak_memory_bytes IS NULL"
        in up
        and "kind = 1 AND step BETWEEN 1 AND 10000000" in up
        and "loss IS NOT NULL AND loss >= 0 AND loss < 1000000" in up,
    )
    guard = re.search(
        r"CREATE OR REPLACE FUNCTION training_run_metrics_guard\(\).*?LANGUAGE plpgsql", up, re.S
    )
    text = guard.group(0) if guard else ""
    check(
        "K5",
        "the guard refuses anything for an attempt that has its end row, and keeps every 0065 condition",
        "m.attempt_id = NEW.attempt_id AND m.kind = 4" in text
        and "RAISE EXCEPTION 'training_metrics_attempt_complete'" in text
        and all(
            f"RAISE EXCEPTION 'training_metrics_{c}'" in text
            for c in (
                "lease_not_found",
                "lease_not_active",
                "stale_epoch",
                "not_this_job",
                "stale_generation",
            )
        )
        and "hb.expires_at <= now()" in text
        and "hb.fencing_epoch > NEW.fencing_epoch" in text
        and text.index("training_metrics_attempt_complete")
        < text.index("NEW.recorded_at := now()"),
    )
    begin, commit = up.find("BEGIN;"), up.find("COMMIT;")
    check(
        "K1b",
        "the FORCE lift is transaction-scoped: one BEGIN ... COMMIT around the whole revision, NO FORCE and FORCE both inside it, no COMMIT between them",
        0 <= begin < lift < force < commit
        and up.count("COMMIT;") == 1
        and "COMMIT" not in up[lift:force],
    )
    check(
        "K5b",
        "A7: the lease row is read FOR SHARE and one advisory transaction lock per (organization, job) is taken before any check",
        "FROM compute_device_leases WHERE id = NEW.lease_id FOR SHARE;" in text
        and "DECLARE l record; BEGIN PERFORM pg_advisory_xact_lock(hashtextextended(NEW.organization_id::text || ':' || NEW.job_id::text, 0));"
        in text,
    )
    check(
        "K5c",
        "A8: the guard's search path is pinned",
        "$$ LANGUAGE plpgsql SET search_path = pg_catalog, public" in up,
    )
    check(
        "K6",
        "row-level security, the policy and the grants are not touched",
        "CREATE POLICY" not in up
        and "DROP POLICY" not in up
        and "GRANT" not in up
        and "REVOKE" not in up
        and "DISABLE ROW LEVEL SECURITY" not in up,
    )
    check(
        "K7",
        "the downgrade restores 0065's guard, key and CHECK, keeps one attempt per generation, drops the column, and forces RLS again",
        "CREATE OR REPLACE FUNCTION training_run_metrics_guard()" in down
        and "training_metrics_attempt_complete" not in down
        and f"DELETE FROM {table} WHERE kind = 4" in down
        and "row_number() OVER (PARTITION BY organization_id, job_id, publication_generation"
        in down
        and "PRIMARY KEY (organization_id, job_id, publication_generation, kind, step, device_index)"
        in down
        and f"ALTER TABLE {table} DROP COLUMN attempt_id" in down
        and down.find("NO FORCE ROW LEVEL SECURITY")
        < down.find(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"),
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Cheapest first: under the mutation gate the first failed check ends the run.
    part_i_generations()
    part_j_store()
    part_g_ingest()
    part_g_poll_orders()
    part_h_run()
    part_k_migration()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} metrics per attempt while the run runs: all checks passed")


if __name__ == "__main__":
    main()
