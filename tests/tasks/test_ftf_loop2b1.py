"""FTF-LOOP2-B1 task proof (no database): the project, cost-profile and budget handlers that awaited
the request body and then blocked, off the event loop.

Eight `async def` handlers awaited the request body, then made their database calls synchronously
ON the one uvicorn loop (docs/implementation/async-handler-inventory.md, class
`awaits_then_blocks`): project `create`, `update` and `ui_state`; cost profile `create`; budget
policy `create`, `revise`, `reserve` and `release`. Batch 0 classified all eight as database-only
(no network peer). Each now reads the body on the loop and then makes ONE call,
`await run_in_threadpool(_<name>_off_loop, ...)`, whose function holds the rest of the old body
unchanged. The default anyio limiter is shared; the bound on a stuck lock is LOOP-2-T's
`lock_timeout` (503 `database_busy`).

S  tests/security/async_handler_check.py on the real app: 151 routes, 131 async handlers, no
   problem; each of the eight is `truly_async` (listed so); its own body awaits exactly one
   `run_in_threadpool` call and makes no blocking call itself; that call's first argument is the
   router's plain-`def` `_<name>_off_loop`, and that function does the database work.
L  the locked reads and the duplicate create, without a database: budget `revise` and `reserve`
   (its scope check) and project `update` and `ui_state` (the archived refusal) read their row
   through the fetch with `for_update=True`, and only that flag emits FOR UPDATE (the project read
   before the policy, and every other caller, stay plain); a budget create whose flush hits
   `uq_budget_policies_project_id` is `BudgetPolicyStateError` (the route's 409), any other
   integrity error propagates unchanged (the constraint name compared exactly); the fetches keep
   their refusals (a non-UUID id, an ownership refusal, no row, a policy of another project).
R  every moved handler keeps its contract after the move, through FastAPI's TestClient with the
   session and the store call replaced: its success status and body, the store call made on a
   worker thread with the body's fields and the tenant, and every typed error mapped to its status
   and detail.

The behaviour on a real server and PostgreSQL (a held row lock per handler, another organization
answered meanwhile, a saturation case past the pool size) is
tests/integration/test_ftf_loop2b1_off_loop.py.
"""

from __future__ import annotations

import ast
import inspect
import sys
import textwrap
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402

CID = "FTF-LOOP2-B1"
FAILURES: list[str] = []
MOVED = (
    ("app/projects/project_routes.py", "create"),
    ("app/projects/project_routes.py", "update"),
    ("app/projects/project_routes.py", "ui_state"),
    ("app/costs/cost_profile_routes.py", "create"),
    ("app/budget/budget_policy_routes.py", "create"),
    ("app/budget/budget_policy_routes.py", "revise"),
    ("app/budget/budget_policy_routes.py", "reserve"),
    ("app/budget/budget_policy_routes.py", "release"),
)
# The blocking calls each off-loop body is expected to make (a subset is enough: it does the work).
BLOCKING = frozenset({"tenant_scoped_session_for"})
# The store call each off-loop function must make (the work it was moved to do).
STORE = {
    ("app/projects/project_routes.py", "create"): "create_project",
    ("app/projects/project_routes.py", "update"): "update_project",
    ("app/projects/project_routes.py", "ui_state"): "save_ui_state",
    ("app/costs/cost_profile_routes.py", "create"): "create_cost_profile",
    ("app/budget/budget_policy_routes.py", "create"): "create_budget_policy",
    ("app/budget/budget_policy_routes.py", "revise"): "revise_budget_policy",
    ("app/budget/budget_policy_routes.py", "reserve"): "reserve_budget_allocation",
    ("app/budget/budget_policy_routes.py", "release"): "release_budget_allocation",
}


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _calls(fn: Any) -> tuple[list[ast.Call], set[str]]:
    """(the awaited calls, the names of the unawaited calls) of the function's own body."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    nodes = list(ahc._own(tree))
    awaited = [n.value for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)]
    ids = {id(c) for c in awaited}
    called = {ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call) and id(n) not in ids}
    return awaited, called


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    found = ahc.async_handlers(real)
    check(
        "S",
        f"the real app: {walked} routes, {len(found)} async handlers, problems {problems}",
        walked == 151 and problems == [] and len(found) == len(ahc.ASYNC_HANDLERS) == 131,
    )
    endpoints = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    for key in MOVED:
        fn = endpoints.get(key)
        if fn is None:
            check("S", f"{key[0]}: `{key[1]}` is served", False)
            continue
        awaited, called = _calls(fn)
        offloads = [
            c
            for c in awaited
            if ast.unparse(c.func) == "run_in_threadpool"
            and c.args
            and isinstance(c.args[0], ast.Name)
        ]
        closure = inspect.getclosurevars(fn).nonlocals
        target = closure.get(offloads[0].args[0].id) if len(offloads) == 1 else None  # type: ignore[attr-defined]
        target_calls = _calls(target)[1] if inspect.isfunction(target) else set()
        does = sorted(target_calls & BLOCKING)
        on_loop = sorted(called & (ahc.DB_CALLS | ahc.NET_CALLS | BLOCKING))
        check(
            "S",
            f"{key[0]}: `{key[1]}` is {ahc.classify(fn)} (listed {ahc.ASYNC_HANDLERS.get(key)}), "
            f"awaits one run_in_threadpool({getattr(target, '__name__', target)}), blocks on the "
            f"loop on {on_loop}; the off-loop def does {does}",
            ahc.classify(fn) == ahc.ASYNC_HANDLERS.get(key) == "truly_async"
            and len(offloads) == 1
            and inspect.isfunction(target)
            and not inspect.iscoroutinefunction(target)
            and target.__name__ == f"_{key[1]}_off_loop"
            and on_loop == []
            and f"_{key[1]}_off_loop" not in called
            and bool(does)
            and STORE[key] in target_calls
            and STORE[key] not in called,
        )


class _Rows:
    def __init__(self, row: object) -> None:
        self.row = row

    def scalars(self) -> _Rows:
        return self

    def one_or_none(self) -> object:
        return self.row


class _Stop(Exception):
    pass


def _sql(statement: Any) -> str:
    from sqlalchemy.dialects import postgresql

    return str(statement.compile(dialect=postgresql.dialect()))


def part_l() -> None:
    import uuid
    from types import SimpleNamespace

    from sqlalchemy.exc import IntegrityError

    from app.budget import budget_policy_crud as _bc
    from app.budget.budget_policy_schema import BudgetPolicy
    from app.db.tenant_context import TenantContext
    from app.projects import project_crud as _pc

    bc: Any = _bc
    pc: Any = _pc
    ctx = TenantContext(organization_id=uuid.uuid4())
    pid, polid = uuid.uuid4(), uuid.uuid4()
    project = SimpleNamespace(id=pid, budget_policy_id=polid)
    policy = SimpleNamespace(id=polid, project_id=pid)
    seen: list[str] = []

    def fake_exec(_session: object, _org: object, statement: Any, _p: object = None) -> _Rows:
        seen.append(_sql(statement))
        entity = statement.column_descriptions[0]["entity"]
        return _Rows(policy if entity is BudgetPolicy else project)

    saved = (bc.execute_tenant_scoped, bc.authorize_resource_ownership)
    saved_p = (pc.execute_tenant_scoped, pc.authorize_resource_ownership)
    bc.execute_tenant_scoped = fake_exec
    bc.authorize_resource_ownership = lambda *a, **k: None
    pc.execute_tenant_scoped = fake_exec
    pc.authorize_resource_ownership = lambda *a, **k: None
    try:
        for flag in (True, False):
            seen.clear()
            bc._fetch_policy_or_raise(None, ctx, pid, for_update=flag)
            locked = ["FOR UPDATE" in q for q in seen]
            check(
                "L",
                f"budget policy fetch for_update={flag}: statements lock {locked} "
                "(the project read never; the policy read only when asked)",
                locked == [False, flag],
            )
            seen.clear()
            pc._fetch_or_raise(None, ctx, pid, for_update=flag)
            locked = ["FOR UPDATE" in q for q in seen]
            check("L", f"project fetch for_update={flag}: locks {locked}", locked == [flag])
    finally:
        bc.execute_tenant_scoped, bc.authorize_resource_ownership = saved
        pc.execute_tenant_scoped, pc.authorize_resource_ownership = saved_p

    calls: list[dict[str, object]] = []

    def record(*_a: object, **k: object) -> object:
        calls.append(k)
        raise _Stop

    actor = bc.ActorInfo(actor_type="user", actor_id="a", request_id="r")
    saved_f = bc._fetch_policy_or_raise
    bc._fetch_policy_or_raise = record
    try:
        try:
            bc.revise_budget_policy(
                None,
                ctx,
                pid,
                total_amount=None,
                scopes=None,
                expected_row_version=1,
                actor=actor,
            )
        except _Stop:
            pass
        revise_seen = list(calls)
        calls.clear()
        try:
            bc.reserve_budget_allocation(
                None,
                ctx,
                pid,
                amount=bc.Decimal("1"),
                scope="training",
                actor=actor,
            )
        except _Stop:
            pass
    finally:
        bc._fetch_policy_or_raise = saved_f
    check(
        "L",
        f"budget revise reads its policy with {revise_seen}; reserve with {calls}",
        revise_seen == [{"for_update": True}] and calls == [{"for_update": True}],
    )

    calls.clear()
    saved_pf = pc._fetch_or_raise
    pc._fetch_or_raise = record
    try:
        try:
            pc.update_project(
                None,
                ctx,
                pid,
                description="x",
                expected_row_version=1,
                actor=pc.ActorInfo(actor_type="user", actor_id="a", request_id="r"),
            )
        except _Stop:
            pass
        try:
            pc.save_ui_state(
                None,
                ctx,
                pid,
                ui_state={},
                actor=pc.ActorInfo(actor_type="user", actor_id="a", request_id="r"),
            )
        except _Stop:
            pass
    finally:
        pc._fetch_or_raise = saved_pf
    check(
        "L",
        f"project update reads its row with {calls[:1]}; ui_state with {calls[1:]}",
        calls == [{"for_update": True}, {"for_update": True}],
    )

    def integrity(name: str) -> IntegrityError:
        orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=name))
        return IntegrityError("INSERT", {}, cast(Any, orig))

    class _Session:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def add(self, _obj: object) -> None:
            pass

        def flush(self) -> None:
            raise self.exc

    saved_pr = bc._fetch_project_or_raise
    bc._fetch_project_or_raise = lambda *a, **k: SimpleNamespace(budget_policy_id=None)
    try:
        for name, want in (
            ("uq_budget_policies_project_id", bc.BudgetPolicyStateError),
            ("uq_budget_policies_organization_id_id", IntegrityError),
        ):
            try:
                bc.create_budget_policy(
                    _Session(integrity(name)),
                    ctx,
                    project_id=pid,
                    total_amount=bc.Decimal("5"),
                    currency="USD",
                    scopes=["training"],
                    actor=actor,
                )
                got: object = None
            except Exception as exc:  # noqa: BLE001 - the type is what is checked
                got = type(exc)
            check(
                "L",
                f"budget create whose flush hits {name}: {getattr(got, '__name__', got)}",
                got is want,
            )
    finally:
        bc._fetch_project_or_raise = saved_pr


def part_l2() -> None:
    """The fetches' refusals and the create's existing-policy refusal (no database)."""
    import uuid
    from types import SimpleNamespace

    from sqlalchemy.exc import IntegrityError

    from app.auth.resource_authorization import ResourceAuthorizationError
    from app.budget import budget_policy_crud as _bc
    from app.budget.budget_policy_schema import BudgetPolicy
    from app.db.tenant_context import TenantContext
    from app.projects import project_crud as _pc

    bc: Any = _bc
    pc: Any = _pc
    ctx = TenantContext(organization_id=uuid.uuid4())
    pid, polid = uuid.uuid4(), uuid.uuid4()
    state: dict[str, Any] = {}
    sql: list[str] = []

    def fake_exec(_s: object, _o: object, statement: Any, _p: object = None) -> _Rows:
        sql.append(_sql(statement))
        entity = statement.column_descriptions[0]["entity"]
        return _Rows(state["policy"] if entity is BudgetPolicy else state["project"])

    def authorize(*a: object, **_k: object) -> None:
        if state.get("refuse") in (True, a[2]):
            raise ResourceAuthorizationError("not yours")

    def outcome(fn: Any) -> str:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - the type is what is checked
            return type(exc).__name__
        return "returned"

    saved = (
        bc.execute_tenant_scoped,
        bc.authorize_resource_ownership,
        pc.execute_tenant_scoped,
        pc.authorize_resource_ownership,
    )
    bc.execute_tenant_scoped = pc.execute_tenant_scoped = fake_exec
    bc.authorize_resource_ownership = pc.authorize_resource_ownership = authorize
    good_project = SimpleNamespace(id=pid, budget_policy_id=polid)
    good_policy = SimpleNamespace(id=polid, project_id=pid)
    try:
        cases = [
            (
                "policy: the project has none",
                {"project": SimpleNamespace(budget_policy_id=None)},
                "BudgetPolicyNotFoundError",
            ),
            (
                "policy: ownership refused",
                {"project": good_project, "refuse": True},
                "ProjectNotFoundError",
            ),
            (
                "policy: ownership of the policy (not the project) refused",
                {"project": good_project, "policy": good_policy, "refuse": _bc._TABLE},
                "BudgetPolicyNotFoundError",
            ),
            (
                "policy: no row",
                {"project": good_project, "policy": None},
                "BudgetPolicyNotFoundError",
            ),
            (
                "policy: a row of another project",
                {
                    "project": good_project,
                    "policy": SimpleNamespace(id=polid, project_id=uuid.uuid4()),
                },
                "BudgetPolicyNotFoundError",
            ),
            ("policy: found", {"project": good_project, "policy": good_policy}, "returned"),
        ]
        for label, st, want in cases:
            state.clear()
            state.update(cast(dict[str, Any], st))
            sql.clear()
            got = outcome(lambda: bc._fetch_policy_or_raise(None, ctx, pid))
            check("L", f"{label}: {got}", got == want)
        state.clear()
        state.update({"project": good_project, "policy": good_policy})
        sql.clear()
        bc._fetch_policy_or_raise(None, ctx, pid)
        check(
            "L",
            f"policy read selects by the project's policy id: {sql[-1][-60:]!r}",
            "budget_policies.id = " in sql[-1] and "!=" not in sql[-1],
        )

        state.clear()
        state.update({"project": good_project})
        sql.clear()
        check(
            "L",
            "project fetch of a non-UUID id refuses",
            outcome(lambda: pc._fetch_or_raise(None, ctx, str(pid))) == "ProjectNotFoundError",
        )
        state["refuse"] = True
        check(
            "L",
            "project fetch refused by ownership is ProjectNotFoundError",
            outcome(lambda: pc._fetch_or_raise(None, ctx, pid)) == "ProjectNotFoundError",
        )
        state.clear()
        state["project"] = None
        check(
            "L",
            "project fetch with no row is ProjectNotFoundError",
            outcome(lambda: pc._fetch_or_raise(None, ctx, pid)) == "ProjectNotFoundError",
        )
        state["project"] = good_project
        sql.clear()
        got_row = pc._fetch_or_raise(None, ctx, pid)
        check(
            "L",
            f"project fetch returns the row, selected by id: {sql[-1][-50:]!r}",
            got_row is good_project and "projects.id = " in sql[-1] and "!=" not in sql[-1],
        )
    finally:
        (
            bc.execute_tenant_scoped,
            bc.authorize_resource_ownership,
            pc.execute_tenant_scoped,
            pc.authorize_resource_ownership,
        ) = saved

    class _Session:
        def add(self, _obj: object) -> None:
            raise AssertionError("no insert when the project already has a policy")

    actor = bc.ActorInfo(actor_type="user", actor_id="a", request_id="r")
    saved_pr = bc._fetch_project_or_raise
    bc._fetch_project_or_raise = lambda *a, **k: SimpleNamespace(budget_policy_id=polid)
    try:
        got = outcome(
            lambda: bc.create_budget_policy(
                _Session(),
                ctx,
                project_id=pid,
                total_amount=bc.Decimal("5"),
                currency="USD",
                scopes=["training"],
                actor=actor,
            )
        )
    finally:
        bc._fetch_project_or_raise = saved_pr
    check(
        "L",
        f"budget create for a project that already has a policy: {got}",
        got == "BudgetPolicyStateError",
    )

    class _Flush:
        def add(self, _obj: object) -> None:
            pass

        def flush(self) -> None:
            orig = SimpleNamespace(
                diag=SimpleNamespace(constraint_name="UQ_BUDGET_POLICIES_PROJECT_ID ")
            )
            raise IntegrityError("INSERT", {}, cast(Any, orig))

    bc._fetch_project_or_raise = lambda *a, **k: SimpleNamespace(budget_policy_id=None)
    try:
        got = outcome(
            lambda: bc.create_budget_policy(
                _Flush(),
                ctx,
                project_id=pid,
                total_amount=bc.Decimal("5"),
                currency="USD",
                scopes=["training"],
                actor=actor,
            )
        )
    finally:
        bc._fetch_project_or_raise = saved_pr
    check(
        "L",
        f"a constraint name that only differs in case and spaces is not mapped: {got}",
        got == "IntegrityError",
    )


def part_l3() -> None:
    """Budget reserve's own checks and its conditional UPDATE (no database)."""
    import uuid
    from decimal import Decimal
    from types import SimpleNamespace

    from app.budget import budget_policy_crud as _bc
    from app.db.tenant_context import TenantContext

    bc: Any = _bc
    ctx = TenantContext(organization_id=uuid.uuid4())
    pid, polid = uuid.uuid4(), uuid.uuid4()
    actor = bc.ActorInfo(actor_type="user", actor_id="a", request_id="r")
    state: dict[str, Any] = {}
    sql: list[str] = []
    audits: list[dict[str, Any]] = []

    class _Result:
        def first(self) -> object:
            return state["row"]

    def fetch(*_a: object, **_k: object) -> object:
        return state["policy"]

    def fake_exec(_s: object, _o: object, statement: Any, _p: object = None) -> _Result:
        sql.append(_sql(statement))
        return _Result()

    def reserve(scope: str) -> str:
        audits.clear()
        sql.clear()
        try:
            got = bc.reserve_budget_allocation(
                None, ctx, pid, amount=Decimal("2"), scope=scope, actor=actor
            )
        except Exception as exc:  # noqa: BLE001 - the type is what is checked
            return type(exc).__name__
        return f"returned reserved={got.reserved_amount}"

    names = (
        "_fetch_policy_or_raise",
        "execute_tenant_scoped",
        "write_audit_event",
        "BUDGET_SCOPES",
    )
    saved = {n: getattr(bc, n) for n in names}
    bc._fetch_policy_or_raise = fetch
    bc.execute_tenant_scoped = fake_exec
    bc.write_audit_event = lambda *_a, **k: audits.append(k)
    try:
        state.update(
            policy=SimpleNamespace(id=polid, scopes_json=["training"], reserved_amount=0),
            row=(Decimal("7"),),
        )
        got = reserve("TRAINING")
        check(
            "L3",
            f"reserve of a scope outside BUDGET_SCOPES (case differs): {got}",
            got == "BudgetPolicyValidationError",
        )
        got = reserve("evaluation")
        check(
            "L3",
            f"reserve of a scope the policy does not authorize: {got}",
            got == "BudgetPolicyScopeError" and sql == [],
        )
        bc.BUDGET_SCOPES = ("Training",)
        got = reserve("Training")
        bc.BUDGET_SCOPES = saved["BUDGET_SCOPES"]
        check(
            "L3",
            f"the policy's scopes are matched exactly (Training vs training): {got}",
            got == "BudgetPolicyScopeError",
        )
        got = reserve("training")
        check(
            "L3",
            f"an authorized reserve: {got}, one conditional UPDATE by the policy id "
            f"({sql[-1][:70] if sql else None!r}), audit {[a.get('action') for a in audits]}",
            got == "returned reserved=7"
            and len(sql) == 1
            and "budget_policies.id = " in sql[0]
            and "budget_policies.id !=" not in sql[0]
            and [a.get("action") for a in audits] == ["budget_policy.reserve"],
        )
        state["row"] = None
        got = reserve("training")
        check(
            "L3",
            f"no headroom (the UPDATE matched no row): {got}, audit {audits}",
            got == "BudgetPolicyInsufficientReservationError" and audits == [],
        )
    finally:
        for n, v in saved.items():
            setattr(bc, n, v)


def _router_case(
    module: Any,
    build: str,
    store: str,
    method: str,
    path: str,
    body: dict[str, Any],
    success: int,
    errors: list[tuple[BaseException, int, str]],
    expect_kwargs: dict[str, Any],
) -> None:
    import contextlib
    import threading

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    calls: list[dict[str, Any]] = []
    outcome: dict[str, BaseException | None] = {"raise": None}

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def fake_store(_session: Any, ctx: Any, *args: Any, **kwargs: Any) -> str:
        calls.append(
            {
                **kwargs,
                "_args": args,
                "_org": ctx.organization_id,
                "_thread": threading.current_thread(),
            }
        )
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return "stored-row"

    replaced = {
        "tenant_scoped_session_for": session_for,
        store: fake_store,
        "_serialize": lambda row: {"row": row},
    }
    saved = {name: getattr(module, name) for name in replaced}
    for name, value in replaced.items():
        setattr(module, name, value)
    try:
        app = FastAPI()
        app.include_router(
            getattr(module, build)(
                lambda: None,
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
            )
        )
        client = TestClient(app)
        answer = client.request(method, path, json=body)
        call = calls[-1] if calls else {}
        passed = {k: call.get(k) for k in expect_kwargs}
        check(
            "R",
            f"{module.__name__.rsplit('.', 1)[-1]}.{store}: {method} answers {answer.status_code} "
            f"{answer.json()}, on a worker thread ({getattr(call.get('_thread'), 'name', None)}), "
            f"passing {passed}",
            answer.status_code == success
            and answer.json() == {"row": "stored-row"}
            and call.get("_thread") not in (None, threading.main_thread())
            and call.get("_org") is not None
            and passed == expect_kwargs,
        )
        for exc, status, detail in errors:
            outcome["raise"] = exc
            answer = client.request(method, path, json=body)
            check(
                "R",
                f"  {type(exc).__name__} is {answer.status_code} {answer.json()} "
                f"(expected {status} {detail!r})",
                answer.status_code == status and answer.json() == {"detail": detail},
            )
        outcome["raise"] = None
        answer = client.request(
            method, path, content=b"[]", headers={"Content-Type": "application/json"}
        )
        check("R", f"  a non-object body is {answer.status_code}", answer.status_code == 400)
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


def part_r() -> None:
    import uuid
    from datetime import UTC, datetime
    from decimal import Decimal

    from app.auth.tenant_isolation_query_guards import TenantContextError
    from app.budget import budget_policy_crud as _bc
    from app.budget import budget_policy_routes as br
    from app.budget.budget_policy_schema import BudgetPolicyValidationError
    from app.costs import cost_profile_routes as cr
    from app.costs.cost_profile_schema import CostProfileValidationError
    from app.projects import project_crud as _pc
    from app.projects import project_routes as prt

    bc: Any = _bc
    pc: Any = _pc
    org, project, space = uuid.UUID(int=21), uuid.UUID(int=22), uuid.UUID(int=23)
    projects = f"/api/v1/organizations/{org}/projects"
    budget = f"{projects}/{project}/budget-policy"
    tce = TenantContextError("x")

    _router_case(
        prt,
        "build_project_router",
        "create_project",
        "POST",
        projects,
        {"workspace_id": str(space), "name": "n", "project_type": "generic_model_tuning"},
        201,
        [
            (pc.WorkspaceNotFoundError("x"), 404, "workspace_not_found"),
            (tce, 404, "workspace_not_found"),
            (pc.ProjectNameConflictError("x"), 409, "project_name_conflict"),
            (ValueError("bad"), 400, "bad"),
        ],
        {"workspace_id": space, "name": "n", "security_profile": "standard"},
    )
    _router_case(
        prt,
        "build_project_router",
        "update_project",
        "PATCH",
        f"{projects}/{project}",
        {"name": "m", "expected_row_version": 3},
        200,
        [
            (pc.ProjectNotFoundError("x"), 404, "not_found"),
            (tce, 404, "not_found"),
            (pc.ProjectConcurrencyError("stale"), 409, "stale"),
            (pc.ProjectNameConflictError("x"), 409, "project_name_conflict"),
            (pc.ProjectStateError("archived"), 409, "archived"),
            (ValueError("bad"), 400, "bad"),
        ],
        {"_args": (project,), "name": "m", "expected_row_version": 3},
    )
    _router_case(
        prt,
        "build_project_router",
        "save_ui_state",
        "POST",
        f"{projects}/{project}/ui-state",
        {"ui_state": {"tab": "a"}},
        200,
        [
            (pc.ProjectNotFoundError("x"), 404, "not_found"),
            (tce, 404, "not_found"),
            (pc.ProjectStateError("archived"), 409, "archived"),
            (ValueError("bad"), 400, "bad"),
        ],
        {"_args": (project,), "ui_state": {"tab": "a"}},
    )
    _router_case(
        prt,
        "build_project_router",
        "save_ui_state",
        "POST",
        f"{projects}/{project}/ui-state",
        {},
        200,
        [],
        {"ui_state": {}},
    )
    _router_case(
        cr,
        "build_cost_profile_router",
        "create_cost_profile",
        "POST",
        f"/api/v1/organizations/{org}/cost-profiles",
        {
            "profile_type": "provider",
            "label": "l",
            "rate_unit": "per_input_token",
            "rate_amount": "0.5",
            "currency": "USD",
            "source": "s",
            "rate_recorded_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
        },
        201,
        [
            (tce, 404, "organization_not_found"),
            (ValueError("bad"), 400, "bad"),
            (CostProfileValidationError("bad rate"), 400, "bad rate"),
        ],
        {"label": "l", "rate_amount": Decimal("0.5"), "expires_at": None},
    )
    not_found = [
        (bc.BudgetPolicyNotFoundError("x"), 404, "not_found"),
        (bc.ProjectNotFoundError("x"), 404, "not_found"),
        (tce, 404, "not_found"),
    ]
    invalid = [(ValueError("bad"), 400, "bad"), (BudgetPolicyValidationError("v"), 400, "v")]
    _router_case(
        br,
        "build_budget_policy_router",
        "create_budget_policy",
        "POST",
        budget,
        {"total_amount": "9.5", "currency": "USD", "scopes": ["training"]},
        201,
        [
            (bc.ProjectNotFoundError("x"), 404, "project_not_found"),
            (tce, 404, "project_not_found"),
            (bc.BudgetPolicyStateError("has one"), 409, "has one"),
            *invalid,
        ],
        {"project_id": project, "total_amount": Decimal("9.5"), "scopes": ["training"]},
    )
    _router_case(
        br,
        "build_budget_policy_router",
        "revise_budget_policy",
        "PATCH",
        budget,
        {"total_amount": "7", "expected_row_version": 2},
        200,
        [
            *not_found,
            (bc.BudgetPolicyStateError("below"), 409, "below"),
            (bc.BudgetPolicyConcurrencyError("stale"), 409, "stale"),
            *invalid,
        ],
        {"_args": (project,), "total_amount": Decimal("7"), "expected_row_version": 2},
    )
    _router_case(
        br,
        "build_budget_policy_router",
        "reserve_budget_allocation",
        "POST",
        budget + "/reserve",
        {"amount": "2", "scope": "training"},
        200,
        [
            *not_found,
            (bc.BudgetPolicyInsufficientReservationError("full"), 409, "full"),
            (bc.BudgetPolicyScopeError("scope"), 400, "scope"),
            *invalid,
        ],
        {"_args": (project,), "amount": Decimal("2"), "scope": "training"},
    )
    _router_case(
        br,
        "build_budget_policy_router",
        "release_budget_allocation",
        "POST",
        budget + "/release",
        {"amount": "2", "scope": "training"},
        200,
        [*not_found, (bc.BudgetPolicyInsufficientReservationError("none"), 409, "none"), *invalid],
        {"_args": (project,), "amount": Decimal("2"), "scope": "training"},
    )


def main() -> int:
    part_s()
    part_l()
    part_l2()
    part_l3()
    part_r()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
