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
L  the locked reads and the duplicate create, without a database: budget `revise` and project
   `update` read their row through the fetch with `for_update=True`, and only that fetch emits
   FOR UPDATE (the other callers keep a plain read); a budget create whose flush hits
   `uq_budget_policies_project_id` is `BudgetPolicyStateError` (the route's 409), any other
   integrity error propagates unchanged.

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
from typing import Any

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

    from app.budget import budget_policy_crud as bc
    from app.budget.budget_policy_schema import BudgetPolicy
    from app.db.tenant_context import TenantContext
    from app.projects import project_crud as pc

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
    bc.execute_tenant_scoped = fake_exec  # type: ignore[assignment]
    bc.authorize_resource_ownership = lambda *a, **k: None
    pc.execute_tenant_scoped = fake_exec  # type: ignore[assignment]
    pc.authorize_resource_ownership = lambda *a, **k: None
    try:
        for flag in (True, False):
            seen.clear()
            bc._fetch_policy_or_raise(None, ctx, pid, for_update=flag)  # type: ignore[arg-type]
            locked = ["FOR UPDATE" in q for q in seen]
            check(
                "L",
                f"budget policy fetch for_update={flag}: statements lock {locked} "
                "(the project read never; the policy read only when asked)",
                locked == [False, flag],
            )
            seen.clear()
            pc._fetch_or_raise(None, ctx, pid, for_update=flag)  # type: ignore[arg-type]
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
    bc._fetch_policy_or_raise = record  # type: ignore[assignment]
    try:
        try:
            bc.revise_budget_policy(
                None,  # type: ignore[arg-type]
                ctx,
                pid,
                total_amount=None,
                scopes=None,
                expected_row_version=1,
                actor=actor,
            )
        except _Stop:
            pass
        reserve_calls = len(calls)
        try:
            bc.reserve_budget_allocation(
                None,  # type: ignore[arg-type]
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
        f"budget revise reads its policy with {calls[:1]}; reserve with {calls[reserve_calls:]}",
        calls[:1] == [{"for_update": True}] and calls[reserve_calls:] == [{}],
    )

    calls.clear()
    saved_pf = pc._fetch_or_raise
    pc._fetch_or_raise = record  # type: ignore[assignment]
    try:
        try:
            pc.update_project(
                None,  # type: ignore[arg-type]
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
                None,  # type: ignore[arg-type]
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
        calls == [{"for_update": True}, {}],
    )

    def integrity(name: str) -> IntegrityError:
        orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=name))
        return IntegrityError("INSERT", {}, orig)  # type: ignore[arg-type]

    class _Session:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def add(self, _obj: object) -> None:
            pass

        def flush(self) -> None:
            raise self.exc

    saved_pr = bc._fetch_project_or_raise
    bc._fetch_project_or_raise = lambda *a, **k: SimpleNamespace(budget_policy_id=None)  # type: ignore[assignment]
    try:
        for name, want in (
            ("uq_budget_policies_project_id", bc.BudgetPolicyStateError),
            ("uq_budget_policies_organization_id_id", IntegrityError),
        ):
            try:
                bc.create_budget_policy(
                    _Session(integrity(name)),  # type: ignore[arg-type]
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


def main() -> int:
    part_s()
    part_l()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
