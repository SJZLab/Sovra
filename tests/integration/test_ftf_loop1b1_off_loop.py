#!/usr/bin/env python3
"""FTF-LOOP1B1 -- the storage and mapping handlers that awaited the body and then blocked, off the
event loop, on a real uvicorn server and a real PostgreSQL, each with its peer HELD at the
transport boundary.

The real routers (dataset mappings, direct object-storage uploads, dataset sources) run on a real
uvicorn loop against PostgreSQL 16 as the restricted `sovra_app` role, with the real membership
table and role lookup. Each peer is replaced, at its network address, by a TCP server that accepts
the connection and then answers nothing until released, so the handler's real client (the S3
client, the OpenBao client) waits on a real socket.

One case per moved handler (each reads its request body on the loop, then makes its storage or
secret-manager call in the threadpool):

M1 mapping `probe`       -- the stored object's read (S3 GET) is held.
M2 mapping `worksheets`  -- the XLSX object's read is held.
M3 mapping `preview`     -- the stored object's read is held.
M4 mapping `propose`     -- the preview read before the write is held.
M5 mapping `approve`     -- the preview re-run before the approval is held.
U1 upload `create`       -- CreateMultipartUpload is held.
U2 upload `part_urls`    -- the upload-id lookup (ListMultipartUploads) is held.
U3 upload `finalize`     -- verify_and_complete's first S3 request is held.
D1 dataset source `create` (with a credential) -- the OpenBao read before the secret write is
   held.
X  decisions on one mapping at once, through the real mapping routes with the bytes served from
   memory (on threads `approve` really overlaps other approvals and `reject`; on the loop they ran
   one after another): X2 eight identical approvals are one 200 and seven replayed 200s; X3
   approve and reject at once are one 200 and one 409 `mapping_not_proposed`. Without the
   refresh of the store's locked read, every waiter acted on a stale `proposed` row and was
   refused `approval_refused` (found by the certified suite
   tests/integration/test_ftf_h011_routes_postgres_s3.py I8 in CI).

For each: the held request is seen reaching its peer (the held server accepted its connection),
and while it waits, the other organization's guarded request is answered within IN_FLIGHT_S. Once
the peer is released, the held request gets a typed failure (Law 17), never a hang or a success.
With the handler's off-loop call made inline again (the code before FTF-LOOP1B1), the other
organization is not answered: that half is the fault run, one handler reverted at a time. Also
reported per case, not asserted: whether the held request keeps a PostgreSQL connection idle in a
transaction while it waits (pg_stat_activity), the pool pressure LOOP-5 sizes.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop1b1_off_loop.py
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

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
from app.datasets import dataset_mapping_store as mapping_store  # noqa: E402
from app.datasets import dataset_upload_store as store  # noqa: E402
from app.datasets.dataset_mapping_routes import build_dataset_mapping_router  # noqa: E402
from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    ActorInfo as ConnectionActor,
)
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    create_dataset_source_connection,
)
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.datasets.direct_object_storage_upload_routes import (  # noqa: E402
    build_direct_upload_router,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

CID = "FTF-LOOP1B1"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.datasets.dataset_mapping_routes",
    "apps.api.app.datasets.direct_object_storage_upload_routes",
    "apps.api.app.datasets.dataset_source_connection_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop1b1.example"
IN_FLIGHT_S = 2.0
TOKEN = "loop1b1-bao-token"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAPPING = {
    "shape": "messages",
    "messages_pointer": "/conversation",
    "role_key": "role",
    "content_key": "content",
    "role_map": {"human": "user", "bot": "assistant"},
    "on_unmapped_message_keys": "reject",
}
ROWS = b"".join(
    json.dumps(
        {"conversation": [{"role": "human", "content": t}, {"role": "bot", "content": "re " + t}]}
    ).encode()
    + b"\n"
    for t in ("hello", "second")
)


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


class HeldPeer:
    """A TCP server that accepts every connection and answers nothing until `release()`: the
    peer held at the transport boundary. Counts the connections it accepted."""

    def __init__(self) -> None:
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(64)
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


class MemoryClient:
    """Test seeding only: the `stream_object_windows` side of an S3 client over bytes in memory,
    so M5's mapping can be proposed through the store before `approve` reads the held peer."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def stream_object_windows(
        self, bucket: str, key: str, *, window_bytes: int = 0, chunk_size: int = 0
    ) -> Iterator[bytes]:
        del bucket, window_bytes, chunk_size
        yield self.objects[key]


def principal_from_header(request: Request) -> AuthenticatedPrincipal | None:
    subject = request.headers.get("x-subject")
    return AuthenticatedPrincipal(issuer=ISSUER, subject=subject) if subject else None


def request(
    port: int,
    method: str,
    path: str,
    *,
    subject: str | None = None,
    body: object = None,
    headers: dict[str, str] | None = None,
    timeout: float = IN_FLIGHT_S,
) -> tuple[Any, Any, float]:
    began = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    sent = {"Content-Type": "application/json", **(headers or {})}
    if subject:
        sent["X-Subject"] = subject
    try:
        conn.request(
            method, path, body=None if body is None else json.dumps(body).encode(), headers=sent
        )
        response = conn.getresponse()
        raw = response.read()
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
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [Organization(name=f"L1B1 {n}", slug=f"l1b1-{n}-{suffix}") for n in ("a", "b")]
        session.add_all(orgs)
        session.flush()
        spaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(spaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"l1b1-{n}",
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

    # Each case gets its own held peer; the routers read the peer's port at request time.
    routing: dict[str, int] = {"s3": 9, "bao": 9}

    def s3() -> UploadStorageSettings:
        return UploadStorageSettings(
            S3Endpoint("http", "127.0.0.1", routing["s3"], "us-east-1"),
            S3Credentials("ak", "sk"),
            "l1b1-bucket",
        )

    roles = build_role_lookup(factory)
    common: dict[str, Any] = {"principal_resolver": principal_from_header, "role_lookup": roles}
    app = FastAPI()
    app.include_router(build_dataset_mapping_router(factory, storage_factory=s3, **common))
    app.include_router(build_direct_upload_router(factory, storage_factory=s3, **common))
    app.include_router(
        build_dataset_source_connection_router(
            factory,
            secret_manager_config_factory=lambda: OpenBaoConfig(
                address=f"http://127.0.0.1:{routing['bao']}", token=TOKEN
            ),
            **common,
        )
    )

    ids = _seed(factory, org_a, project_a, suffix)
    projects_a = f"/api/v1/organizations/{org_a}/projects/{project_a}"
    other = f"/api/v1/organizations/{org_b}/projects/{project_b}/dataset-sources"
    peers: list[HeldPeer] = []
    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])

        def held_case(
            label: str,
            kind: str,
            method: str,
            path: str,
            body: object,
            typed: set[int],
            headers: dict[str, str] | None = None,
        ) -> None:
            peer = HeldPeer()
            peers.append(peer)
            routing[kind] = peer.port
            answers: list[tuple[Any, Any, float]] = []
            sender = threading.Thread(
                target=lambda: answers.append(
                    request(
                        port, method, path, subject=admin_a, body=body, headers=headers, timeout=90
                    )
                )
            )
            sender.start()
            reached = _until(lambda: peer.accepted >= 1, 15)
            time.sleep(0.3)
            in_tx = _idle_in_transaction(owner)
            status, _, took = request(port, "GET", other, subject=admin_b)
            check(
                f"{label}: the held request reached its peer ({peer.accepted} connection(s) "
                f"held); organization B's guarded request is answered {status} in {took:.2f} s "
                f"(bound {IN_FLIGHT_S} s)",
                reached and status == 200 and took < IN_FLIGHT_S,
            )
            print(
                f"     [{CID}] {label}: reported -- the held request keeps {in_tx} PostgreSQL "
                f"connection(s) idle in a transaction while its peer is held",
                flush=True,
            )
            peer.release()
            sender.join(90)
            answer = answers[0] if answers else ("no answer", None, 0)
            check(
                f"{label}: once the peer is released the held request gets a typed failure "
                f"({answer[0]}, {str(answer[1])[:90]}; expected one of {sorted(typed)})",
                answer[0] in typed,
            )

        dataset = f"{projects_a}/datasets/{ids['dataset']}"
        held_case("M1 mapping probe", "s3", "POST", f"{dataset}/mapping-probe", {}, {503})
        held_case(
            "M2 mapping worksheets",
            "s3",
            "POST",
            f"{projects_a}/datasets/{ids['xlsx']}/mapping-worksheets",
            {},
            {503},
        )
        held_case(
            "M3 mapping preview",
            "s3",
            "POST",
            f"{dataset}/mapping-preview",
            {"mapping": MAPPING},
            {503},
        )
        held_case(
            "M4 mapping propose",
            "s3",
            "POST",
            f"{dataset}/mappings",
            {"mapping": {**MAPPING, "on_unmapped_message_keys": "ignore"}},
            {503},
            headers={"Idempotency-Key": f"l1b1-propose-{suffix}"},
        )
        held_case(
            "M5 mapping approve",
            "s3",
            "POST",
            f"{dataset}/mappings/{ids['mapping']}/approve",
            {
                "expected_preview_sha256": ids["preview_sha256"],
                "purpose": "training",
                "acknowledged_ignored_keys": [],
                "rationale": "loop1b1 approve",
            },
            {503},
            headers={"Idempotency-Key": f"l1b1-approve-{suffix}"},
        )
        held_case(
            "U1 upload create",
            "s3",
            "POST",
            f"{projects_a}/upload-sessions",
            {
                "dataset_source_connection_id": str(ids["connection"]),
                "purpose": "training",
                "declared_size_bytes": 100,
                "declared_sha256": "c" * 64,
                "declared_content_type": "application/jsonl",
            },
            {503},
        )
        held_case(
            "U2 upload part_urls",
            "s3",
            "POST",
            f"{projects_a}/upload-sessions/{ids['upload_parts']}/part-urls",
            {"part_numbers": [1]},
            {503},
        )
        held_case(
            "U3 upload finalize",
            "s3",
            "POST",
            f"{projects_a}/upload-sessions/{ids['upload_finalize']}/finalize",
            {"dataset_name": f"l1b1-final-{suffix}"},
            {503},
        )
        held_case(
            "D1 dataset source create (credential to the secret manager)",
            "bao",
            "POST",
            f"{projects_a}/dataset-sources",
            {
                "source_type": "database",
                "display_name": f"l1b1-db-{suffix}",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "credential": "loop1b1-credential",
            },
            # Pre-existing, unchanged here and reported: the route does not map the secret
            # manager's SecretBackendError, so an outage is an untyped 500 -- still a failure,
            # never a success or a hang (Law 17's floor). Typing it as 503 is a separate fix.
            {500, 503},
        )
        # Authorization unchanged: organization B cannot reach organization A's records.
        status, _, _ = request(
            port, "POST", f"{dataset}/mapping-probe", subject=admin_b, body={}, timeout=10
        )
        check(f"organization B on A's dataset mapping probe is refused ({status})", status == 403)
        status, _, _ = request(
            port,
            "POST",
            f"{projects_a}/upload-sessions/{ids['upload_parts']}/part-urls",
            subject=admin_b,
            body={"part_numbers": [1]},
            timeout=10,
        )
        check(f"organization B on A's upload session is refused ({status})", status == 403)
        status, _, _ = request(port, "GET", other, subject=admin_b, timeout=10)
        check(f"organization B's own dataset sources still answer ({status})", status == 200)
    for peer in peers:
        peer.close()
    _concurrent_decisions(factory, org_a, project_a, admin_a, roles, suffix)


class MemorySettings:
    """Test seeding only, for X: storage settings whose client serves the seeded bytes from memory,
    so concurrent approvals run their real preview re-run without an object store."""

    bucket = "seed"

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def client(self) -> MemoryClient:
        return MemoryClient(self.objects)


def _concurrent_decisions(
    factory: Any, org: uuid.UUID, project: uuid.UUID, admin: str, roles: Any, suffix: str
) -> None:
    """X: decisions on one mapping at once, through the real mapping routes. On threads the
    approve handler really overlaps other approvals and the reject handler (on the loop they ran
    one after another), so a request waiting on the mapping's row lock must act on the row as
    the winner committed it."""
    from concurrent.futures import ThreadPoolExecutor

    ctx = TenantContext(organization_id=org)
    objects: dict[str, bytes] = {}
    sha = hashlib.sha256(ROWS).hexdigest()
    actor = store.UploadActor("user", "seed", uuid.uuid4().hex)
    seed_admin = mapping_store.MappingActor("user", "seed-admin", "organization_admin", "seed")

    def proposed(name: str) -> tuple[uuid.UUID, uuid.UUID, str]:
        with tenant_scoped_session_for(factory, ctx) as s:
            connection = create_dataset_source_connection(
                s,
                ctx,
                project_id=project,
                source_type="upload",
                display_name=f"l1b1-{name}-{suffix}",
                allowed_purposes=["training"],
                security_classification="internal",
                credential=None,
                connection_config=None,
                secret_manager_config=None,
                actor=ConnectionActor("user", "seed", uuid.uuid4().hex),
            )
            opened = store.create_upload_session(
                s,
                ctx,
                project_id=project,
                connection_id=connection.id,
                purpose="training",
                declared_size_bytes=len(ROWS),
                declared_sha256=sha,
                declared_content_type="application/jsonl",
                max_bytes=len(ROWS),
                actor=actor,
            )
            objects[opened.object_key] = ROWS
            dataset = store.record_upload_verified_and_create_dataset(
                s,
                ctx,
                project_id=project,
                upload_session_id=opened.id,
                dataset_name=f"l1b1-{name}-{suffix}",
                verified_size_bytes=len(ROWS),
                verified_sha256=sha,
                verified_content_type="application/jsonl",
                actor=actor,
            )
            mapping = mapping_store.propose_dataset_mapping(
                s,
                ctx,
                project_id=project,
                dataset_id=dataset.id,
                mapping_document=MAPPING,
                storage=DatasetObjectStorage(client=MemoryClient(objects), bucket="seed"),
                actor=seed_admin,
            )
            return dataset.id, mapping.id, mapping.preview_sha256

    app = FastAPI()
    app.include_router(
        build_dataset_mapping_router(
            factory,
            storage_factory=lambda: MemorySettings(objects),  # type: ignore[arg-type,return-value]
            principal_resolver=principal_from_header,
            role_lookup=roles,
        )
    )
    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        projects = f"/api/v1/organizations/{org}/projects/{project}"

        def at_once(calls: list[Callable[[], tuple[Any, Any, float]]]) -> list[Any]:
            with ThreadPoolExecutor(len(calls)) as pool:
                return list(pool.map(lambda call: call(), calls))

        # X2 eight identical approvals at once (the same Idempotency-Key, as a retrying client).
        dataset, mapping, preview = proposed("x2")
        approval = {
            "expected_preview_sha256": preview,
            "purpose": "training",
            "acknowledged_ignored_keys": [],
            "rationale": "x2",
        }
        path = f"{projects}/datasets/{dataset}/mappings/{mapping}"
        answers = at_once(
            [
                lambda: request(
                    port,
                    "POST",
                    f"{path}/approve",
                    subject=admin,
                    body=approval,
                    headers={"Idempotency-Key": f"l1b1-x2-{suffix}"},
                    timeout=60,
                )
            ]
            * 8
        )
        shape = sorted(
            (a[0], a[1].get("replayed") if isinstance(a[1], dict) else None) for a in answers
        )
        check(
            f"X2 8 identical approvals at once: every one 200, exactly one not a replay ({shape})",
            shape == [(200, False)] + [(200, True)] * 7,
        )
        # X3 approve and reject at once: one decision wins, the other is 409 mapping_not_proposed.
        dataset, mapping, preview = proposed("x3")
        path = f"{projects}/datasets/{dataset}/mappings/{mapping}"
        answers = at_once(
            [
                lambda: request(
                    port,
                    "POST",
                    f"{path}/approve",
                    subject=admin,
                    body=dict(approval, expected_preview_sha256=preview),
                    headers={"Idempotency-Key": f"l1b1-x3a-{suffix}"},
                    timeout=60,
                ),
                lambda: request(
                    port,
                    "POST",
                    f"{path}/reject",
                    subject=admin,
                    body={"rationale": "x3"},
                    headers={"Idempotency-Key": f"l1b1-x3r-{suffix}"},
                    timeout=60,
                ),
            ]
        )
        shape = sorted(
            (a[0], a[1].get("detail") if isinstance(a[1], dict) else None) for a in answers
        )
        check(
            f"X3 approve and reject at once: one wins, the other is 409 mapping_not_proposed "
            f"({shape})",
            shape == [(200, None), (409, "mapping_not_proposed")],
        )


def _seed(factory: Any, org: uuid.UUID, project: uuid.UUID, suffix: str) -> dict[str, Any]:
    ctx = TenantContext(organization_id=org)
    actor = store.UploadActor("user", "seed", uuid.uuid4().hex)
    sha = hashlib.sha256(ROWS).hexdigest()
    objects: dict[str, bytes] = {}
    with tenant_scoped_session_for(factory, ctx) as s:
        connection = create_dataset_source_connection(
            s,
            ctx,
            project_id=project,
            source_type="upload",
            display_name=f"l1b1-up-{suffix}",
            allowed_purposes=["training"],
            security_classification="internal",
            credential=None,
            connection_config=None,
            secret_manager_config=None,
            actor=ConnectionActor("user", "seed", uuid.uuid4().hex),
        )

        def opened(content_type: str, size: int, digest: str) -> Any:
            return store.create_upload_session(
                s,
                ctx,
                project_id=project,
                connection_id=connection.id,
                purpose="training",
                declared_size_bytes=size,
                declared_sha256=digest,
                declared_content_type=content_type,
                max_bytes=size,
                actor=actor,
            )

        def dataset(name: str, content_type: str) -> Any:
            session_ = opened(content_type, len(ROWS), sha)
            objects[session_.object_key] = ROWS
            return store.record_upload_verified_and_create_dataset(
                s,
                ctx,
                project_id=project,
                upload_session_id=session_.id,
                dataset_name=name,
                verified_size_bytes=len(ROWS),
                verified_sha256=sha,
                verified_content_type=content_type,
                actor=actor,
            )

        rows = dataset(f"l1b1-rows-{suffix}", "application/jsonl")
        xlsx = dataset(f"l1b1-sheet-{suffix}", XLSX)
        parts = opened("application/jsonl", 1000, "a" * 64)
        final = opened("application/jsonl", 1000, "b" * 64)
        proposed = mapping_store.propose_dataset_mapping(
            s,
            ctx,
            project_id=project,
            dataset_id=rows.id,
            mapping_document=MAPPING,
            storage=DatasetObjectStorage(client=MemoryClient(objects), bucket="seed"),
            actor=mapping_store.MappingActor("user", "seed-admin", "organization_admin", "seed"),
        )
    return {
        "connection": connection.id,
        "dataset": rows.id,
        "xlsx": xlsx.id,
        "upload_parts": parts.id,
        "upload_finalize": final.id,
        "mapping": proposed.id,
        "preview_sha256": proposed.preview_sha256,
    }


def _until(predicate: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _idle_in_transaction(owner: Any) -> int:
    with owner.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE usename = 'sovra_app' "
                    "AND state = 'idle in transaction'"
                )
            ).scalar_one()
        )


def _finish() -> None:
    if FAILURES:
        print(f"{CID} storage and mapping handlers off the loop: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} storage and mapping handlers off the loop: all checks passed")


if __name__ == "__main__":
    main()
