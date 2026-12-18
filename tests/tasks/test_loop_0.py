"""LOOP-0 task proof (no database): role checks and other request dependencies off the event loop.

The API runs one uvicorn process with one event loop. `require_role` -- the dependency on 144 of
the 150 routes -- is `async` (it awaits a mutating request's body for the tenant cross-check) and
then ran the role lookup, a synchronous PostgreSQL query, ON the loop: a lookup the database held
(a lock, a slow statement) stalled every request in the process. The my-role guard did the same
without awaiting anything.

D  tests/security/async_handler_check.py walks every dependency reachable from a route of the
   real app: 3 distinct dependencies (pinned), the async ones listed with their class, none
   blocking (`require_role` truly_async, the evaluation-case size guard inert, the my-role guard a
   plain `def`); on demo apps an unlisted async dependency, a wrongly listed one, a stale entry, a
   blocking class, a sub-dependency and a miscount are each refused.
B  behaviour on a real uvicorn loop, with the REAL `require_role` and my-role guard and a role
   lookup that holds organization A's answer until released: while A's lookup is held, an
   unguarded request, a guarded request refused before any lookup (401, 400, 403
   tenant_mismatch on a mutating body) and organization B's guarded requests (GET and a
   mutating POST, and the my-role guard) are all answered within IN_FLIGHT_S; A's own request
   then completes with its role once released. The same app with the lookup called on the loop
   (the code before LOOP-0) stalls B: that half is required RED.
T  tenant context stays explicit: the lookup receives the organization from the path as an
   argument, on whatever thread runs it; 32 interleaved requests from two organizations on the
   threadpool each get their own organization's role (and a refusal for the other's).

E  FTF-LOOP-0-F1: a database outage during the role lookup is a typed 503 from the guard itself
   (no app-level handler installed), for `require_role` (GET and a mutating POST) and the my-role
   guard: a lock wait (55P03) or statement (57014) past its bound and a pool with no free
   connection are `database_busy`; a refused or lost connection (an OperationalError with no
   SQLSTATE, class 08, 57P01/57P02/57P03, class 53, an invalidated connection) is
   `database_unavailable`; both with `Retry-After: 5`. A programming error (42P01, 42703), a
   constraint (23505), a data error (22P02), another operational SQLSTATE (40001), a client-side
   programming or interface error with no SQLSTATE (the connection is fine) and a non-database
   error still surface as themselves.

G  FTF-LOOP0-F2: every role lookup in apps/api goes through `lookup_role_or_outage` -- an AST
   walk finds no other call to a `role_lookup` (the evaluation suite's member lookup and the
   reviewer sync included); the evaluation suite's member lookup answers a busy or unreachable
   database as the typed 503 and lets a programming error surface; and the walk is shown able
   to fail on a demo module that calls the lookup directly.

The live proof (real server process, PostgreSQL holding the lookup) is
tests/integration/test_loop_0_role_lookup_off_loop.py; FTF-LOOP-0-F1's live outages (a refused
connection, an exhausted pool, a statement and a lock past their bounds, a terminated backend)
are part R of tests/integration/test_ftf_loop2t_database_busy.py.
"""

from __future__ import annotations

import functools
import json
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402

from app.auth import my_role_routes  # noqa: E402
from app.auth.rbac_middleware import (  # noqa: E402
    AuthenticatedPrincipal,
    AuthorizedContext,
    Role,
    TenantResolutionError,
    organization_id_from_path,
    require_role,
)

CID = "LOOP-0"
FAILURES: list[str] = []
IN_FLIGHT_S = 1.5
HOLD_S = 6.0
ORG_A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
ORG_B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


# --------------------------------------------------------------------------------------- D
def part_d() -> None:
    real = ahc._real_app()
    count, problems = ahc.dependency_violations(real)
    check(
        "D",
        f"the real app: {count} distinct dependencies walked (pinned {ahc.EXPECTED_DEPENDENCIES}), "
        f"every async one listed and none blocking {problems[:3]}",
        count == ahc.EXPECTED_DEPENDENCIES == 3 and problems == [],
    )
    deps = ahc.dependencies_of(real)
    classes = {name: ahc.classify_dependency(fn) for (_, name), fn in deps.items()}
    check(
        "D",
        f"require_role truly_async, the size guard inert, the my-role guard a def ({classes})",
        classes
        == {
            "require_role.<locals>._dependency": "truly_async",
            "_reject_oversized_body": "inert",
            "_member_of_path_organization.<locals>._dependency": None,
        },
    )
    _, handler_problems = ahc.violations(real)
    check("D", f"the handler check still holds {handler_problems[:3]}", handler_problems == [])

    def role_lookup(*_: Any) -> Role:
        return Role.VIEWER

    def tenant_scoped_session_for() -> None:
        return None

    async def blocking_dep(request: Request) -> None:
        role_lookup("i", "s", ORG_A)

    async def awaits_then_blocks_dep(request: Request) -> None:
        await request.body()
        tenant_scoped_session_for()

    async def inert_dep(request: Request) -> None:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > 10:
            raise HTTPException(status_code=400)

    async def calls_unknown(request: Request) -> None:
        print("x")

    def plain_dep() -> None:
        return None

    async def outer(inner: None = Depends(blocking_dep)) -> None:
        return None

    async def aliased(request: Request) -> None:
        # The lookup under another name, after an await: no known blocking name is called.
        lookup = role_lookup
        await request.body()
        lookup("i", "s", ORG_A)

    async def generator_dep(request: Request) -> Any:
        role_lookup("i", "s", ORG_A)
        yield None

    class InstanceDep:
        async def __call__(self, request: Request) -> None:
            role_lookup("i", "s", ORG_A)

    async def partial_base(request: Request, scope: str) -> None:
        role_lookup("i", scope, ORG_A)

    demo = FastAPI()

    @demo.get("/a", dependencies=[Depends(outer)])
    def a() -> None:
        return None

    @demo.get("/b", dependencies=[Depends(awaits_then_blocks_dep), Depends(inert_dep)])
    def b() -> None:
        return None

    @demo.get("/c", dependencies=[Depends(plain_dep), Depends(calls_unknown)])
    def c() -> None:
        return None

    @demo.get(
        "/d",
        dependencies=[
            Depends(aliased),
            Depends(generator_dep),
            Depends(InstanceDep()),
            Depends(functools.partial(partial_base, scope="x")),
        ],
    )
    def d() -> None:
        return None

    here = ahc._module_of(part_d)
    found = {
        name: ahc.classify_dependency(fn) for (_, name), fn in ahc.dependencies_of(demo).items()
    }
    q = "part_d.<locals>."
    check(
        "D",
        f"dependencies classified -- a sub-dependency walked, a def not async, an aliased "
        f"lookup unknown, an async generator, a callable instance and a partial classified "
        f"({found})",
        found
        == {
            q + "outer": "inert",
            q + "blocking_dep": "no_await_db",
            q + "awaits_then_blocks_dep": "awaits_then_blocks",
            q + "inert_dep": "inert",
            q + "plain_dep": None,
            q + "calls_unknown": "unknown",
            q + "aliased": "unknown",
            q + "generator_dep": "no_await_db",
            q + "InstanceDep.__call__": "no_await_db",
            q + "partial_base": "no_await_db",
        },
    )
    listed = {(here, q + "inert_dep"): "inert"}
    _, unlisted = ahc.dependency_violations(demo, listed, None)
    check(
        "D",
        f"every unlisted async dependency is refused ({len(unlisted)})",
        len(unlisted) == 8 and all("is not listed" in p for p in unlisted),
    )
    _, blocking = ahc.dependency_violations(
        demo, {**listed, (here, q + "blocking_dep"): "no_await_db"}, None
    )
    check(
        "D",
        "a blocking class may not be listed for a dependency",
        any("only truly_async or inert" in p for p in blocking),
    )
    _, wrong = ahc.dependency_violations(
        demo, {**listed, (here, q + "awaits_then_blocks_dep"): "truly_async"}, None
    )
    check(
        "D",
        "a dependency listed truly_async whose body blocks is refused",
        any("listed truly_async, its body is awaits_then_blocks" in p for p in wrong),
    )
    _, stale = ahc.dependency_violations(demo, {**listed, (here, q + "plain_dep"): "inert"}, None)
    check(
        "D",
        "a listed dependency that is not async (or gone) is refused",
        any("no longer an async dependency" in p for p in stale),
    )
    _, miscount = ahc.dependency_violations(demo, listed, 99)
    check(
        "D",
        "the pinned dependency count is enforced",
        any("walked 10 distinct dependencies, expected 99" in p for p in miscount),
    )


# --------------------------------------------------------------------------------------- B, T
class HeldLookup:
    """A role lookup that answers each organization's role, holding organization A's answer
    until `release()`. It records the thread and organization of every call."""

    def __init__(self) -> None:
        self.release_a = threading.Event()
        self.a_entered = threading.Event()
        self.calls: list[tuple[str, uuid.UUID]] = []
        self.lock = threading.Lock()

    def __call__(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        with self.lock:
            self.calls.append((threading.current_thread().name, organization_id))
        if organization_id == ORG_A and subject == "held":
            self.a_entered.set()
            self.release_a.wait(HOLD_S * 3)
        if subject == f"admin-{organization_id}":
            return Role.ORGANIZATION_ADMIN
        if subject == "held" and organization_id == ORG_A:
            return Role.ORGANIZATION_ADMIN
        return None


def principal_from_header(request: Request) -> AuthenticatedPrincipal | None:
    subject = request.headers.get("x-subject")
    return (
        AuthenticatedPrincipal(issuer="https://idp.example", subject=subject) if subject else None
    )


def on_loop_require_role(role_lookup: Callable[..., Role | None]) -> Callable[..., Any]:
    """`require_role` as it was before LOOP-0: the lookup called on the loop. Used only for the
    required-RED half of B."""
    resolve = organization_id_from_path()

    async def _dependency(request: Request) -> AuthorizedContext:
        principal = principal_from_header(request)
        if principal is None:
            raise HTTPException(status_code=401, detail="not_authenticated")
        try:
            organization_id = resolve(request)
        except TenantResolutionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if request.method == "POST":
            await request.body()
        role = role_lookup(principal.issuer, principal.subject, organization_id)
        if role is None:
            raise HTTPException(status_code=403, detail="role_not_authorized")
        return AuthorizedContext(principal=principal, organization_id=organization_id, role=role)

    return _dependency


def build_app(lookup: HeldLookup, *, on_loop: bool = False) -> FastAPI:
    guard: Callable[..., Any]
    if on_loop:
        guard = on_loop_require_role(lookup)
    else:
        guard = require_role(
            frozenset(Role), principal_resolver=principal_from_header, role_lookup=lookup
        )
    member = my_role_routes._member_of_path_organization(
        principal_resolver=principal_from_header, role_lookup=lookup
    )
    guarded = Depends(guard)
    membered = Depends(member)
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/organizations/{organization_id}/things")
    def things(organization_id: uuid.UUID, ctx: AuthorizedContext = guarded) -> Any:
        return {"org": str(ctx.organization_id), "role": ctx.role.value}

    @app.post("/organizations/{organization_id}/things")
    def make(organization_id: uuid.UUID, ctx: AuthorizedContext = guarded) -> Any:
        return {"org": str(ctx.organization_id), "role": ctx.role.value}

    @app.get("/organizations/{organization_id}/me")
    def me(organization_id: uuid.UUID, ctx: AuthorizedContext = membered) -> Any:
        return {"org": str(ctx.organization_id), "role": ctx.role.value}

    return app


def serve(app: FastAPI) -> tuple[Any, threading.Thread, Callable[..., tuple[Any, Any, float]]]:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True, name="uvicorn-loop")
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    def request(
        method: str,
        path: str,
        *,
        subject: str | None = None,
        body: Any = None,
        timeout: float = IN_FLIGHT_S,
    ) -> tuple[Any, Any, float]:
        import http.client

        began = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        headers = {"Content-Type": "application/json"}
        if subject:
            headers["X-Subject"] = subject
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read() or b"null"), time.monotonic() - began
        except TimeoutError:
            return "timeout", None, time.monotonic() - began
        finally:
            conn.close()

    return server, thread, request


def while_a_is_held(*, on_loop: bool, a_route: str = "things") -> dict[str, tuple[Any, Any, float]]:
    """Holds organization A's lookup -- through `require_role` (`things`) or the my-role guard
    (`me`) -- and sends the other requests; returns their answers."""
    lookup = HeldLookup()
    server, thread, request = serve(build_app(lookup, on_loop=on_loop))
    a_path = f"/organizations/{ORG_A}/{a_route}"
    b = f"/organizations/{ORG_B}"
    results: dict[str, tuple[Any, Any, float]] = {}
    try:
        held: list[tuple[Any, Any, float]] = []
        a = threading.Thread(
            target=lambda: held.append(request("GET", a_path, subject="held", timeout=HOLD_S * 3))
        )
        a.start()
        lookup.a_entered.wait(5)
        results["A held"] = ("entered" if lookup.a_entered.is_set() else "not entered", None, 0)
        admin_b = f"admin-{ORG_B}"
        results["unguarded"] = request("GET", "/ping")
        results["guarded 401"] = request("GET", f"{b}/things")
        results["guarded 400"] = request("GET", "/organizations/not-a-uuid/things", subject=admin_b)
        results["B guarded GET"] = request("GET", f"{b}/things", subject=admin_b)
        results["B guarded POST"] = request(
            "POST", f"{b}/things", subject=admin_b, body={"organization_id": str(ORG_B)}
        )
        results["B mismatch 403"] = request(
            "POST", f"{b}/things", subject=admin_b, body={"organization_id": str(ORG_A)}
        )
        results["B my-role"] = request("GET", f"{b}/me", subject=admin_b)
        lookup.release_a.set()
        a.join(HOLD_S * 3)
        results["A after release"] = held[0] if held else ("no answer", None, 0)
    finally:
        lookup.release_a.set()
        server.should_exit = True
        thread.join(timeout=10)
    return results


def part_b() -> None:
    got = while_a_is_held(on_loop=False)
    check(
        "B",
        f"organization A's role lookup is held ({got['A held'][0]})",
        got["A held"][0] == "entered",
    )
    want = {
        "unguarded": 200,
        "guarded 401": 401,
        "guarded 400": 400,
        "B guarded GET": 200,
        "B guarded POST": 200,
        "B mismatch 403": 403,
        "B my-role": 200,
    }
    for name, status in want.items():
        answer, body, took = got[name]
        check(
            "B",
            f"while A's lookup is held, {name} is answered {answer} in {took:.2f} s "
            f"(bound {IN_FLIGHT_S} s)",
            answer == status and took < IN_FLIGHT_S,
        )
    detail = got["B mismatch 403"][1]
    check(
        "B",
        f"the tenant cross-check still refuses ({detail})",
        detail == {"detail": "tenant_mismatch"},
    )
    check(
        "B",
        f"B's guarded answers carry B's role ({got['B guarded GET'][1]}, {got['B my-role'][1]})",
        got["B guarded GET"][1] == {"org": str(ORG_B), "role": "organization_admin"}
        and got["B my-role"][1] == {"org": str(ORG_B), "role": "organization_admin"},
    )
    check(
        "B",
        f"A's request completes with its role once released ({got['A after release'][:2]})",
        got["A after release"][0] == 200
        and got["A after release"][1] == {"org": str(ORG_A), "role": "organization_admin"},
    )
    # The my-role guard held: A's lookup through `_member_of_path_organization` itself.
    me = while_a_is_held(on_loop=False, a_route="me")
    for name in ("unguarded", "B guarded GET", "B my-role"):
        answer, _, took = me[name]
        check(
            "B",
            f"while A's my-role lookup is held, {name} is answered {answer} in {took:.2f} s",
            answer == 200 and took < IN_FLIGHT_S,
        )
    check(
        "B",
        f"A's my-role completes with its role once released ({me['A after release'][:2]})",
        me["A held"][0] == "entered"
        and me["A after release"][0] == 200
        and me["A after release"][1] == {"org": str(ORG_A), "role": "organization_admin"},
    )
    # Required RED: the lookup on the loop (before LOOP-0) stalls organization B. A reduced copy of
    # the old guard (no capped body read, no body-tenant check): enough to show the stall; the real
    # revert is shown RED as a fault on rbac_middleware.py itself.
    before = while_a_is_held(on_loop=True)
    stalled = [
        n for n in ("B guarded GET", "B guarded POST", "unguarded") if before[n][0] == "timeout"
    ]
    check(
        "B",
        f"RED with the lookup on the loop: {stalled} not answered within {IN_FLIGHT_S} s "
        f"(unguarded {before['unguarded'][0]} in {before['unguarded'][2]:.2f} s)",
        set(stalled) == {"B guarded GET", "B guarded POST", "unguarded"},
    )


def part_t() -> None:
    lookup = HeldLookup()
    lookup.release_a.set()
    server, thread, request = serve(build_app(lookup))
    try:
        jobs = []
        for i in range(32):
            org = ORG_A if i % 2 else ORG_B
            other = ORG_B if i % 2 else ORG_A
            jobs.append((org, f"/organizations/{org}/things", f"admin-{org}"))
            jobs.append((other, f"/organizations/{other}/things", f"admin-{org}"))
        with ThreadPoolExecutor(16) as pool:
            answers = list(
                pool.map(lambda j: (j, request("GET", j[1], subject=j[2], timeout=10)), jobs)
            )
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    right = all(
        (status == 200 and body == {"org": str(org), "role": "organization_admin"})
        if subject == f"admin-{org}"
        else status == 403
        for (org, _, subject), (status, body, _) in answers
    )
    threads = {name for name, _ in lookup.calls}
    loop_thread = thread.name
    check(
        "T",
        f"{len(answers)} interleaved requests from two organizations: each its own role, the "
        f"other's refused; the lookups ran on {sorted(threads)[:3]}, never the loop's thread "
        f"({loop_thread})",
        right and len(answers) == 64 and loop_thread not in threads and threads,
    )
    orgs_seen = {org for _, org in lookup.calls}
    check(
        "T",
        "the lookup received the organization from the path as an argument",
        orgs_seen == {ORG_A, ORG_B},
    )


# --------------------------------------------------------------------------------------- E
class _Driver(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("driver error text")
        if sqlstate is not None:
            self.sqlstate = sqlstate


def part_e() -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import (
        DataError,
        IntegrityError,
        InterfaceError,
        OperationalError,
        ProgrammingError,
    )
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    state: dict[str, BaseException] = {}

    def lookup(_issuer: str, _subject: str, _organization_id: uuid.UUID) -> Role | None:
        raise state["raise"]

    guard = Depends(
        require_role(frozenset(Role), principal_resolver=principal_from_header, role_lookup=lookup)
    )
    member = Depends(
        my_role_routes._member_of_path_organization(
            principal_resolver=principal_from_header, role_lookup=lookup
        )
    )
    app = FastAPI()

    @app.get("/organizations/{organization_id}/things")
    def things(organization_id: uuid.UUID, ctx: AuthorizedContext = guard) -> Any:
        return {"role": ctx.role.value}

    @app.post("/organizations/{organization_id}/things")
    def make(organization_id: uuid.UUID, ctx: AuthorizedContext = guard) -> Any:
        return {"role": ctx.role.value}

    @app.get("/organizations/{organization_id}/me")
    def me(organization_id: uuid.UUID, ctx: AuthorizedContext = member) -> Any:
        return {"role": ctx.role.value}

    def op(sqlstate: str | None) -> OperationalError:
        return OperationalError("SELECT role FROM memberships", {}, _Driver(sqlstate))

    def refused() -> OperationalError:
        # A connection the pool could not open: SQLAlchemy raises it with no statement.
        return OperationalError(None, None, _Driver(None))

    import app.db.database_busy as _busy

    busy: Any = _busy
    for label, value in (
        ("a non-database error", RuntimeError("bug")),
        ("a pool timeout (busy, not unavailable)", PoolTimeoutError("QueuePool limit")),
    ):
        try:
            verdict: Any = busy.is_database_unavailable(value)
        except BaseException as caught:  # noqa: BLE001
            verdict = type(caught).__name__
        check("E", f"is_database_unavailable({label}) is {verdict}", verdict is False)
    lenient = TestClient(app, raise_server_exceptions=False)
    strict = TestClient(app, raise_server_exceptions=True)
    headers = {"x-subject": "user-a"}
    routes = (
        ("require_role GET", "get", f"/organizations/{ORG_A}/things", None),
        ("require_role POST", "post", f"/organizations/{ORG_A}/things", {"name": "x"}),
        ("my-role guard", "get", f"/organizations/{ORG_A}/me", None),
    )

    def call(client: Any, method: str, path: str, body: Any) -> Any:
        if method == "post":
            return client.post(path, headers=headers, json=body)
        return client.get(path, headers=headers)

    outages: tuple[tuple[str, BaseException, str], ...] = (
        ("a lock wait past the bound (55P03)", op("55P03"), "database_busy"),
        ("a statement past the bound (57014)", op("57014"), "database_busy"),
        ("no free pooled connection", PoolTimeoutError("QueuePool limit"), "database_busy"),
        ("a refused connection (no SQLSTATE, no statement)", refused(), "database_unavailable"),
        ("a lost connection (08006)", op("08006"), "database_unavailable"),
        ("a connection never made (08001)", op("08001"), "database_unavailable"),
        ("an administrator shutdown (57P01)", op("57P01"), "database_unavailable"),
        ("a crash shutdown (57P02)", op("57P02"), "database_unavailable"),
        ("a server still starting (57P03)", op("57P03"), "database_unavailable"),
        ("too many connections (53300)", op("53300"), "database_unavailable"),
        (
            "an invalidated connection",
            InterfaceError("SELECT", {}, _Driver("XX000"), connection_invalidated=True),
            "database_unavailable",
        ),
    )
    # FTF-LOOP0-F2: the guard path logs an unreachable database once, by type and SQLSTATE only.
    import logging

    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    keep = _Keep()
    logging.getLogger("app.db.database_busy").addHandler(keep)
    try:
        state["raise"] = refused()
        got = call(lenient, "get", f"/organizations/{ORG_A}/things", None)
        logged = [r.getMessage() for r in records]
        check(
            "E",
            f"the guard logs a refused connection once, without the driver message: {logged}",
            got.status_code == 503
            and len(records) == 1
            and records[0].levelno == logging.WARNING
            and "_Driver" in logged[0]
            and "driver error text" not in logged[0],
        )
    finally:
        logging.getLogger("app.db.database_busy").removeHandler(keep)
    for label, exc, code in outages:
        state["raise"] = exc
        for route, method, path, body in routes:
            got = call(lenient, method, path, body)
            check(
                "E",
                f"{route}: {label} answers {got.status_code} {got.text} "
                f"Retry-After={got.headers.get('retry-after')}",
                got.status_code == 503
                and got.json() == {"detail": code}
                and got.headers.get("retry-after") == "5",
            )
    # FTF-LOOP0-F2 (A6): a connection lost during the lookup's COMMIT is outcome-unknown: 503
    # database_outcome_unknown with no Retry-After.
    lost = OperationalError(None, None, _Driver("57P01"), connection_invalidated=True)
    lost.sovra_commit_outcome_unknown = True  # type: ignore[attr-defined]
    state["raise"] = lost
    got = call(lenient, "get", f"/organizations/{ORG_A}/things", None)
    check(
        "E",
        f"require_role: a connection lost during COMMIT answers {got.status_code} {got.text} "
        f"Retry-After={got.headers.get('retry-after')}",
        got.status_code == 503
        and got.json() == {"detail": "database_outcome_unknown"}
        and "retry-after" not in got.headers,
    )
    surfaces: tuple[tuple[str, BaseException], ...] = (
        ("an undefined table (42P01)", ProgrammingError("SELECT", {}, _Driver("42P01"))),
        ("an undefined column (42703)", ProgrammingError("SELECT", {}, _Driver("42703"))),
        ("a constraint (23505)", IntegrityError("SELECT", {}, _Driver("23505"))),
        ("a data error (22P02)", DataError("SELECT", {}, _Driver("22P02"))),
        # A client-side driver error (no server answer, but not a connection failure): a misused
        # query or a closed cursor is a bug, never an outage.
        (
            "a client-side programming error (no SQLSTATE)",
            ProgrammingError("SELECT", {}, _Driver(None)),
        ),
        (
            "a client-side interface error (no SQLSTATE)",
            InterfaceError("SELECT", {}, _Driver(None)),
        ),
        ("another operational SQLSTATE (40001)", op("40001")),
        # FTF-LOOP0-F2: no SQLSTATE on a live connection (a statement ran) is a bug, not an
        # outage -- e.g. psycopg's "another command is already in progress".
        ("a no-SQLSTATE error from a statement on a live connection", op(None)),
        ("a non-database error", RuntimeError("bug")),
    )
    for label, exc in surfaces:
        state["raise"] = exc
        for route, method, path, body in routes:
            got = call(lenient, method, path, body)
            try:
                call(strict, method, path, body)
                escaped: Any = "returned"
            except BaseException as caught:  # noqa: BLE001
                escaped = caught
            check(
                "E",
                f"{route}: {label} surfaces as itself ({got.status_code}, "
                f"{type(escaped).__name__})",
                got.status_code == 500 and escaped is exc,
            )


# --------------------------------------------------------------------------------------- G
def _direct_role_lookup_calls(source: str, name: str) -> list[str]:
    """Calls to a `role_lookup` (any name ending in `role_lookup`) outside
    `lookup_role_or_outage`, as `module:line`."""
    import ast

    tree = ast.parse(source)
    allowed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "lookup_role_or_outage":
            allowed |= {id(n) for n in ast.walk(node)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in allowed:
            continue
        func = node.func
        called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if called.endswith("role_lookup") and called not in {"build_role_lookup"}:
            found.append(f"{name}:{node.lineno}")
    return found


def part_g() -> None:
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from app.evaluation import evaluation_suite_routes as suites

    api = ROOT / "apps" / "api" / "app"
    direct = [
        hit
        for path in sorted(api.rglob("*.py"))
        for hit in _direct_role_lookup_calls(
            path.read_text(encoding="utf-8"), str(path.relative_to(api))
        )
    ]
    check(
        "G", f"no role lookup in apps/api bypasses lookup_role_or_outage ({direct})", direct == []
    )
    demo = "def f(role_lookup):\n    return role_lookup('i', 's', 'o')\n"
    check(
        "G",
        "the walk refuses a demo module that calls a role lookup directly",
        _direct_role_lookup_calls(demo, "demo.py") == ["demo.py:2"],
    )

    principal = AuthenticatedPrincipal(issuer="https://idp.example", subject="admin")
    ctx = AuthorizedContext(
        principal=principal, organization_id=ORG_A, role=Role.ORGANIZATION_ADMIN
    )
    for label, exc, want in (
        ("a lock wait past the bound", OperationalError("SELECT", {}, _Driver("55P03")), 503),
        ("a refused connection", OperationalError(None, None, _Driver(None)), 503),
        ("a programming error", ProgrammingError("SELECT", {}, _Driver("42P01")), None),
    ):

        def lookup(_i: str, _s: str, _o: uuid.UUID, exc: BaseException = exc) -> Role | None:
            raise exc

        member = suites._member_lookup_for(ctx, lookup)
        try:
            member(ORG_A, "reviewer")
            got: Any = "returned"
        except HTTPException as caught:
            got = (caught.status_code, caught.detail)
        except BaseException as caught:  # noqa: BLE001
            got = "itself" if caught is exc else type(caught).__name__
        expected = (
            (want, "database_busy" if "lock" in label else "database_unavailable")
            if want
            else "itself"
        )
        check("G", f"evaluation suite member lookup: {label} -> {got}", got == expected)


def main() -> int:
    part_d()
    part_b()
    part_t()
    part_e()
    part_g()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
