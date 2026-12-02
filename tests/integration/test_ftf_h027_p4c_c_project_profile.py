#!/usr/bin/env python3
"""FTF-H027-P4c-C integration -- the GitHub CRUD layer reads each project's own security profile.

Against a real Postgres (migrations applied, the restricted `sovra_app` role, FORCE row-level
security) and a local stand-in GitHub API, the live CRUD entry points behind the mounted GitHub
routes -- repository listing, branch listing, ref resolution and source capture -- each pass the
project's own `security_profile` to their resolver:

  standard project      the stand-in is reached, exactly as before;
  zero_egress project   `GitHubDestinationRefusedError` before any request (no boundary declares
                        the stand-in), and the denied attempt's audit row names the refusal.

Needs SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD, as the FTF-04A03 job sets
them. Run: uv run python3 tests/integration/test_ftf_h027_p4c_c_project_profile.py
"""

from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.target_connectors.github_branch_ref_crud as github_branch_ref_crud  # noqa: E402
import app.target_connectors.github_repository_listing_crud as github_repository_listing_crud  # noqa: E402
import app.target_connectors.github_source_snapshot_crud as github_source_snapshot_crud  # noqa: E402
from app.auth.organization_workspace_schema import (  # noqa: E402
    Organization,
    Workspace,
    set_tenant_context,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.github_app_token_read_only_secret_integration import (  # noqa: E402
    GitHubDestinationRefusedError,
)
from app.target_connectors.target_application_connection_schema import (  # noqa: E402
    TargetApplicationConnection,
)

APP_ROLE_NAME = "sovra_app"
FAILURES: list[str] = []
SHA = "a" * 40


def check(cid: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


class _State:
    requests = 0


def _stand_in() -> tuple[int, _State]:
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state.requests += 1
            path = self.path.split("?", 1)[0]
            if path.startswith("/installation/repositories"):
                body: object = {"total_count": 0, "repositories": []}
            elif path.endswith("/branches"):
                body = [{"name": "main", "commit": {"sha": SHA}}]
            elif "/git/commits/" in path:
                body = {"sha": SHA, "tree": {"sha": SHA}}
            elif "/git/trees/" in path:
                body = {"sha": SHA, "truncated": False, "tree": []}
            else:
                body = {"sha": SHA}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _seed(owner: Any, profile: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    with Session(owner) as session:
        set_tenant_context(session, org_id)
        session.add(Organization(id=org_id, name=f"P4cC {profile}", slug=f"p4cc-{org_id.hex[:8]}"))
        session.flush()
        workspace = Workspace(organization_id=org_id, name="Main", slug="main")
        session.add(workspace)
        session.flush()
        project = Project(
            organization_id=org_id,
            workspace_id=workspace.id,
            name=f"p4cc-{profile}",
            project_type="agentic_product",
            status="active",
            security_profile=profile,
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.flush()
        project_id = project.id
        connection = TargetApplicationConnection(
            organization_id=org_id,
            project_id=project_id,
            connector_type="github",
            display_name="p4cc-connection",
            repository_identity="o/r",
            default_branch="main",
            selected_branch=None,
            access_mode="read_only",
            connection_status="active",
            created_by="seed",
        )
        session.add(connection)
        session.flush()
        connection_id = connection.id
        session.commit()
    return org_id, project_id, connection_id


def main() -> int:
    migration_url = os.environ.get("SOVRA_DATABASE_URL")
    app_password = os.environ.get("SOVRA_APP_DB_PASSWORD")
    if not migration_url or not app_password:
        print("SOVRA_DATABASE_URL and SOVRA_APP_DB_PASSWORD are required")
        return 1
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env={**os.environ},
    )
    check("FTF-H027-P4C-C-WIRING", "alembic upgrade head", migrated.returncode == 0)
    if migrated.returncode != 0:
        print(migrated.stderr[-2000:])
        return 1

    port, state = _stand_in()
    base = f"http://127.0.0.1:{port}"
    policy = ConnectionPolicy(
        name="p4cc-integration",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({port}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(_app_role_url(migration_url, app_password)))
    actor = github_repository_listing_crud.ActorInfo(
        actor_type="user", actor_id="u-1", request_id="r-1"
    )
    branch_actor = github_branch_ref_crud.ActorInfo(
        actor_type="user", actor_id="u-1", request_id="r-1"
    )
    common: dict[str, Any] = {"credential": "ghs_test", "base_url": base, "policy": policy}

    snapshot_actor = github_source_snapshot_crud.ActorInfo(
        actor_type="user", actor_id="u-1", request_id="r-1"
    )
    Entry = Callable[[Session, TenantContext, uuid.UUID, uuid.UUID], Any]

    def listing(s: Session, c: TenantContext, p: uuid.UUID, _k: uuid.UUID) -> Any:
        return github_repository_listing_crud.list_project_accessible_github_repositories(
            s, c, p, page=1, per_page=30, actor=actor, **common
        )

    def branch_list(s: Session, c: TenantContext, p: uuid.UUID, _k: uuid.UUID) -> Any:
        return github_branch_ref_crud.list_project_github_branches(
            s, c, p, repository_identity="o/r", page=1, per_page=30, actor=branch_actor, **common
        )

    def ref(s: Session, c: TenantContext, p: uuid.UUID, k: uuid.UUID) -> Any:
        return github_branch_ref_crud.resolve_project_github_ref(
            s, c, p, k, repository_identity="o/r", ref="main", actor=branch_actor, **common
        )

    def capture(s: Session, c: TenantContext, p: uuid.UUID, k: uuid.UUID) -> Any:
        return github_source_snapshot_crud.capture_and_create_github_source_snapshot(
            s, c, p, k, repository_identity="o/r", ref="main", actor=snapshot_actor, **common
        )

    entries: list[tuple[str, Entry]] = [
        ("repository listing", listing),
        ("branch listing", branch_list),
        ("ref resolution", ref),
        ("source capture", capture),
    ]
    for profile, refused in (("standard", False), ("zero_egress", True)):
        org_id, project_id, connection_id = _seed(owner, profile)
        context = TenantContext(organization_id=org_id)
        for label, call in entries:
            before = state.requests
            try:
                with tenant_scoped_session_for(factory, context) as session:
                    outcome: object = call(session, context, project_id, connection_id)
            except Exception as exc:  # noqa: BLE001 -- the outcome under test
                outcome = exc
            reached = state.requests - before
            if refused:
                check(
                    "FTF-H027-P4C-C-WIRING",
                    f"{profile} project, {label}: refused before any request ({outcome!r})",
                    type(outcome) is GitHubDestinationRefusedError and reached == 0,
                )
            else:
                check(
                    "FTF-H027-P4C-C-WIRING",
                    f"{profile} project, {label}: the stand-in is reached ({outcome!r})",
                    not isinstance(outcome, Exception) and reached >= 1,
                )
        if refused:
            with Session(owner) as session:
                set_tenant_context(session, org_id)
                reasons = [
                    row[0]
                    for row in session.execute(
                        text(
                            "SELECT details_json FROM audit_events WHERE resource_id = :rid "
                            "ORDER BY created_at"
                        ),
                        {"rid": str(project_id)},
                    ).all()
                ]
            check(
                "FTF-H027-P4C-C-WIRING",
                f"each refused attempt is audited with the refusal as its reason ({reasons})",
                len(reasons) == len(entries)
                and all(
                    (r if isinstance(r, dict) else json.loads(r)).get("reason")
                    == "GitHubDestinationRefusedError"
                    for r in reasons
                ),
            )
    if FAILURES:
        print(f"FTF-H027-P4c-C project-profile integration: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-C project-profile integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
