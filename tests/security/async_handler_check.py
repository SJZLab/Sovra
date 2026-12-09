#!/usr/bin/env python3
"""FTF-H012-P4-F1 -- no `async def` route handler without an `await`.

The API runs one uvicorn process with one event loop (infra/internal/factory/api.sh). An
`async def` handler runs ON that loop, so if it awaits nothing it does all of its work there:
every synchronous database query, network read or secret fetch inside it stalls every other
request in the process until it returns. FastAPI runs a plain `def` handler in its threadpool
instead. A handler that only does blocking work must therefore be `def` (or hand its blocking
work to `run_in_threadpool`).

The check walks every route that the REAL `app.main.create_app()` registers (descending
through FastAPI's lazily-included routers) and fails on an `async def` endpoint whose own body
contains no `await`, `async for` or `async with`. Only `EXCEPTIONS` may hold one: each entry
names its module and handler and gives its reason. An entry that no longer matches a
handler fails too, so the list only ever shrinks.

Run directly: python3 tests/security/async_handler_check.py
"""

from __future__ import annotations

import ast
import inspect
import sys
import textwrap
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"

# Await-less `async def` handlers that already existed on main when this check landed
# (707b6f471). Each is the control plane's to slice. Fixing one means deleting its line here
# (a stale line fails the check). The ingestion module is never on this list.
_SLICED = (
    "synchronous database or provider work on the event loop; existed before this check, "
    "sliced by the control plane (FTF-H012-P4-F1 report)"
)
EXCEPTIONS: dict[tuple[str, str], str] = {
    (module, handler): _SLICED
    for module, handlers in {
        "app/artifacts/artifact_routes.py": (
            "accept", "archive", "get_one", "list_all", "ready", "revoke",
        ),
        "app/auth/my_role_routes.py": ("my_role",),
        "app/budget/budget_policy_routes.py": ("get_one", "history"),
        "app/component_bindings/component_binding_routes.py": (
            "component_status", "get_one", "list_all", "validate",
        ),
        "app/costs/cost_profile_routes.py": ("get_one", "list_one", "search", "verify"),
        "app/datasets/dataset_mapping_routes.py": ("list_mappings", "read_mapping"),
        "app/datasets/dataset_quality_routes.py": (
            "read_issue", "read_issues", "read_report", "read_resolutions",
        ),
        "app/datasets/dataset_routes.py": ("get_one", "list_all"),
        "app/datasets/dataset_source_connection_routes.py": ("get_one", "list_all", "revoke"),
        "app/datasets/dataset_split_manifest_routes.py": ("list_manifests", "read_manifest"),
        "app/datasets/direct_object_storage_upload_routes.py": ("read_one", "read_parts"),
        "app/evaluation/evaluation_case_routes.py": ("get_one", "list_page"),
        "app/evaluation/evaluation_run_routes.py": ("get_engine_evidence",),
        "app/evaluation/evaluation_suite_routes.py": ("get_one", "list_all"),
        "app/litellm/connection_routes.py": (
            "get_one", "list_all", "models", "registration_capability", "revoke", "validate",
        ),
        "app/litellm/model_capability_routes.py": ("read_capabilities",),
        "app/litellm/model_catalog_mapping_routes.py": ("read_changes", "read_mapping"),
        "app/litellm/model_catalog_routes.py": ("catalog",),
        "app/model_versions/model_import_routes.py": ("get_one", "list_all"),
        "app/model_versions/model_role_routes.py": ("actions", "list_assignments"),
        "app/model_versions/model_version_routes.py": ("get_one", "list_all"),
        "app/projects/project_routes.py": ("archive", "get_one", "list_all"),
        "app/reviews/review_export_routes.py": ("get_export", "list_exports"),
        "app/reviews/review_queue_routes.py": (
            "get_queue", "list_items", "list_queues", "reconcile", "sync_reviewers",
        ),
        "app/target_connectors/agent_manifest_routes.py": ("get_one", "list_all"),
        "app/target_connectors/discovered_agent_candidate_routes.py": ("get_one", "list_all"),
        "app/target_connectors/discovered_agent_candidate_selection_routes.py": ("select",),
        "app/target_connectors/manifest_evidence_routes.py": ("get_one", "list_all"),
        "app/target_connectors/target_application_connection_routes.py": (
            "get_one", "list_all", "revoke",
        ),
        "app/target_connectors/target_source_snapshot_routes.py": ("get_one", "list_all"),
        "app/tools/critical_behavior_requirement_routes.py": ("list_requirements",),
        "app/tools/tool_definition_routes.py": ("get_one", "list_all"),
        "app/training/training_experiment_routes.py": ("get_experiment", "list_experiments"),
    }.items()
    for handler in handlers
}  # fmt: skip

# Modules whose handlers may never be excepted (fixed in FTF-H012-P4-F1).
NEVER_EXCEPTED = frozenset({"app/datasets/dataset_source_ingestion_routes.py"})


def _module_of(fn: Callable[..., Any]) -> str:
    source = Path(inspect.getsourcefile(fn) or "").resolve()
    try:
        return source.relative_to(API_ROOT).as_posix()
    except ValueError:
        return source.as_posix()


def awaits_nothing(fn: Callable[..., Any]) -> bool:
    """True for an `async def` whose own body has no await / async for / async with.

    A nested function's awaits do not count: they never run on the handler's own frame."""
    if not inspect.iscoroutinefunction(fn):
        return False
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    handler = tree.body[0]

    def own(node: ast.AST) -> Iterable[ast.AST]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                continue
            yield child
            yield from own(child)

    return not any(isinstance(n, ast.Await | ast.AsyncFor | ast.AsyncWith) for n in own(handler))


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


def blocking_handlers(app: Any) -> set[tuple[str, str]]:
    """(module, handler) of every await-less `async def` endpoint the app registers."""
    return {
        (_module_of(route.endpoint), route.endpoint.__name__)
        for route in routes_of(app)
        if awaits_nothing(route.endpoint)
    }


def violations(
    app: Any, exceptions: dict[tuple[str, str], str] = EXCEPTIONS
) -> tuple[int, list[str]]:
    """(routes inspected, problems): an unexcepted await-less async handler, a stale or
    unreasoned exception, or an exception in a module that may never have one."""
    routes = routes_of(app)
    found = blocking_handlers(app)
    problems = [
        f"{module}: `async def {handler}` awaits nothing -- make it `def` or move its "
        "blocking work to run_in_threadpool"
        for module, handler in sorted(found - set(exceptions))
    ]
    problems += [
        f"{module}: exception for `{handler}` matches no await-less async handler -- delete it"
        for module, handler in sorted(set(exceptions) - found)
    ]
    problems += [
        f"{module}: exception for `{handler}` gives no reason"
        for (module, handler), reason in sorted(exceptions.items())
        if not reason.strip()
    ]
    problems += [
        f"{module}: `{handler}` may never be excepted"
        for module, handler in sorted(exceptions)
        if module in NEVER_EXCEPTED
    ]
    return len(routes), problems


def _real_app() -> Any:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(API_ROOT))
    sys.path.insert(0, str(ROOT / "tests" / "tasks"))
    import test_ftf_0103a as t0103a

    return t0103a._build_real_app()


def main() -> int:
    inspected, problems = violations(_real_app())
    if inspected < 100:
        problems.append(f"only {inspected} routes found: the route walk is broken")
    if problems:
        print(f"async handler check: {len(problems)} problem(s) over {inspected} routes")
        for problem in problems:
            print("  FAIL " + problem)
        return 1
    print(
        f"async handler check: {inspected} routes, no unexcepted await-less async handler "
        f"({len(EXCEPTIONS)} excepted, sliced)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
