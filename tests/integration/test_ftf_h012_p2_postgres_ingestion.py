#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,misc,union-attr,no-any-return,var-annotated"
# ruff: noqa: E501
"""FTF-H012-P2 -- PostgreSQL source ingestion on real services: a seeded PostgreSQL 16 source
database read by a column-restricted login role, the Factory's own PostgreSQL 16 as the restricted
`sovra_app` role, the live SeaweedFS S3 API as the Factory's dataset storage, a real OpenBao dev
server holding each connection's grant and password, and a real uvicorn server running the
FTF-0500 connection routes and the FTF-H012 ingestion routes.

`tests/tasks/test_ftf_h012_p2.py` proves the connector, its statements and the runner with a fake
PostgreSQL. This suite proves what only a real server can:

J1  a filtered, column-restricted table of ~11 MiB (Arabic text, three 5 MiB parts) ingested in
    1-part steps; the Dataset's bytes are exactly the rows in key order as an independent
    Python rendering of the source rows, the SHA-256 matches, an ungranted column never appears,
    and the PostgreSQL-computed fingerprint matched the stored extract
J2  drift: a row updated, inserted or deleted after the pin and before it is read fails the
    ingestion as `source_changed`, no Dataset is created and the partial extract is removed
J3  interrupt / resume: a real TCP proxy cuts the database connection mid-extract -- the step is
    `blocked` / `source_unavailable`, and the next steps complete with exactly the expected bytes
J4  refusals that store nothing: an ungranted column (`source_contract_unknown`), a wrong
    password (`source_access_denied`), duplicate / null keys, a numeric key, an empty filter
    result, a filter of the wrong type, a bad grant (refused at create since FTF-H012-P5-F1), a
    private address the deployment did not allowlist, a declared boundary without the source
    endpoint, a closed port (503), a non-UTF-8 encoding, and a view whose read would write
    (`source_query_failed`: the session is read-only)
J5  text keys in byte order across pages (mixed case, so a locale collation would reorder them)
    and uuid keys, each exact
J6  a declared private boundary whose `source` surface names the database as a `tcp` endpoint
J7  another organization and another project see 404
J8  no response carries the host, port, database, schema, table, role, password or a canary

Requires SOVRA_DATABASE_URL (a superuser-capable migration owner: the suite creates its own source
database and login role on the same server), SOVRA_APP_DB_PASSWORD, a `bao` binary (or
SOVRA_BAO_BINARY) and an S3 endpoint as in test_ftf_0501_direct_upload_s3.py.
Run: python3 tests/integration/test_ftf_h012_p2_postgres_ingestion.py
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import ipaddress
import json
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import psycopg  # noqa: E402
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

CID = "FTF-H012-P2"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
MIB = 1024**2
PART = 5 * MIB
BAO_ADDRESS = "http://127.0.0.1:18513"
BAO_TOKEN = f"sovra-h012p2-{uuid.uuid4().hex}"

# Each write privilege on its own (table-level UPDATE, DELETE, TRUNCATE; a column-level UPDATE):
# any one of them makes the grant writable.
WRITE_GRANTS = {
    "w_update": "UPDATE",
    "w_delete": "DELETE",
    "w_truncate": "TRUNCATE",
    "w_column": "UPDATE (v)",
}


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


def jsonb_text(row: dict[str, Any]) -> str:
    """An independent rendering of PostgreSQL's jsonb text: keys by (byte length, bytes)."""
    keys = sorted(row, key=lambda k: (len(k.encode()), k.encode()))
    return (
        "{"
        + ", ".join(f"{json.dumps(k)}: {json.dumps(row[k], ensure_ascii=False)}" for k in keys)
        + "}"
    )


def rendered(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(jsonb_text(row).encode() + b"\n" for row in rows)


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = bao._resolve_bao_binary()
    result = p1._alembic(["upgrade", "head"], migration_url)
    check(f"J0 alembic upgrade head ({result.stderr[-300:]})", result.returncode == 0)
    if result.returncode != 0:
        return _finish()
    heads = p1._alembic(["heads"], migration_url)
    check(f"J0 exactly one alembic head ({heads.stdout!r})", heads.stdout.count("(head)") == 1)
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


def _seed_source(owner_dsn: str, suffix: str) -> dict[str, Any]:
    """A separate source database on the same server, and a login role that may read only some
    columns of some tables."""
    database = f"h012src_{suffix}"
    role = f"h012_reader_{suffix}"
    password = secrets.token_urlsafe(18)
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{database}"')
        conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    parts = urlsplit(owner_dsn)
    source_dsn = owner_dsn.replace(parts.path, f"/{database}")
    tickets = []
    for i in range(1, 24001):
        tickets.append(
            {
                "id": i,
                "subject": f'تذكرة {i} — حالة "مفتوحة" ' + "ن" * 400,
                "body": f"body {i} " + "x" * (i % 13),
                "team": "a" if i % 3 else "b",
            }
        )
    with psycopg.connect(source_dsn, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA app")
        conn.execute(
            "CREATE TABLE app.tickets (id bigint PRIMARY KEY, subject text, body text, team text, secret text)"
        )
        with conn.cursor() as cur:
            with cur.copy("COPY app.tickets (id, subject, body, team, secret) FROM STDIN") as copy:
                for row in tickets:
                    copy.write_row(
                        (row["id"], row["subject"], row["body"], row["team"], "CANARY-SECRET")
                    )
        conn.execute("CREATE TABLE app.dupes (id bigint, v text)")
        conn.execute("INSERT INTO app.dupes VALUES (1, 'a'), (2, 'b'), (2, 'c')")
        conn.execute("CREATE TABLE app.nullkey (id bigint, v text)")
        conn.execute("INSERT INTO app.nullkey VALUES (1, 'a'), (NULL, 'b')")
        conn.execute("CREATE TABLE app.numkey (id numeric PRIMARY KEY, v text)")
        conn.execute("INSERT INTO app.numkey VALUES (1.5, 'a')")
        conn.execute("CREATE TABLE app.textkeys (k text PRIMARY KEY, v int)")
        text_rows = []
        for i in range(2600):
            key = ("ABCabc"[i % 6]) + f"{i:05d}" + ("é" if i % 7 == 0 else "")
            text_rows.append({"k": key, "v": i})
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO app.textkeys VALUES (%s, %s)", [(r["k"], r["v"]) for r in text_rows]
            )
        conn.execute("CREATE TABLE app.uuidkeys (u uuid PRIMARY KEY, v int)")
        uuid_rows = [{"u": str(uuid.UUID(int=(i * 7919) << 64 | i)), "v": i} for i in range(1500)]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO app.uuidkeys VALUES (%s, %s)", [(r["u"], r["v"]) for r in uuid_rows]
            )
        conn.execute("CREATE TABLE app.sink (n int)")
        conn.execute("CREATE TABLE app.writable (id bigint PRIMARY KEY, v text)")
        conn.execute("INSERT INTO app.writable VALUES (1, 'a')")
        for name in WRITE_GRANTS:
            conn.execute(f"CREATE TABLE app.{name} (id bigint PRIMARY KEY, v text)")
            conn.execute(f"INSERT INTO app.{name} VALUES (1, 'a')")
        conn.execute(
            "CREATE FUNCTION app.side_effect(n int) RETURNS int LANGUAGE plpgsql VOLATILE AS "
            "$$ BEGIN INSERT INTO app.sink VALUES (n); RETURN n; END $$"
        )
        conn.execute(
            "CREATE VIEW app.writer AS SELECT id, app.side_effect(id::int) AS v FROM app.tickets WHERE id <= 3"
        )
        # FTF-H012-P3-F1: a relation whose every row sleeps while `slow_flag` is on, so a step's
        # read blocks inside one query for longer than its budget.
        conn.execute("CREATE TABLE app.slow_flag (flag boolean NOT NULL)")
        conn.execute("INSERT INTO app.slow_flag VALUES (false)")
        conn.execute(
            "CREATE FUNCTION app.pause() RETURNS boolean LANGUAGE plpgsql VOLATILE AS "
            "$$ BEGIN IF (SELECT flag FROM app.slow_flag) THEN PERFORM pg_sleep(20); END IF; "
            "RETURN true; END $$"
        )
        conn.execute(
            "CREATE VIEW app.slow AS SELECT id, subject FROM app.tickets WHERE id <= 300 AND app.pause()"
        )
        conn.execute(f"GRANT USAGE ON SCHEMA app TO {role}")
        conn.execute(f"GRANT SELECT ON app.slow, app.slow_flag TO {role}")
        conn.execute(f"GRANT EXECUTE ON FUNCTION app.pause() TO {role}")
        conn.execute(f"GRANT SELECT (id, subject, body, team) ON app.tickets TO {role}")
        conn.execute(f"GRANT SELECT, INSERT ON app.writable TO {role}")
        for name, privilege in WRITE_GRANTS.items():
            conn.execute(f"GRANT SELECT, {privilege} ON app.{name} TO {role}")
        for table in ("dupes", "nullkey", "numkey", "textkeys", "uuidkeys", "writer"):
            conn.execute(f"GRANT SELECT ON app.{table} TO {role}")
        conn.execute(f"GRANT INSERT ON app.sink TO {role}")
        conn.execute(f"GRANT EXECUTE ON FUNCTION app.side_effect(int) TO {role}")
    return {
        "database": database,
        "role": role,
        "password": password,
        "source_dsn": source_dsn,
        "host": parts.hostname,
        "port": parts.port or 5432,
        "tickets": tickets,
        "text_rows": text_rows,
        "uuid_rows": uuid_rows,
    }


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
    factory_bucket = f"sovra-h012p2-factory-{suffix}"
    client.create_bucket(factory_bucket)
    storage = dos.UploadStorageSettings(endpoint, credentials, factory_bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    owner_dsn = migration_url.replace("postgresql+psycopg://", "postgresql://")
    src = _seed_source(owner_dsn, suffix)
    # Both loopbacks (as in the P1 proof): on a CI runner `localhost` is also ::1, and FTF-H006 requires
    # every resolved address to be allowed. The grants here name 127.0.0.1 literally.
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    # Never plaintext (Control-plane TLS ruling): the server runs its own TLS with a test-CA
    # certificate, and every source connection is `require` inside the declared private network.
    tls_dir = Path(tempfile.mkdtemp(prefix="h012p2-tls-"))
    certs = tls.make_ca(tls_dir)
    tls.enable_server_tls(owner_dsn, certs["cert"], certs["key"])
    # ...and refuses the source role on any connection without TLS, so a plaintext source
    # connection anywhere below would fail the proof.
    tls.reject_plaintext(
        owner_dsn,
        src["role"],
        f"postgresql://{src['role']}:{src['password']}@127.0.0.1:{src['port']}/{src['database']}",
    )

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
        org1 = Organization(name="Acme H012P2", slug=f"acme-h012p2-{suffix}")
        org2 = Organization(name="Globex H012P2", slug=f"globex-h012p2-{suffix}")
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

        def who(label: str, name: str = "admin") -> str:
            return f"user-{label}-{name}"

        def sources(label: str, project_id: uuid.UUID) -> str:
            return f"/api/v1/organizations/{org_ids[label]}/projects/{project_id}/dataset-sources"

        def grant(**changes: Any) -> dict[str, Any]:
            config: dict[str, Any] = {
                "host": "127.0.0.1",
                "port": src["port"],
                "database": src["database"],
                "schema": "app",
                "table": "tickets",
                "columns": ["id", "subject", "body", "team"],
                "key_column": "id",
                "filters": [{"column": "team", "op": "eq", "value": "a"}],
                "sslmode": "require",
            }
            config.update(changes)
            return config

        def connect(
            config: dict[str, Any],
            *,
            password: str | None = None,
            label: str = "org1",
            project_id: uuid.UUID | None = None,
        ) -> str:
            body = {
                "source_type": "database",
                "display_name": f"db-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training", "held_out_evaluation"],
                "security_classification": "internal",
                "connection_config": config,
                "credential": json.dumps(
                    {"username": src["role"], "password": password or src["password"]}
                ),
            }
            status, created = route("POST", sources(label, project_id or p1_id), body, who(label))
            check(f"fixture: database connection created (got {status} {created})", status == 201)
            return created["id"]

        def start(
            connection: str,
            key: str,
            *,
            label: str = "org1",
            project_id: uuid.UUID | None = None,
            encoding: str | None = None,
            name: str = "db-ingested",
        ) -> tuple[int, Any]:
            body: dict[str, Any] = {"purpose": "training", "dataset_name": name}
            if encoding is not None:
                body["encoding"] = encoding
            return route(
                "POST",
                f"{sources(label, project_id or p1_id)}/{connection}/ingestions",
                body,
                who(label),
                key,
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
            uploads = client.list_multipart_uploads(factory_bucket, prefix=key)
            try:
                client.head_object(factory_bucket, key)
                exists = True
            except Exception:  # noqa: BLE001
                exists = False
            return not uploads and not exists

        def ingestion_count() -> int:
            with Session(owner_engine) as session:
                return session.execute(
                    text("SELECT count(*) FROM dataset_source_ingestions")
                ).scalar_one()

        def source_sql(statement: str, params: tuple[Any, ...] = ()) -> None:
            with psycopg.connect(src["source_dsn"], autocommit=True) as conn:
                conn.execute(statement, params)

        team_a = [row for row in src["tickets"] if row["team"] == "a"]
        expected = rendered(team_a)
        check(
            f"J1 fixture: the extract spans three 5 MiB parts ({len(expected)} bytes)",
            len(expected) > 2 * PART,
        )

        # ---- J1: exact bytes ------------------------------------------------------------------
        conn1 = connect(grant())
        status, created = start(conn1, "j1-key-0001")
        check(
            f"J1 the start pins a snapshot (got {status} {created})",
            status == 201
            and created["source_type"] == "database"
            and created["snapshot_object_count"] == len(team_a)
            and created["snapshot_source_bytes"] == len(expected),
        )
        steps = run_to_end(conn1, created["id"])
        final = steps[-1][1]
        check(
            f"J1 1-part steps complete the ingestion ({[s[1].get('status') for s in steps]})",
            final.get("status") == "completed" and len(steps) >= 3,
        )
        if final.get("status") == "completed":
            data = stored(final["dataset_id"])
            check(
                "J1 the Dataset is exactly the filtered rows in key order (independent rendering)",
                data == expected,
            )
            check(
                "J1 the recorded SHA-256 is of those bytes",
                final["content_sha256"] == hashlib.sha256(expected).hexdigest(),
            )
            check("J1 the ungranted column never appears", b"CANARY-SECRET" not in data)
        status, replay = start(conn1, "j1-key-0001")
        check(
            f"J1 the same Idempotency-Key replays (got {status})",
            status == 200 and replay["id"] == created["id"],
        )

        # ---- J2: drift -------------------------------------------------------------------------
        for label, statement in (
            ("updated", "UPDATE app.tickets SET subject = 'changed' WHERE id = 23998"),
            (
                "inserted",
                "INSERT INTO app.tickets (id, subject, body, team, secret) VALUES (30001, 's', 'b', 'a', 'x')",
            ),
            ("deleted", "DELETE FROM app.tickets WHERE id = 23996"),
        ):
            conn2 = connect(grant())
            status, created = start(conn2, f"j2-{label}")
            first = run(conn2, created["id"])[1]
            source_sql(statement)
            steps = run_to_end(conn2, created["id"])
            last = steps[-1][1]
            check(
                f"J2 a row {label} after the pin fails the ingestion as source_changed (got {last})",
                first.get("status") == "capturing"
                and (last.get("status"), last.get("failure_code")) == ("failed", "source_changed"),
            )
            check(
                f"J2 ({label}) no Dataset and the partial extract is removed",
                last.get("dataset_id") is None and nothing_stored(created["id"]),
            )
        source_sql("DELETE FROM app.tickets WHERE id = 30001")
        source_sql(
            "UPDATE app.tickets SET subject = %s WHERE id = 23998",
            (next(r["subject"] for r in src["tickets"] if r["id"] == 23998),),
        )
        source_sql(
            "INSERT INTO app.tickets (id, subject, body, team, secret) VALUES (%s, %s, %s, %s, 'CANARY-SECRET')",
            tuple(
                next(r for r in src["tickets"] if r["id"] == 23996)[k]
                for k in ("id", "subject", "body", "team")
            ),
        )

        # ---- J3: a connection cut mid-extract, then resumed -----------------------------------
        proxy = tls.CutRelay((src["host"], src["port"]))
        conn3 = connect(grant(host="127.0.0.1", port=proxy.port))
        status, created = start(conn3, "j3-key-0001")
        first = run(conn3, created["id"])[1]
        proxy.cut_after = 200_000
        status, blocked = run(conn3, created["id"])
        proxy.cut_after = None
        check(
            f"J3 a cut connection blocks the step (got {status} {blocked})",
            status == 200
            and (blocked.get("status"), blocked.get("last_error"))
            == ("blocked", "source_unavailable"),
        )
        check(
            "J3 the committed parts are unchanged",
            blocked.get("parts_stored") == first.get("parts_stored"),
        )
        steps = run_to_end(conn3, created["id"])
        last = steps[-1][1]
        check(
            f"J3 resumed steps complete with exactly the expected bytes ({last.get('status')})",
            last.get("status") == "completed" and stored(last["dataset_id"]) == expected,
        )

        # ---- J9: a source that stops answering inside one query (FTF-H012-P3-F1) ---------------
        # The server's own statement_timeout (30 s) is longer than the 20 s sleep, so only the
        # Factory's client-side watchdog can end the step: at its 3 s budget, as source_too_slow.
        conn9 = connect(grant(table="slow", columns=["id", "subject"], filters=[]))
        status, created9 = start(conn9, "j9-key-0001")
        check(f"J9 the slow relation pins while it is fast (got {status})", status == 201)
        source_sql("UPDATE app.slow_flag SET flag = true")
        runtime_state["runtime"] = runtime(step_budget_s=3.0)
        try:
            started = time.monotonic()
            status, blocked9 = run(conn9, created9["id"])
            took = time.monotonic() - started
            check(
                f"J9 a read blocked past the step budget ends the step as source_too_slow, at the budget "
                f"and not at the server's sleep ({status} {blocked9.get('status')} {blocked9.get('last_error')}, {took:.1f} s)",
                status == 200
                and (blocked9.get("status"), blocked9.get("last_error"))
                == ("blocked", "source_too_slow")
                and took < 12.0,
            )
            status, again9 = run(conn9, created9["id"])
            check(
                f"J9 a second blocked step on the same watermark counts as stalled, not as progress "
                f"({blocked9.get('stalled_steps')} then {again9.get('stalled_steps')}, parts {again9.get('parts_stored')})",
                blocked9.get("stalled_steps") == 1
                and again9.get("stalled_steps") == 2
                and again9.get("parts_stored") == 0,
            )
        finally:
            source_sql("UPDATE app.slow_flag SET flag = false")
            runtime_state["runtime"] = runtime()
        steps = run_to_end(conn9, created9["id"])
        last9 = steps[-1][1]
        expected9 = rendered(
            [{"id": r["id"], "subject": r["subject"]} for r in src["tickets"] if r["id"] <= 300]
        )
        check(
            f"J9 resumed, the ingestion completes with exactly the source rows and no stall count "
            f"({last9.get('status')}, stalled {last9.get('stalled_steps')})",
            last9.get("status") == "completed"
            and stored(last9["dataset_id"]) == expected9
            and last9.get("stalled_steps") == 0,
        )

        # ---- J4: refusals that store nothing ----------------------------------------------------
        before = ingestion_count()
        # FTF-H012-P5-F1: a config the parser refuses never reaches an ingestion: the create
        # refuses it (422 source_config_invalid) and stores no connection.
        for label, bad in (
            ("a grant with raw SQL", grant(table="tickets; DROP TABLE app.tickets")),
            ("plaintext (sslmode disable)", grant(sslmode="disable")),
        ):
            status, created = route(
                "POST",
                sources("org1", p1_id),
                {
                    "source_type": "database",
                    "display_name": f"db-bad-{uuid.uuid4().hex[:8]}",
                    "allowed_purposes": ["training"],
                    "security_classification": "internal",
                    "connection_config": bad,
                    "credential": json.dumps(
                        {"username": src["role"], "password": src["password"]}
                    ),
                },
                who("org1"),
            )
            check(
                f"J4 {label}: refused at create, 422 source_config_invalid ({status} {created})",
                status == 422 and created == {"detail": "source_config_invalid"},
            )
        refusals: list[tuple[str, str, int, str, dict[str, Any]]] = [
            (
                "an ungranted column",
                connect(grant(columns=["id", "secret"], filters=[])),
                422,
                "source_contract_unknown",
                {},
            ),
            (
                "a wrong password",
                connect(grant(), password="not-the-password"),
                422,
                "source_access_denied",
                {},
            ),
            (
                "duplicate keys",
                connect(grant(table="dupes", columns=["id", "v"], filters=[])),
                422,
                "non_unique_stable_key",
                {},
            ),
            (
                "a null key",
                connect(grant(table="nullkey", columns=["id", "v"], filters=[])),
                422,
                "null_stable_key",
                {},
            ),
            (
                "a numeric key",
                connect(grant(table="numkey", columns=["id", "v"], filters=[])),
                422,
                "unsupported_key_type",
                {},
            ),
            (
                "a filter matching nothing",
                connect(grant(filters=[{"column": "team", "op": "eq", "value": "zzz"}])),
                422,
                "source_empty",
                {},
            ),
            (
                "a filter of the wrong type",
                connect(grant(filters=[{"column": "id", "op": "eq", "value": "abc"}])),
                422,
                "source_config_invalid",
                {},
            ),
            (
                "a table that does not exist",
                connect(grant(table="nosuch")),
                422,
                "source_contract_unknown",
                {},
            ),
            ("a closed port", connect(grant(port=1)), 503, "source_unavailable", {}),
            (
                "verify-full against a certificate the trust store does not verify",
                connect(grant(sslmode="verify-full")),
                422,
                "source_tls_unverified",
                {},
            ),
            (
                "a role that can write to the granted table",
                connect(grant(table="writable", columns=["id", "v"], filters=[])),
                422,
                "source_role_can_write",
                {},
            ),
            *(
                (
                    f"a role holding only {privilege} besides SELECT",
                    connect(grant(table=name, columns=["id", "v"], filters=[])),
                    422,
                    "source_role_can_write",
                    {},
                )
                for name, privilege in WRITE_GRANTS.items()
            ),
            (
                "a read that would write",
                connect(grant(table="writer", columns=["id", "v"], filters=[])),
                422,
                "source_query_failed",
                {},
            ),
            (
                "a non-UTF-8 encoding",
                connect(grant()),
                422,
                "encoding_not_allowed",
                {"encoding": "utf-16-le"},
            ),
        ]
        for label, connection, want_status, want_code, extra in refusals:
            status, body = start(connection, f"j4-{uuid.uuid4().hex[:12]}", **extra)
            check(
                f"J4 {label}: {want_status} {want_code} (got {status} {body})",
                status == want_status and body == {"detail": want_code},
            )
        with psycopg.connect(src["source_dsn"]) as conn:
            sink = conn.execute("SELECT count(*) FROM app.sink").fetchone()[0]
        check(f"J4 the read-only session wrote nothing (sink rows {sink})", sink == 0)
        runtime_state["runtime"] = runtime(private_networks=())
        status, body = start(conn1, "j4-private-0001")
        check(
            f"J4 a private address the deployment did not allowlist is refused (got {status} {body})",
            status == 422 and body == {"detail": "source_refused_by_policy"},
        )
        boundary_doc = yaml.safe_load(
            (ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text()
        )
        runtime_state["runtime"] = runtime(
            private_networks=(), boundary=parse_private_boundary(boundary_doc)
        )
        status, body = start(conn1, "j4-boundary-0001")
        check(
            f"J4 a boundary without the source endpoint refuses it (got {status} {body})",
            status == 422 and body == {"detail": "source_outside_boundary"},
        )
        check("J4 no refusal stored an ingestion", ingestion_count() == before)

        # ---- J6: through a declared boundary --------------------------------------------------
        boundary_doc["surfaces"]["source"] = [
            {
                "name": "crm",
                "scheme": "tcp",
                "host": "127.0.0.1",
                "port": src["port"],
                "network": "127.0.0.1/32",
            }
        ]
        runtime_state["runtime"] = runtime(
            private_networks=(), boundary=parse_private_boundary(boundary_doc)
        )
        small = connect(grant(table="uuidkeys", columns=["u", "v"], key_column="u", filters=[]))
        status, created = start(small, "j6-key-0001")
        steps = run_to_end(small, created["id"]) if status == 201 else [(status, created)]
        last = steps[-1][1]
        uuid_expected = rendered(sorted(src["uuid_rows"], key=lambda r: uuid.UUID(r["u"]).bytes))
        check(
            f"J6 a declared tcp source endpoint ingests through the boundary ({status}, {last.get('status')})",
            last.get("status") == "completed" and stored(last["dataset_id"]) == uuid_expected,
        )
        runtime_state["runtime"] = runtime()

        # ---- J5: text keys in byte order across pages -------------------------------------------
        texts = connect(grant(table="textkeys", columns=["k", "v"], key_column="k", filters=[]))
        status, created = start(texts, "j5-key-0001")
        steps = run_to_end(texts, created["id"])
        last = steps[-1][1]
        text_expected = rendered(sorted(src["text_rows"], key=lambda r: r["k"].encode()))
        check(
            f"J5 text keys are paged in byte order, exact across three pages ({last.get('status')})",
            last.get("status") == "completed" and stored(last["dataset_id"]) == text_expected,
        )

        # ---- J7: isolation -----------------------------------------------------------------------
        item = f"{conn1}/ingestions/{final['id']}" if final.get("id") else ""
        status, _ = route("GET", f"{sources('org2', p2_id)}/{item}", None, who("org2"))
        check(f"J7 another organization sees 404 (got {status})", status in (403, 404))
        status, _ = route("GET", f"{sources('org1', p1b_id)}/{item}", None, who("org1"))
        check(f"J7 another project sees 404 (got {status})", status == 404)
        status, _ = route("GET", f"{sources('org1', p1_id)}/{item}", None, who("org1"))
        check(f"J7 its own project sees it (got {status})", status == 200)

    # ---- J8: nothing locating or secret in any response ----------------------------------------
    forbidden = (
        src["database"],
        src["role"],
        src["password"],
        "tickets",
        "textkeys",
        "uuidkeys",
        f":{src['port']}",
        "CANARY-SECRET",
        "tenants/",
    )
    leaks = sorted({needle for body in seen for needle in forbidden if needle in body})
    check(
        f"J8 no response carries the database, role, password, table, port or a canary ({leaks})",
        not leaks,
    )
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{src["database"]}" WITH (FORCE)')
        conn.execute(f"DROP ROLE IF EXISTS {src['role']}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} PostgreSQL ingestion integration: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} PostgreSQL ingestion integration: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
