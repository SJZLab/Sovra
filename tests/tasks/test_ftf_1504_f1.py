"""FTF-1504-F1 -- project scoping of the 8 target-connection child handlers (no DB).

The real routers run under FastAPI's TestClient with a `MagicMock` session factory (the same
no-DB pattern as tests/tasks/test_ftf_04a18.py). The store functions each handler calls are
replaced by recording fakes, and `get_target_application_connection` -- the check this slice
adds -- by a fake that knows which project owns the connection. The real-Postgres proof (two
projects in one organization, restricted app role) is
tests/integration/test_ftf_1504_f1_project_scoping.py.

For each of the 8 handlers (round 2 adds POST github-source-snapshot, whose store call is the
GitHub capture, so "the store is never called" also means no outbound GitHub call):
* the own project reaches the store and answers the handler's success status and body;
* another project, or a random project id, answers 404 `not_found` before the store is called;
* the project check is called with the path's project and connection ids;
* the handler's existing 400/409 mappings are unchanged.

`test_real_check_refuses_another_project` then puts the real `get_target_application_connection`
back (only its two database calls are faked) and drives every handler under the same-organization
project that does not own the connection: an organization-only lookup (the project comparison
removed) turns it RED here, not only in the integration suites.

Run directly: python3 tests/tasks/test_ftf_1504_f1.py
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.target_connectors.discovered_agent_candidate_routes as cand_routes  # noqa: E402
import app.target_connectors.discovered_agent_candidate_selection_routes as sel_routes  # noqa: E402
import app.target_connectors.github_source_snapshot_routes as gh_routes  # noqa: E402
import app.target_connectors.target_application_connection_crud as conn_crud  # noqa: E402
import app.target_connectors.target_source_snapshot_routes as snap_routes  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.target_connectors.target_application_connection_crud import (  # noqa: E402
    TargetApplicationConnectionNotFoundError as ConnectionNotInProjectError,
)

FAILURES: list[str] = []
CHECKS = [0]
CID = "FTF-1504-F1"
REAL_CHECK = conn_crud.get_target_application_connection
ROUTE_MODULES: tuple[Any, ...] = (snap_routes, cand_routes, sel_routes, gh_routes)


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


ORG = uuid.uuid4()
PROJECT_A = uuid.uuid4()  # owns CONNECTION
PROJECT_B = uuid.uuid4()  # same organization, does not own it
CONNECTION = uuid.uuid4()
SNAPSHOT = uuid.uuid4()
CANDIDATE = uuid.uuid4()
PRINCIPAL = AuthenticatedPrincipal(issuer="https://issuer.example", subject="admin")


class _Recorder:
    def __init__(self) -> None:
        self.checks: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.store_calls: list[str] = []
        self.raise_in_store: BaseException | None = None

    def project_check(self, session: Any, context: Any, project_id: Any, connection_id: Any) -> Any:
        del session, context
        self.checks.append((project_id, connection_id))
        if (project_id, connection_id) != (PROJECT_A, CONNECTION):
            raise ConnectionNotInProjectError("not in project")
        return SimpleNamespace(id=connection_id, project_id=project_id)

    def store(self, name: str, result: Any) -> Any:
        def call(*_args: Any, **_kwargs: Any) -> Any:
            self.store_calls.append(name)
            if self.raise_in_store is not None:
                raise self.raise_in_store
            return result

        return call


REC = _Recorder()


def _install() -> TestClient:
    selection = SimpleNamespace(
        candidate_id=CANDIDATE,
        target_source_snapshot_id=SNAPSHOT,
        actor_id="admin",
        selected_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    patches: list[tuple[Any, str, Any]] = [
        (snap_routes, "create_target_source_snapshot", REC.store("create_snapshot", "snap")),
        (snap_routes, "list_target_source_snapshots", REC.store("list_snapshots", ["snap"])),
        (snap_routes, "get_target_source_snapshot", REC.store("get_snapshot", "snap")),
        (snap_routes, "_serialize", lambda s: {"snapshot": str(s)}),
        (cand_routes, "create_discovered_agent_candidate", REC.store("create_candidate", "cand")),
        (cand_routes, "list_discovered_agent_candidates", REC.store("list_candidates", "page")),
        (cand_routes, "get_discovered_agent_candidate", REC.store("get_candidate", "cand")),
        (cand_routes, "_serialize", lambda c: {"candidate": str(c)}),
        (cand_routes, "_serialize_page", lambda p: {"page": str(p)}),
        (sel_routes, "select_discovered_agent_candidate", REC.store("select", selection)),
        (
            gh_routes,
            "capture_and_create_github_source_snapshot",
            REC.store("github_capture", "gsnap"),
        ),
        (gh_routes, "_serialize", lambda s: {"github_snapshot": str(s)}),
    ]
    patches += [
        (module, "get_target_application_connection", REC.project_check) for module in ROUTE_MODULES
    ]
    for module, name, value in patches:
        assert hasattr(module, name), name  # patch only what the route module really calls
        setattr(module, name, value)

    def resolver(_request: Any) -> AuthenticatedPrincipal:
        return PRINCIPAL

    def role_lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        del issuer, subject
        return Role.ORGANIZATION_ADMIN if organization_id == ORG else None

    app = FastAPI()
    session_factory = MagicMock()
    for build in (
        snap_routes.build_target_source_snapshot_router,
        cand_routes.build_discovered_agent_candidate_router,
        sel_routes.build_discovered_agent_candidate_selection_router,
        gh_routes.build_github_source_snapshot_router,
    ):
        app.include_router(
            build(session_factory, principal_resolver=resolver, role_lookup=role_lookup)
        )
    return TestClient(app)


def _base(project: uuid.UUID) -> str:
    return f"/api/v1/organizations/{ORG}/projects/{project}/target-connections/{CONNECTION}"


SNAPSHOT_BODY = {
    "commit_sha": "c" * 40,
    "tree_hash": "d" * 40,
    "capture_method": "local_git_commit",
}
GITHUB_BODY = {"credential": "tok", "repository_identity": "acme/repo", "ref": "main"}
CANDIDATE_BODY = {
    "candidate_key": "entrypoint:a.py:Agent",
    "display_name": "A",
    "confidence_score": 0.5,
}
HANDLERS = [
    # label, method, suffix, payload, store name, success status, success body
    (
        "POST snapshots",
        "POST",
        "/snapshots",
        SNAPSHOT_BODY,
        "create_snapshot",
        201,
        {"snapshot": "snap"},
    ),
    ("GET snapshots", "GET", "/snapshots", None, "list_snapshots", 200, [{"snapshot": "snap"}]),
    (
        "GET snapshot",
        "GET",
        f"/snapshots/{SNAPSHOT}",
        None,
        "get_snapshot",
        200,
        {"snapshot": "snap"},
    ),
    (
        "POST candidates",
        "POST",
        f"/snapshots/{SNAPSHOT}/candidates",
        CANDIDATE_BODY,
        "create_candidate",
        201,
        {"candidate": "cand"},
    ),
    (
        "GET candidates",
        "GET",
        f"/snapshots/{SNAPSHOT}/candidates",
        None,
        "list_candidates",
        200,
        {"page": "page"},
    ),
    (
        "GET candidate",
        "GET",
        f"/snapshots/{SNAPSHOT}/candidates/{CANDIDATE}",
        None,
        "get_candidate",
        200,
        {"candidate": "cand"},
    ),
    (
        "POST select",
        "POST",
        f"/snapshots/{SNAPSHOT}/candidates/{CANDIDATE}/select",
        None,
        "select",
        201,
        {
            "candidate_id": str(CANDIDATE),
            "target_source_snapshot_id": str(SNAPSHOT),
            "selected_by": "admin",
            "selected_at": "2026-01-01T00:00:00+00:00",
        },
    ),
    (
        "POST github-source-snapshot",
        "POST",
        "/github-source-snapshot",
        GITHUB_BODY,
        "github_capture",
        201,
        {"github_snapshot": "gsnap"},
    ),
]


def _call(client: TestClient, method: str, path: str, payload: Any) -> Any:
    return client.request(method, path, json=payload)


def test_every_handler_checks_the_path_project() -> None:
    client = _install()
    for label, method, suffix, payload, store, status, body in HANDLERS:
        for other, project in (("another project", PROJECT_B), ("a random project", uuid.uuid4())):
            REC.checks.clear()
            REC.store_calls.clear()
            response = _call(client, method, _base(project) + suffix, payload)
            check(
                f"{label} under {other} -> 404 not_found (got {response.status_code} "
                f"{response.text[:80]})",
                response.status_code == 404 and response.json() == {"detail": "not_found"},
            )
            check(f"{label} under {other}: the store is never called", REC.store_calls == [])
            check(
                f"{label} under {other}: the check got the path's project and connection",
                REC.checks == [(project, CONNECTION)],
            )
        REC.checks.clear()
        REC.store_calls.clear()
        response = _call(client, method, _base(PROJECT_A) + suffix, payload)
        check(
            f"{label} under the own project -> {status} with the store's body "
            f"(got {response.status_code} {response.text[:80]})",
            response.status_code == status and response.json() == body,
        )
        check(
            f"{label} under the own project: checked, then the store was called once",
            REC.checks == [(PROJECT_A, CONNECTION)] and REC.store_calls == [store],
        )


def test_existing_error_mappings_are_unchanged() -> None:
    client = _install()
    cases = [
        (
            "POST snapshots",
            "/snapshots",
            SNAPSHOT_BODY,
            snap_routes.TargetSourceSnapshotValidationError("x"),
            400,
        ),
        (
            "POST snapshots",
            "/snapshots",
            SNAPSHOT_BODY,
            snap_routes.TargetSourceSnapshotNotFoundError("x"),
            404,
        ),
        (
            "POST candidates",
            f"/snapshots/{SNAPSHOT}/candidates",
            CANDIDATE_BODY,
            cand_routes.DiscoveredAgentCandidateDuplicateKeyError("x"),
            409,
        ),
        (
            "POST candidates",
            f"/snapshots/{SNAPSHOT}/candidates",
            CANDIDATE_BODY,
            cand_routes.DiscoveredAgentCandidateValidationError("x"),
            400,
        ),
        (
            "POST select",
            f"/snapshots/{SNAPSHOT}/candidates/{CANDIDATE}/select",
            None,
            sel_routes.StaleSnapshotCandidateError("x"),
            409,
        ),
        (
            "POST select",
            f"/snapshots/{SNAPSHOT}/candidates/{CANDIDATE}/select",
            None,
            sel_routes.DiscoveredAgentCandidateNotFoundError("x"),
            404,
        ),
    ]
    cases += [
        ("POST github-source-snapshot", "/github-source-snapshot", GITHUB_BODY, error, status)
        for error, status in (
            (gh_routes.GitHubConnectionError("x"), 502),
            (gh_routes.InvalidRepositoryIdentityError("x"), 400),
            (gh_routes.InvalidRefError("x"), 400),
            (gh_routes.TargetSourceSnapshotValidationError("x"), 400),
            (gh_routes.GitHubCredentialRevokedError("x"), 401),
            (gh_routes.GitHubRateLimitExceededError("x"), 429),
            (gh_routes.GitHubRepositoryAccessDeniedError("x"), 404),
            (gh_routes.IncompleteSourceTreeError("x"), 422),
            (gh_routes.UnsafeSourceTreeEntryError("x"), 422),
            (gh_routes.TargetApplicationConnectionNotFoundError("x"), 404),
        )
    ]
    gets = [
        ("GET snapshots", "/snapshots", snap_routes.TargetApplicationConnectionNotFoundError("x")),
        (
            "GET snapshot",
            f"/snapshots/{SNAPSHOT}",
            snap_routes.TargetSourceSnapshotNotFoundError("x"),
        ),
        (
            "GET candidates",
            f"/snapshots/{SNAPSHOT}/candidates",
            cand_routes.TargetSourceSnapshotNotFoundError("x"),
        ),
        (
            "GET candidate",
            f"/snapshots/{SNAPSHOT}/candidates/{CANDIDATE}",
            cand_routes.DiscoveredAgentCandidateNotFoundError("x"),
        ),
    ]
    for label, suffix, payload, error, status in cases:
        REC.raise_in_store = error
        response = _call(client, "POST", _base(PROJECT_A) + suffix, payload)
        check(
            f"{label}: a store {type(error).__name__} still maps to {status} "
            f"(got {response.status_code})",
            response.status_code == status,
        )
    for label, suffix, error in gets:
        REC.raise_in_store = error
        response = _call(client, "GET", _base(PROJECT_A) + suffix, None)
        check(
            f"{label}: a store {type(error).__name__} still maps to 404 not_found "
            f"(got {response.status_code})",
            response.status_code == 404 and response.json() == {"detail": "not_found"},
        )
    REC.raise_in_store = None


class _Result:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalars(self) -> Any:
        return self

    def one_or_none(self) -> Any:
        return self._row


def test_real_check_refuses_another_project() -> None:
    """The real connection check, with only its two database calls faked: the connection row is
    in the caller's organization (ownership passes) and belongs to PROJECT_A."""
    client = _install()
    row = SimpleNamespace(id=CONNECTION, project_id=PROJECT_A)
    saved = (conn_crud.authorize_resource_ownership, conn_crud.execute_tenant_scoped)
    conn_crud.authorize_resource_ownership = lambda *_a, **_k: None
    conn_crud.execute_tenant_scoped = lambda *_a, **_k: _Result(row)
    for module in ROUTE_MODULES:
        module.get_target_application_connection = REAL_CHECK
    try:
        for label, method, suffix, payload, store, status, _body in HANDLERS:
            REC.store_calls.clear()
            response = _call(client, method, _base(PROJECT_B) + suffix, payload)
            check(
                f"real check: {label} under a same-organization project that does not own the "
                f"connection -> 404 not_found (got {response.status_code})",
                response.status_code == 404 and response.json() == {"detail": "not_found"},
            )
            check(f"real check: {label} under that project: no store call", REC.store_calls == [])
            response = _call(client, method, _base(PROJECT_A) + suffix, payload)
            check(
                f"real check: {label} under the owning project -> {status} "
                f"(got {response.status_code})",
                response.status_code == status and REC.store_calls == [store],
            )
    finally:
        conn_crud.authorize_resource_ownership, conn_crud.execute_tenant_scoped = saved
        for module in ROUTE_MODULES:
            module.get_target_application_connection = REC.project_check


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"{CID} project scoping (no DB): {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} project scoping (no DB): all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
