#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,assignment"
"""FTF-0711-P1: a training run's numeric metrics, bound to the worker generation that measured
them (`apps/api/app/training/run_metrics_store.py`, migration 0065 `training_run_metrics`, the
write in `workers/training/training_job.py`). No database: the real PostgreSQL half -- the guard,
the CHECKs, row-level security, the stale-epoch and stale-generation refusals on a real CPU run --
is tests/integration/test_ftf_0711_p1_metrics.py.

  - A validation: only `int` / `float` values, finite and in bounds, of the three point types,
    with well-formed ids, holder, epoch and generation; anything else is `invalid_request` and
    nothing reaches the session (no raw text path: a string, a bool, NaN, infinity, a negative
    loss, a learning rate above 1, an empty holder, generation 0, too many points);
  - B the refusal mapping: each guard code raised by the database becomes its typed code; a
    unique violation is `duplicate_point`; any other database error propagates untouched;
  - C migration 0065 as alembic renders it offline: ENABLE + FORCE row-level security, a tenant
    policy on USING and WITH CHECK, SELECT and INSERT only for the application role, the guard's
    five refusals and its order, numeric metric columns only, the per-kind CHECK, the downgrade;
  - D through `training-job run`'s real entry point (FTF-R003-P4's CPU stand-in trainer): a
    COMPLETED run writes exactly the receipt's series under the lease it held (holder, epoch,
    project, job, generation) and prints `metrics` RECORDED; a refusal (`stale_epoch`,
    `lease_not_active`, `stale_generation`) or a store fault prints REFUSED / FAILED and leaves
    the status, exit code and receipt exactly as they are; a resume writes generation 2; a
    refused run (BLOCKED) and ALREADY_PUBLISHED write nothing;
  - E the device mapping: a cuda receipt's peak memory goes to each qualified GPU's index, a cpu
    receipt's to -1.
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import uuid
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

from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import training_job as tj  # noqa: E402

from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.training import run_metrics_store as rm  # noqa: E402

CID = "FTF-0711-P1"
FAILURES: list[str] = []
ORG = uuid.UUID(p4.ORG)
PROJECT = uuid.UUID(p4.PROJECT)
JOB = uuid.UUID(p4.JOB)
LEASE = uuid.UUID(p4.LEASE)
ATTEMPT = uuid.UUID("66666666-6666-4666-8666-666666666666")
RECORDED_AT = __import__("datetime").datetime(2026, 12, 9, tzinfo=__import__("datetime").UTC)
ACTOR = DeviceLeaseActor(actor_type="worker", actor_id="training-worker", request_id="req-0711")


def check(label: str, description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {label} {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# --- A and B: the store, with a session that records what reaches it ---------------------------
class _Orig(Exception):
    def __init__(self, text: str, sqlstate: str | None = None) -> None:
        super().__init__(text)
        self.sqlstate = sqlstate


class Session:
    def __init__(self, flush_error: BaseException | None = None) -> None:
        self.flush_error = flush_error
        self.added: list[Any] = []

    @contextlib.contextmanager
    def begin_nested(self) -> Any:
        yield self

    def add_all(self, rows: list[Any]) -> None:
        self.added.extend(rows)

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        if self.flush_error is not None:
            raise self.flush_error


TRAIN = rm.TrainMetric(
    step=1, epoch=0.5, loss=2.5, learning_rate=0.001, grad_norm=1.25, trainable_tokens=40
)
EVAL = rm.EvalMetric(step=1, eval_loss=2.75)
MEMORY = rm.MemoryMetric(device_index=rm.CPU_DEVICE_INDEX, peak_memory_bytes=123_456_789)


def record(session: Session, **over: Any) -> int:
    kwargs: dict[str, Any] = {
        "project_id": PROJECT,
        "job_id": JOB,
        "lease_id": LEASE,
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "publication_generation": 1,
        "attempt_id": ATTEMPT,
        "train": [TRAIN],
        "evals": [EVAL],
        "memory": [MEMORY],
        "actor": ACTOR,
    }
    kwargs.update(over)
    written: int = rm.record_run_metrics(session, TenantContext(organization_id=ORG), **kwargs)
    return written


def refused(label: str, description: str, code: str, session: Session, **over: Any) -> None:
    try:
        record(session, **over)
    except rm.RunMetricsError as error:
        check(label, f"{description}: {code} (got {error.code})", error.code == code)
    else:
        check(label, f"{description}: {code} (got no refusal)", False)


def part_a_validation() -> None:
    session = Session()
    written = record(session)
    rows = [r for r in session.added if isinstance(r, rm.RunMetricsRow)]
    check(
        "A1",
        f"a well-formed generation is written: 3 rows ({written})",
        written == 3 and len(rows) == 3,
    )
    by_kind = {r.kind: r for r in rows}
    train, evalr, memory = (
        by_kind.get(rm.KIND_TRAIN),
        by_kind.get(rm.KIND_EVAL),
        by_kind.get(rm.KIND_PREFLIGHT_MEMORY),
    )
    check(
        "A2",
        "each row carries this organization, project, job, lease, holder, epoch and generation",
        all(
            (
                r.organization_id,
                r.project_id,
                r.job_id,
                r.lease_id,
                r.holder_ref,
                r.fencing_epoch,
                r.publication_generation,
            )
            == (ORG, PROJECT, JOB, LEASE, "holder-1", 7, 1)
            for r in rows
        ),
    )
    check(
        "A3",
        "the train row holds exactly the step's numbers and nothing of the other kinds",
        train is not None
        and (
            train.step,
            train.device_index,
            train.epoch,
            train.loss,
            train.learning_rate,
            train.grad_norm,
            train.trainable_tokens,
        )
        == (1, 0, 0.5, 2.5, 0.001, 1.25, 40)
        and train.eval_loss is None
        and train.peak_memory_bytes is None,
    )
    check(
        "A4",
        "the eval row holds the step and validation loss only",
        evalr is not None
        and (evalr.step, evalr.device_index, evalr.eval_loss) == (1, 0, 2.75)
        and evalr.loss is None
        and evalr.learning_rate is None
        and evalr.peak_memory_bytes is None,
    )
    check(
        "A5",
        "the memory row is step 0 on device -1 (the CPU child) with its peak only",
        memory is not None
        and (memory.step, memory.device_index, memory.peak_memory_bytes) == (0, -1, 123_456_789)
        and memory.loss is None
        and memory.eval_loss is None,
    )
    audits = [r for r in session.added if not isinstance(r, rm.RunMetricsRow)]
    check(
        "A6",
        f"one content-free audit event: the job, generation, epoch and point count ({[getattr(a, 'details_json', None) for a in audits]})",
        len(audits) == 1
        and audits[0].action == "training_run_metrics.record"
        and audits[0].resource_id == str(JOB)
        and audits[0].details_json
        == {
            "publication_generation": 1,
            "attempt_id": str(ATTEMPT),
            "fencing_epoch": 7,
            "points": 3,
            "end": False,
        },
    )
    bad_train: dict[str, dict[str, Any]] = {
        "a string loss (raw text)": {"loss": "2.5"},
        "a prompt in place of a number": {"loss": "Q: what is the secret?"},
        "a bool step": {"step": True},
        "a float step": {"step": 1.0},
        "step 0": {"step": 0},
        "step above the bound": {"step": rm.MAX_STEP + 1},
        "a NaN loss": {"loss": math.nan},
        "an infinite loss": {"loss": math.inf},
        "a negative loss": {"loss": -0.1},
        "a loss at the bound": {"loss": rm.MAX_VALUE},
        "a learning rate above 1": {"learning_rate": 1.0000001},
        "a negative learning rate": {"learning_rate": -1e-9},
        "a NaN gradient norm": {"grad_norm": math.nan},
        "a negative epoch": {"epoch": -1.0},
        "a float token count": {"trainable_tokens": 40.0},
        "a negative token count": {"trainable_tokens": -1},
    }
    for label, change in bad_train.items():
        fields = {**TRAIN.__dict__, **change}
        session = Session()
        refused(
            "A7",
            f"a train point with {label}",
            "invalid_request",
            session,
            train=[rm.TrainMetric(**fields)],
        )
        check("A7", f"...with {label}: nothing reached the session", session.added == [])
    for label, point in {
        "a NaN eval loss": rm.EvalMetric(step=1, eval_loss=math.nan),
        "a string eval loss": rm.EvalMetric(step=1, eval_loss="0.5"),
        "eval step -1": rm.EvalMetric(step=-1, eval_loss=0.5),
    }.items():
        refused("A8", label, "invalid_request", Session(), evals=[point])
    for label, point in {
        "a zero peak": rm.MemoryMetric(device_index=0, peak_memory_bytes=0),
        "device -2": rm.MemoryMetric(device_index=-2, peak_memory_bytes=1),
        "device 64": rm.MemoryMetric(device_index=64, peak_memory_bytes=1),
        "a float peak": rm.MemoryMetric(device_index=0, peak_memory_bytes=1.5),
        "a peak at the bound": rm.MemoryMetric(
            device_index=0, peak_memory_bytes=rm.MAX_MEMORY_BYTES
        ),
    }.items():
        refused("A9", label, "invalid_request", Session(), memory=[point])
    bad_requests: dict[str, dict[str, Any]] = {
        "a dict in place of a train point": {"train": [dict(TRAIN.__dict__)]},
        "a train point as an eval": {"evals": [TRAIN]},
        "an empty holder": {"holder_ref": ""},
        "a holder of 129 characters": {"holder_ref": "h" * 129},
        "epoch 0": {"fencing_epoch": 0},
        "a bool epoch": {"fencing_epoch": True},
        "generation 0": {"publication_generation": 0},
        "a generation above the bound": {"publication_generation": rm.MAX_GENERATION + 1},
        "a string job id": {"job_id": str(JOB)},
        "a string lease id": {"lease_id": str(LEASE)},
        "a string project id": {"project_id": str(PROJECT)},
        "more points than the bound": {"train": [TRAIN] * (rm.MAX_POINTS - 1)},
    }
    for label, over in bad_requests.items():
        refused("A10", label, "invalid_request", Session(), **over)
    check(
        "A11",
        "the bounds that hold: a loss just below the bound, learning rate exactly 1, a baseline eval at step 0, "
        "zero gradient norm, zero tokens, the largest step and generation",
        record(
            Session(),
            train=[
                rm.TrainMetric(
                    step=rm.MAX_STEP,
                    epoch=0.0,
                    loss=rm.MAX_VALUE - 1,
                    learning_rate=1.0,
                    grad_norm=0.0,
                    trainable_tokens=0,
                )
            ],
            evals=[rm.EvalMetric(step=0, eval_loss=0.0)],
            memory=[rm.MemoryMetric(device_index=63, peak_memory_bytes=rm.MAX_MEMORY_BYTES - 1)],
            publication_generation=rm.MAX_GENERATION,
        )
        == 3
        and record(Session(), train=[], evals=[], memory=[], publication_generation=1) == 0,
    )
    check(
        "A11b",
        "a holder of exactly 128 characters is accepted",
        record(Session(), holder_ref="h" * 128) == 3,
    )
    exact = [TRAIN] * (rm.MAX_POINTS - 2)
    check(
        "A11c",
        f"exactly {rm.MAX_POINTS} points are accepted (the bound is inclusive)",
        record(Session(), train=exact, evals=[EVAL], memory=[MEMORY]) == rm.MAX_POINTS,
    )
    check(
        "A12",
        "an integer loss is a number (stored as a float)",
        record(
            Session(), train=[rm.TrainMetric(**{**TRAIN.__dict__, "loss": 2})], evals=[], memory=[]
        )
        == 1,
    )


def part_b_mapping() -> None:
    for code in (
        "lease_not_found",
        "lease_not_active",
        "stale_epoch",
        "not_this_job",
        "stale_generation",
    ):
        orig = _Orig(f"ERROR: training_metrics_{code}\nCONTEXT: PL/pgSQL function", "23514")
        refused(
            "B1",
            f"the guard's training_metrics_{code}",
            code,
            Session(IntegrityError("INSERT", {}, orig)),
        )
    refused(
        "B2",
        "a unique violation (the same point again)",
        "duplicate_point",
        Session(
            IntegrityError(
                "INSERT", {}, _Orig("duplicate key value violates unique constraint", "23505")
            )
        ),
    )
    for label, error in {
        "a CHECK violation with no guard code": IntegrityError(
            "INSERT", {}, _Orig("violates check constraint", "23514")
        ),
        "a lost connection": OperationalError("INSERT", {}, _Orig("server closed the connection")),
    }.items():
        try:
            record(Session(error))
        except rm.RunMetricsError as mapped:
            check("B3", f"{label} propagates untouched (got {mapped.code})", False)
        except type(error):
            check("B3", f"{label} propagates untouched", True)
        else:
            check(
                "B3",
                f"{label} propagates untouched (got no error: a write reported as done)",
                False,
            )
    orig = _Orig("ERROR: training_metrics_stale_epoch", None)
    refused(
        "B4",
        "a guard code on a non-integrity database error",
        "stale_epoch",
        Session(OperationalError("INSERT", {}, orig)),
    )
    check(
        "B5",
        "metrics_for refuses a job id that is not a UUID",
        _raises(lambda: rm.metrics_for(Session(), TenantContext(organization_id=ORG), str(JOB))),
    )


def _raises(action: Any) -> bool:
    try:
        action()
    except rm.RunMetricsError as error:
        return error.code == "invalid_request"
    return False


# --- C: migration 0065, as alembic renders it offline -------------------------------------------
def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check("C0", f"alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


def part_c_migration() -> None:
    up = alembic_sql("upgrade", "0063_case_status_reason_pair:0065_training_run_metrics")
    down = alembic_sql("downgrade", "0065_training_run_metrics:0063_case_status_reason_pair")
    table = "training_run_metrics"
    check(
        "C1",
        "ENABLE and FORCE row-level security",
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in up
        and f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in up,
    )
    tenant = (
        "organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
    )
    check(
        "C2",
        "a tenant policy on USING and WITH CHECK, never allow-all",
        f"CREATE POLICY tenant_isolation ON {table} FOR ALL USING ({tenant}) WITH CHECK ({tenant})"
        in up
        and "using (true)" not in up.lower(),
    )
    check(
        "C3",
        "the application role is granted SELECT and INSERT only",
        f'GRANT SELECT, INSERT ON {table} TO "sovra_app"' in up
        and not re.search(rf"GRANT[^;]*(UPDATE|DELETE|TRUNCATE|ALL)[^;]*ON {table}", up),
    )
    create = re.search(rf"CREATE TABLE {table} \((.*?)\);", up, re.S)
    body = create.group(1) if create else ""
    columns = dict(re.findall(r"^\s+(\w+) ([A-Z][A-Z ]*(?:\(\d+\))?)", body, re.M))
    metric = {
        k: v
        for k, v in columns.items()
        if k
        in (
            "epoch",
            "loss",
            "learning_rate",
            "grad_norm",
            "trainable_tokens",
            "eval_loss",
            "peak_memory_bytes",
            "step",
            "kind",
            "device_index",
            "publication_generation",
        )
    }
    check(
        "C4",
        f"every metric column is a numeric type: no text column can carry a prompt ({metric})",
        len(metric) == 11
        and all(
            t.split()[0].split("(")[0] in ("FLOAT", "INTEGER", "BIGINT", "SMALLINT")
            for t in metric.values()
        ),
    )
    text_columns = sorted(
        k for k, v in columns.items() if v.startswith("VARCHAR") or v.startswith("TEXT")
    )
    check(
        "C5",
        f"the only text column is the holder reference ({text_columns})",
        text_columns == ["holder_ref"],
    )
    check(
        "C6",
        "one point per organization, job, generation, kind, step and device (the primary key)",
        "CONSTRAINT pk_training_run_metrics PRIMARY KEY (organization_id, job_id, publication_generation, kind, step, device_index)"
        in up,
    )
    check(
        "C7",
        "the per-kind CHECK binds each kind to its own columns, bounded (NaN and infinity fail the upper bounds)",
        "ck_training_run_metrics_values" in up
        and "kind = 1 AND step BETWEEN 1 AND 10000000 AND device_index = 0" in up
        and "loss IS NOT NULL AND loss >= 0 AND loss < 1000000" in up
        and "grad_norm IS NOT NULL AND grad_norm >= 0" in up
        and "epoch IS NOT NULL AND epoch >= 0" in up
        and "learning_rate IS NOT NULL AND learning_rate >= 0 AND learning_rate <= 1" in up
        and "trainable_tokens IS NOT NULL AND trainable_tokens >= 0" in up
        and "eval_loss IS NOT NULL AND eval_loss >= 0" in up
        and "peak_memory_bytes IS NOT NULL AND peak_memory_bytes > 0" in up
        and "kind = 2 AND step BETWEEN 0 AND 10000000" in up
        and "kind = 3 AND step = 0 AND device_index BETWEEN -1 AND 63" in up
        and "eval_loss IS NULL AND peak_memory_bytes IS NULL" in up,
    )
    check(
        "C8",
        "the lease foreign key carries the organization",
        "CONSTRAINT fk_training_run_metrics_lease FOREIGN KEY(organization_id, lease_id) REFERENCES compute_device_leases (organization_id, id) ON DELETE RESTRICT"
        in up,
    )
    guard = re.search(
        r"CREATE FUNCTION training_run_metrics_guard\(\).*?LANGUAGE plpgsql", up, re.S
    )
    text = guard.group(0) if guard else ""
    order = [
        text.find(f"RAISE EXCEPTION 'training_metrics_{c}'")
        for c in (
            "lease_not_found",
            "lease_not_active",
            "stale_epoch",
            "not_this_job",
            "stale_generation",
        )
    ]
    check(
        "C9",
        f"the guard's five refusals, in order: lease, state, epoch, job, generation ({order})",
        all(i > 0 for i in order)
        and order[:2] + order[3:] == sorted(order[:2] + order[3:])
        and order[1] < order[2] < order[3],
    )
    check(
        "C10",
        "the guard compares the lease's organization, state, reap, holder and epoch, the heartbeat's project and job, a later generation, and stamps recorded_at",
        "l.organization_id IS DISTINCT FROM NEW.organization_id" in text
        and "l.state IS DISTINCT FROM 'active'" in text
        and "hb.reaped_at IS NOT NULL" in text
        and "hb.lease_id = NEW.lease_id AND hb.expires_at <= now()" in text
        and "hb.job_id = NEW.job_id AND hb.fencing_epoch > NEW.fencing_epoch" in text
        and "l.holder_ref IS DISTINCT FROM NEW.holder_ref OR l.fencing_epoch IS DISTINCT FROM NEW.fencing_epoch"
        in text
        and "hb.project_id = NEW.project_id AND hb.job_id = NEW.job_id" in text
        and "m.publication_generation > NEW.publication_generation" in text
        and "NEW.recorded_at := now()" in text
        and "USING ERRCODE = '23514'" in text,
    )
    check(
        "C11",
        "a BEFORE INSERT trigger runs the guard for every row",
        "CREATE TRIGGER training_run_metrics_guard BEFORE INSERT ON training_run_metrics FOR EACH ROW EXECUTE FUNCTION training_run_metrics_guard()"
        in up,
    )
    check(
        "C12",
        "the downgrade drops policy, grant, trigger, function, indexes and table",
        f"DROP POLICY IF EXISTS tenant_isolation ON {table}" in down
        and f'REVOKE ALL ON {table} FROM "sovra_app"' in down
        and f"DROP TRIGGER IF EXISTS training_run_metrics_guard ON {table}" in down
        and "DROP FUNCTION IF EXISTS training_run_metrics_guard()" in down
        and f"DROP TABLE {table}" in down,
    )


# --- D: through `training-job run` --------------------------------------------------------------
def _run(store: Any) -> tuple[int, dict[str, Any], Path, str]:
    record_dir = t3.scratch("rec")
    _comp, job, digest = p4.compiled()
    first = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    code, result = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(first, job / "output", record_dir)
    )
    return code, result, job, digest


def _logged(job: Path) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """The published final checkpoint's own log_history, read independently of the receipt."""
    import json

    history = json.loads((job / "output" / "checkpoint-8" / "trainer_state.json").read_text())[
        "log_history"
    ]
    train = [
        (h["step"], h["epoch"], h["loss"], h["learning_rate"], h["grad_norm"])
        for h in history
        if "loss" in h
    ]
    evals = [(h["step"], h["eval_loss"]) for h in history if "eval_loss" in h]
    return train, evals


def part_d_wiring() -> None:
    store = p4.Store()
    code, result, job, digest = _run(store)
    receipt = result.get("receipt", {})
    check(
        "D1",
        f"a COMPLETED run prints metrics RECORDED for generation 1 ({result.get('metrics')})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and result.get("metrics", {}).get("status") == "RECORDED"
        and result.get("metrics", {}).get("publication_generation") == 1,
    )
    written = getattr(store, "metrics_written", [])
    check(
        "D2",
        f"every write is under the run's lease and one attempt; the last one ends it ({len(written)})",
        bool(written)
        and all(w[0] == LEASE for w in written)
        and len({w[1].get("attempt_id") for w in written}) == 1
        and isinstance(written[0][1].get("attempt_id"), uuid.UUID)
        and written[-1][1].get("end_step") == receipt.get("global_step")
        and all(w[1].get("end_step") is None for w in written[:-1]),
    )
    args = dict(written[-1][1]) if written else {}
    args["train"] = [t for w in written for t in w[1]["train"]]
    args["evals"] = [e for w in written for e in w[1]["evals"]]
    args["memory"] = [m for w in written for m in w[1]["memory"]]
    check(
        "D3",
        "the write is bound to this project, job, the lease's holder and fencing epoch, and the publication's generation",
        (
            args.get("project_id"),
            args.get("job_id"),
            args.get("holder_ref"),
            args.get("fencing_epoch"),
            args.get("publication_generation"),
        )
        == (
            PROJECT,
            JOB,
            p4.HOLDER,
            store.facts.fencing_epoch,
            receipt.get("publication_generation"),
        ),
    )
    logged_train, logged_evals = _logged(job)
    train = args.get("train", [])
    check(
        "D4",
        f"the train points are the trainer's own logged steps 1..{receipt.get('global_step')}, numbers only ({len(train)})",
        len(train) == receipt.get("global_step")
        and [t[:5] for t in train] == [(s, e, loss, lr, g) for s, e, loss, lr, g in logged_train]
        and all(type(v) in (int, float) for t in train for v in t)
        and [t[0] for t in train] == list(range(1, len(train) + 1)),
    )
    check(
        "D5",
        f"the eval points are the logged evaluations ({args.get('evals')})",
        [tuple(e) for e in args.get("evals", [])] == logged_evals,
    )
    memory = args.get("memory", [])
    check(
        "D6",
        f"one CPU memory point (device -1) with a positive peak ({memory})",
        len(memory) == 1 and memory[0][0] == -1 and type(memory[0][1]) is int and memory[0][1] > 0,
    )
    check(
        "D7",
        "the printed points are the stored ones, with the end row",
        result.get("metrics", {}).get("points")
        == len(train) + len(args.get("evals", [])) + len(memory) + 1,
    )
    for code_name in ("stale_epoch", "lease_not_active", "stale_generation", "not_this_job"):
        refusing = p4.Store()
        refusing.refuse_metrics = code_name
        exit_code, refused_result, _job, _digest = _run(refusing)
        same = {k: v for k, v in refused_result.items() if k != "metrics"}
        check(
            "D8",
            f"a {code_name} refusal: metrics REFUSED metrics_{code_name}; status COMPLETED, exit 0 and "
            f"a full receipt as without it ({refused_result.get('metrics')})",
            exit_code == cli.EXIT_SUPPORTED
            and refused_result.get("metrics", {}).get("status") == "REFUSED"
            and refused_result.get("metrics", {}).get("code") == f"metrics_{code_name}"
            and same.get("status") == "COMPLETED"
            and set(same.get("receipt", {})) == set(receipt)
            and same.get("receipt", {}).get("global_step") == receipt.get("global_step")
            # FTF-0715-P3: a COMPLETED run also reports its registered adapter version.
            and set(same) == {"status", "receipt", "version"},
        )

    class Faulty(p4.Store):
        def record_run_metrics(self, lease_id: uuid.UUID, **written: Any) -> int:
            raise OperationalError("INSERT", {}, _Orig("server closed the connection"))

    class Broken(p4.Store):
        def record_run_metrics(self, lease_id: uuid.UUID, **written: Any) -> int:
            raise TypeError("a defect in the worker, not the store")

    exit_code, broken, _job, _digest = _run(Broken())
    check(
        "D9b",
        f"a defect that is not a store fault: metrics FAILED metrics_internal_error, never labelled a store outage; the run still COMPLETED ({broken.get('metrics')})",
        exit_code == cli.EXIT_SUPPORTED
        and broken.get("status") == "COMPLETED"
        and broken.get("metrics", {}).get("status") == "FAILED"
        and broken.get("metrics", {}).get("code") == "metrics_internal_error",
    )

    exit_code, faulty, _job, _digest = _run(Faulty())
    check(
        "D9",
        f"a store fault: metrics FAILED metrics_store_unavailable, the run still COMPLETED ({faulty.get('metrics')})",
        exit_code == cli.EXIT_SUPPORTED
        and faulty.get("status") == "COMPLETED"
        and faulty.get("metrics", {}).get("status") == "FAILED"
        and faulty.get("metrics", {}).get("code") == "metrics_store_unavailable",
    )

    # Killed right after checkpoint 4, then resumed: generation 2 is written, as its own write.
    first_attempt = store.metrics_written[0][1].get("attempt_id")
    before = len(store.metrics_written)
    out = job / "output"
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    full = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    exit_code, resumed = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(full, out, t3.scratch("rec"))
    )
    written = getattr(store, "metrics_written", [])
    resumed_writes = written[before:]
    check(
        "D10",
        f"the resume writes generation 2 as its own attempt, ended ({resumed.get('metrics')})",
        exit_code == cli.EXIT_SUPPORTED
        and resumed.get("receipt", {}).get("resumed_from_step") == 4
        and bool(resumed_writes)
        and all(w[1].get("publication_generation") == 2 for w in resumed_writes)
        and len({w[1].get("attempt_id") for w in resumed_writes}) == 1
        and resumed_writes[0][1].get("attempt_id") != first_attempt
        and resumed_writes[-1][1].get("end_step") == resumed.get("receipt", {}).get("global_step")
        and resumed.get("metrics", {}).get("publication_generation") == 2,
    )
    count = len(written)
    exit_code, again = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(full, out, t3.scratch("rec"))
    )
    check(
        "D11",
        f"ALREADY_PUBLISHED writes nothing and prints no metrics ({again})",
        again.get("status") == "ALREADY_PUBLISHED"
        and "metrics" not in again
        and len(store.metrics_written) == count,
    )
    blocked_store = p4.Store()
    exit_code, blocked = p4.run_command(job, "0" * 64, store=blocked_store, interpreter="")
    check(
        "D12",
        f"a BLOCKED run writes nothing and prints no metrics ({blocked.get('code')})",
        blocked.get("status") == "BLOCKED"
        and "metrics" not in blocked
        and not hasattr(blocked_store, "metrics_written"),
    )


# --- E: the device mapping ----------------------------------------------------------------------
def part_e_devices() -> None:
    def receipt(device: str, gpus: tuple[int, ...], peaks: tuple[int, ...]) -> Any:
        return SimpleNamespace(
            metrics=(),
            eval_metrics=(),
            gpu_indices=gpus,
            preflight_memory=SimpleNamespace(device=device, peak_bytes=peaks),
        )

    _t, _e, memory = tj._metric_points(receipt("cuda", (2, 5), (100, 200)))
    check(
        "E1",
        f"cuda: each qualified GPU's own index and peak, in order ({memory})",
        memory == [(2, 100), (5, 200)],
    )
    _t, _e, memory = tj._metric_points(receipt("cpu", (), (300,)))
    check("E2", f"cpu: the child's peak on device -1 ({memory})", memory == [(-1, 300)])
    try:
        tj._metric_points(receipt("cuda", (2,), (100, 200)))
    except ValueError:
        check(
            "E3",
            "cuda: a peak count that is not the GPU count is refused, never paired loosely",
            True,
        )
    else:
        check(
            "E3",
            "cuda: a peak count that is not the GPU count is refused, never paired loosely",
            False,
        )
    check(
        "E4",
        "the worker's CPU device index is the store's",
        tj.CPU_DEVICE_INDEX == rm.CPU_DEVICE_INDEX,
    )
    for spelling in ("CUDA", " cuda", "gpu", "CPU"):
        try:
            tj._metric_points(receipt(spelling, (0,), (100,)))
        except ValueError:
            check("E5", f"a device spelled {spelling!r} is refused, never guessed", True)
        else:
            check("E5", f"a device spelled {spelling!r} is refused, never guessed", False)


# --- F: the reader and the worker binding --------------------------------------------------------
def part_f_reader_and_binding() -> None:
    from sqlalchemy.dialects import postgresql
    from workers.training import heartbeat_binding as hb
    from workers.training import worker_heartbeat as wh

    seen: list[Any] = []
    stored_row = rm.RunMetricsRow(
        organization_id=ORG, project_id=PROJECT, job_id=JOB, publication_generation=2,
        attempt_id=ATTEMPT, recorded_at=RECORDED_AT, kind=rm.KIND_TRAIN, step=3, device_index=0, lease_id=LEASE, holder_ref="holder-1",
        fencing_epoch=9, epoch=0.5, loss=1.5, learning_rate=0.01, grad_norm=2.0,
        trainable_tokens=30, eval_loss=None, peak_memory_bytes=None,
    )  # fmt: skip

    def scoped(session: Any, organization_id: uuid.UUID, statement: Any) -> Any:
        seen.append((organization_id, statement))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [stored_row]))

    real_scoped = rm.execute_tenant_scoped
    rm.execute_tenant_scoped = scoped
    try:
        found = rm.metrics_for(Session(), TenantContext(organization_id=ORG), JOB)
    finally:
        rm.execute_tenant_scoped = real_scoped
    compiled = seen[0][1].compile(dialect=postgresql.dialect()) if seen else None
    sql = str(compiled) if compiled is not None else ""
    params = dict(compiled.params) if compiled is not None else {}
    check(
        "F1",
        f"metrics_for reads this organization's rows of this job only ({params})",
        seen[0][0] == ORG
        and "training_run_metrics.organization_id = %(organization_id_1)s" in sql
        and "training_run_metrics.job_id = %(job_id_1)s" in sql
        and params.get("organization_id_1") == ORG
        and params.get("job_id_1") == JOB,
    )
    check(
        "F2",
        "...ordered by generation, kind, step and device",
        "ORDER BY training_run_metrics.publication_generation, training_run_metrics.attempt_id, "
        "training_run_metrics.kind, "
        "training_run_metrics.step, training_run_metrics.device_index" in sql,
    )
    check(
        "F3",
        f"...and returns the stored numbers as they are ({found})",
        found
        == [
            rm.StoredMetric(
                publication_generation=2,
                attempt_id=ATTEMPT,
                recorded_at=RECORDED_AT,
                kind=rm.KIND_TRAIN,
                step=3,
                device_index=0,
                fencing_epoch=9,
                epoch=0.5,
                loss=1.5,
                learning_rate=0.01,
                grad_norm=2.0,
                trainable_tokens=30,
                eval_loss=None,
                peak_memory_bytes=None,
            )
        ],  # fmt: skip
    )

    calls: list[dict[str, Any]] = []
    answer: list[Any] = [17]

    def fake_record(session: Any, context: Any, **kwargs: Any) -> int:
        calls.append({"context": context, **kwargs})
        if isinstance(answer[0], BaseException):
            raise answer[0]
        return int(answer[0])

    @contextlib.contextmanager
    def fake_session(factory: Any, context: Any) -> Any:
        yield Session()

    store = hb.SqlHeartbeatStore.__new__(hb.SqlHeartbeatStore)
    store._session_factory = None
    store._context = TenantContext(organization_id=ORG)
    store._actor = ACTOR
    real = (hb.record_run_metrics, hb.tenant_scoped_session_for)
    hb.record_run_metrics, hb.tenant_scoped_session_for = fake_record, fake_session
    try:
        written = store.record_run_metrics(
            LEASE, project_id=PROJECT, job_id=JOB, holder_ref="holder-1", fencing_epoch=7,
            publication_generation=3, attempt_id=ATTEMPT, train=[(1, 0.5, 2.5, 0.001, 1.25, 40)],
            evals=[(0, 2.75)], memory=[(-1, 99)], end_step=12,
        )  # fmt: skip
        args = calls[0] if calls else {}
        check(
            "F4",
            f"the binding returns the store's count and passes every identity through ({written})",
            written == 17
            and args.get("context") == TenantContext(organization_id=ORG)
            and (args.get("project_id"), args.get("job_id"), args.get("lease_id"))
            == (PROJECT, JOB, LEASE)
            and (
                args.get("holder_ref"),
                args.get("fencing_epoch"),
                args.get("publication_generation"),
            )
            == ("holder-1", 7, 3)
            and (args.get("attempt_id"), args.get("end_step")) == (ATTEMPT, 12)
            and args.get("actor") == ACTOR,
        )
        check(
            "F5",
            "...as the store's own point types, field for field",
            args.get("train") == [TRAIN]
            and args.get("evals") == [rm.EvalMetric(step=0, eval_loss=2.75)]
            and args.get("memory") == [rm.MemoryMetric(device_index=-1, peak_memory_bytes=99)],
        )
        answer[0] = rm.RunMetricsError("stale_epoch")
        try:
            store.record_run_metrics(
                LEASE, project_id=PROJECT, job_id=JOB, holder_ref="holder-1", fencing_epoch=7,
                publication_generation=3, attempt_id=ATTEMPT, train=[], evals=[], memory=[],
            )  # fmt: skip
        except wh.HeartbeatRefused as refused:
            check(
                "F6",
                f"a store refusal is HeartbeatRefused with its code ({refused.code})",
                refused.code == "stale_epoch",
            )
        else:
            check("F6", "a store refusal is HeartbeatRefused with its code (got none)", False)
    finally:
        hb.record_run_metrics, hb.tenant_scoped_session_for = real


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Cheapest first: under the mutation gate the first failed check ends the run.
    part_e_devices()
    part_f_reader_and_binding()
    part_a_validation()
    part_b_mapping()
    part_d_wiring()
    part_c_migration()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} numeric metric reporting: all checks passed")


if __name__ == "__main__":
    main()
