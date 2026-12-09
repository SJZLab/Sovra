#!/usr/bin/env python3
"""LOOP-0 -- role checks off the event loop, on a REAL server process and a REAL PostgreSQL.

The real `app.main:create_app` runs in its own uvicorn process (the production entry point,
infra/internal/factory/api.sh), connected to PostgreSQL 16 as the restricted `sovra_app` role,
with the product's session resolver (a signed `sovra_session` cookie) and the real membership
table. A second, owner session holds `LOCK TABLE memberships IN ACCESS EXCLUSIVE MODE`, so the
role lookup of a guarded request waits inside PostgreSQL -- the database holding it, not a stand-in.

Why a table lock: the role lookup is a plain SELECT, and under MVCC no row lock blocks a SELECT,
so PostgreSQL cannot hold one organization's lookup and not another's without changing a policy
or a schema (both out of scope). The lock holds EVERY role lookup; the proof is therefore that
everything not waiting on that lock is still answered. The per-organization case (organization A's
lookup held, organization B's guarded GET, POST and my-role answered) is proven on a real uvicorn
loop with the real guards in tests/tasks/test_loop_0.py part B.

H1 while organization A's guarded request waits on the lock (seen in pg_locks), the same process
   answers within IN_FLIGHT_S: an unguarded request (/auth/login), and guarded requests the guard
   settles before any lookup -- 401 with no session, 400 for a malformed organization, 403
   tenant_mismatch for a mutating body naming another organization -- and organization B's guarded
   request also waits on the lock, on its own thread (two waiters in pg_locks).
H2 once the lock is released, A and B each get exactly their own organization's projects and
   B's my-role answers B's role: authorization results unchanged.
H3 the thread pool at 40 (the default limiter): 40 guarded requests held by the lock. Reported,
   not capped (LOOP-2 / LOOP-5): how many wait inside PostgreSQL (the SQLAlchemy pool's
   connections) and how many wait for a pool connection; a refusal settled on the loop (401) is
   still answered; a request that needs a worker thread (the plain-`def` /auth/session) is not,
   until a thread frees; after the release every one of the 40 is answered 200.

With the fix reverted (the role lookup called on the loop) H1 is RED: the first held lookup stops
the loop, and nothing else is answered until the lock is released.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_loop_0_role_lookup_off_loop.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.auth import oidc_login  # noqa: E402
from app.auth.membership_store import grant_membership  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402

CID = "LOOP-0"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
API_ROOT = ROOT / "apps" / "api"
ISSUER = "https://idp.internal.example"
KEY = "loop0-signing-key-" + uuid.uuid4().hex
IN_FLIGHT_S = 2.0
POOL_LIMIT = 40  # anyio's default thread limiter (FastAPI / Starlette run_in_threadpool)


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


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cookie(subject: str) -> str:
    token, _csrf, _jti = oidc_login._issue_session_cookie(
        KEY.encode(), subject=subject, issuer=ISSUER, email=None
    )
    return token


def server_env(app_url: str) -> dict[str, str]:
    """The real app's configuration (as tests/tasks/test_ftf_0103a.py builds it), against the
    local PostgreSQL as sovra_app."""
    return {
        **os.environ,
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": ISSUER,
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": "https://factory.internal.example/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "https://idp.internal.example/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "https://idp.internal.example/token",
        "SOVRA_OIDC_JWKS_URI": "https://idp.internal.example/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "https://factory.internal.example",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": KEY,
        "PYTHONDONTWRITEBYTECODE": "1",
        # The repository root holds `packages/` (as /srv/sovra does in production).
        "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])),
    }


class Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def __call__(
        self,
        method: str,
        path: str,
        *,
        session: str | None = None,
        body: Any = None,
        timeout: float = IN_FLIGHT_S,
    ) -> tuple[Any, Any, float]:
        began = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Content-Type": "application/json"}
        if session:
            headers["Cookie"] = f"{SESSION_COOKIE_NAME}={session}"
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                parsed = json.loads(raw or b"null")
            except ValueError:
                parsed = raw[:120]
            return response.status, parsed, time.monotonic() - began
        except TimeoutError:
            return "timeout", None, time.monotonic() - began
        finally:
            conn.close()


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-200:]})", result.returncode == 0)
    if result.returncode == 0:
        _run(migration_url, p1._app_role_url(migration_url, app_password))
    _finish()


def _run(migration_url: str, app_url: str) -> None:
    owner = create_engine(migration_url)
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [Organization(name=f"Loop0 {n}", slug=f"loop0-{n}-{suffix}") for n in ("a", "b")]
        session.add_all(orgs)
        session.flush()
        spaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(spaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"loop0-{n}",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            for o, w, n in zip(orgs, spaces, ("a", "b"), strict=True)
        ]
        session.add_all(projects)
        session.flush()
        for org, subject in ((orgs[0], f"loop0-a-{suffix}"), (orgs[1], f"loop0-b-{suffix}")):
            grant_membership(
                session,
                organization_id=org.id,
                issuer=ISSUER,
                subject=subject,
                role="organization_admin",
            )
        session.commit()
        org_a, org_b = str(orgs[0].id), str(orgs[1].id)
        project_a, project_b = str(projects[0].id), str(projects[1].id)
    a_session, b_session = cookie(f"loop0-a-{suffix}"), cookie(f"loop0-b-{suffix}")

    port = free_port()
    log = (Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"loop0-uvicorn-{suffix}.log").open("w")
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-server-header",
        ],
        cwd=API_ROOT,
        env=server_env(app_url),
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    request = Client(port)
    try:
        for _ in range(300):
            if server.poll() is not None:
                break
            try:
                if request("GET", "/auth/login", timeout=1)[0] in (302, 307, 200, 400):
                    break
            except OSError:
                pass
            time.sleep(0.1)
        alive = server.poll() is None
        check(f"the real app serves in its own process (pid {server.pid}, alive {alive})", alive)
        if not alive:
            return
        _holds(owner, request, org_a, org_b, project_a, project_b, a_session, b_session)
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()


def _waiting(owner: Any) -> int:
    with owner.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                    "WHERE c.relname = 'memberships' AND NOT l.granted"
                )
            ).scalar_one()
        )


def _until(predicate: Any, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _holds(
    owner: Any,
    request: Client,
    org_a: str,
    org_b: str,
    project_a: str,
    project_b: str,
    a_session: str,
    b_session: str,
) -> None:
    projects = "/api/v1/organizations/{}/projects"
    # ---- H1: the lock holds A's lookup; everything else is answered ----------------------------
    holder = owner.connect()
    lock = holder.begin()
    holder.execute(text("LOCK TABLE memberships IN ACCESS EXCLUSIVE MODE"))
    background: dict[str, tuple[Any, Any, float]] = {}

    def send(name: str, *args: Any, **kwargs: Any) -> threading.Thread:
        thread = threading.Thread(
            target=lambda: background.__setitem__(name, request(*args, timeout=60, **kwargs))
        )
        thread.start()
        return thread

    try:
        a_thread = send("A", "GET", projects.format(org_a), session=a_session)
        held = _until(lambda: _waiting(owner) >= 1, 10)
        check(f"H1 organization A's role lookup waits on the lock in PostgreSQL ({held})", held)
        probes = {
            "unguarded /auth/login": request("GET", "/auth/login"),
            "guarded, no session -> 401": request("GET", projects.format(org_b)),
            "guarded, malformed organization -> 400": request(
                "GET", projects.format("not-a-uuid"), session=b_session
            ),
            "guarded, body names another organization -> 403": request(
                "POST",
                projects.format(org_b),
                session=b_session,
                body={"organization_id": org_a, "name": "x"},
            ),
        }
        want = {
            "unguarded /auth/login": (302, 307),
            "guarded, no session -> 401": (401,),
            "guarded, malformed organization -> 400": (400,),
            "guarded, body names another organization -> 403": (403,),
        }
        for name, (status, body, took) in probes.items():
            check(
                f"H1 while A's lookup is held, {name}: {status} in {took:.2f} s "
                f"(bound {IN_FLIGHT_S} s) {body if status not in want[name] else ''}",
                status in want[name] and took < IN_FLIGHT_S,
            )
        mismatch = probes["guarded, body names another organization -> 403"][1]
        check(
            f"H1 the refusal is tenant_mismatch ({mismatch})",
            mismatch == {"detail": "tenant_mismatch"},
        )
        b_thread = send("B", "GET", projects.format(org_b), session=b_session)
        b_my = send(
            "B my-role",
            "GET",
            f"/api/v1/organizations/{org_b}/projects/{project_b}/my-role",
            session=b_session,
        )
        both = _until(lambda: _waiting(owner) >= 3, 10)
        check(
            f"H1 B's guarded requests wait on the lock too, each on its own thread "
            f"({_waiting(owner)} waiters), and the loop still answers "
            f"({request('GET', '/auth/login')[0]})",
            both and request("GET", "/auth/login")[0] in (302, 307),
        )
    finally:
        lock.commit()
        holder.close()
    for thread in (a_thread, b_thread, b_my):
        thread.join(60)

    # ---- H2: authorization unchanged ----------------------------------------------------------
    def names(answer: tuple[Any, Any, float]) -> list[str]:
        body = answer[1]
        items = body.get("items", body) if isinstance(body, dict) else body
        return sorted(p.get("id") for p in items) if isinstance(items, list) else [str(body)]

    check(
        f"H2 A, released, sees exactly its own project "
        f"({background['A'][0]}, {names(background['A'])})",
        background["A"][0] == 200 and names(background["A"]) == [project_a],
    )
    check(
        f"H2 B sees exactly its own project ({background['B'][0]}, {names(background['B'])})",
        background["B"][0] == 200 and names(background["B"]) == [project_b],
    )
    my_role = background["B my-role"]
    check(
        f"H2 B's my-role is B's role ({my_role[0]}, {my_role[1]})",
        my_role[0] == 200
        and isinstance(my_role[1], dict)
        and my_role[1].get("role") == "organization_admin",
    )
    cross = request("GET", projects.format(org_a), session=b_session)
    check(f"H2 B on A's organization is refused ({cross[0]}, {cross[1]})", cross[0] == 403)

    # ---- H3: the thread pool at 40 held lookups -----------------------------------------------
    holder = owner.connect()
    lock = holder.begin()
    holder.execute(text("LOCK TABLE memberships IN ACCESS EXCLUSIVE MODE"))
    pool = ThreadPoolExecutor(POOL_LIMIT)
    try:
        held_requests = [
            pool.submit(request, "GET", projects.format(org_a), session=a_session, timeout=90)
            for _ in range(POOL_LIMIT)
        ]
        _until(lambda: _waiting(owner) >= 15, 15)
        time.sleep(1.0)
        in_postgres = _waiting(owner)
        with owner.connect() as conn:
            app_connections = int(
                conn.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE usename = 'sovra_app'")
                ).scalar_one()
            )
        refusal = request("GET", projects.format(org_a))
        needs_thread = request("GET", "/auth/session", session=a_session, timeout=3)
        # Measured: the waiters in pg_locks and the API's connections in pg_stat_activity.
        # Inferred, not measured: the remaining requests hold a worker thread while waiting for a
        # pool connection (SQLAlchemy QueuePool 5 + 10 overflow; after pool_timeout, 30 s, they
        # would fail -- not exercised here: the lock is released sooner).
        print(
            f"     [{CID}] H3 measured: {POOL_LIMIT} guarded requests held; {in_postgres} lookups "
            f"wait on the lock inside PostgreSQL, the API holds {app_connections} connections "
            f"(pool 5 + 10 overflow); inferred: {POOL_LIMIT - in_postgres} hold a worker thread "
            f"waiting for a pool connection. A 401 settled on the loop: {refusal[0]} in "
            f"{refusal[2]:.2f} s; /auth/session (plain def, needs a worker thread): "
            f"{needs_thread[0]} after {needs_thread[2]:.2f} s",
            flush=True,
        )
        check(
            f"H3 at {POOL_LIMIT} held lookups a refusal settled on the loop is still answered "
            f"({refusal[0]} in {refusal[2]:.2f} s); {in_postgres} lookups wait in PostgreSQL on "
            f"the pool's {app_connections} connections",
            refusal[0] == 401
            and refusal[2] < IN_FLIGHT_S
            and in_postgres == 15
            and app_connections == 15,
        )
        check(
            f"H3 (reported; expected to flip when LOOP-5 sizes the pool and limiter) a request "
            f"that needs a worker thread waits while all {POOL_LIMIT} are held: /auth/session "
            f"{needs_thread[0]} after {needs_thread[2]:.2f} s",
            needs_thread[0] == "timeout",
        )
    finally:
        lock.commit()
        holder.close()
    answers = [f.result() for f in held_requests]
    pool.shutdown()
    statuses: dict[Any, int] = {}
    for status, _, _ in answers:
        statuses[status] = statuses.get(status, 0) + 1
    check(
        f"H3 after the release every one of the {POOL_LIMIT} is answered 200 ({statuses})",
        statuses == {200: POOL_LIMIT},
    )


def _finish() -> None:
    if FAILURES:
        print(f"{CID} role lookups off the loop on the real API: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} role lookups off the loop on the real API: all checks passed")


if __name__ == "__main__":
    main()
