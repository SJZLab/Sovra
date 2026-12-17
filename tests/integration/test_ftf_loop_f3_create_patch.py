#!/usr/bin/env python3
"""FTF-LOOP-F3 -- target connection create and PATCH on a real uvicorn server, a real PostgreSQL
(as sovra_app) and a local OpenBao KV v2 that keeps what it is sent.

The FTF-LOOP-F1F2 pre-review advisories, made live:

O1 a create with a display name already used answers 409 `display_name_taken` and leaves no
   secret behind: the KV store holds exactly the paths of the rows that exist.
O2 eight creates with one new display name at once: one 201, seven 409, one row, exactly one
   new secret path (the winner's), and one secret write in all -- the losers wrote nothing.
O3 a secret write that lands but whose answer is dropped (the KV store keeps the write and closes
   the connection without replying): 503 `secret_manager_unavailable`, no row, and the landed
   secret is removed.
P1 a PATCH renaming a connection to a display name already used answers 409
   `display_name_taken`; the connection keeps its name.
P2 a PATCH to a fresh display name is still 200.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop_f3_create_patch.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI, Request  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.target_application_connection_routes import (  # noqa: E402
    build_target_application_connection_router,
)

CID = "FTF-LOOP-F3"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.target_connectors.target_application_connection_crud",
    "apps.api.app.target_connectors.target_application_connection_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loopf3.example"
TOKEN = "loopf3-bao-token"
CREDENTIAL = "ghp_loopf3"
PREFIX = "/v1/secret/data/"
META = "/v1/secret/metadata/"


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


class KeyValueStore(BaseHTTPRequestHandler):
    """A local OpenBao KV v2 that keeps what it is sent: GET answers a stored path (404 if
    none), POST stores, DELETE on metadata removes. With `drop_after_write` set, a POST is
    stored and the connection is then closed without a reply (a write that landed, answer
    lost)."""

    paths: ClassVar[dict[str, dict[str, object]]] = {}
    lock: ClassVar[threading.Lock] = threading.Lock()
    drop_after_write: ClassVar[bool] = False
    writes: ClassVar[list[str]] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        with self.lock:
            data = self.paths.get(path[len(PREFIX) :]) if path.startswith(PREFIX) else None
        if data is None:
            self._json(404, {"errors": []})
        else:
            self._json(200, {"data": {"data": data, "metadata": {"version": 1}}})

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?", 1)[0]
        if path.startswith(PREFIX):
            with self.lock:
                self.writes.append(path[len(PREFIX) :])
                self.paths[path[len(PREFIX) :]] = dict(json.loads(raw or b"{}").get("data", {}))
        if self.drop_after_write:
            self.close_connection = True
            self.connection.close()
            return
        self._json(200, {"data": {"version": 1}})

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith(META):
            with self.lock:
                found = self.paths.pop(path[len(META) :], None)
            if found is None:
                self._json(404, {"errors": []})
                return
        self.send_response(204)
        self.end_headers()

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def principal_from_header(request: Request) -> AuthenticatedPrincipal | None:
    subject = request.headers.get("x-subject")
    return AuthenticatedPrincipal(issuer=ISSUER, subject=subject) if subject else None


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
        org = Organization(name=f"LF3 {suffix}", slug=f"lf3-{suffix}")
        session.add(org)
        session.flush()
        space = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(space)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=space.id,
            name="lf3",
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

    def bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{kv.server_address[1]}", token=TOKEN)

    common: dict[str, Any] = {
        "principal_resolver": principal_from_header,
        "role_lookup": build_role_lookup(factory),
    }
    app = FastAPI()
    app.include_router(
        build_target_application_connection_router(
            factory, secret_manager_config_factory=bao, **common
        )
    )
    targets = f"/api/v1/organizations/{org_id}/projects/{project_id}/target-connections"

    def body_for(name: str) -> dict[str, str]:
        return {
            "connector_type": "github",
            "display_name": name,
            "repository_identity": "acme/widgets",
            "repository_url_redacted": "https://github.com/acme/widgets",
            "credential": CREDENTIAL,
        }

    def secrets() -> set[str]:
        prefix = f"target-connections/{org_id}/"
        with KeyValueStore.lock:
            return {path[len(prefix) :] for path in KeyValueStore.paths if path.startswith(prefix)}

    def row_ids(name: str | None = None) -> set[str]:
        sql = "SELECT id FROM target_application_connections WHERE project_id = :p"
        params: dict[str, Any] = {"p": project_id}
        if name is not None:
            sql += " AND display_name = :n"
            params["n"] = name
        with owner.connect() as conn:
            return {str(r[0]) for r in conn.execute(text(sql), params)}

    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        first = f"lf3-first-{suffix}"
        status, made = request(port, "POST", targets, subject=admin, body=body_for(first))
        first_id = made.get("id") if isinstance(made, dict) else None
        check(
            f"setup: a GitHub target connection is created ({status}) and its secret stored "
            f"({len(secrets())} path)",
            status == 201 and secrets() == row_ids() == {first_id},
        )

        # O1: a duplicate display name.
        status, answer = request(port, "POST", targets, subject=admin, body=body_for(first))
        check(
            f"O1 a display name already used answers {status} {answer}; the secret store holds "
            f"exactly the rows' paths ({len(secrets())} path(s), {len(row_ids())} row(s))",
            status == 409
            and answer == {"detail": "display_name_taken"}
            and secrets() == row_ids() == {first_id},
        )

        # O2: eight creates with one new display name at once.
        racing = f"lf3-race-{suffix}"
        before = secrets()
        writes_before = len(KeyValueStore.writes)
        with ThreadPoolExecutor(8) as pool:
            answers = list(
                pool.map(
                    lambda _: request(port, "POST", targets, subject=admin, body=body_for(racing)),
                    range(8),
                )
            )
        shape = sorted(
            (a[0], a[1].get("detail") if isinstance(a[1], dict) and a[0] != 201 else None)
            for a in answers
        )
        new_paths = secrets() - before
        written = len(KeyValueStore.writes) - writes_before
        check(
            f"O2 eight creates at once: {shape}; one row ({len(row_ids(racing))}), exactly "
            f"one new secret path, the winner's ({len(new_paths)}), and one secret write in all "
            f"({written}): the losers wrote nothing",
            shape.count((201, None)) == 1
            and all(s == (409, "display_name_taken") for s in shape if s != (201, None))
            and new_paths == row_ids(racing)
            and len(new_paths) == 1
            and written == 1
            and secrets() == row_ids(),
        )

        # O3: the secret write lands, its answer is dropped.
        dropped = f"lf3-dropped-{suffix}"
        before = secrets()
        KeyValueStore.drop_after_write = True
        try:
            status, answer = request(port, "POST", targets, subject=admin, body=body_for(dropped))
        finally:
            KeyValueStore.drop_after_write = False
        check(
            f"O3 a secret write whose answer is dropped answers {status} {answer}; no row "
            f"({len(row_ids(dropped))}) and the landed secret is removed "
            f"({len(secrets() - before)} new path(s))",
            status == 503
            and answer == {"detail": "secret_manager_unavailable"}
            and row_ids(dropped) == set()
            and secrets() == before == row_ids(),
        )

        # P1 / P2: PATCH display_name.
        second = f"lf3-second-{suffix}"
        status, made = request(port, "POST", targets, subject=admin, body=body_for(second))
        second_id = made.get("id") if isinstance(made, dict) else None
        status, answer = request(
            port, "PATCH", f"{targets}/{second_id}", subject=admin, body={"display_name": first}
        )
        check(
            f"P1 renaming to a display name already used answers {status} {answer}; the "
            f"connection keeps its name ({row_ids(second) == {second_id}})",
            status == 409
            and answer == {"detail": "display_name_taken"}
            and row_ids(second) == {second_id}
            and row_ids(first) == {first_id},
        )
        fresh = f"lf3-fresh-{suffix}"
        status, answer = request(
            port, "PATCH", f"{targets}/{second_id}", subject=admin, body={"display_name": fresh}
        )
        check(
            f"P2 renaming to a fresh display name is still {status}",
            status == 200 and row_ids(fresh) == {second_id},
        )
    kv.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} create and PATCH: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} create and PATCH: all checks passed")


if __name__ == "__main__":
    main()
