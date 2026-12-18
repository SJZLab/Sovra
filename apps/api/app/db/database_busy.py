"""FTF-LOOP-2-T: a bounded lock wait for the API process, and its typed answer.

The API process's engine runs every statement under PostgreSQL's ``lock_timeout``
(``API_LOCK_TIMEOUT_MS``), so a request whose statement waits on a row or table lock held by
another transaction gives up after that bound instead of keeping its pooled connection -- and,
for a handler that runs off the event loop, its threadpool token -- for as long as the other
transaction lives. Only the API process's own engine (``apps/api/app/main.py``) is bounded:
workers open their own engines and keep their blocking waits (their advisory locks serialize
on purpose), and no role-wide setting is made.

A lock wait that hits the bound (SQLSTATE 55P03, ``LockNotAvailable``) and a pool that has no
connection free within its own ``pool_timeout`` (``sqlalchemy.exc.TimeoutError``) are the same
condition for a caller: the database is busy right now. Both answer 503 ``database_busy`` with
``Retry-After``, in the API's error envelope (``{"detail": code}``) -- never an untyped 500 and
never a hang (Law 17: the outage stays visible, and a request that was refused changed nothing,
since its transaction is rolled back by its session scope).

FTF-LOOP-2-T-F1: every statement of that engine also runs under ``statement_timeout``
(``API_STATEMENT_TIMEOUT_MS``, 30 s: the same bound as the Argilla and GitHub handlers' capacity
waits and their clients' read timeouts, so no request holds a pooled connection on one statement
longer than any other wait the API allows). A statement cancelled at that bound (SQLSTATE 57014,
``QueryCanceled``) is the same busy condition and answers the same 503 ``database_busy``. The
longest API statements (an export's item and response reads) are single indexed reads well under
it; a statement that would exceed it fails visibly (Law 17) instead of pinning a connection.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

__all__ = [
    "API_LOCK_TIMEOUT_MS",
    "API_STATEMENT_TIMEOUT_MS",
    "STATEMENT_TIMEOUT_SQLSTATE",
    "is_database_busy",
    "DATABASE_BUSY",
    "DATABASE_BUSY_RETRY_AFTER_SECONDS",
    "LOCK_NOT_AVAILABLE_SQLSTATE",
    "api_engine_connect_args",
    "database_busy_response",
    "install_database_busy_handler",
    "is_lock_not_available",
]

#: The bound on one lock wait in the API process (milliseconds).
API_LOCK_TIMEOUT_MS: Final = 5000
#: The bound on one statement in the API process (milliseconds; FTF-LOOP-2-T-F1).
API_STATEMENT_TIMEOUT_MS: Final = 30000
#: PostgreSQL's SQLSTATE for a lock wait that hit ``lock_timeout`` (``LockNotAvailable``).
LOCK_NOT_AVAILABLE_SQLSTATE: Final = "55P03"
#: PostgreSQL's SQLSTATE for a statement cancelled at ``statement_timeout`` (``QueryCanceled``).
STATEMENT_TIMEOUT_SQLSTATE: Final = "57014"
#: The typed code a busy database answers with.
DATABASE_BUSY: Final = "database_busy"
#: How long a caller is asked to wait before retrying (seconds): one lock-wait bound.
DATABASE_BUSY_RETRY_AFTER_SECONDS: Final = API_LOCK_TIMEOUT_MS // 1000


def api_engine_connect_args() -> dict[str, Any]:
    """The libpq options the API process's own engine connects with: every session of that
    engine runs under ``lock_timeout`` and ``statement_timeout``. Passed only by
    ``apps/api/app/main.py``. These
    ``connect_args`` options replace any ``?options=`` in the database URL (none carries one
    today); a deployment that needs its own libpq options adds them here, not in the URL."""
    return {
        "options": (
            f"-c lock_timeout={API_LOCK_TIMEOUT_MS} "
            f"-c statement_timeout={API_STATEMENT_TIMEOUT_MS}"
        )
    }


def is_lock_not_available(exc: BaseException) -> bool:
    """True for a database error whose driver error is a lock wait that hit ``lock_timeout``."""
    return (
        isinstance(exc, DBAPIError)
        and getattr(exc.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE_SQLSTATE
    )


def is_database_busy(exc: BaseException) -> bool:
    """True for a database error that means "busy right now": a lock wait that hit
    ``lock_timeout`` or a statement cancelled at ``statement_timeout`` (FTF-LOOP-2-T-F1)."""
    return isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) in (
        LOCK_NOT_AVAILABLE_SQLSTATE,
        STATEMENT_TIMEOUT_SQLSTATE,
    )


def database_busy_response() -> JSONResponse:
    """503 ``database_busy`` with ``Retry-After``, in the API's error envelope."""
    return JSONResponse(
        {"detail": DATABASE_BUSY},
        status_code=503,
        headers={"Retry-After": str(DATABASE_BUSY_RETRY_AFTER_SECONDS)},
    )


def install_database_busy_handler(app: FastAPI) -> None:
    """Answers a lock wait past the bound, and a pool with no free connection, as 503
    ``database_busy``. Any other database error is re-raised unchanged (still a 500)."""

    async def on_pool_timeout(_request: Request, _exc: Exception) -> JSONResponse:
        return database_busy_response()

    async def on_database_error(_request: Request, exc: Exception) -> JSONResponse:
        if is_database_busy(exc):
            return database_busy_response()
        raise exc

    app.add_exception_handler(PoolTimeoutError, on_pool_timeout)
    app.add_exception_handler(DBAPIError, on_database_error)
