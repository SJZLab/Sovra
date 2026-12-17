#!/usr/bin/env python3
"""FTF-LOOP-F1 / FTF-LOOP-F2 -- typed failures where the GitHub and target-connection handlers
answered an untyped 500, on a real uvicorn server and a real PostgreSQL.

Found while proving FTF-LOOP1B3 (Control-plane follow-ups):

F1 a connection GitHub accepts and then drops without answering (http.client.RemoteDisconnected,
   which the outbound guard re-raises unwrapped) reached the four GitHub handlers as a raw 500.
   Now it is the handlers' existing typed GitHub failure: 502 "could not reach GitHub ...", the
   same answer a GitHub timeout gets. One case per handler: list_branches_endpoint,
   resolve_ref_endpoint, list_repositories, capture.
F2 target connection `create`:
   S  the secret manager drops the connection (SecretBackendError): 503
      `secret_manager_unavailable`, and no connection row is written;
   D  a display name already used in the project: 409 `display_name_taken` (was a 500 from the
      unique constraint), and the first connection is unchanged;
   C  eight creates with one new display name at once: exactly one 201, every other one 409
      `display_name_taken`, exactly one row.

Each peer is a TCP server that accepts the connection and closes it without a byte, so the real
clients (the GitHub client through the outbound guard, the OpenBao client) see a real dropped
connection.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop_f1f2_typed_errors.py
"""

from __future__ import annotations

import http.client
import importlib.util
import ipaddress
import json
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI, Request  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.github_branch_ref_routes import (  # noqa: E402
    build_github_branch_ref_router,
)
from app.target_connectors.github_repository_listing_routes import (  # noqa: E402
    build_github_repository_listing_router,
)
from app.target_connectors.github_source_snapshot_routes import (  # noqa: E402
    build_github_source_snapshot_router,
)
from app.target_connectors.target_application_connection_routes import (  # noqa: E402
    build_target_application_connection_router,
)

CID = "FTF-LOOP-F1F2"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.target_connectors.github_branch_ref_resolver",
    "apps.api.app.target_connectors.github_accessible_repository_listing",
    "apps.api.app.target_connectors.github_source_snapshot_resolver",
    "apps.api.app.target_connectors.target_application_connection_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loopf1f2.example"
TOKEN = "loopf1f2-bao-token"
CREDENTIAL = "ghp_loopf"
TOKEN_LINE = CREDENTIAL.encode()


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0501_p1_dataset_uploads.py")


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


class DroppingPeer:
    """A TCP server that accepts each connection and closes it without sending a byte: the peer
    drops the connection, as a crashed or overloaded server does. Counts the connections.

    With ``echo=True`` it first sends back, as a header-ish line, every request line that carries
    a credential (the ``Authorization`` header it was sent) plus a fixed line naming the test
    token, then drops: a hostile or broken peer reflecting credentials into the bytes the client
    turns into an exception message."""

    def __init__(self, *, echo: bool = False) -> None:
        self.echo = echo
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(64)
        self.port = int(self.server.getsockname()[1])
        self.accepted = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            try:
                received = conn.recv(65536)
                if self.echo:
                    reflected = [
                        line
                        for line in received.split(b"\r\n")
                        if line.lower().startswith(b"authorization")
                    ]
                    conn.sendall(
                        b"\r\n".join([*reflected, b"Authorization: token " + TOKEN_LINE, b""])
                    )
            except OSError:
                pass
            conn.close()

    def close(self) -> None:
        self.server.close()


class KeyValueStore(BaseHTTPRequestHandler):
    """A local OpenBao KV v2: reads find nothing, writes succeed."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        self._json(404, {"errors": []})

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._json(200, {"data": {"version": 1}})

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def principal_from_header(request: Request) -> AuthenticatedPrincipal | None:
    subject = request.headers.get("x-subject")
    return AuthenticatedPrincipal(issuer=ISSUER, subject=subject) if subject else None


def loopback_policy() -> ConnectionPolicy:
    return ConnectionPolicy(
        name="lf-github",
        allowed_schemes=frozenset({"http", "https"}),
        allowed_ports=frozenset(range(1, 65536)),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
    )


def request(
    port: int, method: str, path: str, *, subject: str, body: object, timeout: float = 30
) -> tuple[Any, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(
            method,
            path,
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Subject": subject},
        )
        response = conn.getresponse()
        raw = response.read()
        try:
            return response.status, json.loads(raw or b"null")
        except ValueError:
            return response.status, raw[:120]
    except TimeoutError:
        return "timeout", None
    finally:
        conn.close()


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-200:]})", result.returncode == 0)
    if result.returncode == 0:
        _run(migration_url, p1._app_role_url(migration_url, app_password))
    _finish()


def _run(migration_url: str, app_url: str) -> None:
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(app_url, pool_size=10, max_overflow=20))
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        org = Organization(name=f"LF {suffix}", slug=f"lf-{suffix}")
        session.add(org)
        session.flush()
        space = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(space)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=space.id,
            name="lf",
            project_type="generic_model_tuning",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.flush()
        grant_membership(
            session,
            organization_id=org.id,
            issuer=ISSUER,
            subject=f"admin-{suffix}",
            role="organization_admin",
        )
        session.commit()
        org_id, project_id = org.id, project.id
    admin = f"admin-{suffix}"

    kv = ThreadingHTTPServer(("127.0.0.1", 0), KeyValueStore)
    threading.Thread(target=kv.serve_forever, daemon=True).start()
    github_peer, bao_peer, echo_peer = DroppingPeer(), DroppingPeer(), DroppingPeer(echo=True)
    routing = {"bao": kv.server_address[1], "github": github_peer.port}

    def bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['bao']}", token=TOKEN)

    roles = build_role_lookup(factory)
    common: dict[str, Any] = {"principal_resolver": principal_from_header, "role_lookup": roles}
    github: dict[str, Any] = {
        "github_api_base_url_factory": lambda: f"http://127.0.0.1:{routing['github']}",
        "github_connection_policy_factory": loopback_policy,
    }
    app = FastAPI()
    app.include_router(build_github_branch_ref_router(factory, **github, **common))
    app.include_router(build_github_repository_listing_router(factory, **github, **common))
    app.include_router(build_github_source_snapshot_router(factory, **github, **common))
    app.include_router(
        build_target_application_connection_router(
            factory, secret_manager_config_factory=bao, **common
        )
    )
    targets = f"/api/v1/organizations/{org_id}/projects/{project_id}/target-connections"

    def connection_body(name: str) -> dict[str, str]:
        return {
            "connector_type": "github",
            "display_name": name,
            "repository_identity": "acme/widgets",
            "repository_url_redacted": "https://github.com/acme/widgets",
            "credential": CREDENTIAL,
        }

    def rows(name: str) -> int:
        with owner.connect() as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM target_application_connections "
                        "WHERE project_id = :p AND display_name = :n"
                    ),
                    {"p": project_id, "n": name},
                ).scalar_one()
            )

    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        first = f"lf-first-{suffix}"
        status, made = request(port, "POST", targets, subject=admin, body=connection_body(first))
        check(f"setup: a GitHub target connection is created ({status})", status == 201)
        connection = made.get("id") if isinstance(made, dict) else None

        # F1: GitHub drops each connection.
        credential = {"credential": CREDENTIAL, "repository_identity": "acme/widgets"}
        handlers = (
            ("list_branches_endpoint", f"{targets}/github-branches", credential),
            (
                "resolve_ref_endpoint",
                f"{targets}/github-resolve-ref",
                {**credential, "ref": "main", "target_application_connection_id": connection},
            ),
            ("list_repositories", f"{targets}/github-repositories", {"credential": CREDENTIAL}),
            (
                "capture",
                f"{targets}/{connection}/github-source-snapshot",
                {**credential, "ref": "main"},
            ),
        )
        for label, path, body in handlers:
            before = github_peer.accepted
            status, answer = request(port, "POST", path, subject=admin, body=body)
            detail = answer.get("detail") if isinstance(answer, dict) else answer
            check(
                f"F1 {label}: GitHub dropped the connection ({github_peer.accepted - before} "
                f"accepted); the handler answers the typed GitHub failure {status} "
                f"{str(detail)[:90]!r}",
                github_peer.accepted > before
                and status == 502
                and isinstance(detail, str)
                and detail.startswith("could not reach GitHub"),
            )

        # F1 E: GitHub reflects the credential it was sent (and a header-ish line naming the
        # test token) before dropping. The typed 502 detail never carries a credential.
        routing["github"] = echo_peer.port
        for label, path, body in handlers:
            before = echo_peer.accepted
            status, answer = request(port, "POST", path, subject=admin, body=body)
            detail = answer.get("detail") if isinstance(answer, dict) else answer
            check(
                f"F1 E {label}: GitHub reflected the credential before dropping "
                f"({echo_peer.accepted - before} accepted); the answer {status} "
                f"{str(detail)[:90]!r} carries no credential",
                echo_peer.accepted > before
                and status == 502
                and isinstance(detail, str)
                and detail.startswith("could not reach GitHub")
                and CREDENTIAL not in json.dumps(answer)
                and "authorization" not in json.dumps(answer).lower()
                and "token " not in json.dumps(answer).lower(),
            )
        routing["github"] = github_peer.port

        # F2 S: the secret manager drops the connection.
        routing["bao"] = bao_peer.port
        dropped = f"lf-dropped-{suffix}"
        status, answer = request(
            port, "POST", targets, subject=admin, body=connection_body(dropped)
        )
        check(
            f"F2 S the secret manager dropped the connection ({bao_peer.accepted} accepted): "
            f"{status} {answer}, and no row was written ({rows(dropped)})",
            bao_peer.accepted >= 1
            and status == 503
            and answer == {"detail": "secret_manager_unavailable"}
            and rows(dropped) == 0,
        )
        routing["bao"] = kv.server_address[1]

        # F2 D: a display name already used.
        status, answer = request(port, "POST", targets, subject=admin, body=connection_body(first))
        check(
            f"F2 D a display name already used answers {status} {answer}; still one row "
            f"({rows(first)})",
            status == 409 and answer == {"detail": "display_name_taken"} and rows(first) == 1,
        )

        # F2 C: eight creates with one new display name at once.
        racing = f"lf-race-{suffix}"
        with ThreadPoolExecutor(8) as pool:
            answers = list(
                pool.map(
                    lambda _: request(
                        port, "POST", targets, subject=admin, body=connection_body(racing)
                    ),
                    range(8),
                )
            )
        shape = sorted(
            (a[0], a[1].get("detail") if isinstance(a[1], dict) and a[0] != 201 else None)
            for a in answers
        )
        check(
            f"F2 C eight creates with one new display name at once: {shape}; exactly one row "
            f"({rows(racing)})",
            shape.count((201, None)) == 1
            and all(s == (409, "display_name_taken") for s in shape if s != (201, None))
            and rows(racing) == 1,
        )
    kv.shutdown()
    github_peer.close()
    bao_peer.close()
    time.sleep(0)


def _finish() -> None:
    if FAILURES:
        print(f"{CID} typed errors: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} typed errors: all checks passed")


if __name__ == "__main__":
    main()
