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


def part_e() -> None:
    """FTF-LOOP1A-F1: the catalog registry's eviction."""
    import contextlib
    import threading
    import uuid

    from fastapi.testclient import TestClient

    import app.litellm.model_catalog_routes as _mcr
    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    mcr: Any = _mcr
    ids = [uuid.UUID(int=n) for n in range(1, 40)]

    # (a) Distinct connections, each used and released: the registry stays at its cap, keeping the
    # most recently used; a kept connection's record is the same object (its state survives).
    reg = mcr._CatalogRegistry(cap=3)
    with reg.pinned(ids[0]) as first:
        pass
    with reg.pinned(ids[0]) as again:
        same = again is first
    for cid in ids[1:10]:
        with reg.pinned(cid):
            pass
    kept = list(reg._records)
    check(
        "E",
        f"10 distinct connections used and released leave {len(reg)} records, the 3 most recent "
        f"({[k.int for k in kept]}); a reused record is the same object ({same})",
        len(reg) == 3 and kept == ids[7:10] and same,
    )
    with reg.pinned(ids[9]) as kept_rec:
        pass
    with reg.pinned(ids[9]) as kept_again:
        check("E", "a kept connection keeps its record", kept_again is kept_rec)

    # (a2) Recency, not insertion order: a reused old record outlives a newer idle one.
    reg = mcr._CatalogRegistry(cap=3)
    for cid in ids[:3]:
        with reg.pinned(cid):
            pass
    with reg.pinned(ids[0]):
        pass
    with reg.pinned(ids[3]):
        pass
    order = [k.int for k in reg._records]
    check(
        "E",
        f"connections 1,2,3 then 1 reused then 4: the least recently used (2) is evicted ({order})",
        order == [3, 1, 4],
    )

    # (b) A record a request still uses is never evicted, even as the least recently used.
    reg = mcr._CatalogRegistry(cap=3)
    with reg.pinned(ids[0]) as busy:
        for cid in ids[1:10]:
            with reg.pinned(cid):
                pass
        present = reg._records.get(ids[0]) is busy
        size_busy = len(reg)
    check(
        "E",
        f"the pinned least-recently-used record survives 9 newer connections ({present}); "
        f"size {size_busy}",
        present and size_busy == 3,
    )

    # (c) Every record pinned: the registry admits over the cap (never blocks or fails), and
    # shrinks back to the cap once they are released.
    reg = mcr._CatalogRegistry(cap=3)
    with contextlib.ExitStack() as stack:
        for cid in ids[:5]:
            stack.enter_context(reg.pinned(cid))
        over = len(reg)
    check(
        "E",
        f"5 pinned records with a cap of 3: {over} admitted; {len(reg)} once released",
        over == 5 and len(reg) == 3,
    )

    # (c2) An exception inside a pinned block still releases the pin, so the record stays evictable.
    reg = mcr._CatalogRegistry(cap=1)
    try:
        with reg.pinned(ids[0]):
            raise RuntimeError("request failed")
    except RuntimeError:
        pass
    leaked = reg._records[ids[0]].pins
    with reg.pinned(ids[1]):
        pass
    check(
        "E",
        f"a request that raises releases its pin ({leaked}) and its record is then evictable "
        f"({[k.int for k in reg._records]})",
        leaked == 0 and list(reg._records) == [ids[1]],
    )

    # (d) A second request for a connection, while its first request holds the record's lock and
    # evictions churn the registry, gets the SAME record and so serialises on the same lock.
    reg = mcr._CatalogRegistry(cap=2)
    target = ids[0]
    holding = threading.Event()
    done = threading.Event()
    seen: dict[str, Any] = {}

    def first_request() -> None:
        with reg.pinned(target) as rec:
            seen["first"] = rec
            with rec.lock:
                holding.set()
                done.wait(5)

    worker = threading.Thread(target=first_request)
    worker.start()
    holding.wait(5)
    for cid in ids[1:20]:
        with reg.pinned(cid):
            pass
    with reg.pinned(target) as rec:
        seen["second"] = rec
        blocked = not rec.lock.acquire(timeout=0.2)
        if not blocked:
            rec.lock.release()
    done.set()
    worker.join(5)
    check(
        "E",
        f"a concurrent request during eviction gets the same record "
        f"({seen['second'] is seen['first']}) and waits on its lock ({blocked})",
        seen["second"] is seen["first"] and blocked,
    )

    # (e) The real router: one registry per router at the module cap. Only a connection the
    # caller's tenant resolves gets a record: a probe that 404s creates and evicts nothing, so one
    # tenant's probes of unknown ids cannot push another tenant's idle record out of the registry.
    import datetime as _dt
    import types

    from packages.litellm_client.access_guard import (
        ModelAccessDenialReason,
        ModelAccessDeniedError,
    )

    from app.litellm.connection_crud import ConnectionNotFoundError

    names = (
        "tenant_scoped_session_for",
        "get_project",
        "get_connection",
        "_revoked_snapshot",
        "require_model_access",
        "probe_chat",
    )
    saved = {name: getattr(mcr, name) for name in names}
    pins_seen: dict[str, list[int]] = {"probe": [], "catalog": []}
    registry: Any = None
    # Connections that exist in the calling tenant; every other id is "not yours" -> 404.
    resolvable: set[uuid.UUID] = set()

    def pins_now() -> int:
        return sum(rec.pins for rec in registry._records.values())

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def project_found(*_a: Any, **_k: Any) -> Any:
        return object()

    def tenant_connection(_session: Any, _ctx: Any, connection_id: uuid.UUID) -> Any:
        if connection_id not in resolvable:
            raise ConnectionNotFoundError("not in this organization")
        return types.SimpleNamespace(base_url="http://gw", secret_ref="ref", status="revoked")

    real_revoked_snapshot = saved["_revoked_snapshot"]

    def revoked_snapshot(held: Any) -> Any:
        # Called inside the catalog route's pinned block, after it read the record.
        pins_seen["catalog"].append(pins_now())
        return real_revoked_snapshot(held)

    def access_allowed(*_a: Any, **_k: Any) -> None:
        # Called inside the probe's pinned block, with the record's guarded catalog.
        pins_seen["probe"].append(pins_now())
        if _a[-1] == "denied":
            raise ModelAccessDeniedError(ModelAccessDenialReason.CONNECTION_NOT_OWNED)

    def chat_probe(**_k: Any) -> Any:
        pins_seen["probe"].append(pins_now())
        if _k["model_id"] == "crashes":
            raise RuntimeError("gateway client bug")
        return types.SimpleNamespace(
            state=types.SimpleNamespace(value="succeeded"),
            route_identity_state=types.SimpleNamespace(value="matched"),
            resolved_model="m",
            usage=None,
            latency_ms=1,
            detail=None,
            probed_at=_dt.datetime.now(_dt.UTC),
        )

    mcr.tenant_scoped_session_for, mcr.get_project = session_for, project_found
    mcr.get_connection, mcr._revoked_snapshot = tenant_connection, revoked_snapshot
    mcr.require_model_access, mcr.probe_chat = access_allowed, chat_probe
    try:
        router = mcr.build_model_catalog_router(
            lambda: None,
            principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
            role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
            secret_manager_config_factory=lambda: None,
        )
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app, raise_server_exceptions=False)
        registry = router.catalog_registry
        base = f"/api/v1/organizations/{uuid.UUID(int=0xA)}/connections/litellm"
        project = uuid.UUID(int=1)

        def probe(connection_id: uuid.UUID, model: str = "m") -> int:
            return client.post(
                f"{base}/{connection_id}/models/{model}/probe?project_id={project}",
                json={"probe_type": "chat"},
            ).status_code

        first = uuid.UUID(int=9_999)
        resolvable.add(first)
        catalog = client.get(f"{base}/{first}/catalog")
        check(
            "E",
            f"the catalog route holds its record pinned while it uses it "
            f"(pins {pins_seen['catalog']}"
            f", status {catalog.status_code}) and releases it after ({pins_now()})",
            catalog.status_code == 200 and pins_seen["catalog"] == [1] and pins_now() == 0,
        )

        extra = 20
        fill = [uuid.UUID(int=10_000 + n) for n in range(mcr.CATALOG_REGISTRY_CAP + extra)]
        resolvable.update(fill)
        for connection_id in fill:
            client.get(f"{base}/{connection_id}/catalog")
        check(
            "E",
            f"the router's registry is capped at {mcr.CATALOG_REGISTRY_CAP}: "
            f"{len(fill)} distinct connections leave {len(registry)}",
            mcr.CATALOG_REGISTRY_CAP == 1024 and len(registry) == 1024,
        )

        # Another tenant's connection, idle and the least recently used record in the registry.
        other_tenant = fill[extra]
        resolvable.discard(other_tenant)
        before = len(registry)
        kept = registry._records.get(other_tenant)
        unknown = [uuid.UUID(int=1_000_000 + n) for n in range(2_000)]
        statuses = {probe(connection_id) for connection_id in unknown}
        check(
            "E",
            f"2000 probes of ids the caller's tenant does not own ({statuses}) leave the registry "
            f"at {len(registry)} (was {before}) and the other tenant's idle record in place "
            f"({kept is not None and registry._records.get(other_tenant) is kept})",
            statuses == {404}
            and len(registry) == before
            and kept is not None
            and registry._records.get(other_tenant) is kept
            and not any(cid in registry._records for cid in unknown),
        )

        own = fill[-1]
        own_record = registry._records.get(own)
        status = probe(own)
        check(
            "E",
            f"a probe of the caller's own connection works ({status}), holds its record pinned "
            f"while it uses it (pins {pins_seen['probe']}) and releases it after ({pins_now()})",
            status == 200
            and pins_seen["probe"] == [1, 1]
            and pins_now() == 0
            and own_record is not None
            and registry._records.get(own) is own_record,
        )

        # A denied (403) or failing (500) probe of the caller's own connection still releases its
        # pin, so the routine 403 path can never leave records pinned past the cap.
        pins_seen["probe"].clear()
        denied, crashed = probe(own, "denied"), probe(own, "crashes")
        check(
            "E",
            f"a denied probe ({denied}) and a failing probe ({crashed}) each held the pin while "
            f"working (pins {pins_seen['probe']}) and released it after ({pins_now()})",
            denied == 403
            and crashed == 500
            and pins_seen["probe"] == [1, 1, 1]
            and pins_now() == 0,
        )
    finally:
        for name, value in saved.items():
            setattr(mcr, name, value)
    # (f) The pin count is only ever changed under the registry lock (read from the source).
    tree = ast.parse(inspect.getsource(mcr._CatalogRegistry))
    outside: list[int] = []
    changes = 0

    def walk(node: ast.AST, locked: bool) -> None:
        nonlocal changes
        if isinstance(node, ast.With):
            locked = locked or any(
                isinstance(item.context_expr, ast.Attribute)
                and item.context_expr.attr == "_registry_lock"
                for item in node.items
            )
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Attribute)
            and node.target.attr == "pins"
        ):
            changes += 1
            if not locked:
                outside.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, locked)

    walk(tree, False)
    check(
        "E",
        f"the pin count changes {changes} times, all under the registry lock (outside: {outside})",
        changes == 2 and outside == [],
    )


def main() -> int:
    part_s()
    part_r()
    part_w()
    part_e()
    part_l()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
