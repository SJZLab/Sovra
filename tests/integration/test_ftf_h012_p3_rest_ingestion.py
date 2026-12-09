#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,misc,union-attr,no-any-return,var-annotated"
# ruff: noqa: E501
"""FTF-H012-P3 -- REST JSON / agent-trace source ingestion on real services: a controlled, real
paginated HTTP API (a threaded HTTP server in this process, answering over real sockets with a
declared snapshot id, a bearer credential check, real 429s and a connection dropped mid-body), the
Factory's own PostgreSQL 16 as the restricted `sovra_app` role, the live SeaweedFS S3 API as the
Factory's dataset storage, a real OpenBao dev server holding each grant and credential, and a real
uvicorn server running the FTF-0500 connection routes and the FTF-H012 ingestion routes.

`tests/tasks/test_ftf_h012_p3.py` proves the connector and the runner with a fake API through the
FTF-H006 seam. This suite proves what only real sockets and services can:

K1  an agent-trace export of ~13 MiB (Arabic text, three 5 MiB parts) in 1-part steps through the
    real FTF-H006 guard: the Dataset is exactly the approved fields of every record in order, as an
    independent rendering; fields outside the grant never leave the source; the credential reached
    the API only in its declared header
K2  drift: the API's snapshot id changes after the pin -> `source_changed`, no Dataset, the partial
    extract removed
K3  interrupt / resume: the API drops a page mid-body -> `blocked` / `source_truncated`; real 429s
    past the retries -> `blocked` / `source_rate_limited` after honouring Retry-After; the next
    steps complete with exactly the expected bytes
K4  refusals that store nothing: a wrong credential (401), no declared snapshot id
    (`snapshot_unstable`), an empty collection, a non-JSON body, a missing records field, a trace
    grant without approved fields, an endpoint with a query, a private address the deployment did
    not allowlist, a declared boundary without the endpoint, a closed port (503), non-UTF-8
K5  `api` (whole records) and `production_conversations` exports complete
K6  a declared private boundary whose `source` surface names the API ingests through it
K7  another organization and another project see 404
K8  no response carries the endpoint, port, path, credential or a canary field

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, a `bao` binary (or
SOVRA_BAO_BINARY) and an S3 endpoint as in test_ftf_0501_direct_upload_s3.py.
Run: python3 tests/integration/test_ftf_h012_p3_rest_ingestion.py
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.privacy_boundary import parse_private_boundary  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.dataset_source_ingestion_routes import (  # noqa: E402
    build_dataset_source_ingestion_router,
)
from app.datasets.dataset_source_ingestion_service import IngestionRuntime  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-H012-P3"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
MIB = 1024**2
PART = 5 * MIB
BAO_ADDRESS = "http://127.0.0.1:18514"
BAO_TOKEN = f"sovra-h012p3-{uuid.uuid4().hex}"
FIELDS = ["id", "messages", "label"]


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0501_p1_dataset_uploads.py")
s3lab = _load("test_ftf_0501_direct_upload_s3.py")
bao = _load("test_ftf_0500_dataset_source_connection.py")
h1 = _load("test_ftf_h012_p1_s3_ingestion.py")
tls = _load("h012_tls_fixture.py")


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def rendered(records: list[dict[str, Any]], fields: list[str] | None = FIELDS) -> bytes:
    """An independent rendering of the extract: approved fields, sorted keys, compact UTF-8."""
    out = []
    for r in records:
        doc = r if fields is None else {f: r.get(f) for f in fields}
        out.append(
            json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        )
    return b"".join(line + b"\n" for line in out)


class Api:
    """The controlled API: `/v1/<collection>` pages through `after`/`limit`, declares
    `X-Snapshot-Id`, requires `Authorization: Bearer <token>`."""

    def __init__(self, token: str, context: Any = None) -> None:
        self.token = token
        self.collections: dict[str, list[dict[str, Any]]] = {}
        self.version = "snap-1"
        self.plan: list[str] = []  # one-shot behaviours for the next requests: "429", "cut", "500"
        self.seen_auth: list[str | None] = []
        self.paths: list[str] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return None

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                api.paths.append(self.path)
                api.seen_auth.append(self.headers.get("Authorization"))
                if api.plan:
                    action = api.plan.pop(0)
                    if action == "429":
                        return self._send(429, b"{}", {"Retry-After": "1"})
                    if action == "500":
                        return self._send(500, b"{}")
                    if action == "cut":
                        body = b'{"items": [' + b'{"id": 1},' * 5000
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body) * 4))
                        self.send_header("X-Snapshot-Id", api.version)
                        self.end_headers()
                        self.wfile.write(body)
                        self.wfile.flush()
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return None
                    if action in ("drip", "hdrip"):
                        # FTF-H012-P3-F1: a page whose body ("drip") or whose status line and
                        # headers ("hdrip") arrive one byte every 200 ms, for as long as the
                        # client stays.
                        body = b'{"items": [' + b'{"id": 1},' * 2000 + b'{"id": 1}], "next": null}'
                        head = (
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\nX-Snapshot-Id: {api.version}\r\n\r\n".encode()
                        )
                        dripped, sent = (head, body) if action == "hdrip" else (body, head)
                        try:
                            if action == "drip":
                                self.wfile.write(sent)
                                self.wfile.flush()
                            for byte in dripped:
                                self.wfile.write(bytes([byte]))
                                self.wfile.flush()
                                time.sleep(0.2)
                        except OSError:
                            pass
                        self.close_connection = True
                        return None
                    if action == "html":
                        return self._send(200, b"<html>", {"X-Snapshot-Id": api.version})
                    if action == "noversion":
                        return self._send(
                            200, json.dumps({"items": [{"id": 1}], "next": None}).encode()
                        )
                if self.headers.get("Authorization") != f"Bearer {api.token}":
                    return self._send(401, b'{"error": "unauthorized"}')
                name = parts.path.removeprefix("/v1/")
                if name not in api.collections:
                    return self._send(404, b"{}")
                query = parse_qs(parts.query)
                start = int(query.get("after", ["0"])[0])
                limit = int(query.get("limit", ["100"])[0])
                rows = api.collections[name]
                key = "data" if name == "wrongshape" else "items"
                following = str(start + limit) if start + limit < len(rows) else None
                body = json.dumps({key: rows[start : start + limit], "next": following}).encode()
                return self._send(200, body, {"X-Snapshot-Id": api.version})

            def _send(
                self, status: int, body: bytes, headers: dict[str, str] | None = None
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if context is not None:
            # https: the Control-plane TLS ruling admits only verified https REST sources.
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def trace(i: int) -> dict[str, Any]:
    return {
        "id": i,
        "messages": [
            {"role": "user", "content": f"سؤال رقم {i} " + "س" * 300},
            {"role": "assistant", "content": f'جواب {i} — "مقتبس"'},
        ],
        "label": "good" if i % 3 else None,
        # FTF-H012-P4: a trace carries its time, inside the grant's declared range (not exported).
        "at": f"2026-11-{1 + i % 28:02d}T12:00:00Z",
        "customer_email": f"CANARY-EMAIL-{i}@example.com",
        "internal_score": i / 7,
    }


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = bao._resolve_bao_binary()
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"K0 alembic upgrade head ({result.stderr[-300:]})", result.returncode == 0)
    if result.returncode != 0:
        return _finish()
    process = subprocess.Popen(
        [
            bao_binary,
            "server",
            "-dev",
            f"-dev-listen-address={BAO_ADDRESS.removeprefix('http://')}",
            f"-dev-root-token-id={BAO_TOKEN}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        bao.BAO_ADDRESS = BAO_ADDRESS
        bao._wait_for_bao_health()
        _run(migration_url, app_password)
    finally:
        process.terminate()
        process.wait(timeout=10)
    _finish()


def _run(migration_url: str, app_password: str) -> None:
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    client = S3Client(endpoint, credentials, timeout_seconds=60.0)
    suffix = uuid.uuid4().hex[:10]
    factory_bucket = f"sovra-h012p3-factory-{suffix}"
    client.create_bucket(factory_bucket)
    storage = dos.UploadStorageSettings(endpoint, credentials, factory_bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    token = secrets.token_urlsafe(24)
    # A throwaway CA the process trusts (FTF-H006 verifies with the default context, which reads
    # SSL_CERT_FILE), a server certificate for 127.0.0.1 it signed, and a rogue self-signed one.
    certs = tls.make_ca(Path(tempfile.mkdtemp(prefix="h012p3-tls-")))
    os.environ["SSL_CERT_FILE"] = str(certs["ca"])
    api = Api(token, tls.server_context(certs["cert"], certs["key"]))
    rogue = Api(token, tls.server_context(certs["rogue_cert"], certs["rogue_key"]))
    rogue.collections["traces"] = [trace(i) for i in range(1, 5)]
    plain = Api(token)
    plain.collections["traces"] = [trace(i) for i in range(1, 5)]
    traces = [trace(i) for i in range(1, 20001)]
    api.collections["traces"] = traces
    api.collections["conversations"] = traces[:2500]
    api.collections["records"] = [{"n": i, "nested": {"k": [i, "ü"]}} for i in range(1, 1501)]
    api.collections["empty"] = []
    api.collections["wrongshape"] = traces[:10]
    # Both loopbacks (as in the P1 proof): on a CI runner `localhost` is also ::1, and FTF-H006 requires
    # every resolved address to be allowed. The grants here name 127.0.0.1 literally.
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    sleeps: list[float] = []

    def runtime(**changes: Any) -> IngestionRuntime:
        args: dict[str, Any] = {
            "storage": storage,
            "secret_config": secret_config,
            "private_networks": loopback,
            "part_bytes": PART,
            "max_parts_per_step": 1,
            "sleep": sleeps.append,
        }
        args.update(changes)
        return IngestionRuntime(**args)

    runtime_state = {"runtime": runtime()}
    owner_engine = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    with Session(owner_engine) as session:
        org1 = Organization(name="Acme H012P3", slug=f"acme-h012p3-{suffix}")
        org2 = Organization(name="Globex H012P3", slug=f"globex-h012p3-{suffix}")
        session.add_all([org1, org2])
        session.flush()
        ws1 = Workspace(organization_id=org1.id, name="Main", slug="main")
        ws2 = Workspace(organization_id=org2.id, name="Main", slug="main")
        session.add_all([ws1, ws2])
        session.flush()

        def project(org: Organization, ws: Workspace, name: str) -> Project:
            return Project(
                organization_id=org.id,
                workspace_id=ws.id,
                name=name,
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )

        proj1, proj1b, proj2 = (
            project(org1, ws1, "p1"),
            project(org1, ws1, "p1b"),
            project(org2, ws2, "p2"),
        )
        session.add_all([proj1, proj1b, proj2])
        session.commit()
        org_ids = {"org1": org1.id, "org2": org2.id}
        p1_id, p1b_id, p2_id = proj1.id, proj1b.id, proj2.id

    fixture = h1.Principals(org_ids)
    app = FastAPI()
    app.include_router(
        build_dataset_source_connection_router(
            factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            secret_manager_config_factory=lambda: secret_config,
        )
    )
    app.include_router(
        build_dataset_source_ingestion_router(
            factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            runtime_factory=lambda: runtime_state["runtime"],
        )
    )
    seen: list[str] = []
    with p1._running_app(app) as base:
        host, port = base.removeprefix("http://").split(":")

        def route(
            method: str, path: str, body: Any, principal: str, key: str | None = None
        ) -> tuple[int, Any]:
            headers = {"X-Test-Principal": principal}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            if key is not None:
                headers["Idempotency-Key"] = key
            conn = http.client.HTTPConnection(host, int(port), timeout=300)
            try:
                conn.request(method, path, body=data, headers=headers)
                response = conn.getresponse()
                raw = response.read()
            finally:
                conn.close()
            seen.append(raw.decode("utf-8", "replace"))
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw

        def who(label: str) -> str:
            return f"user-{label}-admin"

        def sources(label: str, project_id: uuid.UUID) -> str:
            return f"/api/v1/organizations/{org_ids[label]}/projects/{project_id}/dataset-sources"

        def grant(collection: str = "traces", **changes: Any) -> dict[str, Any]:
            config: dict[str, Any] = {
                "endpoint": f"https://127.0.0.1:{api.port}/v1/{collection}",
                "params": {"from": "2026-11-01", "to": "2026-11-30"},
                "records_field": "items",
                "cursor_field": "next",
                "cursor_param": "after",
                "page_size_param": "limit",
                "page_size": 500,
                "version_header": "X-Snapshot-Id",
                "auth_header": "Authorization",
                "fields": FIELDS,
            }
            config.update(changes)
            return config

        def connect(
            config: dict[str, Any], *, source_type: str = "agent_traces", value: str | None = None
        ) -> str:
            if source_type != "api" and "time_field" not in config:
                # FTF-H012-P4: a trace grant declares its time scope and a schema of what it exports.
                exported = config.get("fields") if isinstance(config.get("fields"), list) else []
                config = {
                    **config,
                    "time_field": "at",
                    "time_range": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
                    "time_params": {"start": "since", "end": "until"},
                    "trace_schema": {
                        **{
                            f: ["string", "integer", "number", "boolean", "object", "array", "null"]
                            for f in exported
                        },
                        "at": "string",
                    },
                }
            body = {
                "source_type": source_type,
                "display_name": f"rest-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training", "held_out_evaluation"],
                "security_classification": "internal",
                "connection_config": config,
                "credential": json.dumps({"value": value or f"Bearer {token}"}),
            }
            status, created = route("POST", sources("org1", p1_id), body, who("org1"))
            check(
                f"fixture: {source_type} connection created (got {status} {created})", status == 201
            )
            return created["id"]

        def start(connection: str, key: str, *, encoding: str | None = None) -> tuple[int, Any]:
            body: dict[str, Any] = {"purpose": "training", "dataset_name": "rest-ingested"}
            if encoding is not None:
                body["encoding"] = encoding
            return route(
                "POST", f"{sources('org1', p1_id)}/{connection}/ingestions", body, who("org1"), key
            )

        def run(connection: str, ingestion: str) -> tuple[int, Any]:
            return route(
                "POST",
                f"{sources('org1', p1_id)}/{connection}/ingestions/{ingestion}/run",
                None,
                who("org1"),
            )

        def run_to_end(connection: str, ingestion: str, limit: int = 30) -> list[Any]:
            steps = []
            for _ in range(limit):
                status, view = run(connection, ingestion)
                steps.append((status, view))
                if status != 200 or view["status"] != "capturing":
                    break
            return steps

        def stored(dataset_id: str) -> bytes:
            with Session(owner_engine) as session:
                key = session.execute(
                    text(
                        "SELECT s.object_key FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :id"
                    ),
                    {"id": dataset_id},
                ).scalar_one()
            return b"".join(client.stream_object(factory_bucket, key))

        def nothing_stored(ingestion_id: str) -> bool:
            with Session(owner_engine) as session:
                org, proj, extract = session.execute(
                    text(
                        "SELECT organization_id, project_id, extract_session_id FROM dataset_source_ingestions WHERE id = :id"
                    ),
                    {"id": ingestion_id},
                ).one()
            key = f"tenants/{org}/projects/{proj}/uploads/{extract}/source"
            try:
                client.head_object(factory_bucket, key)
                exists = True
            except Exception:  # noqa: BLE001
                exists = False
            return not client.list_multipart_uploads(factory_bucket, prefix=key) and not exists

        def ingestion_count() -> int:
            with Session(owner_engine) as session:
                return session.execute(
                    text("SELECT count(*) FROM dataset_source_ingestions")
                ).scalar_one()

        expected = rendered(traces)
        check(
            f"K1 fixture: the extract spans three 5 MiB parts ({len(expected)} bytes)",
            len(expected) > 2 * PART,
        )

        # ---- K1 -----------------------------------------------------------------------------------
        conn1 = connect(grant())
        status, created = start(conn1, "k1-key-0001")
        check(
            f"K1 the start pins the declared snapshot (got {status} {created})",
            status == 201
            and created["source_type"] == "agent_traces"
            and created["snapshot_object_count"] == 500,
        )
        if status != 201:
            return  # reported above; nothing later can run without the ingestion
        steps = run_to_end(conn1, created["id"])
        final = steps[-1][1]
        check(
            f"K1 1-part steps complete ({[s[1].get('status') for s in steps]})",
            final.get("status") == "completed" and len(steps) >= 3,
        )
        if final.get("status") == "completed":
            data = stored(final["dataset_id"])
            check(
                "K1 the Dataset is exactly the approved fields of every trace, in order (independent rendering)",
                data == expected,
            )
            check(
                "K1 the recorded SHA-256 is of those bytes",
                final["content_sha256"] == hashlib.sha256(expected).hexdigest(),
            )
            check(
                "K1 fields outside the grant never leave the source",
                b"CANARY-EMAIL" not in data and b"internal_score" not in data,
            )
        check(
            "K1 every request carried the credential in its declared header",
            set(api.seen_auth) == {f"Bearer {token}"},
        )
        check(
            "K1 every request carried the grant's fixed params",
            all("from=2026-11-01" in p and "to=2026-11-30" in p for p in api.paths),
        )

        # ---- K2: drift ------------------------------------------------------------------------------
        conn2 = connect(grant())
        status, created = start(conn2, "k2-key-0001")
        run(conn2, created["id"])
        api.version = "snap-2"
        last = run_to_end(conn2, created["id"])[-1][1]
        api.version = "snap-1"
        check(
            f"K2 a new snapshot id fails the export as source_changed (got {last})",
            (last.get("status"), last.get("failure_code")) == ("failed", "source_changed"),
        )
        check(
            "K2 no Dataset and the partial extract is removed",
            last.get("dataset_id") is None and nothing_stored(created["id"]),
        )

        # ---- K3: a dropped page and real 429s, then resumed -----------------------------------------
        conn3 = connect(grant())
        status, created = start(conn3, "k3-key-0001")
        first = run(conn3, created["id"])[1]
        api.plan = ["cut"]
        status, cut = run(conn3, created["id"])
        check(
            f"K3 a page dropped mid-body blocks the step (got {status} {cut})",
            status == 200
            and (cut.get("status"), cut.get("last_error")) == ("blocked", "source_truncated"),
        )
        check(
            "K3 the committed parts are unchanged",
            cut.get("parts_stored") == first.get("parts_stored"),
        )
        sleeps.clear()
        api.plan = ["429", "429", "429"]
        status, limited = run(conn3, created["id"])
        check(
            f"K3 real 429s past the retries block the step as source_rate_limited after Retry-After ({limited}, {sleeps})",
            (limited.get("status"), limited.get("last_error")) == ("blocked", "source_rate_limited")
            and sleeps == [1.0, 1.0]
            and limited.get("not_before") is not None,
        )
        # FTF-H012-P4: no step calls the source before the source's own back-off (`not_before`).
        time.sleep(1.2)
        api.plan = ["500"]
        status, down = run(conn3, created["id"])
        check(
            f"K3 a 500 blocks the step as source_unavailable ({down})",
            (down.get("status"), down.get("last_error")) == ("blocked", "source_unavailable"),
        )
        last = run_to_end(conn3, created["id"])[-1][1]
        check(
            f"K3 resumed steps complete with exactly the expected bytes ({last.get('status')})",
            last.get("status") == "completed" and stored(last["dataset_id"]) == expected,
        )

        # ---- K9: a page that drips (FTF-H012-P3-F1) ------------------------------------------------
        # A step reads through the real guard with a 3 s budget: a dripped body, then dripped
        # headers, each end the step as source_too_slow at the budget; the API server keeps
        # answering while a step reads; the stall count grows and is not progress; resumed, the
        # export completes exactly.
        conn9 = connect(grant())
        status, created9 = start(conn9, "k9-key-0001")
        check(f"K9 the export pins (got {status})", status == 201)
        runtime_state["runtime"] = runtime(step_budget_s=3.0)
        try:
            api.plan = ["drip"]
            result9: dict[str, Any] = {}
            reading = threading.Thread(
                target=lambda: result9.update(view=run(conn9, created9["id"]))
            )
            started = time.monotonic()
            reading.start()
            time.sleep(1.0)
            side_status = route("GET", sources("org1", p1_id), None, who("org1"))[0]
            side_took = time.monotonic() - started
            reading.join(60)
            took = time.monotonic() - started
            status, dripped = result9["view"]
            check(
                f"K9 a dripped page body ends the step as source_too_slow at the budget "
                f"({status} {dripped.get('status')} {dripped.get('last_error')}, {took:.1f} s)",
                status == 200
                and (dripped.get("status"), dripped.get("last_error"))
                == ("blocked", "source_too_slow")
                and took < 12.0,
            )
            check(
                f"K9 the API answers another request while a step is reading ({side_status} after {side_took:.1f} s)",
                side_status == 200 and side_took < took,
            )
            api.plan = ["hdrip"]
            started = time.monotonic()
            status, headers9 = run(conn9, created9["id"])
            took = time.monotonic() - started
            check(
                f"K9 dripped headers end the step as source_too_slow at the budget "
                f"({headers9.get('last_error')}, {took:.1f} s); the stall count is 2, not progress "
                f"({dripped.get('stalled_steps')} then {headers9.get('stalled_steps')}, parts {headers9.get('parts_stored')})",
                (headers9.get("status"), headers9.get("last_error"))
                == ("blocked", "source_too_slow")
                and took < 12.0
                and dripped.get("stalled_steps") == 1
                and headers9.get("stalled_steps") == 2
                and headers9.get("parts_stored") == 0,
            )
        finally:
            api.plan = []
            runtime_state["runtime"] = runtime()
        last9 = run_to_end(conn9, created9["id"])[-1][1]
        check(
            f"K9 resumed, the export completes with exactly the expected bytes and no stall count "
            f"({last9.get('status')}, stalled {last9.get('stalled_steps')})",
            last9.get("status") == "completed"
            and stored(last9["dataset_id"]) == expected
            and last9.get("stalled_steps") == 0,
        )

        # ---- K4: refusals that store nothing --------------------------------------------------------
        before = ingestion_count()
        refusals: list[tuple[str, str, int, str, list[str], dict[str, Any]]] = [
            (
                "a wrong credential",
                connect(grant(), value="Bearer wrong"),
                422,
                "source_access_denied",
                [],
                {},
            ),
            (
                "no declared snapshot id",
                connect(grant()),
                422,
                "snapshot_unstable",
                ["noversion"],
                {},
            ),
            ("an empty collection", connect(grant("empty")), 422, "source_empty", [], {}),
            ("a non-JSON body", connect(grant()), 422, "source_contract_unknown", ["html"], {}),
            (
                "a missing records field",
                connect(grant("wrongshape")),
                422,
                "source_contract_unknown",
                [],
                {},
            ),
            (
                "a collection that does not exist",
                connect(grant("nosuch")),
                422,
                "source_changed",
                [],
                {},
            ),
            (
                "a trace grant without approved fields",
                connect(grant(fields=None)),
                422,
                "source_config_invalid",
                [],
                {},
            ),
            (
                "an endpoint with a query",
                connect(grant(endpoint=f"https://127.0.0.1:{api.port}/v1/traces?admin=1")),
                422,
                "source_config_invalid",
                [],
                {},
            ),
            (
                "a closed port",
                connect(grant(endpoint="https://127.0.0.1:1/v1/traces")),
                503,
                "source_unavailable",
                [],
                {},
            ),
            (
                "a plain http endpoint (never accepted)",
                connect(grant(endpoint=f"http://127.0.0.1:{plain.port}/v1/traces")),
                422,
                "source_config_invalid",
                [],
                {},
            ),
            (
                "a certificate the trust store does not verify",
                connect(grant(endpoint=f"https://127.0.0.1:{rogue.port}/v1/traces")),
                422,
                "source_tls_unverified",
                [],
                {},
            ),
            (
                "a non-UTF-8 encoding",
                connect(grant()),
                422,
                "encoding_not_allowed",
                [],
                {"encoding": "utf-16-le"},
            ),
        ]
        for label, connection, want_status, want_code, plan, extra in refusals:
            api.plan = list(plan)
            status, body = start(connection, f"k4-{uuid.uuid4().hex[:12]}", **extra)
            api.plan = []
            check(
                f"K4 {label}: {want_status} {want_code} (got {status} {body})",
                status == want_status and body == {"detail": want_code},
            )
        runtime_state["runtime"] = runtime(private_networks=())
        status, body = start(conn1, "k4-private-0001")
        check(
            f"K4 a private address the deployment did not allowlist is refused (got {status} {body})",
            status == 422 and body == {"detail": "source_refused_by_policy"},
        )
        boundary_doc = yaml.safe_load(
            (ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text()
        )
        runtime_state["runtime"] = runtime(
            private_networks=(), boundary=parse_private_boundary(boundary_doc)
        )
        status, body = start(conn1, "k4-boundary-0001")
        check(
            f"K4 a boundary without the API refuses it (got {status} {body})",
            status == 422 and body == {"detail": "source_outside_boundary"},
        )
        check("K4 no refusal stored an ingestion", ingestion_count() == before)

        # ---- K6: through a declared boundary ----------------------------------------------------------
        boundary_doc["surfaces"]["source"] = [
            {
                "name": "traces-api",
                "scheme": "https",
                "host": "127.0.0.1",
                "port": api.port,
                "network": "127.0.0.1/32",
            }
        ]
        runtime_state["runtime"] = runtime(
            private_networks=(), boundary=parse_private_boundary(boundary_doc)
        )
        convs = connect(grant("conversations"), source_type="production_conversations")
        status, created = start(convs, "k6-key-0001")
        last = (run_to_end(convs, created["id"]) if status == 201 else [(status, created)])[-1][1]
        check(
            f"K6 a production-conversation export through the declared boundary completes ({status}, {last.get('status')})",
            last.get("status") == "completed"
            and stored(last["dataset_id"]) == rendered(traces[:2500]),
        )
        runtime_state["runtime"] = runtime()

        # ---- K5: an api export of whole records ------------------------------------------------------
        recs = connect(grant("records", fields=None, page_size=1000), source_type="api")
        status, created = start(recs, "k5-key-0001")
        last = run_to_end(recs, created["id"])[-1][1]
        check(
            f"K5 an api export of whole records completes exactly ({last.get('status')})",
            last.get("status") == "completed"
            and stored(last["dataset_id"]) == rendered(api.collections["records"], None),
        )

        # ---- K7: isolation ------------------------------------------------------------------------------
        item = f"{conn1}/ingestions/{final.get('id')}"
        status, _ = route("GET", f"{sources('org2', p2_id)}/{item}", None, who("org2"))
        check(f"K7 another organization sees 404 (got {status})", status in (403, 404))
        status, _ = route("GET", f"{sources('org1', p1b_id)}/{item}", None, who("org1"))
        check(f"K7 another project sees 404 (got {status})", status == 404)
        status, _ = route("GET", f"{sources('org1', p1_id)}/{item}", None, who("org1"))
        check(f"K7 its own project sees it (got {status})", status == 200)

    forbidden = (
        token,
        f":{api.port}",
        "/v1/traces",
        "/v1/conversations",
        "CANARY-EMAIL",
        "127.0.0.1",
        "tenants/",
    )
    leaks = sorted({needle for body in seen for needle in forbidden if needle in body})
    check(
        f"K8 no response carries the endpoint, port, path, credential or a canary ({leaks})",
        not leaks,
    )
    api.server.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} REST ingestion integration: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} REST ingestion integration: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
