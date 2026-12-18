"""FTF-H012-F7: whether a transaction whose COMMIT raised was committed, read from its status.

A COMMIT that raised is ambiguous: the server may have committed and then lost the connection,
may have aborted, or may still be finishing the COMMIT. FTF-H012-F6 decided by looking for the
new row from a fresh session, but a COMMIT still in progress is not visible yet, so a row that
was about to appear lost its secrets. The transaction's own status does not have that gap:
`current_transaction_id` reads `txid_current()` inside the transaction (before the COMMIT), and
after a COMMIT error `transaction_outcome` asks a fresh session `pg_xact_status` for it.

Only `aborted` is a definite "not committed". `in progress` is asked again a few times
(`IN_PROGRESS_RETRIES` x `IN_PROGRESS_WAIT_SECONDS`) and then left unknown; a NULL status (the id
is too old or wrapped), an error, a missing id or a database that is not PostgreSQL is unknown.
Unknown always keeps what the caller would remove (the backstop sweep owns what is left).
`pg_xact_status` and `txid_current` are built-in functions any role may execute; they read no
table, so row-level security does not apply to them."""

from __future__ import annotations

import enum
import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager

from sqlalchemy import text
from sqlalchemy.orm import Session

_LOGGER = logging.getLogger(__name__)


class Outcome(enum.Enum):
    COMMITTED = "committed"
    ABORTED = "aborted"
    UNKNOWN = "unknown"


IN_PROGRESS_RETRIES = 3
IN_PROGRESS_WAIT_SECONDS = 0.2

_STATUS = text("SELECT pg_xact_status(CAST(CAST(:transaction_id AS text) AS xid8))")


def current_transaction_id(session: Session) -> int | None:
    """The id of `session`'s open transaction (`txid_current()`), or None when it is not
    PostgreSQL or the read itself failed: the caller then never removes anything on a COMMIT
    error. Called after the transaction has written, so it already has an id.

    Only the read's own failure is absorbed, and only once its SAVEPOINT has rolled back: a
    failed statement (a query cancel, a timeout) leaves the whole transaction aborted, its COMMIT
    then rolls back without raising, and the create would answer success for a row never
    committed. Rolled back to the savepoint, the create's own writes still commit (with no id,
    so a later COMMIT error keeps its secrets). A failure of the SAVEPOINT, its RELEASE or its
    ROLLBACK TO is not absorbed: the transaction may be aborted, so the error propagates and the
    create fails visibly (its stored secrets are left to the backstop sweep). SQLAlchemy emits
    the SAVEPOINT with the first statement inside it, so its failure surfaces as the read's:
    after the rollback, `SELECT 1` proves the transaction still usable, and raises (propagated)
    when it is aborted. `txid_current()` inside a savepoint is still the top-level id."""
    if session.get_bind().dialect.name != "postgresql":
        return None
    savepoint = session.begin_nested()
    try:
        transaction_id = int(session.execute(text("SELECT txid_current()")).scalar_one())
    except Exception as exc:  # noqa: BLE001 -- no id: a later COMMIT error keeps everything
        savepoint.rollback()
        session.execute(text("SELECT 1"))  # raises when the transaction is aborted
        _LOGGER.warning("could not read the transaction id: %s", type(exc).__name__)
        return None
    savepoint.commit()
    return transaction_id


def transaction_outcome(
    fresh_session: Callable[[], AbstractContextManager[Session]],
    transaction_id: int | None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    """COMMITTED or ABORTED as `pg_xact_status` reports it from a fresh session; `in
    progress` is asked again up to `IN_PROGRESS_RETRIES` times, `IN_PROGRESS_WAIT_SECONDS`
    apart. Anything else is `unknown`: still in progress after that, a NULL status, an error
    (logged by exception class only) or no id."""
    if transaction_id is None:
        return Outcome.UNKNOWN
    try:
        with fresh_session() as session:
            for attempt in range(IN_PROGRESS_RETRIES + 1):
                status = session.execute(_STATUS, {"transaction_id": transaction_id}).scalar()
                if status == "committed":
                    return Outcome.COMMITTED
                if status == "aborted":
                    return Outcome.ABORTED
                if status != "in progress" or attempt == IN_PROGRESS_RETRIES:
                    return Outcome.UNKNOWN
                sleep(IN_PROGRESS_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001 -- an unknown outcome keeps everything
        _LOGGER.warning("could not read a transaction's status: %s", type(exc).__name__)
    return Outcome.UNKNOWN
