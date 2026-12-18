"""FTF-LOOP-2-T task proof (no database): a bounded lock wait in the API process, and its typed
answer.

A  the API engine's connect options are exactly `-c lock_timeout=5000`; the bound, the code and
   Retry-After are the pinned constants; `statement_timeout` is not set (follow-up
   FTF-LOOP-2-T-F1).
W  the wiring in apps/api/app/main.py: the one engine is created with
   `connect_args=api_engine_connect_args()` and the app installs the database_busy handlers right
   after it is created; the shared `create_platform_engine` keeps no lock option of its own (the
   workers' engines are not bounded) and no migration sets a role-wide lock_timeout.
H  the handlers, through FastAPI's TestClient: a lock wait past the bound (SQLSTATE 55P03) and a
   pool with no free connection (`sqlalchemy.exc.TimeoutError`) answer 503 `database_busy` with
   `Retry-After: 5`; any other database error (another SQLSTATE, an IntegrityError, a driver
   error without a SQLSTATE) and any other exception are still a 500, re-raised as themselves.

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
from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402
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


def part_a() -> None:
    check(
        "A",
        f"the API engine connects with exactly {busy.api_engine_connect_args()}",
        busy.api_engine_connect_args() == {"options": "-c lock_timeout=5000"},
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
        "no statement_timeout is set (follow-up FTF-LOOP-2-T-F1)",
        "statement_timeout" not in busy.api_engine_connect_args()["options"],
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
        ("a pool with no free connection", PoolTimeoutError("QueuePool limit reached")),
    )
    for label, exc in busy_cases:
        raised["exc"] = exc
        got = client.get("/boom")
        check(
            "H",
            f"{label} answers {got.status_code} {got.json()} Retry-After="
            f"{got.headers.get('retry-after')}",
            got.status_code == 503
            and got.json() == {"detail": "database_busy"}
            and got.headers.get("retry-after") == "5",
        )
    strict = TestClient(app, raise_server_exceptions=True)
    other_cases: tuple[tuple[str, BaseException], ...] = (
        ("another SQLSTATE (40001)", _operational("40001")),
        ("a driver error without a SQLSTATE", _operational(None)),
        ("an IntegrityError (23505)", IntegrityError("INSERT", {}, _Driver("23505"))),
        ("a non-database error", RuntimeError("boom")),
    )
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


def main() -> int:
    part_a()
    part_w()
    part_h()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
