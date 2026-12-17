#!/usr/bin/env python3
"""FTF-H012-P5 -- the source form, in a real browser from "/", against the REAL API.

Real services: PostgreSQL 16 as the restricted `sovra_app` role, a real OpenBao dev server (where
the API stores each connection's settings and credential), the live SeaweedFS S3 API (a versioned
customer source bucket and the Factory's dataset storage), and a real uvicorn server running the
FTF-0500 connection routes, the FTF-H012 ingestion routes and the FTF-H011 mapping routes with the
product's own session principal resolver (a signed `sovra_session` cookie) and the real membership
table (`build_role_lookup`). The web is the production build (`next build` + `next start`) driven
in real Chromium by apps/web/tests/real_api/ftf_h012_p5_source_form.realapi.ts, starting at "/":

F1  for every source type the API reads from, a source created through the form; the API reads
    it back with `has_connection_config` and `has_credential` true
F2  direct upload: created with no settings and no credential
N1  an unshipped type: the form does not offer it, and the API refuses it when forced (400)
N2  a malformed setting per type: the form refuses it field by field and sends nothing; forced past
    the form, the API refuses it at create (422 source_config_invalid, FTF-H012-P5-F1) and stores
    nothing; a direct-upload connection forced into an ingestion is 409 not_an_ingestion_source
N3  a role without the permission (viewer): the refusal shown, nothing stored
N4  another organization's project: the refusal shown, nothing stored there
J1  one composed journey: an S3 source created through the form on the real SeaweedFS source
    bucket, an ingestion run through the real routes to `completed`, and the dataset version
    visible in the browser (the FTF-H011 mapping page probes its rows)

Afterwards this file checks independently of the browser: each connection row, the settings and
credential exactly as stored in OpenBao (the shared vectors' bodies, in the API's shapes), the
direct-upload row with no secret refs, nothing stored for any refused attempt, and the dataset's
stored bytes equal to the source object.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, a `bao` binary (or
SOVRA_BAO_BINARY), an S3 endpoint as in test_ftf_0501_direct_upload_s3.py, and Node with
`pnpm install` done and Playwright's Chromium installed.
Run: python3 tests/integration/test_ftf_h012_p5_source_form.py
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
    resolve_secret_ref,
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

CID = "FTF-H012-P5"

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
KEY = b"h012p5-signing-key-" + uuid.uuid4().hex.encode()
BAO_ADDRESS = "http://127.0.0.1:18517"
BAO_TOKEN = f"sovra-h012p5-{uuid.uuid4().hex}"
VECTORS = ROOT / "packages/contracts/test-vectors/dataset-source-settings.json"
SPEC = "apps/web/tests/real_api/ftf_h012_p5_source_form.realapi.ts"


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


def source_jsonl() -> bytes:
    lines = [
        {"prompt": f"CANARY-P5 question {i}", "completion": f"answer {i}"} for i in range(1, 41)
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
    factory_bucket = f"sovra-h012p5-factory-{suffix}"
    source_bucket = f"sovra-h012p5-source-{suffix}"
    for bucket in (factory_bucket, source_bucket):
        client.create_bucket(bucket)
    client.put_bucket_versioning(source_bucket, enabled=True)
    data = source_jsonl()
    client.put_object(source_bucket, "train/part-0001.jsonl", data)
    storage = dos.UploadStorageSettings(endpoint, credentials, factory_bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    runtime = IngestionRuntime(
        storage=storage, secret_config=secret_config, private_networks=loopback
    )

    owner_engine = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    with Session(owner_engine) as session:
        org1 = Organization(name="Acme H012P5", slug=f"acme-h012p5-{suffix}")
        org2 = Organization(name="Globex H012P5", slug=f"globex-h012p5-{suffix}")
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
            (org1, "h012p5-admin", "workspace_admin"),
            (org1, "h012p5-viewer", "viewer"),
            (org2, "h012p5-org2-admin", "organization_admin"),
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
    results_path = Path(tempfile.mkdtemp(prefix="h012p5-")) / "results.json"

    # FORCE RLS hides every tenant's rows from the owner: read as sovra_app, scoped to the tenant.
    def scoped(org: str) -> Any:
        return tenant_scoped_session_for(factory, TenantContext(organization_id=uuid.UUID(org)))

    def connections(project: str, org: str = "org1") -> list[dict[str, Any]]:
        with scoped(ids[org]) as session:
            rows = session.execute(
                text(
                    "SELECT id, source_type, credential_secret_ref, "
                    "connection_config_encrypted_ref FROM dataset_source_connections "
                    "WHERE project_id = :p ORDER BY created_at"
                ),
                {"p": project},
            )
            return [dict(r._mapping) for r in rows]

    with p1._running_app(app) as api_base:
        env = {
            **os.environ,
            "P5_API_BASE": api_base,
            "P5_WEB_PORT": str(web_port),
            "P5_IDS": json.dumps(ids),
            "P5_COOKIE_NAME": SESSION_COOKIE_NAME,
            "P5_COOKIES": json.dumps(
                {
                    "admin": cookie("h012p5-admin"),
                    "viewer": cookie("h012p5-viewer"),
                    "org2admin": cookie("h012p5-org2-admin"),
                }
            ),
            "P5_S3": json.dumps(
                {
                    "endpoint": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
                    "region": endpoint.region,
                    "bucket": source_bucket,
                    "prefix": "train/",
                    "access_key_id": credentials.access_key,
                    "secret_access_key": credentials.secret_key,
                }
            ),
            "P5_RESULTS": str(results_path),
        }
        run = subprocess.run(
            ["pnpm", "exec", "vitest", "run", "-c", "vitest.real-api.config.ts", SPEC],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        print(run.stdout[-6000:])
        print(run.stderr[-3000:])
        check(f"the browser spec passed ({SPEC})", run.returncode == 0)
    if not results_path.exists():
        check("the browser spec wrote its results", False)
        return
    got = json.loads(results_path.read_text(encoding="utf-8"))
    vectors = json.loads(VECTORS.read_text(encoding="utf-8"))["vectors"]

    shipped = {v["type"] for v in vectors}
    check(
        f"F1 the browser created one source of every offered type ({sorted(got['created'])})",
        set(got["created"]) == shipped | {"upload"},
    )
    # F1 / F2: each connection exactly as stored, settings and credential in OpenBao.
    rows = {str(r["id"]): r for r in connections(ids["p1"])}
    for source_type, connection_id in sorted(got["created"].items()):
        row = rows.get(connection_id)
        check(f"F1 {source_type}: the connection row exists ({connection_id})", row is not None)
        if row is None:
            continue
        if source_type == "upload":
            check(
                "F2 upload: no settings and no credential stored",
                row["credential_secret_ref"] is None
                and row["connection_config_encrypted_ref"] is None,
            )
            continue
        vector = next(v for v in vectors if v["valid"] and v["type"] == source_type)
        stored_config = json.loads(
            resolve_secret_ref(row["connection_config_encrypted_ref"], config=secret_config)
        )
        stored_credential = json.loads(
            resolve_secret_ref(row["credential_secret_ref"], config=secret_config)
        )
        check(
            f"F1 {source_type}: OpenBao holds exactly the API's settings shape",
            stored_config == vector["body"]["connection_config"],
        )
        check(
            f"F1 {source_type}: OpenBao holds exactly the API's credential shape",
            stored_credential == vector["body"]["credential"],
        )
    # N1-N4: what was refused stored nothing.
    expected_p1 = (
        set(got["created"].values()) | set(got["forced"].values()) | {got["journey"]["connection"]}
    )
    check(
        f"N1-N3 project p1 holds exactly the created and the forced connections "
        f"({len(rows)} rows, {len(expected_p1)} expected)",
        set(rows) == expected_p1,
    )
    check(
        "N4 nothing was stored in the other organization's project",
        connections(ids["p2"], "org2") == [],
    )
    # J1: the dataset's stored bytes are the source object's.
    if not got["journey"]["dataset"]:
        check("J1 the journey produced a dataset", False)
        return
    with scoped(ids["org1"]) as session:
        dataset = session.execute(
            text(
                "SELECT d.version, u.object_key FROM datasets d "
                "JOIN dataset_upload_sessions u ON u.id = d.upload_session_id WHERE d.id = :d"
            ),
            {"d": got["journey"]["dataset"]},
        ).one_or_none()
    check(f"J1 the dataset version exists ({dataset})", dataset is not None and dataset[0] == 1)
    if dataset is not None:
        stored, _headers = client.get_object(factory_bucket, dataset[1])
        check(
            "J1 the dataset's stored bytes are exactly the source object's",
            hashlib.sha256(stored).hexdigest() == hashlib.sha256(data).hexdigest(),
        )


def _finish() -> None:
    if FAILURES:
        print(f"{CID} source form on the real API: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        sys.exit(1)
    print(f"{CID} source form on the real API: all checks passed")


if __name__ == "__main__":
    main()
