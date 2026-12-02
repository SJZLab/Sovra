#!/usr/bin/env python3
"""FTF-1504-F2 -- every handler this slice changes, branch by branch (no DB).

The real routers run under FastAPI's TestClient with a `MagicMock` session factory (the no-DB
pattern of tests/tasks/test_ftf_1504_f1.py). The store function each handler calls is replaced
by a recording fake that returns a stub or raises the exception under test, so every error
mapping of the changed handlers is pinned to its exact status and detail, and the new
"resolve the body reference first" steps are pinned by call order:

* POST .../evaluation-suites: a manifest of another project (MismatchError) is the SAME 404
  `not_found` as a missing one; NotLocked stays 409; reviewer / validation errors stay 400.
* POST .../manifests: a snapshot of another project's connection (SnapshotProjectMismatch) is
  the same 404; validation errors stay 400; `agent_name` omitted stays None.
* POST .../github-source-snapshot: `supersedes_snapshot_id` is resolved under the path
  connection BEFORE the capture (a refused one never reaches it); every GitHub/capture error
  keeps its status.
* POST .../github-resolve-ref (crud): the connection is resolved BEFORE the GitHub call.
* POST .../models/{model}/training-artifact: the body artifact is resolved BEFORE the gateway
  discovery; every later branch keeps its status.
* POST and PATCH /projects: the name conflict is 409 `project_name_conflict`; the other
  mappings are unchanged.

The real-Postgres proof is tests/integration/test_ftf_1504_f2_cross_project_refs.py.

Run directly: python3 tests/tasks/test_ftf_1504_f2_routes.py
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
from packages.litellm_client.v1_models_discovery import (  # noqa: E402
    DiscoveredModel,
    DiscoveryState,
    ModelDiscoveryResult,
    ModelMetadataStatus,
)

import app.evaluation.evaluation_suite_routes as suite_routes  # noqa: E402
import app.litellm.model_catalog_mapping_routes as mapping_routes  # noqa: E402
import app.projects.project_crud as project_crud  # noqa: E402
import app.projects.project_routes as project_routes  # noqa: E402
import app.target_connectors.agent_manifest_routes as manifest_routes  # noqa: E402
import app.target_connectors.github_branch_ref_crud as ref_crud  # noqa: E402
import app.target_connectors.github_source_snapshot_routes as gh_routes  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402

CID = "FTF-1504-F2"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


ORG = uuid.uuid4()
PROJECT = uuid.uuid4()
CONNECTION = uuid.uuid4()
PRINCIPAL = AuthenticatedPrincipal(issuer="https://issuer.example", subject="admin")


def _exc(cls: type[BaseException], message: str = "boom") -> BaseException:
    try:
        return cls(message)
    except TypeError:
        error = cls.__new__(cls)
        Exception.__init__(error, message)
        return error


class Fake:
    """A store function: records every call, then raises `error` or returns `result`."""

    def __init__(self, result: Any = None) -> None:
        self.result = result
        self.error: BaseException | None = None
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.log: list[str] | None = None
        self.name = ""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.log is not None:
            self.log.append(self.name)
        if self.error is not None:
            raise self.error
        return self.result


def _patch(module: Any, name: str, value: Any) -> None:
    assert hasattr(module, name), f"{module.__name__}.{name}"  # patch only what is really called
    setattr(module, name, value)


def _client(*routers: Any) -> TestClient:
    def resolver(_request: Any) -> AuthenticatedPrincipal:
        return PRINCIPAL

    def role_lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        del issuer, subject
        return Role.ORGANIZATION_ADMIN if organization_id == ORG else None

    app = FastAPI()
    for build, extra in routers:
        app.include_router(
            build(MagicMock(), principal_resolver=resolver, role_lookup=role_lookup, **extra)
        )
    return TestClient(app)


def _expect(
    client: TestClient,
    label: str,
    method: str,
    path: str,
    payload: Any,
    status: int,
    body: Any,
) -> None:
    response = client.request(method, path, json=payload)
    try:
        got = response.json()
    except ValueError:
        got = response.text
    check(
        f"{label}: {status} {body!r} (got {response.status_code} {got!r})",
        response.status_code == status and got == body,
    )


# -- projects ------------------------------------------------------------------------------


def test_project_routes() -> None:
    create, update = Fake("project"), Fake("project")
    _patch(project_routes, "create_project", create)
    _patch(project_routes, "update_project", update)
    _patch(project_routes, "_serialize", lambda project: {"project": project})
    client = _client((project_routes.build_project_router, {}))
    root = f"/api/v1/organizations/{ORG}/projects"
    new = {"workspace_id": str(uuid.uuid4()), "name": "p", "project_type": "generic_model_tuning"}
    for error, status, detail in (
        (_exc(project_routes.WorkspaceNotFoundError), 404, "workspace_not_found"),
        (_exc(project_routes.TenantContextError), 404, "workspace_not_found"),
        (_exc(project_routes.ProjectNameConflictError), 409, "project_name_conflict"),
        (ValueError("bad create value"), 400, "bad create value"),
    ):
        create.error = error
        _expect(
            client,
            f"POST /projects {type(error).__name__}",
            "POST",
            root,
            new,
            status,
            {"detail": detail},
        )
    create.error = None
    _expect(client, "POST /projects success", "POST", root, new, 201, {"project": "project"})
    check(
        "an omitted security_profile is created as 'standard'",
        create.calls[-1][1]["security_profile"] == "standard",
    )
    client.post(root, json={**new, "security_profile": "regulated"})
    check(
        "a given security_profile is passed through unchanged",
        create.calls[-1][1]["security_profile"] == "regulated",
    )
    item = f"{root}/{PROJECT}"
    patch_body = {"name": "q", "expected_row_version": 1}
    for error, status, detail in (
        (_exc(project_routes.ProjectNotFoundError), 404, "not_found"),
        (_exc(project_routes.TenantContextError), 404, "not_found"),
        (
            _exc(project_routes.ProjectConcurrencyError, "stale row version"),
            409,
            "stale row version",
        ),
        (_exc(project_routes.ProjectNameConflictError), 409, "project_name_conflict"),
        (_exc(project_routes.ProjectStateError, "project archived"), 409, "project archived"),
        (ValueError("bad patch value"), 400, "bad patch value"),
    ):
        update.error = error
        _expect(
            client,
            f"PATCH project {type(error).__name__}",
            "PATCH",
            item,
            patch_body,
            status,
            {"detail": detail},
        )
    update.error = None
    _expect(client, "PATCH project success", "PATCH", item, patch_body, 200, {"project": "project"})


def test_project_crud() -> None:
    """create_project / update_project return the project and route a security profile through
    the organization floor only when one is given."""
    authorize, floor = Fake(), Fake("standard")
    enforce = Fake("regulated")
    audit = Fake()
    flush = Fake()
    fetched = SimpleNamespace(id=PROJECT)
    edits = Fake()
    for name, value in (
        ("_authorize_workspace_or_raise", authorize),
        ("_organization_default_security_profile", floor),
        ("enforce_security_profile_selection", enforce),
        ("write_audit_event", audit),
        ("_flush_or_name_conflict", flush),
        ("_fetch_or_raise", Fake(fetched)),
        ("apply_edits", edits),
    ):
        _patch(project_crud, name, value)
    context = SimpleNamespace(organization_id=ORG)
    actor = project_crud.ActorInfo(actor_type="user", actor_id="admin", request_id="r")
    session = MagicMock()
    created = project_crud.create_project(
        session,
        context,  # type: ignore[arg-type]
        workspace_id=uuid.uuid4(),
        name="crud-project",
        project_type="generic_model_tuning",
        actor=actor,
    )
    check(
        "create_project returns the new project it added and flushed",
        getattr(created, "name", None) == "crud-project" and len(flush.calls) == 1,
    )
    calls_before = len(enforce.calls)
    updated = project_crud.update_project(
        session,
        context,  # type: ignore[arg-type]
        PROJECT,
        name="renamed",
        expected_row_version=1,
        actor=actor,
    )
    check("update_project returns the fetched project", updated is fetched)
    check(
        "update_project without a security_profile never consults the organization floor",
        len(enforce.calls) == calls_before,
    )
    check("update_project flushes through the name-conflict mapping", len(flush.calls) == 2)
    project_crud.update_project(
        session,
        context,  # type: ignore[arg-type]
        PROJECT,
        security_profile="regulated",
        expected_row_version=1,
        actor=actor,
    )
    check(
        "update_project with a security_profile enforces the organization floor",
        len(enforce.calls) == calls_before + 1,
    )


# -- evaluation suites and manifests -------------------------------------------------------


def test_suite_and_manifest_routes() -> None:
    create_suite, create_manifest = Fake("suite"), Fake("manifest")
    _patch(suite_routes, "create_evaluation_suite", create_suite)
    _patch(suite_routes, "_serialize", lambda suite, *a, **k: {"suite": suite})
    _patch(manifest_routes, "create_agent_manifest", create_manifest)
    _patch(manifest_routes, "_serialize", lambda manifest: {"manifest": manifest})
    client = _client(
        (suite_routes.build_evaluation_suite_router, {}),
        (manifest_routes.build_agent_manifest_router, {}),
    )
    base = f"/api/v1/organizations/{ORG}/projects/{PROJECT}"
    suite_body = {
        "agent_manifest_id": str(uuid.uuid4()),
        "purpose": "development",
        "name": "s",
        "grading_logic_version": 1,
    }
    for error, status, detail in (
        (_exc(suite_routes.ProjectNotFoundError), 404, "not_found"),
        (_exc(suite_routes.EvaluationSuiteManifestNotFoundError), 404, "not_found"),
        (
            _exc(suite_routes.EvaluationSuiteManifestMismatchError, "other project"),
            404,
            "not_found",
        ),
        (_exc(suite_routes.TenantContextError), 404, "not_found"),
        (_exc(suite_routes.EvaluationSuiteManifestNotLockedError, "not locked"), 409, "not locked"),
        (_exc(suite_routes.EvaluationSuiteReviewerNotMemberError, "not member"), 400, "not member"),
        (_exc(suite_routes.EvaluationSuiteValidationError, "bad suite"), 400, "bad suite"),
        (ValueError("bad value"), 400, "bad value"),
    ):
        create_suite.error = error
        _expect(
            client,
            f"POST evaluation-suites {type(error).__name__}",
            "POST",
            base + "/evaluation-suites",
            suite_body,
            status,
            {"detail": detail},
        )
    create_suite.error = None
    _expect(
        client,
        "POST evaluation-suites success",
        "POST",
        base + "/evaluation-suites",
        suite_body,
        201,
        {"suite": "suite"},
    )
    manifest_body = {"target_source_snapshot_id": str(uuid.uuid4())}
    for error, status, detail in (
        (_exc(manifest_routes.ProjectNotFoundError), 404, "not_found"),
        (_exc(manifest_routes.SnapshotNotFoundError), 404, "not_found"),
        (_exc(manifest_routes.SnapshotProjectMismatchError, "other project"), 404, "not_found"),
        (_exc(manifest_routes.TenantContextError), 404, "not_found"),
        (_exc(manifest_routes.AgentManifestValidationError, "bad manifest"), 400, "bad manifest"),
        (ValueError("bad value"), 400, "bad value"),
    ):
        create_manifest.error = error
        _expect(
            client,
            f"POST manifests {type(error).__name__}",
            "POST",
            base + "/manifests",
            manifest_body,
            status,
            {"detail": detail},
        )
    create_manifest.error = None
    _expect(
        client,
        "POST manifests success",
        "POST",
        base + "/manifests",
        manifest_body,
        201,
        {"manifest": "manifest"},
    )
    check(
        "an omitted agent_name is passed as None",
        create_manifest.calls[-1][1]["agent_name"] is None,
    )
    client.post(base + "/manifests", json={**manifest_body, "agent_name": "named"})
    check(
        "a given agent_name is passed through",
        create_manifest.calls[-1][1]["agent_name"] == "named",
    )


# -- GitHub source snapshot and resolve-ref -------------------------------------------------


def test_github_source_snapshot_route() -> None:
    log: list[str] = []
    connection, superseded, capture = Fake("conn"), Fake("old"), Fake("gsnap")
    for fake, name in (
        (connection, "connection"),
        (superseded, "superseded"),
        (capture, "capture"),
    ):
        fake.log, fake.name = log, name
    _patch(gh_routes, "get_target_application_connection", connection)
    _patch(gh_routes, "get_target_source_snapshot", superseded)
    _patch(gh_routes, "capture_and_create_github_source_snapshot", capture)
    _patch(gh_routes, "_serialize", lambda snapshot: {"github_snapshot": snapshot})
    client = _client((gh_routes.build_github_source_snapshot_router, {}))
    path = (
        f"/api/v1/organizations/{ORG}/projects/{PROJECT}/target-connections/{CONNECTION}"
        "/github-source-snapshot"
    )
    body = {"credential": "tok", "repository_identity": "acme/repo", "ref": "main"}
    old = uuid.uuid4()
    _expect(
        client, "capture without supersedes", "POST", path, body, 201, {"github_snapshot": "gsnap"}
    )
    check(
        "without supersedes_snapshot_id nothing is pre-resolved", log == ["connection", "capture"]
    )
    log.clear()
    _expect(
        client,
        "capture with supersedes",
        "POST",
        path,
        {**body, "supersedes_snapshot_id": str(old)},
        201,
        {"github_snapshot": "gsnap"},
    )
    check(
        "supersedes_snapshot_id is resolved under the path connection BEFORE the capture",
        log == ["connection", "superseded", "capture"]
        and superseded.calls[-1][0][2:] == (CONNECTION, old),
    )
    log.clear()
    superseded.error = _exc(gh_routes.TargetSourceSnapshotNotFoundError, "other connection")
    _expect(
        client,
        "a refused supersedes_snapshot_id",
        "POST",
        path,
        {**body, "supersedes_snapshot_id": str(old)},
        404,
        {"detail": "not_found"},
    )
    check("a refused supersedes_snapshot_id never reaches the capture", "capture" not in log)
    superseded.error = None
    for error, status, detail in (
        (_exc(gh_routes.ProjectNotFoundError), 404, "not_found"),
        (_exc(gh_routes.ConnectionNotInProjectError), 404, "not_found"),
        (_exc(gh_routes.TargetApplicationConnectionNotFoundError), 404, "not_found"),
        (_exc(gh_routes.TargetSourceSnapshotNotFoundError), 404, "not_found"),
        (_exc(gh_routes.TenantContextError), 404, "not_found"),
        (_exc(gh_routes.InvalidRepositoryIdentityError, "bad repo"), 400, "bad repo"),
        (_exc(gh_routes.InvalidRefError, "bad ref"), 400, "bad ref"),
        (_exc(gh_routes.TargetSourceSnapshotValidationError, "bad snap"), 400, "bad snap"),
        (_exc(gh_routes.GitHubCredentialRevokedError, "revoked"), 401, "revoked"),
        (_exc(gh_routes.GitHubRateLimitExceededError, "slow down"), 429, "slow down"),
        (_exc(gh_routes.GitHubRepositoryAccessDeniedError, "no access"), 404, "no access"),
        (_exc(gh_routes.IncompleteSourceTreeError, "truncated"), 422, "truncated"),
        (_exc(gh_routes.UnsafeSourceTreeEntryError, "unsafe"), 422, "unsafe"),
        (_exc(gh_routes.GitHubConnectionError, "unreachable"), 502, "unreachable"),
    ):
        capture.error = error
        _expect(
            client,
            f"capture {type(error).__name__}",
            "POST",
            path,
            body,
            status,
            {"detail": detail},
        )
    capture.error = None


def test_resolve_ref_crud() -> None:
    log: list[str] = []
    authorize, connection, github, update, audit = Fake(), Fake("conn"), Fake(), Fake(), Fake()
    for fake, name in (
        (connection, "connection"),
        (github, "github"),
        (update, "update"),
        (audit, "audit"),
    ):
        fake.log, fake.name = log, name
    github.result = SimpleNamespace(ref="main", resolved_commit_sha="e" * 40)
    for name, value in (
        ("_authorize_project_or_raise", authorize),
        # FTF-H027-P4c-C: the CRUD reads the project's own security profile.
        ("get_project", Fake(SimpleNamespace(security_profile="standard"))),
        ("get_target_application_connection", connection),
        ("resolve_ref_to_commit", github),
        ("update_target_application_connection", update),
        ("write_audit_event", audit),
    ):
        _patch(ref_crud, name, value)
    context = SimpleNamespace(organization_id=ORG)
    actor = ref_crud.ActorInfo(actor_type="user", actor_id="admin", request_id="r")

    def resolve() -> Any:
        return ref_crud.resolve_project_github_ref(
            MagicMock(),
            context,  # type: ignore[arg-type]
            PROJECT,
            CONNECTION,
            credential="tok",
            repository_identity="acme/repo",
            ref="main",
            actor=actor,
        )

    result = resolve()
    check("resolve-ref returns the resolved ref", result is github.result)
    check(
        "the connection is resolved under (project, connection) BEFORE the GitHub call",
        log[:2] == ["connection", "github"]
        and connection.calls[-1][0][2:] == (PROJECT, CONNECTION),
    )
    log.clear()
    connection.error = _exc(ref_crud.TargetApplicationConnectionNotFoundError)
    try:
        resolve()
        refused = False
    except ref_crud.TargetApplicationConnectionNotFoundError:
        refused = True
    check(
        "a refused connection raises not-found with no GitHub call", refused and "github" not in log
    )
    connection.error = None
    log.clear()
    github.error = _exc(gh_routes.GitHubRateLimitExceededError, "slow down")
    try:
        resolve()
        raised: BaseException | None = None
    except BaseException as exc:  # noqa: BLE001
        raised = exc
    check(
        "a GitHub failure on the own connection is re-raised after its denial audit",
        raised is github.error and log == ["connection", "github", "audit"],
    )
    github.error = None


# -- LiteLLM training-artifact mapping -------------------------------------------------------


def test_mapping_write_route() -> None:
    log: list[str] = []
    connections = [SimpleNamespace(status="active", base_url="https://gw", secret_ref="ref")]

    def get_connection(*_args: Any) -> Any:
        log.append("connection")
        if isinstance(connections[0], BaseException):
            raise connections[0]
        return connections.pop(0) if len(connections) > 1 else connections[0]

    artifact = Fake(SimpleNamespace(id="a"))
    artifact.log, artifact.name = log, "artifact"
    entry = SimpleNamespace(
        id=uuid.uuid4(),
        trainable_artifact_id=uuid.uuid4(),
        catalog_version=3,
        last_verified_accessible_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    mapping = Fake(SimpleNamespace(entry=entry, changed=True))
    mapping.log, mapping.name = log, "mapping"
    changes = Fake([SimpleNamespace(created_at=datetime(2026, 1, 2, tzinfo=UTC))])
    changes.log, changes.name = log, "changes"
    discovered = ["gpt-f2"]
    state = [DiscoveryState.DISCOVERED]

    def discovery(**_kwargs: Any) -> ModelDiscoveryResult:
        log.append("discovery")
        status = next(iter(ModelMetadataStatus))
        return ModelDiscoveryResult(
            state=state[0],
            models=tuple(DiscoveredModel(id=n, metadata_status=status) for n in discovered),
            model_count=len(discovered),
            content_hash=None,
            detail="",
            checked_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    _patch(mapping_routes, "get_connection", get_connection)
    _patch(mapping_routes, "get_artifact", artifact)
    _patch(mapping_routes, "set_training_artifact_mapping", mapping)
    _patch(mapping_routes, "list_mapping_changes", changes)
    _patch(mapping_routes, "_serialize_artifact", lambda a: {"artifact": a.id})
    client = _client(
        (
            mapping_routes.build_model_catalog_mapping_router,
            {"discovery_function": discovery, "secret_manager_config_factory": lambda: None},
        )
    )

    def path(model: str = "gpt-f2") -> str:
        return (
            f"/api/v1/organizations/{ORG}/connections/litellm/{CONNECTION}"
            f"/models/{model}/training-artifact"
        )

    own = {"trainable_artifact_id": str(uuid.uuid4())}
    response = client.post(path(), json=own)
    body = response.json()
    check(
        f"own artifact -> 200 mapped body (got {response.status_code} {body!r})",
        response.status_code == 200
        and body.get("mapping_state") == "mapped"
        and body.get("artifact") == {"artifact": "a"}
        and body.get("catalog_version") == 3
        and body.get("changed") is True
        and body.get("last_changed_at") == "2026-01-02T00:00:00+00:00",
    )
    check(
        "the body artifact is resolved BEFORE the gateway discovery",
        log.index("artifact") < log.index("discovery"),
    )
    log.clear()
    client.post(path(), json={"trainable_artifact_id": None})
    check("an unmap resolves no artifact before discovery", log[:2] == ["connection", "discovery"])
    log.clear()
    artifact.error = _exc(mapping_routes.ArtifactNotFoundError)
    _expect(client, "a refused artifact", "POST", path(), own, 404, {"detail": "not_found"})
    check("a refused artifact never reaches the gateway", "discovery" not in log)
    artifact.error = None
    _expect(
        client,
        "an over-long model name",
        "POST",
        path("x" * 600),
        own,
        400,
        {"detail": "invalid_model_name"},
    )
    connections[:] = [mapping_routes.ConnectionNotFoundError("gone")]  # type: ignore[list-item]
    _expect(client, "a missing connection", "POST", path(), own, 404, {"detail": "not_found"})
    connections[:] = [SimpleNamespace(status="revoked", base_url="u", secret_ref="r")]
    log.clear()
    _expect(
        client, "a revoked connection", "POST", path(), own, 409, {"detail": "connection_revoked"}
    )
    check("a revoked connection is refused before any gateway discovery", "discovery" not in log)
    connections[:] = [SimpleNamespace(status="REVOKED", base_url="u", secret_ref="r")]
    response = client.post(path(), json=own)
    check("the revoked check is exact (no normalisation)", response.status_code == 200)
    connections[:] = [
        SimpleNamespace(status="active", base_url="u", secret_ref="r"),
        SimpleNamespace(status="revoked", base_url="u", secret_ref="r"),
    ]
    _expect(
        client,
        "revoked during discovery",
        "POST",
        path(),
        own,
        409,
        {"detail": "connection_revoked"},
    )
    connections[:] = [
        SimpleNamespace(status="active", base_url="u", secret_ref="r"),
        SimpleNamespace(status="REVOKED", base_url="u", secret_ref="r"),
    ]
    response = client.post(path(), json=own)
    check("the re-read revoked check is exact (no normalisation)", response.status_code == 200)
    connections[:] = [SimpleNamespace(status="active", base_url="u", secret_ref="r")]
    state[0] = DiscoveryState.TIMEOUT
    _expect(client, "a gateway outage", "POST", path(), own, 503, {"detail": "gateway_unavailable"})
    state[0] = DiscoveryState.DISCOVERED
    _expect(
        client,
        "a model the gateway does not list",
        "POST",
        path("GPT-F2"),
        own,
        409,
        {"detail": "model_not_accessible"},
    )
    for error, status, detail in (
        (_exc(mapping_routes.ConnectionNotFoundError), 404, "not_found"),
        (_exc(mapping_routes.ArtifactNotFoundError), 404, "not_found"),
        (_exc(mapping_routes.TenantContextError), 404, "not_found"),
        (_exc(mapping_routes.ArtifactNotReadyError), 409, "artifact_not_ready"),
        (_exc(mapping_routes.CatalogVersionConflictError), 409, "catalog_version_conflict"),
    ):
        mapping.error = error
        _expect(
            client,
            f"mapping {type(error).__name__}",
            "POST",
            path(),
            own,
            status,
            {"detail": detail},
        )
    mapping.error = None
    log.clear()
    mapping.result = SimpleNamespace(entry=None, changed=False)
    response = client.post(path(), json={"trainable_artifact_id": None})
    body = response.json()
    check(
        f"no entry -> unmapped body, no change history read (got {body!r})",
        response.status_code == 200
        and body.get("mapping_state") == "unmapped"
        and body.get("artifact") is None
        and "changes" not in log,
    )
    unmapped = SimpleNamespace(
        id=uuid.uuid4(),
        trainable_artifact_id=None,
        catalog_version=4,
        last_verified_accessible_at=None,
    )
    mapping.result = SimpleNamespace(entry=unmapped, changed=True)
    log.clear()
    response = client.post(path(), json={"trainable_artifact_id": None})
    body = response.json()
    check(
        f"an entry with no artifact -> no artifact read, history read (got {body!r})",
        response.status_code == 200
        and body.get("artifact") is None
        and "artifact" not in log
        and "changes" in log,
    )


def main() -> None:
    test_project_routes()
    test_project_crud()
    test_suite_and_manifest_routes()
    test_github_source_snapshot_route()
    test_resolve_ref_crud()
    test_mapping_write_route()
    if FAILURES:
        print(f"{CID} routes: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} routes (no DB): all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
