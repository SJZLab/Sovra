"""FTF-LOOP1B1 task proof (no database): the storage and mapping handlers that awaited the request
body and then blocked, off the event loop.

Nine `async def` handlers awaited the request body, then made their database, object-store or
secret-manager calls synchronously ON the one uvicorn loop (docs/implementation/
async-handler-inventory.md, class `awaits_then_blocks`): mapping `probe`, `worksheets`, `preview`,
`propose`, `approve`; upload `create`, `part_urls`, `finalize`; dataset source `create`. Each now
reads the body on the loop and then makes ONE call, `await run_in_threadpool(_<name>_off_loop,
...)`, whose function holds the rest of the old body unchanged.

S  tests/security/async_handler_check.py on the real app: 150 routes, 131 async handlers (51
   `awaits_then_blocks`, 70 `no_await_db`, 0 `no_await_net`, 10 `truly_async`), no problem; each
   of the nine is `truly_async`, its own body awaits exactly one `run_in_threadpool` call, whose
   first argument is the router's plain-`def` `_<name>_off_loop`, and that function does the
   blocking work (database, storage or secret-manager calls are found in it).
C  the check now follows a handler's unawaited calls into the router's own closure functions
   (FTF-LOOP1B1): on a demo router, a handler that calls its off-loop body itself (no
   `run_in_threadpool`), or blocks before its await, or reaches the blocking work through a
   second closure helper, is `awaits_then_blocks`; one that awaits `run_in_threadpool(work)` is
   `truly_async`; mutually recursive helpers terminate.

The behaviour on a real server and PostgreSQL, one case per handler with its peer held at the
transport boundary, is tests/integration/test_ftf_loop1b1_off_loop.py.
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
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402

CID = "FTF-LOOP1B1"
FAILURES: list[str] = []
MOVED = (
    ("app/datasets/dataset_mapping_routes.py", "probe"),
    ("app/datasets/dataset_mapping_routes.py", "worksheets"),
    ("app/datasets/dataset_mapping_routes.py", "preview"),
    ("app/datasets/dataset_mapping_routes.py", "propose"),
    ("app/datasets/dataset_mapping_routes.py", "approve"),
    ("app/datasets/direct_object_storage_upload_routes.py", "create"),
    ("app/datasets/direct_object_storage_upload_routes.py", "part_urls"),
    ("app/datasets/direct_object_storage_upload_routes.py", "finalize"),
    ("app/datasets/dataset_source_connection_routes.py", "create"),
)


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _threadpool_targets(fn: Any) -> list[Any]:
    """The first argument of every `await run_in_threadpool(...)` in the handler's own body,
    resolved in its closure (None when it does not resolve)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    closure = inspect.getclosurevars(fn).nonlocals
    found = []
    for node in ahc._own(tree):
        if (
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == "run_in_threadpool"
            and node.value.args
            and isinstance(node.value.args[0], ast.Name)
        ):
            found.append(closure.get(node.value.args[0].id))
    return found


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    found = ahc.async_handlers(real)
    counts = {c: sum(v == c for v in found.values()) for c in sorted(ahc.CLASSES)}
    check(
        "S",
        f"the real app: {walked} routes, {len(found)} async handlers {counts}, problems {problems}",
        walked == 150
        and problems == []
        and len(found) == len(ahc.ASYNC_HANDLERS) == 131
        and counts
        == {"awaits_then_blocks": 51, "no_await_db": 70, "no_await_net": 0, "truly_async": 10},
    )
    endpoints = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    for key in MOVED:
        fn = endpoints.get(key)
        listed = ahc.ASYNC_HANDLERS.get(key)
        if fn is None:
            check("S", f"{key[0]}: `{key[1]}` is served", False)
            continue
        targets = _threadpool_targets(fn)
        target = targets[0] if len(targets) == 1 else None
        blocking = sorted(ahc._blocking_calls(target)) if inspect.isfunction(target) else []
        check(
            "S",
            f"{key[0]}: `{key[1]}` is {ahc.classify(fn)} (listed {listed}), awaits one "
            f"run_in_threadpool({getattr(target, '__name__', target)}), a plain def doing "
            f"{blocking}",
            ahc.classify(fn) == listed == "truly_async"
            and inspect.isfunction(target)
            and not inspect.iscoroutinefunction(target)
            and target.__name__ == f"_{key[1]}_off_loop"
            and bool(blocking),
        )


def _demo_router() -> FastAPI:
    """A router built in a closure like the real ones, with a blocking body `work`."""
    demo = FastAPI()

    def work() -> None:
        with tenant_scoped_session_for(None, None):  # type: ignore[name-defined]  # noqa: F821
            pass

    def helper() -> None:
        work()

    def ping() -> None:
        pong()

    def pong() -> None:
        ping()

    @demo.post("/inline")
    async def inline(request: Request) -> None:
        await request.body()
        return work()

    @demo.post("/offloaded")
    async def offloaded(request: Request) -> None:
        await request.body()
        return await run_in_threadpool(work)

    @demo.post("/before")
    async def before(request: Request) -> None:
        work()
        await request.body()

    @demo.post("/two_levels")
    async def two_levels(request: Request) -> None:
        await request.body()
        helper()

    @demo.post("/recursive")
    async def recursive(request: Request) -> None:
        await request.body()
        ping()

    return demo


def part_c() -> None:
    demo = _demo_router()
    got = {r.endpoint.__name__: ahc.classify(r.endpoint) for r in ahc.routes_of(demo)}
    want = {
        "inline": "awaits_then_blocks",
        "offloaded": "truly_async",
        "before": "awaits_then_blocks",
        "two_levels": "awaits_then_blocks",
        "recursive": "truly_async",
    }
    for name, cls in want.items():
        check(
            "C", f"demo `{name}` classifies {got.get(name)} (expected {cls})", got.get(name) == cls
        )


def main() -> int:
    part_s()
    part_c()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
