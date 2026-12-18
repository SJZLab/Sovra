#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,assignment,attr-defined,union-attr,index"
"""FTF-0711-P3: the training run metrics read route (`apps/api/app/training/run_metrics_routes.py`,
`apps/api/app/training/run_metrics_view.py`, `07-interface.yaml`). No database: the real
PostgreSQL half -- the real app, real sessions and memberships, row-level security, a real run's
metrics and real actual-cost ledger rows -- is tests/integration/test_ftf_0711_p3_route.py.

  - A the route: every member role reads; no session is 401, another organization's member 403;
    the only query parameter is `generation` (canonical decimal 1..1000000) -- repeated, unknown or
    malformed is 400 `invalid_body` and nothing is read; the view's refusals map to their status
    (`not_found` 404, `too_many_points` / `too_many_leases` 422, `invalid_request` 400) and a tenant
    context refusal is the same 404; one content-free event per answer (ids and counts only);
  - B the view over a recording query executor: a missing project, and a job with no metrics and no
    lease, are `not_found`; every query is scoped to the organization, the project and the job; per
    generation the latest attempt, `completed` only with its end row, its numbers in order, the
    other attempts listed; the cost is each lease's LATEST ledger row as recorded, a lease with no
    row `unreconciled` (never zero), totals per currency over the leases that have a row, `settled`
    only when every lease is settled; the bounds refuse, never truncate;
  - C the contract: `07-interface.yaml` declares exactly the router's one operation with its path
    and query parameters, and `TrainingRunMetrics` in `07-domain.schema.json` accepts the view's
    answer and refuses a text value where a number belongs;
  - D the wiring: `app.main` mounts the router with the application's session factory and auth.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import jsonschema  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.training import run_metrics_routes as routes  # noqa: E402
from app.training import run_metrics_store as rm  # noqa: E402
from app.training import run_metrics_view as view  # noqa: E402

CID = "FTF-0711-P3"
FAILURES: list[str] = []
ORG = uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111")
OTHER_ORG = uuid.UUID("cccccccc-3333-4333-8333-333333333333")
PROJECT = uuid.UUID("bbbbbbbb-2222-4222-8222-222222222222")
JOB = uuid.UUID("33333333-3333-4333-8333-333333333333")
LEASE_A = uuid.UUID("44444444-4444-4444-8444-444444444441")
LEASE_B = uuid.UUID("44444444-4444-4444-8444-444444444442")
LEASE_C = uuid.UUID("44444444-4444-4444-8444-444444444443")
ATTEMPT_OLD = uuid.UUID("55555555-5555-4555-8555-555555555551")
ATTEMPT_NEW = uuid.UUID("55555555-5555-4555-8555-555555555552")
PATH = f"/api/v1/organizations/{ORG}/projects/{PROJECT}/training/runs/{JOB}/metrics"
OPENAPI = ROOT / "packages" / "contracts" / "openapi" / "07-interface.yaml"
SCHEMA = ROOT / "packages" / "contracts" / "jsonschema" / "07-domain.schema.json"
T0 = datetime(2026, 12, 16, tzinfo=UTC)


def check(label: str, description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {label} {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# --- A: the route -------------------------------------------------------------------------------
class Harness:
    def __init__(self) -> None:
        self.role: Role | None = Role.VIEWER if hasattr(Role, "VIEWER") else next(iter(Role))
        self.authenticated = True
        self.calls: list[dict[str, Any]] = []
        self.answer: Any = {
            "job_id": str(JOB),
            "project_id": str(PROJECT),
            "generations": [],
            "cost": {"leases": [], "unreconciled_leases": []},
        }

    def client(self) -> TestClient:
        principal = AuthenticatedPrincipal(issuer="https://idp.example", subject="user-0711")

        def resolver(request: Any) -> Any:
            return principal if self.authenticated else None

        def lookup(issuer: str, subject: str, org: uuid.UUID) -> Role | None:
            return self.role if org == ORG else None

        app = FastAPI()
        app.include_router(
            routes.build_run_metrics_router(
                lambda: cast("Session", None), principal_resolver=resolver, role_lookup=lookup
            )
        )
        return TestClient(app)

    def read(
        self,
        session: Any,
        context: TenantContext,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        *,
        generation: int | None,
    ) -> Any:
        self.calls.append(
            {
                "context": context,
                "project_id": project_id,
                "job_id": job_id,
                "generation": generation,
            }
        )
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def part_a_route() -> None:
    harness = Harness()

    @contextlib.contextmanager
    def no_session(factory: Any, context: Any) -> Any:
        yield None

    real = (routes.read_run_metrics, routes.tenant_scoped_session_for)
    routes.read_run_metrics, routes.tenant_scoped_session_for = harness.read, no_session
    try:
        client = harness.client()
        for role in Role:
            harness.role = role
            got = client.get(PATH)
            check(
                "A1",
                f"{role.value} reads: 200 with the view's answer ({got.status_code})",
                got.status_code == 200 and got.json() == harness.answer,
            )
        call = harness.calls[-1]
        check(
            "A2",
            "the view is asked for this organization's context, the path's project and job, no generation",
            call["context"].organization_id == ORG
            and (call["project_id"], call["job_id"], call["generation"]) == (PROJECT, JOB, None),
        )
        harness.authenticated = False
        before = len(harness.calls)
        got = client.get(PATH)
        check(
            "A3",
            f"no session: 401, nothing read ({got.status_code})",
            got.status_code == 401 and len(harness.calls) == before,
        )
        harness.authenticated = True
        other = PATH.replace(str(ORG), str(OTHER_ORG))
        got = client.get(other)
        check(
            "A4",
            f"another organization's path for this member: 403, nothing read ({got.status_code} {got.json()})",
            got.status_code == 403 and len(harness.calls) == before,
        )
        for raw, expected in (("1", 1), ("1000000", 1000000), ("42", 42)):
            got = client.get(PATH, params={"generation": raw})
            check(
                "A5",
                f"generation={raw!r}: 200, the view gets {expected}",
                got.status_code == 200 and harness.calls[-1]["generation"] == expected,
            )
        for query in (
            "generation=0",
            "generation=01",
            "generation=-1",
            "generation=1000001",
            "generation=1.0",
            "generation=%201",
            "generation=x",
            "generation=",
            "generation=1&generation=1",
            "limit=5",
            "generation=1&x=2",
            "generation=%EF%BC%91",
        ):
            before = len(harness.calls)
            got = client.get(f"{PATH}?{query}")
            check(
                "A6",
                f"?{query}: 400 invalid_body, nothing read ({got.status_code} {got.text})",
                got.status_code == 400
                and got.json() == {"detail": "invalid_body"}
                and len(harness.calls) == before,
            )
        for code, status in (
            ("not_found", 404),
            ("too_many_points", 422),
            ("too_many_leases", 422),
            ("invalid_request", 400),
        ):
            harness.answer = view.RunMetricsViewError(code)
            got = client.get(PATH)
            check(
                "A7",
                f"the view's {code}: {status} {code} ({got.status_code} {got.text})",
                got.status_code == status and got.json() == {"detail": code},
            )
        harness.answer = TenantContextError("tenant mismatch")
        got = client.get(PATH)
        check(
            "A8",
            f"a tenant context refusal is the same 404 not_found ({got.status_code} {got.text})",
            got.status_code == 404 and got.json() == {"detail": "not_found"},
        )
        for bad in ("not-a-uuid", "33333333333343338333333333333333x"):
            got = client.get(PATH.replace(str(JOB), bad))
            check(
                "A9",
                f"a job id that is not a UUID ({bad}) is refused before anything is read ({got.status_code})",
                got.status_code in (404, 422) and got.status_code != 200,
            )
        harness.answer = {
            "job_id": str(JOB), "project_id": str(PROJECT),
            "generations": [{"train": [{"loss": 0.123456789}] * 3, "eval": [{"eval_loss": 9.87}], "preflight_memory": [{"peak_memory_bytes": 5}]}],
            "cost": {"leases": [{"accrued_cost": "77.7777"}], "unreconciled_leases": ["x"]},
        }  # fmt: skip
        records: list[logging.LogRecord] = []

        class Keep(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Keep()
        log = logging.getLogger("sovra.training.run_metrics")
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        try:
            client.get(PATH)
        finally:
            log.removeHandler(handler)
        record = records[-1] if records else None
        text = json.dumps(record.__dict__, default=str) if record else ""
        check(
            "A10",
            f"one event with ids and counts only, never a metric value or an amount ({getattr(record, 'points', None)}, {getattr(record, 'leases', None)})",
            record is not None
            and (record.event, record.organization_id, record.project_id, record.job_id)
            == ("training.run_metrics", str(ORG), str(PROJECT), str(JOB))
            and (record.generations, record.points, record.leases) == (1, 5, 2)
            and "0.123456789" not in text
            and "77.7777" not in text
            and "9.87" not in text,
        )
    finally:
        routes.read_run_metrics, routes.tenant_scoped_session_for = real


# --- B: the view over a recording executor ------------------------------------------------------
class Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> Any:
        return SimpleNamespace(
            all=lambda: list(self._rows), first=lambda: self._rows[0] if self._rows else None
        )


class Database:
    """Answers each statement the view sends from in-memory rows, by its table and shape, and
    records the statement's compiled SQL and parameters."""

    def __init__(self) -> None:
        self.project = True
        self.points: list[Any] = []
        self.heartbeat_leases: list[uuid.UUID] = []
        self.ledger: dict[uuid.UUID, list[Any]] = {}
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def execute(self, session: Any, organization_id: uuid.UUID, statement: Any) -> Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql, params = str(compiled), dict(compiled.params)
        self.sent.append((sql, params))
        if "FROM projects" in sql:
            return Result([(PROJECT,)] if self.project else [])
        if sql.startswith("SELECT compute_lease_heartbeats.lease_id"):
            return Result([(lease,) for lease in self.heartbeat_leases])
        if sql.startswith("SELECT DISTINCT training_run_metrics.lease_id"):
            return Result(sorted({(p.lease_id,) for p in self.points}, key=str))
        if sql.startswith("SELECT DISTINCT compute_cost_ledger.lease_id"):
            return Result([(lease,) for lease, rows in self.ledger.items() if rows])
        if "FROM training_run_metrics" in sql:
            limit = params.get("param_1")
            return Result(self.points[: limit if limit else None])
        if "FROM compute_cost_ledger" in sql:
            lease = params.get("lease_id_1")
            rows = sorted(
                (
                    r
                    for r in self.ledger.get(lease, [])
                    # A filter the statement does not carry filters nothing, as in SQL.
                    if params.get("job_id_1", r.job_id) == r.job_id
                    and params.get("project_id_1", r.project_id) == r.project_id
                ),
                key=lambda r: -r.seq,
            )
            return Result(rows[:1])
        raise AssertionError(f"unexpected statement: {sql}")


def point(
    attempt: uuid.UUID,
    fence: int,
    kind: int,
    step: int,
    at: int,
    *,
    lease: uuid.UUID = LEASE_A,
    generation: int = 1,
    device: int = 0,
    **values: Any,
) -> Any:
    fields = dict(
        epoch=None,
        loss=None,
        learning_rate=None,
        grad_norm=None,
        trainable_tokens=None,
        eval_loss=None,
        peak_memory_bytes=None,
    )
    fields.update(values)
    return rm.RunMetricsRow(
        organization_id=ORG, project_id=PROJECT, job_id=JOB, publication_generation=generation,
        attempt_id=attempt, kind=kind, step=step, device_index=device, lease_id=lease,
        holder_ref="holder-1", fencing_epoch=fence, recorded_at=T0 + timedelta(seconds=at), **fields,
    )  # fmt: skip


def ledger(
    seq: int,
    status: str,
    currency: str | None,
    accrued: str,
    outstanding: str,
    settled: str | None = None,
    reasons: tuple[str, ...] = (),
    job: str | None = None,
) -> Any:
    return SimpleNamespace(
        job_id=job or str(JOB), project_id=PROJECT,
        seq=seq, status=status, currency=currency, accrued_cost=Decimal(accrued),
        settled_cost=None if settled is None else Decimal(settled), outstanding=Decimal(outstanding),
        pending_reasons=list(reasons), recorded_at=T0 + timedelta(minutes=seq),
    )  # fmt: skip


def run_view(db: Database, **over: Any) -> tuple[Any, str | None]:
    real = view.execute_tenant_scoped
    view.execute_tenant_scoped = db.execute
    try:
        kwargs: dict[str, Any] = {"generation": None}
        kwargs.update(over)
        project = kwargs.pop("project_id", PROJECT)
        job = kwargs.pop("job_id", JOB)
        return view.read_run_metrics(
            None, TenantContext(organization_id=ORG), project, job, **kwargs
        ), None
    except view.RunMetricsViewError as error:
        return None, error.code
    finally:
        view.execute_tenant_scoped = real


def series() -> list[Any]:
    return [
        point(
            ATTEMPT_OLD,
            5,
            rm.KIND_TRAIN,
            1,
            1,
            lease=LEASE_B,
            epoch=0.5,
            loss=3.0,
            learning_rate=0.001,
            grad_norm=1.0,
            trainable_tokens=10,
        ),
        point(
            ATTEMPT_NEW,
            6,
            rm.KIND_TRAIN,
            1,
            10,
            epoch=0.5,
            loss=2.5,
            learning_rate=0.001,
            grad_norm=1.25,
            trainable_tokens=40,
        ),
        point(
            ATTEMPT_NEW,
            6,
            rm.KIND_TRAIN,
            2,
            11,
            epoch=0.5,
            loss=2.25,
            learning_rate=0.0005,
            grad_norm=0.75,
            trainable_tokens=80,
        ),
        point(ATTEMPT_NEW, 6, rm.KIND_EVAL, 0, 12, eval_loss=2.75),
        point(ATTEMPT_NEW, 6, rm.KIND_PREFLIGHT_MEMORY, 0, 13, device=-1, peak_memory_bytes=1234),
        point(ATTEMPT_NEW, 6, rm.KIND_END, 2, 14),
    ]


def part_b_view() -> None:
    db = Database()
    db.project = False
    body, code = run_view(db)
    check(
        "B1",
        f"a project that is not this organization's: not_found, nothing else read ({code}, {len(db.sent)} statements)",
        code == "not_found" and len(db.sent) == 1,
    )
    db = Database()
    body, code = run_view(db)
    check("B2", f"a job with no metrics and no lease: not_found ({code})", code == "not_found")
    db = Database()
    db.points = series()
    db.heartbeat_leases = [LEASE_A, LEASE_C]
    db.ledger = {
        LEASE_A: [
            ledger(1, "PENDING", "USD", "1.0000", "1.0000", reasons=("bill_pending",)),
            ledger(2, "SETTLED", "USD", "1.2345", "0.0000", settled="1.2345"),
        ],
        LEASE_C: [ledger(3, "PENDING", "EUR", "2.5000", "2.5000", reasons=("bill_pending",))],
    }
    body, code = run_view(db)
    check("B3", f"the run's answer ({code})", code is None and body is not None)
    gens = body["generations"] if body else []
    gen = gens[0] if gens else {}
    check(
        "B4",
        f"generation 1's attempt is the latest (larger epoch), COMPLETED at its end step; the older attempt is listed as partial ({gen.get('attempt_id')}, {gen.get('completed')}, {gen.get('other_attempts')})",
        len(gens) == 1
        and gen["attempt_id"] == str(ATTEMPT_NEW)
        and gen["completed"] is True
        and gen["end_step"] == 2
        and gen["other_attempts"] == [str(ATTEMPT_OLD)],
    )
    check(
        "B5",
        "its numbers, in step order, and nothing of the older attempt or the end row",
        gen.get("train")
        == [
            {
                "step": 1,
                "epoch": 0.5,
                "loss": 2.5,
                "learning_rate": 0.001,
                "grad_norm": 1.25,
                "trainable_tokens": 40,
            },
            {
                "step": 2,
                "epoch": 0.5,
                "loss": 2.25,
                "learning_rate": 0.0005,
                "grad_norm": 0.75,
                "trainable_tokens": 80,
            },
        ]
        and gen.get("eval") == [{"step": 0, "eval_loss": 2.75}]
        and gen.get("preflight_memory") == [{"device_index": -1, "peak_memory_bytes": 1234}],
    )
    cost = body["cost"] if body else {}
    leases = {e["lease_id"]: e for e in cost.get("leases", [])}
    check(
        "B6",
        f"each lease's LATEST ledger row as recorded (amounts as decimal strings) ({leases.get(str(LEASE_A))})",
        leases.get(str(LEASE_A))
        == {
            "lease_id": str(LEASE_A),
            "status": "SETTLED",
            "currency": "USD",
            "accrued_cost": "1.2345",
            "settled_cost": "1.2345",
            "outstanding": "0.0000",
            "pending_reasons": [],
            "recorded_at": (T0 + timedelta(minutes=2)).isoformat(),
        }
        and leases.get(str(LEASE_C), {}).get("status") == "PENDING"
        and leases.get(str(LEASE_C), {}).get("pending_reasons") == ["bill_pending"],
    )
    check(
        "B7",
        f"the lease with no ledger row (the older attempt's) is unreconciled, never zero; not settled ({cost.get('unreconciled_leases')}, {cost.get('settled')})",
        cost.get("unreconciled_leases") == [str(LEASE_B)]
        and str(LEASE_B) not in leases
        and cost.get("settled") is False
        and cost.get("source") == "compute_cost_ledger",
    )
    check(
        "B8",
        f"totals per currency over the leases with a row ({cost.get('totals')})",
        cost.get("totals")
        == [
            {"currency": "EUR", "accrued_cost": "2.5000", "outstanding": "2.5000"},
            {"currency": "USD", "accrued_cost": "1.2345", "outstanding": "0.0000"},
        ],
    )
    sql_points = [
        (s, p) for s, p in db.sent if "FROM training_run_metrics" in s and "DISTINCT" not in s
    ]
    check(
        "B9",
        "the points query is scoped to the organization, the project and the job, ordered, and bounded",
        len(sql_points) == 1
        and all(
            f"training_run_metrics.{c} = %({c}_1)s" in sql_points[0][0]
            for c in ("organization_id", "project_id", "job_id")
        )
        and (
            sql_points[0][1]["organization_id_1"],
            sql_points[0][1]["project_id_1"],
            sql_points[0][1]["job_id_1"],
        )
        == (ORG, PROJECT, JOB)
        and "ORDER BY training_run_metrics.publication_generation, training_run_metrics.attempt_id, training_run_metrics.kind, training_run_metrics.step, training_run_metrics.device_index"
        in sql_points[0][0]
        and sql_points[0][1].get("param_1") == view.MAX_POINTS + 1,
    )
    heartbeat = [
        (s, p) for s, p in db.sent if s.startswith("SELECT compute_lease_heartbeats.lease_id")
    ]
    metric_leases = [
        (s, p) for s, p in db.sent if s.startswith("SELECT DISTINCT training_run_metrics.lease_id")
    ]
    ledger_leases = [
        (s, p) for s, p in db.sent if s.startswith("SELECT DISTINCT compute_cost_ledger.lease_id")
    ]
    check(
        "B10",
        "every lease query is scoped to the organization, the project and the job (the ledger's job id as text)",
        len(heartbeat) == len(metric_leases) == len(ledger_leases) == 1
        and (
            heartbeat[0][1]["organization_id_1"],
            heartbeat[0][1]["project_id_1"],
            heartbeat[0][1]["job_id_1"],
        )
        == (ORG, PROJECT, JOB)
        and (
            metric_leases[0][1]["organization_id_1"],
            metric_leases[0][1]["project_id_1"],
            metric_leases[0][1]["job_id_1"],
        )
        == (ORG, PROJECT, JOB)
        and (
            ledger_leases[0][1]["organization_id_1"],
            ledger_leases[0][1]["project_id_1"],
            ledger_leases[0][1]["job_id_1"],
        )
        == (ORG, PROJECT, str(JOB)),
    )
    latest = [(s, p) for s, p in db.sent if "FROM compute_cost_ledger" in s and "DISTINCT" not in s]
    check(
        "B11",
        "each lease's cost is its latest row only: this organization's, that lease's, newest first, one row",
        len(latest) == 3
        and all(
            "ORDER BY compute_cost_ledger.seq DESC" in s
            and p.get("organization_id_1") == ORG
            and p.get("param_1") == 1
            for s, p in latest
        )
        and sorted(p["lease_id_1"] for _s, p in latest) == sorted([LEASE_A, LEASE_B, LEASE_C]),
    )
    project = [(s, p) for s, p in db.sent if "FROM projects" in s]
    check(
        "B12",
        "the project is looked up in this organization",
        len(project) == 1
        and (project[0][1]["organization_id_1"], project[0][1]["id_1"]) == (ORG, PROJECT),
    )
    # settled only when every lease has a SETTLED latest row
    db2 = Database()
    db2.points = [p for p in series() if p.attempt_id == ATTEMPT_NEW]
    db2.ledger = {LEASE_A: [ledger(1, "SETTLED", "USD", "3.0000", "0.0000", settled="3.0000")]}
    body2, _code = run_view(db2)
    check(
        "B13",
        f"every lease settled: settled true ({body2['cost'] if body2 else None})",
        body2 is not None
        and body2["cost"]["settled"] is True
        and body2["cost"]["unreconciled_leases"] == [],
    )
    db2.ledger = {}
    body3, _code = run_view(db2)
    check(
        "B14",
        f"no ledger row at all: not settled, no totals, the lease unreconciled ({body3['cost'] if body3 else None})",
        body3 is not None
        and body3["cost"]["settled"] is False
        and body3["cost"]["totals"] == []
        and body3["cost"]["unreconciled_leases"] == [str(LEASE_A)],
    )
    db2.ledger = {LEASE_A: [ledger(1, "PENDING", None, "0", "0", reasons=("rate_missing",))]}
    body4, _code = run_view(db2)
    check(
        "B15",
        f"a row with no currency is listed but in no total ({body4['cost'] if body4 else None})",
        body4 is not None
        and body4["cost"]["totals"] == []
        and body4["cost"]["leases"][0]["currency"] is None,
    )
    # a run known only by its lease (no metrics yet): an answer with no generations
    db3 = Database()
    db3.heartbeat_leases = [LEASE_A]
    body5, code = run_view(db3)
    check(
        "B16",
        f"a run known only by its lease's heartbeat: no generations, its lease unreconciled ({code})",
        body5 is not None
        and body5["generations"] == []
        and body5["cost"]["unreconciled_leases"] == [str(LEASE_A)],
    )
    db4 = Database()
    db4.ledger = {LEASE_C: [ledger(1, "PENDING", "USD", "1", "1")]}
    body6, code = run_view(db4)
    check(
        "B17",
        f"a run known only by its ledger rows is an answer too ({code})",
        body6 is not None and body6["cost"]["leases"][0]["lease_id"] == str(LEASE_C),
    )
    # generation filter
    db5 = Database()
    db5.points = series()
    body7, code = run_view(db5, generation=1)
    filtered = [
        (s, p) for s, p in db5.sent if "FROM training_run_metrics" in s and "DISTINCT" not in s
    ]
    check(
        "B18",
        "generation narrows the points query to that generation",
        filtered
        and "training_run_metrics.publication_generation = %(publication_generation_1)s"
        in filtered[0][0]
        and filtered[0][1]["publication_generation_1"] == 1,
    )
    for label, over in (
        ("generation 0", {"generation": 0}),
        ("a bool generation", {"generation": True}),
        ("generation above the bound", {"generation": rm.MAX_GENERATION + 1}),
        ("a string project", {"project_id": str(PROJECT)}),
        ("a string job", {"job_id": str(JOB)}),
    ):
        db6 = Database()
        _b, code = run_view(db6, **over)
        check(
            "B19",
            f"{label}: invalid_request, nothing read ({code}, {len(db6.sent)})",
            code == "invalid_request" and db6.sent == [],
        )
    check(
        "B19b",
        "the largest generation is accepted",
        run_view(db5, generation=rm.MAX_GENERATION)[1] is None,
    )
    # bounds refuse, never truncate
    real_points, real_leases = view.MAX_POINTS, view.MAX_LEASES
    try:
        setattr(view, "MAX_POINTS", 3)  # noqa: B010 -- a Final, patched for this check only
        db7 = Database()
        db7.points = series()
        _b, code = run_view(db7)
        check(
            "B20",
            f"more points than the bound: too_many_points ({code})",
            code == "too_many_points",
        )
        db7.points = series()[:3]
        _b, code = run_view(db7)
        check("B21", f"exactly the bound: answered ({code})", code is None)
        setattr(view, "MAX_POINTS", real_points)  # noqa: B010
        setattr(view, "MAX_LEASES", 2)  # noqa: B010
        db8 = Database()
        db8.heartbeat_leases = [LEASE_A, LEASE_B, LEASE_C]
        _b, code = run_view(db8)
        check(
            "B22",
            f"more leases than the bound: too_many_leases ({code})",
            code == "too_many_leases",
        )
        db8.heartbeat_leases = [LEASE_A, LEASE_B]
        _b, code = run_view(db8)
        check("B23", f"exactly the bound: answered ({code})", code is None)
        db9 = Database()
        db9.heartbeat_leases = [LEASE_A]
        db9.points = [
            point(
                ATTEMPT_NEW,
                6,
                rm.KIND_TRAIN,
                1,
                1,
                lease=LEASE_B,
                loss=1.0,
                learning_rate=0.0,
                grad_norm=0.0,
                trainable_tokens=1,
                epoch=0.1,
            )
        ]
        db9.ledger = {LEASE_C: [ledger(1, "PENDING", "USD", "1", "1")]}
        _b, code = run_view(db9)
        check(
            "B24",
            f"the bound counts the leases of every source together: too_many_leases ({code})",
            code == "too_many_leases",
        )
    finally:
        setattr(view, "MAX_POINTS", real_points)  # noqa: B010
        setattr(view, "MAX_LEASES", real_leases)  # noqa: B010
    check(
        "B25",
        "money is the recorded decimal as text, never a float",
        view._money(Decimal("100")) == "100"
        and view._money(Decimal("0.0000")) == "0.0000"
        and view._money(None) is None
        and view._money(Decimal("12.3400")) == "12.3400",
    )


# --- C: the contract ----------------------------------------------------------------------------
def schema_validator() -> Any:
    defs = json.loads(SCHEMA.read_text(encoding="utf-8"))["$defs"]
    return jsonschema.Draft202012Validator(
        {"$ref": "#/$defs/TrainingRunMetrics", "$defs": defs},
        format_checker=jsonschema.FormatChecker(),
    )


def part_b_completion_and_settlement() -> None:
    """L2 pre-review r1: a latest attempt with no `end` row is NOT completed; a cost with any
    unreconciled lease is NOT settled even when every row it has is SETTLED; and the latest
    attempt is chosen by fencing epoch before write time."""
    train = dict(epoch=0.5, loss=2.0, learning_rate=0.001, grad_norm=1.0, trainable_tokens=8)
    db = Database()
    # The latest attempt (epoch 6) has train points only; an older attempt (epoch 5) completed.
    db.points = [
        point(ATTEMPT_OLD, 5, rm.KIND_TRAIN, 1, 1, lease=LEASE_B, **train),
        point(ATTEMPT_OLD, 5, rm.KIND_END, 1, 2, lease=LEASE_B),
        point(ATTEMPT_NEW, 6, rm.KIND_TRAIN, 1, 10, **train),
    ]
    db.ledger = {
        LEASE_A: [ledger(1, "SETTLED", "USD", "0.5000", "0.0000", settled="0.5000")],
        LEASE_B: [ledger(2, "SETTLED", "USD", "0.2500", "0.0000", settled="0.2500")],
    }
    body, code = run_view(db)
    gen = (body or {}).get("generations", [{}])[0] if body and body["generations"] else {}
    check(
        "B26",
        f"the latest attempt has no end row: completed false, end_step null, though an older attempt completed ({code}, {gen.get('attempt_id')}, {gen.get('completed')}, {gen.get('end_step')})",
        code is None
        and gen.get("attempt_id") == str(ATTEMPT_NEW)
        and gen.get("completed") is False
        and gen.get("end_step") is None
        and gen.get("other_attempts") == [str(ATTEMPT_OLD)],
    )
    cost = (body or {}).get("cost", {})
    check(
        "B27",
        f"every lease with a row is SETTLED and none is unreconciled: settled true (the control) ({cost.get('settled')}, {cost.get('unreconciled_leases')})",
        cost.get("settled") is True and cost.get("unreconciled_leases") == [],
    )
    db.heartbeat_leases = [LEASE_C]
    body, code = run_view(db)
    cost = (body or {}).get("cost", {})
    check(
        "B28",
        f"every row SETTLED but one lease (heartbeat only) has no row: NOT settled, that lease unreconciled ({cost.get('settled')}, {cost.get('unreconciled_leases')}, {[e['status'] for e in cost.get('leases', [])]})",
        code is None
        and cost.get("settled") is False
        and cost.get("unreconciled_leases") == [str(LEASE_C)]
        and [e["status"] for e in cost.get("leases", [])] == ["SETTLED", "SETTLED"],
    )
    # A lower-epoch attempt written LATER (and completed) loses to the higher-epoch attempt.
    db = Database()
    db.points = [
        point(ATTEMPT_NEW, 7, rm.KIND_TRAIN, 1, 1, **train),
        point(ATTEMPT_OLD, 3, rm.KIND_TRAIN, 1, 50, lease=LEASE_B, **train),
        point(ATTEMPT_OLD, 3, rm.KIND_END, 1, 51, lease=LEASE_B),
    ]
    body, code = run_view(db)
    gen = body["generations"][0] if body and body["generations"] else {}
    check(
        "B29",
        f"the latest attempt is the larger fencing epoch, not the later write ({gen.get('attempt_id')}, {gen.get('completed')})",
        gen.get("attempt_id") == str(ATTEMPT_NEW)
        and gen.get("completed") is False
        and gen.get("other_attempts") == [str(ATTEMPT_OLD)],
    )


def part_b_scoping_equalities() -> None:
    """Every statement the view sends binds each scoping column by EQUALITY to the caller's
    organization, project, job or lease (a `!=` would read every other tenant's rows)."""
    db = Database()
    db.points = series()
    db.heartbeat_leases = [LEASE_A, LEASE_C]
    db.ledger = {
        LEASE_A: [ledger(1, "SETTLED", "USD", "1.0000", "0.0000", settled="1.0000")],
        LEASE_C: [ledger(2, "PENDING", "EUR", "2.5000", "2.5000")],
    }
    body, code = run_view(db)
    check("B30", f"the run's answer ({code})", code is None and body is not None)
    expected = {
        "organization_id": ORG,
        "project_id": PROJECT,
        "job_id": JOB,
        "id": PROJECT,
    }
    shapes = {
        "FROM projects": ("projects", ("organization_id", "id")),
        "SELECT compute_lease_heartbeats.lease_id": (
            "compute_lease_heartbeats",
            ("organization_id", "project_id", "job_id"),
        ),
        "SELECT DISTINCT training_run_metrics.lease_id": (
            "training_run_metrics",
            ("organization_id", "project_id", "job_id"),
        ),
        "SELECT DISTINCT compute_cost_ledger.lease_id": (
            "compute_cost_ledger",
            ("organization_id", "project_id", "job_id"),
        ),
    }
    seen: set[str] = set()
    per_lease: list[Any] = []
    for sql, params in db.sent:
        check(
            "B31",
            f"no statement filters by inequality: {sql[:160]}",
            "!=" not in sql and "<>" not in sql,
        )
        for marker_, (table, columns) in shapes.items():
            if marker_ in sql:
                seen.add(marker_)
                for column in columns:
                    want = (
                        str(JOB)
                        if (table, column) == ("compute_cost_ledger", "job_id")
                        else expected[column]
                    )
                    check(
                        "B32",
                        f"{table}.{column} is bound by equality to the caller's value ({params.get(column + '_1')})",
                        f"{table}.{column} = %({column}_1)s" in sql
                        and params.get(column + "_1") == want,
                    )
        if sql.startswith("SELECT compute_cost_ledger.") and "DISTINCT" not in sql:
            per_lease.append(params)
            check(
                "B33",
                "each lease's ledger read is bound by equality to the organization, this run's "
                "project and job, and that lease",
                "compute_cost_ledger.organization_id = %(organization_id_1)s" in sql
                and "compute_cost_ledger.project_id = %(project_id_1)s" in sql
                and "compute_cost_ledger.job_id = %(job_id_1)s" in sql
                and "compute_cost_ledger.lease_id = %(lease_id_1)s" in sql
                and params.get("organization_id_1") == ORG
                and params.get("project_id_1") == PROJECT
                and params.get("job_id_1") == str(JOB),
            )
    check("B34", f"every scoping statement was sent ({sorted(seen)})", seen == set(shapes))
    check(
        "B35",
        f"one ledger read per known lease, each for that lease ({[p.get('lease_id_1') for p in per_lease]})",
        sorted((p.get("lease_id_1") for p in per_lease), key=str)
        == sorted([LEASE_A, LEASE_B, LEASE_C], key=str),
    )


def part_b_cost_advisories() -> None:
    """FTF-0711-P3 certifier advisories: A1 no lease is never settled; A2 a lease's ledger row
    charged to another job is not this run's cost (the lease is unreconciled here)."""
    db = Database()
    real = view.execute_tenant_scoped
    view.execute_tenant_scoped = db.execute
    try:
        scope = view._Scope(ORG, PROJECT, JOB)
        none = view._cost(None, TenantContext(organization_id=ORG), scope, set())
    finally:
        view.execute_tenant_scoped = real
    check(
        "B36",
        f"no lease at all: not settled, no entries, no totals, nothing unreconciled ({none})",
        none["settled"] is False
        and none["leases"] == []
        and none["totals"] == []
        and none["unreconciled_leases"] == [],
    )
    db = Database()
    db.heartbeat_leases = [LEASE_A, LEASE_C]
    db.ledger = {
        LEASE_A: [ledger(1, "SETTLED", "USD", "1.0000", "0.0000", settled="1.0000")],
        LEASE_C: [
            ledger(
                2, "SETTLED", "USD", "9.0000", "0.0000", settled="9.0000",
                job="99999999-9999-4999-8999-999999999999",
            )
        ],
    }  # fmt: skip
    body, code = run_view(db)
    cost = (body or {}).get("cost", {})
    check(
        "B37",
        f"a lease whose only ledger row is another job's: unreconciled here, not counted, not settled ({cost.get('unreconciled_leases')}, {cost.get('totals')}, {cost.get('settled')})",
        code is None
        and cost.get("unreconciled_leases") == [str(LEASE_C)]
        and [e["lease_id"] for e in cost.get("leases", [])] == [str(LEASE_A)]
        and cost.get("totals")
        == [{"currency": "USD", "accrued_cost": "1.0000", "outstanding": "0.0000"}]
        and cost.get("settled") is False,
    )


def part_c_contract() -> None:
    root = yaml.safe_load(OPENAPI.read_text(encoding="utf-8"))
    declared = {
        (p, m)
        for p, item in root["paths"].items()
        for m in item
        if "/runs/" in p and m != "parameters"
    }
    router = routes.build_run_metrics_router(lambda: cast("Session", None))
    mounted = {
        (r.path, m.lower())
        for r in router.routes
        for m in r.methods
        if m not in ("HEAD", "OPTIONS")
    }
    check(
        "C1",
        f"the contract declares exactly the router's one operation ({declared})",
        declared == mounted == {(routes.RUN_METRICS_PATH, "get")},
    )
    item = root["paths"][routes.RUN_METRICS_PATH]
    check(
        "C2",
        "path parameters are the organization, project and job uuids; the one query parameter is the bounded generation",
        [(p["name"], p["in"], p["schema"].get("format")) for p in item["parameters"]]
        == [
            ("organization_id", "path", "uuid"),
            ("project_id", "path", "uuid"),
            ("job_id", "path", "uuid"),
        ]
        and item["get"]["parameters"]
        == [
            {
                "name": "generation",
                "in": "query",
                "required": False,
                "schema": {"type": "integer", "minimum": 1, "maximum": 1000000},
            }
        ]
        and item["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        == {"$ref": "#/components/schemas/TrainingRunMetrics"}
        and set(item["get"]["responses"]) == {"200", "400", "401", "403", "404", "422", "500"}
        and root["components"]["schemas"]["TrainingRunMetrics"]
        == {"$ref": "./../jsonschema/07-domain.schema.json#/$defs/TrainingRunMetrics"},
    )
    db = Database()
    db.points = series()
    db.heartbeat_leases = [LEASE_C]
    db.ledger = {LEASE_A: [ledger(2, "SETTLED", "USD", "1.2345", "0.0000", settled="1.2345")]}
    body, _code = run_view(db)
    validator = schema_validator()
    errors = [e.message for e in validator.iter_errors(json.loads(json.dumps(body)))]
    check(
        "C3",
        f"TrainingRunMetrics accepts the view's answer ({errors[:2]})",
        body is not None and not errors,
    )
    for label, edit in (
        (
            "a text value where a loss belongs",
            lambda b: b["generations"][0]["train"][0].__setitem__("loss", "the secret prompt"),
        ),
        (
            "an extra field on a point",
            lambda b: b["generations"][0]["train"][0].__setitem__("prompt", "x"),
        ),
        (
            "an amount as a float",
            lambda b: b["cost"]["leases"][0].__setitem__("accrued_cost", 1.2345),
        ),
        ("a negative amount", lambda b: b["cost"]["leases"][0].__setitem__("outstanding", "-1.0")),
        (
            "a status the ledger has not",
            lambda b: b["cost"]["leases"][0].__setitem__("status", "ESTIMATED"),
        ),
        ("completed as text", lambda b: b["generations"][0].__setitem__("completed", "yes")),
        (
            "a learning rate above 1",
            lambda b: b["generations"][0]["train"][0].__setitem__("learning_rate", 1.5),
        ),
    ):
        bad = json.loads(json.dumps(body))
        edit(bad)
        check("C4", f"TrainingRunMetrics refuses {label}", not validator.is_valid(bad))


# --- D: the wiring ------------------------------------------------------------------------------
def part_d_wiring() -> None:
    source = (ROOT / "apps" / "api" / "app" / "main.py").read_text(encoding="utf-8")
    check(
        "D1",
        "app.main mounts the router with the application's session factory and auth",
        re.search(
            r"app\.include_router\(\s*build_run_metrics_router\(\s*session_factory, principal_resolver=principal_resolver, role_lookup=role_lookup\s*\)\s*\)",
            source,
        )
        is not None
        and "from app.training.run_metrics_routes import build_run_metrics_router" in source,
    )
    check(
        "D2",
        "every member role may read (the training experiment routes' read rule)",
        routes.READ_ROLES == frozenset(Role),
    )


def main() -> None:
    logging.disable(logging.NOTSET)
    part_b_view()
    part_b_completion_and_settlement()
    part_b_scoping_equalities()
    part_b_cost_advisories()
    part_c_contract()
    part_d_wiring()
    part_a_route()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} the run metrics read route: all checks passed")


if __name__ == "__main__":
    main()
