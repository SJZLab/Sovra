#!/usr/bin/env python3
"""FTF-H012-P4-F1 -- every `async def` route handler is listed, with a class its body matches.

The API runs one uvicorn process with one event loop (infra/internal/factory/api.sh). An
`async def` handler runs ON that loop: any synchronous database query, network read or secret
fetch inside it -- before or after an `await` -- stalls every other request in the process
until it returns. FastAPI runs a plain `def` handler in its threadpool instead.

The check walks every route the REAL `app.main.create_app()` registers (descending through
FastAPI's lazily-included routers; the number of routes walked is pinned, so a walk that loses
routes fails) and fails on:

* an `async def` handler that is not in `ASYNC_HANDLERS` (a new one is RED at once);
* a listed handler that is gone or no longer `async def` (the list only shrinks);
* a listed handler whose class does not match what `classify` reads from its body;
* a handler in `NO_BLOCKING_MODULES` listed as anything but `truly_async`.

Classes (`classify`, from the handler's own body; a nested function's body is not its own):

* `no_await_db` -- awaits nothing; synchronous database work on the loop.
* `no_await_net` -- awaits nothing; also a synchronous network, secret-manager or object-store
  call (a call named in `NET_CALLS`) on the loop.
* `awaits_then_net` -- awaits (typically the request body), and also makes a `NET_CALLS` call
  (network, secret manager, object store, Argilla, DNS) that is not awaited (FTF-LOOP2N-1: a
  network peer on the loop is never filed with the database-only rows).
* `awaits_then_blocks` -- awaits, and also makes a blocking database call that is not awaited,
  and no `NET_CALLS` call. (For a DEPENDENCY, `classify_dependency` still files any awaited
  blocking call here: a dependency may only be `truly_async` or `inert`, so its label never
  decides anything.)
* `truly_async` -- awaits, and every blocking step it makes is awaited (e.g. handed to
  `run_in_threadpool`).

A body that matches none of these (it awaits nothing and makes no recognised blocking call)
classifies as `unknown`, which no entry may carry: the rule is extended, never bypassed.

LOOP-0 extends the walk from handlers to DEPENDENCIES: every dependency reachable from a route
(`route.dependant`, recursively) runs on the loop too when it is `async def`. Each async
dependency must be listed in `ASYNC_DEPENDENCIES` with the class its body has, and a dependency
may only be `truly_async` (it awaits its blocking work) or `inert` (it awaits nothing and calls
nothing but `INERT_CALLS`): a dependency runs before every handler it guards, so none may block.
The number of distinct dependencies walked is pinned (`EXPECTED_DEPENDENCIES`). The role lookup
(`role_lookup`, a database query) is a `DB_CALLS` entry.
docs/implementation/async-handler-inventory.md lists each entry with what it blocks on and
the worst case. The control plane slices the fixes; a fixed handler leaves this list.

Run directly: python3 tests/security/async_handler_check.py
"""

from __future__ import annotations

import ast
import functools
import inspect
import sys
import textwrap
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"

# Routes create_app() registers. A change is a reviewed edit here, never a silent loss.
EXPECTED_ROUTES = 151

CLASSES = frozenset(
    {"no_await_db", "no_await_net", "awaits_then_net", "awaits_then_blocks", "truly_async"}
)

# Synchronous calls that open a database session: the app's session entry points, and the
# upload routes' `load` closure (which opens one).
DB_CALLS = frozenset(
    {
        "tenant_scoped_session_for",
        "execute_tenant_scoped",
        "create_upload_session",
        "load",
        # LOOP-0: the RBAC role lookup (app.auth.membership_store.lookup_org_role) is a query.
        "role_lookup",
        "lookup_org_role",
    }
)
# Calls that reach the network, a secret manager or the object store (each traced in
# docs/implementation/async-handler-inventory.md).
NET_CALLS = frozenset(
    {
        "validate_connection",
        "discover_models",
        "secret_manager_config_factory",
        "build_access_snapshot",
        "discovery_function",
        "probe_lookup",
        "probe_functions[probe_type]",
        "_storage",
        "review_probe",
        "verify_and_complete",
        "validate_component_binding",
        "capture_and_create_github_source_snapshot",
        "storage_factory",
        "scope_endpoint",
        "reconcile_review_queue",
        "_converge_reviewer",
        "_owner_client",
        "run_ingestion_step",
        "start_ingestion",
        # FTF-LOOP2N-1: helpers that reach a peer behind their own name (review respond's DNS,
        # OpenBao and Argilla calls; the outbound guard's resolver).
        "submit_review_response",
        "resolve_scope_endpoint",
        "resolve_org_endpoint",
        # FTF-LOOP2N-1-F2: the binding resolved after the session closes.
        "endpoint_of",
        "owner_api_of",
        "resolve_binding",
        "resolve_for_write",
        "ensure_reviewer_identity",
        "resolve_secret_ref",
        "store_secret_ref",
        "resolve_and_validate",
        "getaddrinfo",
        "socket.getaddrinfo",
    }
)

# Modules whose handlers may only be `truly_async` (fixed in FTF-H012-P4-F1).
NO_BLOCKING_MODULES = frozenset({"app/datasets/dataset_source_ingestion_routes.py"})

_DB, _NET, _AWB, _OK = "no_await_db", "no_await_net", "awaits_then_blocks", "truly_async"
_AWN = "awaits_then_net"

# Every async handler on main when this check landed (707b6f471) except the four ingestion
# handlers FTF-H012-P4-F1 made `def`. (module, handler) -> class.
ASYNC_HANDLERS: dict[tuple[str, str], str] = {
    (module, handler): cls
    for module, entries in {
        "app/artifacts/artifact_routes.py": {
            "accept": _DB, "archive": _DB, "create": _AWB, "get_one": _DB, "list_all": _DB,
            "ready": _DB, "revoke": _DB, "update": _AWB,
        },
        "app/auth/my_role_routes.py": {"my_role": _DB},
        "app/budget/budget_policy_routes.py": {
            "create": _OK, "get_one": _DB, "history": _DB, "release": _OK, "reserve": _OK,
            "revise": _OK,
        },
        "app/component_bindings/component_binding_routes.py": {
            "component_status": _DB, "create": _AWB, "get_one": _DB, "list_all": _DB,
            "update": _AWB,
        },
        "app/costs/cost_profile_routes.py": {
            "create": _OK, "get_one": _DB, "list_one": _DB, "search": _DB, "verify": _DB,
        },
        "app/datasets/dataset_mapping_routes.py": {
            "approve": _OK, "list_mappings": _DB, "preview": _OK, "probe": _OK,
            "propose": _OK, "read_mapping": _DB, "reject": _AWB, "worksheets": _OK,
        },
        "app/datasets/dataset_quality_routes.py": {
            "read_issue": _DB, "read_issues": _DB, "read_report": _DB, "read_resolutions": _DB,
            "resolve": _AWB,
        },
        "app/datasets/dataset_routes.py": {"get_one": _DB, "list_all": _DB},
        "app/datasets/dataset_source_connection_routes.py": {
            "authorize": _AWB, "create": _OK, "get_one": _DB, "list_all": _DB, "revoke": _DB,
            "update": _AWB,
        },
        "app/datasets/dataset_source_ingestion_routes.py": {"create": _OK},
        "app/datasets/dataset_split_manifest_routes.py": {
            "approve": _AWB, "list_manifests": _DB, "read_manifest": _DB, "reject": _AWB,
        },
        "app/datasets/direct_object_storage_upload_routes.py": {
            "create": _OK, "finalize": _OK, "part_urls": _OK, "read_one": _DB,
        },
        "app/evaluation/evaluation_case_routes.py": {
            "get_one": _DB, "import_batch": _AWB, "list_page": _DB, "patch_one": _AWB,
        },
        "app/evaluation/evaluation_run_routes.py": {"get_engine_evidence": _DB},
        "app/evaluation/evaluation_suite_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB, "lock_endpoint": _AWB,
            "update": _AWB,
        },
        "app/litellm/connection_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB, "revoke": _DB, "update": _AWB,
        },
        "app/litellm/model_catalog_mapping_routes.py": {
            "read_changes": _DB, "read_mapping": _DB, "write_mapping": _OK,
        },
        "app/litellm/model_catalog_routes.py": {"probe": _OK},
        "app/model_versions/model_import_routes.py": {
            "enqueue": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/model_versions/model_role_routes.py": {
            "actions": _DB, "assign": _AWB, "list_assignments": _DB, "revoke": _AWB,
        },
        "app/model_versions/model_version_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/projects/project_routes.py": {
            "archive": _DB, "create": _OK, "get_one": _DB, "list_all": _DB, "ui_state": _OK,
            "update": _OK,
        },
        "app/reviews/review_export_routes.py": {
            "create_export": _OK, "get_export": _DB, "list_exports": _DB,
        },
        "app/reviews/review_queue_routes.py": {
            "create_queue": _OK, "get_queue": _DB, "list_items": _OK, "list_queues": _DB,
            "reconcile": _OK, "respond": _OK, "sync_reviewers": _OK,
        },
        "app/target_connectors/agent_manifest_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB, "lock_endpoint": _AWB,
            "submit_for_review_endpoint": _AWB, "update_content": _AWB,
        },
        "app/target_connectors/discovered_agent_candidate_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/target_connectors/discovered_agent_candidate_selection_routes.py": {"select": _DB},
        "app/target_connectors/github_branch_ref_routes.py": {
            "list_branches_endpoint": _OK, "resolve_ref_endpoint": _OK,
        },
        "app/target_connectors/github_repository_listing_routes.py": {"list_repositories": _OK},
        "app/target_connectors/github_source_snapshot_routes.py": {"capture": _OK},
        "app/target_connectors/manifest_evidence_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/target_connectors/target_application_connection_routes.py": {
            "create": _OK, "get_one": _DB, "list_all": _DB, "revoke": _DB, "update": _AWB,
        },
        "app/target_connectors/target_source_snapshot_routes.py": {
            "create": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/tools/critical_behavior_requirement_routes.py": {"list_requirements": _DB},
        "app/tools/tool_definition_routes.py": {
            "create": _AWB, "edit": _AWB, "get_one": _DB, "list_all": _DB,
        },
        "app/training/training_estimate_routes.py": {"estimate": _AWB},
        "app/training/training_experiment_routes.py": {
            "create_experiment": _AWB, "get_experiment": _DB, "list_experiments": _DB,
        },
    }.items()
    for handler, cls in entries.items()
}  # fmt: skip


# FTF-LOOP1A: the handlers that reached the network on the loop, made plain `def` (ten; the three
# review handlers moved onto the Argilla gate as `async def` in FTF-LOOP2N-1-F1). Each must
# still be served, and stay a plain `def` (FastAPI's threadpool), never `async def` again.
DEF_HANDLERS: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/component_bindings/component_binding_routes.py", "validate"),
        ("app/datasets/direct_object_storage_upload_routes.py", "read_parts"),
        ("app/litellm/connection_routes.py", "models"),
        ("app/litellm/connection_routes.py", "registration_capability"),
        ("app/litellm/connection_routes.py", "validate"),
        ("app/litellm/model_capability_routes.py", "read_capabilities"),
        ("app/litellm/model_catalog_routes.py", "catalog"),
    }
)


def def_handler_violations(
    app: Any, pinned: frozenset[tuple[str, str]] = DEF_HANDLERS
) -> list[str]:
    """A pinned handler that is no longer served, or is `async def` again."""
    served: dict[tuple[str, str], list[Any]] = {}
    for route in routes_of(app):
        served.setdefault((_module_of(route.endpoint), route.endpoint.__name__), []).append(
            route.endpoint
        )
    problems = []
    for module, handler in sorted(pinned):
        endpoints = served.get((module, handler))
        if not endpoints:
            problems.append(f"{module}: `{handler}` is pinned as a plain def but is not served")
        elif any(inspect.iscoroutinefunction(e) for e in endpoints):
            problems.append(
                f"{module}: `{handler}` is `async def` again -- it reaches the network; keep `def`"
            )
    return problems


# LOOP-0: dependencies. The distinct dependency callables reachable from a route, pinned, and the
# async ones, each with its class. Only `truly_async` or `inert` may be listed.
EXPECTED_DEPENDENCIES = 3
_INERT = "inert"
DEPENDENCY_CLASSES = frozenset({_OK, _INERT})
# The calls an `inert` body may make: reading a header and refusing. Anything else is classified
# as usual (a new call is `unknown` until a rule names it).
INERT_CALLS = frozenset({"request.headers.get", "declared.isdigit", "int", "HTTPException"})
# The calls a dependency body may make without awaiting them, besides INERT_CALLS: the guards'
# CPU-only steps (the session principal resolver -- a signature check and an in-memory revocation
# set -- reading the organization from the path, the body-tenant comparison, building the result).
# Any OTHER unawaited call in an async dependency is `unknown` (an aliased lookup, a new helper):
# a dependency's body is held to an allowlist, never to a list of known blocking names.
DEPENDENCY_CALLS = INERT_CALLS | frozenset(
    {
        "principal_resolver",
        "resolve_organization_id",
        "str",
        "_extract_body_tenant_id",
        "AuthorizedContext",
    }
)
ASYNC_DEPENDENCIES: dict[tuple[str, str], str] = {
    # Awaits the request body, then the role lookup in the threadpool (LOOP-0).
    ("app/auth/rbac_middleware.py", "require_role.<locals>._dependency"): _OK,
    # Refuses a declared oversized body from the Content-Length header; awaits and blocks nothing.
    ("app/evaluation/evaluation_case_routes.py", "_reject_oversized_body"): _INERT,
}


def _module_of(fn: Callable[..., Any]) -> str:
    source = Path(inspect.getsourcefile(fn) or "").resolve()
    try:
        return source.relative_to(API_ROOT).as_posix()
    except ValueError:
        return source.as_posix()


def _own(node: ast.AST) -> Iterable[ast.AST]:
    """The nodes of a function's own body: a nested function never runs on its frame."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        yield child
        yield from _own(child)


def _unawaited_calls(fn: Callable[..., Any]) -> tuple[bool, set[str]]:
    """(awaits anything, the calls its own body makes without awaiting them)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    nodes = list(_own(tree))
    awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
    awaits = any(isinstance(n, ast.Await | ast.AsyncFor | ast.AsyncWith) for n in nodes)
    called = {
        ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call) and id(n) not in awaited
    }
    return awaits, called


def _blocking_calls(fn: Callable[..., Any], seen: frozenset[int] = frozenset()) -> set[str]:
    """The blocking calls (DB_CALLS, NET_CALLS) `fn` makes without awaiting them, also through
    the router-closure functions it calls directly (FTF-LOOP1B1: a handler that calls its
    `_x_off_loop` body itself, instead of awaiting `run_in_threadpool(_x_off_loop, ...)`, blocks
    exactly as if that body were inline)."""
    _awaits, called = _unawaited_calls(fn)
    found = called & (DB_CALLS | NET_CALLS)
    try:
        closure = inspect.getclosurevars(fn).nonlocals
    except (TypeError, ValueError):
        closure = {}
    for name in called:
        target = closure.get(name)
        if inspect.isfunction(target) and id(target) not in seen:
            found |= _blocking_calls(target, seen | {id(fn), id(target)})
    return found


def classify(fn: Callable[..., Any]) -> str | None:
    """The class of an `async def` handler's body (None for a plain `def`); `unknown` when it
    matches no class. A router-closure function the handler calls without awaiting counts as
    its own body (`_blocking_calls`)."""
    if not inspect.iscoroutinefunction(fn):
        return None
    awaits, _called = _unawaited_calls(fn)
    called = _blocking_calls(fn)
    net = bool(called & NET_CALLS)
    blocking = net or bool(called & DB_CALLS)
    if not awaits:
        return _NET if net else (_DB if blocking else "unknown")
    if net:
        return _AWN
    return _AWB if blocking else _OK


def awaits_nothing(fn: Callable[..., Any]) -> bool:
    return classify(fn) in (_DB, _NET, "unknown")


def routes_of(app: Any) -> list[Any]:
    """Every APIRoute the app serves, through `_IncludedRouter` wrappers and sub-routers."""
    from fastapi.routing import APIRoute

    found: list[Any] = []

    def walk(routes: Iterable[Any]) -> None:
        for route in routes:
            if isinstance(route, APIRoute):
                found.append(route)
            elif type(route).__name__ == "_IncludedRouter":
                walk(route.original_router.routes)
            elif getattr(route, "routes", None) is not None:
                walk(route.routes)

    walk(app.routes)
    return found


def async_handlers(app: Any) -> dict[tuple[str, str], str]:
    """(module, handler) -> class, for every `async def` endpoint the app registers."""
    found: dict[tuple[str, str], str] = {}
    for route in routes_of(app):
        cls = classify(route.endpoint)
        if cls is not None:
            found[(_module_of(route.endpoint), route.endpoint.__name__)] = cls
    return found


def violations(
    app: Any,
    listed: dict[tuple[str, str], str] = ASYNC_HANDLERS,
    expected_routes: int | None = EXPECTED_ROUTES,
) -> tuple[int, list[str]]:
    """(routes walked, problems)."""
    routes = len(routes_of(app))
    found = async_handlers(app)
    problems = []
    if expected_routes is not None and routes != expected_routes:
        problems.append(f"walked {routes} routes, expected {expected_routes}")
    for (module, handler), cls in sorted(found.items()):
        entry = listed.get((module, handler))
        if entry is None:
            problems.append(
                f"{module}: `async def {handler}` ({cls}) is not listed -- make it `def`, or move "
                "its blocking work to run_in_threadpool and list it truly_async"
            )
        elif entry not in CLASSES:
            problems.append(f"{module}: `{handler}` listed with an unknown class {entry!r}")
        elif entry != cls:
            problems.append(f"{module}: `{handler}` listed {entry}, its body is {cls}")
        if entry is not None and module in NO_BLOCKING_MODULES and entry != _OK:
            problems.append(f"{module}: `{handler}` may only be truly_async")
    problems += [
        f"{module}: `{handler}` is listed but is no longer an async handler -- delete its line"
        for module, handler in sorted(set(listed) - set(found))
    ]
    return routes, problems


def _dependency_target(call: Any) -> Any:
    """The function whose body runs for a dependency: a `functools.partial`'s function, a callable
    instance's class `__call__`, else the callable itself."""
    while isinstance(call, functools.partial):
        call = call.func
    if not (inspect.isfunction(call) or inspect.ismethod(call)) and callable(call):
        return type(call).__call__
    return call


def classify_dependency(call: Callable[..., Any]) -> str | None:
    """The class of an async dependency (an `async def`, an async generator, a callable instance
    with an async `__call__` or a partial of one); None when it is synchronous. Stricter than
    `classify`: an unawaited call outside DB_CALLS, NET_CALLS and DEPENDENCY_CALLS is `unknown`,
    and a body that awaits nothing and calls only INERT_CALLS is `inert`."""
    fn = _dependency_target(call)
    if not (inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn)):
        return None
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    assert isinstance(tree, ast.FunctionDef | ast.AsyncFunctionDef)
    # The statements only: argument defaults (`Depends(...)`) and decorators run at definition.
    nodes = [n for stmt in tree.body for n in (stmt, *_own(stmt))]
    awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
    awaits = any(isinstance(n, ast.Await | ast.AsyncFor | ast.AsyncWith) for n in nodes)
    called = {
        ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call) and id(n) not in awaited
    }
    net, db = bool(called & NET_CALLS), bool(called & DB_CALLS)
    if called - NET_CALLS - DB_CALLS - DEPENDENCY_CALLS:
        return "unknown"
    if not awaits:
        if net or db:
            return _NET if net else _DB
        return _INERT if called <= INERT_CALLS else "unknown"
    return _AWB if (net or db) else _OK


def dependencies_of(app: Any) -> dict[tuple[str, str], Callable[..., Any]]:
    """(module, qualname) -> callable, for every dependency reachable from a route."""
    found: dict[tuple[str, str], Callable[..., Any]] = {}

    def walk(dependant: Any) -> None:
        for sub in dependant.dependencies:
            call = sub.call
            if call is not None:
                target = _dependency_target(call)
                found[(_module_of(target), getattr(target, "__qualname__", repr(target)))] = call
            walk(sub)

    for route in routes_of(app):
        walk(route.dependant)
    return found


def dependency_violations(
    app: Any,
    listed: dict[tuple[str, str], str] = ASYNC_DEPENDENCIES,
    expected: int | None = EXPECTED_DEPENDENCIES,
) -> tuple[int, list[str]]:
    """(distinct dependencies walked, problems)."""
    deps = dependencies_of(app)
    problems = []
    if expected is not None and len(deps) != expected:
        problems.append(f"walked {len(deps)} distinct dependencies, expected {expected}")
    found = {key: classify_dependency(call) for key, call in deps.items()}
    found_async = {key: cls for key, cls in found.items() if cls is not None}
    for (module, name), cls in sorted(found_async.items()):
        entry = listed.get((module, name))
        if entry is None:
            problems.append(
                f"{module}: async dependency `{name}` ({cls}) is not listed -- make it `def`, or "
                "await its blocking work (run_in_threadpool) and list it truly_async"
            )
        elif entry not in DEPENDENCY_CLASSES:
            problems.append(
                f"{module}: dependency `{name}` listed {entry!r}; only truly_async or inert"
            )
        elif entry != cls:
            problems.append(f"{module}: dependency `{name}` listed {entry}, its body is {cls}")
    problems += [
        f"{module}: dependency `{name}` is listed but is no longer an async dependency -- delete it"
        for module, name in sorted(set(listed) - set(found_async))
    ]
    return len(deps), problems


def _real_app() -> Any:
    for path in (ROOT, API_ROOT, ROOT / "tests" / "tasks"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import test_ftf_0103a as t0103a

    return t0103a._build_real_app()


def main() -> int:
    app = _real_app()
    routes, problems = violations(app)
    problems += def_handler_violations(app)
    deps, dep_problems = dependency_violations(app)
    problems += dep_problems
    if problems:
        print(f"async handler check: {len(problems)} problem(s) over {routes} routes")
        for problem in problems:
            print("  FAIL " + problem)
        return 1
    counts = {c: sum(v == c for v in ASYNC_HANDLERS.values()) for c in sorted(CLASSES)}
    print(f"async handler check: {routes} routes, {len(ASYNC_HANDLERS)} async handlers {counts}")
    print(f"plain-def pin: {len(DEF_HANDLERS)} network-reaching handlers are plain def")
    print(
        f"async dependency check: {deps} dependencies, {len(ASYNC_DEPENDENCIES)} async "
        f"({sorted(set(ASYNC_DEPENDENCIES.values()))}), none blocking"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
