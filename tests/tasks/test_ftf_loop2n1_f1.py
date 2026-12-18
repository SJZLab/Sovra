"""FTF-LOOP2N-1-F1 task proof (no database): every Argilla-reaching review handler on the Argilla
handlers' own bounded threads; a concurrent first respond answers a retryable 503, never 403.

FTF-LOOP2N-1 put review `respond` on `run_argilla_off_loop` (app/reviews/argilla_threads.py: 8
threads, a 30 s wait on the loop, then 503 `argilla_capacity_exhausted`). This slice routes the
other Argilla-reaching review handlers through the same gate, so one stuck Argilla can never
drain the shared default limiter: `create_queue` and `create_export` (off the loop on the shared
limiter since FTF-LOOP1B2) and `list_items`, `reconcile` and `sync_reviewers` (plain `def` on
FastAPI's threadpool since FTF-LOOP1A, now `async def` with the old body off the loop).

Finding F3 of FTF-LOOP2N-1's pre-review (a concurrent first respond) was first answered here as a
retryable 503; FTF-LOOP2N-1-F4 replaced that with adopting the Argilla user, so its proofs live in
tests/tasks/test_ftf_loop2n1_f4.py.

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers (33
   `awaits_then_blocks`, 0 `awaits_then_net`, 70 `no_await_db`, 0 `no_await_net`, 31
   `truly_async`), no problem; each of the six Argilla-reaching review handlers is `truly_async`
   and awaits exactly one `run_argilla_off_loop` of its router's plain-`def` `_<name>_off_loop`,
   making no blocking call itself; none of them is a plain `def` or pinned in `DEF_HANDLERS`;
   no review route module awaits `run_in_threadpool` any more.
R  through FastAPI's TestClient with the routes' helpers replaced: an identity-store error on
   `respond` is still 403 `reviewer_not_authorized`; `argilla_capacity_exhausted` is a 503 code of
   both review route modules.

The behaviour on a real server and PostgreSQL (each moved handler with its peer held, and the shared
bound across handlers) is
tests/integration/test_ftf_loop2n1_f1_off_loop.py.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import sys
import textwrap
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402

CID = "FTF-LOOP2N-1-F1"
FAILURES: list[str] = []
QUEUE = "app/reviews/review_queue_routes.py"
EXPORT = "app/reviews/review_export_routes.py"
GATED = (
    (QUEUE, "create_queue"),
    (QUEUE, "list_items"),
    (QUEUE, "respond"),
    (QUEUE, "reconcile"),
    (QUEUE, "sync_reviewers"),
    (EXPORT, "create_export"),
)


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _calls(fn: Any) -> tuple[list[ast.Call], set[str]]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    nodes = list(ahc._own(tree))
    awaited = [n.value for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)]
    ids = {id(c) for c in awaited}
    called = {ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call) and id(n) not in ids}
    return awaited, called


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    found = ahc.async_handlers(real)
    counts = {c: sum(1 for v in found.values() if v == c) for c in sorted(ahc.CLASSES)}
    check(
        "S",
        f"the real app: {walked} routes, {len(found)} async handlers {counts}, problems {problems}",
        walked == 151
        and problems == []
        and len(found) == len(ahc.ASYNC_HANDLERS) == 134
        and counts
        == {
            "awaits_then_blocks": 33,
            "awaits_then_net": 0,
            "no_await_db": 70,
            "no_await_net": 0,
            "truly_async": 31,
        },
    )
    endpoints = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    for key in GATED:
        fn = endpoints.get(key)
        if fn is None:
            check("S", f"{key}: served", False)
            continue
        awaited, called = _calls(fn)
        gated = [
            c
            for c in awaited
            if ast.unparse(c.func) == "run_argilla_off_loop"
            and c.args
            and isinstance(c.args[0], ast.Name)
        ]
        first = gated[0].args[0] if len(gated) == 1 else None
        target = (
            inspect.getclosurevars(fn).nonlocals.get(first.id)
            if isinstance(first, ast.Name)
            else None
        )
        on_loop = sorted(called & (ahc.DB_CALLS | ahc.NET_CALLS))
        check(
            "S",
            f"{key[1]}: {ahc.classify(fn)} (listed {ahc.ASYNC_HANDLERS.get(key)}), awaits "
            f"{[ast.unparse(c.func) for c in awaited]}, one run_argilla_off_loop("
            f"{getattr(target, '__name__', target)}); blocks on the loop on {on_loop}; pinned def: "
            f"{key in ahc.DEF_HANDLERS}",
            inspect.iscoroutinefunction(fn)
            and ahc.classify(fn) == ahc.ASYNC_HANDLERS.get(key) == "truly_async"
            and len(gated) == 1
            and "run_in_threadpool" not in {ast.unparse(c.func) for c in awaited}
            and inspect.isfunction(target)
            and not inspect.iscoroutinefunction(target)
            and target.__name__ == f"_{key[1]}_off_loop"
            and f"_{key[1]}_off_loop" not in called
            and on_loop == []
            and key not in ahc.DEF_HANDLERS,
        )
    for module in (QUEUE, EXPORT):
        source = (ROOT / "apps" / "api" / module).read_text(encoding="utf-8")
        check(
            "S",
            f"{module} awaits no run_in_threadpool (the gate is the only way off the loop)",
            "run_in_threadpool(" not in source and "run_argilla_off_loop(" in source,
        )


def part_r() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.reviews import argilla_identity_store as identities
    from app.reviews import review_queue_routes as _qr

    qr: Any = _qr
    org, project, queue_id, scope_id = (uuid.UUID(int=n) for n in (61, 62, 63, 64))
    state: dict[str, Any] = {}

    class _Rows:
        def __init__(self, rows: list[Any], scalar: Any = None) -> None:
            self.rows, self._scalar = rows, scalar

        def scalar(self) -> Any:
            return self._scalar

        def all(self) -> list[Any]:
            return self.rows

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def execute(_s: Any, _o: Any, statement: Any, _p: Any = None) -> _Rows:
        sql = str(statement)
        if "FROM argilla_review_scopes WHERE project_id" in sql:
            return _Rows([], scope_id)
        return _Rows([("https://i", "reviewer-2", uuid.UUID(int=65), "active")])

    def converge(*_a: Any, **_k: Any) -> str | None:
        raise state["raise"]

    replaced = {
        "tenant_scoped_session_for": session_for,
        "execute_tenant_scoped": execute,
        "_queue_row": lambda *_a, **_k: SimpleNamespace(
            id=queue_id, dataset_id=uuid.UUID(int=66), scope_id=scope_id
        ),
        "_item_exists": lambda *_a, **_k: True,
        "dataset_visibility": lambda *_a, **_k: (True, True),
        "read_scope_binding": lambda *_a, **_k: SimpleNamespace(scope_id=scope_id),
        "endpoint_of": lambda *_a, **_k: SimpleNamespace(transport=lambda k=None: k),
        "require_binding_unchanged": lambda *_a: None,
        "_scope_record": lambda *_a, **_k: "scope-record",
        "_owner_client": lambda _e: "owner-client",
        "_converge_reviewer": converge,
    }
    saved = {name: getattr(qr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(qr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            qr.build_review_queue_router(
                lambda: None,
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin-1"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                openbao_factory=lambda: "openbao-config",
                storage_factory=lambda: None,
                argilla_policy_factory=lambda: None,
            )
        )
        client = TestClient(app, raise_server_exceptions=False)
        base = f"/api/v1/organizations/{org}/projects/{project}/reviews"
        body = {"record_id": "rec-1", "decision": "accept", "expected_version": 0}

        state["raise"] = identities.ArgillaIdentityError("other")
        r = client.post(f"{base}/{queue_id}/responses", json=body)
        check(
            "R",
            f"any other identity-store error is still a refusal: {r.status_code} {r.json()} "
            f"(Retry-After {r.headers.get('retry-after')})",
            r.status_code == 403
            and r.json() == {"detail": "reviewer_not_authorized"}
            and "retry-after" not in r.headers,
        )
    finally:
        for name, value in saved.items():
            setattr(qr, name, value)
    from app.reviews import review_export_routes as er

    check(
        "R",
        "argilla_capacity_exhausted is a 503 code of the queue and the export routes",
        qr.ERROR_STATUS.get("argilla_capacity_exhausted") == 503
        and er.ERROR_STATUS.get("argilla_capacity_exhausted") == 503,
    )


def main() -> int:
    part_s()
    part_r()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
