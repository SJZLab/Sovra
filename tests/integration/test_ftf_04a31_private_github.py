#!/usr/bin/env python3
"""FTF-04A31-P1 -- a real private GitHub repository through the Factory's own routes.

Control-plane slicing 2026-12-17, narrowed by the ruling of 2026-12-17T21:20Z (resolving the park
of FTF-04A31-P1). This proof drives the existing production routes against the real
https://api.github.com with a read-only GitHub App installation token, on a live PostgreSQL 16 as
the restricted `sovra_app` role and a live OpenBao:

  1. FTF-04A01: a GitHub target connection is created with the token; the connection stores an
     OpenBao secret reference (never the token), and the reference resolves to the token.
  2. FTF-04A03: the repository listing shows the repository with `private: true`. The same
     repository is invisible to an unauthenticated request (404), so it really is private.
  3. FTF-04A04: the ref resolves to the real commit, the same SHA an independent read of the commit
     returns, and the connection records the ref.
  4. FTF-04A05: the snapshot records that commit and its real tree hash (independently read).
  5. FTF-04A18: nothing is selected automatically: the snapshot has no candidates, and no
     selection is recorded for it.

The qualification harness refuses, before any route is called, to run on anything that would not
qualify private permissions (the packet's negative acceptance: no fabricated payload, no public
repository substitution):
  * a GitHub host other than https://api.github.com (`github_host_refused`); the routers run with
    their production defaults, never a base-URL or policy override;
  * a token with any permission other than `read` (`write_scoped_token_refused`): the token is
    minted here from the App's credentials asking for read-only permissions, and GitHub's own
    answer (the permissions it granted) is checked;
  * a repository the listing does not report as private (`public_repository_refused`).

Inputs (CI secrets; the run is BLOCKED_EXTERNAL, exit 2, without them):
  SOVRA_04A31_GITHUB_APP_ID, SOVRA_04A31_GITHUB_INSTALLATION_ID, SOVRA_04A31_GITHUB_PRIVATE_KEY
  (the App's PEM private key), SOVRA_04A31_GITHUB_REPOSITORY (owner/repo, private), and optionally
  SOVRA_04A31_GITHUB_REF (default: the repository's default branch).
  The listing route calls GitHub's `GET /installation/repositories`, which only an App installation
  token can call, so the credential is a GitHub App installation, not a personal access token.
Plus the live stores: SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, and an OpenBao
binary (SOVRA_BAO_BINARY or `bao` on PATH).

Not in P1 (ruling): the FTF-H007 analysis of the snapshot's code (FTF-04A31-P2, after a
GitHub-snapshot source acquisition path exists), and the listing, ref and snapshot routes reading
the connection's stored reference instead of taking the token per request (FTF-04A31-F1).

Run directly: python3 tests/integration/test_ftf_04a31_private_github.py [--inputs-only]
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import re
import secrets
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
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

# FTF-LOOP-F3-F1: CI selection (scripts/ci_policy.py reads dotted module names from the files a
# job runs). This suite reaches these through the routes it imports.
EXERCISES = (
    "apps.api.app.target_connectors.target_application_connection_routes",
    "apps.api.app.target_connectors.target_application_connection_crud",
    "apps.api.app.target_connectors.github_repository_listing_routes",
    "apps.api.app.target_connectors.github_accessible_repository_listing",
    "apps.api.app.target_connectors.github_branch_ref_routes",
    "apps.api.app.target_connectors.github_branch_ref_resolver",
    "apps.api.app.target_connectors.github_branch_ref_crud",
    "apps.api.app.target_connectors.github_source_snapshot_routes",
    "apps.api.app.target_connectors.github_source_snapshot_resolver",
    "apps.api.app.target_connectors.github_source_snapshot_crud",
    "apps.api.app.target_connectors.github_app_token_read_only_secret_integration",
    "apps.api.app.target_connectors.discovered_agent_candidate_routes",
    "apps.api.app.target_connectors.discovered_agent_candidate_selection_routes",
)

GITHUB_API = "https://api.github.com"
GITHUB_INPUTS = (
    "SOVRA_04A31_GITHUB_APP_ID",
    "SOVRA_04A31_GITHUB_INSTALLATION_ID",
    "SOVRA_04A31_GITHUB_PRIVATE_KEY",
    "SOVRA_04A31_GITHUB_REPOSITORY",
)
# The only permissions the minted token may hold; GitHub's grant is checked against this.
READ_ONLY_PERMISSIONS = {"contents": "read", "metadata": "read"}
_REPOSITORY = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}")
FAILURES: list[str] = []


class Refused(Exception):
    """The qualification harness refuses this input. The message is the stable code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def blocked(reason: str) -> None:
    print(f"BLOCKED_EXTERNAL: {reason}")
    # FTF-04A31-F2: in CI the job summary says the run did not happen, so a green job is never
    # read as a qualified repository.
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"**BLOCKED_EXTERNAL** FTF-04A31-P1: did not run -- {reason}\n")
    sys.exit(2)


def missing_github_inputs(env: Mapping[str, str]) -> list[str]:
    return [name for name in GITHUB_INPUTS if not env.get(name)]


def check_host(base_url: object) -> str:
    """Only the real GitHub API, spelled exactly."""
    if base_url != GITHUB_API:
        raise Refused("github_host_refused")
    return GITHUB_API


def check_repository(identity: object) -> str:
    if type(identity) is not str or _REPOSITORY.fullmatch(identity) is None:
        raise Refused("github_repository_invalid")
    return identity


def check_read_only(permissions: object) -> dict[str, str]:
    """GitHub's grant for the minted token is exactly the read-only set requested: no other
    permission, at any level, and nothing above `read`."""
    if not isinstance(permissions, dict) or permissions != READ_ONLY_PERMISSIONS:
        raise Refused("write_scoped_token_refused")
    return dict(permissions)


def check_private(entry: object) -> None:
    """The listing's own entry for the repository says private, exactly `true`."""
    if not isinstance(entry, dict) or entry.get("private") is not True:
        raise Refused("public_repository_refused")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(app_id: str, private_key_pem: str, now: int) -> str:
    """The GitHub App's own JWT (RS256, at most 10 minutes), to request an installation token."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode())
    try:
        key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    except (ValueError, TypeError):
        raise Refused("github_app_key_invalid") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise Refused("github_app_key_invalid")
    signature = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64url(signature)}"


def token_request_body(repository: str) -> dict[str, Any]:
    """Scoped to the one repository and to read-only permissions."""
    return {
        "repositories": [repository.split("/", 1)[1]],
        "permissions": dict(READ_ONLY_PERMISSIONS),
    }


def _github(
    method: str, path: str, *, token: str | None = None, body: object = None, bearer: bool = True
) -> tuple[int, Any]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}" if bearer else f"token {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{GITHUB_API}{path}", data=data, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 -- fixed host
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def mint_installation_token(
    app_id: str, installation_id: str, private_key_pem: str, repository: str
) -> tuple[str, dict[str, str]]:
    jwt = app_jwt(app_id, private_key_pem, int(time.time()))
    status, answer = _github(
        "POST",
        f"/app/installations/{installation_id}/access_tokens",
        token=jwt,
        body=token_request_body(repository),
    )
    if status != 201 or not isinstance(answer, dict) or not answer.get("token"):
        # the secrets exist but GitHub refuses them: a misconfiguration, a failure (not external)
        print(f"GitHub refused to mint an installation token (HTTP {status})")
        raise Refused("github_app_mint_failed")
    return str(answer["token"]), check_read_only(answer.get("permissions"))


def check(description: str, condition: bool) -> None:
    if condition:
        print(f"ok   [FTF-04A31-P1] {description}")
    else:
        FAILURES.append(description)
        print(f"FAIL [FTF-04A31-P1] {description}")


# -- live stores ---------------------------------------------------------------------------------

BAO_ADDRESS = "http://127.0.0.1:18531"


def _store_inputs() -> tuple[str, str, str]:
    url = os.environ.get("SOVRA_DATABASE_URL")
    password = os.environ.get("SOVRA_APP_DB_PASSWORD")
    bao = os.environ.get("SOVRA_BAO_BINARY") or shutil.which("bao")
    if not url or not password or not bao:
        print(
            "FAIL: the live stores are not configured (SOVRA_DATABASE_URL, SOVRA_APP_DB_PASSWORD, "
            "an OpenBao binary); the GitHub inputs are present, so this is a setup failure",
            file=sys.stderr,
        )
        sys.exit(1)
    return url, password, bao


def _app_role_url(migration_url: str, app_password: str) -> str:
    from app.auth.organization_workspace_schema import APP_ROLE_NAME

    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextlib.contextmanager
def _running_app(app: Any) -> Iterator[str]:
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(250):
        if server.started:
            break
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@contextlib.contextmanager
def _running_bao(binary: str, root_token: str) -> Iterator[None]:
    process = subprocess.Popen(
        [
            binary,
            "server",
            "-dev",
            f"-dev-listen-address={BAO_ADDRESS.removeprefix('http://')}",
            f"-dev-root-token-id={root_token}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with urllib.request.urlopen(f"{BAO_ADDRESS}/v1/sys/health", timeout=1):  # noqa: S310
                    break
            except urllib.error.HTTPError:
                break
            except (urllib.error.URLError, OSError):
                if time.monotonic() > deadline:
                    raise RuntimeError("OpenBao dev server never became healthy") from None
                time.sleep(0.2)
        yield
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def _call(
    base_url: str, method: str, path: str, principal: str, payload: object = None
) -> tuple[int, Any]:
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=60)
    headers = {"X-Test-Principal": principal}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    try:
        return response.status, json.loads(raw)
    except ValueError:
        return response.status, raw.decode(errors="replace")


class _Principals:
    """`X-Test-Principal: admin` is one organisation admin of the seeded organisation."""

    def __init__(self, organization_id: uuid.UUID) -> None:
        from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

        self.issuer = "https://issuer.example"
        self.admin = AuthenticatedPrincipal(issuer=self.issuer, subject="admin-04a31")
        self.organization_id = organization_id
        self.role = Role.ORGANIZATION_ADMIN

    def principal_resolver(self, request: Any) -> Any:
        return self.admin if request.headers.get("x-test-principal") == "admin" else None

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Any:
        if (issuer, subject, organization_id) == (
            self.issuer,
            self.admin.subject,
            self.organization_id,
        ):
            return self.role
        return None


def _seed(owner_engine: Any) -> tuple[uuid.UUID, uuid.UUID]:
    from sqlalchemy.orm import Session

    from app.auth.organization_workspace_schema import Organization, Workspace, set_tenant_context
    from app.projects.project_schema import Project

    with Session(owner_engine) as session:
        org = Organization(name="Private GitHub 04A31", slug=f"pg-04a31-{uuid.uuid4().hex[:8]}")
        session.add(org)
        session.flush()
        set_tenant_context(session, org.id)
        workspace = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(workspace)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=workspace.id,
            name="private-github-agentic-project",
            project_type="agentic_product",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.commit()
        return org.id, project.id


def _build_app(session_factory: Any, principals: _Principals, bao_config: Any) -> Any:
    """Every router with its production defaults: no GitHub base-URL or policy override."""
    from fastapi import FastAPI

    from app.target_connectors.discovered_agent_candidate_routes import (
        build_discovered_agent_candidate_router,
    )
    from app.target_connectors.discovered_agent_candidate_selection_routes import (
        build_discovered_agent_candidate_selection_router,
    )
    from app.target_connectors.github_branch_ref_routes import build_github_branch_ref_router
    from app.target_connectors.github_repository_listing_routes import (
        build_github_repository_listing_router,
    )
    from app.target_connectors.github_source_snapshot_routes import (
        build_github_source_snapshot_router,
    )
    from app.target_connectors.target_application_connection_routes import (
        build_target_application_connection_router,
    )

    resolve, lookup = principals.principal_resolver, principals.role_lookup
    app = FastAPI()
    app.include_router(
        build_target_application_connection_router(
            session_factory,
            principal_resolver=resolve,
            role_lookup=lookup,
            secret_manager_config_factory=lambda: bao_config,
        )
    )
    app.include_router(
        build_github_repository_listing_router(
            session_factory, principal_resolver=resolve, role_lookup=lookup
        )
    )
    app.include_router(
        build_github_branch_ref_router(
            session_factory, principal_resolver=resolve, role_lookup=lookup
        )
    )
    app.include_router(
        build_github_source_snapshot_router(
            session_factory, principal_resolver=resolve, role_lookup=lookup
        )
    )
    app.include_router(
        build_discovered_agent_candidate_router(
            session_factory, principal_resolver=resolve, role_lookup=lookup
        )
    )
    app.include_router(
        build_discovered_agent_candidate_selection_router(
            session_factory, principal_resolver=resolve, role_lookup=lookup
        )
    )
    return app


def _find_in_listing(base: str, prefix: str, token: str, repository: str) -> dict[str, Any] | None:
    for page in range(1, 11):
        status, body = _call(
            base,
            "POST",
            f"{prefix}/github-repositories",
            "admin",
            {"credential": token, "page": page, "per_page": 100},
        )
        if status != 200 or not isinstance(body, dict):
            check(f"the listing answers 200 (page {page}: {status})", False)
            return None
        for entry in body.get("repositories") or []:
            if entry.get("repository_identity") == repository:
                return dict(entry)
        if not body.get("has_next_page"):
            return None
    return None


def run(env: Mapping[str, str]) -> int:
    # Refusals first: nothing is called on a host, token or repository that cannot qualify.
    try:
        check_host(env.get("SOVRA_04A31_GITHUB_API_BASE", GITHUB_API))
        repository = check_repository(env["SOVRA_04A31_GITHUB_REPOSITORY"])
    except Refused as exc:
        print(f"REFUSED: {exc.code}")
        return 1
    from app.target_connectors.github_app_token_read_only_secret_integration import (
        DEFAULT_GITHUB_API_BASE_URL,
    )

    check(
        "the routers' production default GitHub base is exactly https://api.github.com",
        DEFAULT_GITHUB_API_BASE_URL == GITHUB_API,
    )
    try:
        token, granted = mint_installation_token(
            env["SOVRA_04A31_GITHUB_APP_ID"],
            env["SOVRA_04A31_GITHUB_INSTALLATION_ID"],
            env["SOVRA_04A31_GITHUB_PRIVATE_KEY"],
            repository,
        )
    except Refused as exc:
        print(f"REFUSED: {exc.code}")
        return 1
    check(f"GitHub granted read-only permissions only ({sorted(granted.items())})", True)

    migration_url, app_password, bao_binary = _store_inputs()
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": migration_url},
        check=False,
    )
    check("alembic upgrade head runs cleanly", migrated.returncode == 0)
    if migrated.returncode != 0:
        print(migrated.stderr[-2000:])
        return 1

    from packages.litellm_client import secret_manager_integration as smi
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    owner_engine = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    org_id, project_id = _seed(owner_engine)
    principals = _Principals(org_id)
    root_token = f"sovra-ci-04a31-{secrets.token_hex(8)}"
    with _running_bao(bao_binary, root_token):
        bao_config = smi.OpenBaoConfig.from_env(
            {"SOVRA_OPENBAO_ADDR": BAO_ADDRESS, "SOVRA_OPENBAO_TOKEN": root_token},
            require_tls=False,
        )
        app = _build_app(sessionmaker(bind=app_engine), principals, bao_config)
        prefix = f"/api/v1/organizations/{org_id}/projects/{project_id}/target-connections"
        with _running_app(app) as base:
            _walk(base, prefix, token, repository, env, smi, bao_config, owner_engine, text)
    return 1 if FAILURES else 0


def _walk(
    base: str,
    prefix: str,
    token: str,
    repository: str,
    env: Mapping[str, str],
    smi: Any,
    bao_config: Any,
    owner_engine: Any,
    text: Any,
) -> None:
    # 0. The repository is private from outside: invisible without the token.
    status, _ = _github("GET", f"/repos/{repository}")
    check(f"the repository is invisible without the token (HTTP {status}: private)", status == 404)

    # 1. FTF-04A01: the connection stores an OpenBao reference, never the token.
    status, created = _call(
        base,
        "POST",
        prefix,
        "admin",
        {
            "connector_type": "github",
            "display_name": f"private-04a31-{uuid.uuid4().hex[:6]}",
            "repository_identity": repository,
            "repository_url_redacted": f"https://github.com/{repository}",
            "credential": token,
            "access_mode": "read_only",
        },
    )
    check(f"04A01: the GitHub connection is created ({status})", status == 201)
    if status != 201:
        return
    connection_id = created["id"]
    check(
        "04A01: read-only, with a credential, the token not in the answer",
        created.get("access_mode") == "read_only"
        and created.get("has_credential") is True
        and token not in json.dumps(created),
    )
    with owner_engine.connect() as conn:
        ref = conn.execute(
            text("select credential_secret_ref from target_application_connections where id = :i"),
            {"i": connection_id},
        ).scalar_one()
    check(
        "04A01: the row holds an OpenBao reference, and it resolves to the token",
        isinstance(ref, str)
        and ref.startswith("openbao://")
        and token not in ref
        and smi.resolve_secret_ref(ref, config=bao_config) == token,
    )

    # 2. FTF-04A03: the listing reports the repository private.
    entry = _find_in_listing(base, prefix, token, repository)
    check(f"04A03: the installation's listing includes {repository}", entry is not None)
    try:
        check_private(entry)
    except Refused as exc:
        print(f"REFUSED: {exc.code}")
        FAILURES.append(exc.code)
        return
    check("04A03: the listing reports the repository private: true", True)

    # 3. FTF-04A04: the ref resolves to the real commit.
    ref_name = env.get("SOVRA_04A31_GITHUB_REF") or str((entry or {}).get("default_branch") or "")
    status, resolved = _call(
        base,
        "POST",
        f"{prefix}/github-resolve-ref",
        "admin",
        {
            "credential": token,
            "repository_identity": repository,
            "ref": ref_name,
            "target_application_connection_id": connection_id,
        },
    )
    sha = resolved.get("resolved_commit_sha") if isinstance(resolved, dict) else None
    gh_status, commit = _github(
        "GET", f"/repos/{repository}/commits/{urllib.parse.quote(ref_name, safe='')}", token=token
    )
    check(
        f"04A04: {ref_name} resolves to the real commit ({status}, {sha})",
        status == 200
        and isinstance(sha, str)
        and _SHA.fullmatch(sha) is not None
        and gh_status == 200
        and isinstance(commit, dict)
        and commit.get("sha") == sha,
    )
    with owner_engine.connect() as conn:
        selected = conn.execute(
            text("select selected_branch from target_application_connections where id = :i"),
            {"i": connection_id},
        ).scalar_one()
    check("04A04: the connection records the resolved ref", selected == ref_name)
    if not isinstance(sha, str):
        return

    # 4. FTF-04A05: the snapshot records the real commit and tree.
    status, snapshot = _call(
        base,
        "POST",
        f"{prefix}/{connection_id}/github-source-snapshot",
        "admin",
        {"credential": token, "repository_identity": repository, "ref": sha},
    )
    gh_status, git_commit = _github("GET", f"/repos/{repository}/git/commits/{sha}", token=token)
    tree = (git_commit or {}).get("tree", {}).get("sha") if isinstance(git_commit, dict) else None
    check(
        f"04A05: the snapshot records the real commit and tree hash ({status})",
        status == 201
        and isinstance(snapshot, dict)
        and snapshot.get("commit_sha") == sha
        and gh_status == 200
        and isinstance(tree, str)
        and snapshot.get("tree_hash") == tree
        and snapshot.get("capture_method") == "github_resolved_commit",
    )
    if status != 201:
        return
    snapshot_id = snapshot["id"]
    with owner_engine.connect() as conn:
        row = conn.execute(
            text(
                "select commit_sha, tree_hash, target_application_connection_id::text"
                " from target_source_snapshots where id = :i"
            ),
            {"i": snapshot_id},
        ).one()
    check(
        "04A05: the stored snapshot row holds the same commit, tree and connection",
        tuple(row) == (sha, tree, connection_id),
    )

    # 5. FTF-04A18: nothing is selected automatically.
    status, listed = _call(
        base, "GET", f"{prefix}/{connection_id}/snapshots/{snapshot_id}/candidates", "admin"
    )
    with owner_engine.connect() as conn:
        selections = conn.execute(
            text(
                "select count(*) from audit_events"
                " where action = 'discovered_agent_candidate.selected'"
                " and details_json->>'target_source_snapshot_id' = :s"
            ),
            {"s": snapshot_id},
        ).scalar_one()
        # the positive control: the same read sees the snapshot's own capture record
        captured = conn.execute(
            text(
                "select count(*) from audit_events"
                " where action = 'target_source_snapshot.github_captured'"
                " and resource_id = :s"
            ),
            {"s": snapshot_id},
        ).scalar_one()
    check(
        f"04A18: the snapshot has no candidate and no selection ({status}, {listed}, {selections})",
        status == 200
        and isinstance(listed, dict)
        and listed.get("total") == 0
        and listed.get("items") == []
        and selections == 0
        and captured == 1,
    )

    # The token is really checked: a revoked or foreign credential is refused by GitHub itself.
    status, _ = _call(
        base,
        "POST",
        f"{prefix}/github-repositories",
        "admin",
        {"credential": f"ghs_{secrets.token_hex(18)}", "page": 1, "per_page": 1},
    )
    check(f"a credential GitHub did not issue is refused ({status})", status == 401)


def main(argv: list[str] | None = None) -> int:
    """Exit 2 BLOCKED_EXTERNAL when none of the four inputs is set; exit 1 MISCONFIGURED when
    some but not all are (FTF-04A31-F2: a partial configuration is a failure, never BLOCKED).
    `--inputs-only` stops after that check (exit 0 when all four are set; stdlib only, no call)."""
    args = sys.argv[1:] if argv is None else argv
    env = dict(os.environ)
    missing = missing_github_inputs(env)
    if len(missing) == len(GITHUB_INPUTS):
        blocked(
            "the private-repository qualification needs a GitHub App installed read-only on a "
            f"private repository; missing: {', '.join(missing)}"
        )
    if missing:
        print(
            "MISCONFIGURED: some of the four GitHub App inputs are set but not all; "
            f"missing: {', '.join(missing)}"
        )
        return 1
    if args == ["--inputs-only"]:
        print("FTF-04A31-P1: all four GitHub App inputs are set")
        return 0
    code = run(env)
    if FAILURES:
        print(f"FTF-04A31-P1: {len(FAILURES)} failure(s)")
    elif code == 0:
        print("FTF-04A31-P1: the private repository was qualified through the Factory's routes")
    return code


if __name__ == "__main__":
    sys.exit(main())
