#!/usr/bin/env python3
"""FTF-LOOP2N-1-F1 -- every Argilla-reaching review handler on the Argilla handlers' own bounded
threads, and a concurrent first respond answered as retryable, on a real uvicorn server and a
real PostgreSQL 16 (as sovra_app).

The real review-queue and review-export routers (and the project router, for a request on the
shared limiter) run on a real uvicorn loop with the real membership table and role lookup.

H  one case per handler this slice moves (create_queue, create_export, list_items, reconcile,
   sync_reviewers): the handler's OpenBao peer is HELD at the transport boundary (FTF-LOOP1B2's
   `HeldPeer`), the request reaches it, and meanwhile the other organization is answered within
   IN_FLIGHT_S; once released it fails with its typed code, never a success or a hang.
K  one bound for all of them: with the wait shortened to CAPACITY_WAIT_S, four held responds and
   four held create_queue calls fill the eight Argilla threads; a list_items past the bound
   answers 503 `argilla_capacity_exhausted` at the wait without reaching the peer, while the
   other organization's project create (the shared default limiter) answers 201.
R  the F3 race, against a local Argilla (plain http, loopback) and a local OpenBao KV: two first
   responds by one reviewer not yet provisioned, at once. Argilla creates the user for the first
   and answers the second 409 (the username is the identity's own hash); the winner's OpenBao
   write of the new key is held WRITE_HOLD_S, longer than the loser's 1 s poll. The loser answers
   503 `reviewer_identity_pending` with Retry-After 5 -- never 403 `reviewer_not_authorized` --
   and the winner is not refused; exactly one identity row is written.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2n1_f1_off_loop.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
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

from fastapi import FastAPI  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup  # noqa: E402
from app.projects.project_routes import build_project_router  # noqa: E402
from app.reviews import argilla_identity_store as identities  # noqa: E402
from app.reviews import argilla_threads  # noqa: E402
from app.reviews.review_export_routes import build_review_export_router  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP2N-1-F1"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.reviews.review_queue_routes",
    "apps.api.app.reviews.review_export_routes",
    "apps.api.app.reviews.argilla_threads",
    "apps.api.app.reviews.argilla_identity_store",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
IN_FLIGHT_S = 2.0
CAPACITY_WAIT_S = 3.0
WRITE_HOLD_S = 3.0


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0501_p1_dataset_uploads.py")
b2 = _load("test_ftf_loop1b2_off_loop.py")  # HeldPeer, the review seeding
n1 = _load("test_ftf_loop2n1_off_loop.py")  # the two organizations
TOKEN = b2.TOKEN


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def call(
    port: int,
    method: str,
    path: str,
    *,
    subject: str,
    body: object = None,
    headers: dict[str, str] | None = None,
    timeout: float = 90,
) -> tuple[Any, Any, dict[str, str], float]:
    began = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(
            method,
            path,
            body=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Subject": subject, **(headers or {})},
        )
        response = conn.getresponse()
        raw = response.read()
        got = {k.lower(): v for k, v in response.getheaders()}
        try:
            payload: Any = json.loads(raw or b"null")
        except ValueError:
            payload = raw[:120]
        return response.status, payload, got, time.monotonic() - began
    except TimeoutError:
        return "timeout", None, {}, time.monotonic() - began
    finally:
        conn.close()


class _Json(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"null")


class Bao(_Json):
    """A local OpenBao KV v2: the scope's Argilla owner key; reviewer keys written (each write held
    WRITE_HOLD_S, so the race's winner is still writing when the loser's poll ends)."""

    writes: list[float] = []

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("X-Vault-Token") != TOKEN:
            self._json(403, {"errors": ["permission denied"]})
        elif self.path == "/v1/secret/data/argilla":
            self._json(
                200, {"data": {"data": {"api_key": "owner-key"}, "metadata": {"version": 1}}}
            )
        else:
            self._json(404, {"errors": []})

    def do_POST(self) -> None:  # noqa: N802
        self._read()
        if self.path.startswith("/v1/secret/data/argilla-reviewers/"):
            type(self).writes.append(time.monotonic())
            time.sleep(WRITE_HOLD_S)
            self._json(200, {"data": {"version": 1}})
        else:
            self._json(404, {"errors": []})


class Argilla(_Json):
    """A local Argilla: the first `POST /users` for a username creates it, any later one is the
    409 a real server answers for an existing username. Anything else is unknown (404)."""

    lock = threading.Lock()
    users: dict[str, int] = {}

    def do_POST(self) -> None:  # noqa: N802
        body = self._read()
        if self.path != "/api/v1/users":
            self._json(404, {"detail": "not here"})
            return
        with type(self).lock:
            seen = type(self).users.get(body["username"], 0)
            type(self).users[body["username"]] = seen + 1
        if seen:
            self._json(409, {"detail": {"code": "argilla.api.errors::NotUniqueError"}})
        else:
            self._json(
                200,
                {
                    "id": str(uuid.uuid4()),
                    "username": body["username"],
                    "role": body["role"],
                    "api_key": "reviewer-key-" + uuid.uuid4().hex,
                },
            )

    def do_GET(self) -> None:  # noqa: N802
        self._json(404, {"detail": "not here"})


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
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    a, b = n1._orgs(owner, suffix)
    routing: dict[str, int] = {"argilla_bao": 9}

    def argilla_bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['argilla_bao']}", token=TOKEN)

    common: dict[str, Any] = {
        "principal_resolver": b2.principal_from_header,
        "role_lookup": build_role_lookup(factory),
    }
    argilla_policy = lambda: b2.loopback_policy("l2n1f1-argilla", {"http", "https"})  # noqa: E731
    app = FastAPI()
    for build in (build_review_queue_router, build_review_export_router):
        app.include_router(
            build(
                factory,
                openbao_factory=argilla_bao,
                storage_factory=b2._seed_storage,
                argilla_policy_factory=argilla_policy,
                **common,
            )
        )
    app.include_router(build_project_router(factory, **common))

    ids = b2._seed(factory, a["org"], a["project"], suffix)
    with owner.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"),
            {"o": str(a["org"])},
        )
        for n in range(10):
            conn.execute(
                text(
                    "INSERT INTO review_items (organization_id, queue_id, record_id, "
                    "batch_position, group_id, record_sha256, fields_sha256) VALUES "
                    "(:o, :q, :r, :n, :h, :h, :h)"
                ),
                {"o": a["org"], "q": ids["queue"], "r": f"rec-{n}", "n": n, "h": "0" * 64},
            )
        # The reviewer sync walks the scope's members: one member, so it reaches the endpoint.
        scope = conn.execute(
            text("SELECT scope_id FROM review_queues WHERE id = :q"), {"q": ids["queue"]}
        ).scalar_one()
    reviews = f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews"
    queue = f"{reviews}/{ids['queue']}"
    other_read = f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews"
    other_create = f"/api/v1/organizations/{b['org']}/projects"

    port = 0  # set once the server is up; the helpers below read it at call time

    def respond(n: int, subject: str | None = None) -> tuple[Any, Any, dict[str, str], float]:
        return call(
            port,
            "POST",
            f"{queue}/responses",
            subject=subject or a["admin"],
            body={"record_id": f"rec-{n}", "decision": "accept", "expected_version": 0},
        )

    def create_queue() -> tuple[Any, Any, dict[str, str], float]:
        return call(
            port, "POST", reviews, subject=a["admin"], body={"dataset_id": str(ids["dataset"])}
        )

    cases: list[tuple[str, Any]] = [
        ("create_queue", create_queue),
        (
            "create_export",
            lambda: call(
                port,
                "POST",
                f"{queue}/exports",
                subject=a["admin"],
                body={"target_purpose": "training", "dataset_name": f"l2n1f1-{suffix}"},
                headers={"Idempotency-Key": f"l2n1f1-{suffix}"},
            ),
        ),
        ("list_items", lambda: call(port, "GET", f"{queue}/items", subject=a["admin"])),
        (
            "reconcile",
            lambda: call(port, "POST", f"{queue}/reconcile", subject=a["admin"], body={}),
        ),
        (
            "sync_reviewers",
            lambda: call(port, "POST", f"{reviews}/reviewers/sync", subject=a["admin"], body={}),
        ),
    ]

    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])

        # H: each moved handler with its OpenBao peer held.
        for label, send in cases:
            peer = b2.HeldPeer()
            routing["argilla_bao"] = peer.port
            answers: list[Any] = []
            sender = threading.Thread(target=lambda s=send, out=answers: out.append(s()))
            sender.start()
            reached = b2._until(lambda p=peer: p.accepted >= 1, 15)
            time.sleep(0.3)
            other = call(port, "GET", other_read, subject=b["admin"], timeout=10)
            check(
                f"H {label}: the held request reached its OpenBao peer ({peer.accepted}); the "
                f"other organization is answered {other[0]} in {other[3]:.2f}s",
                reached and other[0] == 200 and other[3] < IN_FLIGHT_S,
            )
            peer.close()
            sender.join(90)
            answer = answers[0] if answers else ("no answer", None, {}, 0.0)
            check(
                f"H {label}: released, it fails with its typed code ({answer[0]} {answer[1]})",
                answer[0] == 503
                and isinstance(answer[1], dict)
                and answer[1].get("detail") == "argilla_credential_unavailable",
            )

        # K: four responds and four create_queue fill the one gate; list_items is refused.
        saved_wait = argilla_threads.ARGILLA_CAPACITY_WAIT_S
        argilla_threads.ARGILLA_CAPACITY_WAIT_S = CAPACITY_WAIT_S  # type: ignore[misc]
        peer = b2.HeldPeer()
        routing["argilla_bao"] = peer.port
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                held = [pool.submit(respond, n) for n in range(4)]
                held += [pool.submit(create_queue) for _ in range(4)]
                filled = b2._until(lambda: peer.accepted >= 8, 20)
                ninth: list[Any] = []
                nine = threading.Thread(
                    target=lambda: ninth.append(
                        call(port, "GET", f"{queue}/items", subject=a["admin"], timeout=30)
                    )
                )
                nine.start()
                time.sleep(0.5)
                create = call(
                    port,
                    "POST",
                    other_create,
                    subject=b["admin"],
                    body={
                        "workspace_id": str(b["space"]),
                        "name": f"l2n1f1-k-{suffix}",
                        "project_type": "generic_model_tuning",
                    },
                )
                nine.join(30)
                at_ninth = peer.accepted
                peer.close()
                released = [f.result(timeout=90) for f in held]
            n9 = ninth[0] if ninth else ("no answer", None, {}, 0.0)
            check(
                f"K four responds and four create_queue fill the gate ({filled}, {at_ninth} peer "
                f"connections); list_items past the bound answers {n9[0]} {n9[1]} after "
                f"{n9[3]:.2f}s (wait {CAPACITY_WAIT_S}s); the other organization's project "
                f"create answers {create[0]} in {create[3]:.2f}s",
                filled
                and at_ninth == 8
                and n9[0] == 503
                and n9[1] == {"detail": "argilla_capacity_exhausted"}
                and CAPACITY_WAIT_S - 0.2 <= n9[3] < CAPACITY_WAIT_S + 3
                and create[0] == 201
                and create[3] < IN_FLIGHT_S,
            )
            check(
                f"K released, the eight fail with their typed code "
                f"({sorted({(r[0], str(r[1])) for r in released})})",
                len(released) == 8
                and all(
                    r[0] == 503 and r[1] == {"detail": "argilla_credential_unavailable"}
                    for r in released
                ),
            )
        finally:
            argilla_threads.ARGILLA_CAPACITY_WAIT_S = saved_wait  # type: ignore[misc]
            peer.close()

        # R: the F3 race against a local Argilla and OpenBao.
        bao = ThreadingHTTPServer(("127.0.0.1", 0), Bao)
        argilla = ThreadingHTTPServer(("127.0.0.1", 0), Argilla)
        for server in (bao, argilla):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        routing["argilla_bao"] = bao.server_address[1]
        with owner.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, true)"),
                {"o": str(a["org"])},
            )
            conn.execute(
                text(
                    "UPDATE component_bindings SET approved_endpoint = :u WHERE id = "
                    "(SELECT component_binding_id FROM argilla_review_scopes WHERE id = :s)"
                ),
                {"u": f"http://127.0.0.1:{argilla.server_address[1]}", "s": scope},
            )
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                race = [pool.submit(respond, n) for n in (5, 6)]
                answers = [f.result(timeout=90) for f in race]
        finally:
            bao.shutdown()
            argilla.shutdown()
        statuses = sorted(str(r[0]) for r in answers)
        pending = [
            r for r in answers if r[0] == 503 and r[1] == {"detail": "reviewer_identity_pending"}
        ]
        refused = [r for r in answers if r[0] == 403]
        with owner.connect() as conn:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, false)"),
                {"o": str(a["org"])},
            )
            rows = conn.execute(
                text(
                    "SELECT count(*) FROM argilla_reviewer_identities WHERE organization_id = :o "
                    "AND subject = :s"
                ),
                {"o": a["org"], "s": a["admin"]},
            ).scalar_one()
        loser = pending[0] if pending else None
        check(
            f"R two first responds at once ({statuses}; Argilla users created "
            f"{dict(Argilla.users)}; {len(Bao.writes)} OpenBao write(s) held {WRITE_HOLD_S}s): "
            f"the loser answers {loser[0] if loser else None} {loser[1] if loser else None} with "
            f"Retry-After {loser[2].get('retry-after') if loser else None} after "
            f"{loser[3] if loser else 0:.2f}s; refused 403: {len(refused)}; identity rows {rows}",
            len(pending) == 1
            and pending[0][2].get("retry-after") == "5"
            # The loser's poll sleeps (attempts - 1) x delay before giving up.
            and pending[0][3]
            >= (identities._CONFLICT_POLL_ATTEMPTS - 1) * identities._CONFLICT_POLL_DELAY_SECONDS
            and not refused
            # The winner got past its identity and met the fake's missing workspace endpoint.
            and [r for r in answers if r is not pending[0]][0][:2]
            == (409, {"detail": "argilla_rejected"})
            and rows == 1
            and len(Bao.writes) == 1
            and list(Argilla.users.values()) == [2],
        )


def _finish() -> None:
    if FAILURES:
        print(f"{CID} Argilla handlers on the gate: {len(FAILURES)} failed", flush=True)
        for failure in FAILURES:
            print(f"  - {failure}", flush=True)
        sys.exit(1)
    print(f"{CID} Argilla handlers on the gate: all checks passed", flush=True)


if __name__ == "__main__":
    main()
