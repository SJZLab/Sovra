"""FTF-LOOP1B1 task proof (no database): the storage and mapping handlers that awaited the request
body and then blocked, off the event loop.

Nine `async def` handlers awaited the request body, then made their database, object-store or
secret-manager calls synchronously ON the one uvicorn loop (docs/implementation/
async-handler-inventory.md, class `awaits_then_blocks`): mapping `probe`, `worksheets`, `preview`,
`propose`, `approve`; upload `create`, `part_urls`, `finalize`; dataset source `create`. Each now
reads the body on the loop and then makes ONE call, `await run_in_threadpool(_<name>_off_loop,
...)`, whose function holds the rest of the old body unchanged.

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers (33
   `awaits_then_blocks`, 0 `awaits_then_net`, 70 `no_await_db`, 0 `no_await_net`, 31
   `truly_async` since FTF-LOOP1B2, FTF-LOOP1B3, FTF-LOOP2-B1 and FTF-LOOP2N-1 moved eighteen
   more), no problem; each
   of the nine is `truly_async`, its own body awaits exactly one `run_in_threadpool` call, whose
   first argument is the router's plain-`def` `_<name>_off_loop`, and that function does the
   blocking work (database, storage or secret-manager calls are found in it).
C  the check now follows a handler's unawaited calls into the router's own closure functions
   (FTF-LOOP1B1): on a demo router, a handler that calls its off-loop body itself (no
   `run_in_threadpool`), or blocks before its await, or reaches the blocking work through a
   second closure helper, is `awaits_then_blocks`; one that awaits `run_in_threadpool(work)` is
   `truly_async`; mutually recursive helpers terminate.
R  dataset source `create` keeps its contract after the move (TestClient, the session and the
   CRUD call replaced; its integration suite needs a real OpenBao): 201 with the CRUD result,
   run on a worker thread, with the body, tenant and secret-manager config passed through; a
   missing project or a tenant refusal 404 `project_not_found`, no secret manager 503, an
   invalid field 400, an unparsable body 400.
L  the mapping store's locked read (`_fetch(for_update=True)`) is FOR UPDATE and then refreshes
   exactly the columns a decision writes, so a request waiting on the row lock acts on the row as
   another request committed it (on threads, eight identical approvals otherwise answered one
   200 and seven 409 `approval_refused`: the certified I8,
   tests/integration/test_ftf_loop1b1_off_loop.py X2).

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
        walked == 151
        and problems == []
        and len(found) == len(ahc.ASYNC_HANDLERS) == 134
        and counts
        == {
            "awaits_then_blocks": 33,
            "awaits_then_net": 0,
            "no_await_db": 70,
            "no_await_net": 0,
            "truly_async": 31,
        },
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


def part_r() -> None:
    """Dataset source `create` keeps its contract after the move, through FastAPI's TestClient
    with the session and the CRUD call replaced (its integration suite needs a real OpenBao)."""
    import contextlib
    import threading
    import uuid

    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.auth.tenant_isolation_query_guards import TenantContextError
    from app.datasets import dataset_source_connection_routes as dsr
    from app.datasets.dataset_source_connection_crud import (
        DatasetSourceConnectionConfigurationError,
        ProjectNotFoundError,
    )

    org, project = uuid.UUID(int=10), uuid.UUID(int=11)
    secret_config = object()
    calls: list[dict[str, Any]] = []
    outcome: dict[str, BaseException | None] = {"raise": None}

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def create(_session: Any, ctx: Any, **kwargs: Any) -> str:
        calls.append({**kwargs, "org": ctx.organization_id, "thread": threading.current_thread()})
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return "created-row"

    replaced = {
        "tenant_scoped_session_for": session_for,
        "create_dataset_source_connection": create,
        "_serialize": lambda row: {"row": row},
        # FTF-H012-F6: the route snapshots what its cleanup needs from the created row
        "created_connection_secrets": lambda row, _session: row,
    }
    saved = {name: getattr(dsr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(dsr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            dsr.build_dataset_source_connection_router(
                lambda: None,  # type: ignore[arg-type,return-value]
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                secret_manager_config_factory=lambda: secret_config,  # type: ignore[arg-type,return-value]
            )
        )
        client = TestClient(app)
        path = f"/api/v1/organizations/{org}/projects/{project}/dataset-sources"
        body = {
            "source_type": "database",
            "display_name": "warehouse",
            "allowed_purposes": ["training"],
            "security_classification": "internal",
            "credential": "c-1",
        }
        loop_thread = threading.current_thread()
        answer = client.post(path, json=body)
        call = calls[-1] if calls else {}
        check(
            "R",
            f"create answers {answer.status_code} {answer.json()} with the CRUD result, on a "
            f"worker thread ({getattr(call.get('thread'), 'name', None)}), with the body's fields, "
            "the tenant and the secret-manager config passed through",
            answer.status_code == 201
            and answer.json() == {"row": "created-row"}
            and call.get("thread") not in (None, loop_thread)
            and call.get("thread") is not threading.main_thread()
            and call.get("org") == org
            and call.get("project_id") == project
            and call.get("source_type") == "database"
            and call.get("credential") == "c-1"
            and call.get("connection_config") is None
            and call.get("secret_manager_config") is secret_config,
        )
        for label, exc, status, detail in (
            ("a missing project", ProjectNotFoundError("x"), 404, "project_not_found"),
            ("a tenant refusal", TenantContextError("x"), 404, "project_not_found"),
            (
                "no secret manager",
                DatasetSourceConnectionConfigurationError("no backend"),
                503,
                "no backend",
            ),
            ("an invalid field", ValueError("bad field"), 400, "bad field"),
        ):
            outcome["raise"] = exc
            answer = client.post(path, json=body)
            check(
                "R",
                f"{label} is {answer.status_code} {answer.json()} (expected {status} {detail!r})",
                answer.status_code == status and answer.json() == {"detail": detail},
            )
        outcome["raise"] = None
        answer = client.post(
            path, content=b"not json", headers={"Content-Type": "application/json"}
        )
        check("R", f"an unparsable body is {answer.status_code}", answer.status_code == 400)
    finally:
        for name, value in saved.items():
            setattr(dsr, name, value)


def part_l() -> None:
    """The mapping store's locked read re-reads the decision columns (FTF-LOOP1B1): `approve`
    reads the mapping unlocked, then again `FOR UPDATE`; on threads another decision can commit in
    between, and the session's identity map kept the stale status. Under the lock the columns a
    decision writes are refreshed, and only those (the rest of the row stays as first read)."""
    import uuid

    from app.datasets import dataset_mapping_store as ms

    seen: list[Any] = []
    row = object()

    class Result:
        def scalars(self) -> Any:
            return self

        def first(self) -> object:
            return row

    class Session:
        def __init__(self) -> None:
            self.refreshed: list[tuple[object, tuple[str, ...]]] = []

        def refresh(self, obj: object, attribute_names: Any = None) -> None:
            self.refreshed.append((obj, tuple(attribute_names or ())))

    def capture(_session: Any, _org: Any, statement: Any, *_a: Any, **_k: Any) -> Result:
        seen.append(statement)
        return Result()

    saved = ms.execute_tenant_scoped
    ms.execute_tenant_scoped = capture  # type: ignore[assignment]
    locked_session, plain_session = Session(), Session()
    try:
        ctx = ms.TenantContext(organization_id=uuid.UUID(int=1))
        ms._fetch(locked_session, ctx, uuid.UUID(int=2), uuid.UUID(int=3), for_update=True)  # type: ignore[arg-type]
        ms._fetch(plain_session, ctx, uuid.UUID(int=2), uuid.UUID(int=3))  # type: ignore[arg-type]
    finally:
        ms.execute_tenant_scoped = saved
    decision = (
        "status",
        "approved_purpose",
        "approved_by",
        "approver_role",
        "approved_at",
        "ignored_keys_sha256",
        "updated_at",
    )
    locked_for_update = len(seen) == 2 and seen[0]._for_update_arg is not None
    plain_for_update = len(seen) == 2 and seen[1]._for_update_arg is not None
    check(
        "L",
        f"the locked mapping read is FOR UPDATE ({locked_for_update}) and then refreshes exactly "
        f"the decision columns of that row ({locked_session.refreshed}); the unlocked read is "
        f"neither ({plain_for_update}, {plain_session.refreshed})",
        locked_for_update
        and locked_session.refreshed == [(row, decision)]
        and not plain_for_update
        and plain_session.refreshed == [],
    )


def main() -> int:
    part_s()
    part_c()
    part_r()
    part_l()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
