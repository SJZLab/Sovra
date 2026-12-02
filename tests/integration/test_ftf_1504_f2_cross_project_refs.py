#!/usr/bin/env python3
"""FTF-1504-F2 -- cross-project BODY references answer as not found, on real Postgres.

Found by the FTF-1504 IDOR suite (body-slot cells): two create routes resolved an id sent in the
request BODY by organization only and then refused a row of ANOTHER project of the same
organization with a distinguishable 409 naming it ("does not belong to project ..."), where a
never-issued id answers 404 -- an existence oracle across projects:

* POST .../projects/{P}/evaluation-suites, `agent_manifest_id` of another project;
* POST .../projects/{P}/manifests, `target_source_snapshot_id` of another project's connection.

Control-plane ruling (2026-12-02): a cross-project reference answers exactly like a missing
resource whoever the principal is, decided before any not-locked/state check, nothing written.
Also in this slice: a duplicate project name (POST and PATCH /projects) is a typed 409
`project_name_conflict`, never an unhandled IntegrityError 500 naming the constraint.

Through a real uvicorn server whose sessions use the restricted `sovra_app` role, for each
reference: another project's row, another organization's row and a never-issued id answer the
SAME bytes (404 `not_found`) and write nothing (row and audit counts unchanged); the own row
still succeeds. RED on main for the other-project rows and for the duplicate names.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.litellm_client.v1_models_discovery import (  # noqa: E402
    DiscoveryState,
    ModelDiscoveryResult,
)
from sqlalchemy import create_engine, func, select, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.target_connectors.github_branch_ref_crud as branch_ref_crud  # noqa: E402
import app.target_connectors.github_source_snapshot_crud as source_snapshot_crud  # noqa: E402
from app.auth.audit_event_writer import AuditEvent  # noqa: E402
from app.auth.organization_workspace_schema import (  # noqa: E402
    APP_ROLE_NAME,
    Organization,
    Workspace,
)
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.evaluation.evaluation_suite_routes import build_evaluation_suite_router  # noqa: E402
from app.evaluation.evaluation_suite_schema import EvaluationSuite  # noqa: E402
from app.litellm.model_catalog_mapping_routes import (  # noqa: E402
    build_model_catalog_mapping_router,
)
from app.projects.project_routes import build_project_router  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.agent_manifest_routes import build_agent_manifest_router  # noqa: E402
from app.target_connectors.agent_manifest_schema import AgentManifest  # noqa: E402
from app.target_connectors.github_branch_ref_resolver import (  # noqa: E402
    GitHubRateLimitExceededError,
    GitHubResolvedRef,
)
from app.target_connectors.github_branch_ref_routes import (  # noqa: E402
    build_github_branch_ref_router,
)
from app.target_connectors.github_source_snapshot_routes import (  # noqa: E402
    build_github_source_snapshot_router,
)
from app.target_connectors.target_application_connection_schema import (  # noqa: E402
    TargetApplicationConnection,
)
from app.target_connectors.target_source_snapshot_schema import TargetSourceSnapshot  # noqa: E402

CID = "FTF-1504-F2"
CONNECTIONS: dict[str, uuid.UUID] = {}
#: Calls that reached the GitHub boundary (the counted stand-ins below), by route.
GITHUB_CALLS = {"resolve-ref": 0, "source-snapshot": 0}
#: Calls that reached the LiteLLM gateway discovery (the counted stand-in below).
DISCOVERY_CALLS = [0]
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"BLOCKED_EXTERNAL: {name} is not set (live Postgres required)", file=sys.stderr)
        sys.exit(1)
    return value


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _run_migration(database_url: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["SOVRA_DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@contextlib.contextmanager
def _running_app(app: FastAPI) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _request(
    base_url: str, method: str, path: str, *, principal: str, payload: Any = None
) -> tuple[int, bytes]:
    headers = {"X-Test-Principal": principal}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


_ISSUER = "https://issuer.example"


class _Fixture:
    def __init__(self, org_ids: dict[str, uuid.UUID]) -> None:
        self.principals: dict[str, AuthenticatedPrincipal] = {}
        self.memberships: dict[tuple[str, str, uuid.UUID], Role] = {}
        for label, org_id in org_ids.items():
            subject = f"user-{label}-admin"
            self.principals[label] = AuthenticatedPrincipal(issuer=_ISSUER, subject=subject)
            self.memberships[(_ISSUER, subject, org_id)] = Role.ORGANIZATION_ADMIN

    def principal_resolver(self, request: Any) -> AuthenticatedPrincipal | None:
        return self.principals.get(request.headers.get("x-test-principal", ""))

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return self.memberships.get((issuer, subject, organization_id))


def _project(org_id: uuid.UUID, ws_id: uuid.UUID, name: str) -> Project:
    return Project(
        organization_id=org_id,
        workspace_id=ws_id,
        name=name,
        project_type="agentic_product",
        status="active",
        security_profile="standard",
        row_version=1,
        created_by="seed",
    )


def _seed_project_rows(
    session: Session,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    name: str,
    *,
    locked: bool,
    version: int = 1,
) -> tuple[uuid.UUID, uuid.UUID]:
    """(snapshot id, manifest id) of one project: a connection, its snapshot, a manifest.
    The connection id is recorded in `CONNECTIONS[name]`."""
    conn = TargetApplicationConnection(
        organization_id=org_id,
        project_id=project_id,
        connector_type="local_repository",
        display_name=name,
        repository_identity=f"acme/{name}",
        access_mode="read_only",
        connection_status="active",
        last_validated_at=datetime.now(UTC),
        created_by="seed",
    )
    session.add(conn)
    session.flush()
    CONNECTIONS[name] = conn.id
    snap = TargetSourceSnapshot(
        organization_id=org_id,
        target_application_connection_id=conn.id,
        commit_sha="a" * 40,
        tree_hash="b" * 40,
        capture_method="local_git_commit",
        analysis_status="not_analyzed",
    )
    session.add(snap)
    session.flush()
    manifest = AgentManifest(
        organization_id=org_id,
        project_id=project_id,
        target_source_snapshot_id=snap.id,
        version=version,
        status="locked" if locked else "draft",
        manifest_sha256=("c" * 64) if locked else None,
        approved_by="seed-approver" if locked else None,
        approved_at=datetime.now(UTC) if locked else None,
        created_by="seed",
    )
    session.add(manifest)
    session.flush()
    return snap.id, manifest.id


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    migrated = _run_migration(migration_url)
    check(
        f"alembic upgrade head (exit {migrated.returncode}): {migrated.stderr[-400:]}",
        migrated.returncode == 0,
    )
    if FAILURES:
        _finish()
    owner_engine = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    check(
        "the routers' sessions use the restricted sovra_app role",
        app_engine.url.username == APP_ROLE_NAME,
    )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner_engine) as session:
        org1 = Organization(name="Acme F2", slug=f"acme-f2-{suffix}")
        org2 = Organization(name="Globex F2", slug=f"globex-f2-{suffix}")
        session.add_all([org1, org2])
        session.flush()
        ws1 = Workspace(organization_id=org1.id, name="Main", slug="main")
        ws2 = Workspace(organization_id=org2.id, name="Main", slug="main")
        session.add_all([ws1, ws2])
        session.flush()
        project_a = _project(org1.id, ws1.id, "project-a")
        project_b = _project(org1.id, ws1.id, "project-b")  # same organization, other project
        project_g = _project(org2.id, ws2.id, "project-g")
        session.add_all([project_a, project_b, project_g])
        session.flush()
        snap_a, manifest_a = _seed_project_rows(session, org1.id, project_a.id, "a", locked=True)
        # Project B's manifest is a DRAFT: before the fix the not-locked check could never be
        # reached by it, and after the fix it must be refused as not found before that check.
        snap_b, manifest_b = _seed_project_rows(session, org1.id, project_b.id, "b", locked=False)
        _snap_b2, manifest_b2 = _seed_project_rows(
            session, org1.id, project_b.id, "b2", locked=True, version=2
        )
        snap_g, manifest_g = _seed_project_rows(session, org2.id, project_g.id, "g", locked=True)
        gateways: dict[str, uuid.UUID] = {}
        artifacts: dict[str, uuid.UUID] = {}
        for label, org_id in (("org1", org1.id), ("org2", org2.id)):
            gateways[label], artifacts[label] = uuid.uuid4(), uuid.uuid4()
            session.execute(
                text(
                    "INSERT INTO litellm_connections (id, organization_id, name, base_url, "
                    "secret_ref) VALUES (:id, :org, :name, 'https://litellm.invalid', "
                    "'vault://sovra/f2')"
                ),
                {"id": gateways[label], "org": org_id, "name": f"gw-{label}"},
            )
            session.execute(
                text(
                    "INSERT INTO trainable_artifacts (id, organization_id, display_name, "
                    "source_type, source_uri, model_family, base_model_revision, license_id) "
                    "VALUES (:id, :org, :name, 'huggingface', :uri, 'llama', 'r1', 'apache-2.0')"
                ),
                {
                    "id": artifacts[label],
                    "org": org_id,
                    "name": f"art-{label}",
                    "uri": f"hf://{label}",
                },
            )
        session.commit()
        org1_id, org2_id, ws1_id = org1.id, org2.id, ws1.id
        pa, pb = project_a.id, project_b.id

    fixture = _Fixture({"org1": org1_id, "org2": org2_id})
    session_factory = sessionmaker(bind=app_engine)
    app = FastAPI()

    # The GitHub boundary is replaced by counting stand-ins at the two crud call sites (no
    # network in this job); a refused reference must never reach them.
    def resolve_stand_in(**kwargs: Any) -> GitHubResolvedRef:
        GITHUB_CALLS["resolve-ref"] += 1
        if kwargs["ref"] == "rate-limited":
            raise GitHubRateLimitExceededError("stand-in: rate limited")
        return GitHubResolvedRef(ref=kwargs["ref"], resolved_commit_sha="e" * 40)

    def capture_stand_in(**kwargs: Any) -> Any:
        GITHUB_CALLS["source-snapshot"] += 1
        raise GitHubRateLimitExceededError("stand-in: rate limited")

    branch_ref_crud.resolve_ref_to_commit = resolve_stand_in
    source_snapshot_crud.capture_github_source_snapshot = capture_stand_in

    def discovery_stand_in(**_kwargs: Any) -> ModelDiscoveryResult:
        DISCOVERY_CALLS[0] += 1
        return ModelDiscoveryResult(
            state=DiscoveryState.TIMEOUT,
            models=(),
            model_count=None,
            content_hash=None,
            detail="stand-in: gateway timed out",
            checked_at=datetime.now(UTC),
        )

    app_mapping = build_model_catalog_mapping_router(
        session_factory,
        principal_resolver=fixture.principal_resolver,
        role_lookup=fixture.role_lookup,
        secret_manager_config_factory=lambda: None,
        discovery_function=discovery_stand_in,
    )
    for build in (
        build_project_router,
        build_evaluation_suite_router,
        build_agent_manifest_router,
        build_github_branch_ref_router,
        build_github_source_snapshot_router,
    ):
        app.include_router(
            build(
                session_factory,
                principal_resolver=fixture.principal_resolver,
                role_lookup=fixture.role_lookup,
            )
        )
    app.include_router(app_mapping)

    def counts() -> tuple[int, int, int, int]:
        with Session(owner_engine) as session:
            return (
                session.scalar(select(func.count()).select_from(EvaluationSuite)) or 0,
                session.scalar(select(func.count()).select_from(AgentManifest)) or 0,
                session.scalar(select(func.count()).select_from(Project)) or 0,
                session.scalar(select(func.count()).select_from(AuditEvent)) or 0,
            )

    root = f"/api/v1/organizations/{org1_id}/projects"
    suite_body = {"purpose": "development", "name": "f2-suite", "grading_logic_version": 1}
    references: list[tuple[str, str, str, dict[str, Any], dict[str, Any]]] = [
        # (label, path, body field, {class: value}, extra body)
        (
            "POST evaluation-suites agent_manifest_id",
            f"{root}/{pa}/evaluation-suites",
            "agent_manifest_id",
            {
                "other project (draft)": manifest_b,
                "other project (locked)": manifest_b2,
                "other organization": manifest_g,
            },
            suite_body,
        ),
        (
            "POST manifests target_source_snapshot_id",
            f"{root}/{pa}/manifests",
            "target_source_snapshot_id",
            {"other project": snap_b, "other organization": snap_g},
            {},
        ),
    ]
    with _running_app(app) as url:
        for label, path, field, foreign, extra in references:
            before = counts()
            missing = _request(
                url, "POST", path, principal="org1", payload={**extra, field: str(uuid.uuid4())}
            )
            check(
                f"{label}: a never-issued id -> 404 not_found (got {missing[0]} {missing[1]!r})",
                missing[0] == 404 and json.loads(missing[1]) == {"detail": "not_found"},
            )
            for which, value in foreign.items():
                got = _request(
                    url, "POST", path, principal="org1", payload={**extra, field: str(value)}
                )
                check(
                    f"{label}: {which} -> the same bytes as a never-issued id "
                    f"(got {got[0]} {got[1][:120]!r})",
                    got == missing,
                )
            check(f"{label}: nothing was written for the refused references", counts() == before)

        # Body references that used to be resolved only AFTER the GitHub call.
        github_cases: list[tuple[str, str, str, dict[str, Any], dict[str, Any], str]] = [
            (
                "POST github-resolve-ref target_application_connection_id",
                f"{root}/{pa}/target-connections/github-resolve-ref",
                "target_application_connection_id",
                {"other project": CONNECTIONS["b"], "other organization": CONNECTIONS["g"]},
                {"credential": "stand-in-token", "repository_identity": "acme/a", "ref": "main"},
                "resolve-ref",
            ),
            (
                "POST github-source-snapshot supersedes_snapshot_id",
                f"{root}/{pa}/target-connections/{CONNECTIONS['a']}/github-source-snapshot",
                "supersedes_snapshot_id",
                {"other project": snap_b, "other organization": snap_g},
                {"credential": "stand-in-token", "repository_identity": "acme/a", "ref": "main"},
                "source-snapshot",
            ),
        ]
        for label, path, field, foreign, extra, boundary in github_cases:
            before, calls = counts(), GITHUB_CALLS[boundary]
            missing = _request(
                url, "POST", path, principal="org1", payload={**extra, field: str(uuid.uuid4())}
            )
            check(
                f"{label}: a never-issued id -> 404 not_found (got {missing[0]} {missing[1]!r})",
                missing[0] == 404 and json.loads(missing[1]) == {"detail": "not_found"},
            )
            for which, value in foreign.items():
                got = _request(
                    url, "POST", path, principal="org1", payload={**extra, field: str(value)}
                )
                check(
                    f"{label}: {which} -> the same bytes as a never-issued id "
                    f"(got {got[0]} {got[1][:120]!r})",
                    got == missing,
                )
            check(
                f"{label}: no refused reference reached GitHub "
                f"({GITHUB_CALLS[boundary] - calls} calls)",
                GITHUB_CALLS[boundary] == calls,
            )
            check(f"{label}: nothing was written for the refused references", counts() == before)
        own_refs = {
            "resolve-ref": (CONNECTIONS["a"], 200),
            "source-snapshot": (snap_a, 429),
        }
        for label, path, field, _foreign, extra, boundary in github_cases:
            value, expected = own_refs[boundary]
            calls = GITHUB_CALLS[boundary]
            status, body = _request(
                url, "POST", path, principal="org1", payload={**extra, field: str(value)}
            )
            check(
                f"{label}: the own reference reaches GitHub once and answers {expected} "
                f"(got {status} {body[:100]!r}, {GITHUB_CALLS[boundary] - calls} calls)",
                status == expected and GITHUB_CALLS[boundary] == calls + 1,
            )

        # The training-artifact mapping resolves its body artifact before the gateway discovery.
        mapping_path = (
            f"/api/v1/organizations/{org1_id}/connections/litellm/{gateways['org1']}"
            "/models/gpt-f2/training-artifact"
        )
        before, calls = counts(), DISCOVERY_CALLS[0]
        missing = _request(
            url,
            "POST",
            mapping_path,
            principal="org1",
            payload={"trainable_artifact_id": str(uuid.uuid4())},
        )
        foreign_artifact = _request(
            url,
            "POST",
            mapping_path,
            principal="org1",
            payload={"trainable_artifact_id": str(artifacts["org2"])},
        )
        check(
            f"training-artifact: a never-issued artifact -> 404 not_found (got {missing[0]})",
            missing[0] == 404 and json.loads(missing[1]) == {"detail": "not_found"},
        )
        check(
            "training-artifact: another organization's artifact -> the same bytes "
            f"(got {foreign_artifact[0]} {foreign_artifact[1][:80]!r})",
            foreign_artifact == missing,
        )
        check(
            f"training-artifact: no refused artifact reached the gateway "
            f"({DISCOVERY_CALLS[0] - calls} discovery calls)",
            DISCOVERY_CALLS[0] == calls,
        )
        check("training-artifact: nothing written for the refused artifacts", counts() == before)
        for payload, label in (
            ({"trainable_artifact_id": str(artifacts["org1"])}, "the own artifact"),
            ({"trainable_artifact_id": None}, "an unmap (no artifact)"),
        ):
            calls = DISCOVERY_CALLS[0]
            status, body = _request(url, "POST", mapping_path, principal="org1", payload=payload)
            check(
                f"training-artifact: {label} reaches the gateway once -> 503 gateway_unavailable "
                f"(got {status} {body[:80]!r}, {DISCOVERY_CALLS[0] - calls} calls)",
                status == 503 and DISCOVERY_CALLS[0] == calls + 1,
            )

        # An own reference whose GitHub call fails keeps its typed outcome and denial audit.
        before, calls = counts(), GITHUB_CALLS["resolve-ref"]
        status, body = _request(
            url,
            "POST",
            f"{root}/{pa}/target-connections/github-resolve-ref",
            principal="org1",
            payload={
                "credential": "stand-in-token",
                "repository_identity": "acme/a",
                "ref": "rate-limited",
                "target_application_connection_id": str(CONNECTIONS["a"]),
            },
        )
        after = counts()
        check(
            f"own connection + a GitHub failure -> 429, one call, one denial audit row "
            f"(got {status} {body[:80]!r})",
            status == 429
            and GITHUB_CALLS["resolve-ref"] == calls + 1
            and after[3] == before[3] + 1,
        )

        # The own references still work.
        status, body = _request(
            url,
            "POST",
            f"{root}/{pa}/evaluation-suites",
            principal="org1",
            payload={**suite_body, "agent_manifest_id": str(manifest_a)},
        )
        check(f"own locked manifest -> 201 suite (got {status} {body[:120]!r})", status == 201)
        status, body = _request(
            url,
            "POST",
            f"{root}/{pb}/evaluation-suites",
            principal="org1",
            payload={**suite_body, "agent_manifest_id": str(manifest_b)},
        )
        check(
            f"project B's own DRAFT manifest under B is still the typed 409 not-locked "
            f"(got {status} {body[:120]!r})",
            status == 409 and b"locked" in body,
        )
        status, body = _request(
            url,
            "POST",
            f"{root}/{pa}/manifests",
            principal="org1",
            payload={"target_source_snapshot_id": str(snap_a)},
        )
        check(f"own snapshot -> 201 manifest (got {status} {body[:120]!r})", status == 201)

        # The routes' existing 400 mappings are unchanged by the new exception handling.
        status, body = _request(
            url,
            "POST",
            f"{root}/{pa}/manifests",
            principal="org1",
            payload={"target_source_snapshot_id": str(snap_a), "agent_name": "x" * 201},
        )
        check(f"an over-long agent_name is still a 400 (got {status} {body[:80]!r})", status == 400)
        status, body = _request(url, "GET", f"{root}/{pa}", principal="org1")
        version_a = json.loads(body)["row_version"] if status == 200 else 0
        status, body = _request(
            url,
            "PATCH",
            f"{root}/{pa}",
            principal="org1",
            payload={"security_profile": "not-a-profile", "expected_row_version": version_a},
        )
        check(f"an invalid PATCH value is still a 400 (got {status} {body[:80]!r})", status == 400)

        # Duplicate project names: a typed 409, nothing written, no constraint name leaked.
        before = counts()
        status, body = _request(
            url,
            "POST",
            root,
            principal="org1",
            payload={
                "workspace_id": str(ws1_id),
                "name": "project-a",
                "project_type": "generic_model_tuning",
            },
        )
        check(
            f"POST a duplicate project name -> 409 project_name_conflict (got {status} {body!r})",
            status == 409 and json.loads(body) == {"detail": "project_name_conflict"},
        )
        check("the duplicate POST wrote nothing (no project, no audit)", counts() == before)
        status, body = _request(url, "GET", f"{root}/{pb}", principal="org1")
        version = json.loads(body)["row_version"] if status == 200 else 0
        status, body = _request(
            url,
            "PATCH",
            f"{root}/{pb}",
            principal="org1",
            payload={"name": "project-a", "expected_row_version": version},
        )
        check(
            f"PATCH a project to a taken name -> 409 project_name_conflict (got {status} {body!r})",
            status == 409 and json.loads(body) == {"detail": "project_name_conflict"},
        )
        check("the refused rename wrote nothing", counts() == before)
        status, body = _request(
            url,
            "POST",
            root,
            principal="org1",
            payload={
                "workspace_id": str(ws1_id),
                "name": "project-new",
                "project_type": "generic_model_tuning",
            },
        )
        check(f"a fresh name still creates (got {status} {body[:80]!r})", status == 201)

    _finish()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} cross-project references: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} cross-project references: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
