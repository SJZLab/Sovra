"""FTF-LOOP1B2 task proof (no database): the LiteLLM and Argilla handlers that awaited the request
body and then blocked, off the event loop.

Four `async def` handlers awaited the request body, then made their database, gateway, secret-
manager and Argilla calls synchronously ON the one uvicorn loop (docs/implementation/
async-handler-inventory.md, class `awaits_then_blocks`): catalog mapping `write_mapping`, model
`probe`, review `create_queue` and `create_export`. Each now reads the body on the loop and then
makes ONE call, `await run_in_threadpool(_<name>_off_loop, ...)`, whose function holds the rest of
the old body unchanged.

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers, no
   problem; each of the four is `truly_async` (listed so); its own body awaits exactly one
   off-loop call (`run_in_threadpool`; for the two review handlers `run_argilla_off_loop`, the
   Argilla handlers' own bounded threads since FTF-LOOP2N-1-F1) and makes no blocking call itself;
   that call's first argument is the
   router's plain-`def` `_<name>_off_loop`, and that function does the blocking work (database,
   gateway, secret-manager or Argilla calls are found in its body).

The behaviour on a real server and PostgreSQL, one case per handler with its peer held at the
transport boundary, is tests/integration/test_ftf_loop1b2_off_loop.py.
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

CID = "FTF-LOOP1B2"
FAILURES: list[str] = []
# The review handlers run on the Argilla handlers' own bounded threads (FTF-LOOP2N-1-F1).
OFFLOAD = {"create_queue": "run_argilla_off_loop", "create_export": "run_argilla_off_loop"}
MOVED = (
    ("app/litellm/model_catalog_mapping_routes.py", "write_mapping"),
    ("app/litellm/model_catalog_routes.py", "probe"),
    ("app/reviews/review_queue_routes.py", "create_queue"),
    ("app/reviews/review_export_routes.py", "create_export"),
)
# The blocking calls each off-loop body is expected to make (a subset is enough: it does the work).
BLOCKING = frozenset(
    {
        "tenant_scoped_session_for",
        "discovery_function",
        "secret_manager_config_factory",
        "probe_functions[probe_type]",
        "resolve_org_endpoint",
        "resolve_owner_api",
        "create_review_queue",
        "create_review_export",
        "storage_factory",
    }
)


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
        walked == 151 and problems == [] and len(found) == len(ahc.ASYNC_HANDLERS) == 134,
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
            if ast.unparse(c.func) == OFFLOAD.get(key[1], "run_in_threadpool")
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
            f"awaits one {OFFLOAD.get(key[1], 'run_in_threadpool')}"
            f"({getattr(target, '__name__', target)}), blocks on the "
            f"loop on {on_loop}; the off-loop def does {does}",
            ahc.classify(fn) == ahc.ASYNC_HANDLERS.get(key) == "truly_async"
            and len(offloads) == 1
            and inspect.isfunction(target)
            and not inspect.iscoroutinefunction(target)
            and target.__name__ == f"_{key[1]}_off_loop"
            and on_loop == []
            and f"_{key[1]}_off_loop" not in called
            and bool(does),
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
