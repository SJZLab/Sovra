"""FTF-LOOP1B3 task proof (no database): the GitHub and target-connection handlers that awaited the
request body and then blocked, off the event loop, the GitHub ones on their own bounded threads.

Five `async def` handlers awaited the request body, then made their database, GitHub and
secret-manager calls synchronously ON the one uvicorn loop (docs/implementation/
async-handler-inventory.md, class `awaits_then_blocks`): GitHub `list_branches_endpoint`,
`resolve_ref_endpoint`, `list_repositories` and `capture`, and target connection `create`. Each now
reads the body on the loop and then makes ONE awaited call holding the rest of the old body
unchanged: the four GitHub handlers `run_github_off_loop(_<name>_off_loop, ...)` (their own
threads, app/target_connectors/github_threads.py), target `create` `run_in_threadpool(...)`.

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers (33
   `awaits_then_blocks`, all database-only; 0 `awaits_then_net` after FTF-LOOP2N-1; 70
   `no_await_db`; 0 `no_await_net`; 31 `truly_async`), no problem; each of the five is
   `truly_async`, awaits exactly one off-loop call
   (the GitHub four through `run_github_off_loop`, `create` through `run_in_threadpool`), never
   calls its `_<name>_off_loop` itself, and that target is the router's plain `def` doing the
   blocking work.
K  the GitHub handlers' threads: `GITHUB_THREAD_LIMIT` is 8 and `GITHUB_CAPACITY_WAIT_S` 30 s
   (Control-plane bound); on an event loop, with the bound of calls blocked in flight, one more
   waits and then answers a typed 503 `github_capacity_exhausted` (the wait shortened for the
   proof) while the shared default limiter lends no token; once released every held call returns
   its value; a call whose work raises frees its place.
R  target connection `create` keeps its contract after the move (TestClient, the session and the
   CRUD call replaced; its integration suite needs a real OpenBao): 201 with the CRUD result, on a
   worker thread, with the body, tenant and secret-manager config passed through and access_mode
   `read_only` unless given; a missing project or a tenant refusal 404 `project_not_found`, no
   secret manager 503, an invalid field or connector 400, an unparsable body 400.

The behaviour on a real server and PostgreSQL -- one case per handler with its peer held at the
transport boundary, and 40 captures in flight against the bound -- is
tests/integration/test_ftf_loop1b3_off_loop.py.
"""

from __future__ import annotations

import ast
import inspect
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import anyio  # noqa: E402
import async_handler_check as ahc  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app.target_connectors import github_threads  # noqa: E402

CID = "FTF-LOOP1B3"
FAILURES: list[str] = []
MOVED = (
    ("app/target_connectors/github_branch_ref_routes.py", "list_branches_endpoint", "github"),
    ("app/target_connectors/github_branch_ref_routes.py", "resolve_ref_endpoint", "github"),
    ("app/target_connectors/github_repository_listing_routes.py", "list_repositories", "github"),
    ("app/target_connectors/github_source_snapshot_routes.py", "capture", "github"),
    ("app/target_connectors/target_application_connection_routes.py", "create", "pool"),
)
OFF_LOOP = {"github": "run_github_off_loop", "pool": "run_in_threadpool"}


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
    for module, name, kind in MOVED:
        fn = endpoints.get((module, name))
        if fn is None:
            check("S", f"{module}: `{name}` is served", False)
            continue
        awaited, called = _calls(fn)
        offloads = [
            c
            for c in awaited
            if ast.unparse(c.func) == OFF_LOOP[kind] and c.args and isinstance(c.args[0], ast.Name)
        ]
        closure = inspect.getclosurevars(fn).nonlocals
        first = offloads[0].args[0] if len(offloads) == 1 else None
        target = closure.get(first.id) if isinstance(first, ast.Name) else None
        blocking = sorted(ahc._blocking_calls(target)) if inspect.isfunction(target) else []
        on_loop = sorted(called & (ahc.DB_CALLS | ahc.NET_CALLS))
        check(
            "S",
            f"{module}: `{name}` is {ahc.classify(fn)} (listed "
            f"{ahc.ASYNC_HANDLERS.get((module, name))}), awaits one "
            f"{OFF_LOOP[kind]}({getattr(target, '__name__', target)}), blocks on the loop on "
            f"{on_loop}; the off-loop def does {blocking}",
            ahc.classify(fn) == ahc.ASYNC_HANDLERS.get((module, name)) == "truly_async"
            and len(offloads) == 1
            and len(awaited) == 2
            and inspect.isfunction(target)
            and not inspect.iscoroutinefunction(target)
            and target.__name__ == f"_{name}_off_loop"
            and f"_{name}_off_loop" not in called
            and on_loop == []
            and bool(blocking),
        )


def part_k() -> None:
    gt = github_threads
    check(
        "K",
        f"the bound is {gt.GITHUB_THREAD_LIMIT} GitHub threads and the wait for one "
        f"{gt.GITHUB_CAPACITY_WAIT_S} s; both limiters hold that bound "
        f"({gt._GATE.total_tokens}, {gt._THREADS.total_tokens})",
        gt.GITHUB_THREAD_LIMIT == 8
        and gt.GITHUB_CAPACITY_WAIT_S == 30.0
        and gt._GATE.total_tokens == gt._THREADS.total_tokens == 8,
    )
    release = threading.Event()
    seen: dict[str, Any] = {}

    def held(n: int) -> int:
        release.wait(20)
        return n

    def broken() -> None:
        raise RuntimeError("the work raised")

    async def scenario() -> None:
        results: list[int] = []

        async def one(n: int) -> None:
            results.append(await gt.run_github_off_loop(held, n))

        saved = gt.GITHUB_CAPACITY_WAIT_S
        gt.GITHUB_CAPACITY_WAIT_S = 0.3  # type: ignore[misc]
        try:
            async with anyio.create_task_group() as group:
                for n in range(gt.GITHUB_THREAD_LIMIT):
                    group.start_soon(one, n)
                while gt._THREADS.borrowed_tokens < gt.GITHUB_THREAD_LIMIT:
                    await anyio.sleep(0.01)
                seen["default_borrowed"] = (
                    anyio.to_thread.current_default_thread_limiter().borrowed_tokens
                )
                began = time.monotonic()
                try:
                    await gt.run_github_off_loop(held, 99)
                    seen["extra"] = "ran"
                except HTTPException as exc:
                    seen["extra"] = (exc.status_code, exc.detail)
                seen["waited"] = time.monotonic() - began
                seen["gate_full"] = gt._GATE.borrowed_tokens
                release.set()
            seen["results"] = sorted(results)
            seen["gate_after"] = gt._GATE.borrowed_tokens
            try:
                await gt.run_github_off_loop(broken)
            except RuntimeError as exc:
                seen["raised"] = str(exc)
            seen["gate_after_raise"] = gt._GATE.borrowed_tokens
        finally:
            gt.GITHUB_CAPACITY_WAIT_S = saved  # type: ignore[misc]

    async def bounded() -> None:
        # The proof carries its own bound: a helper that never runs the work fails here, not by
        # hanging the run.
        try:
            with anyio.fail_after(15):
                await scenario()
        except TimeoutError:
            seen["timed_out"] = True
            release.set()

    anyio.run(bounded)
    check(
        "K",
        f"the scenario finished within its bound ({not seen.get('timed_out')})",
        not seen.get("timed_out"),
    )
    limit = gt.GITHUB_THREAD_LIMIT
    check(
        "K",
        f"with {limit} calls blocked in flight, one more answers {seen.get('extra')} after "
        f"{seen.get('waited', 0):.2f} s (the wait shortened to 0.3 s), while the shared default "
        f"limiter lends {seen.get('default_borrowed')} tokens and the gate holds "
        f"{seen.get('gate_full')}",
        seen.get("extra") == (503, "github_capacity_exhausted")
        and 0.3 <= seen.get("waited", 0) < 2
        and seen.get("default_borrowed") == 0
        and seen.get("gate_full") == limit,
    )
    check(
        "K",
        f"once released every held call returns its value ({seen.get('results')}) and the gate "
        f"is free ({seen.get('gate_after')}); work that raises propagates "
        f"({seen.get('raised')!r}) and frees its place ({seen.get('gate_after_raise')})",
        seen.get("results") == list(range(limit))
        and seen.get("gate_after") == 0
        and seen.get("raised") == "the work raised"
        and seen.get("gate_after_raise") == 0,
    )


def part_r() -> None:
    """Target connection `create` keeps its contract after the move, through FastAPI's TestClient
    with the session and the CRUD call replaced (its integration suite needs a real OpenBao)."""
    import contextlib
    import uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.auth.tenant_isolation_query_guards import TenantContextError
    from app.target_connectors import target_application_connection_routes as tr
    from app.target_connectors.target_application_connection_crud import (
        ProjectNotFoundError,
        TargetApplicationConnectionConfigurationError,
    )
    from app.target_connectors.target_application_connection_schema import (
        TargetApplicationConnectionValidationError,
    )

    org, project = uuid.UUID(int=20), uuid.UUID(int=21)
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
        "create_target_application_connection": create,
        "_serialize": lambda row: {"row": row},
        # FTF-H012-F6: the route snapshots what its cleanup needs from the created row
        "created_connection_credential": lambda row, _session: row,
    }
    saved = {name: getattr(tr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(tr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            tr.build_target_application_connection_router(
                lambda: None,  # type: ignore[arg-type,return-value]
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                secret_manager_config_factory=lambda: secret_config,  # type: ignore[arg-type,return-value]
            )
        )
        client = TestClient(app)
        path = f"/api/v1/organizations/{org}/projects/{project}/target-connections"
        body = {
            "connector_type": "github",
            "display_name": "widgets",
            "repository_identity": "acme/widgets",
            "repository_url_redacted": "https://github.com/acme/widgets",
            "credential": "ghp_x",
        }
        answer = client.post(path, json=body)
        call = calls[-1] if calls else {}
        check(
            "R",
            f"create answers {answer.status_code} {answer.json()} with the CRUD result, on a "
            f"worker thread ({getattr(call.get('thread'), 'name', None)}), with the body's fields, "
            f"the tenant, the secret-manager config and access_mode {call.get('access_mode')!r} "
            "(the default) passed through",
            answer.status_code == 201
            and answer.json() == {"row": "created-row"}
            and call.get("thread") is not threading.main_thread()
            and call.get("org") == org
            and call.get("project_id") == project
            and call.get("connector_type") == "github"
            and call.get("display_name") == "widgets"
            and call.get("credential") == "ghp_x"
            and call.get("default_branch") is None
            and call.get("secret_manager_config") is secret_config
            and call.get("access_mode") == "read_only",
        )
        answer = client.post(path, json={**body, "access_mode": "read_write"})
        check(
            "R",
            f"an explicit access_mode is passed through ({calls[-1].get('access_mode')!r}, "
            f"{answer.status_code})",
            answer.status_code == 201 and calls[-1].get("access_mode") == "read_write",
        )
        for label, exc, status, detail in (
            ("a missing project", ProjectNotFoundError("x"), 404, "project_not_found"),
            ("a tenant refusal", TenantContextError("x"), 404, "project_not_found"),
            (
                "no secret manager",
                TargetApplicationConnectionConfigurationError("no backend"),
                503,
                "no backend",
            ),
            ("an invalid field", ValueError("bad field"), 400, "bad field"),
            (
                "an invalid connector",
                TargetApplicationConnectionValidationError("bad connector"),
                400,
                "bad connector",
            ),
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
            setattr(tr, name, value)


def main() -> int:
    part_s()
    part_k()
    part_r()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
