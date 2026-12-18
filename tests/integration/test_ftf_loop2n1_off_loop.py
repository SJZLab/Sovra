#!/usr/bin/env python3
"""FTF-LOOP2N-1 -- review `respond` off the event loop on the Argilla handlers' own bounded
threads, on a real uvicorn server and a real PostgreSQL 16 (as sovra_app), with its peer HELD at
the transport boundary.

The real review-queue router (and the project router, for a request on the shared limiter) runs
on a real uvicorn loop with the real membership table and role lookup. The held peer is a TCP
server that accepts the connection and answers nothing until released (FTF-LOOP1B2's `HeldPeer`):
`respond` resolves its scope's Argilla endpoint, whose OpenBao read of the Argilla credential then
waits on a real socket.

H  one `respond` with its OpenBao peer held: the request reaches the peer, and meanwhile the other
   organization's request is answered within IN_FLIGHT_S; once released the held request fails
   with its typed code (503 `argilla_credential_unavailable`), never a success or a hang.
K  the bound: with the wait shortened to CAPACITY_WAIT_S for the test, eight held `respond`s fill
   the Argilla threads, four from each organization (since FTF-LOOP2N-1-F5 one organization holds
   at most four); a ninth answers 503 `argilla_capacity_exhausted` once the wait ends (not before
   it, not a hang); meanwhile the other organization's project create, an off-loop handler on the
   shared default limiter, answers 201 within IN_FLIGHT_S. Once released, the eight fail
   with their typed code and the next `respond` is served at once.

Also reported, not asserted: how many PostgreSQL connections the held request keeps idle in a
transaction (the session it holds across the scope's DNS lookup and OpenBao read: follow-up
FTF-LOOP2N-1-F2).

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop2n1_off_loop.py
"""

from __future__ import annotations

import importlib.util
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
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.projects.project_routes import build_project_router  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.reviews import argilla_threads  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP2N-1"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.reviews.review_queue_routes",
    "apps.api.app.reviews.argilla_threads",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
IN_FLIGHT_S = 2.0
CAPACITY_WAIT_S = 3.0
TOKEN = "loop1b2-bao-token"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0501_p1_dataset_uploads.py")
b2 = _load("test_ftf_loop1b2_off_loop.py")  # HeldPeer, the review seeding, the request helper
ISSUER = b2.ISSUER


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


def _orgs(owner: Any, suffix: str) -> list[dict[str, Any]]:
    out = []
    with Session(owner) as session:
        for n in ("a", "b"):
            org = Organization(name=f"L2N1 {n}", slug=f"l2n1-{n}-{suffix}")
            session.add(org)
            session.flush()
            space = Workspace(organization_id=org.id, name="Main", slug="main")
            session.add(space)
            session.flush()
            project = Project(
                organization_id=org.id,
                workspace_id=space.id,
                name=f"l2n1-{n}",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            session.add(project)
            session.flush()
            subject = f"admin-{n}-{suffix}"
            grant_membership(
                session,
                organization_id=org.id,
                issuer=ISSUER,
                subject=subject,
                role="organization_admin",
            )
            out.append({"org": org.id, "space": space.id, "project": project.id, "admin": subject})
        session.commit()
    return out


def _run(migration_url: str, app_url: str) -> None:
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    a, b = _orgs(owner, suffix)
    routing: dict[str, int] = {"argilla_bao": 9}

    def argilla_bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['argilla_bao']}", token=TOKEN)

    common: dict[str, Any] = {
        "principal_resolver": b2.principal_from_header,
        "role_lookup": build_role_lookup(factory),
    }
    app = FastAPI()
    app.include_router(
        build_review_queue_router(
            factory,
            openbao_factory=argilla_bao,
            storage_factory=b2._seed_storage,
            argilla_policy_factory=lambda: b2.loopback_policy("l2n1-argilla", {"https"}),
            **common,
        )
    )
    app.include_router(build_project_router(factory, **common))

    seeded = {}
    for org, tag in ((a, ""), (b, "b")):
        seeded[tag] = b2._seed(factory, org["org"], org["project"], suffix + tag)
        with owner.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.current_organization_id', :o, true)"),
                {"o": str(org["org"])},
            )
            for n in range(10):
                conn.execute(
                    text(
                        "INSERT INTO review_items (organization_id, queue_id, record_id, "
                        "batch_position, group_id, record_sha256, fields_sha256) VALUES "
                        "(:o, :q, :r, :n, :h, :h, :h)"
                    ),
                    {
                        "o": org["org"],
                        "q": seeded[tag]["queue"],
                        "r": f"rec-{n}",
                        "n": n,
                        "h": "0" * 64,
                    },
                )
    ids = seeded[""]
    responses = (
        f"/api/v1/organizations/{a['org']}/projects/{a['project']}/reviews/{ids['queue']}/responses"
    )
    responses_b = (
        f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews/"
        f"{seeded['b']['queue']}/responses"
    )
    other_read = f"/api/v1/organizations/{b['org']}/projects/{b['project']}/reviews"
    other_create = f"/api/v1/organizations/{b['org']}/projects"

    def respond(n: int, timeout: float = 90, org_b: bool = False) -> tuple[Any, Any, float]:
        return b2.request(
            port,
            "POST",
            responses_b if org_b else responses,
            subject=b["admin"] if org_b else a["admin"],
            body={"record_id": f"rec-{n}", "decision": "accept", "expected_version": 0},
            timeout=timeout,
        )

    def failed_typed(answer: tuple[Any, Any, float]) -> bool:
        return answer[0] == 503 and answer[1] == {"detail": "argilla_credential_unavailable"}

    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])

        # H: one respond, its OpenBao peer held.
        peer = b2.HeldPeer()
        routing["argilla_bao"] = peer.port
        answers: list[tuple[Any, Any, float]] = []
        sender = threading.Thread(target=lambda: answers.append(respond(0)))
        sender.start()
        reached = b2._until(lambda: peer.accepted >= 1, 15)
        time.sleep(0.3)
        in_tx = b2._idle_in_transaction(owner)
        status, _body, took = b2.request(port, "GET", other_read, subject=b["admin"])
        check(
            f"H respond: the held request reached its OpenBao peer ({peer.accepted} held); the "
            f"other organization is answered {status} in {took:.2f}s (bound {IN_FLIGHT_S}s)",
            reached and status == 200 and took < IN_FLIGHT_S,
        )
        print(
            f"     [{CID}] reported -- the held respond keeps {in_tx} PostgreSQL connection(s) "
            "idle in a transaction while its peer is held (FTF-LOOP2N-1-F2)",
            flush=True,
        )
        peer.close()
        sender.join(90)
        answer = answers[0] if answers else ("no answer", None, 0.0)
        check(
            f"H once released the held respond fails with its typed code ({answer[0]}, "
            f"{answer[1]}), never a success or a hang",
            failed_typed(answer),
        )

        # K: eight held fill the Argilla threads; a ninth waits CAPACITY_WAIT_S, then 503.
        saved_wait = argilla_threads.ARGILLA_CAPACITY_WAIT_S
        argilla_threads.ARGILLA_CAPACITY_WAIT_S = CAPACITY_WAIT_S  # type: ignore[misc]
        peer = b2.HeldPeer()
        routing["argilla_bao"] = peer.port
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                held = [pool.submit(respond, n, 90, n > 4) for n in range(1, 9)]
                filled = b2._until(lambda: peer.accepted >= 8, 20)
                ninth: list[tuple[Any, Any, float]] = []
                nine = threading.Thread(target=lambda: ninth.append(respond(9, timeout=30)))
                nine.start()
                time.sleep(0.5)
                create = b2.request(
                    port,
                    "POST",
                    other_create,
                    subject=b["admin"],
                    body={
                        "workspace_id": str(b["space"]),
                        "name": f"l2n1-k-{suffix}",
                        "project_type": "generic_model_tuning",
                    },
                )
                nine.join(30)
                accepted_at_ninth = peer.accepted
                peer.close()
                released = [f.result(timeout=90) for f in held]
            n9 = ninth[0] if ninth else ("no answer", None, 0.0)
            check(
                f"K eight held responds (four per organization) fill the Argilla threads "
                f"({filled}, {accepted_at_ninth} peer connections, the ninth never reached it); "
                f"the ninth answers {n9[0]} "
                f"{n9[1]} after {n9[2]:.2f}s (wait {CAPACITY_WAIT_S}s)",
                filled
                and accepted_at_ninth == 8
                and n9[0] == 503
                and n9[1] == {"detail": "argilla_capacity_exhausted"}
                and CAPACITY_WAIT_S - 0.2 <= n9[2] < CAPACITY_WAIT_S + 3,
            )
            check(
                f"K meanwhile the other organization's project create (shared default limiter) "
                f"answers {create[0]} in {create[2]:.2f}s (bound {IN_FLIGHT_S}s)",
                create[0] == 201 and create[2] < IN_FLIGHT_S,
            )
            check(
                f"K once released the eight fail with their typed code "
                f"({sorted({(r[0], str(r[1])) for r in released})})",
                len(released) == 8 and all(failed_typed(r) for r in released),
            )
            routing["argilla_bao"] = 9
            after = respond(9, timeout=30)
            check(
                f"K the next respond is served at once ({after[0]} {after[1]} in {after[2]:.2f}s): "
                "the eight released their slots",
                after[0] == 503
                and after[1] in ({"detail": "argilla_credential_unavailable"},)
                and after[2] < IN_FLIGHT_S,
            )
        finally:
            argilla_threads.ARGILLA_CAPACITY_WAIT_S = saved_wait  # type: ignore[misc]
            peer.close()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} respond off the loop: {len(FAILURES)} failed", flush=True)
        for failure in FAILURES:
            print(f"  - {failure}", flush=True)
        sys.exit(1)
    print(f"{CID} respond off the loop: all checks passed", flush=True)


if __name__ == "__main__":
    main()
