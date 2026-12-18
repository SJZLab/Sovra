"""FTF-LOOP-2-T-W task proof (no database): the ingestion step records a busy database as such.

A step whose work hits a busy database -- a lock wait past the API's bound (SQLSTATE 55P03), a
statement cancelled at its bound (57014, FTF-LOOP-2-T-F3), or no
free pooled connection (`sqlalchemy.exc.TimeoutError`) -- is recorded `blocked` (transient) with
the code `database_busy` and a retry after one lock-wait bound (`not_before`), so the ingestion
panel retries it on its own; never `failed` (Law 17). Any other unexpected error is still
`internal_error`, transient, with no retry time; another database error is not called busy.

The web half of the slice (the shared busy text on every screen, the panel retrying, the export
and model-role keys kept) is apps/web/tests/ftf_loop2t_w.spec.tsx.
"""

from __future__ import annotations

import contextlib
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402
from sqlalchemy.exc import TimeoutError as PoolTimeoutError  # noqa: E402

from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-LOOP-2-T-W"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


class _Driver(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("driver text")
        if sqlstate is not None:
            self.sqlstate = sqlstate


class _Plan:
    ids = (uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3))
    token = "tok"
    watermark: dict[str, object] = {}


class _Runtime:
    @staticmethod
    def clock() -> str:
        return "now"


def _step(raised: BaseException) -> dict[str, Any]:
    recorded: dict[str, Any] = {}

    def record_outcome(_session: Any, _context: Any, **kwargs: Any) -> str:
        recorded.update(kwargs)
        return "row"

    @contextlib.contextmanager
    def session_for(_factory: Any, _context: Any) -> Any:
        yield object()

    def advance(*_a: Any, **_k: Any) -> Any:
        raise raised

    replaced: dict[tuple[Any, str], Any] = {
        (service, "_claim"): lambda *_a, **_k: (_Plan(), None),
        (service, "_advance"): advance,
        (service, "tenant_scoped_session_for"): session_for,
        (service, "ingestion_view"): lambda row: {"row": row},
        (service, "abort_upload"): lambda *_a, **_k: None,
        (service, "_target"): lambda *_a, **_k: None,
        (service.store, "record_outcome"): record_outcome,
    }
    saved = {key: getattr(*key) for key in replaced}
    for (owner, name), value in replaced.items():
        setattr(owner, name, value)
    try:
        view = service.run_ingestion_step(
            None,  # type: ignore[arg-type]
            TenantContext(organization_id=uuid.UUID(int=9)),
            project_id=uuid.UUID(int=1),
            connection_id=uuid.UUID(int=2),
            ingestion_id=uuid.UUID(int=3),
            include_held_out=False,
            runtime=_Runtime(),  # type: ignore[arg-type]
            actor=None,  # type: ignore[arg-type]
        )
    finally:
        for (owner, name), value in saved.items():
            setattr(owner, name, value)
    return {**recorded, "view": view}


def main() -> int:
    busy: tuple[tuple[str, BaseException], ...] = (
        ("a lock wait past the bound (55P03)", OperationalError("UPDATE", {}, _Driver("55P03"))),
        # FTF-LOOP-2-T-F3 (pre-review A1 of FTF-LOOP-2-T-F1): a statement cancelled at the API's
        # statement_timeout is the same busy database.
        (
            "a statement cancelled at the bound (57014)",
            OperationalError("UPDATE", {}, _Driver("57014")),
        ),
        ("no free pooled connection", PoolTimeoutError("QueuePool limit reached")),
    )
    for label, exc in busy:
        got = _step(exc)
        check(
            "I",
            f"{label} is recorded blocked as database_busy, retried after 5 s "
            f"(code={got.get('code')}, transient={got.get('transient')}, "
            f"retry_after={got.get('retry_after')})",
            got.get("code") == "database_busy"
            and got.get("transient") is True
            and got.get("retry_after") == 5.0
            and got.get("view") == {"row": "row"},
        )
    other: tuple[tuple[str, BaseException], ...] = (
        ("another database error (40001)", OperationalError("UPDATE", {}, _Driver("40001"))),
        ("a database error without a SQLSTATE", OperationalError("UPDATE", {}, _Driver(None))),
        ("an IntegrityError", IntegrityError("INSERT", {}, _Driver("23505"))),
        ("a non-database error", RuntimeError("boom")),
    )
    for label, exc in other:
        got = _step(exc)
        check(
            "I",
            f"{label} is still internal_error, transient, with no retry time "
            f"(code={got.get('code')}, retry_after={got.get('retry_after')})",
            got.get("code") == "internal_error"
            and got.get("transient") is True
            and got.get("retry_after") is None,
        )
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
