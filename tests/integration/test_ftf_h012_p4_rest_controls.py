#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,misc,union-attr,no-any-return,var-annotated"
# ruff: noqa: E501
"""FTF-H012-P4 -- REST import controls on real services: a real paginated HTTPS API (a threaded
server in this process, verified TLS), the Factory's PostgreSQL 16 as the restricted `sovra_app`
role, the live SeaweedFS S3 API as the Factory's dataset storage, a real OpenBao dev server
holding each grant, and a real uvicorn server running the FTF-0500 connection routes and the
FTF-H012 ingestion routes. `tests/tasks/test_ftf_h012_p4.py` proves the same behaviours with
fakes, by assertion; this suite proves what only the real services can:

L0  migration 0061: the `cancelled` status, `cancel_requested_at`, ck_dataset_source_ingestions_cancel
    and the final-state trigger, enforced by PostgreSQL; downgrade and upgrade on an empty table;
    a downgrade refused while a cancelled ingestion exists
L1  cancel is an access-controlled write (Law 18): another organization and another project get
    404 and change nothing, a viewer 403, an ml_engineer a held-out ingestion's 404; as the
    application role under another tenant the row is invisible (no row updated); the owner's
    project cancels (200), a second cancel is 409 `ingestion_not_cancellable`
L2  a cancel after a stored part: `cancelled`, no multipart upload and no object in SeaweedFS,
    no dataset
L3  a cancel sent over HTTP while a `/run` is in flight (sent while the API serves a page) is
    answered within IN_FLIGHT_S, and so is another organization's unrelated request: the
    ingestion handlers run off the event loop (FTF-H012-P4-F1); the step ends `cancelled` at
    the next page boundary, nothing stored
L4  the completion race on PostgreSQL row locks, both orders: cancel before the completing
    transaction -> `cancelled`, the finished object removed, no dataset; completion first ->
    `completed` with its dataset, the cancel 409
L9  the same race as two live PostgreSQL transactions, one holding the row uncommitted while the
    other acts (FTF-H012-P4-F1): completion holds / cancel arrives (the cancel waits, 409);
    the same without the cancel's row lock (the final-state trigger refuses; still the typed
    409, no 500);
    cancel holds / completion arrives (completion waits, ends cancelled, no dataset);
    record_outcome holds / cancel arrives (blocked: the cancel waits, then ends it at once;
    failed: 409); cancel holds / the step fails (record_outcome waits, ends cancelled)
L10 tenant context and row-level security hold on the threadpool: two organizations' list and
    read requests, interleaved on 16 threads while a step runs, each see only their own
    ingestion; the other's is 404
L5  de-duplication across 1-part steps on a declared record key: the Dataset is every distinct
    record once, in order (an independent rendering), `duplicates_dropped` exact; the same key
    with other content (in a later step) -> `failed` / `source_changed`, nothing stored
L6  a cursor cycle back to a page an earlier step read -> `failed` / `source_cursor_loop`
L7  traces: the range reaches the API as the declared parameters; a record outside the range or
    the schema -> `failed` with its typed code, nothing stored; a bad range refused at start
L8  429: a Retry-After the step can wait is waited (real time, between requests); a longer one
    blocks with `not_before` and no step calls the API before it; then it completes; a week-long
    one fails `source_retry_after_excessive`

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, a `bao` binary (or
SOVRA_BAO_BINARY) and an S3 endpoint as in test_ftf_0501_direct_upload_s3.py.
Run: python3 tests/integration/test_ftf_h012_p4_rest_controls.py
"""

from __future__ import annotations

import http.client
import importlib.util
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import dataset_source_ingestion_store as store  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.dataset_source_ingestion_routes import (  # noqa: E402
    build_dataset_source_ingestion_router,
)
from app.datasets.dataset_source_ingestion_service import IngestionRuntime  # noqa: E402
from app.datasets.dataset_upload_store import UploadActor  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-H012-P4"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
PART = 5 * 1024**2
BAO_ADDRESS = "http://127.0.0.1:18515"
BAO_TOKEN = f"sovra-h012p4-{uuid.uuid4().hex}"
FIELDS = ["id", "messages", "label"]
ANY = ["string", "integer", "number", "boolean", "object", "array", "null"]
# A request sent while a /run is in flight must be answered within this (FTF-H012-P4-F1).
IN_FLIGHT_S = 15.0
RANGE = {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}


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
p3i = _load("test_ftf_h012_p3_rest_ingestion.py")


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


class Api:
    """`/v1/<collection>` pages through `after`/`limit`, declares `X-Snapshot-Id`, requires the
    bearer token. `plan` answers the next requests with (status, headers); `cursor_at` overrides
    the next cursor served for a page offset; `on_page` runs before a page is served."""

    def __init__(self, token: str, context: Any) -> None:
        self.token = token
        self.collections: dict[str, list[dict[str, Any]]] = {}
        self.version = "snap-1"
        self.plan: list[tuple[int, dict[str, str]]] = []
        self.cursor_at: dict[tuple[str, int], str] = {}
        self.on_page: Callable[[str, int], None] | None = None
        self.paths: list[str] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return None

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                api.paths.append(self.path)
                if api.plan:
                    status, headers = api.plan.pop(0)
                    return self._send(status, b"{}", headers)
                if self.headers.get("Authorization") != f"Bearer {api.token}":
                    return self._send(401, b"{}")
                name = parts.path.removeprefix("/v1/")
                if name not in api.collections:
                    return self._send(404, b"{}")
                query = parse_qs(parts.query)
                start = int(query.get("after", ["0"])[0])
                limit = int(query.get("limit", ["100"])[0])
                if api.on_page is not None:
                    api.on_page(name, start)
                rows = api.collections[name]
                following: Any = str(start + limit) if start + limit < len(rows) else None
                following = api.cursor_at.get((name, start), following)
                body = json.dumps(
                    {"items": rows[start : start + limit], "next": following}
                ).encode()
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
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def trace(i: int, *, at: str | None = None) -> dict[str, Any]:
    record = p3i.trace(i)
    if at is not None:
        record["at"] = at
    return record


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = bao._resolve_bao_binary()
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"L0 alembic upgrade head ({result.stderr[-300:]})", result.returncode == 0)
    if result.returncode != 0:
        return _finish()
    _migration(migration_url)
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


def _schema(engine: Any) -> dict[str, Any]:
    with engine.connect() as conn:
        checks = dict(
            conn.execute(
                text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'dataset_source_ingestions'::regclass AND contype = 'c'"
                )
            ).all()
        )
        guard = conn.execute(
            text(
                "SELECT prosrc FROM pg_proc WHERE proname = 'dataset_source_ingestions_update_guard'"
            )
        ).scalar_one()
        column = conn.execute(
            text(
                "SELECT data_type FROM information_schema.columns WHERE table_name = "
                "'dataset_source_ingestions' AND column_name = 'cancel_requested_at'"
            )
        ).scalar()
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        cancelled = 0
        if column is not None:
            # FORCE RLS hides every tenant's rows from the owner too: count with it lifted, in a
            # transaction that is rolled back.
            with engine.connect() as scan:
                scan.execute(
                    text("ALTER TABLE dataset_source_ingestions NO FORCE ROW LEVEL SECURITY")
                )
                cancelled = scan.execute(
                    text(
                        "SELECT count(*) FROM dataset_source_ingestions "
                        "WHERE status = 'cancelled' OR cancel_requested_at IS NOT NULL"
                    )
                ).scalar_one()
                scan.rollback()
    return {
        "checks": checks,
        "guard": guard,
        "column": column,
        "version": version,
        "cancelled": cancelled,
    }


def _migration(migration_url: str) -> None:
    engine = create_engine(migration_url)
    now = _schema(engine)
    head = p1._alembic(["heads"], migration_url).stdout.split()[0]
    history = p1._alembic(["history"], migration_url).stdout
    check(
        f"L0 head is 0061 with cancel_requested_at ({now['version']}, {now['column']})",
        now["version"] == head
        and "0061_ingestion_cancel" in history
        and now["column"] == "timestamp with time zone",
    )
    check(
        "L0 the status CHECK admits cancelled; ck_dataset_source_ingestions_cancel ties it to cancel_requested_at",
        "'cancelled'" in now["checks"].get("ck_dataset_source_ingestions_status", "")
        and "cancel_requested_at IS NOT NULL"
        in now["checks"].get("ck_dataset_source_ingestions_cancel", "")
        and "cancel_requested_at IS NULL"
        in now["checks"].get("ck_dataset_source_ingestions_cancel", ""),
    )
    check(
        "L0 the final-state guard covers cancelled and lets cancel_requested_at move",
        "'cancelled'" in now["guard"] and "'cancel_requested_at'" in now["guard"],
    )
    if now["cancelled"]:
        check("L0 downgrade round trip needs no cancelled rows (a reused database)", False)
        engine.dispose()
        return
    down = p1._alembic(["downgrade", "0060_case_termination"], migration_url)
    after_down = _schema(engine)
    up = p1._alembic(["upgrade", "head"], migration_url)
    after_up = _schema(engine)
    check(
        f"L0 downgrade to 0060 and back to 0061 on a table with no cancel ({down.returncode}, {up.returncode})",
        down.returncode == 0
        and after_down["column"] is None
        and "ck_dataset_source_ingestions_cancel" not in after_down["checks"]
        and "'cancelled'" not in after_down["checks"]["ck_dataset_source_ingestions_status"]
        and "'cancelled'" not in after_down["guard"]
        and up.returncode == 0
        and after_up["version"] == now["version"],
    )
    engine.dispose()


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
    bucket = f"sovra-h012p4-factory-{suffix}"
    client.create_bucket(bucket)
    storage = dos.UploadStorageSettings(endpoint, credentials, bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    token = secrets.token_urlsafe(24)
    certs = tls.make_ca(Path(tempfile.mkdtemp(prefix="h012p4-tls-")))
    os.environ["SSL_CERT_FILE"] = str(certs["ca"])
    api = Api(token, tls.server_context(certs["cert"], certs["key"]))
    traces = [trace(i) for i in range(1, 20001)]
    api.collections["small"] = traces[:300]
    api.collections["big"] = traces
    # 15,000 distinct traces with 3,000 exact repeats spread through them (every fifth record
    # repeats the one 1,000 before it): the repeats cross the 1-part step boundaries.
    dups: list[dict[str, Any]] = []
    distinct: list[dict[str, Any]] = []
    repeats: list[int] = []
    for i, record in enumerate(traces[:15000]):
        dups.append(record)
        distinct.append(record)
        if i >= 1000 and i % 5 == 0:
            repeats.append(len(dups))
            dups.append(json.loads(json.dumps(traces[i - 1000])))
    api.collections["dups"] = dups
    drift = [json.loads(json.dumps(r)) for r in dups]
    # The last repeat: the same key as a record 1,000 earlier (an earlier step), other content.
    drift[repeats[-1]]["label"] = "changed"
    api.collections["drift"] = drift
    api.collections["cycle"] = traces
    api.collections["outside"] = [*traces[:12000], trace(12001, at="2025-06-01T00:00:00Z")]
    api.collections["schema"] = [
        *traces[:12000],
        {k: v for k, v in trace(12001).items() if k != "label"},
    ]
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))

    def runtime(**changes: Any) -> IngestionRuntime:
        args: dict[str, Any] = {
            "storage": storage,
            "secret_config": secret_config,
            "private_networks": loopback,
            "part_bytes": PART,
            "max_parts_per_step": 1,
        }
        args.update(changes)
        return IngestionRuntime(**args)

    runtime_state = {"runtime": runtime()}
    owner_engine = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    with Session(owner_engine) as session:
        org1 = Organization(name="Acme H012P4", slug=f"acme-h012p4-{suffix}")
        org2 = Organization(name="Globex H012P4", slug=f"globex-h012p4-{suffix}")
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
    with p1._running_app(app) as base:
        host, port = base.removeprefix("http://").split(":")

        def route(
            method: str,
            path: str,
            body: Any,
            principal: str,
            key: str | None = None,
            timeout: float = 300,
        ) -> tuple[int, Any]:
            headers = {"X-Test-Principal": principal}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            if key is not None:
                headers["Idempotency-Key"] = key
            conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
            try:
                conn.request(method, path, body=data, headers=headers)
                response = conn.getresponse()
                raw = response.read()
            finally:
                conn.close()
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw

        def sources(label: str, project_id: uuid.UUID) -> str:
            return f"/api/v1/organizations/{org_ids[label]}/projects/{project_id}/dataset-sources"

        admin = "user-org1-admin"

        def grant(
            collection: str, source_type: str = "agent_traces", **changes: Any
        ) -> dict[str, Any]:
            config: dict[str, Any] = {
                "endpoint": f"https://127.0.0.1:{api.port}/v1/{collection}",
                "params": {},
                "records_field": "items",
                "cursor_field": "next",
                "cursor_param": "after",
                "page_size_param": "limit",
                "page_size": 500,
                "version_header": "X-Snapshot-Id",
                "auth_header": "Authorization",
                "fields": FIELDS,
            }
            if source_type != "api":
                config.update(
                    time_field="at",
                    time_range=RANGE,
                    time_params={"start": "since", "end": "until"},
                    trace_schema={**{f: ANY for f in FIELDS}, "at": "string"},
                )
            config.update(changes)
            return config

        def connect(config: dict[str, Any], source_type: str = "agent_traces") -> str:
            body = {
                "source_type": source_type,
                "display_name": f"rest-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training", "held_out_evaluation"],
                "security_classification": "internal",
                "connection_config": config,
                "credential": json.dumps({"value": f"Bearer {token}"}),
            }
            status, created = route("POST", sources("org1", p1_id), body, admin)
            check(f"fixture: connection created ({status})", status == 201)
            return created["id"]

        def start(connection: str, key: str, purpose: str = "training") -> tuple[int, Any]:
            return route(
                "POST",
                f"{sources('org1', p1_id)}/{connection}/ingestions",
                {"purpose": purpose, "dataset_name": "rest-p4"},
                admin,
                key,
            )

        def item(
            connection: str,
            ingestion: str,
            label: str = "org1",
            project_id: uuid.UUID | None = None,
        ) -> str:
            return f"{sources(label, project_id or p1_id)}/{connection}/ingestions/{ingestion}"

        def run(connection: str, ingestion: str) -> tuple[int, Any]:
            return route("POST", f"{item(connection, ingestion)}/run", None, admin)

        def cancel(
            connection: str, ingestion: str, principal: str = admin, **kw: Any
        ) -> tuple[int, Any]:
            return route("POST", f"{item(connection, ingestion, **kw)}/cancel", None, principal)

        def in_flight(request: Callable[[], tuple[int, Any]]) -> tuple[int | str, Any, float]:
            """A request sent over HTTP while a `/run` holds the server: (status, body, seconds).
            `timeout` when the server cannot answer within IN_FLIGHT_S -- the event loop is
            blocked (FTF-H012-P4-F1: the ingestion handlers run off the loop)."""
            began = time.monotonic()
            try:
                status, body = request()
            except TimeoutError:
                return "timeout", None, time.monotonic() - began
            return status, body, time.monotonic() - began

        def http_cancel(connection: str, ingestion: str) -> tuple[int | str, Any, float]:
            return in_flight(
                lambda: route(
                    "POST",
                    f"{item(connection, ingestion)}/cancel",
                    None,
                    admin,
                    timeout=IN_FLIGHT_S,
                )
            )

        def other_principal() -> tuple[int | str, Any, float]:
            """Another organization's admin listing its own sources: unrelated to the step."""
            return in_flight(
                lambda: route(
                    "GET", sources("org2", p2_id), None, "user-org2-admin", timeout=IN_FLIGHT_S
                )
            )

        def run_to_end(connection: str, ingestion: str, limit: int = 30) -> list[Any]:
            views = []
            for _ in range(limit):
                status, view = run(connection, ingestion)
                views.append(
                    view if status == 200 else {"status": f"http-{status}", "detail": view}
                )
                if status != 200 or view["status"] != "capturing":
                    break
            return views

        def row(ingestion: str) -> dict[str, Any]:
            with Session(owner_engine) as session:
                return dict(
                    session.execute(
                        text(
                            "SELECT status, cancel_requested_at, dataset_id, organization_id, project_id, "
                            "extract_session_id, updated_at FROM dataset_source_ingestions WHERE id = :id"
                        ),
                        {"id": ingestion},
                    )
                    .mappings()
                    .one()
                )

        def key_of(ingestion: str) -> str:
            r = row(ingestion)
            return f"tenants/{r['organization_id']}/projects/{r['project_id']}/uploads/{r['extract_session_id']}/source"

        def nothing_stored(ingestion: str) -> bool:
            key = key_of(ingestion)
            try:
                client.head_object(bucket, key)
                exists = True
            except Exception:  # noqa: BLE001
                exists = False
            return not client.list_multipart_uploads(bucket, prefix=key) and not exists

        def uploads_held(ingestion: str) -> int:
            return len(client.list_multipart_uploads(bucket, prefix=key_of(ingestion)))

        def datasets() -> int:
            with Session(owner_engine) as session:
                return session.execute(text("SELECT count(*) FROM datasets")).scalar_one()

        def stored(dataset_id: str) -> bytes:
            with Session(owner_engine) as session:
                key = session.execute(
                    text(
                        "SELECT s.object_key FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :id"
                    ),
                    {"id": dataset_id},
                ).scalar_one()
            return b"".join(client.stream_object(bucket, key))

        # ---- L1: cancel is an access-controlled write ----------------------------------------
        small = connect(grant("small"))
        status, created = start(small, "l1-key-0001")
        check(f"L1 fixture: ingestion started ({status})", status == 201)
        ing = created["id"]
        before = row(ing)
        status, _ = cancel(small, ing, "user-org2-admin", label="org2", project_id=p2_id)
        check(
            f"L1 another organization's cancel is 404 ({status}) and changes nothing",
            status == 404 and row(ing) == before,
        )
        status, _ = cancel(small, ing, admin, project_id=p1b_id)
        check(
            f"L1 another project's cancel is 404 ({status}) and changes nothing",
            status == 404 and row(ing) == before,
        )
        status, _ = cancel(small, ing, "user-org1-viewer")
        check(
            f"L1 a viewer's cancel is 403 ({status}) and changes nothing",
            status == 403 and row(ing) == before,
        )
        # The application role, under another tenant, cannot see or change the row at all.
        other = TenantContext(organization_id=org_ids["org2"])
        refused = None
        try:
            with tenant_scoped_session_for(factory, other) as session:
                store.request_cancel(
                    session,
                    other,
                    project_id=p1_id,
                    connection_id=uuid.UUID(small),
                    ingestion_id=uuid.UUID(ing),
                    include_held_out=True,
                    now=datetime.now(UTC),
                    actor=UploadActor(actor_type="user", actor_id="x", request_id="r"),
                )
        except store.IngestionStoreError as exc:
            refused = exc.code
        with tenant_scoped_session_for(factory, other) as session:
            updated = session.execute(
                text(
                    "UPDATE dataset_source_ingestions SET cancel_requested_at = now() WHERE id = :id"
                ),
                {"id": ing},
            ).rowcount
        check(
            f"L1 as sovra_app under another tenant the row does not exist ({refused}, {updated} rows updated)",
            refused == "not_found" and updated == 0 and row(ing) == before,
        )
        status, view = cancel(small, ing)
        check(
            f"L1 the owning project cancels it ({status}, {view.get('status') if isinstance(view, dict) else view})",
            status == 200
            and view["status"] == "cancelled"
            and view["cancel_requested"] is True
            and nothing_stored(ing),
        )
        status, view = cancel(small, ing)
        check(
            f"L1 a second cancel is 409 ingestion_not_cancellable ({status}, {view})",
            status == 409 and view == {"detail": "ingestion_not_cancellable"},
        )
        held = connect(grant("small"))
        status, created = start(held, "l1-held-0001", purpose="held_out_evaluation")
        hrow = row(created["id"])
        status, _ = cancel(held, created["id"], "user-org1-ml")
        check(
            f"L1 an ml_engineer cannot see a held-out ingestion to cancel it ({status})",
            status == 404 and row(created["id"]) == hrow,
        )

        # L0 again: the guard and the CHECK hold on PostgreSQL itself.
        with Session(owner_engine) as session:
            errors = []
            for statement in (
                "UPDATE dataset_source_ingestions SET status = 'capturing' WHERE id = :id",
                "UPDATE dataset_source_ingestions SET cancel_requested_at = NULL WHERE id = :id",
            ):
                try:
                    session.execute(text(statement), {"id": ing})
                    session.commit()
                    errors.append(None)
                except Exception as exc:  # noqa: BLE001
                    session.rollback()
                    errors.append(type(exc).__name__)
        check(
            f"L0 a cancelled row is final in PostgreSQL ({errors})",
            errors == ["IntegrityError", "IntegrityError"],
        )
        fresh = connect(grant("small"))
        status, created = start(fresh, "l0-ck-0001")
        with Session(owner_engine) as session:
            outcomes = []
            for statement in (
                "UPDATE dataset_source_ingestions SET status = 'cancelled' WHERE id = :id",
            ):
                try:
                    session.execute(text(statement), {"id": created["id"]})
                    session.commit()
                    outcomes.append(None)
                except Exception as exc:  # noqa: BLE001
                    session.rollback()
                    outcomes.append(str(getattr(exc, "orig", exc)).split("\n")[0][:120])
        check(
            f"L0 cancelled without cancel_requested_at violates the CHECK ({outcomes})",
            outcomes and outcomes[0] and "ck_dataset_source_ingestions_cancel" in outcomes[0],
        )
        with Session(owner_engine) as session:
            before = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        down = p1._alembic(["downgrade", "0060_case_termination"], migration_url)
        with Session(owner_engine) as session:
            version = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        check(
            f"L0 a downgrade with a cancelled ingestion present is refused ({down.returncode}, {version})",
            down.returncode != 0
            and "dataset_source_ingestions_cancelled_present" in down.stderr
            and version == before,
        )

        # ---- L2: a cancel after a stored part ------------------------------------------------
        big = connect(grant("big"))
        status, created = start(big, "l2-key-0001")
        ing = created["id"]
        status, first = run(big, ing)
        held_parts = uploads_held(ing)
        count = datasets()
        status, view = cancel(big, ing)
        check(
            f"L2 after a stored part ({first.get('parts_stored')} part, {held_parts} upload): cancelled, nothing in SeaweedFS, no dataset",
            first.get("parts_stored") == 1
            and held_parts == 1
            and status == 200
            and view["status"] == "cancelled"
            and nothing_stored(ing)
            and datasets() == count,
        )

        # ---- L3: a cancel while the step runs -------------------------------------------------
        big3 = connect(grant("big"))
        status, created = start(big3, "l3-key-0001")
        ing3 = created["id"]
        fired: list[Any] = []
        unrelated: list[Any] = []

        def cancel_on_second_page(name: str, offset: int) -> None:
            if name == "big" and offset == 500 and not fired:
                unrelated.append(other_principal())
                fired.append(http_cancel(big3, ing3))

        api.on_page = cancel_on_second_page
        try:
            status, ran = run(big3, ing3)
        finally:
            api.on_page = None
        check(
            f"L3 while /run is in flight, another principal's request is answered within "
            f"{IN_FLIGHT_S:.0f} s ({unrelated[0][:1] if unrelated else None}, "
            f"{unrelated[0][2] if unrelated else 0:.2f} s)",
            unrelated and unrelated[0][0] == 200 and unrelated[0][2] < IN_FLIGHT_S,
        )
        check(
            f"L3 a cancel sent over HTTP while the step reads is answered "
            f"({fired[0][0] if fired else None}, {fired[0][2] if fired else 0:.2f} s), recorded "
            f"and the step ends it at the next page ({ran.get('status')})",
            fired
            and fired[0][0] == 200
            and fired[0][2] < IN_FLIGHT_S
            and fired[0][1]["status"] == "capturing"
            and fired[0][1]["cancel_requested"] is True
            and ran.get("status") == "cancelled"
            and nothing_stored(ing3),
        )

        # ---- L4: the completion race, both orders ---------------------------------------------
        race = connect(grant("small"))
        status, created = start(race, "l4-key-0001")
        ing4 = created["id"]
        count = datasets()
        saved = service._finalize

        def finalize_then_cancel(*a: Any, **k: Any) -> Any:
            result = saved(*a, **k)
            fired.append(http_cancel(race, ing4))
            return result

        service._finalize = finalize_then_cancel
        try:
            views = run_to_end(race, ing4)
        finally:
            service._finalize = saved
        check(
            f"L4 cancel before the completing transaction wins: cancelled, the finished object removed, no dataset ({views[-1].get('status')})",
            views[-1].get("status") == "cancelled"
            and views[-1].get("dataset_id") is None
            and nothing_stored(ing4)
            and datasets() == count,
        )
        race2 = connect(grant("small"))
        status, created = start(race2, "l4-key-0002")
        done = run_to_end(race2, created["id"])[-1]
        status, refused_view = cancel(race2, created["id"])
        check(
            f"L4 completion first wins: completed with its dataset, the cancel 409 ({done.get('status')}, {status})",
            done.get("status") == "completed"
            and done.get("dataset_id")
            and status == 409
            and row(created["id"])["cancel_requested_at"] is None
            and datasets() == count + 1,
        )

        # ---- L9: the race on real row locks, two live transactions (FTF-H012-P4-F1) ---------------
        # One transaction holds the row (its write flushed, uncommitted) while the other acts over
        # HTTP; HOLD_S later the holder commits. `waited` proves the second really waited on it.
        HOLD_S = 1.5

        def background(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
            out: list[Any] = []

            def body() -> None:
                began = time.monotonic()
                try:
                    out.append((fn(), time.monotonic() - began))
                except Exception as exc:  # noqa: BLE001 -- reported by the check below
                    out.append((("raised", type(exc).__name__), time.monotonic() - began))

            thread = threading.Thread(target=body, daemon=True)
            thread.start()
            return thread, out

        def holding(name: str) -> tuple[threading.Event, threading.Event, Callable[[], None]]:
            """Wraps `store.<name>`: after its write it signals `held` and keeps the transaction
            open until `go` (at most IN_FLIGHT_S). Returns (held, go, restore)."""
            saved_fn = getattr(store, name)
            held, go = threading.Event(), threading.Event()

            def wrapper(*a: Any, **k: Any) -> Any:
                result = saved_fn(*a, **k)
                held.set()
                go.wait(IN_FLIGHT_S)
                return result

            setattr(store, name, wrapper)
            return held, go, lambda: setattr(store, name, saved_fn)

        def release_after(go: threading.Event, seconds: float = HOLD_S) -> None:
            threading.Timer(seconds, go.set).start()

        def watch_locks() -> tuple[threading.Event, list[int]]:
            """Polls pg_locks (readable by every role) for a row-lock request not yet granted
            while an order runs: the proof that one transaction really waited on the
            other, not merely that a thread was slow."""
            stop, seen = threading.Event(), []
            query = text(
                # A row-lock wait is a wait on the holder's transaction id (`database` is NULL).
                "SELECT count(*) FROM pg_locks "
                "WHERE NOT granted AND locktype IN ('transactionid', 'tuple')"
            )

            def poll() -> None:
                with owner_engine.connect() as conn:
                    while not stop.is_set():
                        waiting = conn.execute(query).scalar_one()
                        conn.rollback()
                        if waiting:
                            seen.append(waiting)
                        stop.wait(0.02)

            threading.Thread(target=poll, daemon=True).start()
            return stop, seen

        joining: list[Any] = []
        lock_waits: dict[str, list[int]] = {}

        # (a) completion holds the row, the cancel arrives: the cancel waits, then 409.
        ra = connect(grant("small"))
        status, created = start(ra, "l9-key-0001")
        ing_a = created["id"]
        count = datasets()
        stop, lock_waits["a"] = watch_locks()
        held, go, restore = holding("complete_ingestion")
        try:
            runner, ran_a = background(lambda: run(ra, ing_a))
            got = held.wait(IN_FLIGHT_S)
            canceller, cancelled_a = background(lambda: cancel(ra, ing_a))
            time.sleep(HOLD_S)
            waiting = canceller.is_alive()
            go.set()
            canceller.join(IN_FLIGHT_S)
            runner.join(IN_FLIGHT_S)
        finally:
            go.set()
            restore()
            stop.set()
        check(
            f"L9a completion holds, cancel arrives: the cancel waited on the lock ({waiting}), "
            f"then 409 ingestion_not_cancellable ({cancelled_a[0][0] if cancelled_a else None}); "
            f"completed with its dataset ({ran_a[0][0][1].get('status') if ran_a and ran_a[0][0][0] == 200 else ran_a})",
            got
            and waiting
            and cancelled_a
            and cancelled_a[0][0] == (409, {"detail": "ingestion_not_cancellable"})
            and ran_a
            and ran_a[0][0][1].get("status") == "completed"
            and row(ing_a)["status"] == "completed"
            and row(ing_a)["cancel_requested_at"] is None
            and datasets() == count + 1,
        )

        # (a') the same race with the cancel's row lock taken away in-process: the database's own
        # final-state trigger refuses the write on the completed row, and the route still
        # answers its typed 409 -- never a 500.
        rb = connect(grant("small"))
        status, created = start(rb, "l9-key-0002")
        ing_b = created["id"]
        count = datasets()
        saved_fetch = store._fetch
        stop, lock_waits["a'"] = watch_locks()
        held, go, restore = holding("complete_ingestion")
        try:
            runner, ran_b = background(lambda: run(rb, ing_b))
            got = held.wait(IN_FLIGHT_S)
            store._fetch = lambda *a, **k: saved_fetch(*a, **{**k, "for_update": False})
            canceller, cancelled_b = background(lambda: cancel(rb, ing_b))
            release_after(go)
            canceller.join(IN_FLIGHT_S)
            runner.join(IN_FLIGHT_S)
        finally:
            go.set()
            store._fetch = saved_fetch
            restore()
            stop.set()
        check(
            f"L9a' without the cancel's row lock the final-state trigger refuses the write on the completed row and the route "
            f"answers 409 ingestion_not_cancellable, not a 500 ({cancelled_b[0][0] if cancelled_b else None})",
            got
            and cancelled_b
            and cancelled_b[0][0] == (409, {"detail": "ingestion_not_cancellable"})
            and row(ing_b)["status"] == "completed"
            and row(ing_b)["cancel_requested_at"] is None
            and datasets() == count + 1,
        )

        # (b) the cancel holds the row, the completion arrives: completion waits, sees the cancel,
        # and the step ends it cancelled with the finished object removed and no dataset.
        rc = connect(grant("small"))
        status, created = start(rc, "l9-key-0003")
        ing_c = created["id"]
        count = datasets()
        stop, lock_waits["b"] = watch_locks()
        held, go, restore = holding("request_cancel")
        saved_finalize = service._finalize
        cancelled_c: list[Any] = []
        completing: list[float] = []
        saved_complete = store.complete_ingestion

        def finalize_then_hold(*a: Any, **k: Any) -> Any:
            result = saved_finalize(*a, **k)
            joining.append(background(lambda: cancel(rc, ing_c)))
            cancelled_c.append(joining[-1][1])
            held.wait(IN_FLIGHT_S)
            release_after(go)
            return result

        def timed_complete(*a: Any, **k: Any) -> Any:
            began = time.monotonic()
            try:
                return saved_complete(*a, **k)
            finally:
                completing.append(time.monotonic() - began)

        service._finalize = finalize_then_hold
        store.complete_ingestion = timed_complete
        try:
            status, ran_c = run(rc, ing_c)
        finally:
            go.set()
            service._finalize = saved_finalize
            store.complete_ingestion = saved_complete
            restore()
            stop.set()
        for pending, _ in joining:
            pending.join(IN_FLIGHT_S)
        answer_c = cancelled_c[0][0][0] if cancelled_c and cancelled_c[0] else None
        check(
            f"L9b cancel holds, completion arrives: the completion waited on the lock "
            f"({completing[0] if completing else 0:.2f} s), the cancel 200 "
            f"({answer_c[0] if answer_c else None}), the step ended it {ran_c.get('status')}, "
            "the finished object removed, no dataset",
            status == 200
            and completing
            and completing[0] >= HOLD_S * 0.8
            and answer_c
            and answer_c[0] == 200
            and answer_c[1]["cancel_requested"] is True
            and ran_c.get("status") == "cancelled"
            and ran_c.get("dataset_id") is None
            and nothing_stored(ing_c)
            and datasets() == count,
        )

        # (c) record_outcome holds the row (a blocked step), the cancel arrives: the cancel waits,
        # then finds no lease and ends it at once. A cancel that read the row without its lock
        # would only have asked for a cancel on a row whose step had already gone.
        rd = connect(grant("small"))
        status, created = start(rd, "l9-key-0004")
        ing_d = created["id"]
        api.plan = [(503, {})]
        stop, lock_waits["c"] = watch_locks()
        held, go, restore = holding("record_outcome")
        try:
            runner, ran_d = background(lambda: run(rd, ing_d))
            got = held.wait(IN_FLIGHT_S)
            canceller, cancelled_d = background(lambda: cancel(rd, ing_d))
            time.sleep(HOLD_S)
            waiting = canceller.is_alive()
            go.set()
            canceller.join(IN_FLIGHT_S)
            runner.join(IN_FLIGHT_S)
        finally:
            go.set()
            api.plan = []
            restore()
            stop.set()
        answer_d = cancelled_d[0][0] if cancelled_d else None
        check(
            f"L9c record_outcome holds, cancel arrives: the cancel waited ({waiting}), then "
            f"ended it at once ({answer_d}); the step answered "
            f"{ran_d[0][0][1].get('status') if ran_d and ran_d[0][0][0] == 200 else ran_d}",
            got
            and waiting
            and answer_d
            and answer_d[0] == 200
            and answer_d[1]["status"] == "cancelled"
            and ran_d
            and ran_d[0][0][1].get("status") == "blocked"
            and row(ing_d)["status"] == "cancelled"
            and row(ing_d)["cancel_requested_at"] is not None,
        )
        # ... and a step that FAILED under the lock: the cancel answers 409, the row stays failed.
        re_ = connect(grant("small"))
        status, created = start(re_, "l9-key-0005")
        ing_e = created["id"]
        api.plan = [(404, {})]
        stop, lock_waits["c'"] = watch_locks()
        held, go, restore = holding("record_outcome")
        try:
            runner, ran_e = background(lambda: run(re_, ing_e))
            got = held.wait(IN_FLIGHT_S)
            canceller, cancelled_e = background(lambda: cancel(re_, ing_e))
            release_after(go)
            canceller.join(IN_FLIGHT_S)
            runner.join(IN_FLIGHT_S)
        finally:
            go.set()
            api.plan = []
            restore()
            stop.set()
        check(
            f"L9c' a failed outcome holds, cancel arrives: 409 ingestion_not_cancellable "
            f"({cancelled_e[0][0] if cancelled_e else None}), the row stays failed",
            got
            and cancelled_e
            and cancelled_e[0][0] == (409, {"detail": "ingestion_not_cancellable"})
            and row(ing_e)["status"] == "failed"
            and row(ing_e)["cancel_requested_at"] is None,
        )

        # (d) the cancel holds the row, the step fails: the failure's record_outcome waits, sees
        # the cancel, and the row ends cancelled, never failed and never left leased.
        rf = connect(grant("big"))
        status, created = start(rf, "l9-key-0006")
        ing_f = created["id"]
        stop, lock_waits["d"] = watch_locks()
        held, go, restore = holding("request_cancel")
        cancelled_f: list[Any] = []
        outcome_wait: list[float] = []
        saved_outcome = store.record_outcome

        def cancel_then_fail(name: str, offset: int) -> None:
            if name == "big" and offset == 0 and not cancelled_f:
                joining.append(background(lambda: cancel(rf, ing_f)))
                cancelled_f.append(joining[-1][1])
                held.wait(IN_FLIGHT_S)
                api.plan = [(404, {})]  # the next page: the collection is gone

        def timed_outcome(*a: Any, **k: Any) -> Any:
            release_after(go)
            began = time.monotonic()
            try:
                return saved_outcome(*a, **k)
            finally:
                outcome_wait.append(time.monotonic() - began)

        api.on_page = cancel_then_fail
        store.record_outcome = timed_outcome
        try:
            status, ran_f = run(rf, ing_f)
        finally:
            go.set()
            api.on_page = None
            api.plan = []
            store.record_outcome = saved_outcome
            restore()
            stop.set()
        for pending, _ in joining:
            pending.join(IN_FLIGHT_S)
        answer_f = cancelled_f[0][0][0] if cancelled_f and cancelled_f[0] else None
        check(
            f"L9d cancel holds, the step fails: record_outcome waited "
            f"({outcome_wait[0] if outcome_wait else 0:.2f} s), the cancel 200, the row ends "
            f"{ran_f.get('status')} ({row(ing_f)['status']}), nothing stored",
            status == 200
            and outcome_wait
            and outcome_wait[0] >= HOLD_S * 0.8
            and answer_f
            and answer_f[0] == 200
            and ran_f.get("status") == "cancelled"
            and row(ing_f)["status"] == "cancelled"
            and nothing_stored(ing_f),
        )

        check(
            f"L9 every order really waited on a PostgreSQL row lock (ungranted locks seen in "
            f"pg_locks: { {k: bool(v) for k, v in lock_waits.items()} })",
            len(lock_waits) == 6 and all(lock_waits.values()),
        )

        # ---- L10: tenant context and RLS hold on the threadpool (FTF-H012-P4-F1) -------------------
        # The ingestion handlers now run on FastAPI's threadpool. Two organizations' requests,
        # interleaved on many threads while a step runs, each see only their own rows.
        from concurrent.futures import ThreadPoolExecutor

        org2_admin = "user-org2-admin"
        status, made = route(
            "POST",
            sources("org2", p2_id),
            {
                "source_type": "agent_traces",
                "display_name": f"rest-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "connection_config": grant("small"),
                "credential": json.dumps({"value": f"Bearer {token}"}),
            },
            org2_admin,
        )
        check(f"fixture: org2 connection created ({status})", status == 201)
        conn2 = made["id"]
        status, made2 = route(
            "POST",
            f"{sources('org2', p2_id)}/{conn2}/ingestions",
            {"purpose": "training", "dataset_name": "rest-p4-org2"},
            org2_admin,
            "l10-key-0002",
        )
        conn1 = connect(grant("small"))
        status1, made1 = start(conn1, "l10-key-0001")
        check(
            f"fixture: one ingestion per organization ({status1}, {status})",
            (status1, status) == (201, 201),
        )
        own = {
            "org1": (admin, p1_id, conn1, made1["id"]),
            "org2": (org2_admin, p2_id, conn2, made2["id"]),
        }
        busy = connect(grant("big"))
        status, busy_made = start(busy, "l10-key-0003")

        def probe(label: str) -> list[str]:
            principal, project, conn, ing = own[label]
            other = own["org2" if label == "org1" else "org1"][3]
            base = f"{sources(label, project)}/{conn}/ingestions"
            problems = []
            status, listed = route("GET", base, None, principal)
            ids = {i["id"] for i in listed.get("items", [])} if status == 200 else set()
            if status != 200 or ids != {ing}:
                problems.append(f"{label} list {status} {sorted(ids)}")
            status, one = route("GET", f"{base}/{ing}", None, principal)
            if status != 200 or one.get("id") != ing:
                problems.append(f"{label} read own {status}")
            status, foreign = route("GET", f"{base}/{other}", None, principal)
            if (status, foreign) != (404, {"detail": "not_found"}):
                problems.append(f"{label} read other organization's {status}")
            return problems

        with ThreadPoolExecutor(max_workers=16) as pool:
            stepping = pool.submit(run, busy, busy_made["id"])
            futures = [pool.submit(probe, "org1" if i % 2 else "org2") for i in range(48)]
            found = [p for f in futures for p in f.result(timeout=120)]
            stepped = stepping.result(timeout=300)
        check(
            f"L10 48 interleaved requests from two organizations on the threadpool while a step "
            f"runs ({stepped[0]}): each sees only its own ingestion, the other's is 404 ({found[:3]})",
            found == [] and stepped[0] == 200,
        )

        # ---- L5: de-duplication across steps -----------------------------------------------------
        dedup = connect(grant("dups", record_key="id"))
        status, created = start(dedup, "l5-key-0001")
        views = run_to_end(dedup, created["id"])
        final = views[-1]
        check(
            f"L5 across {len(views)} 1-part steps: every distinct record once, in order; {final.get('duplicates_dropped')} dropped",
            final.get("status") == "completed"
            and len(views) >= 3
            and final.get("duplicates_dropped") == len(dups) - len(distinct)
            and stored(final["dataset_id"]) == p3i.rendered(distinct),
        )
        drifted = connect(grant("drift", record_key="id"))
        status, created = start(drifted, "l5-key-0002")
        last = run_to_end(drifted, created["id"])[-1]
        check(
            f"L5 the same key with other content in a later step fails source_changed, nothing stored ({last.get('status')}, {last.get('failure_code')})",
            (last.get("status"), last.get("failure_code")) == ("failed", "source_changed")
            and nothing_stored(created["id"]),
        )

        # ---- L6: a cursor cycle across steps ------------------------------------------------------
        api.cursor_at[("cycle", 15000)] = "500"
        cyc = connect(grant("cycle"))
        status, created = start(cyc, "l6-key-0001")
        last = run_to_end(cyc, created["id"])[-1]
        check(
            f"L6 a cursor back to a page an earlier step read fails source_cursor_loop ({last.get('status')}, {last.get('failure_code')}, {last.get('parts_stored')} parts first)",
            (last.get("status"), last.get("failure_code")) == ("failed", "source_cursor_loop")
            and nothing_stored(created["id"]),
        )

        # ---- L7: traces ---------------------------------------------------------------------------
        api.paths.clear()
        ranged = connect(grant("small"))
        status, created = start(ranged, "l7-key-0001")
        done = run_to_end(ranged, created["id"])[-1]
        sent = [parse_qs(urlsplit(p).query) for p in api.paths]
        check(
            f"L7 the time range reaches the API as the declared parameters on every page ({len(sent)} requests)",
            done.get("status") == "completed"
            and sent
            and all(
                q.get("since") == [RANGE["start"]] and q.get("until") == [RANGE["end"]]
                for q in sent
            ),
        )
        for name, code in (
            ("outside", "trace_record_outside_range"),
            ("schema", "trace_schema_violation"),
        ):
            bad = connect(grant(name))
            status, created = start(bad, f"l7-{name}-0001")
            last = run_to_end(bad, created["id"])[-1]
            check(
                f"L7 a later record {'outside the range' if name == 'outside' else 'outside the schema'} fails {code}, nothing stored ({last.get('failure_code')})",
                (last.get("status"), last.get("failure_code")) == ("failed", code)
                and nothing_stored(created["id"]),
            )
        # FTF-H012-P5-F1: the config is checked at create, before anything is stored, so this
        # range is now refused there, with the same code the ingestion start answered (moved
        # earlier, same code; tests/tasks/test_ftf_h012_p5_f1.py SPECIFIC). Ingestion start
        # still checks the stored config (parse_rest_source_grant): on a legacy S3 row by
        # tests/integration/test_ftf_h012_p1_s3_ingestion.py, and for REST configs by the parser
        # proofs (tests/tasks/test_ftf_h012_p4.py: trace_time_range_invalid).
        status, answer = route(
            "POST",
            sources("org1", p1_id),
            {
                "source_type": "agent_traces",
                "display_name": f"rest-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training", "held_out_evaluation"],
                "security_classification": "internal",
                "connection_config": grant(
                    "small", time_range={"start": RANGE["end"], "end": RANGE["start"]}
                ),
                "credential": json.dumps({"value": f"Bearer {token}"}),
            },
            admin,
        )
        check(
            f"L7 a range that ends before it starts is refused at create, 422"
            f" trace_time_range_invalid ({status}, {answer})",
            status == 422 and answer == {"detail": "trace_time_range_invalid"},
        )

        # ---- L8: 429 ------------------------------------------------------------------------------
        runtime_state["runtime"] = runtime(sleep=time.sleep)
        limited = connect(grant("small"))
        status, created = start(limited, "l8-key-0001")
        ing8 = created["id"]
        api.paths.clear()
        api.plan = [(429, {"Retry-After": "2"})]
        began = time.monotonic()
        status, view = run(limited, ing8)
        waited = time.monotonic() - began
        check(
            f"L8 a 2 s Retry-After is waited between requests and the step goes on ({waited:.1f} s, {view.get('status')})",
            status == 200
            and 2.0 <= waited < 30
            and view["status"] in ("capturing", "completed")
            and len(api.paths) >= 2,
        )
        blocked_one = connect(grant("small"))
        status, created = start(blocked_one, "l8-key-0002")
        ing8b = created["id"]
        api.plan = [(429, {"Retry-After": "7"})]
        status, blocked = run(blocked_one, ing8b)
        not_before = (
            datetime.fromisoformat(blocked["not_before"]) if blocked.get("not_before") else None
        )
        api.paths.clear()
        status, early = run(blocked_one, ing8b)
        check(
            f"L8 a 7 s Retry-After blocks with not_before and no step calls the API before it ({blocked.get('last_error')}, {len(api.paths)} calls)",
            (blocked["status"], blocked["last_error"]) == ("blocked", "source_rate_limited")
            and not_before is not None
            and 5 < (not_before - datetime.now(UTC)).total_seconds() <= 7.5
            and early == blocked
            and api.paths == [],
        )
        time.sleep(
            max(0.0, (not_before - datetime.now(UTC)).total_seconds()) + 0.5 if not_before else 0
        )
        done = run_to_end(blocked_one, ing8b)[-1]
        check(
            f"L8 after not_before the export completes ({done.get('status')}, {done.get('last_error')}, {done.get('not_before')}, now {datetime.now(UTC).isoformat()})",
            done.get("status") == "completed",
        )
        hostile = connect(grant("small"))
        status, created = start(hostile, "l8-key-0003")
        api.plan = [(429, {"Retry-After": "604800"})]
        status, failed = run(hostile, created["id"])
        check(
            f"L8 a week-long Retry-After fails source_retry_after_excessive, never a block ({failed.get('status')}, {failed.get('failure_code')})",
            (failed.get("status"), failed.get("failure_code"))
            == ("failed", "source_retry_after_excessive")
            and failed.get("not_before") is None,
        )
    api.server.shutdown()


def _finish() -> None:
    if FAILURES:
        print(f"{CID} REST controls integration: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} REST controls integration: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
