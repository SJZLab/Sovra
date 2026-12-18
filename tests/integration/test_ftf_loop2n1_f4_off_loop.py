#!/usr/bin/env python3
"""FTF-LOOP2N-1-F4 -- an Argilla user left without its identity row is adopted, on a real uvicorn
server and a real PostgreSQL 16 (as sovra_app), against a local Argilla (plain http, loopback) and
a local OpenBao KV.

The real review-queue router serves `respond`. The local Argilla keeps its users: `POST /users`
creates one, or answers the 409 a real server gives for an existing username; `GET /users` and
`GET /users/{id}` read them back with their keys. It knows no workspace route, so a respond that
gets past the reviewer's identity answers the route's typed 409 `argilla_rejected` there -- the
mark that its identity was bound. Each case uses its own reviewer (organization admins, fresh).

O  the orphan: the first respond's OpenBao write of the new key FAILS (503
   `argilla_credential_unavailable`; Argilla holds the user, no identity row). A later respond by
   the same reviewer ADOPTS that user -- its key written once to its own path, one identity row
   bound to that user -- and gets past its identity. Never a repeated retryable answer, never 403.
R  the race: two first responds by one reviewer at once, the key write held WRITE_HOLD_S (longer
   than the loser's poll). Both get past their identity; one identity row; neither answers 403.
G  a user that conflicts on create but cannot be found (twice): 409 `reviewer_identity_orphaned`,
   no row, nothing written.
W  a user under the reviewer's own username with another role (not the Factory's annotator): 409
   `reviewer_identity_orphaned`, never adopted, no row, nothing written.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2n1_f4_off_loop.py
"""

from __future__ import annotations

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
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.reviews import argilla_identity_store as identities  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP2N-1-F4"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.reviews.argilla_identity_store",
    "apps.api.app.reviews.review_queue_routes",
    "packages.integrations.argilla.client",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
WRITE_HOLD_S = 3.0


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


f1 = _load("test_ftf_loop2n1_f1_off_loop.py")  # the request helper, seeding modules
p1, b2, n1 = f1.p1, f1.b2, f1.n1
ISSUER, TOKEN = b2.ISSUER, b2.TOKEN


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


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
    """A local OpenBao KV v2: the scope's Argilla owner key; reviewer key writes, which can be set
    to fail (500) or to be held."""

    fail = False
    hold_s = 0.0
    written: list[str] = []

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
        if not self.path.startswith("/v1/secret/data/argilla-reviewers/"):
            self._json(404, {"errors": []})
        elif type(self).fail:
            self._json(500, {"errors": ["storage unavailable"]})
        else:
            time.sleep(type(self).hold_s)
            type(self).written.append(self.path)
            self._json(200, {"data": {"version": 1}})


class Argilla(_Json):
    """A local Argilla that keeps its users. A username in `ghosts` conflicts on create but is
    never listed (gone between the conflict and the lookup)."""

    lock = threading.Lock()
    users: dict[str, dict[str, str]] = {}
    creates: dict[str, int] = {}
    ghosts: set[str] = set()
    memberships: dict[str, list[dict[str, str]]] = {}

    def do_POST(self) -> None:  # noqa: N802
        body = self._read()
        if self.path != "/api/v1/users":
            self._json(404, {"detail": "not here"})
            return
        name = body["username"]
        with type(self).lock:
            type(self).creates[name] = type(self).creates.get(name, 0) + 1
            taken = name in type(self).users or name in type(self).ghosts
            if not taken:
                user = {
                    "id": str(uuid.uuid4()),
                    "username": name,
                    "role": body["role"],
                    "api_key": "reviewer-key-" + uuid.uuid4().hex,
                }
                type(self).users[name] = user
        if taken:
            self._json(409, {"detail": {"code": "argilla.api.errors::NotUniqueError"}})
        else:
            self._json(200, user)

    def do_GET(self) -> None:  # noqa: N802
        users = list(type(self).users.values())
        if self.path == "/api/v1/me/workspaces":
            # under a user's own key, that user's memberships (argilla-server's non-owner view)
            key = self.headers.get("X-Argilla-Api-Key")
            me = next((u for u in users if u["api_key"] == key), None)
            if me is None:
                self._json(401, {"detail": "unauthorized"})
                return
            self._json(200, {"items": type(self).memberships.get(me["id"], [])})
            return
        if self.path == "/api/v1/users":
            self._json(200, {"items": users})
            return
        for user in users:
            if self.path == f"/api/v1/users/{user['id']}":
                self._json(200, user)
                return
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
    a, _b = n1._orgs(owner, suffix)
    bao = ThreadingHTTPServer(("127.0.0.1", 0), Bao)
    argilla = ThreadingHTTPServer(("127.0.0.1", 0), Argilla)
    for server in (bao, argilla):
        threading.Thread(target=server.serve_forever, daemon=True).start()

    app = FastAPI()
    app.include_router(
        build_review_queue_router(
            factory,
            principal_resolver=b2.principal_from_header,
            role_lookup=build_role_lookup(factory),
            openbao_factory=lambda: OpenBaoConfig(
                address=f"http://127.0.0.1:{bao.server_address[1]}", token=TOKEN
            ),
            storage_factory=b2._seed_storage,
            argilla_policy_factory=lambda: b2.loopback_policy("l2n1f4", {"http"}),
        )
    )
    ids = b2._seed(factory, a["org"], a["project"], suffix)
    reviewers = {case: f"reviewer-{case}-{suffix}" for case in ("o", "r", "g", "w", "m")}
    with Session(owner) as session:
        for subject in reviewers.values():
            grant_membership(
                session,
                organization_id=a["org"],
                issuer=ISSUER,
                subject=subject,
                role="organization_admin",
            )
        session.commit()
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
        conn.execute(
            text(
                "UPDATE component_bindings SET approved_endpoint = :u WHERE id = "
                "(SELECT s.component_binding_id FROM argilla_review_scopes s "
                "JOIN review_queues q ON q.scope_id = s.id WHERE q.id = :q)"
            ),
            {"u": f"http://127.0.0.1:{argilla.server_address[1]}", "q": ids["queue"]},
        )
    responses = (
        f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews/{ids['queue']}/responses"
    )
    port = 0

    def respond(subject: str, n: int) -> tuple[Any, Any, dict[str, str], float]:
        return f1.call(
            port,
            "POST",
            responses,
            subject=subject,
            body={"record_id": f"rec-{n}", "decision": "accept", "expected_version": 0},
        )

    def name_of(case: str) -> str:
        return identities._username_for(a["org"], ISSUER, reviewers[case])

    def rows(case: str) -> list[Any]:
        with owner.connect() as conn:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, false)"),
                {"o": str(a["org"])},
            )
            return list(
                conn.execute(
                    text(
                        "SELECT argilla_user_id, credential_secret_ref FROM "
                        "argilla_reviewer_identities WHERE organization_id = :o AND subject = :s"
                    ),
                    {"o": a["org"], "s": reviewers[case]},
                ).all()
            )

    def written(case: str) -> list[str]:
        user = Argilla.users.get(name_of(case))
        return [p for p in Bao.written if user and p.endswith("/" + user["id"])]

    bound = (409, {"detail": "argilla_rejected"})  # past the identity, at the workspace route
    orphaned = (409, {"detail": "reviewer_identity_orphaned"})
    try:
        with p1._running_app(app) as base:
            port = int(base.rsplit(":", 1)[1])

            # O: the key write fails, then a later respond adopts the user.
            Bao.fail = True
            first = respond(reviewers["o"], 0)
            Bao.fail = False
            created = Argilla.users.get(name_of("o"))
            rows_between = rows("o")
            second = respond(reviewers["o"], 1)
            third = respond(reviewers["o"], 2)
            after = rows("o")
            check(
                f"O the first respond's key write fails: {first[:2]}; Argilla holds the user "
                f"({bool(created)}), identity rows {len(rows_between)}. A later respond: "
                f"{second[:2]}, then {third[:2]}; rows {len(after)} bound to the Argilla user "
                f"({bool(after) and after[0][0] == (created or {}).get('id')}); key writes to "
                f"its path {len(written('o'))}; creates {Argilla.creates.get(name_of('o'))}",
                first[:2] == (503, {"detail": "argilla_credential_unavailable"})
                and created is not None
                and rows_between == []
                and second[:2] == bound
                and third[:2] == bound
                and len(after) == 1
                and after[0][0] == created["id"]
                and len(written("o")) == 1
                and Argilla.creates.get(name_of("o")) == 2,
            )

            # R: two first responds at once, the key write held.
            Bao.hold_s = WRITE_HOLD_S
            with ThreadPoolExecutor(max_workers=2) as pool:
                race = [pool.submit(respond, reviewers["r"], n) for n in (3, 4)]
                answers = [f.result(timeout=90) for f in race]
            Bao.hold_s = 0.0
            check(
                f"R two first responds at once: {[r[:2] for r in answers]}; identity rows "
                f"{len(rows('r'))}; key writes to the user's path {len(written('r'))}; creates "
                f"{Argilla.creates.get(name_of('r'))}",
                all(r[:2] == bound for r in answers)
                and len(rows("r")) == 1
                and len(written("r")) == 2
                and Argilla.creates.get(name_of("r")) == 2,
            )

            # G: a user that conflicts but is never found.
            Argilla.ghosts.add(name_of("g"))
            ghost = respond(reviewers["g"], 5)
            check(
                f"G a user that conflicts but cannot be found: {ghost[:2]} (Retry-After "
                f"{ghost[2].get('retry-after')}); creates {Argilla.creates.get(name_of('g'))}; "
                f"rows {len(rows('g'))}",
                ghost[:2] == orphaned
                and "retry-after" not in ghost[2]
                and Argilla.creates.get(name_of("g")) == 2
                and rows("g") == [],
            )

            # W: a user under the reviewer's username with another role.
            Argilla.users[name_of("w")] = {
                "id": str(uuid.uuid4()),
                "username": name_of("w"),
                "role": "admin",
                "api_key": "someone-elses-key",
            }
            before = list(Bao.written)
            wrong = respond(reviewers["w"], 6)
            check(
                f"W a user with another role under the reviewer's username: {wrong[:2]}; rows "
                f"{len(rows('w'))}; key writes {len(Bao.written) - len(before)}",
                wrong[:2] == orphaned and rows("w") == [] and Bao.written == before,
            )

            # M: an annotator under the reviewer's username that already belongs to a workspace.
            member_id = str(uuid.uuid4())
            Argilla.users[name_of("m")] = {
                "id": member_id,
                "username": name_of("m"),
                "role": "annotator",
                "api_key": "member-key",
            }
            Argilla.memberships[member_id] = [{"id": str(uuid.uuid4()), "name": "foreign-ws"}]
            before = list(Bao.written)
            joined = respond(reviewers["m"], 7)
            check(
                f"M an annotator already in a workspace under the reviewer's username: "
                f"{joined[:2]}; rows {len(rows('m'))}; key writes {len(Bao.written) - len(before)}",
                joined[:2] == orphaned and rows("m") == [] and Bao.written == before,
            )
    finally:
        bao.shutdown()
        argilla.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} orphaned Argilla users adopted: {len(FAILURES)} failed", flush=True)
        for failure in FAILURES:
            print(f"  - {failure}", flush=True)
        sys.exit(1)
    print(f"{CID} orphaned Argilla users adopted: all checks passed", flush=True)


if __name__ == "__main__":
    main()
