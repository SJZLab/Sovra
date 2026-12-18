#!/usr/bin/env python3
"""FTF-LOOP2N-1-F2 -- the Argilla binding is resolved (DNS, OpenBao) only after the handler's
database session has closed, and re-read before anything is written.

S  structure, from the route modules' own syntax trees: in each of the six Argilla-reaching
   review handlers (create_queue, list_items, respond, reconcile, sync_reviewers, create_export)
   the binding row is read inside a `tenant_scoped_session_for` block and nothing that resolves
   it (DNS, OpenBao, an endpoint or owner client) is called inside one; every handler that writes
   re-checks the binding (`resolve_for_write` / `require_binding_unchanged`), the read
   (list_items) does not.
B  the binding: `read_scope_binding` / `read_org_binding` snapshot the row; `endpoint_of` resolves
   exactly that row; `require_binding_unchanged` re-reads it under a share lock and refuses any
   difference (binding id, mode, endpoint, key reference, a vanished row) with
   `argilla_binding_changed`.
R  the routes at run time: the binding is read inside a session, resolved with none open, and
   re-checked inside a new one; a changed binding answers 409 `argilla_binding_changed` from
   respond, reconcile, sync_reviewers and create_queue before any write; list_items never
   re-checks; both routers state the code as 409.
W  the response's own write transaction: `submit_review_response(before_write=...)` runs the
   guard on the very session that locked the item and later inserts the row, after the lock and
   before the Argilla write; a guard that refuses leaves Argilla, the rows and the audit
   untouched. respond passes `require_binding_unchanged` as that guard: an edit committed after
   the route's own re-check (a deterministic interleaving) is still refused 409 before the write.

No database required. Run: python3 tests/tasks/test_ftf_loop2n1_f2.py
"""

from __future__ import annotations

import ast
import contextlib
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

CID = "FTF-LOOP2N-1-F2"
FAILURES: list[str] = []
QUEUE = ROOT / "apps/api/app/reviews/review_queue_routes.py"
EXPORT = ROOT / "apps/api/app/reviews/review_export_routes.py"
HANDLERS = {
    QUEUE: (
        "_create_queue_off_loop",
        "_list_items_off_loop",
        "_respond_off_loop",
        "_reconcile_off_loop",
        "_sync_reviewers_off_loop",
    ),
    EXPORT: ("_create_export_off_loop",),
}
RESOLVING = frozenset(
    {
        "endpoint_of",
        "owner_api_of",
        "resolve_binding",
        "resolve_for_write",
        "resolve_scope_endpoint",
        "resolve_org_endpoint",
        "resolve_owner_api",
        "check_endpoint",
        "resolve_secret_ref",
        "scope_endpoint",
    }
)
READING = frozenset({"read_scope_binding", "read_org_binding"})
RECHECK = frozenset({"resolve_for_write", "require_binding_unchanged"})


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _outcome(fn: Any) -> Any:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - the type and code are what is checked
        return getattr(exc, "code", type(exc).__name__)


def _name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _calls(node: ast.AST) -> set[str]:
    return {_name(n) for n in ast.walk(node) if isinstance(n, ast.Call)}


def _session_blocks(fn: ast.AST) -> list[ast.With]:
    return [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.With)
        and any(
            isinstance(i.context_expr, ast.Call)
            and _name(i.context_expr) == "tenant_scoped_session_for"
            for i in n.items
        )
    ]


def _functions(path: Path) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(path.read_text())
    return {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


def part_s() -> None:
    for path, names in HANDLERS.items():
        found = _functions(path)
        for name in names:
            fn = found.get(name)
            if fn is None:
                check("S", f"{name} exists", False)
                continue
            blocks = _session_blocks(fn)
            inside = set().union(*(_calls(b) for b in blocks)) if blocks else set()
            everywhere = _calls(fn)
            writes = name != "_list_items_off_loop"
            check(
                "S",
                f"{name}: reads its binding in a session ({sorted(inside & READING)}), resolves "
                f"nothing there ({sorted(inside & RESOLVING)}); re-checks before writing "
                f"{sorted(everywhere & RECHECK)} (writes: {writes})",
                bool(inside & READING)
                and not inside & RESOLVING
                and bool(everywhere & RECHECK) == writes
                and (writes or "resolve_binding" in everywhere),
            )
    fns = _functions(QUEUE)
    rfw = fns.get("resolve_for_write")
    blocks = _session_blocks(rfw) if rfw is not None else []
    inside = set().union(*(_calls(b) for b in blocks)) if blocks else set()
    outside = (_calls(rfw) - inside) if rfw is not None else set()
    check(
        "S",
        f"resolve_for_write resolves with no session open ({sorted(outside & RESOLVING)}) and "
        f"re-reads the binding inside one ({sorted(inside & RECHECK)})",
        "resolve_binding" in outside
        and "require_binding_unchanged" in inside
        and not inside & RESOLVING,
    )


def part_b() -> None:
    from app.db.tenant_context import TenantContext
    from app.reviews import review_export_routes as _xr

    xr: Any = _xr
    org, scope, binding_id = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
    ctx = TenantContext(organization_id=org)
    row = (binding_id, "internal_service", "http://argilla:6900", "openbao://secret/argilla/k")
    state: dict[str, Any] = {"row": row, "sql": []}

    def execute(_s: Any, o: Any, statement: Any, params: Any = None) -> Any:
        state["sql"].append((o, str(statement), params))
        return SimpleNamespace(first=lambda: state["row"])

    saved = {n: getattr(xr, n) for n in ("execute_tenant_scoped", "_endpoint_of")}
    xr.execute_tenant_scoped = execute
    resolved: list[Any] = []

    def fake_endpoint_of(r: Any, cfg: Any, pol: Any) -> Any:
        resolved.append((r, cfg, pol))
        return "endpoint"

    xr._endpoint_of = fake_endpoint_of
    try:
        snap = xr.read_scope_binding(None, ctx, scope_id=scope)
        org_snap = xr.read_org_binding(None, ctx)
        check(
            "B",
            f"the scope and organization snapshots carry the row: {snap}, {org_snap}",
            (snap.binding_id, snap.deployment_mode, snap.approved_endpoint, snap.secret_reference)
            == row
            and snap.scope_id == scope
            and org_snap.scope_id is None
            and state["sql"][0][2] == {"scope": scope}
            and state["sql"][1][2] == {"org": org}
            and "FOR SHARE" not in state["sql"][0][1],
        )
        state["row"] = None
        check(
            "B",
            "a missing row is no snapshot",
            xr.read_scope_binding(None, ctx, scope_id=scope) is None,
        )
        state["row"] = row
        got = xr.endpoint_of(snap, openbao_config="cfg", policy="pol")
        check(
            "B",
            f"endpoint_of resolves exactly the snapshot's row: {resolved}",
            got == "endpoint" and resolved == [(row, "cfg", "pol")],
        )
        resolved.clear()
        xr._endpoint_of = saved["_endpoint_of"]
        check(
            "B",
            "endpoint_of without a binding is argilla_not_configured",
            _outcome(lambda: xr.endpoint_of(None, openbao_config="cfg", policy=None))
            == "argilla_not_configured",
        )
        state["sql"].clear()
        check(
            "B",
            "an unchanged binding passes the re-check",
            _outcome(lambda: xr.require_binding_unchanged(None, ctx, snap)) is None,
        )
        o, sql, params = state["sql"][-1]
        check(
            "B",
            f"the scope re-check locks the binding row: {sql[-40:]!r} {params}",
            o == org and sql.endswith("FOR SHARE OF b") and params == {"scope": scope},
        )
        xr.require_binding_unchanged(None, ctx, org_snap)
        o, sql, params = state["sql"][-1]
        check(
            "B",
            f"the organization re-check locks its row: {sql[-40:]!r} {params}",
            sql.endswith("FOR SHARE") and "OF b" not in sql and params == {"org": org},
        )
        for label, changed in (
            ("another binding", (uuid.UUID(int=9), *row[1:])),
            ("another mode", (row[0], "external", *row[2:])),
            ("another endpoint", (*row[:2], "http://argilla:6901", row[3])),
            ("another key reference", (*row[:3], "openbao://secret/argilla/k2")),
            ("no row", None),
        ):
            state["row"] = changed
            check(
                "B",
                f"{label} is argilla_binding_changed",
                _outcome(lambda: xr.require_binding_unchanged(None, ctx, snap))
                == "argilla_binding_changed",
            )
        state["row"] = row
        fake_endpoint = SimpleNamespace(transport=lambda: "owner-transport")
        saved_endpoint_of, saved_api = xr.endpoint_of, xr.ArgillaReviewApi
        asked: list[Any] = []

        def fake_resolve(b: Any, **kw: Any) -> Any:
            asked.append((b, kw))
            return fake_endpoint

        xr.endpoint_of = fake_resolve
        xr.ArgillaReviewApi = lambda transport: ("api", transport)
        try:
            api = xr.owner_api_of(snap, openbao_config="cfg", policy="pol")
        finally:
            xr.endpoint_of, xr.ArgillaReviewApi = saved_endpoint_of, saved_api
        check(
            "B",
            f"owner_api_of builds the provisioning client on the snapshot's endpoint: {api}",
            api == ("api", "owner-transport")
            and asked == [(snap, {"openbao_config": "cfg", "policy": "pol"})],
        )
    finally:
        for n, v in saved.items():
            setattr(xr, n, v)
    check(
        "B",
        "argilla_binding_changed is 409 on both routers",
        xr.ERROR_STATUS.get("argilla_binding_changed") == 409,
    )


def part_r() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.reviews import review_export_routes as _xr
    from app.reviews import review_queue_routes as _qr

    qr: Any = _qr
    xr: Any = _xr
    org, project, queue_id, scope_id = (uuid.UUID(int=n) for n in (91, 92, 93, 94))
    events: list[tuple[str, int]] = []
    state: dict[str, Any] = {"depth": 0, "changed": False}

    @contextlib.contextmanager
    def session_for(_f: Any, _c: Any) -> Any:
        state["depth"] += 1
        try:
            yield object()
        finally:
            state["depth"] -= 1

    class _Rows:
        def __init__(self, rows: list[Any], scalar: Any = None) -> None:
            self.rows, self._scalar = rows, scalar

        def scalar(self) -> Any:
            return self._scalar

        def all(self) -> list[Any]:
            return self.rows

        def first(self) -> Any:
            return None

    def execute(_s: Any, _o: Any, statement: Any, _p: Any = None) -> _Rows:
        if "FROM argilla_review_scopes WHERE project_id" in str(statement):
            return _Rows([], scope_id)
        return _Rows([])

    def read(*_a: Any, **_k: Any) -> Any:
        events.append(("read", state["depth"]))
        return SimpleNamespace(scope_id=scope_id)

    def resolve(*_a: Any, **_k: Any) -> Any:
        events.append(("resolve", state["depth"]))
        return SimpleNamespace(transport=lambda k=None: k, binding_id=uuid.UUID(int=95))

    def recheck(*a: Any) -> None:
        events.append(("recheck", state["depth"]))
        state["recheck_session"] = a[0]
        if state["changed"]:
            raise xr.OwnerApiError("argilla_binding_changed")

    def wrote(*_a: Any, **_k: Any) -> Any:
        events.append(("write", state["depth"]))
        raise AssertionError("a write ran after a changed binding")

    replaced = {
        "tenant_scoped_session_for": session_for,
        "execute_tenant_scoped": execute,
        "_queue_row": lambda *_a, **_k: SimpleNamespace(
            id=queue_id, dataset_id=uuid.UUID(int=96), scope_id=scope_id
        ),
        "_item_exists": lambda *_a, **_k: True,
        "dataset_visibility": lambda *_a, **_k: (True, True),
        "get_dataset": lambda *_a, **_k: SimpleNamespace(purpose="training"),
        "resolve_approved_mapping": lambda *_a, **_k: SimpleNamespace(mapping=None),
        "read_scope_binding": read,
        "read_org_binding": read,
        "endpoint_of": resolve,
        "require_binding_unchanged": recheck,
        "_scope_record": lambda *_a, **_k: "scope-record",
        "_owner_client": lambda _e: "owner-client",
        "_converge_reviewer": wrote,
        "reconcile_review_queue": wrote,
        "submit_review_response": wrote,
        "ArgillaReviewApi": lambda transport: transport,
    }
    saved = {name: getattr(qr, name) for name in replaced}
    saved_ensure = qr.identities.ensure_review_scope
    for name, value in replaced.items():
        setattr(qr, name, value)
    qr.identities.ensure_review_scope = wrote
    try:
        app = FastAPI()
        app.include_router(
            qr.build_review_queue_router(
                lambda: None,
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin-1"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                openbao_factory=lambda: "openbao-config",
                storage_factory=lambda: SimpleNamespace(client=lambda: None, bucket="b"),
                argilla_policy_factory=lambda: None,
            )
        )
        client = TestClient(app, raise_server_exceptions=False)
        base = f"/api/v1/organizations/{org}/projects/{project}/reviews"
        sends = {
            "respond": lambda: client.post(
                f"{base}/{queue_id}/responses",
                json={"record_id": "rec-1", "decision": "accept", "expected_version": 0},
            ),
            "reconcile": lambda: client.post(f"{base}/{queue_id}/reconcile", json={}),
            "sync_reviewers": lambda: client.post(f"{base}/reviewers/sync"),
            "create_queue": lambda: client.post(base, json={"dataset_id": str(uuid.UUID(int=97))}),
        }
        state["changed"] = True
        for label, send in sends.items():
            events.clear()
            r = send()
            check(
                "R",
                f"{label} with a changed binding: {r.status_code} {r.text[:60]}; {events}",
                r.status_code == 409
                and r.json() == {"detail": "argilla_binding_changed"}
                and events == [("read", 1), ("resolve", 0), ("recheck", 1)],
            )
        # A deterministic interleaving: the binding is edited AFTER the route's own re-check and
        # before the response's write; the guard inside the write transaction still refuses it.
        state["changed"] = False

        def interleaved_submit(*_a: Any, **kw: Any) -> Any:
            state["changed"] = True  # the edit commits now
            guard = kw.get("before_write")
            if guard is not None:
                guard("write-transaction")
            events.append(("argilla_write", state["depth"]))
            raise AssertionError("the Argilla write ran after a changed binding")

        qr._converge_reviewer = lambda *_a, **_k: None
        qr.submit_review_response = interleaved_submit
        events.clear()
        r = sends["respond"]()
        check(
            "R",
            f"respond with the binding edited after its own re-check: {r.status_code} "
            f"{r.text[:60]}; {events}; last re-check on {state.get('recheck_session')!r}",
            r.status_code == 409
            and r.json() == {"detail": "argilla_binding_changed"}
            and ("argilla_write", 0) not in events
            and state.get("recheck_session") == "write-transaction",
        )
        events.clear()
        state["changed"] = False
        r = client.get(f"{base}/{queue_id}/items")
        check(
            "R",
            f"list_items reads in a session and resolves after it, with no re-check: {events}",
            r.status_code == 200 and events == [("read", 1), ("resolve", 0)],
        )
    finally:
        for name, value in saved.items():
            setattr(qr, name, value)
        qr.identities.ensure_review_scope = saved_ensure
    check(
        "R",
        "argilla_binding_changed is 409 on the queue router",
        qr.ERROR_STATUS.get("argilla_binding_changed") == 409,
    )


def part_w() -> None:
    import importlib.util

    from app.reviews import review_export_routes as _xr
    from app.reviews import review_queue_store as _store

    xr: Any = _xr
    store: Any = _store
    spec = importlib.util.spec_from_file_location(
        "r006_p2", ROOT / "tests/tasks/test_ftf_r006_p2.py"
    )
    assert spec is not None and spec.loader is not None
    p2: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p2)

    seen: list[tuple[int, str]] = []
    with p2.env_of(records=3) as env:
        queue = p2.ready_queue(env)
        alice = env.reviewer("alice")
        real_execute = store.execute_tenant_scoped  # the env's own, installed when it started

        def recording(session: Any, org: Any, statement: Any, params: Any = None) -> Any:
            seen.append((id(session), str(statement)))
            return real_execute(session, org, statement, params)

        store.execute_tenant_scoped = recording
        try:
            guarded: list[Any] = []

            def guard(session: Any) -> None:
                guarded.append((id(session), len(p2.writes(env.server)), len(seen)))

            before = len(p2.writes(env.server))
            env.respond(queue.id, p2.rid(env, 0), alice, "accept", "", before_write=guard)
            sid, writes_then, at = guarded[0] if guarded else (None, None, 0)
            locked = [i for i, sql in seen[:at] if "FOR UPDATE" in sql]
            inserted = [i for i, sql in seen[at:] if "INSERT INTO review_responses" in sql]
            check(
                "W",
                f"the guard runs once on the write transaction's own session, after the item lock "
                f"and before the Argilla write (writes then {writes_then}, before {before})",
                len(guarded) == 1
                and locked[-1:] == [sid]
                and inserted == [sid]
                and writes_then == before
                and len(p2.writes(env.server)) > before,
            )

            def refuse(_session: Any) -> None:
                raise xr.OwnerApiError("argilla_binding_changed")

            rows = env.sql("SELECT count(*) FROM review_responses")[0][0]
            audits, before = len(env.audits), len(p2.writes(env.server))
            got = _outcome(
                lambda: env.respond(
                    queue.id, p2.rid(env, 1), alice, "accept", "", before_write=refuse
                )
            )
            check(
                "W",
                f"a refusing guard: {got}; Argilla writes {len(p2.writes(env.server)) - before}, "
                f"rows {env.sql('SELECT count(*) FROM review_responses')[0][0] - rows}, audits "
                f"{len(env.audits) - audits}",
                got == "argilla_binding_changed"
                and len(p2.writes(env.server)) == before
                and env.sql("SELECT count(*) FROM review_responses")[0][0] == rows
                and len(env.audits) == audits,
            )
        finally:
            store.execute_tenant_scoped = real_execute


def part_f4() -> None:
    """The later slices' task proofs run in this same CI step (one step for the slices keeps
    ci.yml under GitHub's workflow size limit): tests/tasks/test_ftf_loop2n1_f4.py and
    tests/tasks/test_ftf_loop2n1_f5.py. Their inputs, so the step is selected when they change:
    packages/integrations/argilla/client.py, packages/security/url_policy.py,
    apps/api/app/reviews/argilla_identity_store.py, apps/api/app/reviews/argilla_threads.py,
    tests/integration/test_ftf_loop2n1_f4_off_loop.py,
    tests/integration/test_ftf_loop2n1_f5_off_loop.py."""
    import subprocess

    for slice_id in ("f4", "f5"):
        done = subprocess.run(
            [sys.executable, str(ROOT / f"tests/tasks/test_ftf_loop2n1_{slice_id}.py")],
            capture_output=True,
            text=True,
        )
        print(done.stdout, end="", flush=True)
        check(
            slice_id.upper(),
            f"FTF-LOOP2N-1-{slice_id.upper()}'s task proof passes (rc {done.returncode})",
            done.returncode == 0,
        )


def main() -> int:
    part_s()
    part_b()
    part_r()
    part_w()
    part_f4()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
