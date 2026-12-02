#!/usr/bin/env python3
"""FTF-1504-F2 -- the project-name conflict mapping in `project_crud` (no DB).

`_flush_or_name_conflict` turns ONLY the workspace-unique name constraint
(`uq_projects_workspace_id_name`) into `ProjectNameConflictError` (the route's typed 409); any
other integrity error must propagate unchanged, never be swallowed or relabelled, and a clean
flush raises nothing. The real-Postgres proof of both routes (and of the cross-project body
references) is tests/integration/test_ftf_1504_f2_cross_project_refs.py.

Run directly: python3 tests/tasks/test_ftf_1504_f2.py
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.projects import project_crud  # noqa: E402

CID = "FTF-1504-F2"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


class _Session:
    """Records the savepoint and raises `error` from `flush` (None = a clean flush)."""

    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.savepoints = 0
        self.flushed = 0

    @contextlib.contextmanager
    def begin_nested(self) -> Iterator[None]:
        self.savepoints += 1
        yield

    def flush(self) -> None:
        self.flushed += 1
        if self.error is not None:
            raise self.error


def _integrity(constraint: Any) -> IntegrityError:
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint))
    return IntegrityError("INSERT INTO projects ...", {}, orig)  # type: ignore[arg-type]


def _outcome(error: BaseException | None) -> tuple[str, _Session, BaseException | None]:
    session = _Session(error)
    try:
        project_crud._flush_or_name_conflict(session)  # type: ignore[arg-type]
    except project_crud.ProjectNameConflictError as exc:
        return "conflict", session, exc
    except IntegrityError as exc:
        return "integrity", session, exc
    return "ok", session, None


def test_name_conflict_mapping() -> None:
    kind, session, _ = _outcome(None)
    check("a clean flush raises nothing", kind == "ok" and session.flushed == 1)
    check("the flush runs inside a savepoint", session.savepoints == 1)
    kind, _, exc = _outcome(_integrity("uq_projects_workspace_id_name"))
    check(
        "the workspace-unique name constraint becomes ProjectNameConflictError", kind == "conflict"
    )
    check(
        "the conflict message names no constraint or table",
        exc is not None and "uq_" not in str(exc) and "projects" not in str(exc),
    )
    check(
        "the conflict is not a ValueError (the route must not answer it as a 400)",
        not isinstance(exc, ValueError),
    )
    for other in (
        "fk_projects_org_workspace",
        "uq_projects_org_id",
        None,
        42,
        "UQ_PROJECTS_WORKSPACE_ID_NAME ",
    ):
        kind, _, exc = _outcome(_integrity(other))
        check(f"any other integrity error ({other!r}) propagates unchanged", kind == "integrity")
    plain = IntegrityError("INSERT", {}, Exception("no diag"))
    kind, _, exc = _outcome(plain)
    check("an integrity error without diagnostics propagates unchanged", exc is plain)
    boom = RuntimeError("connection lost")
    session = _Session(boom)
    try:
        project_crud._flush_or_name_conflict(session)  # type: ignore[arg-type]
        raised = None
    except BaseException as exc:  # noqa: BLE001
        raised = exc
    check("a non-integrity error propagates unchanged", raised is boom)


def main() -> None:
    test_name_conflict_mapping()
    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} project-name conflict mapping: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
