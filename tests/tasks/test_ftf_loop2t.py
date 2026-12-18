"""FTF-LOOP-2-T task proof (no database): a bounded lock wait in the API process, and its typed
answer.

A  the API engine's connect options are exactly `-c lock_timeout=5000 -c statement_timeout=30000`
   (FTF-LOOP-2-T-F1); the bounds, the code and Retry-After are the pinned constants; a busy
   database is a lock wait past its bound (55P03) or a statement cancelled at its bound (57014).
W  the wiring in apps/api/app/main.py: the one engine is created with
   `connect_args=api_engine_connect_args()` and the app installs the database_busy handlers right
   after it is created; the shared `create_platform_engine` keeps no lock option of its own (the
   workers' engines are not bounded) and no migration sets a role-wide lock_timeout.
H  the handlers, through FastAPI's TestClient: a lock wait past the bound (SQLSTATE 55P03) and a
   pool with no free connection (`sqlalchemy.exc.TimeoutError`) answer 503 `database_busy` with
   `Retry-After: 5`, and so does a statement cancelled at `statement_timeout` (57014,
   FTF-LOOP-2-T-F1); a database the API cannot reach (no SQLSTATE, 08006, 57P01) answers 503
   `database_unavailable`, logged by type and SQLSTATE only (FTF-LOOP0-F2); any other database
   error (another SQLSTATE, an IntegrityError) and any other exception are still a 500,
   re-raised as themselves.

M  FTF-LOOP-2-T-F2: `claim_model_import_job` maps a refused claim update to
   `job_already_claimed`, but a lock or statement timeout propagates as itself (a busy database,
   503 database_busy where the API handles it), never a lost claim.

F  FTF-LOOP-2-T-F3: the OIDC sign-in callback (the real router, behind the app's database_busy
   handlers as in main.py, the identity provider's token step stubbed): a membership lookup that
   meets a busy database -- a pool with no free connection, a lock wait (55P03) or a statement
   (57014) past its bound -- answers 303 to the WEB origin's `/?login=database_busy`
   (`allowed_origin`: the API has no "/"; a trailing slash on the origin is not doubled), drops
   the login-transaction cookie (with the attributes it was set with) and sets no session; any
   other database error (40001, no SQLSTATE, an IntegrityError) and any other exception still
   reach the app's handlers as themselves (a 500); an active membership still signs in (302 to
   the post-login path ON THE WEB ORIGIN, the same `web_front_door_url` helper, with a session
   cookie); the helper and the configuration refuse a post-login path that is not same-origin
   (an absolute URL, "//host", a backslash, whitespace or a control character); and a rejected
   ID token is still refused (401) before the lookup.

C  FTF-LOOP0-F2: the real commit-outcome listeners on a real (sqlite, in-memory) engine: a driver
   error raised by COMMIT is tagged outcome-unknown; the same error raised by a statement, by a
   rollback after a successful commit, or by a commit on a connection whose commit already
   finished is not; a non-driver error raised by COMMIT (a cancellation) surfaces as itself,
   untouched; and the app handler logs the outcome-unknown answer.

The live behaviour (a real row lock, the real create_app() engine, an exhausted pool) is
tests/integration/test_ftf_loop2t_database_busy.py.
"""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from packages.security import boundary_database  # noqa: E402
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError  # noqa: E402
from sqlalchemy.exc import TimeoutError as PoolTimeoutError  # noqa: E402

from app.db import database_busy as busy  # noqa: E402

CID = "FTF-LOOP-2-T"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


class _Driver(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("driver error text")
        if sqlstate is not None:
            self.sqlstate = sqlstate


def _operational(sqlstate: str | None) -> OperationalError:
    return OperationalError("UPDATE t SET x = 1", {}, _Driver(sqlstate))


def _refused() -> OperationalError:
    """A connection the pool could not open: SQLAlchemy raises it with no statement."""
    return OperationalError(None, None, _Driver(None))


def _tagged(exc: Any) -> Any:
    exc.sovra_commit_outcome_unknown = True
    return exc


def _lost_at_commit(sqlstate: str | None) -> OperationalError:
    """A driver error SQLAlchemy raised during COMMIT on a connection it then invalidated, tagged
    as database_busy's handle_error listener tags it."""
    exc = OperationalError(None, None, _Driver(sqlstate), connection_invalidated=True)
    exc.sovra_commit_outcome_unknown = True  # type: ignore[attr-defined]
    return exc


def part_a() -> None:
    check(
        "A",
        f"the API engine connects with exactly {busy.api_engine_connect_args()}",
        busy.api_engine_connect_args()
        == {"options": "-c lock_timeout=5000 -c statement_timeout=30000"},
    )
    check(
        "A",
        "the bound is 5000 ms, the code database_busy, Retry-After 5 s, SQLSTATE 55P03",
        busy.API_LOCK_TIMEOUT_MS == 5000
        and busy.DATABASE_BUSY == "database_busy"
        and busy.DATABASE_BUSY_RETRY_AFTER_SECONDS == 5
        and busy.LOCK_NOT_AVAILABLE_SQLSTATE == "55P03",
    )
    check(
        "A",
        "the statement bound is 30000 ms (the Argilla/GitHub waits), SQLSTATE 57014",
        busy.API_STATEMENT_TIMEOUT_MS == 30000 and busy.STATEMENT_TIMEOUT_SQLSTATE == "57014",
    )
    for exc, want in (
        (_operational("55P03"), True),
        (_operational("57014"), True),
        (_operational("40001"), False),
        (_operational("57P01"), False),
        (_operational(None), False),
        (IntegrityError("INSERT", {}, _Driver("23505")), False),
        (ValueError("57014"), False),
    ):
        check(
            "A",
            f"is_database_busy({type(exc).__name__}, "
            f"{getattr(getattr(exc, 'orig', None), 'sqlstate', None)}) is {want}",
            busy.is_database_busy(exc) is want,
        )
    for exc, want in (
        (_operational("55P03"), True),
        (_operational("40001"), False),
        (_operational(None), False),
        (IntegrityError("INSERT", {}, _Driver("23505")), False),
        (ValueError("55P03"), False),
    ):
        check(
            "A",
            f"is_lock_not_available({type(exc).__name__}, "
            f"{getattr(getattr(exc, 'orig', None), 'sqlstate', None)}) is {want}",
            busy.is_lock_not_available(exc) is want,
        )


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    ]


def part_w() -> None:
    source = (ROOT / "apps" / "api" / "app" / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    engines = _calls(tree, "create_platform_engine")
    assigned = {
        node.targets[0].id: ast.unparse(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    }
    value = engines[0].keywords[0].value if len(engines) == 1 and engines[0].keywords else None
    check(
        "W",
        f"main.py creates exactly one engine ({len(engines)}) with connect_args from "
        "api_engine_connect_args()",
        len(engines) == 1
        and [k.arg for k in engines[0].keywords] == ["connect_args"]
        and isinstance(value, ast.Name)
        and assigned.get(value.id) == "api_engine_connect_args()",
    )
    create_app = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_app"
    )
    body = [ast.unparse(statement) for statement in create_app.body]
    app_at = next(i for i, line in enumerate(body) if line.startswith("app = FastAPI("))
    check(
        "W",
        "the app installs the database_busy handlers right after it is created",
        body[app_at + 1] == "install_database_busy_handler(app)",
    )
    signature = inspect.signature(boundary_database.create_platform_engine)
    shared = inspect.getsource(boundary_database.create_platform_engine)
    check(
        "W",
        "the shared create_platform_engine sets no lock option of its own (workers unbounded)",
        list(signature.parameters) == ["database_url", "kwargs"] and "lock_timeout" not in shared,
    )
    migrations = (ROOT / "apps" / "api" / "alembic" / "versions").glob("*.py")
    role_wide = [p.name for p in migrations if "lock_timeout" in p.read_text(encoding="utf-8")]
    check("W", f"no migration sets a role-wide lock_timeout ({role_wide})", role_wide == [])


def part_h() -> None:
    raised: dict[str, BaseException] = {}
    app = FastAPI()
    busy.install_database_busy_handler(app)

    @app.get("/boom")
    def boom() -> Any:
        raise raised["exc"]

    @app.get("/fine")
    def fine() -> Any:
        return {"ok": True}

    client = TestClient(app, raise_server_exceptions=False)
    busy_cases: tuple[tuple[str, BaseException], ...] = (
        ("a lock wait past the bound (55P03)", _operational("55P03")),
        ("a statement cancelled at the bound (57014)", _operational("57014")),
        ("a pool with no free connection", PoolTimeoutError("QueuePool limit reached")),
    )
    for label, exc in busy_cases:
        raised["exc"] = exc
        got = client.get("/boom")
        check(
            "H",
            f"{label} answers {got.status_code} {got.text} Retry-After="
            f"{got.headers.get('retry-after')}",
            got.status_code == 503
            and got.json() == {"detail": "database_busy"}
            and got.headers.get("retry-after") == "5",
        )
    strict = TestClient(app, raise_server_exceptions=True)
    other_cases: tuple[tuple[str, BaseException], ...] = (
        ("another SQLSTATE (40001)", _operational("40001")),
        ("an IntegrityError (23505)", IntegrityError("INSERT", {}, _Driver("23505"))),
        # FTF-LOOP0-F2 (A2): no SQLSTATE from a statement on a live connection is a bug.
        ("a no-SQLSTATE error from a statement on a live connection", _operational(None)),
        # Only an OperationalError can mean "could not connect": a client-side ProgrammingError
        # with neither a statement nor a SQLSTATE is still a bug.
        (
            "a client-side ProgrammingError with no statement or SQLSTATE",
            ProgrammingError(None, None, _Driver(None)),
        ),
        # A commit that failed with its connection up has a known outcome (not committed).
        (
            "a deferred constraint failing at COMMIT, connection up (23505)",
            _tagged(IntegrityError(None, None, _Driver("23505"))),
        ),
        ("a non-database error", RuntimeError("boom")),
    )
    # FTF-LOOP0-F2 (A6): a connection lost during COMMIT -- the write may have landed: 503
    # database_outcome_unknown with NO Retry-After (a retry could duplicate it), logged.
    for label, exc in (
        ("a backend terminated during COMMIT (57P01)", _lost_at_commit("57P01")),
        ("a connection dropped during COMMIT (no SQLSTATE)", _lost_at_commit(None)),
    ):
        raised["exc"] = exc
        got = client.get("/boom")
        check(
            "H",
            f"{label} answers {got.status_code} {got.text} Retry-After="
            f"{got.headers.get('retry-after')}",
            got.status_code == 503
            and got.json() == {"detail": "database_outcome_unknown"}
            and "retry-after" not in got.headers,
        )
    # The same loss before COMMIT (an invalidated connection on a statement) is unavailable, with
    # Retry-After: nothing was written.
    before = OperationalError("UPDATE t", {}, _Driver("57P01"), connection_invalidated=True)
    raised["exc"] = before
    got = client.get("/boom")
    check(
        "H",
        f"the same loss on a statement before COMMIT answers {got.status_code} {got.text} "
        f"Retry-After={got.headers.get('retry-after')}",
        got.status_code == 503
        and got.json() == {"detail": "database_unavailable"}
        and got.headers.get("retry-after") == "5",
    )
    # FTF-LOOP0-F2: a database the API cannot reach answers 503 database_unavailable app-wide,
    # logged with the driver error's type and SQLSTATE only (never its message).
    import logging

    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    keep = _Keep()
    logging.getLogger("app.db.database_busy").addHandler(keep)
    try:
        for label, exc in (
            ("a driver error without a SQLSTATE while connecting (refused)", _refused()),
            ("a lost connection (08006)", _operational("08006")),
            ("an administrator shutdown (57P01)", _operational("57P01")),
        ):
            records.clear()
            raised["exc"] = exc
            got = client.get("/boom")
            logged = [r.getMessage() for r in records]
            check(
                "H",
                f"{label} answers {got.status_code} {got.text} Retry-After="
                f"{got.headers.get('retry-after')}, logged {logged}",
                got.status_code == 503
                and got.json() == {"detail": "database_unavailable"}
                and got.headers.get("retry-after") == "5"
                and len(records) == 1
                and records[0].levelno == logging.WARNING
                and "_Driver" in logged[0]
                and "driver error text" not in logged[0],
            )
    finally:
        logging.getLogger("app.db.database_busy").removeHandler(keep)
    for label, exc in other_cases:
        raised["exc"] = exc
        got = client.get("/boom")
        try:
            strict.get("/boom")
            escaped: Any = "returned"
        except BaseException as caught:  # noqa: BLE001
            escaped = caught
        check(
            "H",
            f"{label} is still a 500 ({got.status_code}), re-raised as itself "
            f"({type(escaped).__name__})",
            got.status_code == 500 and escaped is exc,
        )
    check("H", "a request that succeeds is untouched", client.get("/fine").json() == {"ok": True})


def part_m() -> None:
    import contextlib
    import uuid
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import app.model_versions.model_import_validation as _miv

    miv: Any = _miv
    org, project, job_id = (uuid.UUID(int=n) for n in (1, 2, 3))
    state: dict[str, Any] = {}

    @contextlib.contextmanager
    def session_for(_f: Any, _c: Any) -> Any:
        yield object()

    def execute(*_a: Any, **_k: Any) -> Any:
        raise state["raise"]

    job = SimpleNamespace(
        requested_origin="external_endpoint",
        state="pending",
        litellm_connection_id=uuid.UUID(int=4),
        lease_expires_at=None,
        claim_epoch=0,
    )
    replaced = {
        "tenant_scoped_session_for": session_for,
        "_load_job": lambda *_a, **_k: job,
        "execute_tenant_scoped": execute,
    }
    saved = {n: getattr(miv, n) for n in replaced}
    for n, v in replaced.items():
        setattr(miv, n, v)
    try:
        for sqlstate, want in (
            ("55P03", "itself"),
            ("57014", "itself"),
            ("P0001", "job_already_claimed"),
            ("23514", "job_already_claimed"),
            (None, "job_already_claimed"),
        ):
            exc = _operational(sqlstate)
            state["raise"] = exc
            try:
                miv.claim_model_import_job(
                    lambda: None,
                    org,
                    project,
                    job_id,
                    origins=("external_endpoint",),
                    worker_id="worker-1",
                    lease_seconds=60,
                    now=datetime(2026, 12, 18, tzinfo=UTC),
                )
                got: Any = "returned"
            except miv.ModelImportActivityError as caught:
                got = caught.code
            except BaseException as caught:  # noqa: BLE001
                got = "itself" if caught is exc else type(caught).__name__
            check(
                "M",
                f"a claim update failing with SQLSTATE {sqlstate} raises {got}",
                got == want,
            )
    finally:
        for n, v in saved.items():
            setattr(miv, n, v)


def part_f() -> None:
    import dataclasses

    import app.auth.oidc_login as _oidc
    from app.auth.oidc_settings import OidcSettings

    oidc: Any = _oidc
    settings = OidcSettings(
        issuer="https://idp.loop2t-f3.example",
        client_id="factory",
        client_secret_ref="secret://oidc/client-secret",
        redirect_uri="http://testserver/auth/callback",
        authorization_endpoint="https://idp.loop2t-f3.example/authorize",
        token_endpoint="https://idp.loop2t-f3.example/token",
        jwks_uri="https://idp.loop2t-f3.example/jwks",
        session_signing_key_secret_ref="secret://session/signing-key",
        allowed_origin="http://localhost:3000",
        post_login_redirect_path="/projects",
        session_ttl_seconds=900,
    )
    claims = oidc.IdTokenClaims(
        issuer=settings.issuer,
        subject="user-1",
        audience="factory",
        expires_at=2_000_000_000,
        email=None,
        name=None,
    )
    state: dict[str, Any] = {}

    def lookup(_issuer: str, _subject: str) -> Any:
        if "raise" in state:
            raise state["raise"]
        return oidc.MembershipStatus.ACTIVE

    def validate(*_a: Any, **_k: Any) -> Any:
        if "reject" in state:
            raise oidc.TokenValidationError("nonce_mismatch", "nonce does not match")
        return claims

    replaced = {
        "exchange_code_for_tokens": lambda *_a, **_k: {"id_token": "t"},
        "fetch_jwks": lambda *_a, **_k: {},
        "validate_id_token": validate,
    }
    saved = {n: getattr(oidc, n) for n in replaced}
    for n, v in replaced.items():
        setattr(oidc, n, v)
    try:
        app = FastAPI()
        busy.install_database_busy_handler(app)
        app.include_router(
            oidc.build_oidc_login_router(
                settings, client_secret="s", signing_key=b"k" * 32, membership_lookup=lookup
            )
        )

        def sign_in(strict: bool) -> Any:
            client = TestClient(app, base_url="https://testserver", raise_server_exceptions=strict)
            login = client.get("/auth/login", follow_redirects=False)
            st = dict(
                kv.split("=", 1) for kv in login.headers["location"].split("?", 1)[1].split("&")
            )["state"]
            return client.get(f"/auth/callback?code=c&state={st}", follow_redirects=False)

        def cookies(got: Any) -> list[str]:
            return got.headers.get_list("set-cookie")

        busy_cases: tuple[tuple[str, BaseException], ...] = (
            ("a pool with no free connection", PoolTimeoutError("QueuePool limit reached")),
            ("a lock wait past the bound (55P03)", _operational("55P03")),
            ("a statement cancelled at the bound (57014)", _operational("57014")),
        )
        for label, exc in busy_cases:
            state["raise"] = exc
            got = sign_in(strict=True)
            set_cookies = cookies(got)
            check(
                "F",
                f"{label}: {got.status_code} -> {got.headers.get('location')}, "
                f"cookies {[c.split(';')[0] for c in set_cookies]}",
                got.status_code == 303
                and got.headers.get("location") == "http://localhost:3000/?login=database_busy"
                and any(
                    c.startswith('sovra_oidc_txn=""')
                    and "Max-Age=0" in c
                    and "Secure" in c
                    and "HttpOnly" in c
                    for c in set_cookies
                )
                and not any(c.startswith("sovra_session=") for c in set_cookies),
            )
        # FTF-LOOP0-F2: a database the API cannot reach lands on its own front-door notice.
        for label, exc in (
            ("a driver error without a SQLSTATE while connecting (refused)", _refused()),
            ("a lost connection (08006)", _operational("08006")),
        ):
            state["raise"] = exc
            got = sign_in(strict=True)
            set_cookies = cookies(got)
            check(
                "F",
                f"{label}: {got.status_code} -> {got.headers.get('location')}",
                got.status_code == 303
                and got.headers.get("location")
                == "http://localhost:3000/?login=database_unavailable"
                and any(c.startswith('sovra_oidc_txn=""') for c in set_cookies)
                and not any(c.startswith("sovra_session=") for c in set_cookies),
            )
        slash = oidc.web_front_door_url(
            dataclasses.replace(settings, allowed_origin="https://factory.example/"),
            oidc.LOGIN_DATABASE_BUSY_PATH,
        )
        check(
            "F",
            f"an origin with a trailing slash lands on {slash}",
            slash == "https://factory.example/?login=database_busy",
        )
        from app.auth.oidc_settings import OidcConfigurationError

        env = {
            "SOVRA_OIDC_ISSUER": settings.issuer,
            "SOVRA_OIDC_CLIENT_ID": "factory",
            "SOVRA_OIDC_CLIENT_SECRET_REF": settings.client_secret_ref,
            "SOVRA_OIDC_REDIRECT_URI": settings.redirect_uri,
            "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": settings.authorization_endpoint,
            "SOVRA_OIDC_TOKEN_ENDPOINT": settings.token_endpoint,
            "SOVRA_OIDC_JWKS_URI": settings.jwks_uri,
            "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": settings.session_signing_key_secret_ref,
            "SOVRA_OIDC_ALLOWED_ORIGIN": settings.allowed_origin,
        }
        default = OidcSettings.from_env(env, production=False)
        check(
            "F",
            f"the default post-login path is {default.post_login_redirect_path!r}, landing on "
            f"{oidc.web_front_door_url(default, default.post_login_redirect_path)}",
            default.post_login_redirect_path == "/"
            and oidc.web_front_door_url(default, "/") == "http://localhost:3000/",
        )
        for bad in (
            "https://evil.example/steal",
            "//evil.example/steal",
            "/\\evil.example/steal",
            "\\\\evil.example",
            "/ evil",
            "/\tevil",
            "/\x7fevil",
            "projects",
        ):
            try:
                oidc.web_front_door_url(settings, bad)
                helper: Any = "accepted"
            except ValueError:
                helper = "refused"
            try:
                OidcSettings.from_env(
                    {**env, "SOVRA_OIDC_POST_LOGIN_REDIRECT_PATH": bad}, production=False
                )
                configured: Any = "accepted"
            except OidcConfigurationError:
                configured = "refused"
            check(
                "F",
                f"a post-login path {bad!r} is not same-origin: helper {helper}, "
                f"configuration {configured}",
                helper == "refused" and configured == "refused",
            )
        other_cases: tuple[tuple[str, BaseException], ...] = (
            ("another SQLSTATE (40001)", _operational("40001")),
            ("an IntegrityError (23505)", IntegrityError("SELECT", {}, _Driver("23505"))),
            ("a non-database error", RuntimeError("boom")),
        )
        for label, exc in other_cases:
            state["raise"] = exc
            got = sign_in(strict=False)
            try:
                sign_in(strict=True)
                escaped: Any = "returned"
            except BaseException as caught:  # noqa: BLE001
                escaped = caught
            check(
                "F",
                f"{label} still reaches the app's handlers: {got.status_code}, re-raised as "
                f"{type(escaped).__name__}",
                got.status_code == 500 and escaped is exc,
            )
        state.pop("raise")
        state["reject"] = True
        got = sign_in(strict=True)
        check(
            "F",
            f"a rejected ID token is still refused before the lookup: {got.status_code} "
            f"{got.text}",
            got.status_code == 401
            and got.json() == {"error": "nonce_mismatch", "detail": "nonce does not match"},
        )
        state.pop("reject")
        got = sign_in(strict=True)
        check(
            "F",
            f"an active membership still signs in: {got.status_code} -> "
            f"{got.headers.get('location')}",
            got.status_code == 302
            and got.headers.get("location") == "http://localhost:3000/projects"
            and any(c.startswith("sovra_session=") for c in cookies(got)),
        )
    finally:
        for n, v in saved.items():
            setattr(oidc, n, v)


def part_c() -> None:
    import sqlite3

    from sqlalchemy import create_engine, text

    engine = create_engine("sqlite://")
    dialect: Any = engine.dialect
    real_commit, real_rollback = dialect.do_commit, dialect.do_rollback
    state: dict[str, Any] = {}

    def failing_commit(dbapi_conn: Any) -> None:
        if "commit" in state:
            raise state["commit"]
        real_commit(dbapi_conn)

    def failing_rollback(dbapi_conn: Any) -> None:
        if "rollback" in state:
            raise state["rollback"]
        real_rollback(dbapi_conn)

    dialect.do_commit, dialect.do_rollback = failing_commit, failing_rollback

    def outcome(run: Any) -> Any:
        try:
            run()
            return "returned"
        except BaseException as caught:  # noqa: BLE001
            return caught

    # FTF-LOOP0-F3: which statements may write. Context, savepoint and read statements never do,
    # whatever their case or leading comments; anything else (WITH included) counts as a write.
    reads = [
        "SELECT 1",
        "  -- note\n select 1",
        "/* a */ -- b\n\tSelect x FROM t",
        "SELECT set_config('app.current_organization_id', 'o', true)",
        "set local statement_timeout = '5s'",
        "SET app.x = 'y'",
        "RESET app.x",
        "SAVEPOINT sa_savepoint_1",
        "RELEASE SAVEPOINT sa_savepoint_1",
        "rollback to savepoint sa_savepoint_1",
        "BEGIN",
        "SHOW server_version",
        "SELECT*FROM t",
    ]
    writes = [
        "INSERT INTO t VALUES (1)",
        "  update t set x = 1",
        "/* c */ DELETE FROM t",
        "WITH a AS (SELECT 1) INSERT INTO t SELECT * FROM a",
        "WITH a AS (SELECT 1) SELECT * FROM a",
        "CREATE TABLE t (x int)",
        "ROLLBACK",
        "TRUNCATE t",
        "",
        "-- a comment only",
        "SETTINGS",
        "selectx",
    ]
    misread = [q for q in reads if busy.statement_may_write(q)] + [
        q for q in writes if not busy.statement_may_write(q)
    ]
    check(
        "C",
        f"FTF-LOOP0-F3: {len(reads)} read/context statements are non-writes and {len(writes)} "
        f"others are writes (misread: {misread})",
        misread == [],
    )

    # A connection that fails a ROLLBACK is invalidated, and a new in-memory database has no
    # tables: each case creates the one it writes to.
    ensure_w = "CREATE TABLE IF NOT EXISTS w (x int)"

    def prepare() -> None:
        with engine.begin() as conn:
            conn.execute(text(ensure_w))

    def commit_once() -> None:
        # FTF-LOOP0-F3: a transaction that wrote (raw INSERT text, no ORM flush).
        with engine.connect() as conn:
            conn.execute(text("INSERT INTO w VALUES (1)"))
            conn.commit()

    def read_only_commit() -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT x FROM w"))
            conn.execute(text("  select 1"))
            conn.commit()

    state.clear()
    prepare()
    state["commit"] = sqlite3.OperationalError("the connection went away during COMMIT")
    got = outcome(commit_once)
    check(
        "C",
        f"a driver error raised by COMMIT after a raw INSERT is tagged outcome-unknown "
        f"({type(got).__name__}, {busy.is_commit_outcome_unknown(got)})",
        busy.is_commit_outcome_unknown(got)
        and busy.database_outage(got) is not None
        and busy.database_outage(got).detail == "database_outcome_unknown",  # type: ignore[union-attr]
    )
    state.clear()
    prepare()
    state["commit"] = sqlite3.OperationalError("the connection went away during a read COMMIT")
    got = outcome(read_only_commit)
    outage = busy.database_outage(got) if isinstance(got, Exception) else None
    check(
        "C",
        f"FTF-LOOP0-F3: the same error raised by a read-only COMMIT (SELECTs only) is not tagged "
        f"and answers database_unavailable ({type(got).__name__}, "
        f"{outage.detail if outage else None})",
        isinstance(got, Exception)
        and not busy.is_commit_outcome_unknown(got)
        and outage is not None
        and outage.detail == "database_unavailable",
    )

    from sqlalchemy import Column, Integer
    from sqlalchemy.orm import DeclarativeBase, Session

    class _Base(DeclarativeBase):
        pass

    class _Row(_Base):
        __tablename__ = "orm_rows"
        id = Column(Integer, primary_key=True)

    state.clear()
    _Base.metadata.create_all(engine)

    def orm_write() -> None:
        with Session(engine) as session:
            session.add(_Row(id=1))
            session.commit()

    def orm_read() -> None:
        with Session(engine) as session:
            session.get(_Row, 1)
            session.commit()

    state["commit"] = sqlite3.OperationalError("lost during the ORM COMMIT")
    got_write = outcome(orm_write)
    got_read = outcome(orm_read)
    check(
        "C",
        f"FTF-LOOP0-F3: an ORM session that flushed a row is tagged on a lost COMMIT "
        f"({busy.is_commit_outcome_unknown(got_write)}); one that only read is not "
        f"({busy.is_commit_outcome_unknown(got_read)})",
        busy.is_commit_outcome_unknown(got_write)
        and isinstance(got_read, Exception)
        and not busy.is_commit_outcome_unknown(got_read),
    )
    state.clear()

    def statement_error() -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT * FROM no_such_table"))

    got = outcome(statement_error)
    check(
        "C",
        f"the same kind of error raised by a statement is not tagged ({type(got).__name__})",
        not busy.is_commit_outcome_unknown(got)
        and getattr(got, "sovra_commit_outcome_unknown", False) is False,
    )

    def rollback_after_commit() -> None:
        # FTF-LOOP0-F3: the second transaction WRITES, so only the commit mark (which `begin`
        # must clear after the first, successful COMMIT) keeps its lost ROLLBACK untagged.
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            conn.commit()
            state["rollback"] = sqlite3.OperationalError("lost during ROLLBACK")
            conn.execute(text("INSERT INTO w VALUES (5)"))
            conn.rollback()

    prepare()
    got = outcome(rollback_after_commit)
    state.clear()
    outage = busy.database_outage(got) if isinstance(got, Exception) else None
    check(
        "C",
        f"a rollback that fails after a write, following a successful commit, is not tagged and "
        f"answers database_unavailable ({type(got).__name__}, {outage.detail if outage else None})",
        isinstance(got, Exception)
        and getattr(got, "sovra_commit_outcome_unknown", False) is False
        and outage is not None
        and outage.detail == "database_unavailable",
    )

    def write_then_failing_statement() -> None:
        # FTF-LOOP0-F3: a driver error on a later statement, after a write, is a lost statement,
        # not a lost COMMIT -- the commit mark, not the write mark, decides.
        with engine.connect() as conn:
            conn.execute(text("INSERT INTO w VALUES (6)"))
            conn.execute(text("INSERT INTO no_such_table VALUES (1)"))

    prepare()
    got = outcome(write_then_failing_statement)
    check(
        "C",
        f"a statement that fails after a write (no COMMIT) is not tagged ({type(got).__name__})",
        isinstance(got, Exception) and getattr(got, "sovra_commit_outcome_unknown", False) is False,
    )

    # A failed reconnect of an invalidated connection: the handler leaves it alone (one reconnect
    # attempt, the driver's own error), instead of reconnecting again from inside itself.
    attempts = {"n": 0, "fail": False}

    def creator() -> Any:
        attempts["n"] += 1
        if attempts["fail"]:
            raise sqlite3.OperationalError("server down on reconnect")
        return sqlite3.connect(":memory:", check_same_thread=False)

    flaky = create_engine("sqlite://", creator=creator)
    lost_conn = flaky.connect()
    lost_conn.execute(text("SELECT 1"))
    lost_conn.commit()
    lost_conn.invalidate()
    attempts.update(n=0, fail=True)
    got = outcome(lambda: lost_conn.execute(text("SELECT 1")))
    flaky.dispose()
    check(
        "C",
        f"FTF-LOOP0-F3: a failed reconnect is reported once and as itself ({attempts['n']} "
        f"attempt(s), {type(got).__name__}: {str(got).splitlines()[0][:60]})",
        attempts["n"] == 1 and "server down on reconnect" in str(got),
    )

    def second_commit_ok_then_fail() -> None:
        with engine.connect() as conn:
            conn.execute(text(ensure_w))
            conn.commit()
            conn.execute(text("UPDATE w SET x = 2"))
            state["commit"] = sqlite3.OperationalError("lost during the second COMMIT")
            conn.commit()

    got = outcome(second_commit_ok_then_fail)
    state.clear()
    check(
        "C",
        f"a later COMMIT on the same connection that wrote and fails is tagged "
        f"({type(got).__name__})",
        busy.is_commit_outcome_unknown(got),
    )

    def write_then_read_only_fail() -> None:
        with engine.connect() as conn:
            conn.execute(text(ensure_w))
            conn.execute(text("INSERT INTO w VALUES (3)"))
            conn.commit()
            state["first_commit"] = "ok"
            conn.execute(text("SELECT x FROM w"))
            state["commit"] = sqlite3.OperationalError("lost during the read-only COMMIT")
            conn.commit()

    got = outcome(write_then_read_only_fail)
    state_first = state.get("first_commit")
    state.clear()
    check(
        "C",
        f"FTF-LOOP0-F3: an earlier transaction's write does not mark a later read-only COMMIT on "
        f"the same connection ({type(got).__name__}, {busy.is_commit_outcome_unknown(got)})",
        state_first == "ok"
        and isinstance(got, Exception)
        and not busy.is_commit_outcome_unknown(got)
        and busy.is_database_unavailable(got),
    )

    class _Cancelled(BaseException):
        pass

    cancelled = _Cancelled()
    prepare()
    state["commit"] = cancelled
    got = outcome(commit_once)
    state.clear()
    check(
        "C",
        f"a non-driver error raised by COMMIT surfaces as itself ({type(got).__name__})",
        got is cancelled,
    )
    dialect.do_commit, dialect.do_rollback = real_commit, real_rollback

    # The app handler logs its outcome-unknown answer.
    import logging

    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    app = FastAPI()
    busy.install_database_busy_handler(app)
    lost = OperationalError(None, None, _Driver("57P01"), connection_invalidated=True)
    lost.sovra_commit_outcome_unknown = True  # type: ignore[attr-defined]

    @app.get("/lost")
    def lost_route() -> Any:
        raise lost

    keep = _Keep()
    logging.getLogger("app.db.database_busy").addHandler(keep)
    try:
        answered = TestClient(app, raise_server_exceptions=False).get("/lost")
    finally:
        logging.getLogger("app.db.database_busy").removeHandler(keep)
    check(
        "C",
        f"the app handler logs its outcome-unknown answer ({answered.status_code}, "
        f"{len(records)} record)",
        answered.status_code == 503 and len(records) == 1,
    )


def main() -> int:
    part_a()
    part_w()
    part_h()
    part_m()
    part_f()
    part_c()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
