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


def main() -> int:
    part_s()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
