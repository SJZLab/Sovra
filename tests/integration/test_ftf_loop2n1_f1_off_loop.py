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
K  one bound for all of them: with the wait shortened to CAPACITY_WAIT_S, four held responds of
   one organization and four held list_items of the other fill the eight Argilla threads (since
   FTF-LOOP2N-1-F5 one organization holds at most four); a list_items past the bound answers 503
   `argilla_capacity_exhausted` with Retry-After at the wait without reaching the peer, while a
   project create (the shared default limiter) answers 201.
(The F3 race -- two first responds by one reviewer -- is proven by FTF-LOOP2N-1-F4's live proof,
tests/integration/test_ftf_loop2n1_f4_off_loop.py: the loser now adopts the user, never waits.)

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
    ids_b = b2._seed(factory, b["org"], b["project"], suffix + "b")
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
    reviews = f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews"
    queue = f"{reviews}/{ids['queue']}"
    other_read = f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews"
    other_create = f"/api/v1/organizations/{b['org']}/projects"
    queue_b = f"{other_read}/{ids_b['queue']}"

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
                held += [
                    pool.submit(call, port, "GET", f"{queue_b}/items", subject=b["admin"])
                    for _ in range(4)
                ]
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
                f"K four responds (org A) and four list_items (org B) fill the gate ({filled}, "
                f"{at_ninth} peer connections); list_items past the bound answers {n9[0]} {n9[1]} "
                f"(Retry-After {n9[2].get('retry-after')}) after "
                f"{n9[3]:.2f}s (wait {CAPACITY_WAIT_S}s); the other organization's project "
                f"create answers {create[0]} in {create[3]:.2f}s",
                filled
                and at_ninth == 8
                and n9[0] == 503
                and n9[1] == {"detail": "argilla_capacity_exhausted"}
                and n9[2].get("retry-after") == "5"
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


def _finish() -> None:
    if FAILURES:
        print(f"{CID} Argilla handlers on the gate: {len(FAILURES)} failed", flush=True)
        for failure in FAILURES:
            print(f"  - {failure}", flush=True)
        sys.exit(1)
    print(f"{CID} Argilla handlers on the gate: all checks passed", flush=True)


if __name__ == "__main__":
    main()
