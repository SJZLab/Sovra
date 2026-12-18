#!/usr/bin/env python3
"""FTF-LOOP2N-1-F5 -- the Argilla gate's slots shared fairly between organizations and between
bulk and interactive work, on a real uvicorn server and a real PostgreSQL 16 (as sovra_app).

The real review routers run on a real uvicorn loop. Organization A's requests are held at the
OpenBao read of a local OpenBao (FTF-LOOP2N-1-F2's held peer), so each keeps its Argilla slot;
the wait is shortened to CAPACITY_WAIT_S.

B  organization A holds two bulk calls (queue creates): its third bulk call (a reconcile) answers
   503 `argilla_capacity_exhausted` with `Retry-After: 5` at the wait, never reaching OpenBao,
   while organization B's bulk call is served at once.
O  organization A holds four responds: its fifth answers 503 with `Retry-After: 5` at the wait,
   while organization B's item read is served at once. Released, every held call answers a typed
   code, never a hang.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2n1_f5_off_loop.py
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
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
from app.reviews import argilla_threads  # noqa: E402
from app.reviews.review_export_routes import build_review_export_router  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP2N-1-F5"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.reviews.argilla_threads",
    "apps.api.app.reviews.review_queue_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
CAPACITY_WAIT_S = 3.0
SERVED_S = 2.0


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


f2 = _load("test_ftf_loop2n1_f2_off_loop.py")  # Bao (held owner-key read), Argilla, helpers
p1, b2, n1, call = f2.p1, f2.b2, f2.n1, f2.call
Bao, Argilla = f2.Bao, f2.Argilla
TOKEN = b2.TOKEN


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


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
                argilla_policy_factory=lambda: b2.loopback_policy("l2n1f5", {"http", "https"}),
                **common,
            )
        )
    ids = b2._seed(factory, a["org"], a["project"], suffix)
    with owner.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"),
            {"o": str(a["org"])},
        )
        for n in range(6):
            conn.execute(
                text(
                    "INSERT INTO review_items (organization_id, queue_id, record_id, "
                    "batch_position, group_id, record_sha256, fields_sha256) VALUES "
                    "(:o, :q, :r, :n, :h, :h, :h)"
                ),
                {"o": a["org"], "q": ids["queue"], "r": f"rec-{n}", "n": n, "h": "0" * 64},
            )
    reviews = f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews"
    queue = f"{reviews}/{ids['queue']}"
    reviews_b = f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews"
    missing_b = f"{reviews_b}/{uuid.uuid4()}"
    port = 0  # set once the server is up; the helpers below read it at call time

    def send(method: str, path: str, subject: str, body: object = None) -> Any:
        return call(port, method, path, subject=subject, body=body, timeout=60)

    def refused(answer: Any) -> bool:
        return (
            answer[0] == 503
            and answer[1] == {"detail": "argilla_capacity_exhausted"}
            and answer[2].get("retry-after") == "5"
            and CAPACITY_WAIT_S - 0.2 <= answer[3] < CAPACITY_WAIT_S + 3
        )

    def typed(answers: list[Any]) -> bool:
        return all(
            isinstance(r[0], int) and r[0] >= 400 and isinstance(r[1], dict) for r in answers
        )

    saved_wait = argilla_threads.ARGILLA_CAPACITY_WAIT_S
    argilla_threads.ARGILLA_CAPACITY_WAIT_S = CAPACITY_WAIT_S  # type: ignore[misc]
    try:
        with p1._running_app(app) as base:
            port = int(base.rsplit(":", 1)[1])

            # B: organization A's bulk share is two slots.
            Bao.gate.clear()
            Bao.reached = 0
            with ThreadPoolExecutor(max_workers=2) as pool:
                held = [
                    pool.submit(
                        send, "POST", reviews, a["admin"], {"dataset_id": str(ids["dataset"])}
                    )
                    for _ in range(2)
                ]
                filled = b2._until(lambda: Bao.reached >= 2, 20)
                third = send("POST", f"{queue}/reconcile", a["admin"], {})
                reads_at_third = Bao.reached
                other = send("POST", f"{missing_b}/reconcile", b["admin"], {})
                Bao.gate.set()
                released = [f.result(timeout=90) for f in held]
            check(
                f"B org A holds 2 bulk ({filled}, {reads_at_third} OpenBao reads): its 3rd bulk "
                f"call answers {third[0]} {third[1]} (Retry-After {third[2].get('retry-after')}) "
                f"after {third[3]:.2f}s; org B's bulk call answers {other[0]} {other[1]} in "
                f"{other[3]:.2f}s",
                filled
                and refused(third)
                and reads_at_third == 2
                and other[0] != 503
                and other[3] < SERVED_S,
            )
            check(
                f"B released, the held bulk calls answer typed codes "
                f"({sorted({(r[0], str(r[1])) for r in released})})",
                len(released) == 2 and typed(released),
            )

            # O: organization A's share of the gate is four slots.
            Bao.gate.clear()
            Bao.reached = 0
            with ThreadPoolExecutor(max_workers=4) as pool:
                held = [
                    pool.submit(
                        send,
                        "POST",
                        f"{queue}/responses",
                        a["admin"],
                        {"record_id": f"rec-{n}", "decision": "accept", "expected_version": 0},
                    )
                    for n in range(4)
                ]
                filled = b2._until(lambda: Bao.reached >= 4, 20)
                fifth = send(
                    "POST",
                    f"{queue}/responses",
                    a["admin"],
                    {"record_id": "rec-4", "decision": "accept", "expected_version": 0},
                )
                reads_at_fifth = Bao.reached
                other = send("GET", f"{missing_b}/items", b["admin"])
                Bao.gate.set()
                released = [f.result(timeout=90) for f in held]
            check(
                f"O org A holds 4 ({filled}, {reads_at_fifth} OpenBao reads): its 5th answers "
                f"{fifth[0]} {fifth[1]} (Retry-After {fifth[2].get('retry-after')}) after "
                f"{fifth[3]:.2f}s; org B's item read answers {other[0]} {other[1]} in "
                f"{other[3]:.2f}s",
                filled
                and refused(fifth)
                and reads_at_fifth == 4
                and other[0] != 503
                and other[3] < SERVED_S,
            )
            check(
                f"O released, the held responds answer typed codes "
                f"({sorted({(r[0], str(r[1])) for r in released})})",
                len(released) == 4 and typed(released),
            )
    finally:
        argilla_threads.ARGILLA_CAPACITY_WAIT_S = saved_wait  # type: ignore[misc]
        Bao.gate.set()
        bao.shutdown()
        argilla.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} fair Argilla slots: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} fair Argilla slots: all checks passed")


if __name__ == "__main__":
    main()
