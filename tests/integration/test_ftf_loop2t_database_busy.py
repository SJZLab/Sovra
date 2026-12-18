#!/usr/bin/env python3
"""FTF-LOOP-2-T -- a bounded lock wait in the API process, on a real uvicorn server and a real
PostgreSQL 16 (as sovra_app).

M  the REAL `app.main.create_app()` (fresh process, non-production settings, its database URL
   pointed at this PostgreSQL): every session of its engine runs under `lock_timeout` = 5 s and
   `statement_timeout` = 30 s (FTF-LOOP-2-T-F1; `SHOW` on a connection of that engine), and the
   app carries the database_busy handlers -- the wiring itself, not a copy of it.
L  a row lock held by another transaction for longer than the bound: a PATCH that must update
   that row answers 503 `database_busy` with `Retry-After: 5` in about 5 s (never a 500, never a
   hang); the row is unchanged; once the lock is released the same PATCH succeeds (200).
S  FTF-LOOP-2-T-F1: a statement past `statement_timeout` (the API's own connect options, the bounds
   swapped for the test so the statement bound, 2 s, comes before the lock bound, 60 s): a PATCH
   waiting on a held row lock is cancelled at 2 s (SQLSTATE 57014) and answers 503
   `database_busy` with `Retry-After: 5`; the row is unchanged.
P  the pool exhausted (an engine of one connection, pool_timeout 2 s, the API's lock options):
   while the one connection waits on the held lock, another organization's request on the same
   route (target create, which runs off the event loop since FTF-LOOP1B3) gets no connection and
   answers 503 `database_busy` within the pool bound -- never a hang; the waiting create (blocked
   on another transaction's uncommitted insert of the same display name) answers 503
   `database_busy` at the lock bound, and succeeds once that transaction is gone.

C  FTF-LOOP-2-T-F3: the real OIDC sign-in callback (its router behind the database_busy handlers,
   the real membership lookup on the app role; only the identity provider's token step is
   stubbed): with the table locked by another transaction past the lock bound, and with the only
   pooled connection taken, the callback answers 303 to the web origin's `/?login=database_busy`
   (`allowed_origin`) with no session
   cookie; once both are released the same sign-in succeeds (302 with a session cookie); with
   the database unreachable (FTF-LOOP0-F2) it answers 303 to `/?login=database_unavailable`.

R  FTF-LOOP-0-F1: database outages during `require_role`'s role lookup, on the real target
   connection router with the real `build_role_lookup` and NO app-level database handler (so a
   typed answer is the guard's own): a refused connection (nothing listening) and a backend
   terminated mid-lookup (57P01) answer 503 `database_unavailable`; `memberships` locked past
   the lock bound (55P03), a lookup cancelled at the statement bound (57014, bounds swapped as in
   S) and an exhausted pool answer 503 `database_busy`; all with `Retry-After: 5`. A programming
   error (the lookup's table missing from the search path, 42P01) is still a 500; once released
   the same request succeeds. FTF-LOOP0-F2: outside the guards, the app-level handler answers a
   refused connection as the same 503 `database_unavailable`; a backend terminated during COMMIT
   (a deferred trigger holds it) answers 503 `database_outcome_unknown` with no Retry-After, and
   the same termination on the INSERT before COMMIT answers `database_unavailable` with it.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2t_database_busy.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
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

from fastapi import FastAPI, Request  # noqa: E402
from packages.security.boundary_database import create_platform_engine  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.db.database_busy import (  # noqa: E402
    api_engine_connect_args,
    install_database_busy_handler,
)
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.target_application_connection_routes import (  # noqa: E402
    build_target_application_connection_router,
)

CID = "FTF-LOOP-2-T"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.db.database_busy",
    "apps.api.app.main",
    "apps.api.app.auth.oidc_login",
    "apps.api.app.auth.rbac_middleware",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop2t.example"
HOLD_S = 8.0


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


def request(
    port: int, method: str, path: str, *, subject: str, body: object = None, timeout: float = 30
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


_MAIN_ENV = {
    "SOVRA_ENVIRONMENT": "staging",
    "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
    "SOVRA_PRIVACY_POLICY": "standard",
    "SOVRA_TLS_VERIFY": "true",
    "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
    "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
    "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
    "SOVRA_OIDC_ISSUER": "http://idp.internal.example",
    "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
    "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
    "SOVRA_OIDC_REDIRECT_URI": "http://factory.internal.example/auth/callback",
    "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.internal.example/authorize",
    "SOVRA_OIDC_TOKEN_ENDPOINT": "http://idp.internal.example/token",
    "SOVRA_OIDC_JWKS_URI": "http://idp.internal.example/jwks",
    "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
    "SOVRA_OIDC_ALLOWED_ORIGIN": "http://factory.internal.example",
    "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
    "SOVRA_SESSION_SIGNING_KEY_VALUE": "not-a-real-signing-key",
}
_MAIN_SCRIPT = f"""
import gc, json, sys
sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / "apps" / "api")!r}]
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError
from app.main import create_app
app = create_app()
engines = [o for o in gc.get_objects() if isinstance(o, Engine)]
settings = []
statements = []
for engine in engines:
    with engine.connect() as conn:
        settings.append(conn.exec_driver_sql("SHOW lock_timeout").scalar())
        statements.append(conn.exec_driver_sql("SHOW statement_timeout").scalar())
print(json.dumps({{
    "engines": len(engines),
    "lock_timeouts": settings,
    "statement_timeouts": statements,
    "handlers": sorted(
        k.__name__ for k in app.exception_handlers if k in (DBAPIError, PoolTimeoutError)
    ),
}}))
"""


def part_m(app_url: str) -> None:
    base = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
    proc = subprocess.run(
        [sys.executable, "-c", _MAIN_SCRIPT],
        env={**base, **_MAIN_ENV, "SOVRA_DATABASE_URL": app_url},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    try:
        got = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        got = {"error": (proc.stderr or proc.stdout)[-300:]}
    check(
        f"M the real create_app(): its engine runs under lock_timeout 5 s and statement_timeout "
        f"30 s, and the app answers a "
        f"busy database with its handlers ({got})",
        got.get("engines") == 1
        and got.get("lock_timeouts") == ["5s"]
        and got.get("statement_timeouts") == ["30s"]
        and got.get("handlers") == ["DBAPIError", "TimeoutError"],
    )


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-200:]})", result.returncode == 0)
    if result.returncode == 0:
        app_url = p1._app_role_url(migration_url, app_password)
        part_m(app_url)
        _run(migration_url, app_url)
        part_c(migration_url, app_url)
        part_r(migration_url, app_url)
    _finish()


def part_c(migration_url: str, app_url: str) -> None:
    from fastapi.testclient import TestClient

    import app.auth.oidc_login as _oidc
    from app.auth.membership_store import build_membership_status_lookup
    from app.auth.oidc_settings import OidcSettings

    oidc: Any = _oidc
    owner = create_engine(migration_url)
    suffix = uuid.uuid4().hex[:8]
    _org, _project, subject = _seed(owner, f"c{suffix}")
    settings = OidcSettings(
        issuer=ISSUER,
        client_id="factory",
        client_secret_ref="secret://oidc/client-secret",
        redirect_uri="http://testserver/auth/callback",
        authorization_endpoint=f"{ISSUER}/authorize",
        token_endpoint=f"{ISSUER}/token",
        jwks_uri=f"{ISSUER}/jwks",
        session_signing_key_secret_ref="secret://session/signing-key",
        allowed_origin="http://localhost:3000",
        post_login_redirect_path="/",
        session_ttl_seconds=900,
    )
    claims = oidc.IdTokenClaims(
        issuer=ISSUER,
        subject=subject,
        audience="factory",
        expires_at=2_000_000_000,
        email=None,
        name=None,
    )
    replaced = {
        "exchange_code_for_tokens": lambda *_a, **_k: {"id_token": "t"},
        "fetch_jwks": lambda *_a, **_k: {},
        "validate_id_token": lambda *_a, **_k: claims,
    }
    saved = {n: getattr(oidc, n) for n in replaced}
    for n, v in replaced.items():
        setattr(oidc, n, v)
    # One pooled connection, a 2 s pool bound, the API's own lock and statement options.
    small = create_platform_engine(
        app_url,
        connect_args=api_engine_connect_args(),
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    try:
        app = FastAPI()
        install_database_busy_handler(app)
        app.include_router(
            oidc.build_oidc_login_router(
                settings,
                client_secret="s",
                signing_key=b"k" * 32,
                membership_lookup=build_membership_status_lookup(sessionmaker(bind=small)),
            )
        )
        client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)

        def sign_in() -> tuple[Any, float]:
            login = client.get("/auth/login", follow_redirects=False)
            query = login.headers["location"].split("?", 1)[1]
            st = dict(kv.split("=", 1) for kv in query.split("&"))["state"]
            started = time.monotonic()
            got = client.get(f"/auth/callback?code=c&state={st}", follow_redirects=False)
            return got, time.monotonic() - started

        def session_set(got: Any) -> bool:
            return any(c.startswith("sovra_session=") for c in got.headers.get_list("set-cookie"))

        lock_conn = owner.connect()
        lock_tx = lock_conn.begin()
        lock_conn.execute(text("LOCK TABLE memberships IN ACCESS EXCLUSIVE MODE"))
        try:
            got, elapsed = sign_in()
        finally:
            lock_tx.rollback()
            lock_conn.close()
        check(
            f"C with memberships locked past the lock bound the callback answers "
            f"{got.status_code} -> {got.headers.get('location')} in {elapsed:.1f}s, "
            f"session cookie {session_set(got)}",
            got.status_code == 303
            and got.headers.get("location") == "http://localhost:3000/?login=database_busy"
            and not session_set(got)
            and 4.5 <= elapsed < 8.0,
        )
        held = small.connect()
        try:
            got, elapsed = sign_in()
        finally:
            held.close()
        check(
            f"C with the only pooled connection taken the callback answers {got.status_code} -> "
            f"{got.headers.get('location')} in {elapsed:.1f}s (pool bound 2s), session cookie "
            f"{session_set(got)}",
            got.status_code == 303
            and got.headers.get("location") == "http://localhost:3000/?login=database_busy"
            and not session_set(got)
            and 1.5 <= elapsed < 4.0,
        )
        got, _elapsed = sign_in()
        check(
            f"C once both are released the same sign-in succeeds: {got.status_code} -> "
            f"{got.headers.get('location')}, session cookie {session_set(got)}",
            got.status_code == 302
            and got.headers.get("location") == "http://localhost:3000/"
            and session_set(got),
        )
        # FTF-LOOP0-F2: a database the API cannot reach (nothing listens on its port) lands on
        # the front door's own unavailable notice, with no session.
        import socket

        from sqlalchemy.engine import make_url

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        dead = create_platform_engine(
            make_url(app_url).set(host="127.0.0.1", port=dead_port).render_as_string(False),
            connect_args=api_engine_connect_args(),
        )
        try:
            dead_app = FastAPI()
            install_database_busy_handler(dead_app)
            dead_app.include_router(
                oidc.build_oidc_login_router(
                    settings,
                    client_secret="s",
                    signing_key=b"k" * 32,
                    membership_lookup=build_membership_status_lookup(sessionmaker(bind=dead)),
                )
            )
            client = TestClient(
                dead_app, base_url="https://testserver", raise_server_exceptions=False
            )
            got, _elapsed = sign_in()
        finally:
            dead.dispose()
        check(
            f"C with the database unreachable the callback answers {got.status_code} -> "
            f"{got.headers.get('location')}, session cookie {session_set(got)}",
            got.status_code == 303
            and got.headers.get("location") == "http://localhost:3000/?login=database_unavailable"
            and not session_set(got),
        )
    finally:
        for n, v in saved.items():
            setattr(oidc, n, v)
        small.dispose()
        owner.dispose()


def _commit_loss(owner: Any, app_url: str) -> None:
    from fastapi.testclient import TestClient

    table = f"loop0f2_commit_probe_{uuid.uuid4().hex[:8]}"
    with owner.begin() as conn:
        conn.execute(text(f"CREATE TABLE {table} (x int)"))
        conn.execute(
            text(
                f"CREATE FUNCTION {table}_slow() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN PERFORM pg_sleep(4); RETURN NULL; END $$"
            )
        )
        conn.execute(
            text(
                f"CREATE CONSTRAINT TRIGGER slow AFTER INSERT ON {table} DEFERRABLE INITIALLY "
                f"DEFERRED FOR EACH ROW EXECUTE FUNCTION {table}_slow()"
            )
        )
        conn.execute(text(f"GRANT INSERT ON {table} TO sovra_app"))
    engine = create_platform_engine(app_url, connect_args=api_engine_connect_args())
    # Autocommit: pg_stat_activity is a per-transaction snapshot, so each poll must be fresh.
    signaller = create_engine(app_url, isolation_level="AUTOCOMMIT").connect()
    app = FastAPI()
    install_database_busy_handler(app)
    factory = sessionmaker(bind=engine)

    @app.post("/write")
    def write() -> dict[str, bool]:
        with factory() as session:
            session.execute(text(f"INSERT INTO {table} VALUES (1)"))
            session.commit()
        return {"ok": True}

    def terminate_when(query: str) -> Any:
        for _ in range(60):
            pid = signaller.execute(
                text(
                    "SELECT pid FROM pg_stat_activity WHERE usename = current_user "
                    "AND query = :q AND state = 'active' AND pid <> pg_backend_pid()"
                ),
                {"q": query},
            ).scalar()
            if pid is not None:
                signaller.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                return pid
            time.sleep(0.1)
        return None

    client = TestClient(app, raise_server_exceptions=False)
    try:
        with ThreadPoolExecutor(1) as pool:
            killer = pool.submit(terminate_when, "COMMIT")
            got = client.post("/write")
            pid = killer.result(timeout=30)
        check(
            f"R a backend terminated during COMMIT (pid {pid}) answers {got.status_code} "
            f"{got.text} Retry-After={got.headers.get('retry-after')}",
            pid is not None
            and got.status_code == 503
            and got.json() == {"detail": "database_outcome_unknown"}
            and "retry-after" not in got.headers,
        )
        with owner.begin() as conn:
            conn.execute(text(f"DROP TRIGGER slow ON {table}"))
            conn.execute(
                text(
                    f"CREATE OR REPLACE FUNCTION {table}_slow() RETURNS trigger LANGUAGE "
                    "plpgsql AS $$ BEGIN RETURN NULL; END $$"
                )
            )
            conn.execute(
                text(
                    f"CREATE FUNCTION {table}_hold() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$ BEGIN PERFORM pg_sleep(4); RETURN NEW; END $$"
                )
            )
            conn.execute(
                text(
                    f"CREATE TRIGGER hold BEFORE INSERT ON {table} FOR EACH ROW "
                    f"EXECUTE FUNCTION {table}_hold()"
                )
            )
        with ThreadPoolExecutor(1) as pool:
            killer = pool.submit(terminate_when, f"INSERT INTO {table} VALUES (1)")
            got = client.post("/write")
            pid = killer.result(timeout=30)
        check(
            f"R the same termination on the INSERT, before COMMIT (pid {pid}), answers "
            f"{got.status_code} {got.text} Retry-After={got.headers.get('retry-after')}",
            pid is not None
            and got.status_code == 503
            and got.json() == {"detail": "database_unavailable"}
            and got.headers.get("retry-after") == "5",
        )
    finally:
        signaller.close()
        engine.dispose()
        with owner.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
            conn.execute(text(f"DROP FUNCTION IF EXISTS {table}_slow()"))
            conn.execute(text(f"DROP FUNCTION IF EXISTS {table}_hold()"))


def _commit_loss_before_commit(owner: Any, app_url: str, org_id: uuid.UUID) -> None:
    """FTF-LOOP0-F3: the backend is terminated after the route's statements and before its
    COMMIT, so the COMMIT itself is what fails on a real PostgreSQL. Only whether the transaction
    may have written decides the answer."""
    import queue

    from fastapi.testclient import TestClient
    from sqlalchemy import Column, Integer, event
    from sqlalchemy.orm import DeclarativeBase

    from app.db.database_busy import statement_may_write as busy_may_write
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for

    table = f"loop0f3_rows_{uuid.uuid4().hex[:8]}"
    with owner.begin() as conn:
        conn.execute(text(f"CREATE TABLE {table} (id int PRIMARY KEY)"))
        conn.execute(text(f"GRANT SELECT, INSERT ON {table} TO sovra_app"))

    class _Base(DeclarativeBase):
        pass

    row = type("_Row", (_Base,), {"__tablename__": table, "id": Column(Integer, primary_key=True)})
    engine = create_platform_engine(app_url, connect_args=api_engine_connect_args())
    signaller = create_engine(app_url, isolation_level="AUTOCOMMIT").connect()
    factory = sessionmaker(bind=engine)
    app = FastAPI()
    install_database_busy_handler(app)
    pids: queue.Queue[int] = queue.Queue()
    killed = threading.Event()
    sent: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        sent.append(statement)

    def hand_over_then_commit(session: Session) -> None:
        pids.put(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
        killed.wait(20)
        session.commit()

    @app.get("/read")
    def read() -> dict[str, int]:
        # The real tenant-scoped path: it sets the organization with set_config and commits on
        # exit; the route also issues a transaction-local SET, as request context does.
        with tenant_scoped_session_for(factory, TenantContext(org_id)) as session:
            session.execute(text("SET LOCAL statement_timeout = '30s'"))
            count = session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            pids.put(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
            killed.wait(20)
        return {"count": count}

    @app.post("/write")
    def write() -> dict[str, bool]:
        with factory() as session:
            session.add(row(id=1))
            session.flush()
            hand_over_then_commit(session)
        return {"ok": True}

    def terminate() -> int:
        pid = pids.get(timeout=20)
        signaller.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
        for _ in range(100):
            alive = signaller.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
            ).scalar_one()
            if not alive:
                break
            time.sleep(0.05)
        killed.set()
        return int(pid)

    client = TestClient(app, raise_server_exceptions=False)
    try:
        for method, path, code, retry in (
            ("get", "/read", "database_unavailable", "5"),
            ("post", "/write", "database_outcome_unknown", None),
        ):
            killed.clear()
            sent.clear()
            with ThreadPoolExecutor(1) as pool:
                killer = pool.submit(terminate)
                got = getattr(client, method)(path)
                pid = killer.result(timeout=30)
            check(
                f"R FTF-LOOP0-F3: {method.upper()} {path} with its backend (pid {pid}) terminated "
                f"before COMMIT answers {got.status_code} {got.text} "
                f"Retry-After={got.headers.get('retry-after')}",
                got.status_code == 503
                and got.json() == {"detail": code}
                and got.headers.get("retry-after") == retry,
            )
            if path == "/read":
                context = [q for q in sent if "set_config" in q or q.startswith("SET LOCAL")]
                check(
                    f"R FTF-LOOP0-F3: the GET went through the tenant-scoped session: it sent "
                    f"{len(context)} context statement(s) (set_config and SET LOCAL) and no write",
                    any("set_config" in q for q in context)
                    and any(q.startswith("SET LOCAL") for q in context)
                    and not any(busy_may_write(q) for q in sent),
                )
    finally:
        signaller.close()
        engine.dispose()
        with owner.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


def part_r(migration_url: str, app_url: str) -> None:
    import socket

    from sqlalchemy.engine import make_url

    import app.db.database_busy as busy_module

    owner = create_engine(migration_url)
    suffix = uuid.uuid4().hex[:8]
    org_id, project_id, admin = _seed(owner, f"r{suffix}")
    targets = f"/api/v1/organizations/{org_id}/projects/{project_id}/target-connections"

    def guarded(engine: Any) -> Any:
        return p1._running_app(_app(sessionmaker(bind=engine), app_handlers=False))

    def answer(port: int) -> tuple[Any, Any, dict[str, str], float]:
        return request(port, "GET", targets, subject=admin)

    def typed(code: str, got: tuple[Any, Any, dict[str, str], float]) -> bool:
        status, payload, headers, _elapsed = got
        return status == 503 and payload == {"detail": code} and headers.get("retry-after") == "5"

    def locked_memberships() -> tuple[Any, Any]:
        conn = owner.connect()
        tx = conn.begin()
        conn.execute(text("LOCK TABLE memberships IN ACCESS EXCLUSIVE MODE"))
        return conn, tx

    # A refused connection: nothing listens on the port the engine points at.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
    dead = create_platform_engine(
        make_url(app_url).set(host="127.0.0.1", port=dead_port).render_as_string(False),
        connect_args=api_engine_connect_args(),
    )
    with guarded(dead) as base:
        got = answer(int(base.rsplit(":", 1)[1]))
    dead.dispose()
    check(
        f"R a refused connection answers {got[0]} {got[1]} Retry-After={got[2].get('retry-after')}",
        typed("database_unavailable", got),
    )

    # FTF-LOOP0-F2 (A6): a backend terminated while its COMMIT is in flight (a deferred trigger
    # holds the commit) -- the real handle_error tag -- answers 503 database_outcome_unknown with
    # no Retry-After; the same termination on a statement before COMMIT is database_unavailable
    # with Retry-After.
    _commit_loss(owner, app_url)
    # FTF-LOOP0-F3: a commit lost with a read-only transaction changed nothing (retry is safe);
    # one lost after an ORM flush may have landed (no Retry-After).
    _commit_loss_before_commit(owner, app_url, org_id)

    # FTF-LOOP0-F2: outside the role guards, the app-level handler answers the same outage: a
    # route that reads the database through the API's own handlers (no guard) on the dead engine.
    from fastapi.testclient import TestClient

    plain = FastAPI()
    install_database_busy_handler(plain)
    dead_factory = sessionmaker(bind=dead)

    @plain.get("/read")
    def read() -> dict[str, int]:
        with dead_factory() as session:
            return {"one": int(session.execute(text("SELECT 1")).scalar_one())}

    answered = TestClient(plain, raise_server_exceptions=False).get("/read")
    check(
        f"R outside the guards a refused connection answers {answered.status_code} "
        f"{answered.text} Retry-After={answered.headers.get('retry-after')}",
        answered.status_code == 503
        and answered.json() == {"detail": "database_unavailable"}
        and answered.headers.get("retry-after") == "5",
    )

    api_engine = create_platform_engine(app_url, connect_args=api_engine_connect_args())
    with guarded(api_engine) as base:
        port = int(base.rsplit(":", 1)[1])
        # memberships locked past the lock bound (55P03).
        conn, tx = locked_memberships()
        try:
            got = answer(port)
        finally:
            tx.rollback()
            conn.close()
        check(
            f"R memberships locked past the lock bound answers {got[0]} {got[1]} in "
            f"{got[3]:.1f}s",
            typed("database_busy", got) and 4.5 <= got[3] < 8.0,
        )
        # A backend terminated while its lookup waits (57P01). The app role finds and signals its
        # own backend (a role may see and terminate its own sessions; no superuser needed).
        conn, tx = locked_memberships()
        signaller = create_engine(app_url).connect()
        try:
            with ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(answer, port)
                pid = None
                for _ in range(40):
                    pid = signaller.execute(
                        text(
                            "SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                            "AND datname = current_database() AND pid <> pg_backend_pid()"
                        )
                    ).scalar()
                    if pid is not None:
                        break
                    time.sleep(0.1)
                if pid is not None:
                    signaller.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                got = waiting.result(timeout=30)
        finally:
            signaller.close()
            tx.rollback()
            conn.close()
        check(
            f"R a backend terminated mid-lookup (pid {pid}) answers {got[0]} {got[1]} in "
            f"{got[3]:.1f}s",
            pid is not None and typed("database_unavailable", got) and got[3] < 4.5,
        )
        got = answer(port)
        check(f"R once released the same request succeeds ({got[0]})", got[0] == 200)
    api_engine.dispose()

    # A lookup cancelled at the statement bound (57014): the bounds swapped as in S.
    saved = (busy_module.API_LOCK_TIMEOUT_MS, busy_module.API_STATEMENT_TIMEOUT_MS)
    busy_module.API_LOCK_TIMEOUT_MS = 60000  # type: ignore[misc]
    busy_module.API_STATEMENT_TIMEOUT_MS = 2000  # type: ignore[misc]
    try:
        short = create_platform_engine(app_url, connect_args=busy_module.api_engine_connect_args())
    finally:
        busy_module.API_LOCK_TIMEOUT_MS, busy_module.API_STATEMENT_TIMEOUT_MS = saved  # type: ignore[misc]
    with guarded(short) as base:
        conn, tx = locked_memberships()
        try:
            got = answer(int(base.rsplit(":", 1)[1]))
        finally:
            tx.rollback()
            conn.close()
    short.dispose()
    check(
        f"R a lookup cancelled at the statement bound (2 s here, lock 60 s) answers {got[0]} "
        f"{got[1]} in {got[3]:.1f}s",
        typed("database_busy", got) and 1.5 <= got[3] < 4.5,
    )

    # An exhausted pool: one connection, a 2 s bound, held by the test.
    small = create_platform_engine(
        app_url,
        connect_args=api_engine_connect_args(),
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    with guarded(small) as base:
        port = int(base.rsplit(":", 1)[1])
        held = small.connect()
        try:
            got = answer(port)
        finally:
            held.close()
        check(
            f"R with the only pooled connection taken the lookup answers {got[0]} {got[1]} in "
            f"{got[3]:.1f}s",
            typed("database_busy", got) and 1.5 <= got[3] < 4.5,
        )
        got = answer(port)
        check(f"R once the connection is back the same request succeeds ({got[0]})", got[0] == 200)
    small.dispose()

    # A programming error: the lookup's table is not on the search path (42P01).
    broken = create_platform_engine(app_url, connect_args={"options": "-c search_path=pg_catalog"})
    with guarded(broken) as base:
        got = answer(int(base.rsplit(":", 1)[1]))
    broken.dispose()
    check(
        f"R a programming error in the lookup still surfaces as a 500 ({got[0]} {got[1]!r})",
        got[0] == 500,
    )
    owner.dispose()


def _seed(owner: Any, suffix: str) -> tuple[uuid.UUID, uuid.UUID, str]:
    with Session(owner) as session:
        org = Organization(name=f"LT {suffix}", slug=f"lt-{suffix}")
        session.add(org)
        session.flush()
        space = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(space)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=space.id,
            name="lt",
            project_type="generic_model_tuning",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.flush()
        grant_membership(
            session,
            organization_id=org.id,
            issuer=ISSUER,
            subject=f"admin-{suffix}",
            role="organization_admin",
        )
        session.commit()
        return org.id, project.id, f"admin-{suffix}"


def _app(factory: Any, *, app_handlers: bool = True) -> FastAPI:
    app = FastAPI()
    if app_handlers:
        install_database_busy_handler(app)
    app.include_router(
        build_target_application_connection_router(
            factory,
            secret_manager_config_factory=lambda: None,
            principal_resolver=principal_from_header,
            role_lookup=build_role_lookup(factory),
        )
    )
    return app


class RowLock:
    """Another transaction (the migration owner, inside the row's tenant) holds a row lock on one
    target connection until released."""

    def __init__(self, owner: Any, org_id: uuid.UUID, connection_id: str) -> None:
        self.conn = owner.connect()
        self.tx = self.conn.begin()
        self.conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_id)}
        )
        locked = self.conn.execute(
            text("SELECT id FROM target_application_connections WHERE id = :i FOR UPDATE"),
            {"i": connection_id},
        ).all()
        assert len(locked) == 1, locked

    def release(self) -> None:
        self.tx.rollback()
        self.conn.close()


class PendingInsert:
    """Another transaction (the migration owner, inside the tenant) inserts a connection with a
    display name and holds it uncommitted: a create of the same name must wait on that
    transaction (the unique index), a lock wait like any other."""

    def __init__(self, owner: Any, org_id: uuid.UUID, project_id: uuid.UUID, name: str) -> None:
        self.conn = owner.connect()
        self.tx = self.conn.begin()
        self.conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_id)}
        )
        self.conn.execute(
            text(
                "INSERT INTO target_application_connections (id, organization_id, project_id, "
                "connector_type, display_name, repository_identity, created_by) VALUES "
                "(:i, :o, :p, 'local_repository', :n, 'acme/local', 'seed')"
            ),
            {"i": str(uuid.uuid4()), "o": str(org_id), "p": str(project_id), "n": name},
        )

    def release(self) -> None:
        self.tx.rollback()
        self.conn.close()


def _create(port: int, targets: str, admin: str, name: str) -> str:
    status, made, _h, _t = request(
        port,
        "POST",
        targets,
        subject=admin,
        body={
            "connector_type": "local_repository",
            "display_name": name,
            "repository_identity": "acme/local",
        },
    )
    assert status == 201, (status, made)
    return str(made["id"])


def _name_of(owner: Any, org_id: uuid.UUID, connection_id: str) -> str:
    with owner.connect() as conn:
        conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, false)"), {"o": str(org_id)}
        )
        return str(
            conn.execute(
                text("SELECT display_name FROM target_application_connections WHERE id = :i"),
                {"i": connection_id},
            ).scalar_one()
        )


def _run(migration_url: str, app_url: str) -> None:
    owner = create_engine(migration_url)
    suffix = uuid.uuid4().hex[:8]
    org_id, project_id, admin = _seed(owner, suffix)
    other_org, other_project, other_admin = _seed(owner, f"{suffix}b")
    targets = f"/api/v1/organizations/{org_id}/projects/{project_id}/target-connections"
    other_targets = f"/api/v1/organizations/{other_org}/projects/{other_project}/target-connections"

    # L: the API's own engine options (the same call main.py makes), default pool.
    api_engine = create_platform_engine(app_url, connect_args=api_engine_connect_args())
    with p1._running_app(_app(sessionmaker(bind=api_engine))) as base:
        port = int(base.rsplit(":", 1)[1])
        first = f"lt-first-{suffix}"
        connection = _create(port, targets, admin, first)
        lock = RowLock(owner, org_id, connection)
        try:
            with ThreadPoolExecutor(1) as pool:
                patching = pool.submit(
                    request,
                    port,
                    "PATCH",
                    f"{targets}/{connection}",
                    subject=admin,
                    body={"display_name": f"lt-renamed-{suffix}"},
                )
                status, answer, headers, elapsed = patching.result(timeout=60)
            check(
                f"L a PATCH waiting on a row lock held past the bound answers {status} {answer} "
                f"Retry-After={headers.get('retry-after')} after {elapsed:.1f}s (lock held "
                f"{HOLD_S:.0f}s)",
                status == 503
                and answer == {"detail": "database_busy"}
                and headers.get("retry-after") == "5"
                and 4.5 <= elapsed < 7.5,
            )
            remaining = HOLD_S - elapsed - 0.5
            if remaining > 0:
                time.sleep(remaining)
        finally:
            lock.release()
        check(
            f"L the refused PATCH changed nothing ({_name_of(owner, org_id, connection)!r})",
            _name_of(owner, org_id, connection) == first,
        )
        status, answer, _h, elapsed = request(
            port,
            "PATCH",
            f"{targets}/{connection}",
            subject=admin,
            body={"display_name": f"lt-renamed-{suffix}"},
        )
        check(
            f"L once the lock is released the same PATCH succeeds ({status} in {elapsed:.2f}s)",
            status == 200 and elapsed < 2.0,
        )

    # S: a statement cancelled at statement_timeout (FTF-LOOP-2-T-F1). The API's own connect
    # options, with the bounds swapped so the statement bound fires first.
    import app.db.database_busy as busy_module

    saved = (busy_module.API_LOCK_TIMEOUT_MS, busy_module.API_STATEMENT_TIMEOUT_MS)
    busy_module.API_LOCK_TIMEOUT_MS = 60000  # type: ignore[misc]
    busy_module.API_STATEMENT_TIMEOUT_MS = 2000  # type: ignore[misc]
    try:
        short = create_platform_engine(app_url, connect_args=busy_module.api_engine_connect_args())
    finally:
        busy_module.API_LOCK_TIMEOUT_MS, busy_module.API_STATEMENT_TIMEOUT_MS = saved  # type: ignore[misc]
    with p1._running_app(_app(sessionmaker(bind=short))) as base:
        port = int(base.rsplit(":", 1)[1])
        lock = RowLock(owner, org_id, connection)
        try:
            status, answer, headers, elapsed = request(
                port,
                "PATCH",
                f"{targets}/{connection}",
                subject=admin,
                body={"display_name": f"lt-statement-{suffix}"},
            )
        finally:
            lock.release()
        check(
            f"S a PATCH whose statement passes statement_timeout (2 s here, lock bound 60 s) "
            f"answers {status} {answer} Retry-After={headers.get('retry-after')} after "
            f"{elapsed:.1f}s",
            status == 503
            and answer == {"detail": "database_busy"}
            and headers.get("retry-after") == "5"
            and 1.5 <= elapsed < 4.5,
        )
        check(
            f"S the cancelled PATCH changed nothing ({_name_of(owner, org_id, connection)!r})",
            _name_of(owner, org_id, connection) == f"lt-renamed-{suffix}",
        )
    short.dispose()

    # P: the pool exhausted -- one connection, a 2 s pool bound, the API's lock options.
    small = create_platform_engine(
        app_url,
        connect_args=api_engine_connect_args(),
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    with p1._running_app(_app(sessionmaker(bind=small))) as base:
        port = int(base.rsplit(":", 1)[1])
        racing = f"lt-pending-{suffix}"
        pending = PendingInsert(owner, org_id, project_id, racing)
        create_body = {
            "connector_type": "local_repository",
            "display_name": racing,
            "repository_identity": "acme/local",
        }
        try:
            with ThreadPoolExecutor(1) as pool:
                holding = pool.submit(
                    request, port, "POST", targets, subject=admin, body=create_body
                )
                time.sleep(1.0)
                status, answer, headers, elapsed = request(
                    port,
                    "POST",
                    other_targets,
                    subject=other_admin,
                    body={**create_body, "display_name": f"lt-other2-{suffix}"},
                )
                check(
                    f"P with the only connection waiting on a lock, another organization's create "
                    f"gets no connection: {status} {answer} "
                    f"Retry-After={headers.get('retry-after')} in {elapsed:.1f}s (pool bound 2s)",
                    status == 503
                    and answer == {"detail": "database_busy"}
                    and headers.get("retry-after") == "5"
                    and elapsed < 4.0,
                )
                status, answer, _h, elapsed = holding.result(timeout=60)
                check(
                    f"P the create holding the connection answers {status} {answer} at the lock "
                    f"bound ({elapsed:.1f}s after it started)",
                    status == 503 and answer == {"detail": "database_busy"} and elapsed < 7.5,
                )
        finally:
            pending.release()
        status, answer, _h, _t = request(port, "POST", targets, subject=admin, body=create_body)
        check(
            f"P once the other transaction is gone the same create succeeds ({status})",
            status == 201,
        )
    small.dispose()
    api_engine.dispose()
    threading.Event().wait(0)


def _finish() -> None:
    if FAILURES:
        print(f"{CID} database busy: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} database busy: all checks passed")


if __name__ == "__main__":
    main()
