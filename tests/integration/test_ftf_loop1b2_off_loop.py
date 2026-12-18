#!/usr/bin/env python3
"""FTF-LOOP1B2 -- the LiteLLM and Argilla handlers that awaited the body and then blocked, off the
event loop, on a real uvicorn server and a real PostgreSQL, each with its peer HELD at the
transport boundary.

The real routers (LiteLLM connections, the model catalog, catalog-to-artifact mappings, review
queues and review exports) run on a real uvicorn loop against PostgreSQL 16 as the restricted
`sovra_app` role, with the real membership table and role lookup. Each held peer is a TCP server
that accepts the connection and then answers nothing until released, so the handler's real client
(the TLS handshake, the OpenBao client) waits on a real socket.

One case per moved handler (each reads its body on the loop, then makes its network calls in the
threadpool):

G1 catalog mapping `write_mapping` -- the connection's key is read (a local OpenBao KV answers),
   then the fresh discovery's TLS handshake with the gateway is held.
G2 model `probe` -- the model is in the connection's catalog (a GET against a local gateway
   first), then the probe's OpenBao read of the key is held.
A1 review `create_queue` -- with an approved mapping, the Argilla credential read (OpenBao) is held.
A2 review `create_export` -- on a queue, the Argilla credential read (OpenBao) is held.
W  eight identical mappings of a new alias at once through the real route: exactly one changes,
   every other one is unchanged or 409 `catalog_version_conflict` (the store's contract for racing
   first mappings), and one entry and one change row are written. On the loop these requests ran
   one after another; on threads they overlap.

For each: the held request is seen reaching its peer, and while it waits the other organization's
guarded request is answered within IN_FLIGHT_S. Once the peer is released the held request gets a
failure, never a hang or a success. With the off-loop call made inline again (the code before
FTF-LOOP1B2) the other organization is not answered: that half is the fault run, one handler at a
time. Also reported per case, not asserted: whether the held request keeps a PostgreSQL connection
idle in a transaction while it waits.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop1b2_off_loop.py
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import ipaddress
import json
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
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

from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.component_bindings.component_binding_crud import (  # noqa: E402
    ActorInfo,
    create_component_binding,
)
from app.datasets import dataset_mapping_store as mapping_store  # noqa: E402
from app.datasets import dataset_upload_store as store  # noqa: E402
from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    ActorInfo as ConnectionActor,
)
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    create_dataset_source_connection,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.litellm.connection_routes import build_litellm_connection_router  # noqa: E402
from app.litellm.model_catalog_mapping_routes import (  # noqa: E402
    build_model_catalog_mapping_router,
)
from app.litellm.model_catalog_routes import build_model_catalog_router  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.reviews.review_export_routes import build_review_export_router  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-LOOP1B2"
# CI selection (scripts/ci_policy.py reads dotted module names from the files a job runs).
EXERCISES = (
    "apps.api.app.litellm.model_catalog_mapping_routes",
    "apps.api.app.litellm.model_catalog_routes",
    "apps.api.app.reviews.review_export_routes",
    "apps.api.app.reviews.review_queue_routes",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop1b2.example"
IN_FLIGHT_S = 2.0
TOKEN = "loop1b2-bao-token"
MODEL = "loop1b2-model"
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


class _Json(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class KeyValueStore(_Json):
    """A local OpenBao KV v2 read of the LiteLLM key, so the gateway is the peer held (G1)."""

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("X-Vault-Token") != TOKEN:
            self._json(403, {"errors": ["permission denied"]})
        elif self.path.startswith("/v1/secret/data/litellm/"):
            self._json(
                200, {"data": {"data": {"api_key": "sk-loop1b2"}, "metadata": {"version": 1}}}
            )
        else:
            self._json(404, {"errors": []})


class Gateway(_Json):
    """A local LiteLLM gateway that lists MODEL, so G2's model is in the connection's catalog."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/models":
            self._json(200, {"data": [{"id": MODEL}]})
        elif self.path in ("/model/info", "/model_group/info"):
            self._json(200, {"data": []})
        else:
            self._json(404, {})


class MemoryClient:
    """Test seeding only: dataset bytes in memory, so the approved mapping can be proposed and
    approved through the store before the review handlers run."""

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


def loopback_policy(name: str, schemes: set[str]) -> ConnectionPolicy:
    return ConnectionPolicy(
        name=name,
        allowed_schemes=frozenset(schemes),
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
        orgs = [Organization(name=f"L1B2 {n}", slug=f"l1b2-{n}-{suffix}") for n in ("a", "b")]
        session.add_all(orgs)
        session.flush()
        spaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(spaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"l1b2-{n}",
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
        project_a = projects[0].id
    admin_a, admin_b = f"admin-a-{suffix}", f"admin-b-{suffix}"

    kv = ThreadingHTTPServer(("127.0.0.1", 0), KeyValueStore)
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    for server in (kv, gateway):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    kv_port, gw_port = kv.server_address[1], gateway.server_address[1]
    # The routers read the OpenBao port at request time: the local KV, or a case's held peer.
    routing: dict[str, int] = {"litellm_bao": kv_port, "argilla_bao": 9}

    def litellm_bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['litellm_bao']}", token=TOKEN)

    def argilla_bao() -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{routing['argilla_bao']}", token=TOKEN)

    gateway_policy = lambda: loopback_policy("l1b2-gateway", {"http", "https"})  # noqa: E731
    argilla_policy = lambda: loopback_policy("l1b2-argilla", {"https"})  # noqa: E731
    roles = build_role_lookup(factory)
    common: dict[str, Any] = {"principal_resolver": principal_from_header, "role_lookup": roles}
    app = FastAPI()
    app.include_router(
        build_litellm_connection_router(
            factory,
            secret_manager_config_factory=litellm_bao,
            validation_policy_factory=gateway_policy,
            capability_policy_factory=gateway_policy,
            **common,
        )
    )
    app.include_router(
        build_model_catalog_router(
            factory,
            secret_manager_config_factory=litellm_bao,
            validation_policy_factory=gateway_policy,
            **common,
        )
    )
    app.include_router(
        build_model_catalog_mapping_router(
            factory,
            secret_manager_config_factory=litellm_bao,
            validation_policy_factory=gateway_policy,
            **common,
        )
    )
    app.include_router(
        build_review_queue_router(
            factory,
            openbao_factory=argilla_bao,
            storage_factory=_seed_storage,
            argilla_policy_factory=argilla_policy,
            **common,
        )
    )
    app.include_router(
        build_review_export_router(
            factory,
            openbao_factory=argilla_bao,
            storage_factory=_seed_storage,
            argilla_policy_factory=argilla_policy,
            **common,
        )
    )

    held_gateway = HeldPeer()
    peers: list[HeldPeer] = [held_gateway]
    ids = _seed(factory, org_a, project_a, suffix)
    connections_a = f"/api/v1/organizations/{org_a}/connections/litellm"
    other = f"/api/v1/organizations/{org_b}/connections/litellm"
    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        made = {}
        for name, url in (
            ("held", f"https://127.0.0.1:{held_gateway.port}"),
            ("local", f"https://127.0.0.1:{gw_port}"),
        ):
            status, answer, _ = request(
                port,
                "POST",
                connections_a,
                subject=admin_a,
                body={
                    "name": f"l1b2-{name}-{suffix}",
                    "base_url": url,
                    "secret_ref": "openbao://secret/litellm/orga/api_key",
                },
                timeout=10,
            )
            made[name] = answer.get("id") if isinstance(answer, dict) else None
            check(f"LiteLLM connection `{name}` is created ({status})", status == 201)
        # Test seeding: the create route admits https only; the local gateway speaks plain http.
        with owner.begin() as conn:
            conn.execute(
                text("UPDATE litellm_connections SET base_url = :u WHERE id = :i"),
                {"u": f"http://127.0.0.1:{gw_port}", "i": uuid.UUID(str(made["local"]))},
            )
        warm = request(
            port, "GET", f"{connections_a}/{made['local']}/catalog", subject=admin_a, timeout=30
        )
        check(f"G2 setup: the local connection's catalog answers ({warm[0]})", warm[0] == 200)

        def held_case(
            label: str,
            peer: HeldPeer,
            method: str,
            path: str,
            body: object,
            headers: dict[str, str] | None = None,
            failed: Callable[[Any, Any], bool] = lambda status, _body: (
                isinstance(status, int) and status >= 400
            ),
        ) -> None:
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
                f"{label}: once the peer is released the held request fails "
                f"({answer[0]}, {str(answer[1])[:100]}), never a success or a hang",
                failed(answer[0], answer[1]),
            )

        def bao_case(label: str, key: str, method: str, path: str, body: object, **kw: Any) -> None:
            peer = HeldPeer()
            peers.append(peer)
            routing[key] = peer.port
            held_case(label, peer, method, path, body, **kw)

        held_case(
            "G1 catalog mapping write_mapping (the fresh discovery's TLS handshake)",
            held_gateway,
            "POST",
            f"{connections_a}/{made['held']}/models/{MODEL}/training-artifact",
            {"trainable_artifact_id": None},
        )
        bao_case(
            "G2 model probe (the probe's OpenBao read of the key)",
            "litellm_bao",
            "POST",
            f"{connections_a}/{made['local']}/models/{MODEL}/probe?project_id={project_a}",
            {"probe_type": "chat"},
            # A probe reports its verdict as a typed state in a 200 (its contract since FTF-0210).
            failed=lambda status, body: (
                status == 200
                and isinstance(body, dict)
                and body.get("state") == "secret_backend_error"
            ),
        )
        reviews = f"/api/v1/organizations/{org_a}/projects/{project_a}/reviews"
        bao_case(
            "A1 review create_queue (the Argilla credential read)",
            "argilla_bao",
            "POST",
            reviews,
            {"dataset_id": str(ids["dataset"])},
            failed=lambda status, body: (
                status == 503
                and isinstance(body, dict)
                and body.get("detail") == "argilla_credential_unavailable"
            ),
        )
        bao_case(
            "A2 review create_export (the Argilla credential read)",
            "argilla_bao",
            "POST",
            f"{reviews}/{ids['queue']}/exports",
            {"target_purpose": "training", "dataset_name": f"l1b2-export-{suffix}"},
            headers={"Idempotency-Key": f"l1b2-export-{suffix}"},
            failed=lambda status, body: (
                status == 503
                and isinstance(body, dict)
                and body.get("detail") == "argilla_credential_unavailable"
            ),
        )
        # W: the same alias mapped by eight requests at once. On the loop they ran one after
        # another; on threads they overlap, so the store must hold when the alias has no entry yet.
        routing["litellm_bao"] = kv_port
        from concurrent.futures import ThreadPoolExecutor

        with Session(owner) as session:
            artifact = TrainableArtifact(
                organization_id=org_a,
                display_name=f"l1b2-art-{suffix}",
                source_type="huggingface",
                source_uri="acme/model",
                model_family="llama",
                base_model_revision="a" * 40,
                license_id="mit",
                license_accepted_by="seed",
                license_accepted_at=datetime.now(UTC),
                status="ready",
            )
            session.add(artifact)
            session.commit()
            artifact_id = str(artifact.id)
        alias = f"{connections_a}/{made['local']}/models/{MODEL}/training-artifact"
        with ThreadPoolExecutor(8) as pool:
            answers = list(
                pool.map(
                    lambda _: request(
                        port,
                        "POST",
                        alias,
                        subject=admin_a,
                        body={"trainable_artifact_id": artifact_id},
                        timeout=60,
                    ),
                    range(8),
                )
            )
        shape = sorted(
            (
                a[0],
                a[1].get("changed", a[1].get("detail"))
                if isinstance(a[1], dict)
                else str(a[1])[:60],
            )
            for a in answers
        )
        with owner.connect() as conn:
            entries = conn.execute(
                text(
                    "SELECT count(*) FROM model_catalog_entries WHERE litellm_connection_id = :c "
                    "AND public_model_name = :m"
                ),
                {"c": uuid.UUID(str(made["local"])), "m": MODEL},
            ).scalar_one()
            changes = conn.execute(
                text(
                    "SELECT count(*) FROM model_catalog_mapping_changes ch "
                    "JOIN model_catalog_entries e ON e.id = ch.model_catalog_entry_id "
                    "WHERE e.litellm_connection_id = :c AND e.public_model_name = :m"
                ),
                {"c": uuid.UUID(str(made["local"])), "m": MODEL},
            ).scalar_one()
        # The store's own contract for racing first mappings (FTF-0308): the loser of the insert
        # is 409 catalog_version_conflict, never a database error or a second entry; a request
        # that runs after the winner committed sees the mapping unchanged.
        check(
            f"W 8 identical mappings of a new alias at once: exactly one changed, every other one "
            f"unchanged or 409 catalog_version_conflict ({shape}); one entry and one change "
            f"written ({entries}, {changes})",
            shape.count((200, True)) == 1
            and set(shape) <= {(200, True), (200, False), (409, "catalog_version_conflict")}
            and entries == 1
            and changes == 1,
        )
        # Authorization unchanged: organization B cannot reach organization A's records.
        status, _, _ = request(
            port,
            "POST",
            f"{connections_a}/{made['local']}/models/{MODEL}/training-artifact",
            subject=admin_b,
            body={"trainable_artifact_id": None},
            timeout=10,
        )
        check(f"organization B on A's catalog mapping is refused ({status})", status == 403)
        status, _, _ = request(
            port, "POST", reviews, subject=admin_b, body={"dataset_id": str(ids["dataset"])}
        )
        check(f"organization B on A's review queues is refused ({status})", status == 403)
    kv.shutdown()
    gateway.shutdown()
    for peer in peers:
        peer.close()


def _seed_storage() -> Any:
    """Review routers' storage factory. A non-None settings object is all the handlers need
    before their held OpenBao read; no S3 request is made before it."""
    from app.datasets.direct_object_storage_upload import UploadStorageSettings
    from app.services.storage_semantics_client import S3Credentials, S3Endpoint

    return UploadStorageSettings(
        S3Endpoint("http", "127.0.0.1", 9, "us-east-1"), S3Credentials("ak", "sk"), "l1b2"
    )


def _seed(factory: Any, org: uuid.UUID, project: uuid.UUID, suffix: str) -> dict[str, Any]:
    ctx = TenantContext(organization_id=org)
    actor = store.UploadActor("user", "seed", uuid.uuid4().hex)
    sha = hashlib.sha256(ROWS).hexdigest()
    objects: dict[str, bytes] = {}
    admin = mapping_store.MappingActor("user", "seed-admin", "organization_admin", "seed")
    with tenant_scoped_session_for(factory, ctx) as s:
        connection = create_dataset_source_connection(
            s,
            ctx,
            project_id=project,
            source_type="upload",
            display_name=f"l1b2-up-{suffix}",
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
            dataset_name=f"l1b2-rows-{suffix}",
            verified_size_bytes=len(ROWS),
            verified_sha256=sha,
            verified_content_type="application/jsonl",
            actor=actor,
        )
        memory = DatasetObjectStorage(client=MemoryClient(objects), bucket="seed")
        proposed = mapping_store.propose_dataset_mapping(
            s,
            ctx,
            project_id=project,
            dataset_id=dataset.id,
            mapping_document=MAPPING,
            storage=memory,
            actor=admin,
        )
        mapping_store.approve_dataset_mapping(
            s,
            ctx,
            project_id=project,
            mapping_id=proposed.id,
            expected_preview_sha256=proposed.preview_sha256,
            purpose="training",
            acknowledged_ignored_keys=[],
            storage=memory,
            actor=mapping_store.MappingActor(
                "user", "seed-approver", "organization_admin", "seed-2"
            ),
        )
        argilla = create_component_binding(
            s,
            ctx,
            component_key="argilla",
            deployment_mode="internal_service",
            approved_endpoint="https://127.0.0.1:9",
            secret_reference="openbao://secret/argilla/api_key",
            actor=ActorInfo("system", "seed", uuid.uuid4().hex),
        )
        scope, queue = uuid.uuid4(), uuid.uuid4()
        s.execute(
            text(
                "INSERT INTO argilla_review_scopes (id, organization_id, project_id, "
                "component_binding_id, argilla_workspace_id, argilla_workspace_name) "
                "VALUES (:i, :o, :p, :b, :w, :n)"
            ),
            {
                "i": scope,
                "o": org,
                "p": project,
                "b": argilla.id,
                "w": str(uuid.uuid4()),
                "n": f"sovra-{suffix}",
            },
        )
        s.execute(
            text(
                "INSERT INTO review_queues (id, organization_id, project_id, dataset_id, "
                "dataset_name, dataset_purpose, dataset_version, dataset_sha256, scope_id, "
                "argilla_dataset_name, quality_report_id, quality_report_sha256, "
                "excluded_positions_sha256, queue_snapshot_sha256, record_count, schema_version, "
                "status, created_by) VALUES (:i, :o, :p, :d, :n, :pu, :v, :h, :sc, "
                "'sovra-rq-' || repeat('0', 24), :qr, :h, :h, :h, 2, 'v1', 'building', 'seed')"
            ),
            {
                "i": queue,
                "o": org,
                "p": project,
                "d": dataset.id,
                "n": dataset.name,
                "pu": dataset.purpose,
                "v": dataset.version,
                "h": dataset.verified_sha256,
                "sc": scope,
                "qr": uuid.uuid4(),
            },
        )
    return {"dataset": dataset.id, "queue": queue}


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
        print(f"{CID} LiteLLM and Argilla handlers off the loop: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} LiteLLM and Argilla handlers off the loop: all checks passed")


if __name__ == "__main__":
    main()
