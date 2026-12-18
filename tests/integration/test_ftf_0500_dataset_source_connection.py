#!/usr/bin/env python3
"""FTF-0500 -- real Postgres + real OpenBao DatasetSourceConnection proof.

Proves this task's own acceptance clause 2 ("Create purpose-scoped source
grants and authorization before import; link every dataset to approved
source") and negative_acceptance ("Source allowed only evaluation cannot
be trained; grant revocation propagates to future derivative use")
against a real, live PostgreSQL server and a real, live OpenBao server --
never a mocked connection, an in-memory SQLite stand-in, or a fake secret
backend. `tests/tasks/test_ftf_0500.py` already proves every validator/
authorization rule against pure in-memory objects; this file exists to
prove the real database's own row-level security and the real OpenBao
backend actually behave the way that no-DB suite was built to model.

Two real organizations (org1/org2), each with a real workspace and
project, are seeded as the migration-owner role; every request below runs
through a real uvicorn server, with the router's own database session
bound to the real, distinct, least-privileged `sovra_app` role (never the
migration-owner role -- confirmed directly below), exactly like
`tests/integration/test_ftf_0404_tool_schema_crud.py` already established
for a different project-scoped resource. `packages/litellm_client/
secret_manager_integration.py` (FTF-0202) is wired in for real -- a
credential/connection_config value supplied at connection-creation time is
proven to reach a real OpenBao KV v2 path, resolved back directly against
that same live server, never merely asserted from this task's own claim.

FTF-H012-F2, on the same real services: create with OpenBao unreachable (nothing listens at the
configured address) and with OpenBao refusing the Factory's token (a real read-only policy, 403)
answers 503 `secret_manager_unavailable`; a create whose real row insert fails after both secrets
reached the real OpenBao (a taken display name) leaves no secret path behind; no row in any case.
FTF-H012-F3: that taken display name answers 409 `display_name_taken`, as target create does.
FTF-H012-F4: renaming another source to a taken display name answers the same 409, unchanged.

Requires a real Postgres reachable at `SOVRA_DATABASE_URL` (the migration
owner role) plus `SOVRA_APP_DB_PASSWORD`, and a `bao` (or `vault`-API-
compatible) binary on `PATH` (or `SOVRA_BAO_BINARY` pointing at one
directly) -- matching every prior integration test's own environment
contract exactly. This repo's interactive dev sandbox has no container-
registry egress (same finding as every prior integration-tested task) --
this evidence was instead produced locally against a directly-installed
PostgreSQL 16 cluster and a real OpenBao server built from source, and is
wired into CI's dedicated `dataset-source-connection-integration` job (a
GitHub Actions `services: postgres` container plus a freshly-built
OpenBao binary on the hosted runner's own real network).

Run directly (against an already-migrated or unmigrated database; this
script runs the migration itself):
    SOVRA_DATABASE_URL=postgresql+psycopg://<migration-role>@host/db \\
    SOVRA_APP_DB_PASSWORD=<app-role-password> \\
    SOVRA_BAO_BINARY=/path/to/bao \\
    python3 tests/integration/test_ftf_0500_dataset_source_connection.py
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.litellm_client import secret_manager_integration as smi  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import (  # noqa: E402
    APP_ROLE_NAME,
    Organization,
    Workspace,
)
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.projects.project_schema import Project  # noqa: E402

FAILURES: list[str] = []


# FTF-H012-P5-F1: an s3 config valid for its type (endpoint, region, bucket, prefix).
VALID_S3_CONFIG = {
    "endpoint": "https://s3.customer.example",
    "region": "us-east-1",
    "bucket": "sovra-datasets",
    "prefix": "train/",
}


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- this task's real "
            "schema/API evidence requires a live Postgres (migration owner "
            "connection). Not silently skipped: see this file's own "
            "docstring for how to run it locally or in CI.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _resolve_bao_binary() -> str:
    explicit = os.environ.get("SOVRA_BAO_BINARY")
    if explicit:
        return explicit
    found = shutil.which("bao")
    if found:
        return found
    print(
        "BLOCKED_EXTERNAL: no 'bao' binary on PATH and SOVRA_BAO_BINARY is "
        "not set -- cannot run the real OpenBao integration proof.",
        file=sys.stderr,
    )
    sys.exit(1)


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _run_migration(database_url: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["SOVRA_DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextlib.contextmanager
def _running_app(app: FastAPI) -> Iterator[str]:
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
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


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body)


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    principal: str | None = None,
    payload: dict[str, object] | None = None,
) -> _Response:
    headers: dict[str, str] = {}
    if principal is not None:
        headers["X-Test-Principal"] = principal
    body_bytes: bytes | None = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10)
    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        return _Response(status=response.status, body=raw)
    finally:
        conn.close()


# -- Real OpenBao dev server, spawned/torn down exactly like
# tests/integration/test_ftf_0202_secret_manager.py's own established
# pattern -----------------------------------------------------------------

BAO_ADDRESS = "http://127.0.0.1:18500"
BAO_ROOT_TOKEN = f"sovra-ci-test-{uuid.uuid4().hex}"


def _bao(method: str, path: str, token: str, body: dict[str, object] | None = None) -> Any:
    """One request to the real OpenBao dev server; None for a 404 (an absent path)."""
    request = urllib.request.Request(
        f"{BAO_ADDRESS}{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"X-Vault-Token": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 -- loopback
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    return json.loads(raw) if raw else {}


def _stored_connection_paths(org_id: uuid.UUID) -> set[str]:
    """FTF-H012-F2: every connection path the real OpenBao holds for an organization
    (`secret/metadata/dataset-sources/<org>/`, listed with the root token)."""
    listed = _bao("LIST", f"/v1/secret/metadata/dataset-sources/{org_id}/", BAO_ROOT_TOKEN)
    return set(listed["data"]["keys"]) if listed else set()


def _wait_for_bao_health(timeout_seconds: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(  # noqa: S310
                f"{BAO_ADDRESS}/v1/sys/health", timeout=1.0
            ) as response:
                if response.status in (200, 429, 472, 473, 501, 503):
                    return
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        time.sleep(0.2)
    raise RuntimeError(f"OpenBao dev server never became healthy: {last_error}")


# -- Fixture: two organizations (each with a workspace + project), one
# ml_engineer and one viewer per organization --------------------------------

_ISSUER = "https://issuer.example"


class _Fixture:
    def __init__(self, org_ids: dict[str, uuid.UUID]) -> None:
        self.org_ids = org_ids
        self.principals: dict[tuple[str, Role], AuthenticatedPrincipal] = {}
        self.memberships: dict[tuple[str, str, uuid.UUID], Role] = {}
        for label, org_id in org_ids.items():
            for role in (Role.ML_ENGINEER, Role.VIEWER):
                subject = f"user-{label}-{role.value}"
                principal = AuthenticatedPrincipal(issuer=_ISSUER, subject=subject)
                self.principals[(label, role)] = principal
                self.memberships[(_ISSUER, subject, org_id)] = role

    def header_for(self, label: str, role: Role) -> str:
        return f"{label}:{role.value}"

    def principal_resolver(self, request):
        header = request.headers.get("x-test-principal")
        if header is None:
            return None
        label, _, role_value = header.partition(":")
        try:
            role = Role(role_value)
        except ValueError:
            return None
        return self.principals.get((label, role))

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID):
        return self.memberships.get((issuer, subject, organization_id))


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = _resolve_bao_binary()

    migration_result = _run_migration(migration_url)
    check(
        "FTF-0500",
        f"alembic upgrade head runs cleanly (exit {migration_result.returncode})\n"
        f"stdout: {migration_result.stdout}\nstderr: {migration_result.stderr}",
        migration_result.returncode == 0,
    )
    if FAILURES:
        _finish()

    bao_process = subprocess.Popen(
        [
            bao_binary,
            "server",
            "-dev",
            f"-dev-listen-address={BAO_ADDRESS.removeprefix('http://')}",
            f"-dev-root-token-id={BAO_ROOT_TOKEN}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for_bao_health()
        _run_checks(migration_url, app_password)
    finally:
        bao_process.terminate()
        try:
            bao_process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover -- defensive cleanup only
            bao_process.kill()
            bao_process.wait(timeout=10)

    _finish()


def _finish() -> None:
    if FAILURES:
        print(f"FTF-0500 real DatasetSourceConnection proof: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-0500 real DatasetSourceConnection proof: all checks passed")
    sys.exit(0)


def _run_checks(migration_url: str, app_password: str) -> None:
    owner_engine = create_engine(migration_url)
    app_url = _app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)

    check(
        "FTF-0500",
        "the router's own database session is built from the restricted "
        "sovra_app role's connection URL, never the migration-owner role",
        app_engine.url.username == APP_ROLE_NAME
        and app_engine.url.username != owner_engine.url.username,
    )

    with Session(owner_engine) as session:
        org1 = Organization(name="Acme 0500", slug=f"acme-0500-{uuid.uuid4().hex[:8]}")
        org2 = Organization(name="Globex 0500", slug=f"globex-0500-{uuid.uuid4().hex[:8]}")
        session.add_all([org1, org2])
        session.flush()
        ws1 = Workspace(organization_id=org1.id, name="Acme Main", slug="main")
        ws2 = Workspace(organization_id=org2.id, name="Globex Main", slug="main")
        session.add_all([ws1, ws2])
        session.flush()
        project1 = Project(
            organization_id=org1.id,
            workspace_id=ws1.id,
            name="acme-project",
            project_type="generic_model_tuning",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        project2 = Project(
            organization_id=org2.id,
            workspace_id=ws2.id,
            name="globex-project",
            project_type="generic_model_tuning",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add_all([project1, project2])
        session.commit()
        org1_id, org2_id = org1.id, org2.id
        project1_id, project2_id = project1.id, project2.id

    fixture = _Fixture({"org1": org1_id, "org2": org2_id})
    session_factory = sessionmaker(bind=app_engine)
    bao_config = smi.OpenBaoConfig.from_env(
        {"SOVRA_OPENBAO_ADDR": BAO_ADDRESS, "SOVRA_OPENBAO_TOKEN": BAO_ROOT_TOKEN},
        require_tls=False,
    )
    app = FastAPI()
    app.include_router(
        build_dataset_source_connection_router(
            session_factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: bao_config,
        )
    )
    app_no_secret_manager = FastAPI()
    app_no_secret_manager.include_router(
        build_dataset_source_connection_router(
            session_factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: None,
        )
    )

    org1_mle = fixture.header_for("org1", Role.ML_ENGINEER)
    org1_viewer = fixture.header_for("org1", Role.VIEWER)
    org2_mle = fixture.header_for("org2", Role.ML_ENGINEER)

    def collection_path(org_id: uuid.UUID, project_id: uuid.UUID) -> str:
        return f"/api/v1/organizations/{org_id}/projects/{project_id}/dataset-sources"

    def item_path(org_id: uuid.UUID, project_id: uuid.UUID, connection_id: object) -> str:
        return f"{collection_path(org_id, project_id)}/{connection_id}"

    def authorize_path(org_id: uuid.UUID, project_id: uuid.UUID, connection_id: object) -> str:
        return f"{item_path(org_id, project_id, connection_id)}/authorize"

    with _running_app(app) as base_url:
        # -- Unauthenticated / role-boundary denial --
        r = _request(base_url, "GET", collection_path(org1_id, project1_id))
        check("FTF-0500", "an unauthenticated list request is denied (401)", r.status == 401)

        r = _request(base_url, "GET", collection_path(org1_id, project1_id), principal=org1_viewer)
        check(
            "FTF-0500",
            "a viewer (not in DATASET_SOURCE_ROLES; Section 45 names only "
            "ml_engineer for datasets) is denied even a read (403)",
            r.status == 403,
        )

        # -- project ownership: a project_id from a different organization
        # is refused identically to a missing one (404) --
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project2_id),
            principal=org1_mle,
            payload={
                "source_type": "upload",
                "display_name": "cross_org_project",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
            },
        )
        check(
            "FTF-0500",
            "creating a dataset source against a project_id belonging to a "
            "different organization is refused (404), identical to a missing "
            "project_id",
            r.status == 404,
        )

        # -- Real create WITH a real credential + connection_config --
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "s3",
                "display_name": "prod-support-bucket",
                "allowed_purposes": ["training", "validation"],
                "security_classification": "confidential",
                "credential": "AKIA-real-test-secret-value",
                # FTF-H012-P5-F1: a config valid for its type (the API checks it at create).
                "connection_config": VALID_S3_CONFIG,
            },
        )
        check("FTF-0500", "a real, valid connection create succeeds (201)", r.status == 201)
        connection = r.json() if r.status == 201 else {}
        connection_id = connection.get("id")
        check(
            "FTF-0500",
            "acceptance: the response discloses only whether a credential/config "
            "is set, never the real secret_ref or its value",
            "credential_secret_ref" not in connection
            and "connection_config_encrypted_ref" not in connection
            and connection.get("has_credential") is True
            and connection.get("has_connection_config") is True,
        )

        # -- Prove the credential genuinely reached the real OpenBao backend,
        # resolved directly against that same live server (not this task's
        # own claim alone) --
        real_ref = smi.build_secret_ref(
            mount="secret",
            path=f"dataset-sources/{org1_id}/{connection_id}",
            field="credential",
        )
        resolved_credential = smi.resolve_secret_ref(real_ref, config=bao_config)
        check(
            "FTF-0500",
            "the real credential value is genuinely retrievable from the real "
            "OpenBao server at the exact path this task's own code writes to",
            resolved_credential == "AKIA-real-test-secret-value",
        )
        config_ref = smi.build_secret_ref(
            mount="secret",
            path=f"dataset-sources/{org1_id}/{connection_id}",
            field="config_json",
        )
        resolved_config = json.loads(smi.resolve_secret_ref(config_ref, config=bao_config))
        check(
            "FTF-0500",
            "the real connection_config value is genuinely retrievable from "
            "the real OpenBao server too, co-located at the same path",
            resolved_config == VALID_S3_CONFIG,
        )

        # -- FTF-H012-P5-F1: a config that is not valid for its source type is refused at create
        # (422 source_config_invalid), and no row and no audit event exist for it afterwards --
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "s3",
                "display_name": "malformed-config",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "credential": "AKIA-real-test-secret-value",
                "connection_config": {"bucket": "sovra-datasets", "region": "us-east-1"},
            },
        )
        check(
            "FTF-H012-P5-F1",
            f"a malformed s3 config is refused at create, 422 source_config_invalid ({r.status})",
            r.status == 422 and r.json() == {"detail": "source_config_invalid"},
        )
        # Read as the app role inside org1's tenant context (row-level security applies), with
        # the valid connection created above as the control that the read sees org1's rows.
        with Session(app_engine) as session:
            session.execute(
                text("SELECT set_config('app.current_organization_id', :org_id, true)"),
                {"org_id": str(org1_id)},
            )
            counts: dict[str, int] = {
                str(name): int(n)
                for name, n in session.execute(
                    text(
                        "SELECT display_name, count(*) FROM dataset_source_connections "
                        "WHERE display_name IN ('malformed-config', 'prod-support-bucket') "
                        "GROUP BY display_name"
                    )
                ).all()
            }
        check(
            "FTF-H012-P5-F1",
            f"no row exists for the refused create; the control row is visible ({counts})",
            counts == {"prod-support-bucket": 1},
        )

        # -- Real duplicate display_name in the same project rejected by the
        # real database's own unique constraint --
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "upload",
                "display_name": "prod-support-bucket",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
            },
        )
        check(
            "FTF-0500",
            "a duplicate display_name within the same project is rejected by "
            "the real database's own unique constraint",
            r.status >= 400,
        )

        # -- cross-tenant IDOR: org2's ml_engineer cannot read org1's real
        # connection through org2's own URL, refused identically to missing --
        r = _request(
            base_url,
            "GET",
            item_path(org2_id, project2_id, connection_id),
            principal=org2_mle,
        )
        check(
            "FTF-0500",
            "a real cross-tenant read is refused (404), never leaking the row",
            r.status == 404,
        )

        # -- negative_acceptance 1: "Source allowed only evaluation cannot be
        # trained" -- create a second, narrowly-granted connection --
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "upload",
                "display_name": "eval-only-source",
                "allowed_purposes": ["held_out_evaluation"],
                "security_classification": "restricted",
            },
        )
        check("FTF-0500", "the eval-only connection create succeeds (201)", r.status == 201)
        eval_only_id = r.json().get("id") if r.status == 201 else None

        r = _request(
            base_url,
            "POST",
            authorize_path(org1_id, project1_id, eval_only_id),
            principal=org1_mle,
            payload={"purpose": "training"},
        )
        check(
            "FTF-0500",
            "negative_acceptance: authorizing 'training' against a source "
            "granted only held_out_evaluation is genuinely denied (403), "
            "against a real live database row",
            r.status == 403,
        )

        r = _request(
            base_url,
            "POST",
            authorize_path(org1_id, project1_id, eval_only_id),
            principal=org1_mle,
            payload={"purpose": "held_out_evaluation"},
        )
        check(
            "FTF-0500",
            "the same source genuinely authorizes the purpose it IS granted "
            "for (200, authorized: true)",
            r.status == 200 and r.json().get("authorized") is True,
        )

        # -- negative_acceptance 2: "grant revocation propagates to future
        # derivative use" -- authorize training on the first connection,
        # revoke it, then prove the SAME previously-authorized purpose is now
        # denied --
        r = _request(
            base_url,
            "POST",
            authorize_path(org1_id, project1_id, connection_id),
            principal=org1_mle,
            payload={"purpose": "training"},
        )
        check(
            "FTF-0500",
            "training is genuinely authorized while the connection is still " "active",
            r.status == 200,
        )

        r = _request(
            base_url, "DELETE", item_path(org1_id, project1_id, connection_id), principal=org1_mle
        )
        check("FTF-0500", "revoke succeeds (200)", r.status == 200)
        check(
            "FTF-0500",
            "the revoked connection's own connection_status is genuinely 'revoked'",
            r.json().get("connection_status") == "revoked",
        )

        r = _request(
            base_url,
            "POST",
            authorize_path(org1_id, project1_id, connection_id),
            principal=org1_mle,
            payload={"purpose": "training"},
        )
        check(
            "FTF-0500",
            "negative_acceptance: after revocation, the SAME previously-"
            "authorized purpose is now denied (403) -- revocation propagates "
            "to future derivative use, proven against a real live database "
            "row, not merely a pure in-memory object",
            r.status == 403,
        )

        r = _request(
            base_url,
            "PATCH",
            item_path(org1_id, project1_id, connection_id),
            principal=org1_mle,
            payload={"display_name": "should-be-refused"},
        )
        check(
            "FTF-0500",
            "editing an already-revoked connection is refused (409), a real " "database row",
            r.status == 409,
        )

        # -- revoke idempotency --
        r = _request(
            base_url, "DELETE", item_path(org1_id, project1_id, connection_id), principal=org1_mle
        )
        check(
            "FTF-0500",
            "repeating revoke on an already-revoked real row is idempotent (200)",
            r.status == 200,
        )

    # -- fail-closed: a credential supplied with no secret-manager backend
    # configured is refused (503), never stored in plaintext --
    with _running_app(app_no_secret_manager) as base_url:
        r = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "database",
                "display_name": "no-secret-manager-source",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "credential": "should-never-be-stored-in-plaintext",
            },
        )
        check(
            "FTF-0500",
            "a credential supplied with no secret-manager backend configured "
            "is refused (503), never silently stored in plaintext",
            r.status == 503,
        )
        with Session(owner_engine) as session:
            leaked = session.execute(
                text(
                    "select count(*) from dataset_source_connections "
                    "where display_name = 'no-secret-manager-source'"
                )
            ).scalar_one()
        check(
            "FTF-0500",
            "no row was created at all for the refused request -- never a "
            "dangling connection with no real credential behind its ref",
            leaked == 0,
        )

    # -- FTF-H012-F2: the secret manager down, refusing the token, or a create failing after its
    # secrets were written -- a typed 503 where the backend failed, and in every case no row and
    # no secret left in the real OpenBao --
    def router_with(config: smi.OpenBaoConfig) -> FastAPI:
        built = FastAPI()
        built.include_router(
            build_dataset_source_connection_router(
                session_factory,
                principal_resolver=fixture.principal_resolver,
                role_lookup=fixture.role_lookup,
                secret_manager_config_factory=lambda: config,
            )
        )
        return built

    def rows_named(name: str) -> int:
        with Session(owner_engine) as session:
            return session.execute(
                text("select count(*) from dataset_source_connections where display_name = :n"),
                {"n": name},
            ).scalar_one()

    def create(base: str, name: str) -> _Response:
        return _request(
            base,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "upload",
                "display_name": name,
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "credential": "h012-f2-credential",
                "connection_config": {"note": "h012-f2"},
            },
        )

    # a read-only token: it may read a path (the merge read) but never write one
    _bao(
        "PUT",
        "/v1/sys/policies/acl/h012-f2-read-only",
        BAO_ROOT_TOKEN,
        {"policy": 'path "secret/*" { capabilities = ["read", "list"] }'},
    )
    read_only = _bao(
        "POST",
        "/v1/auth/token/create",
        BAO_ROOT_TOKEN,
        {"policies": ["h012-f2-read-only"], "no_default_policy": True},
    )["auth"]["client_token"]
    down = smi.OpenBaoConfig(address=f"http://127.0.0.1:{free_port()}", token=BAO_ROOT_TOKEN)
    for label, config, name in (
        ("OpenBao unreachable (nothing listens at the configured address)", down, "h012-f2-down"),
        (
            "OpenBao refusing the Factory's token (403, a read-only policy)",
            smi.OpenBaoConfig(address=BAO_ADDRESS, token=read_only),
            "h012-f2-denied",
        ),
    ):
        before = _stored_connection_paths(org1_id)
        with _running_app(router_with(config)) as base_url:
            r = create(base_url, name)
        check(
            "FTF-H012-F2",
            f"{label}: create answers 503 secret_manager_unavailable ({r.status} {r.body[:120]!r})",
            r.status == 503 and json.loads(r.body) == {"detail": "secret_manager_unavailable"},
        )
        after = _stored_connection_paths(org1_id)
        check(
            "FTF-H012-F2",
            f"{label}: no row and no secret afterwards ({rows_named(name)} row(s), "
            f"new paths {sorted(after - before)})",
            rows_named(name) == 0 and after == before,
        )
    # both fields written to the real OpenBao, then the real row insert fails (the project's
    # display name is taken: the unique constraint): the create's own path is gone afterwards
    before = _stored_connection_paths(org1_id)
    with _running_app(router_with(bao_config)) as base_url:
        r = create(base_url, "prod-support-bucket")
    after = _stored_connection_paths(org1_id)
    check(
        "FTF-H012-F2",
        f"a create whose row insert fails after both secrets were written leaves no secret in "
        f"the real OpenBao ({r.status}, new paths {sorted(after - before)})",
        after == before and rows_named("prod-support-bucket") == 1,
    )
    check(
        "FTF-H012-F3",
        f"... and that taken display name answers 409 display_name_taken, as target create does "
        f"({r.status} {r.body[:80]!r})",
        r.status == 409 and json.loads(r.body) == {"detail": "display_name_taken"},
    )
    # FTF-H012-F4: renaming another source to that taken name is 409 too, and changes nothing
    with _running_app(router_with(bao_config)) as base_url:
        made = _request(
            base_url,
            "POST",
            collection_path(org1_id, project1_id),
            principal=org1_mle,
            payload={
                "source_type": "upload",
                "display_name": "h012-f4-other",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
            },
        )
        other_id = json.loads(made.body)["id"]
        r = _request(
            base_url,
            "PATCH",
            item_path(org1_id, project1_id, other_id),
            principal=org1_mle,
            payload={"display_name": "prod-support-bucket"},
        )
        kept = json.loads(
            _request(
                base_url, "GET", item_path(org1_id, project1_id, other_id), principal=org1_mle
            ).body
        )
    check(
        "FTF-H012-F4",
        f"a rename to a taken display name answers 409 display_name_taken and changes nothing "
        f"({made.status}; {r.status} {r.body[:80]!r}; kept {kept.get('display_name')!r})",
        made.status == 201
        and r.status == 409
        and json.loads(r.body) == {"detail": "display_name_taken"}
        and kept.get("display_name") == "h012-f4-other"
        and rows_named("prod-support-bucket") == 1,
    )
    # FTF-H012-F5 (wd5R's F4 advisory): the taken name together with other field changes is 409,
    # and the whole edit is rolled back -- none of the other fields changed either
    with _running_app(router_with(bao_config)) as base_url:
        r = _request(
            base_url,
            "PATCH",
            item_path(org1_id, project1_id, other_id),
            principal=org1_mle,
            payload={
                "display_name": "prod-support-bucket",
                "allowed_purposes": ["validation"],
                "security_classification": "restricted",
            },
        )
        kept = json.loads(
            _request(
                base_url, "GET", item_path(org1_id, project1_id, other_id), principal=org1_mle
            ).body
        )
    check(
        "FTF-H012-F5",
        f"a rename to a taken name with other changes is 409 and nothing changed ({r.status}; "
        f"{kept.get('display_name')!r} {kept.get('allowed_purposes')} "
        f"{kept.get('security_classification')!r})",
        r.status == 409
        and json.loads(r.body) == {"detail": "display_name_taken"}
        and (
            kept.get("display_name"),
            kept.get("allowed_purposes"),
            kept.get("security_classification"),
        )
        == ("h012-f4-other", ["training"], "internal"),
    )
    # FTF-H012-F6 (wd5R's F5-A1): a COMMIT that raises AFTER the real server committed (the
    # connection dropped on the way back) is ambiguous; the route asks a fresh session, finds the
    # row and keeps its secrets, so the committed connection stays usable (never dead refs)
    from sqlalchemy.exc import OperationalError as _Dropped

    dropped = {"once": True}

    class _CommitThenDrop(Session):
        def commit(self) -> None:
            super().commit()
            if dropped["once"]:
                dropped["once"] = False
                raise _Dropped("COMMIT", {}, Exception("connection lost after commit"))

    dropping = FastAPI()
    dropping.include_router(
        build_dataset_source_connection_router(
            sessionmaker(bind=app_engine, class_=_CommitThenDrop),
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: bao_config,
        )
    )
    before = _stored_connection_paths(org1_id)
    with _running_app(dropping) as base_url:
        r = create(base_url, "h012-f6-committed")
        listed = json.loads(
            _request(
                base_url, "GET", collection_path(org1_id, project1_id), principal=org1_mle
            ).body
        )
    after = _stored_connection_paths(org1_id)
    listed_committed = [c for c in listed if c.get("display_name") == "h012-f6-committed"]
    with Session(owner_engine) as session:
        ref = session.execute(
            text(
                "select credential_secret_ref from dataset_source_connections "
                "where display_name = 'h012-f6-committed'"
            )
        ).scalar_one_or_none()
    resolved = None if ref is None else smi.resolve_secret_ref(ref, config=bao_config)
    check(
        "FTF-H012-F6",
        f"a COMMIT that raised after committing: the answer is the error ({r.status}), the row "
        f"is there ({rows_named('h012-f6-committed')}), its secrets are kept "
        f"({sorted(after - before)}) and resolve ({resolved is not None}); listed "
        f"({len(listed_committed)})",
        r.status >= 500
        and not dropped["once"]
        and len(listed_committed) == 1
        and rows_named("h012-f6-committed") == 1
        and len(after - before) == 1
        and resolved == "h012-f2-credential",
    )
    # ... and a COMMIT that fails BEFORE the server committed (other connections exist in the
    # project): the fresh session reads no such row, so the create's own secrets are removed
    lost = {"once": True}

    class _CommitLost(Session):
        def commit(self) -> None:
            if lost["once"]:
                lost["once"] = False
                self.rollback()
                raise _Dropped("COMMIT", {}, Exception("connection lost before commit"))
            super().commit()

    losing = FastAPI()
    losing.include_router(
        build_dataset_source_connection_router(
            sessionmaker(bind=app_engine, class_=_CommitLost),
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: bao_config,
        )
    )
    before = _stored_connection_paths(org1_id)
    with _running_app(losing) as base_url:
        r = create(base_url, "h012-f6-not-committed")
    after = _stored_connection_paths(org1_id)
    check(
        "FTF-H012-F6",
        f"a COMMIT that failed before committing: the answer is the error ({r.status}), no row "
        f"({rows_named('h012-f6-not-committed')}) and no secret left ({sorted(after - before)}), "
        f"while other connections exist ({rows_named('prod-support-bucket')})",
        r.status >= 500
        and not lost["once"]
        and rows_named("h012-f6-not-committed") == 0
        and after == before
        and rows_named("prod-support-bucket") == 1,
    )
    # FTF-H012-F7 (pre-review finding): the transaction id read fails on the server (a query
    # cancel, a timeout). Under its savepoint only that read is undone: the create still commits
    # (201, the row there, its secrets resolve). Without it the whole transaction is aborted and
    # its COMMIT rolls back without raising: a 201 for a row never committed.
    failed_read = {"once": True}

    class _TxidReadFails(Session):
        def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            if failed_read["once"] and "txid_current" in str(statement):
                failed_read["once"] = False
                statement = text("SELECT 1 / 0")
            return super().execute(statement, *args, **kwargs)

    reading = FastAPI()
    reading.include_router(
        build_dataset_source_connection_router(
            sessionmaker(bind=app_engine, class_=_TxidReadFails),
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: bao_config,
        )
    )
    before = _stored_connection_paths(org1_id)
    with _running_app(reading) as base_url:
        r = create(base_url, "h012-f7-id-read-fails")
    after = _stored_connection_paths(org1_id)
    with Session(owner_engine) as session:
        ref = session.execute(
            text(
                "select credential_secret_ref from dataset_source_connections "
                "where display_name = 'h012-f7-id-read-fails'"
            )
        ).scalar_one_or_none()
    resolved = None if ref is None else smi.resolve_secret_ref(ref, config=bao_config)
    check(
        "FTF-H012-F7",
        f"dataset source, the transaction id read fails on the server: the create still commits "
        f"({r.status}, rows {rows_named('h012-f7-id-read-fails')}, secrets "
        f"{sorted(after - before)} resolve {resolved is not None})",
        r.status == 201
        and not failed_read["once"]
        and rows_named("h012-f7-id-read-fails") == 1
        and len(after - before) == 1
        and resolved == "h012-f2-credential",
    )

    # FTF-H012-F7 (pre-review round 2): the savepoint's own SAVEPOINT or RELEASE fails on the
    # server. That may leave the transaction aborted, so it is never absorbed: the create fails
    # visibly (an error, no row), never a 201 for a row its COMMIT silently rolled back.
    from sqlalchemy import event as _event

    for fails in ("SAVEPOINT", "RELEASE SAVEPOINT"):
        armed = {"once": True}
        hooked_engine = create_engine(app_engine.url.render_as_string(hide_password=False))

        def fail_once(
            _conn: Any,
            _cursor: Any,
            statement: str,
            parameters: Any,
            _context: Any,
            _many: bool,
            *,
            prefix: str = fails,
            flag: dict[str, bool] = armed,
        ) -> tuple[str, Any]:
            if flag["once"] and statement.startswith(prefix):
                flag["once"] = False
                return "SELECT 1 / 0", parameters
            return statement, parameters

        _event.listen(hooked_engine, "before_cursor_execute", fail_once, retval=True)
        hooked = FastAPI()
        hooked.include_router(
            build_dataset_source_connection_router(
                sessionmaker(bind=hooked_engine),
                principal_resolver=fixture.principal_resolver,
                role_lookup=fixture.role_lookup,
                secret_manager_config_factory=lambda: bao_config,
            )
        )
        name = f"h012-f7-{fails.lower().replace(' ', '-')}-fails"
        with _running_app(hooked) as base_url:
            r = create(base_url, name)
        hooked_engine.dispose()
        check(
            "FTF-H012-F7",
            f"dataset source, the {fails} around the id read fails on the server: the create "
            f"fails visibly ({r.status}), no row ({rows_named(name)})",
            r.status >= 500 and not armed["once"] and rows_named(name) == 0,
        )

    # FTF-H012-F7 (certifier advisory F6-A1): a COMMIT error while the server is still
    # committing. A real create holds its transaction open in a worker thread while the cleanup
    # asks a fresh session for that transaction's status (`pg_xact_status`). At that moment no
    # row is visible (F6's row lookup would have removed the secrets of a row about to appear);
    # the status reads `in progress` and is asked again: committed within the retries keeps the
    # secrets, still open after them keeps them (unknown), rolled back within them removes them.
    import queue

    from app.datasets.dataset_source_connection_crud import (
        ActorInfo,
        create_dataset_source_connection,
        created_connection_secrets,
        discard_connection_secrets,
    )
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for
    from app.db.transaction_outcome import IN_PROGRESS_RETRIES, IN_PROGRESS_WAIT_SECONDS

    tenant = TenantContext(organization_id=org1_id)
    app_sessions = sessionmaker(bind=app_engine)
    window = IN_PROGRESS_RETRIES * IN_PROGRESS_WAIT_SECONDS

    class _HeldRollback(Exception):
        pass

    def held_create(name: str, hold: float, finish: str) -> dict[str, Any]:
        snapshots: queue.Queue[Any] = queue.Queue()

        def run() -> None:
            try:
                with tenant_scoped_session_for(app_sessions, tenant) as session:
                    connection = create_dataset_source_connection(
                        session,
                        tenant,
                        project_id=project1_id,
                        source_type="upload",
                        display_name=name,
                        allowed_purposes=["training"],
                        security_classification="internal",
                        credential="h012-f7-credential",
                        connection_config={"note": "h012-f7"},
                        secret_manager_config=bao_config,
                        actor=ActorInfo("user", "h012-f7", uuid.uuid4().hex),
                    )
                    snapshots.put(created_connection_secrets(connection, session))
                    time.sleep(hold)
                    if finish == "rollback":
                        raise _HeldRollback
            except _HeldRollback:
                pass
            except BaseException as exc:  # noqa: BLE001 -- handed to the main thread
                snapshots.put(exc)

        before = _stored_connection_paths(org1_id)
        worker = threading.Thread(target=run)
        worker.start()
        held = snapshots.get(timeout=60)
        if isinstance(held, BaseException):
            raise held
        visible = rows_named(name)
        stored = _stored_connection_paths(org1_id) - before
        started = time.monotonic()
        discard_connection_secrets(
            bao_config,
            held,
            fresh_session=lambda: tenant_scoped_session_for(app_sessions, tenant),
        )
        took = time.monotonic() - started
        worker.join(timeout=60)
        return {
            "transaction_id": held.transaction_id,
            "visible_while_held": visible,
            "stored_while_held": len(stored),
            "took": round(took, 2),
            "rows": rows_named(name),
            "left": sorted(_stored_connection_paths(org1_id) - before),
        }

    for name, hold, finish, removed in (
        ("h012-f7-commit-in-window", window / 2, "commit", False),
        ("h012-f7-commit-after-window", window + 1.0, "commit", False),
        ("h012-f7-rollback-in-window", window / 2, "rollback", True),
    ):
        seen = held_create(name, hold, finish)
        check(
            "FTF-H012-F7",
            f"dataset source, a COMMIT still in progress when the cleanup asks ({finish} after "
            f"{hold:.1f} s, retries {window:.1f} s): no row visible then, asked again, secrets "
            f"{'removed' if removed else 'kept'} ({seen})",
            isinstance(seen["transaction_id"], int)
            and seen["visible_while_held"] == 0
            and seen["stored_while_held"] == 1
            and seen["took"] >= IN_PROGRESS_WAIT_SECONDS
            and seen["rows"] == (0 if finish == "rollback" else 1)
            and len(seen["left"]) == (0 if removed else 1),
        )

    # -- grant-surface: the restricted sovra_app role cannot DELETE a
    # dataset_source_connections row directly --
    with Session(app_engine) as session:
        set_tenant_context_sql = text(
            "SELECT set_config('app.current_organization_id', :org_id, true)"
        )
        session.execute(set_tenant_context_sql, {"org_id": str(org1_id)})
        try:
            session.execute(
                text("DELETE FROM dataset_source_connections WHERE id = :id"),
                {"id": connection_id},
            )
            session.commit()
            check(
                "FTF-0500",
                "negative_acceptance/grant-surface: the restricted sovra_app "
                "role cannot DELETE a dataset_source_connections row directly "
                "-- revoke is the only real transition, never row deletion",
                False,
            )
        except DBAPIError:
            session.rollback()
            check(
                "FTF-0500",
                "negative_acceptance/grant-surface: the restricted sovra_app "
                "role cannot DELETE a dataset_source_connections row directly "
                "-- revoke is the only real transition, never row deletion",
                True,
            )


if __name__ == "__main__":
    main()
