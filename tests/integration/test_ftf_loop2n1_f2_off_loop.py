#!/usr/bin/env python3
"""FTF-LOOP2N-1-F2 -- no pooled database connection waits on Argilla's DNS or OpenBao, and a
binding that changes meanwhile refuses the write, on a real uvicorn server and a real
PostgreSQL 16 (as sovra_app).

The real review-queue and review-export routers run on a real uvicorn loop; the scope's binding
points at a local Argilla that records every request, and its owner key is read from a local
OpenBao whose answer can be held.

I  eight responds held at the OpenBao read fill the Argilla gate. During the hold no sovra_app
   connection is `idle in transaction` (each held respond read its binding and closed its
   session first), and fifteen concurrent requests of the other organization all answer 200
   within IN_FLIGHT_S. Released, every held respond answers a typed code, never a hang.
C  a respond held at the OpenBao read while its scope's binding is edited answers 409
   `argilla_binding_changed` once released: Argilla receives nothing, no response row exists.
E  the same for an export: 409 `argilla_binding_changed`, no export row, nothing sent to Argilla.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2n1_f2_off_loop.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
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
from app.reviews.review_export_routes import build_review_export_router  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP2N-1-F2"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.reviews.review_queue_routes",
    "apps.api.app.reviews.review_export_routes",
    # FTF-LOOP2N-1-F4's and F5's live proofs, run from this step:
    "apps.api.app.reviews.argilla_identity_store",
    "packages.integrations.argilla.client",
    "apps.api.app.reviews.argilla_threads",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
IN_FLIGHT_S = 2.0
HELD = 8
OTHERS = 15


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


f1 = _load("test_ftf_loop2n1_f1_off_loop.py")
p1, b2, n1, call = f1.p1, f1.b2, f1.n1, f1.call
TOKEN = b2.TOKEN


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, *_a: Any) -> None:
        return None

    def _json(self, status: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Bao(_Quiet):
    """A local OpenBao KV v2 whose owner-key read waits while `gate` is clear."""

    gate = threading.Event()
    lock = threading.Lock()
    reached = 0

    def do_GET(self) -> None:  # noqa: N802
        with type(self).lock:
            type(self).reached += 1
        type(self).gate.wait(60)
        if self.headers.get("X-Vault-Token") != TOKEN:
            self._json(403, {"errors": ["permission denied"]})
        elif self.path == "/v1/secret/data/argilla":
            self._json(
                200, {"data": {"data": {"api_key": "owner-key"}, "metadata": {"version": 1}}}
            )
        else:
            self._json(404, {"errors": []})


class Argilla(_Quiet):
    """A local Argilla that records every request and answers none of them usefully."""

    seen: list[tuple[str, str]] = []

    def _any(self) -> None:
        type(self).seen.append((self.command, self.path))
        self._json(404, {"detail": "not here"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any  # noqa: N815


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-200:]})", result.returncode == 0)
    if result.returncode == 0:
        _run(migration_url, p1._app_role_url(migration_url, app_password))
        # The later slices' live proofs run in this same CI step (one step for the slices keeps
        # ci.yml under GitHub's workflow size limit):
        # tests/integration/test_ftf_loop2n1_f4_off_loop.py,
        # tests/integration/test_ftf_loop2n1_f5_off_loop.py
        import subprocess

        for slice_id in ("f4", "f5"):
            done = subprocess.run(
                [sys.executable, str(HERE / f"test_ftf_loop2n1_{slice_id}_off_loop.py")],
                capture_output=True,
                text=True,
            )
            print(done.stdout, end="", flush=True)
            check(
                f"FTF-LOOP2N-1-{slice_id.upper()}'s live proof passes (rc {done.returncode})",
                done.returncode == 0,
            )
    _finish()


def _run(migration_url: str, app_url: str) -> None:
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    a, b = n1._orgs(owner, suffix)
    bao = ThreadingHTTPServer(("127.0.0.1", 0), Bao)
    argilla = ThreadingHTTPServer(("127.0.0.1", 0), Argilla)
    for server in (bao, argilla):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    bao_url = f"http://127.0.0.1:{bao.server_address[1]}"
    common: dict[str, Any] = {
        "principal_resolver": b2.principal_from_header,
        "role_lookup": build_role_lookup(factory),
    }
    app = FastAPI()
    for build in (build_review_queue_router, build_review_export_router):
        app.include_router(
            build(
                factory,
                openbao_factory=lambda: OpenBaoConfig(address=bao_url, token=TOKEN),
                storage_factory=b2._seed_storage,
                argilla_policy_factory=lambda: b2.loopback_policy("l2n1f2", {"http", "https"}),
                **common,
            )
        )

    ids = b2._seed(factory, a["org"], a["project"], suffix)

    def as_org(conn: Any) -> None:
        conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"),
            {"o": str(a["org"])},
        )

    binding_sql = (
        "UPDATE component_bindings SET {col} = :v WHERE id = "
        "(SELECT s.component_binding_id FROM argilla_review_scopes s "
        "JOIN review_queues q ON q.scope_id = s.id WHERE q.id = :q)"
    )

    def set_binding(col: str, value: str) -> None:
        with owner.begin() as conn:
            as_org(conn)
            conn.execute(text(binding_sql.format(col=col)), {"v": value, "q": ids["queue"]})

    with owner.begin() as conn:
        as_org(conn)
        for n in range(12):
            conn.execute(
                text(
                    "INSERT INTO review_items (organization_id, queue_id, record_id, "
                    "batch_position, group_id, record_sha256, fields_sha256) VALUES "
                    "(:o, :q, :r, :n, :h, :h, :h)"
                ),
                {"o": a["org"], "q": ids["queue"], "r": f"rec-{n}", "n": n, "h": "0" * 64},
            )
    set_binding("approved_endpoint", f"http://127.0.0.1:{argilla.server_address[1]}")
    secret_ref = "openbao://secret/argilla/api_key"

    def count(sql: str, **params: Any) -> int:
        with owner.begin() as conn:
            as_org(conn)
            return int(conn.execute(text(sql), params).scalar_one())

    reviews = f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews"
    queue = f"{reviews}/{ids['queue']}"
    other_read = f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews"
    port = 0  # set once the server is up; the helpers below read it at call time

    def respond(n: int) -> tuple[Any, Any, dict[str, str], float]:
        return call(
            port,
            "POST",
            f"{queue}/responses",
            subject=a["admin"],
            body={"record_id": f"rec-{n}", "decision": "accept", "expected_version": 0},
        )

    def hold(expected: int) -> bool:
        return b2._until(lambda: Bao.reached >= expected, 20)

    try:
        with p1._running_app(app) as base:
            port = int(base.rsplit(":", 1)[1])

            # I: eight held responds keep no connection idle in a transaction.
            Bao.gate.clear()
            Bao.reached = 0
            with ThreadPoolExecutor(max_workers=HELD + OTHERS) as pool:
                held = [pool.submit(respond, n) for n in range(HELD)]
                filled = hold(HELD)
                b2._until(lambda: False, 0.3)
                idle = b2._idle_in_transaction(owner)
                others = [
                    pool.submit(call, port, "GET", other_read, subject=b["admin"], timeout=10)
                    for _ in range(OTHERS)
                ]
                other_answers = [f.result(timeout=30) for f in others]
                idle_after = b2._idle_in_transaction(owner)
                Bao.gate.set()
                released = [f.result(timeout=90) for f in held]
            slowest = max(r[3] for r in other_answers)
            check(
                f"I {HELD} responds held at the OpenBao read ({filled}, {Bao.reached} reads): "
                f"sovra_app idle in transaction {idle} then {idle_after}; {OTHERS} other-"
                f"organization reads answer {sorted({r[0] for r in other_answers})}, slowest "
                f"{slowest:.2f}s",
                filled
                and idle == 0
                and idle_after == 0
                and all(r[0] == 200 for r in other_answers)
                and slowest < IN_FLIGHT_S,
            )
            check(
                f"I released, every held respond answers a typed code "
                f"({sorted({(r[0], str(r[1])) for r in released})})",
                len(released) == HELD
                and all(
                    isinstance(r[0], int)
                    and r[0] >= 400
                    and isinstance(r[1], dict)
                    and isinstance(r[1].get("detail"), str)
                    for r in released
                ),
            )

            # C: the binding changes while a respond waits on OpenBao.
            Bao.gate.clear()
            Bao.reached = 0
            Argilla.seen.clear()
            rows_before = count(
                "SELECT count(*) FROM review_responses r JOIN review_items i "
                "ON i.id = r.item_id WHERE i.record_id = 'rec-10'"
            )
            answer: list[Any] = []
            sender = threading.Thread(target=lambda: answer.append(respond(10)))
            sender.start()
            reached = hold(1)
            set_binding("secret_reference", secret_ref + "-rotated")
            Bao.gate.set()
            sender.join(90)
            got = answer[0] if answer else ("no answer", None, {}, 0.0)
            rows_after = count(
                "SELECT count(*) FROM review_responses r JOIN review_items i "
                "ON i.id = r.item_id WHERE i.record_id = 'rec-10'"
            )
            check(
                f"C a binding edited during a held respond ({reached}): {got[0]} {got[1]}; "
                f"Argilla requests {Argilla.seen}; response rows {rows_before} -> {rows_after}",
                reached
                and (got[0], got[1]) == (409, {"detail": "argilla_binding_changed"})
                and Argilla.seen == []
                and rows_after == rows_before == 0,
            )
            set_binding("secret_reference", secret_ref)

            # E: the binding changes while an export waits on OpenBao.
            Bao.gate.clear()
            Bao.reached = 0
            Argilla.seen.clear()
            key = f"l2n1f2-{suffix}"
            answer.clear()
            sender = threading.Thread(
                target=lambda: answer.append(
                    call(
                        port,
                        "POST",
                        f"{queue}/exports",
                        subject=a["admin"],
                        body={"target_purpose": "training", "dataset_name": key},
                        headers={"Idempotency-Key": key},
                    )
                )
            )
            sender.start()
            reached = hold(1)
            set_binding("approved_endpoint", f"http://127.0.0.1:{argilla.server_address[1]}/")
            Bao.gate.set()
            sender.join(90)
            got = answer[0] if answer else ("no answer", None, {}, 0.0)
            exports = count("SELECT count(*) FROM review_exports WHERE idempotency_key = :k", k=key)
            check(
                f"E a binding edited during a held export ({reached}): {got[0]} {got[1]}; "
                f"Argilla requests {Argilla.seen}; export rows {exports}",
                reached
                and (got[0], got[1]) == (409, {"detail": "argilla_binding_changed"})
                and Argilla.seen == []
                and exports == 0,
            )
    finally:
        Bao.gate.set()
        bao.shutdown()
        argilla.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} binding resolved off the session: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} binding resolved off the session: all checks passed")


if __name__ == "__main__":
    main()
