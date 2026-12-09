#!/usr/bin/env python3
"""FTF-LOOP1A -- network-reaching handlers off the event loop, on a real uvicorn server and a real
PostgreSQL, one handler per peer kind with the peer HELD at the transport boundary.

The real routers (LiteLLM connections, component bindings, direct object-storage uploads,
review queues) run on a real uvicorn loop against PostgreSQL 16 as the restricted `sovra_app`
role, with the real membership table and role lookup. Each peer is replaced, at its network
address, by a TCP server that accepts the connection and then answers nothing until released --
so the handler's real client (urllib, the S3 client, the TLS handshake) waits on a real socket.

P1 secret manager: LiteLLM `validate` -- the OpenBao read of the connection's key is held.
P2 LLM gateway: LiteLLM `models` -- the key is read (a local OpenBao KV answers), then the TLS
   handshake with the gateway is held.
P3 component health: component binding `validate` -- the health GET's TLS handshake is held.
P4 object store: upload `read_parts` -- the S3 ListMultipartUploads request is held.
P5 Argilla: review queue `list_items` -- the Argilla scope's credential read is held (the
   handler's first network call; an IP-literal endpoint makes no DNS lookup).

C  the model catalog's shared in-memory state (FTF-LOOP1A's one shared-state finding): `catalog`
   keeps a per-connection last-known-good catalog and anomaly detector for the router's life.
   On a worker thread, two requests can update one at once, so a per-router lock guards
   get-or-create and a per-connection lock guards every in-memory read and write -- never a
   network or database call. C1: 8 threads x 25 catalog GETs on one connection, against a gateway
   whose model list alternates between two overlapping 2,000-model sets, with a 1 us switch
   interval: every answer 200 (without the per-connection lock: "dictionary changed size during
   iteration", 500s). C2: the gateway holds one connection's discovery; while it waits, a second
   GET on the SAME connection and one on ANOTHER connection are answered within the bound (a lock
   held across the network call would make them wait).

For each: the held request is seen reaching its peer (the held server accepted its connection),
and while it waits, the other organization's guarded request is answered within IN_FLIGHT_S; once
the peer is released the held request is answered too (a typed failure, never a hang). With the
handler `async def` again (the code before FTF-LOOP1A) the other organization is not answered:
that half is the fault run (each handler reverted alone). Also reported per peer kind, not
asserted: whether the held request keeps a PostgreSQL connection checked out while it waits
(pg_stat_activity), the pool and limiter pressure LOOP-5 sizes.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_loop1a_off_loop.py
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
from packages.litellm_client.catalog_anomaly_detector import (  # noqa: E402
    CatalogAnomalyDetector,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal  # noqa: E402
from app.component_bindings.component_binding_crud import (  # noqa: E402
    ActorInfo,
    create_component_binding,
)
from app.component_bindings.component_binding_routes import (  # noqa: E402
    build_component_binding_router,
)
from app.datasets import dataset_upload_store as store  # noqa: E402
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    ActorInfo as ConnectionActor,
)
from app.datasets.dataset_source_connection_crud import (  # noqa: E402
    create_dataset_source_connection,
)
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.datasets.direct_object_storage_upload_routes import (  # noqa: E402
    build_direct_upload_router,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.litellm import model_catalog_routes  # noqa: E402
from app.litellm.connection_routes import build_litellm_connection_router  # noqa: E402
from app.litellm.model_catalog_routes import build_model_catalog_router  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

CID = "FTF-LOOP1A"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://idp.loop1a.example"
IN_FLIGHT_S = 2.0
SECRET_TOKEN = "loop1a-kv-token"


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


class KeyValueStore(BaseHTTPRequestHandler):
    """A local OpenBao KV v2 read: the LiteLLM key, so the gateway (P2) is the peer held."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("X-Vault-Token") != SECRET_TOKEN:
            self._json(403, {"errors": ["permission denied"]})
        elif self.path.startswith("/v1/secret/data/litellm/"):
            self._json(
                200, {"data": {"data": {"api_key": "sk-loop1a"}, "metadata": {"version": 1}}}
            )
        else:
            self._json(404, {"errors": []})

    def _json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CatalogGateway(BaseHTTPRequestHandler):
    """A local LiteLLM gateway for C: /v1/models alternates between two overlapping 2,000-model
    sets (every discovery adds and removes entries); with `hold_next` set, the next /v1/models
    request waits until `release` is set."""

    calls = 0
    size = 2000
    # C1: when set, /v1/models answers are gathered and released together, `barrier.parties` at a
    # time, so that many catalog requests record their discovery at the same instant.
    barrier: threading.Barrier | None = None
    hold_next = threading.Event()
    release = threading.Event()
    held = threading.Event()
    lock = threading.Lock()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        cls = CatalogGateway
        if self.path == "/v1/models":
            with cls.lock:
                cls.calls += 1
                n = cls.calls
                hold = cls.hold_next.is_set()
                if hold:
                    cls.hold_next.clear()
            if hold:
                cls.held.set()
                cls.release.wait(30)
            start = 0 if n % 2 else cls.size // 2
            payload: dict[str, object] = {
                "data": [{"id": f"m{i}"} for i in range(start, start + cls.size)]
            }
            if cls.barrier is not None:
                try:
                    cls.barrier.wait(30)
                except threading.BrokenBarrierError:
                    pass
            self._json(200, payload)
        elif self.path in ("/model/info", "/model_group/info"):
            self._json(200, {"data": []})
        else:
            self._json(404, {})

    def _json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OverlapDetector(CatalogAnomalyDetector):
    """The real anomaly detector, observed: it counts how many `record` calls run at once on one
    catalog (the most seen is kept), and pauses inside each to widen any race window. With the
    per-connection lock the most seen is 1; without it, simultaneous requests overlap."""

    gate = threading.Lock()
    active: dict[int, int] = {}
    most = 0

    def record(self, catalog: Any, result: Any, *, now: Any = None) -> Any:
        cls = OverlapDetector
        with cls.gate:
            cls.active[id(catalog)] = cls.active.get(id(catalog), 0) + 1
            cls.most = max(cls.most, cls.active[id(catalog)])
        try:
            time.sleep(0.05)
            return super().record(catalog, result, now=now)
        finally:
            with cls.gate:
                cls.active[id(catalog)] -= 1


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
    port: int, method: str, path: str, *, subject: str | None = None, timeout: float = IN_FLIGHT_S
) -> tuple[Any, Any, float]:
    began = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if subject:
        headers["X-Subject"] = subject
    try:
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = raw[:120]
        return response.status, body, time.monotonic() - began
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
    app_engine = create_engine(app_url)
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [Organization(name=f"L1A {n}", slug=f"l1a-{n}-{suffix}") for n in ("a", "b")]
        session.add_all(orgs)
        session.flush()
        spaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(spaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"l1a-{n}",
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

    peers = {name: HeldPeer() for name in ("secrets", "gateway", "health", "s3", "argilla-secret")}
    kv = ThreadingHTTPServer(("127.0.0.1", 0), KeyValueStore)
    threading.Thread(target=kv.serve_forever, daemon=True).start()
    kv_port = kv.server_address[1]
    routing: dict[str, Any] = {"litellm_secrets": peers["secrets"].port}

    def litellm_secrets() -> OpenBaoConfig:
        return OpenBaoConfig(
            address=f"http://127.0.0.1:{routing['litellm_secrets']}", token=SECRET_TOKEN
        )

    roles = build_role_lookup(factory)
    app = FastAPI()
    common: dict[str, Any] = {"principal_resolver": principal_from_header, "role_lookup": roles}
    app.include_router(
        build_litellm_connection_router(
            factory,
            secret_manager_config_factory=litellm_secrets,
            validation_policy_factory=lambda: loopback_policy("l1a-gateway", {"https"}),
            capability_policy_factory=lambda: loopback_policy("l1a-gateway", {"https"}),
            **common,
        )
    )
    # C: the router builds its detectors from this module global when a connection is first seen.
    model_catalog_routes.CatalogAnomalyDetector = OverlapDetector  # type: ignore[misc]
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), CatalogGateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    app.include_router(
        build_model_catalog_router(
            factory,
            secret_manager_config_factory=lambda: OpenBaoConfig(
                address=f"http://127.0.0.1:{kv_port}", token=SECRET_TOKEN
            ),
            validation_policy_factory=lambda: loopback_policy("l1a-catalog", {"http", "https"}),
            **common,
        )
    )
    app.include_router(
        build_component_binding_router(
            factory,
            health_policy_factory=lambda: loopback_policy("l1a-health", {"https"}),
            **common,
        )
    )
    s3 = UploadStorageSettings(
        S3Endpoint("http", "127.0.0.1", peers["s3"].port, "us-east-1"),
        S3Credentials("ak", "sk"),
        "l1a-bucket",
    )
    app.include_router(build_direct_upload_router(factory, storage_factory=lambda: s3, **common))
    app.include_router(
        build_review_queue_router(
            factory,
            openbao_factory=lambda: OpenBaoConfig(
                address=f"http://127.0.0.1:{peers['argilla-secret'].port}", token=SECRET_TOKEN
            ),
            storage_factory=lambda: None,
            argilla_policy_factory=lambda: loopback_policy("l1a-argilla", {"https"}),
            **common,
        )
    )

    # ---- seed: what each held handler reads before its network call -----------------------------
    ids = _seed(factory, org_a, project_a, peers, suffix)
    with p1._running_app(app) as base:
        port = int(base.rsplit(":", 1)[1])
        connections = "/api/v1/organizations/{}/connections/litellm"
        made = []
        for name, url in (("secrets", f"https://127.0.0.1:{peers['gateway'].port}"),):
            import urllib.request

            body = json.dumps(
                {
                    "name": f"l1a-{name}",
                    "base_url": url,
                    "secret_ref": "openbao://secret/litellm/orga/api_key",
                }
            ).encode()
            req = urllib.request.Request(
                base + connections.format(org_a),
                data=body,
                method="POST",
                headers={"Content-Type": "application/json", "X-Subject": admin_a},
            )
            with urllib.request.urlopen(req, timeout=10) as answer:
                made.append(json.loads(answer.read())["id"])
        check(f"a LiteLLM connection is created for organization A ({made})", len(made) == 1)
        connection = made[0]
        other = (connections.format(org_b), admin_b)

        def held_case(
            label: str,
            peer: HeldPeer,
            method: str,
            path: str,
            before: Callable[[], None] | None = None,
        ) -> None:
            if before:
                before()
            answers: list[tuple[Any, Any, float]] = []
            sender = threading.Thread(
                target=lambda: answers.append(
                    request(port, method, path, subject=admin_a, timeout=60)
                )
            )
            sender.start()
            reached = _until(lambda: peer.accepted >= 1, 15)
            time.sleep(0.3)
            in_tx = _idle_in_transaction(owner)
            status, _, took = request(port, "GET", other[0], subject=other[1])
            check(
                f"{label}: the held request reached its peer ({peer.accepted} connection(s) held); "
                f"organization B's guarded request is answered {status} in {took:.2f} s "
                f"(bound {IN_FLIGHT_S} s)",
                reached and status == 200 and took < IN_FLIGHT_S,
            )
            print(
                f"     [{CID}] {label}: reported -- the held request keeps {in_tx} PostgreSQL "
                f"connection(s) idle in a transaction while its peer is held",
                flush=True,
            )
            peer.release()
            sender.join(60)
            answer = answers[0] if answers else ("no answer", None, 0)
            check(
                f"{label}: once the peer is released the held request is answered "
                f"({answer[0]}, {str(answer[1])[:90]})",
                isinstance(answer[0], int),
            )

        held_case(
            "P1 secret manager (LiteLLM validate, the OpenBao read)",
            peers["secrets"],
            "POST",
            f"{connections.format(org_a)}/{connection}/validate",
        )
        held_case(
            "P2 LLM gateway (LiteLLM models, the TLS handshake)",
            peers["gateway"],
            "GET",
            f"{connections.format(org_a)}/{connection}/models",
            before=lambda: routing.__setitem__("litellm_secrets", kv_port),
        )
        held_case(
            "P3 component health (binding validate, the TLS handshake)",
            peers["health"],
            "POST",
            f"/api/v1/organizations/{org_a}/component-bindings/{ids['binding']}/validate",
        )
        held_case(
            "P4 object store (upload read_parts, ListMultipartUploads)",
            peers["s3"],
            "GET",
            f"/api/v1/organizations/{org_a}/projects/{project_a}/upload-sessions/"
            f"{ids['upload']}/parts",
        )
        held_case(
            "P5 Argilla (review queue list_items, the scope's credential read)",
            peers["argilla-secret"],
            "GET",
            f"/api/v1/organizations/{org_a}/projects/{project_a}/reviews/{ids['queue']}/items",
        )
        _catalog_concurrency(port, base, org_a, admin_a, gateway.server_address[1], owner)
        # The other organization sees none of organization A's records (authorization unchanged).
        status, body, _ = request(
            port, "GET", connections.format(org_b), subject=admin_b, timeout=10
        )
        check(
            f"organization B lists none of A's connections ({status}, {body!r})",
            status == 200 and body == [],
        )
        status, _, _ = request(
            port,
            "POST",
            f"{connections.format(org_a)}/{connection}/validate",
            subject=admin_b,
            timeout=10,
        )
        check(f"organization B on A's connection is refused ({status})", status == 403)
    kv.shutdown()
    for peer in peers.values():
        peer.close()
    del project_b


def _catalog_concurrency(
    port: int, base: str, org: uuid.UUID, admin: str, gw_port: int, owner: Any
) -> None:
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    connections = f"/api/v1/organizations/{org}/connections/litellm"
    ids = []
    for name in ("l1a-catalog-x", "l1a-catalog-y"):
        body = json.dumps(
            {
                "name": name,
                "base_url": f"https://127.0.0.1:{gw_port}",
                "secret_ref": "openbao://secret/litellm/orga/api_key",
            }
        ).encode()
        req = urllib.request.Request(
            base + connections,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "X-Subject": admin},
        )
        with urllib.request.urlopen(req, timeout=10) as answer:
            ids.append(json.loads(answer.read())["id"])
    x, y = ids
    # Test seeding: the create route admits https only; the local gateway speaks plain http, so
    # the two rows are pointed at it directly (the catalog's injected policy admits http here).
    with owner.begin() as conn:
        conn.execute(
            text("UPDATE litellm_connections SET base_url = :u WHERE id = ANY(:ids)"),
            {"u": f"http://127.0.0.1:{gw_port}", "ids": [uuid.UUID(i) for i in ids]},
        )
    warm = request(port, "GET", f"{connections}/{x}/catalog", subject=admin, timeout=30)
    check(
        f"C the catalog of a connection on the local gateway answers ({warm[0]}, "
        f"{len(warm[1].get('entries', [])) if isinstance(warm[1], dict) else warm[1]} entries)",
        warm[0] == 200 and isinstance(warm[1], dict) and len(warm[1]["entries"]) >= 2000,
    )
    # C1: concurrent GETs on one connection: every round, 8 discoveries are answered at the same
    # instant (a barrier at the gateway), alternating between two model sets, so 8 threads reach
    # the same catalog and detector together; the observed detector counts overlapping updates.
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    OverlapDetector.most = 0
    answers: list[Any] = []
    try:
        with ThreadPoolExecutor(8) as pool:
            for _ in range(10):
                CatalogGateway.barrier = threading.Barrier(8)
                answers += list(
                    pool.map(
                        lambda _: request(
                            port, "GET", f"{connections}/{x}/catalog", subject=admin, timeout=90
                        )[0],
                        range(8),
                    )
                )
    finally:
        CatalogGateway.barrier = None
        sys.setswitchinterval(previous)
    counts: dict[Any, int] = {}
    for status in answers:
        counts[status] = counts.get(status, 0) + 1
    check(
        f"C1 10 rounds of 8 catalog GETs on one connection released at once by the gateway "
        f"(2,000 models alternating, 1 us switch interval): every one answered 200 ({counts}), "
        f"and never more than one update of the connection's catalog at a time "
        f"(most at once: {OverlapDetector.most})",
        counts == {200: 80} and OverlapDetector.most == 1,
    )
    # C2: one connection's discovery held at the gateway; the lock is not held across it.
    CatalogGateway.release.clear()
    CatalogGateway.held.clear()
    CatalogGateway.hold_next.set()
    first: list[tuple[Any, Any, float]] = []
    sender = threading.Thread(
        target=lambda: first.append(
            request(port, "GET", f"{connections}/{x}/catalog", subject=admin, timeout=60)
        )
    )
    sender.start()
    held = CatalogGateway.held.wait(15)
    same = request(
        port, "GET", f"{connections}/{x}/catalog", subject=admin, timeout=IN_FLIGHT_S * 2
    )
    other = request(
        port, "GET", f"{connections}/{y}/catalog", subject=admin, timeout=IN_FLIGHT_S * 2
    )
    CatalogGateway.release.set()
    sender.join(60)
    check(
        f"C2 while one catalog GET waits on the gateway ({held}), a second GET on the same "
        f"connection is answered {same[0]} in {same[2]:.2f} s and one on another connection "
        f"{other[0]} in {other[2]:.2f} s (bound {IN_FLIGHT_S * 2} s): no lock across the call",
        held
        and same[0] == 200
        and same[2] < IN_FLIGHT_S * 2
        and other[0] == 200
        and other[2] < IN_FLIGHT_S * 2,
    )
    check(
        f"C2 the held GET is answered once the gateway answers ({first[0][0] if first else None})",
        bool(first) and first[0][0] == 200,
    )


def _seed(
    factory: Any, org: uuid.UUID, project: uuid.UUID, peers: dict[str, HeldPeer], suffix: str
) -> dict[str, Any]:
    ctx = TenantContext(organization_id=org)
    with tenant_scoped_session_for(factory, ctx) as s:
        health = create_component_binding(
            s,
            ctx,
            component_key="vllm",
            deployment_mode="existing_gateway",
            approved_endpoint=f"https://127.0.0.1:{peers['health'].port}",
            actor=ActorInfo("system", "seed", uuid.uuid4().hex),
        )
        connection = create_dataset_source_connection(
            s,
            ctx,
            project_id=project,
            source_type="upload",
            display_name=f"l1a-up-{suffix}",
            allowed_purposes=["training"],
            security_classification="internal",
            credential=None,
            connection_config=None,
            secret_manager_config=None,
            actor=ConnectionActor("user", "seed", uuid.uuid4().hex),
        )
        upload = store.create_upload_session(
            s,
            ctx,
            project_id=project,
            connection_id=connection.id,
            purpose="training",
            declared_size_bytes=1000,
            declared_sha256="a" * 64,
            declared_content_type="application/jsonl",
            max_bytes=2000,
            actor=store.UploadActor("user", "seed", uuid.uuid4().hex),
        )
        # A second, verified upload becomes the dataset the review queue is built on.
        verified = store.create_upload_session(
            s,
            ctx,
            project_id=project,
            connection_id=connection.id,
            purpose="training",
            declared_size_bytes=1000,
            declared_sha256="b" * 64,
            declared_content_type="application/jsonl",
            max_bytes=2000,
            actor=store.UploadActor("user", "seed", uuid.uuid4().hex),
        )
        dataset = store.record_upload_verified_and_create_dataset(
            s,
            ctx,
            project_id=project,
            upload_session_id=verified.id,
            dataset_name=f"l1a-{suffix}",
            verified_size_bytes=1000,
            verified_sha256="b" * 64,
            verified_content_type="application/jsonl",
            actor=store.UploadActor("user", "seed", uuid.uuid4().hex),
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
                "'sovra-rq-' || repeat('0', 24), :qr, :h, :h, :h, 1, 'v1', 'building', 'seed')"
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
        return {"binding": health.id, "upload": upload.id, "queue": queue}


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
        print(f"{CID} handlers off the loop on the real API: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} handlers off the loop on the real API: all checks passed")


if __name__ == "__main__":
    main()
