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

import logging
import re
from typing import Any, Final

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

_log = logging.getLogger(__name__)

__all__ = [
    "API_LOCK_TIMEOUT_MS",
    "API_STATEMENT_TIMEOUT_MS",
    "STATEMENT_TIMEOUT_SQLSTATE",
    "is_database_busy",
    "DATABASE_BUSY",
    "DATABASE_BUSY_RETRY_AFTER_SECONDS",
    "DATABASE_OUTCOME_UNKNOWN",
    "DATABASE_UNAVAILABLE",
    "is_commit_outcome_unknown",
    "database_outage",
    "database_unavailable_response",
    "log_database_unavailable",
    "is_database_unavailable",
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


#: FTF-LOOP-0-F1: the typed code for a database the API cannot reach right now (a refused or lost
#: connection, a server shutting down or refusing connections, out of resources).
DATABASE_UNAVAILABLE: Final = "database_unavailable"
#: SQLSTATEs of a server that is going away or cannot take the connection: an administrator or
#: crash shutdown (57P01, 57P02), a server still starting (57P03), too many connections (53300)
#: and every connection exception (class 08) or insufficient-resources (class 53) code.
_UNAVAILABLE_SQLSTATES: Final = frozenset({"57P01", "57P02", "57P03"})
_UNAVAILABLE_CLASSES: Final = ("08", "53")


def is_database_unavailable(exc: BaseException) -> bool:
    """FTF-LOOP-0-F1 / FTF-LOOP0-F2: True only for a driver error that means the connection to the
    database is gone or was never made: a connection SQLAlchemy has marked invalidated (its
    dialect's disconnect test), a connection-exception or insufficient-resources SQLSTATE (class
    08 or 53), a server shutdown (57P01-03), or an ``OperationalError`` with no SQLSTATE raised
    while connecting (no statement: the pool could not open a connection -- refused, DNS, TLS, a
    wrong password). A no-SQLSTATE ``OperationalError`` raised by a statement on a live connection
    ("another command is already in progress") is a bug, not an outage: it surfaces as itself, as
    does a programming error (a missing table or column, a constraint)."""
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated:
        return True
    if not isinstance(exc, OperationalError):
        return False
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if sqlstate is None:
        return exc.statement is None
    return sqlstate in _UNAVAILABLE_SQLSTATES or sqlstate[:2] in _UNAVAILABLE_CLASSES


#: FTF-LOOP0-F2: the typed code for a connection lost during COMMIT: the write may or may not have
#: landed, so no Retry-After is sent (a client following it could duplicate a committed write).
DATABASE_OUTCOME_UNKNOWN: Final = "database_outcome_unknown"
_OUTCOME_UNKNOWN = "sovra_commit_outcome_unknown"
#: FTF-LOOP0-F3: per-connection flags in `Connection.info` (they live with the pooled DBAPI
#: connection, so every `begin` clears them): the transaction sent a statement that may have
#: written, and the connection is between SQLAlchemy's `commit` event and the end of that commit.
_WROTE = "sovra_wrote"
_COMMITTING = "sovra_committing"
#: Statements that never write table data: reads, session/transaction-local context (`SET LOCAL`,
#: `set_config` via SELECT, `RESET`) and transaction control (savepoints, `BEGIN`). Anything else
#: counts as a possible write (a WITH query, DDL, raw INSERT/UPDATE/DELETE text, an ORM flush):
#: misreading a write as a read would send Retry-After on a write that may have landed, so the
#: default is "wrote". No SELECT in this codebase calls a function that writes table data.
_NON_WRITE_WORDS: Final = frozenset(
    {"SELECT", "SHOW", "SET", "RESET", "SAVEPOINT", "RELEASE", "BEGIN"}
)
_LEADING_NOISE = re.compile(r"(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.S)
_FIRST_WORDS = re.compile(r"([A-Za-z]+)(?:\s+([A-Za-z]+))?")


def statement_may_write(statement: str) -> bool:
    """FTF-LOOP0-F3: False only for a statement whose first word (after leading whitespace and
    SQL comments, any case) is a known non-write, or for `ROLLBACK TO`."""
    rest = _LEADING_NOISE.sub("", statement, count=1)  # the leftmost match is at 0
    words = _FIRST_WORDS.match(rest)
    if words is None:
        return True
    first, second = words.group(1).upper(), (words.group(2) or "").upper()
    if first in _NON_WRITE_WORDS:
        return False
    return not (first == "ROLLBACK" and second == "TO")


@event.listens_for(Engine, "begin")
def _transaction_began(conn: Connection) -> None:
    # Every later statement, and every rollback, follows a new begin on the connection: marks
    # left by a finished transaction are cleared before anything else can fail on it.
    conn.info.pop(_WROTE, None)
    conn.info.pop(_COMMITTING, None)


@event.listens_for(Engine, "before_cursor_execute")
def _note_write(
    conn: Connection, _cursor: Any, statement: str, _params: Any, _context: Any, _many: bool
) -> None:
    if statement_may_write(statement):
        conn.info[_WROTE] = True


@event.listens_for(Engine, "commit")
def _commit_started(conn: Connection) -> None:
    conn.info[_COMMITTING] = True


@event.listens_for(Engine, "handle_error")
def _tag_commit_failure(context: Any) -> None:
    """A driver error on a connection that is committing a transaction that may have written is
    tagged, so the classifiers can tell a lost write COMMIT from a lost statement or a lost
    read-only COMMIT (which changed nothing, so a retry is safe)."""
    conn = context.connection
    wrapped = context.sqlalchemy_exception
    # A non-driver error (a cancellation, an interpreter exit, a bug in the driver's Python code)
    # has no SQLAlchemy wrapper: never touch it -- it must surface exactly as raised.
    if wrapped is None or conn is None:
        return
    # An already-invalidated connection (a failed reconnect) is never a COMMIT in flight, and
    # reading its `info` would try to reconnect again from inside this handler.
    if conn.invalidated:
        return
    # Both marks stay until the next `begin` clears them (a failed COMMIT invalidates the
    # connection, so nothing else can fail on it before then).
    if conn.info.get(_COMMITTING, False) and conn.info.get(_WROTE, False):
        setattr(wrapped, _OUTCOME_UNKNOWN, True)


def is_commit_outcome_unknown(exc: BaseException) -> bool:
    """FTF-LOOP0-F2: True for a connection lost while its COMMIT was in flight -- the server may
    have committed before the connection went. FTF-LOOP0-F3: only for a transaction that may have
    written; a lost read-only COMMIT changed nothing and is plain `database_unavailable`. A
    commit that failed with the connection still up (a deferred constraint, a serialization
    failure) has a known outcome and is not this."""
    return getattr(exc, _OUTCOME_UNKNOWN, False) is True and is_database_unavailable(exc)


def database_outage(exc: BaseException) -> HTTPException | None:
    """FTF-LOOP-0-F1: the typed 503 for a database outage, or None for anything else (which the
    caller re-raises unchanged). A busy database (a lock or statement past its bound, no free
    pooled connection) is ``database_busy``; one that cannot be reached is
    ``database_unavailable``. Both carry ``Retry-After`` (Law 17: blocked, never an untyped 500)."""
    retry = {"Retry-After": str(DATABASE_BUSY_RETRY_AFTER_SECONDS)}
    if isinstance(exc, PoolTimeoutError) or is_database_busy(exc):
        return HTTPException(status_code=503, detail=DATABASE_BUSY, headers=retry)
    if is_commit_outcome_unknown(exc):
        log_database_unavailable(exc)
        return HTTPException(status_code=503, detail=DATABASE_OUTCOME_UNKNOWN)
    if is_database_unavailable(exc):
        log_database_unavailable(exc)
        return HTTPException(status_code=503, detail=DATABASE_UNAVAILABLE, headers=retry)
    return None


def log_database_unavailable(exc: BaseException) -> None:
    """FTF-LOOP0-F2: one warning for a database the API cannot reach. Only the driver error's type
    and SQLSTATE are logged -- never its message, which can carry a host, a role name or a DSN.
    A permanent misconfiguration (a wrong password, a missing database: no SQLSTATE either) is
    answered as transient ``database_unavailable``; this line is what makes it visible."""
    orig = getattr(exc, "orig", None)
    _log.warning(
        "database unavailable: %s (sqlstate=%s, connection_invalidated=%s)",
        type(orig).__name__ if orig is not None else type(exc).__name__,
        getattr(orig, "sqlstate", None),
        getattr(exc, "connection_invalidated", False),
    )


def database_unavailable_response() -> JSONResponse:
    """FTF-LOOP0-F2: 503 ``database_unavailable`` with ``Retry-After``, in the API's envelope."""
    return JSONResponse(
        {"detail": DATABASE_UNAVAILABLE},
        status_code=503,
        headers={"Retry-After": str(DATABASE_BUSY_RETRY_AFTER_SECONDS)},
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
    ``database_busy``; a database the API cannot reach (FTF-LOOP0-F2: ``is_database_unavailable``)
    as 503 ``database_unavailable``, logged. Any other database error is re-raised unchanged
    (still a 500)."""

    async def on_pool_timeout(_request: Request, _exc: Exception) -> JSONResponse:
        return database_busy_response()

    async def on_database_error(_request: Request, exc: Exception) -> JSONResponse:
        if is_database_busy(exc):
            return database_busy_response()
        if is_commit_outcome_unknown(exc):
            log_database_unavailable(exc)
            return JSONResponse({"detail": DATABASE_OUTCOME_UNKNOWN}, status_code=503)
        if is_database_unavailable(exc):
            log_database_unavailable(exc)
            return database_unavailable_response()
        raise exc

    app.add_exception_handler(PoolTimeoutError, on_pool_timeout)
    app.add_exception_handler(DBAPIError, on_database_error)
