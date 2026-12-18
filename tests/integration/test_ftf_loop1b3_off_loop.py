#!/usr/bin/env python3
"""FTF-LOOP1B3 -- the GitHub and target-connection handlers that awaited the body and then blocked,
off the event loop, on a real uvicorn server and a real PostgreSQL, each with its peer HELD at the
transport boundary.

The real routers (GitHub branches and refs, GitHub repository listing, GitHub source snapshots,
target-application connections, and dataset sources as a handler of another family) run on a real
uvicorn loop against PostgreSQL 16 as the restricted `sovra_app` role, with the real membership
table and role lookup. Each held peer is a TCP server that accepts the connection and answers
nothing until released, so the handler's real client waits on a real socket.

One case per moved handler (each reads its body on the loop, then makes its network calls in the
threadpool):

G1 `list_branches_endpoint` -- the GitHub branches request is held.
G2 `resolve_ref_endpoint`   -- the GitHub ref request is held.
G3 `list_repositories`      -- the GitHub repositories request is held.
G4 `capture`                -- the snapshot's first GitHub request is held.
T1 target connection `create` (a GitHub connection, so a credential) -- the OpenBao read before
   the secret write is held.

For each: the held request is seen reaching its peer, and while it waits the other organization's
guarded request is answered within IN_FLIGHT_S; once released the held request fails, never a hang
or a success. With the off-loop call made inline again (the code before FTF-LOOP1B3) the other
organization is not answered: that half is the fault run, one handler at a time.

B  the threadpool budget (Control-plane addition). Every other off-loop handler shares anyio's
   default limiter (40 workers); a held GitHub request keeps its worker for the GitHub client's
   whole timeout, so the four GitHub handlers run on their own GITHUB_THREAD_LIMIT threads
   (app/target_connectors/github_threads.py). With CAPTURES captures in flight: only the bound
   reach GitHub and the other organization's dataset-source `create` (FTF-LOOP1B1, the shared
   default pool) still answers within IN_FLIGHT_S (B); the rest wait on the loop holding no thread
   (B2); a waiter that gets no thread within GITHUB_CAPACITY_WAIT_S answers a typed 503
   `github_capacity_exhausted`, and the held ones are unaffected (B3).
D  target connection `create` with a display name already in use: the database's unique
   constraint refuses it (reported: the typed outcome, before and after the move alike).

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop1b3_off_loop.py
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
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI, Request  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors import github_threads  # noqa: E402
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

CID = "FTF-LOOP1B3"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.target_connectors.github_branch_ref_routes",
    "apps.api.app.target_connectors.github_repository_listing_routes",
    "apps.api.app.target_connectors.github_source_snapshot_routes",
    "apps.api.app.target_connectors.target_application_connection_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop1b3.example"
IN_FLIGHT_S = 2.0
TOKEN = "loop1b3-bao-token"
CAPTURES = 40  # as many as anyio's whole default limiter
TRICKLE_S = 5.0  # below the GitHub client's 30 s per-read timeout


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


def report(description: str) -> None:
    print(f"     [{CID}] {description}", flush=True)


class HeldPeer:
    """A TCP server that accepts every connection and answers nothing until `release()`: the
    peer held at the transport boundary. Counts the connections it accepted."""

    def __init__(self) -> None:
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(128)
        self.port = int(self.server.getsockname()[1])
        self.accepted = 0
        self.released = threading.Event()
        self.held: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            if self.released.is_set():
                conn.close()
            else:
                self.held.append(conn)

    def release(self) -> None:
        self.released.set()
        for conn in self.held:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def close(self) -> None:
        self.release()
        self.server.close()


class TricklingPeer(HeldPeer):
    """A held peer that also sends one byte of a status line that never completes, every
    TRICKLE_S seconds, on each connection it holds: the client's per-read timeout (30 s for the
    GitHub client) never fires, so a held request stays held past GITHUB_CAPACITY_WAIT_S -- until
    the client's header deadline (60 s) or `release()`."""

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            if self.released.is_set():
                conn.close()
                continue
            self.held.append(conn)
            threading.Thread(target=self._trickle, args=(conn,), daemon=True).start()

    def _trickle(self, conn: socket.socket) -> None:
        for byte in b"HTTP/1.1 200 still-coming" * 10:
            if self.released.wait(TRICKLE_S):
                return
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                return


class KeyValueStore(BaseHTTPRequestHandler):
    """A local OpenBao KV v2 for seeding: reads find nothing, writes succeed."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        self._json(404, {"errors": []})

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._json(200, {"data": {"version": 1}})

    def do_PUT(self) -> None:  # noqa: N802
        self.do_POST()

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
        name="l1b3-github",
        allowed_schemes=frozenset({"http", "https"}),
        allowed_ports=frozenset(range(1, 65536)),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
    )


def request(
    port: int,
    method: str,
    path: str,
    *,
    subject: str | None = None,
    body: object = None,
    timeout: float = IN_FLIGHT_S,
    headers_out: dict[str, str] | None = None,
) -> tuple[Any, Any, float]:
    """`headers_out`, when given, receives the response headers (FTF-LOOP1B3-F1: Retry-After)."""
    began = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    sent = {"Content-Type": "application/json"}
    if subject:
        sent["X-Subject"] = subject
    try:
        conn.request(
            method, path, body=None if body is None else json.dumps(body).encode(), headers=sent
        )
        response = conn.getresponse()
        raw = response.read()
        if headers_out is not None:
            headers_out.update({k.lower(): v for k, v in response.getheaders()})
        try:
            answer = json.loads(raw or b"null")
        except ValueError:
            answer = raw[:120]
        return response.status, answer, time.monotonic() - began
    except TimeoutError:
        return "timeout", None, time.monotonic() - began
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
    factory = sessionmaker(bind=create_engine(app_url, pool_size=10, max_overflow=60))
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [Organization(name=f"L1B3 {n}", slug=f"l1b3-{n}-{suffix}") for n in ("a", "b")]
        session.add_all(orgs)
        session.flush()
        spaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(spaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"l1b3-{n}",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            for o, w, n in zip(orgs, spaces, ("a", "b"), strict=True)
        ]
        session.add_all(projects)
        session.flush()
        for org, subject in ((orgs[0], f"admin-a-{suffix}"), (orgs[1], f"admin-b-{suffix}")):
            grant_membership(
                session,
                organization_id=org.id,
                issuer=ISSUER,
                subject=subject,
                role="organization_admin",
            )
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id
        project_a, project_b = projects[0].id, projects[1].id
    admin_a, admin_b = f"admin-a-{suffix}", f"admin-b-{suffix}"

    kv = ThreadingHTTPServer(("127.0.0.1", 0), KeyValueStore)
    threading.Thread(target=kv.serve_forever, daemon=True).start()
    # The routers read these at request time: a case's held peer, or the local KV.
    routing: dict[str, int] = {"github": 9, "bao": kv.server_address[1]}

    def github_base() -> str:
        return f"http://127.0.0.1:{routing['github']}"

    def bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['bao']}", token=TOKEN)

    roles = build_role_lookup(factory)
    common: dict[str, Any] = {"principal_resolver": principal_from_header, "role_lookup": roles}
    github: dict[str, Any] = {
        "github_api_base_url_factory": github_base,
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
    app.include_router(
        build_dataset_source_connection_router(factory, secret_manager_config_factory=bao, **common)
    )

    peers: list[HeldPeer] = []
    targets_a = f"/api/v1/organizations/{org_a}/projects/{project_a}/target-connections"
    other_path = f"/api/v1/organizations/{org_b}/projects/{project_b}/dataset-sources"

    def other_create(port: int, n: str) -> tuple[Any, Any, float]:
        """Organization B's dataset-source create: an FTF-LOOP1B1 off-loop handler (database
        only), so it needs a threadpool worker -- it measures the shared limiter."""
        return request(
            port,
            "POST",
            other_path,
            subject=admin_b,
            body={
                "source_type": "upload",
                "display_name": f"l1b3-other-{n}-{suffix}",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
            },
        )

    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        status, made, _ = request(
            port,
            "POST",
            targets_a,
            subject=admin_a,
            body={
                "connector_type": "github",
                "display_name": f"l1b3-github-{suffix}",
                "repository_identity": "acme/widgets",
                "repository_url_redacted": "https://github.com/acme/widgets",
                "credential": "ghp_loop1b3",
            },
            timeout=20,
        )
        check(f"setup: a GitHub target connection is created ({status})", status == 201)
        connection = made.get("id") if isinstance(made, dict) else None

        def held_case(label: str, kind: str, method: str, path: str, body: object, n: str) -> None:
            peer = HeldPeer()
            peers.append(peer)
            routing[kind] = peer.port
            answers: list[tuple[Any, Any, float]] = []
            sender = threading.Thread(
                target=lambda: answers.append(
                    request(port, method, path, subject=admin_a, body=body, timeout=200)
                )
            )
            sender.start()
            reached = _until(lambda: peer.accepted >= 1, 15)
            time.sleep(0.3)
            status, _, took = other_create(port, n)
            check(
                f"{label}: the held request reached its peer ({peer.accepted} connection(s) "
                f"held); organization B's guarded request is answered {status} in {took:.2f} s "
                f"(bound {IN_FLIGHT_S} s)",
                reached and status == 201 and took < IN_FLIGHT_S,
            )
            peer.release()
            sender.join(200)
            answer = answers[0] if answers else ("no answer", None, 0)
            check(
                f"{label}: once the peer is released the held request fails "
                f"({answer[0]}, {str(answer[1])[:100]}), never a success or a hang",
                isinstance(answer[0], int) and answer[0] >= 400,
            )
            routing["bao"] = kv.server_address[1]

        credential = {"credential": "ghp_loop1b3", "repository_identity": "acme/widgets"}
        held_case(
            "G1 list_branches_endpoint (GitHub branches)",
            "github",
            "POST",
            f"{targets_a}/github-branches",
            credential,
            "g1",
        )
        held_case(
            "G2 resolve_ref_endpoint (GitHub ref)",
            "github",
            "POST",
            f"{targets_a}/github-resolve-ref",
            {**credential, "ref": "main", "target_application_connection_id": connection},
            "g2",
        )
        held_case(
            "G3 list_repositories (GitHub repositories)",
            "github",
            "POST",
            f"{targets_a}/github-repositories",
            {"credential": "ghp_loop1b3"},
            "g3",
        )
        held_case(
            "G4 capture (the snapshot's first GitHub request)",
            "github",
            "POST",
            f"{targets_a}/{connection}/github-source-snapshot",
            {**credential, "ref": "main"},
            "g4",
        )
        held_case(
            "T1 target connection create (the OpenBao read before the secret write)",
            "bao",
            "POST",
            targets_a,
            {
                "connector_type": "github",
                "display_name": f"l1b3-held-{suffix}",
                "repository_identity": "acme/widgets",
                "repository_url_redacted": "https://github.com/acme/widgets",
                "credential": "ghp_loop1b3",
            },
            "t1",
        )
        _budget(port, routing, peers, targets_a, connection, admin_a, other_create)
        # D: a display name already in use (the database's unique constraint).
        status, body, _ = request(
            port,
            "POST",
            targets_a,
            subject=admin_a,
            body={
                "connector_type": "github",
                "display_name": f"l1b3-github-{suffix}",
                "repository_identity": "acme/widgets",
                "repository_url_redacted": "https://github.com/acme/widgets",
                "credential": "ghp_loop1b3",
            },
            timeout=20,
        )
        report(
            f"D a second target connection with a display name in use answers {status} "
            f"({str(body)[:80]}) -- the unique constraint refuses it; unmapped, as before"
        )
        check(f"D the duplicate is never created ({status})", status != 201)
        # Authorization unchanged.
        status, _, _ = request(
            port,
            "POST",
            f"{targets_a}/github-repositories",
            subject=admin_b,
            body={"credential": "ghp_loop1b3"},
            timeout=10,
        )
        check(
            f"organization B on A's GitHub repository listing is refused ({status})", status == 403
        )
        status, _, _ = request(
            port,
            "POST",
            f"{targets_a}/{connection}/github-source-snapshot",
            subject=admin_b,
            body={**credential, "ref": "main"},
            timeout=10,
        )
        check(f"organization B on A's snapshot capture is refused ({status})", status == 403)
    kv.shutdown()
    for peer in peers:
        peer.close()


def _budget(
    port: int,
    routing: dict[str, int],
    peers: list[HeldPeer],
    targets: str,
    connection: Any,
    admin: str,
    other_create: Callable[[int, str], tuple[Any, Any, float]],
) -> None:
    """B: CAPTURES captures sent at once while GitHub is held. The GitHub handlers have their own
    GITHUB_THREAD_LIMIT threads (github_threads): only that many reach GitHub, the rest wait on
    the loop holding no thread, so the other organization's off-loop handler of another family is
    still answered (B, B2); a waiter that gets no thread within GITHUB_CAPACITY_WAIT_S answers a
    typed 503, and the held ones are unaffected (B3)."""
    # Trickling, so the GitHub client's own 30 s read timeout cannot free a held capture's thread
    # at the same moment the waiters' 30 s deadline expires (the pre-review's race).
    peer = TricklingPeer()
    peers.append(peer)
    routing["github"] = peer.port
    body = {"credential": "ghp_loop1b3", "repository_identity": "acme/widgets", "ref": "main"}
    answers: list[tuple[Any, Any, float]] = []
    retry_after: list[str | None] = []  # FTF-LOOP1B3-F1: each typed 503's Retry-After
    lock = threading.Lock()

    def capture() -> None:
        headers: dict[str, str] = {}
        got = request(
            port,
            "POST",
            f"{targets}/{connection}/github-source-snapshot",
            subject=admin,
            body=body,
            timeout=300,
            headers_out=headers,
        )
        with lock:
            answers.append(got)
            if got[0] == 503:
                retry_after.append(headers.get("retry-after"))

    senders = [threading.Thread(target=capture, daemon=True) for _ in range(CAPTURES)]
    began = time.monotonic()
    for sender in senders:
        sender.start()
    limit, wait = github_threads.GITHUB_THREAD_LIMIT, github_threads.GITHUB_CAPACITY_WAIT_S
    _until(lambda: github_threads._GATE.statistics().tasks_waiting >= CAPTURES - limit, 30)
    _until(lambda: peer.accepted >= limit, 15)
    time.sleep(0.5)
    waiting = github_threads._GATE.statistics().tasks_waiting
    threads = github_threads._THREADS.borrowed_tokens
    status, _, took = other_create(port, "budget")
    check(
        f"B {CAPTURES} captures in flight: {peer.accepted} reached GitHub (bound {limit}), "
        f"{waiting} wait for a GitHub thread; the other organization's dataset-source create "
        f"(another family, the shared default pool) answers {status} in {took:.2f} s",
        peer.accepted == limit
        and waiting == CAPTURES - limit
        and status == 201
        and took < IN_FLIGHT_S,
    )
    check(
        f"B2 the waiting requests hold no thread: {threads} GitHub threads are in use (bound "
        f"{limit}), the other {waiting} wait on the loop, and no answer has come back yet "
        f"({len(answers)})",
        threads == limit and not answers,
    )
    _until(lambda: len(answers) >= CAPTURES - limit, wait + 15)
    elapsed = time.monotonic() - began
    with lock:
        early = list(answers)
    typed = [a for a in early if a[0] == 503 and a[1] == {"detail": "github_capacity_exhausted"}]
    check(
        f"B3 after the {wait:.0f} s wait the {CAPTURES - limit} waiting captures answer a typed "
        f"503 github_capacity_exhausted ({len(typed)} of {len(early)}, at {elapsed:.1f} s), and "
        f"the {limit} held ones are unaffected: still held at GitHub ({peer.accepted} connections, "
        f"{github_threads._THREADS.borrowed_tokens} threads in use)",
        len(early) == CAPTURES - limit
        and len(typed) == CAPTURES - limit
        and wait <= elapsed < wait + 15
        and github_threads._THREADS.borrowed_tokens == limit,
    )
    check(
        f"B3 each typed 503 says when to retry (FTF-LOOP1B3-F1): Retry-After "
        f"{sorted(set(map(str, retry_after)))} on {len(retry_after)} answers",
        len(retry_after) == CAPTURES - limit
        and set(retry_after) == {str(github_threads.GITHUB_RETRY_AFTER_S)},
    )
    peer.release()
    for sender in senders:
        sender.join(60)
    held = [a for a in answers if a not in early]
    check(
        f"B3 once GitHub is released the {limit} held captures are answered too "
        f"({sorted(str(a[0]) for a in held)}), never a success or a hang",
        len(held) == limit and all(isinstance(a[0], int) and a[0] >= 400 for a in held),
    )


def _until(predicate: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _finish() -> None:
    if FAILURES:
        print(f"{CID} GitHub and target-connection handlers off the loop: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} GitHub and target-connection handlers off the loop: all checks passed")


if __name__ == "__main__":
    main()
