#!/usr/bin/env python3
"""FTF-H012-P6 -- the ingestion panel, in a real browser from "/", against the REAL API.

Real services exactly as in FTF-H012-P5's suite (test_ftf_h012_p5_source_form.py): PostgreSQL 16
as `sovra_app`, a real OpenBao dev server, the live SeaweedFS S3 API (a versioned customer source
bucket and the Factory's dataset storage), and a real uvicorn server running the connection,
ingestion and mapping routes with the product's session resolver (a signed `sovra_session`
cookie) and the real membership table. The runtime stores 5 MiB parts, one part per step, so an
import larger than a part takes several steps. The web is the production build (`next build` +
`next start`) driven in real Chromium by
apps/web/tests/real_api/ftf_h012_p6_ingestion_panel.realapi.ts, every journey starting at "/":

J1  composed: an S3 source created through the form, an import started from the panel and run by
    the panel through the real run route to completed, "Open dataset version 1" -> the mapping page
    shows the dataset's rows
J2  cancel: a three-step import paused after its first part, cancelled from the panel with the
    confirm step -> Cancelled, nothing published; a cancel confirmed on a view another actor has
    already ended -> the typed 409 shown as text, the state re-read
J3  failure: a source whose .jsonl key holds CSV -> Failed with the typed reason in words
J4  two panels (two browser contexts) drive the same three-step import at once: their first steps
    are released together, one is refused 409 and says so in words, both carry on from the state
    the API returns to Completed; no part is lost or stored twice
J5  the page closed in the middle of an import and opened again from "/": the panel shows the
    stored state, and Continue resumes from the watermark to the exact result
J6  a transient outage: the source (behind a relay this file can switch off) cannot be read during
    a step -> Blocked with the typed reason, no further step on any timer (the call count is
    asserted over a quiet interval); the source back and Continue -> Completed, the exact bytes
N1  an ml_engineer starting a held-out import: the typed 403 shown, nothing started
N2  a viewer: no source list, no panel; the ingestion routes forced -> 403
N3  another organization: its admin forced onto this organization's import -> 403/404, and this
    organization's admin on the other organization's project sees no source and no panel

Afterwards this file checks independently of the browser: the ingestion rows (statuses, failure
code, cancel), each completed dataset's stored bytes equal to its source object and its import
holding exactly the expected parts, no dataset for the cancelled or failed import, and no
ingestion row in the other organization.

Requires what test_ftf_h012_p5_source_form.py requires.
Run: python3 tests/integration/test_ftf_h012_p6_ingestion_panel.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from packages.litellm_client.secret_manager_integration import (  # noqa: E402
    OpenBaoConfig,
)
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth import oidc_login  # noqa: E402
from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME, SessionRevocationStore  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.session_principal import SessionPrincipalResolver  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.datasets.dataset_mapping_routes import build_dataset_mapping_router  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.dataset_source_ingestion_routes import (  # noqa: E402
    build_dataset_source_ingestion_router,
)
from app.datasets.dataset_source_ingestion_service import IngestionRuntime  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-H012-P6"

# FTF-H012-P6-F1: what the browser journeys exercise, in the dotted form scripts/ci_policy.py
# `select_jobs` reads, so that a change to the web front end alone selects this job (the harness
# drives a browser and imports no web module). The selector's module regex stops at a hyphen, so
# `dataset-factory/...` cannot be named more narrowly than its parent package.
EXERCISES = (
    "apps.web.components",  # the source form, the ingestion panel, the shared ui
    "apps.web.pages",  # "/", the source screen, the mapping page
    "apps.web.lib.JourneyPage",
    "apps.web.lib.journeys",
)
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://issuer.example"
KEY = b"h012p6-signing-key-" + uuid.uuid4().hex.encode()
BAO_ADDRESS = "http://127.0.0.1:18518"
BAO_TOKEN = f"sovra-h012p6-{uuid.uuid4().hex}"
PART = 5 * 1024**2
SPEC = "apps/web/tests/real_api/ftf_h012_p6_ingestion_panel.realapi.ts"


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


def check(description: str, condition: object) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{CID}] {description}")
    if not condition:
        FAILURES.append(description)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cookie(subject: str) -> str:
    token, _csrf, _jti = oidc_login._issue_session_cookie(
        KEY, subject=subject, issuer=ISSUER, email=None
    )
    return token


def switchable_relay(host: str, port: int, down: Path) -> tuple[int, socket.socket]:
    """A plain TCP relay to the object store that refuses (closes) every connection, and cuts any
    open one, while the file `down` exists: a real outage of the source in the middle of an import,
    switched by the browser spec. Nothing about the S3 protocol is touched."""
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(64)

    def pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while not down.exists():
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            if down.exists():
                conn.close()
                continue
            try:
                upstream = socket.create_connection((host, port), timeout=10)
            except OSError:
                conn.close()
                continue
            upstream.settimeout(None)
            threading.Thread(target=pump, args=(conn, upstream), daemon=True).start()
            threading.Thread(target=pump, args=(upstream, conn), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return int(server.getsockname()[1]), server


def source_jsonl(count: int = 40, pad: int = 0) -> bytes:
    lines = [
        {"prompt": f"CANARY-P6 question {i}", "completion": f"answer {i}", "pad": "x" * pad}
        for i in range(1, count + 1)
    ]
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = bao._resolve_bao_binary()
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({result.stderr[-300:]})", result.returncode == 0)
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
    factory_bucket = f"sovra-h012p6-factory-{suffix}"
    source_bucket = f"sovra-h012p6-source-{suffix}"
    for bucket in (factory_bucket, source_bucket):
        client.create_bucket(bucket)
    client.put_bucket_versioning(source_bucket, enabled=True)
    data = source_jsonl()
    client.put_object(source_bucket, "train/part-0001.jsonl", data)
    # Three 5 MiB parts, one per step: an import the panel can pause and cancel in the middle.
    big = source_jsonl(12_000, pad=1000)
    client.put_object(source_bucket, "big/part-0001.jsonl", big)
    check(
        f"fixture: the big source needs at least three parts ({len(big)} bytes)",
        len(big) > 2 * PART,
    )
    client.put_object(source_bucket, "fake/a.jsonl", b"name,value\nCANARY-CSV,1\n")
    storage = dos.UploadStorageSettings(endpoint, credentials, factory_bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    runtime = IngestionRuntime(
        storage=storage,
        secret_config=secret_config,
        private_networks=loopback,
        part_bytes=PART,
        max_parts_per_step=1,
    )

    owner_engine = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    with Session(owner_engine) as session:
        org1 = Organization(name="Acme H012P6", slug=f"acme-h012p6-{suffix}")
        org2 = Organization(name="Globex H012P6", slug=f"globex-h012p6-{suffix}")
        session.add_all([org1, org2])
        session.flush()
        ws1 = Workspace(organization_id=org1.id, name="Main", slug="main")
        ws2 = Workspace(organization_id=org2.id, name="Main", slug="main")
        session.add_all([ws1, ws2])
        session.flush()
        projects = [
            Project(
                organization_id=org.id,
                workspace_id=ws.id,
                name=name,
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            for org, ws, name in ((org1, ws1, "p1"), (org2, ws2, "p2"))
        ]
        session.add_all(projects)
        for org, subject, role in (
            (org1, "h012p6-admin", "workspace_admin"),
            (org1, "h012p6-viewer", "viewer"),
            (org1, "h012p6-mle", "ml_engineer"),
            (org2, "h012p6-org2-admin", "organization_admin"),
        ):
            session.flush()
            grant_membership(
                session, organization_id=org.id, issuer=ISSUER, subject=subject, role=role
            )
        session.commit()
        ids = {
            "org1": str(org1.id),
            "org2": str(org2.id),
            "p1": str(projects[0].id),
            "p2": str(projects[1].id),
        }

    web_port = free_port()
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://127.0.0.1:{web_port}"],
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Idempotency-Key", "traceparent"],
    )
    resolver = SessionPrincipalResolver(
        signing_key=KEY, max_age_seconds=3600, revocations=SessionRevocationStore()
    )
    roles = build_role_lookup(factory)
    app.include_router(
        build_dataset_source_connection_router(
            factory,
            principal_resolver=resolver,
            role_lookup=roles,
            secret_manager_config_factory=lambda: secret_config,
        )
    )
    app.include_router(
        build_dataset_source_ingestion_router(
            factory, principal_resolver=resolver, role_lookup=roles, runtime_factory=lambda: runtime
        )
    )
    app.include_router(
        build_dataset_mapping_router(
            factory,
            principal_resolver=resolver,
            role_lookup=roles,
            storage_factory=lambda: storage,
        )
    )
    results_path = Path(tempfile.mkdtemp(prefix="h012p6-")) / "results.json"
    down_flag = results_path.parent / "source-down"
    relay_port, relay = switchable_relay(endpoint.host, endpoint.port, down_flag)

    # FORCE RLS hides every tenant's rows from the owner: read as sovra_app, scoped to the tenant.
    def scoped(org: str) -> Any:
        return tenant_scoped_session_for(factory, TenantContext(organization_id=uuid.UUID(org)))

    def ingestion(org: str, ingestion_id: str) -> dict[str, Any] | None:
        with scoped(ids[org]) as session:
            row = session.execute(
                text(
                    "SELECT status, failure_code, cancel_requested_at, dataset_id "
                    "FROM dataset_source_ingestions WHERE id = :i"
                ),
                {"i": ingestion_id},
            ).one_or_none()
            return dict(row._mapping) if row else None

    def ingestion_count(org: str) -> int:
        with scoped(ids[org]) as session:
            return int(
                session.execute(text("SELECT count(*) FROM dataset_source_ingestions")).scalar_one()
            )

    with p1._running_app(app) as api_base:
        env = {
            **os.environ,
            "P6_API_BASE": api_base,
            "P6_WEB_PORT": str(web_port),
            "P6_IDS": json.dumps(ids),
            "P6_COOKIE_NAME": SESSION_COOKIE_NAME,
            "P6_COOKIES": json.dumps(
                {
                    "admin": cookie("h012p6-admin"),
                    "viewer": cookie("h012p6-viewer"),
                    "mle": cookie("h012p6-mle"),
                    "org2admin": cookie("h012p6-org2-admin"),
                }
            ),
            "P6_S3": json.dumps(
                {
                    "endpoint": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
                    "region": endpoint.region,
                    "bucket": source_bucket,
                    "access_key_id": credentials.access_key,
                    "secret_access_key": credentials.secret_key,
                }
            ),
            "P6_RESULTS": str(results_path),
            "P6_RELAY_ENDPOINT": f"{endpoint.scheme}://127.0.0.1:{relay_port}",
            "P6_SOURCE_DOWN": str(down_flag),
        }
        run = subprocess.run(
            ["pnpm", "exec", "vitest", "run", "-c", "vitest.real-api.config.ts", SPEC],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=2400,
        )
        print(run.stdout[-8000:])
        print(run.stderr[-3000:])
        check(f"the browser spec passed ({SPEC})", run.returncode == 0)
    relay.close()
    if not results_path.exists():
        check("the browser spec wrote its results", False)
        return
    got = json.loads(results_path.read_text(encoding="utf-8"))

    # J1: completed, its dataset's stored bytes exactly the source object's.
    journey = (
        ingestion("org1", got["journey"]["ingestion"]) if got["journey"]["ingestion"] else None
    )
    check(
        f"J1 the composed import is completed ({journey})",
        journey is not None and journey["status"] == "completed",
    )

    def stored_bytes(dataset_id: str) -> tuple[int, bytes]:
        with scoped(ids["org1"]) as session:
            dataset = session.execute(
                text(
                    "SELECT d.version, u.object_key FROM datasets d "
                    "JOIN dataset_upload_sessions u ON u.id = d.upload_session_id WHERE d.id = :d"
                ),
                {"d": dataset_id},
            ).one()
        stored, _headers = client.get_object(factory_bucket, dataset[1])
        return int(dataset[0]), stored

    def same(a: bytes, b: bytes) -> bool:
        return hashlib.sha256(a).hexdigest() == hashlib.sha256(b).hexdigest()

    if journey and journey["dataset_id"]:
        version, stored = stored_bytes(str(journey["dataset_id"]))
        check(
            "J1 the dataset version's stored bytes are exactly the source object's",
            version == 1 and same(stored, data),
        )
    # J4-J6: completed, exactly the expected parts, the stored bytes exactly the source's.
    for key, source, parts in (("two", big, 3), ("reopen", big, 3), ("transient", data, 1)):
        ing_id = got[key]["ingestion"]
        row = ingestion("org1", ing_id) if ing_id else None
        check(
            f"{key}: the import is completed ({row})",
            row is not None and row["status"] == "completed" and row["dataset_id"] is not None,
        )
        if not (row and row["dataset_id"]):
            continue
        with scoped(ids["org1"]) as session:
            watermark = session.execute(
                text("SELECT watermark_json FROM dataset_source_ingestions WHERE id = :i"),
                {"i": ing_id},
            ).scalar_one()
        stored_parts = len(watermark.get("parts", [])) if isinstance(watermark, dict) else -1
        check(
            f"{key}: exactly {parts} part(s) stored, none lost or stored twice ({stored_parts})",
            stored_parts == parts,
        )
        version, stored = stored_bytes(str(row["dataset_id"]))
        check(
            f"{key}: the dataset's stored bytes are exactly the source object's "
            f"({len(stored)} of {len(source)})",
            version == 1 and same(stored, source),
        )
    # J2: cancelled with a requested cancel and no dataset; the stale-view cancel left it so.
    for key in ("cancel", "stale"):
        row = ingestion("org1", got[key]["ingestion"]) if got[key]["ingestion"] else None
        check(
            f"J2 {key}: the import is cancelled, never published ({row})",
            row is not None
            and row["status"] == "cancelled"
            and row["cancel_requested_at"] is not None
            and row["dataset_id"] is None,
        )
    # J3: failed with the typed reason, no dataset.
    failed = ingestion("org1", got["failed"]["ingestion"]) if got["failed"]["ingestion"] else None
    check(
        f"J3 the import failed with content_type_mismatch and no dataset ({failed})",
        failed is not None
        and failed["status"] == "failed"
        and failed["failure_code"] == "content_type_mismatch"
        and failed["dataset_id"] is None,
    )
    # N1-N3: nothing started by a refused actor; nothing in the other organization.
    check(
        f"N1/N2 project p1 holds exactly the seven imports the journeys started "
        f"({ingestion_count('org1')})",
        ingestion_count("org1") == 7,
    )
    check("N3 no import exists in the other organization", ingestion_count("org2") == 0)


def _finish() -> None:
    if FAILURES:
        print(f"{CID} ingestion panel on the real API: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} ingestion panel on the real API: all checks passed")


if __name__ == "__main__":
    main()
