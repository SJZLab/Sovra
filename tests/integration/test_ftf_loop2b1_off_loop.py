#!/usr/bin/env python3
"""FTF-LOOP2-B1 -- the project, cost-profile and budget handlers off the event loop, on a real
uvicorn server and a real PostgreSQL 16 (as sovra_app, the API's own engine options: default
pool, `lock_timeout` 5 s, the database_busy handlers).

H  one case per moved handler (project create/update/ui_state, cost profile create, budget
   create/revise/reserve/release): another transaction holds a lock the handler's statement
   needs (a row lock, or a SHARE table lock for an insert) for HOLD_S; meanwhile another
   organization's request is answered within 2 s (before the move it waited behind the held
   handler on the one loop); once the lock is released the held request completes with its
   normal answer, after having really waited.
C  the races the move makes live (on the loop, one process ran these one at a time):
   C1 25 reserves of 1 against a total of 10 at once: exactly 10 answer 200 and 15 answer 409,
      and 10 is reserved; 15 releases of 1 at once: exactly 10 answer 200, 5 answer 409, 0 left.
   C2 revises sharing one expected_row_version, queued behind one row lock: exactly one 200, the
      rest 409, row_version advanced by one (the policy row is read FOR UPDATE).
   C3 the same for project PATCH (the project row is read FOR UPDATE).
   C4 budget creates for one project queued behind a table lock: exactly one 201, the rest a
      typed 409 (never a 500 from the unique constraint), one policy row.
   C5 project creates of one name at once: exactly one 201, the rest 409
      project_name_conflict, one row.
   C6 a reserve while a revise that drops its scope is in flight: once the revise commits the
      reserve answers 400 (the scope is no longer authorized) and nothing is reserved (the policy
      row is read FOR UPDATE before the scope check).
   C7 a ui_state save while an archive is in flight: once the archive commits the save answers
      409 and the stored ui_state is unchanged (the project row is read FOR UPDATE).
S  saturation, more held off-loop requests than the pool (pool_size + max_overflow = 15):
   S1 20 reserves held behind a row lock shorter than lock_timeout: a request that needs no
      database is answered within 1 s throughout; every reserve then answers 200 and 20 is
      reserved.
   S2 the same lock held past lock_timeout: every answer is 200 or 503 database_busy with
      Retry-After 5 (never a 500, never a hang), at least one 503, and what is reserved equals
      the number of 200s.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2b1_off_loop.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI, Request  # noqa: E402
from packages.security.boundary_database import create_platform_engine  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.budget.budget_policy_routes import build_budget_policy_router  # noqa: E402
from app.costs.cost_profile_routes import build_cost_profile_router  # noqa: E402
from app.db.database_busy import (  # noqa: E402
    api_engine_connect_args,
    install_database_busy_handler,
)
from app.projects.project_routes import build_project_router  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402

CID = "FTF-LOOP2-B1"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.projects.project_routes",
    "apps.api.app.projects.project_crud",
    "apps.api.app.costs.cost_profile_routes",
    "apps.api.app.costs.cost_profile_crud",
    "apps.api.app.budget.budget_policy_routes",
    "apps.api.app.budget.budget_policy_crud",
    "apps.api.app.db.database_busy",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop2b1.example"
HOLD_S = 3.0  # shorter than the API's lock_timeout (5 s): a held request must still succeed
LONG_HOLD_S = 8.0  # longer than lock_timeout: S2
OTHER_BOUND_S = 2.0


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0501_p1_dataset_uploads.py")


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def principal_from_header(request: Request) -> AuthenticatedPrincipal | None:
    subject = request.headers.get("x-subject")
    return AuthenticatedPrincipal(issuer=ISSUER, subject=subject) if subject else None


def call(
    port: int, method: str, path: str, *, subject: str, body: object = None, timeout: float = 60
) -> tuple[Any, Any, dict[str, str], float]:
    started = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(
            method,
            path,
            body=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Subject": subject},
        )
        response = conn.getresponse()
        raw = response.read()
        headers = {k.lower(): v for k, v in response.getheaders()}
        try:
            payload: Any = json.loads(raw or b"null")
        except ValueError:
            payload = raw[:120]
        return response.status, payload, headers, time.monotonic() - started
    except TimeoutError:
        return "timeout", None, {}, time.monotonic() - started
    finally:
        conn.close()


class Org:
    def __init__(self, owner: Engine, suffix: str) -> None:
        with Session(owner) as session:
            org = Organization(name=f"B1 {suffix}", slug=f"b1-{suffix}")
            session.add(org)
            session.flush()
            space = Workspace(organization_id=org.id, name="Main", slug="main")
            session.add(space)
            session.flush()
            grant_membership(
                session,
                organization_id=org.id,
                issuer=ISSUER,
                subject=f"admin-{suffix}",
                role="organization_admin",
            )
            session.commit()
            self.id = org.id
            self.workspace_id = space.id
        self.owner = owner
        self.admin = f"admin-{suffix}"
        self.projects = f"/api/v1/organizations/{self.id}/projects"
        self.costs = f"/api/v1/organizations/{self.id}/cost-profiles"

    def project(self, name: str) -> uuid.UUID:
        with Session(self.owner) as session:
            project = Project(
                organization_id=self.id,
                workspace_id=self.workspace_id,
                name=name,
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            session.add(project)
            session.commit()
            return project.id

    def budget(self, project_id: uuid.UUID) -> str:
        return f"{self.projects}/{project_id}/budget-policy"

    def scalar(self, sql: str, **params: object) -> Any:
        with self.owner.connect() as conn:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, false)"),
                {"o": str(self.id)},
            )
            return conn.execute(text(sql), params).scalar_one()


class Held:
    """Another transaction (the migration owner, inside the tenant) holds a lock until released:
    `FOR UPDATE` on one row, or a SHARE lock on a table (which every INSERT waits for)."""

    def __init__(self, owner: Engine, org_id: uuid.UUID, sql: str, **params: object) -> None:
        self.conn = owner.connect()
        self.tx = self.conn.begin()
        self.conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_id)}
        )
        self.conn.execute(text(sql), params)

    def release(self) -> None:
        self.tx.rollback()
        self.conn.close()

    def commit(self) -> None:
        self.tx.commit()
        self.conn.close()


def row_lock(owner: Engine, org: Org, table: str, row_id: object) -> Held:
    return Held(owner, org.id, f"SELECT id FROM {table} WHERE id = :i FOR UPDATE", i=str(row_id))


def table_lock(owner: Engine, org: Org, table: str) -> Held:
    return Held(owner, org.id, f"LOCK TABLE {table} IN SHARE MODE")


def _app(factory: Any) -> FastAPI:
    app = FastAPI()
    install_database_busy_handler(app)
    lookup = build_role_lookup(factory)
    for build in (build_project_router, build_cost_profile_router, build_budget_policy_router):
        app.include_router(
            build(factory, principal_resolver=principal_from_header, role_lookup=lookup)
        )
    return app


def _cost_body() -> dict[str, object]:
    return {
        "profile_type": "provider",
        "label": "b1",
        "rate_unit": "per_input_token",
        "rate_amount": "0.0001",
        "currency": "USD",
        "source": "s",
        "rate_recorded_at": datetime.now(UTC).isoformat(),
        "expires_at": None,
    }


def _policy(port: int, org: Org, project_id: uuid.UUID, total: str) -> str:
    status, made, _h, _t = call(
        port,
        "POST",
        org.budget(project_id),
        subject=org.admin,
        body={"total_amount": total, "currency": "USD", "scopes": ["training"]},
    )
    assert status == 201, (status, made)
    return str(made["id"])


def part_h(port: int, owner: Engine, org: Org, other: Org) -> None:
    suffix = uuid.uuid4().hex[:6]
    edited = org.project(f"h-edit-{suffix}")
    ui = org.project(f"h-ui-{suffix}")
    fresh = org.project(f"h-fresh-{suffix}")
    budgeted = org.project(f"h-budget-{suffix}")
    policy_id = _policy(port, org, budgeted, "1000.00")
    cases: list[tuple[str, Any, str, str, object, int]] = [
        (
            "project create",
            lambda: table_lock(owner, org, "projects"),
            "POST",
            org.projects,
            {
                "workspace_id": str(org.workspace_id),
                "name": f"h-new-{suffix}",
                "project_type": "generic_model_tuning",
            },
            201,
        ),
        (
            "project update",
            lambda: row_lock(owner, org, "projects", edited),
            "PATCH",
            f"{org.projects}/{edited}",
            {"description": "held", "expected_row_version": 1},
            200,
        ),
        (
            "project ui_state",
            lambda: row_lock(owner, org, "projects", ui),
            "POST",
            f"{org.projects}/{ui}/ui-state",
            {"ui_state": {"tab": "held"}},
            200,
        ),
        (
            "cost profile create",
            lambda: table_lock(owner, org, "cost_profiles"),
            "POST",
            org.costs,
            _cost_body(),
            201,
        ),
        (
            "budget create",
            lambda: table_lock(owner, org, "budget_policies"),
            "POST",
            org.budget(fresh),
            {"total_amount": "50.00", "currency": "USD", "scopes": ["training"]},
            201,
        ),
        (
            "budget revise",
            lambda: row_lock(owner, org, "budget_policies", policy_id),
            "PATCH",
            org.budget(budgeted),
            {"total_amount": "900.00", "expected_row_version": 1},
            200,
        ),
        (
            "budget reserve",
            lambda: row_lock(owner, org, "budget_policies", policy_id),
            "POST",
            org.budget(budgeted) + "/reserve",
            {"amount": "5.00", "scope": "training"},
            200,
        ),
        (
            "budget release",
            lambda: row_lock(owner, org, "budget_policies", policy_id),
            "POST",
            org.budget(budgeted) + "/release",
            {"amount": "5.00", "scope": "training"},
            200,
        ),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for label, lock, method, path, body, want in cases:
            held = lock()
            try:
                waiting = pool.submit(call, port, method, path, subject=org.admin, body=body)
                time.sleep(0.5)
                other_status, _b, _h, other_s = call(
                    port, "GET", other.projects, subject=other.admin, timeout=10
                )
                time.sleep(max(0.0, HOLD_S - 0.5 - other_s))
                still_waiting = not waiting.done()
            finally:
                held.release()
            status, answer, _h, took = waiting.result(timeout=30)
            check(
                f"H {label}: while it waits on a held lock, another organization is answered "
                f"{other_status} in {other_s:.2f}s (bound {OTHER_BOUND_S}s); it was still waiting "
                f"at release ({still_waiting}) and then answered {status} (want {want}) after "
                f"{took:.2f}s ({answer if status != want else 'ok'})",
                other_status == 200
                and other_s < OTHER_BOUND_S
                and still_waiting
                and status == want
                and took >= HOLD_S - 0.6,
            )


def _burst(n: int, fn: Any) -> list[tuple[Any, Any, dict[str, str], float]]:
    with ThreadPoolExecutor(max_workers=n) as pool:
        futures: list[Future[Any]] = [pool.submit(fn, i) for i in range(n)]
        return [f.result(timeout=120) for f in futures]


def _queued(owner: Engine, org: Org, lock: Any, n: int, fn: Any) -> list[Any]:
    """Fire n requests while `lock` holds, release once they are all queued, collect answers."""
    held = lock()
    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(fn, i) for i in range(n)]
        time.sleep(1.5)
        held.release()
        return [f.result(timeout=120) for f in futures]


def part_c(port: int, owner: Engine, org: Org) -> None:
    suffix = uuid.uuid4().hex[:6]
    # C1 reserve / release are single conditional UPDATEs.
    project = org.project(f"c1-{suffix}")
    policy_id = _policy(port, org, project, "10.00")
    path = org.budget(project)
    answers = _burst(
        25,
        lambda _i: call(
            port,
            "POST",
            path + "/reserve",
            subject=org.admin,
            body={"amount": "1.00", "scope": "training"},
        ),
    )
    statuses = sorted(a[0] for a in answers)
    reserved = org.scalar("SELECT reserved_amount FROM budget_policies WHERE id = :i", i=policy_id)
    check(
        f"C1 25 reserves of 1 against 10 at once: {statuses.count(200)} x 200, "
        f"{statuses.count(409)} x 409, others {[s for s in statuses if s not in (200, 409)]}; "
        f"reserved {reserved}",
        statuses.count(200) == 10 and statuses.count(409) == 15 and reserved == Decimal("10"),
    )
    answers = _burst(
        15,
        lambda _i: call(
            port,
            "POST",
            path + "/release",
            subject=org.admin,
            body={"amount": "1.00", "scope": "training"},
        ),
    )
    statuses = sorted(a[0] for a in answers)
    reserved = org.scalar("SELECT reserved_amount FROM budget_policies WHERE id = :i", i=policy_id)
    check(
        f"C1 15 releases of 1 from 10 at once: {statuses.count(200)} x 200, "
        f"{statuses.count(409)} x 409; reserved {reserved}",
        statuses.count(200) == 10 and statuses.count(409) == 5 and reserved == Decimal("0"),
    )

    # C2 revise: one expected_row_version, queued behind a row lock.
    answers = _queued(
        owner,
        org,
        lambda: row_lock(owner, org, "budget_policies", policy_id),
        6,
        lambda i: call(
            port,
            "PATCH",
            path,
            subject=org.admin,
            body={"total_amount": f"{20 + i}.00", "expected_row_version": 1},
        ),
    )
    statuses = sorted(a[0] for a in answers)
    version = org.scalar("SELECT row_version FROM budget_policies WHERE id = :i", i=policy_id)
    check(
        f"C2 6 revises with expected_row_version 1, queued: {statuses}; row_version {version}",
        statuses.count(200) == 1 and statuses.count(409) == 5 and version == 2,
    )

    # C3 project PATCH: one expected_row_version, queued behind a row lock.
    edited = org.project(f"c3-{suffix}")
    answers = _queued(
        owner,
        org,
        lambda: row_lock(owner, org, "projects", edited),
        6,
        lambda i: call(
            port,
            "PATCH",
            f"{org.projects}/{edited}",
            subject=org.admin,
            body={"description": f"edit {i}", "expected_row_version": 1},
        ),
    )
    statuses = sorted(a[0] for a in answers)
    version = org.scalar("SELECT row_version FROM projects WHERE id = :i", i=edited)
    check(
        f"C3 6 project PATCHes with expected_row_version 1, queued: {statuses}; "
        f"row_version {version}",
        statuses.count(200) == 1 and statuses.count(409) == 5 and version == 2,
    )

    # C4 budget create for one project, queued behind a table lock.
    bare = org.project(f"c4-{suffix}")
    answers = _queued(
        owner,
        org,
        lambda: table_lock(owner, org, "budget_policies"),
        6,
        lambda _i: call(
            port,
            "POST",
            org.budget(bare),
            subject=org.admin,
            body={"total_amount": "5.00", "currency": "USD", "scopes": ["training"]},
        ),
    )
    statuses = sorted(a[0] for a in answers)
    details = sorted({str(a[1].get("detail")) for a in answers if a[0] == 409})
    rows = org.scalar("SELECT count(*) FROM budget_policies WHERE project_id = :p", p=str(bare))
    check(
        f"C4 6 budget creates for one project, queued: {statuses} ({details}); {rows} row",
        statuses.count(201) == 1 and statuses.count(409) == 5 and rows == 1,
    )

    # C5 project create of one name at once.
    name = f"c5-{suffix}"
    answers = _burst(
        6,
        lambda _i: call(
            port,
            "POST",
            org.projects,
            subject=org.admin,
            body={
                "workspace_id": str(org.workspace_id),
                "name": name,
                "project_type": "generic_model_tuning",
            },
        ),
    )
    statuses = sorted(a[0] for a in answers)
    details = sorted({str(a[1].get("detail")) for a in answers if a[0] == 409})
    rows = org.scalar("SELECT count(*) FROM projects WHERE name = :n", n=name)
    check(
        f"C5 6 project creates of one name at once: {statuses} ({details}); {rows} row",
        statuses.count(201) == 1
        and statuses.count(409) == 5
        and details == ["project_name_conflict"]
        and rows == 1,
    )


def part_c_inflight(port: int, owner: Engine, org: Org) -> None:
    suffix = uuid.uuid4().hex[:6]
    # C6 a revise that drops the reserve's scope, committed while the reserve waits.
    project = org.project(f"c6-{suffix}")
    status, made, _h, _t = call(
        port,
        "POST",
        org.budget(project),
        subject=org.admin,
        body={"total_amount": "100.00", "currency": "USD", "scopes": ["training", "evaluation"]},
    )
    assert status == 201, (status, made)
    policy_id = str(made["id"])
    revise = Held(
        owner,
        org.id,
        "UPDATE budget_policies SET scopes_json = CAST(:s AS jsonb), row_version = row_version + 1"
        " WHERE id = :i",
        s='["evaluation"]',
        i=policy_id,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(
            call,
            port,
            "POST",
            org.budget(project) + "/reserve",
            subject=org.admin,
            body={"amount": "5.00", "scope": "training"},
        )
        time.sleep(1.5)
        still = not waiting.done()
        revise.commit()
        status, answer, _h, _t = waiting.result(timeout=30)
    reserved = org.scalar("SELECT reserved_amount FROM budget_policies WHERE id = :i", i=policy_id)
    check(
        f"C6 a reserve for `training` while a revise dropping it is in flight (waiting: {still}): "
        f"{status} {answer}; reserved {reserved}",
        still and status == 400 and reserved == Decimal("0"),
    )

    # C7 an archive committed while a ui_state save waits.
    target = org.project(f"c7-{suffix}")
    archive = Held(
        owner,
        org.id,
        "UPDATE projects SET status = 'archived', archived_at = now() WHERE id = :i",
        i=str(target),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(
            call,
            port,
            "POST",
            f"{org.projects}/{target}/ui-state",
            subject=org.admin,
            body={"ui_state": {"tab": "after-archive"}},
        )
        time.sleep(1.5)
        still = not waiting.done()
        archive.commit()
        status, answer, _h, _t = waiting.result(timeout=30)
    stored = org.scalar("SELECT ui_state_json FROM projects WHERE id = :i", i=str(target))
    check(
        f"C7 a ui_state save while an archive is in flight (waiting: {still}): {status} "
        f"{answer}; stored ui_state {stored}",
        still and status == 409 and stored == {},
    )


def _saturate(port: int, owner: Engine, org: Org, hold: float, label: str) -> None:
    project = org.project(f"s-{label}-{uuid.uuid4().hex[:6]}")
    policy_id = _policy(port, org, project, "1000.00")
    path = org.budget(project) + "/reserve"
    n = 20
    held = row_lock(owner, org, "budget_policies", policy_id)
    probes: list[float] = []
    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            futures = [
                pool.submit(
                    call,
                    port,
                    "POST",
                    path,
                    subject=org.admin,
                    body={"amount": "1.00", "scope": "training"},
                )
                for _ in range(n)
            ]
            deadline = time.monotonic() + hold
            while time.monotonic() < deadline - 0.3:
                time.sleep(0.4)
                status, _b, _h, took = call(
                    port, "GET", "/no-database-here", subject=org.admin, timeout=5
                )
                probes.append(took if status == 404 else 99.0)
            held.release()
            held = None  # type: ignore[assignment]
            answers = [f.result(timeout=120) for f in futures]
    finally:
        if held is not None:
            held.release()
    statuses = [a[0] for a in answers]
    busy = [a for a in answers if a[0] == 503]
    busy_ok = all(
        a[1] == {"detail": "database_busy"} and a[2].get("retry-after") == "5" for a in busy
    )
    reserved = org.scalar("SELECT reserved_amount FROM budget_policies WHERE id = :i", i=policy_id)
    slowest = max(a[3] for a in answers)
    return_counts = {s: statuses.count(s) for s in sorted(set(statuses), key=str)}
    if label == "S1":
        check(
            f"S1 {n} reserves (pool 15) held {hold:.0f}s behind a row lock: a database-free "
            f"request answered in at most {max(probes):.2f}s over {len(probes)} probes; answers "
            f"{return_counts}, slowest {slowest:.2f}s; reserved {reserved}",
            probes and max(probes) < 1.0 and statuses.count(200) == n and reserved == Decimal(n),
        )
    else:
        check(
            f"S2 {n} reserves (pool 15) held {hold:.0f}s, past lock_timeout: a database-free "
            f"request answered in at most {max(probes):.2f}s; answers {return_counts} (503s "
            f"database_busy with Retry-After 5: {busy_ok}), slowest {slowest:.2f}s; reserved "
            f"{reserved} = the 200s",
            probes
            and max(probes) < 1.0
            and set(statuses) <= {200, 503}
            and len(busy) >= 1
            and busy_ok
            and reserved == Decimal(statuses.count(200))
            and slowest < 45,
        )


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-200:]})", result.returncode == 0)
    if result.returncode == 0:
        app_url = p1._app_role_url(migration_url, app_password)
        owner = create_engine(migration_url)
        suffix = uuid.uuid4().hex[:8]
        org, other = Org(owner, suffix), Org(owner, f"{suffix}o")
        api_engine = create_platform_engine(app_url, connect_args=api_engine_connect_args())
        with p1._running_app(_app(sessionmaker(bind=api_engine))) as base:
            port = int(base.rsplit(":", 1)[1])
            part_h(port, owner, org, other)
            part_c(port, owner, org)
            part_c_inflight(port, owner, org)
            _saturate(port, owner, org, HOLD_S, "S1")
            _saturate(port, owner, org, LONG_HOLD_S, "S2")
        api_engine.dispose()
    _finish()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} off-loop proof: {len(FAILURES)} failed", flush=True)
        for failure in FAILURES:
            print(f"  - {failure}", flush=True)
        sys.exit(1)
    print(f"{CID} off-loop proof: all checks passed", flush=True)


if __name__ == "__main__":
    threading.current_thread().name = CID
    main()
