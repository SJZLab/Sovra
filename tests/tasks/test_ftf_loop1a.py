"""FTF-LOOP1A task proof (no database): ten network-reaching route handlers off the event loop.

The API serves every request from one uvicorn process with one event loop. Ten route handlers
were `async def` and awaited nothing, yet called the network synchronously -- the secret manager,
the LiteLLM gateway, the object store, a component's health endpoint, Argilla -- ON the loop, so
one slow or silent peer stalled every request in the process (docs/implementation/
async-handler-inventory.md, class `no_await_net`). They were made plain `def`: FastAPI runs them in
its threadpool, bodies unchanged. Three of them (the review `list_items`, `reconcile` and
`sync_reviewers`) later moved onto the Argilla handlers' own bounded threads (FTF-LOOP2N-1-F1).

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers, none
   `no_await_net`; seven of the ten are pinned in `DEF_HANDLERS` (served, plain `def`); the three
   review handlers (`list_items`, `reconcile`, `sync_reviewers`) moved onto the Argilla
   handlers' own bounded threads in FTF-LOOP2N-1-F1 and are listed `truly_async`. On demo apps a
   pinned handler made `async def` again, or no longer served, is refused; the handler list
   holds no `no_await_net` entry.

R  the three LiteLLM connection handlers made `def` (`validate`, `models`,
   `registration_capability`) keep their contract, through FastAPI's TestClient with the
   connection read and the network call replaced: an unknown connection is 404, a revoked one
   409 (only the exact status `revoked`), an active one 200 with the network result serialized;
   the network call never runs for a refused connection.
W  `probe`'s locked view of a catalog (`_LockedCatalog`) answers exactly what the catalog
   answers, passing the arguments through, and holds the connection's lock during that read.
L  the model catalog's locks (the one shared mutable state a converted handler reaches): no
   lock in apps/api/app/litellm/model_catalog_routes.py is held across a database or network
   call -- every `with <lock>:` body is read, and a call there to a database, secret-manager,
   gateway or access-guard function is refused; on a demo source such a call is found.

The behaviour on a real server and PostgreSQL, one handler per peer kind with the peer held at
the transport boundary, and the catalog under concurrent requests, is
tests/integration/test_ftf_loop1a_off_loop.py.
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
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402
from fastapi import FastAPI  # noqa: E402

CID = "FTF-LOOP1A"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    pinned = ahc.def_handler_violations(real)
    counts = {c: sum(v == c for v in ahc.ASYNC_HANDLERS.values()) for c in sorted(ahc.CLASSES)}
    check(
        "S",
        f"the real app: {walked} routes, {len(ahc.ASYNC_HANDLERS)} async handlers {counts}, every "
        f"one listed with its class {problems[:3]}",
        walked == 151 and problems == [] and len(ahc.ASYNC_HANDLERS) == 134,
    )
    check(
        "S",
        "no handler is listed as reaching the network on the loop (no_await_net)",
        counts["no_await_net"] == 0,
    )
    check(
        "S",
        f"the seven still pinned are served and plain def {pinned}",
        len(ahc.DEF_HANDLERS) == 7 and pinned == [],
    )
    served = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    kinds = {
        key: inspect.iscoroutinefunction(served[key]) for key in ahc.DEF_HANDLERS if key in served
    }
    check(
        "S",
        f"each of the seven runs in the threadpool ({sum(not v for v in kinds.values())} of 7 def)",
        len(kinds) == 7 and not any(kinds.values()),
    )
    check(
        "S",
        "none of the seven is in the async list",
        not (set(ahc.ASYNC_HANDLERS) & ahc.DEF_HANDLERS),
    )

    demo = FastAPI()

    @demo.get("/again")
    async def again() -> dict[str, Any]:
        return {}

    @demo.get("/fine")
    def fine() -> dict[str, Any]:
        return {}

    here = ahc._module_of(again)
    pin = frozenset({(here, "again"), (here, "fine"), (here, "gone")})
    found = ahc.def_handler_violations(demo, pin)
    check(
        "S",
        f"a pinned handler async again, or no longer served, is refused ({found})",
        found
        == [
            f"{here}: `again` is `async def` again -- it reaches the network; keep `def`",
            f"{here}: `gone` is pinned as a plain def but is not served",
        ],
    )


# Calls that reach the database or the network from the catalog route (besides the check's own
# DB_CALLS and NET_CALLS): none may run while a lock is held.
BLOCKING_UNDER_LOCK = (
    ahc.DB_CALLS
    | ahc.NET_CALLS
    | {
        "discover_models",
        "enrich_visible_models",
        "enrich_visible_model_groups",
        "get_connection",
        "get_project",
        "require_model_access",
        "secret_manager_config_factory",
        "validation_policy_factory",
    }
)


def calls_under_locks(source: str) -> list[tuple[str, str]]:
    """(lock, call) for every call made inside a `with <something named *lock*>:` body."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.With):
            continue
        locks = [ast.unparse(i.context_expr) for i in node.items]
        if not any("lock" in name.lower() for name in locks):
            continue
        for stmt in node.body:
            for inner in ast.walk(stmt):
                if isinstance(inner, ast.Call):
                    found.append((locks[0], ast.unparse(inner.func)))
    return found


def part_l() -> None:
    path = ROOT / "apps/api/app/litellm/model_catalog_routes.py"
    found = calls_under_locks(path.read_text(encoding="utf-8"))
    blocking = [(lock, call) for lock, call in found if call.split(".")[-1] in BLOCKING_UNDER_LOCK]
    locks = sorted({lock for lock, _ in found})
    check(
        "L",
        f"the catalog's locks ({locks}) guard only in-memory work: {len(found)} calls under them, "
        f"none to the database or the network {blocking}",
        len(locks) >= 3 and found and blocking == [],
    )
    demo = (
        "def f():\n"
        "    with pair_lock:\n"
        "        result = discover_models(base_url=b)\n"
        "        snapshot = detector.record(catalog, result)\n"
        "    with _registry_lock:\n"
        "        with tenant_scoped_session_for(factory, ctx) as s:\n"
        "            pass\n"
    )
    demo_found = [c for _, c in calls_under_locks(demo) if c.split(".")[-1] in BLOCKING_UNDER_LOCK]
    check(
        "L",
        f"a network or database call inside a lock is found ({demo_found})",
        demo_found == ["discover_models", "tenant_scoped_session_for"],
    )


def part_r() -> None:
    import contextlib
    import uuid

    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.litellm import connection_routes as cr
    from app.litellm.connection_crud import ConnectionNotFoundError

    org = uuid.UUID("aaaaaaaa-0000-0000-0000-00000000000a")
    rows = {
        uuid.UUID(int=1): ("active", "https://gw.example", "openbao://secret/a/k"),
        uuid.UUID(int=2): ("revoked", "https://gw.example", "openbao://secret/a/k"),
        uuid.UUID(int=3): ("REVOKED", "https://gw.example", "openbao://secret/a/k"),
    }
    dialed: list[str] = []

    class Row:
        def __init__(self, status: str, base_url: str, secret_ref: str) -> None:
            self.status, self.base_url, self.secret_ref = status, base_url, secret_ref

    def get_connection(_session: Any, _ctx: Any, connection_id: uuid.UUID) -> Row:
        if connection_id not in rows:
            raise ConnectionNotFoundError("no such connection")
        return Row(*rows[connection_id])

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def dial(name: str) -> Any:
        def call(**kwargs: Any) -> str:
            dialed.append(f"{name}:{kwargs['base_url']}")
            return name

        return call

    replaced = {
        "get_connection": get_connection,
        "tenant_scoped_session_for": session_for,
        "validate_connection": dial("validate"),
        "discover_models": dial("models"),
        "detect_registration_capability": dial("registration"),
        "_serialize_validation": lambda r: {"result": r},
        "_serialize_discovery": lambda r: {"result": r},
        "_serialize_capability": lambda r: {"result": r},
    }
    saved = {name: getattr(cr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(cr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            cr.build_litellm_connection_router(
                lambda: None,  # type: ignore[arg-type,return-value]
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                secret_manager_config_factory=lambda: None,
            )
        )
        client = TestClient(app)
        base = f"/api/v1/organizations/{org}/connections/litellm"
        for method, suffix, name in (
            ("POST", "validate", "validate"),
            ("GET", "models", "models"),
            ("GET", "registration-capability", "registration"),
        ):
            answers = {}
            for key, connection in (
                ("missing", uuid.UUID(int=9)),
                ("revoked", uuid.UUID(int=2)),
                ("REVOKED", uuid.UUID(int=3)),
                ("active", uuid.UUID(int=1)),
            ):
                dialed.clear()
                r = client.request(method, f"{base}/{connection}/{suffix}")
                answers[key] = (r.status_code, r.json(), list(dialed))
            check(
                "R",
                f"{name}: unknown 404, revoked 409 without dialing, an unknown status dialed "
                f"(only `revoked` is refused), active 200 with the result ({answers})",
                answers["missing"][0] == 404
                and answers["missing"][1] == {"detail": "not_found"}
                and answers["missing"][2] == []
                and answers["revoked"][0] == 409
                and "revoked" in str(answers["revoked"][1]["detail"])
                and answers["revoked"][2] == []
                and answers["REVOKED"][0] == 200
                and answers["active"] == (200, {"result": name}, [f"{name}:https://gw.example"]),
            )
    finally:
        for name, value in saved.items():
            setattr(cr, name, value)


def part_w() -> None:
    import threading

    from app.litellm.model_catalog_routes import _LockedCatalog

    lock = threading.Lock()
    seen: list[tuple[Any, Any, bool]] = []

    class Catalog:
        def is_call_authorized(self, model_id: Any, **kwargs: Any) -> str:
            seen.append((model_id, kwargs, lock.locked()))
            return f"decision for {model_id}"

    view = _LockedCatalog(Catalog(), lock)  # type: ignore[arg-type]
    answer = view.is_call_authorized("model-a", now="t", freshness_ttl="ttl")
    check(
        "W",
        f"the locked view answers the catalog's decision, with the lock held during the read "
        f"and released after ({answer!r}, {seen}, released {not lock.locked()})",
        answer == "decision for model-a"
        and seen == [("model-a", {"now": "t", "freshness_ttl": "ttl"}, True)]
        and not lock.locked(),
    )


def main() -> int:
    part_s()
    part_r()
    part_w()
    part_l()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
