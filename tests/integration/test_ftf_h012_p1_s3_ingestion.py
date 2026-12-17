#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,misc,union-attr,no-any-return,var-annotated"
# ruff: noqa: E501
"""FTF-H012-P1 -- S3 source ingestion on real services: PostgreSQL 16 as the restricted `sovra_app`
role (the full migration chain), the live SeaweedFS S3 API as both the customer's versioned source
bucket and the Factory's own dataset storage, a real OpenBao dev server holding each connection's
endpoint/bucket/prefix and key pair, and a real uvicorn server running the FTF-0500 connection
routes, the FTF-H012-P1 ingestion routes and the FTF-H011 mapping routes.

`tests/tasks/test_ftf_h012_p1.py` proves the contract, the connector and the store without
services. This suite proves what only the real services can:

I0   migration 0050: upgrade / downgrade to 0049_evaluation_case_artifacts by name / upgrade,
     exactly one head with 0050 on its chain; ENABLE + FORCE RLS, a non-allow-all `tenant_isolation` policy, no
     DELETE grant; as `sovra_app`: another tenant's row is invisible and cannot be inserted, a
     frozen column cannot be rewritten, a completed row cannot change
I1   three JSONL shards (two of them over 8 MiB, one without a final newline) under the grant's
     prefix of a versioned bucket, plus a key just outside the prefix: snapshot, 1-part steps
     until completed, an independent check that the Dataset's bytes and SHA-256 are exactly the
     shards in key order with one inserted newline, the dataset/upload-session lineage in the
     database, the content-free audit trail; replay of the same Idempotency-Key, a reused key
     refused; the FTF-H011 mapping probe reads the ingested dataset
I2   drift: the pinned version of a shard deleted after the snapshot is `failed` /
     `source_changed` and the partial extract is gone; a newer version written after the
     snapshot does not leak into the extract (the pinned version is read)
I3   interrupt / resume: a real TCP proxy cuts the source answers mid-body -- the step is
     `blocked` / `source_truncated`, the committed parts are unchanged, and running again
     completes with exactly the expected bytes (no omission, no duplication)
I4   refusals that store nothing: versioning disabled, an empty prefix, a CSV in a multi-object
     prefix, an unknown suffix, a bad config, an unreachable endpoint (503), a private endpoint the
     deployment did not allowlist, a declared private boundary without the source endpoint;
     every other connector type is FTF-H012-P2/P3; `upload` is
     `not_an_ingestion_source`; an ungranted purpose is 403; ml_engineer and held-out
I5   isolation: another organization, another project and another connection see 404
I6   a revoked grant fails the next step with `source_revoked`; a content sniff refusal fails
     with `content_type_mismatch` and the object is deleted
I7   a declared private boundary whose `source` surface names the endpoint ingests through it
I8   no response carries a bucket, prefix, source key, endpoint port or credential

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, a `bao` binary (or
SOVRA_BAO_BINARY) and an S3 endpoint as in test_ftf_0501_direct_upload_s3.py (booted via the
compose `s3` service when nothing answers).
Run: python3 tests/integration/test_ftf_h012_p1_s3_ingestion.py
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.litellm_client.secret_manager_integration import (  # noqa: E402
    OpenBaoConfig,
    store_secret_ref,
)
from packages.security.privacy_boundary import parse_private_boundary  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.datasets.dataset_mapping_routes import build_dataset_mapping_router  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.dataset_source_ingestion_routes import (  # noqa: E402
    build_dataset_source_ingestion_router,
)
from app.datasets.dataset_source_ingestion_service import IngestionRuntime  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-H012-P1"
FAILURES: list[str] = []
HERE = Path(__file__).resolve().parent
ISSUER = "https://issuer.example"
MIB = 1024**2
PART = 5 * MIB
BAO_ADDRESS = "http://127.0.0.1:18512"
BAO_TOKEN = f"sovra-h012-{uuid.uuid4().hex}"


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


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Principals:
    ROLE_OF = {"ml": Role.ML_ENGINEER, "admin": Role.WORKSPACE_ADMIN, "viewer": Role.VIEWER}

    def __init__(self, org_ids: dict[str, uuid.UUID]) -> None:
        self.memberships = {
            (ISSUER, f"user-{label}-{name}", org_id): role
            for label, org_id in org_ids.items()
            for name, role in self.ROLE_OF.items()
        }

    def principal_resolver(self, request: Any) -> AuthenticatedPrincipal | None:
        header = request.headers.get("x-test-principal")
        if header is None or not header.startswith("user-"):
            return None
        return AuthenticatedPrincipal(issuer=ISSUER, subject=header)

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return self.memberships.get((issuer, subject, organization_id))


class CuttingProxy:
    """A real TCP proxy in front of the S3 endpoint. While `cut_after` is set, every answer is cut
    after that many bytes and the connection dropped (a source that dies mid-body)."""

    def __init__(self, upstream: tuple[str, int]) -> None:
        self.upstream = upstream
        self.cut_after: int | None = None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(32)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        upstream = socket.create_connection(self.upstream)
        limit = self.cut_after

        def pump_up() -> None:
            try:
                while data := client.recv(65536):
                    upstream.sendall(data)
            except OSError:
                pass

        threading.Thread(target=pump_up, daemon=True).start()
        sent = 0
        try:
            while data := upstream.recv(65536):
                if limit is not None and sent + len(data) > limit:
                    client.sendall(data[: limit - sent])
                    break
                client.sendall(data)
                sent += len(data)
        except OSError:
            pass
        finally:
            for sock in (client, upstream):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()


def shard(seed: str, count: int, *, trailing_newline: bool = True) -> bytes:
    lines = [
        json.dumps(
            {
                "conversation": [
                    {"role": "human", "content": f"{seed} سؤال {i}"},
                    {"role": "bot", "content": f"{seed} جواب {i} " + "x" * 200},
                ]
            },
            ensure_ascii=False,
        ).encode()
        for i in range(count)
    ]
    body = b"\n".join(lines)
    return body + b"\n" if trailing_newline else body


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    bao_binary = bao._resolve_bao_binary()

    # ---- I0: the migration chain -----------------------------------------------------------
    for args, label in (
        (["upgrade", "head"], "alembic upgrade head"),
        (
            ["downgrade", "0049_evaluation_case_artifacts"],
            "alembic downgrade to the previous revision",
        ),
        (["current"], "alembic current after the downgrade"),
        (["upgrade", "head"], "alembic upgrade head after the downgrade"),
    ):
        result = p1._alembic(args, migration_url)
        check(f"I0 {label} ({result.stdout[-200:]}{result.stderr[-300:]})", result.returncode == 0)
        if result.returncode != 0:
            return _finish()
        if args == ["current"]:
            check(
                f"I0 the downgrade by name left the database at 0049, without 0050 ({result.stdout.strip()!r})",
                "0049_evaluation_case_artifacts" in result.stdout
                and "0050_dataset_source_ingestions" not in result.stdout,
            )
    heads = p1._alembic(["heads"], migration_url)
    history = p1._alembic(["history"], migration_url)
    check(
        f"I0 exactly one alembic head with 0050 on its chain ({heads.stdout!r})",
        heads.stdout.count("(head)") == 1
        and "0049_evaluation_case_artifacts -> 0050_dataset_source_ingestions" in history.stdout,
    )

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
    factory_bucket = f"sovra-h012-factory-{suffix}"
    source_bucket = f"sovra-h012-source-{suffix}"
    flat_bucket = f"sovra-h012-flat-{suffix}"
    for bucket in (factory_bucket, source_bucket, flat_bucket):
        client.create_bucket(bucket)
    client.put_bucket_versioning(source_bucket, enabled=True)
    storage = dos.UploadStorageSettings(endpoint, credentials, factory_bucket)
    secret_config = OpenBaoConfig(address=BAO_ADDRESS, token=BAO_TOKEN)
    # Both loopbacks: on a CI runner `localhost` resolves to ::1 as well as 127.0.0.1, and FTF-H006
    # requires every resolved address to be allowed.
    loopback = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    runtime_state: dict[str, IngestionRuntime] = {
        "runtime": IngestionRuntime(
            storage=storage,
            secret_config=secret_config,
            private_networks=loopback,
            part_bytes=PART,
            max_parts_per_step=1,
        )
    }

    owner_engine = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
    check(
        "I0 the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app"
    )
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)

    with Session(owner_engine) as session:
        org1 = Organization(name="Acme H012", slug=f"acme-h012-{suffix}")
        org2 = Organization(name="Globex H012", slug=f"globex-h012-{suffix}")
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

    fixture = Principals(org_ids)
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
    app.include_router(
        build_dataset_mapping_router(
            factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            storage_factory=lambda: storage,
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

        def connect(
            label: str,
            project_id: uuid.UUID,
            source_type: str,
            *,
            bucket: str = source_bucket,
            prefix: str = "train/",
            purposes: tuple[str, ...] = ("training", "held_out_evaluation"),
            endpoint_url: str | None = None,
            config: dict[str, Any] | None = None,
        ) -> str:
            body: dict[str, Any] = {
                "source_type": source_type,
                "display_name": f"{source_type}-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": list(purposes),
                "security_classification": "internal",
            }
            if source_type in ("s3", "minio"):
                body["connection_config"] = config or {
                    "endpoint": endpoint_url or endpoint.base_url,
                    "region": "us-east-1",
                    "bucket": bucket,
                    "prefix": prefix,
                }
                body["credential"] = json.dumps(
                    {
                        "access_key_id": credentials.access_key,
                        "secret_access_key": credentials.secret_key,
                    }
                )
            status, created = route("POST", sources(label, project_id), body, who(label))
            check(
                f"fixture: connection {source_type} created (got {status} {created})", status == 201
            )
            return created["id"]

        def start(
            label: str,
            project_id: uuid.UUID,
            connection: str,
            key: str,
            *,
            purpose: str = "training",
            name: str = "ingested",
            principal: str | None = None,
            encoding: str | None = None,
        ) -> tuple[int, Any]:
            body: dict[str, Any] = {"purpose": purpose, "dataset_name": name}
            if encoding is not None:
                body["encoding"] = encoding
            return route(
                "POST",
                f"{sources(label, project_id)}/{connection}/ingestions",
                body,
                principal or who(label),
                key,
            )

        def run(
            label: str,
            project_id: uuid.UUID,
            connection: str,
            ingestion: str,
            principal: str | None = None,
        ) -> tuple[int, Any]:
            return route(
                "POST",
                f"{sources(label, project_id)}/{connection}/ingestions/{ingestion}/run",
                None,
                principal or who(label),
            )

        def run_to_end(
            label: str, project_id: uuid.UUID, connection: str, ingestion: str, limit: int = 20
        ) -> list[Any]:
            steps = []
            for _ in range(limit):
                status, view = run(label, project_id, connection, ingestion)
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
                key_session = session.execute(
                    text(
                        "SELECT organization_id, project_id, extract_session_id FROM dataset_source_ingestions WHERE id = :id"
                    ),
                    {"id": ingestion_id},
                ).one()
            key = f"tenants/{key_session[0]}/projects/{key_session[1]}/uploads/{key_session[2]}/source"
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

        # ---- I1: three shards, 1-part steps, exact bytes ---------------------------------------
        a = shard("A", 26000)  # > 5 MiB, ends with a newline
        b = shard("B", 30000, trailing_newline=False)  # > 5 MiB, no final newline
        c = shard("C", 40)
        client.put_object(source_bucket, "train/part-0001.jsonl", a)
        client.put_object(source_bucket, "train/part-0002.jsonl", b)
        client.put_object(source_bucket, "train/part-0003.jsonl", c)
        client.put_object(
            source_bucket, "trainer/outside.jsonl", b'{"outside": "CANARY-OUTSIDE"}\n'
        )
        client.put_object(source_bucket, "other/x.jsonl", b'{"other": "CANARY-OTHER"}\n')
        expected = a + b + b"\n" + c
        check(
            "I1 fixture: the expected extract spans at least three 5 MiB parts",
            len(expected) > 2 * PART,
        )
        s3_conn = connect("org1", p1_id, "s3")
        before = ingestion_count()
        status, created = start("org1", p1_id, s3_conn, "i1-key-0001")
        check(
            f"I1 create answers 201 capturing (got {status} {created})",
            status == 201 and created["status"] == "capturing",
        )
        if status != 201:
            return  # reported above; nothing later can run without the ingestion
        check(
            "I1 the snapshot pins exactly the three shards under the prefix",
            created["snapshot_object_count"] == 3
            and created["snapshot_source_bytes"] == len(a) + len(b) + len(c),
        )
        check(
            "I1 the extract is declared JSONL",
            created["extract_content_type"] == "application/jsonl",
        )
        check("I1 one row was stored", ingestion_count() == before + 1)
        ingestion = created["id"]
        status, replay = start("org1", p1_id, s3_conn, "i1-key-0001")
        check(
            f"I1 a replay of the same key and request answers 200 with the same ingestion (got {status})",
            status == 200 and replay["id"] == ingestion,
        )
        status, reused = start("org1", p1_id, s3_conn, "i1-key-0001", name="other-name")
        check(
            f"I1 the same key with another request is 409 idempotency_key_reused (got {status} {reused})",
            status == 409 and reused == {"detail": "idempotency_key_reused"},
        )
        status, missing = route(
            "POST",
            f"{sources('org1', p1_id)}/{s3_conn}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            who("org1"),
        )
        check(
            f"I1 no Idempotency-Key is 400 (got {status} {missing})",
            status == 400 and missing == {"detail": "idempotency_key_required"},
        )
        check("I1 refused creates stored nothing", ingestion_count() == before + 1)
        steps = run_to_end("org1", p1_id, s3_conn, ingestion)
        statuses = [view["status"] for _status, view in steps]
        parts = [view["parts_stored"] for _status, view in steps]
        check(
            f"I1 one part per step, then completed ({statuses} {parts})",
            statuses[-1] == "completed" and parts[:3] == [1, 2, 3] and len(steps) >= 3,
        )
        final = steps[-1][1]
        check(
            "I1 the extract has the exact length", final["extract_bytes_written"] == len(expected)
        )
        check(
            f"I1 the content sha256 is the independent sha256 of the shards ({final['content_sha256']})",
            final["content_sha256"] == sha(expected),
        )
        dataset_id = final["dataset_id"]
        check(
            "I1 the stored dataset object is byte-for-byte the shards in key order with one inserted newline",
            stored(dataset_id) == expected,
        )
        with Session(owner_engine) as session:
            lineage = session.execute(
                text(
                    "SELECT d.verified_sha256, d.purpose, d.name, s.dataset_source_connection_id, s.status, i.upload_session_id = s.id FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id JOIN dataset_source_ingestions i ON i.dataset_id = d.id WHERE d.id = :id"
                ),
                {"id": dataset_id},
            ).one()
            audit = session.execute(
                text(
                    "SELECT action, details_json::text FROM audit_events WHERE resource_id = :id ORDER BY created_at"
                ),
                {"id": ingestion},
            ).all()
        check(
            f"I1 database lineage: dataset sha/purpose/name, its upload session on the s3 connection ({lineage})",
            tuple(lineage)
            == (sha(expected), "training", "ingested", uuid.UUID(s3_conn), "verified", True),
        )
        actions = [row[0] for row in audit]
        check(
            f"I1 the audit trail records create and complete ({actions})",
            actions[0] == "dataset_source_ingestion.create"
            and actions[-1] == "dataset_source_ingestion.complete",
        )
        check(
            "I1 the audit trail is content-free",
            all("CANARY" not in row[1] and "part-000" not in row[1] for row in audit),
        )
        status, again = run("org1", p1_id, s3_conn, ingestion)
        check(
            f"I1 running a completed ingestion changes nothing (got {status})",
            status == 200 and again == final,
        )
        status, probe = route(
            "POST",
            f"/api/v1/organizations/{org_ids['org1']}/projects/{p1_id}/datasets/{dataset_id}/mapping-probe",
            {},
            who("org1", "ml"),
        )
        check(
            f"I1 the FTF-H011 mapping probe reads the ingested dataset (got {status})",
            status == 200
            and probe.get("state") == "completed"
            and probe["rows"][0]["conversation"][0]["content"] == "A سؤال 0",
        )
        status, listed = route(
            "GET", f"{sources('org1', p1_id)}/{s3_conn}/ingestions", None, who("org1")
        )
        check(
            f"I1 the list shows the ingestion (got {status})",
            status == 200 and [item["id"] for item in listed["items"]] == [ingestion],
        )

        # ---- I2: drift --------------------------------------------------------------------------
        client.put_object(source_bucket, "drift/a.jsonl", a)
        pinned = client.put_object(source_bucket, "drift/b.jsonl", c)
        drift_conn = connect("org1", p1_id, "s3", prefix="drift/")
        status, created = start("org1", p1_id, drift_conn, "i2-key-0001")
        check(f"I2 create answers 201 (got {status})", status == 201)
        steps = run_to_end("org1", p1_id, drift_conn, created["id"], limit=1)
        client.delete_object(source_bucket, "drift/b.jsonl", version_id=pinned["version_id"])
        steps = run_to_end("org1", p1_id, drift_conn, created["id"])
        last = steps[-1][1]
        check(
            f"I2 a deleted pinned version fails the ingestion with source_changed ({last})",
            last["status"] == "failed"
            and last["failure_code"] == "source_changed"
            and last["dataset_id"] is None,
        )
        check("I2 the partial extract was removed", nothing_stored(created["id"]))
        client.put_object(source_bucket, "pinned/a.jsonl", c)
        pin_conn = connect("org1", p1_id, "s3", prefix="pinned/")
        status, created = start("org1", p1_id, pin_conn, "i2-key-0002")
        client.put_object(
            source_bucket, "pinned/a.jsonl", b'{"conversation": "CANARY-NEWER-VERSION"}\n'
        )
        steps = run_to_end("org1", p1_id, pin_conn, created["id"])
        last = steps[-1][1]
        check(
            f"I2 a newer version written after the snapshot does not leak in ({last['status']})",
            last["status"] == "completed" and stored(last["dataset_id"]) == c,
        )

        # ---- I3: interrupt and resume through a real cutting proxy ---------------------------------
        proxy = CuttingProxy((endpoint.host, endpoint.port))
        proxy_conn = connect(
            "org1", p1_id, "s3", prefix="train/", endpoint_url=f"http://127.0.0.1:{proxy.port}"
        )
        status, created = start("org1", p1_id, proxy_conn, "i3-key-0001", name="resumed")
        check(f"I3 create through the proxy answers 201 (got {status} {created})", status == 201)
        steps = run_to_end("org1", p1_id, proxy_conn, created["id"], limit=1)
        check("I3 the first step stored one part", steps[-1][1]["parts_stored"] == 1)
        proxy.cut_after = 64 * 1024
        status, cut = run("org1", p1_id, proxy_conn, created["id"])
        check(
            f"I3 a source cut mid-body is blocked/source_truncated, not a success ({cut})",
            status == 200
            and cut["status"] == "blocked"
            and cut["last_error"] in ("source_truncated", "source_unavailable")
            and cut["parts_stored"] == 1,
        )
        proxy.cut_after = None
        steps = run_to_end("org1", p1_id, proxy_conn, created["id"])
        last = steps[-1][1]
        check(f"I3 resuming completes ({last['status']})", last["status"] == "completed")
        check(
            "I3 the resumed extract is exactly the source bytes (no omission, no duplication)",
            last["content_sha256"] == sha(expected) and stored(last["dataset_id"]) == expected,
        )
        check(
            "I3 the resumed dataset is a new version of its own name", last["dataset_version"] == 1
        )

        # ---- I4: refusals that store nothing -------------------------------------------------------
        def legacy_config(config: dict[str, Any]) -> str:
            connection = connect("org1", p1_id, "s3")
            store_secret_ref(
                config=secret_config,
                mount="secret",
                path=f"dataset-sources/{org_ids['org1']}/{connection}",
                field="config_json",
                value=json.dumps(config, sort_keys=True),
            )
            return connection

        # FTF-H012-P5-F1: the same malformed config is refused at create, nothing stored.
        status, created = route(
            "POST",
            sources("org1", p1_id),
            {
                "source_type": "s3",
                "display_name": f"bad-{uuid.uuid4().hex[:8]}",
                "allowed_purposes": ["training"],
                "security_classification": "internal",
                "connection_config": {
                    "endpoint": endpoint.base_url,
                    "bucket": source_bucket,
                    "prefix": "train/",
                },
            },
            who("org1"),
        )
        check(
            f"I4 a malformed config is refused at create, 422 source_config_invalid ({status})",
            status == 422 and created == {"detail": "source_config_invalid"},
        )
        before = ingestion_count()
        client.put_object(flat_bucket, "train/a.jsonl", c)
        refusals = [
            (
                "versioning disabled",
                connect("org1", p1_id, "s3", bucket=flat_bucket),
                422,
                "versioning_disabled",
            ),
            (
                "an empty prefix",
                connect("org1", p1_id, "s3", prefix="nothing-here/"),
                422,
                "source_empty",
            ),
            (
                "unreachable endpoint",
                connect("org1", p1_id, "s3", endpoint_url=f"http://127.0.0.1:{p1._free_port()}"),
                503,
                "source_unavailable",
            ),
            (
                # FTF-H012-P5-F1: the create refuses a malformed config, so a config stored before
                # that check existed is stood in by a valid connection whose stored config is then
                # replaced in OpenBao; the ingestion start still refuses it.
                "a malformed config stored before the create check",
                legacy_config(
                    {"endpoint": endpoint.base_url, "bucket": source_bucket, "prefix": "train/"}
                ),
                422,
                "source_config_invalid",
            ),
            ("upload connection", connect("org1", p1_id, "upload"), 409, "not_an_ingestion_source"),
        ]
        client.put_object(source_bucket, "mixed/a.jsonl", c)
        client.put_object(source_bucket, "mixed/b.csv", b"a,b\n1,2\n")
        refusals.append(
            (
                "CSV among several objects",
                connect("org1", p1_id, "s3", prefix="mixed/"),
                422,
                "unsupported_multi_object_format",
            )
        )
        client.put_object(source_bucket, "odd/a.parquet", b"PAR1")
        refusals.append(
            (
                "an unknown suffix",
                connect("org1", p1_id, "s3", prefix="odd/"),
                422,
                "unsupported_object_type",
            )
        )
        for label, connection, want_status, want_code in refusals:
            status, body = start("org1", p1_id, connection, f"i4-{uuid.uuid4().hex[:12]}")
            check(
                f"I4 {label}: {want_status} {want_code} (got {status} {body})",
                status == want_status and body == {"detail": want_code},
            )
        status, body = start("org1", p1_id, s3_conn, "i4-purpose-0001", purpose="validation")
        check(
            f"I4 an ungranted purpose is 403 purpose_not_granted (got {status} {body})",
            status == 403 and body == {"detail": "purpose_not_granted"},
        )
        status, body = start(
            "org1",
            p1_id,
            s3_conn,
            "i4-heldout-0001",
            purpose="held_out_evaluation",
            principal=who("org1", "ml"),
        )
        check(
            f"I4 ml_engineer cannot start a held-out ingestion (got {status} {body})",
            status == 403 and body == {"detail": "purpose_forbidden"},
        )
        status, body = start(
            "org1", p1_id, s3_conn, "i4-viewer-0001", principal=who("org1", "viewer")
        )
        check(f"I4 a viewer is refused (got {status})", status == 403)
        runtime_state["runtime"] = IngestionRuntime(
            storage=storage, secret_config=secret_config, part_bytes=PART, max_parts_per_step=1
        )
        status, body = start("org1", p1_id, s3_conn, "i4-private-0001")
        check(
            f"I4 a private endpoint the deployment did not allowlist is refused (got {status} {body})",
            status == 422 and body == {"detail": "source_refused_by_policy"},
        )
        # The repository's own declared boundary (infra/policies/private_data_plane.yaml): its
        # `source` surface declares no endpoint, so no source may be read through it.
        boundary_doc = yaml.safe_load(
            (ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text(encoding="utf-8")
        )
        check(
            "I4 fixture: the declared boundary's source surface is empty",
            boundary_doc["surfaces"]["source"] == [],
        )
        runtime_state["runtime"] = IngestionRuntime(
            storage=storage,
            secret_config=secret_config,
            boundary=parse_private_boundary(boundary_doc),
            part_bytes=PART,
            max_parts_per_step=1,
        )
        status, body = start("org1", p1_id, s3_conn, "i4-boundary-0001")
        check(
            f"I4 a boundary that does not declare the source endpoint refuses it (got {status} {body})",
            status == 422 and body == {"detail": "source_outside_boundary"},
        )
        check("I4 no refusal stored a row", ingestion_count() == before)

        # ---- I7: through a declared boundary that names the endpoint --------------------------------
        boundary_doc["surfaces"]["source"] = [
            {
                "name": "customer-s3",
                "scheme": "http",
                "host": "127.0.0.1",
                "port": endpoint.port,
                "network": "127.0.0.1/32",
            }
        ]
        runtime_state["runtime"] = IngestionRuntime(
            storage=storage,
            secret_config=secret_config,
            boundary=parse_private_boundary(boundary_doc),
            part_bytes=PART,
            max_parts_per_step=4,
        )
        small_conn = connect(
            "org1", p1_id, "s3", prefix="pinned/", endpoint_url=f"http://127.0.0.1:{endpoint.port}"
        )
        status, created = start("org1", p1_id, small_conn, "i7-key-0001", name="through-boundary")
        steps = run_to_end("org1", p1_id, small_conn, created["id"]) if status == 201 else []
        check(
            f"I7 ingestion through the declared boundary completes (got {status} {steps[-1][1] if steps else created})",
            bool(steps) and steps[-1][1]["status"] == "completed",
        )
        runtime_state["runtime"] = IngestionRuntime(
            storage=storage,
            secret_config=secret_config,
            private_networks=loopback,
            part_bytes=PART,
            max_parts_per_step=4,
        )

        # ---- I5: isolation --------------------------------------------------------------------------
        org2_conn = connect("org2", p2_id, "s3")
        foreign = [
            (
                "another organization's principal",
                "GET",
                f"/api/v1/organizations/{org_ids['org2']}/projects/{p1_id}/dataset-sources/{s3_conn}/ingestions/{ingestion}",
                who("org2"),
            ),
            (
                "another project",
                "GET",
                f"{sources('org1', p1b_id)}/{s3_conn}/ingestions/{ingestion}",
                who("org1"),
            ),
            (
                "another connection",
                "GET",
                f"{sources('org1', p1_id)}/{drift_conn}/ingestions/{ingestion}",
                who("org1"),
            ),
            (
                "run from another organization",
                "POST",
                f"/api/v1/organizations/{org_ids['org2']}/projects/{p1_id}/dataset-sources/{s3_conn}/ingestions/{ingestion}/run",
                who("org2"),
            ),
        ]
        for label, method, path, principal in foreign:
            status, body = route(method, path, None, principal)
            check(f"I5 {label} is 404 (got {status} {body})", status == 404)
        status, body = start("org1", p1_id, org2_conn, "i5-foreign-0001")
        check(f"I5 another organization's connection is 404 (got {status})", status == 404)
        status, heldout = start(
            "org1", p1_id, s3_conn, "i5-heldout-0001", purpose="held_out_evaluation", name="sealed"
        )
        check(f"I5 an admin starts a held-out ingestion (got {status})", status == 201)
        status, body = route(
            "GET",
            f"{sources('org1', p1_id)}/{s3_conn}/ingestions/{heldout['id']}",
            None,
            who("org1", "ml"),
        )
        check(f"I5 ml_engineer sees a held-out ingestion as 404 (got {status})", status == 404)
        status, body = route(
            "GET", f"{sources('org1', p1_id)}/{s3_conn}/ingestions", None, who("org1", "ml")
        )
        check(
            "I5 ml_engineer's list hides it",
            status == 200 and heldout["id"] not in [item["id"] for item in body["items"]],
        )

        # ---- I6: revocation and a content refusal -----------------------------------------------------
        revoke_conn = connect("org1", p1_id, "s3", prefix="pinned/")
        status, created = start("org1", p1_id, revoke_conn, "i6-key-0001")
        status, _ = route("DELETE", f"{sources('org1', p1_id)}/{revoke_conn}", None, who("org1"))
        check(f"I6 fixture: revoke answers 200 (got {status})", status == 200)
        status, view = run("org1", p1_id, revoke_conn, created["id"])
        check(
            f"I6 a revoked grant fails the next step with source_revoked ({view})",
            status == 200
            and view["status"] == "failed"
            and view["failure_code"] == "source_revoked",
        )
        client.put_object(source_bucket, "fake/a.jsonl", b"name,value\nCANARY-CSV,1\n")
        fake_conn = connect("org1", p1_id, "s3", prefix="fake/")
        status, created = start("org1", p1_id, fake_conn, "i6-key-0002")
        steps = run_to_end("org1", p1_id, fake_conn, created["id"])
        last = steps[-1][1]
        check(
            f"I6 a .jsonl key holding CSV fails with content_type_mismatch ({last})",
            last["status"] == "failed" and last["failure_code"] == "content_type_mismatch",
        )
        check("I6 the refused extract was deleted", nothing_stored(created["id"]))

        # ---- I0 (rows): RLS, grants and the trigger as sovra_app --------------------------------------
        with Session(owner_engine) as session:
            relation = session.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'dataset_source_ingestions'"
                )
            ).one()
            policies = session.execute(
                text(
                    "SELECT qual, with_check FROM pg_policies WHERE tablename = 'dataset_source_ingestions'"
                )
            ).all()
            grants = {
                row[0]
                for row in session.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants WHERE table_name = 'dataset_source_ingestions' AND grantee = 'sovra_app'"
                    )
                )
            }
        check(f"I0 ENABLE + FORCE row-level security ({relation})", tuple(relation) == (True, True))
        check(
            f"I0 one tenant policy, not allow-all ({policies})",
            len(policies) == 1
            and "current_setting" in policies[0][0]
            and "current_setting" in policies[0][1],
        )
        check(
            f"I0 sovra_app has SELECT/INSERT/UPDATE, never DELETE ({grants})",
            grants == {"SELECT", "INSERT", "UPDATE"},
        )

        def as_app(org: uuid.UUID, statement: str, params: dict[str, Any]) -> Any:
            with app_engine.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.current_organization_id', :org, true)"),
                    {"org": str(org)},
                )
                return conn.execute(text(statement), params)

        check(
            "I0 org2 sees none of org1's ingestions",
            as_app(
                org_ids["org2"],
                "SELECT count(*) FROM dataset_source_ingestions WHERE id = :id",
                {"id": ingestion},
            ).scalar_one()
            == 0,
        )
        for label, org, statement in (
            (
                "rewrite a frozen column",
                org_ids["org1"],
                "UPDATE dataset_source_ingestions SET dataset_name = 'renamed' WHERE id = :id",
            ),
            (
                "change a completed row",
                org_ids["org1"],
                "UPDATE dataset_source_ingestions SET last_error = 'x' WHERE id = :id",
            ),
            (
                "delete a row",
                org_ids["org1"],
                "DELETE FROM dataset_source_ingestions WHERE id = :id",
            ),
        ):
            try:
                result = as_app(org, statement, {"id": ingestion})
                refused = result.rowcount == 0
            except DBAPIError:
                refused = True
            check(f"I0 sovra_app cannot {label}", refused)
        try:
            as_app(
                org_ids["org2"],
                "INSERT INTO dataset_source_ingestions (organization_id, project_id, dataset_source_connection_id, source_type, purpose, dataset_name, idempotency_key, request_sha256, snapshot_json, snapshot_sha256, snapshot_object_count, snapshot_source_bytes, captured_at, extract_content_type, extract_encoding, part_size_bytes, extract_session_id, watermark_json, status, created_by, created_at, expires_at, updated_at) SELECT organization_id, project_id, dataset_source_connection_id, source_type, purpose, dataset_name, 'cross-tenant', request_sha256, snapshot_json, snapshot_sha256, snapshot_object_count, snapshot_source_bytes, captured_at, extract_content_type, extract_encoding, part_size_bytes, gen_random_uuid(), watermark_json, 'capturing', created_by, now(), now() + interval '1 hour', now() FROM (VALUES (CAST(:org AS uuid))) v(organization_id) CROSS JOIN LATERAL (SELECT project_id, dataset_source_connection_id, source_type, purpose, dataset_name, request_sha256, snapshot_json, snapshot_sha256, snapshot_object_count, snapshot_source_bytes, captured_at, extract_content_type, extract_encoding, part_size_bytes, watermark_json, created_by FROM (SELECT CAST(:project AS uuid) project_id, CAST(:conn AS uuid) dataset_source_connection_id, 's3' source_type, 'training' purpose, 'x' dataset_name, :sha request_sha256, CAST('{}' AS jsonb) snapshot_json, :sha snapshot_sha256, 1 snapshot_object_count, 1 snapshot_source_bytes, now() captured_at, 'application/jsonl' extract_content_type, 'utf-8' extract_encoding, 5242880 part_size_bytes, CAST('{}' AS jsonb) watermark_json, 'x' created_by) q) l",
                {
                    "org": str(org_ids["org1"]),
                    "project": str(p1_id),
                    "conn": s3_conn,
                    "sha": "0" * 64,
                },
            )
            cross = False
        except DBAPIError:
            cross = True
        check("I0 sovra_app under org2 cannot insert a row for org1", cross)

    # ---- I8: nothing secret or locating in any response --------------------------------------------
    forbidden = (
        source_bucket,
        factory_bucket,
        "part-0001",
        "train/",
        credentials.access_key,
        credentials.secret_key,
        f":{endpoint.port}",
        "CANARY-OUTSIDE",
        "CANARY-OTHER",
        "tenants/",
    )
    leaks = sorted({needle for body in seen for needle in forbidden if needle in body})
    check(
        f"I8 no response carries a bucket, prefix, key, endpoint or credential ({leaks})", not leaks
    )


def _finish() -> None:
    if FAILURES:
        print(f"{CID} S3 ingestion integration: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} S3 ingestion integration: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
