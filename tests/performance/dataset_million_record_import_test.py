#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-1402 -- dataset million-record import (FINE_TUNING_FACTORY_RELEASE_1.md Sections 49-50,
71, 77, 81; requirement AF-21, qualification scenario Q28).

Q28: 1,000,000 canonical records (median encoded size 2 KiB, p95 <= 8 KiB, bounded to 4 GiB),
source worker 4 vCPU / 8 GiB: parse/schema/hash import <= 45 min, RSS <= 6 GiB, no whole file in
API memory, resumable after interruption.

Real services: PostgreSQL 16 (the migration owner seeds; the API and the worker run as the
restricted `sovra_app` role, row-level security), the SeaweedFS S3 API (the compose `s3` service,
booted when nothing answers). Two separate processes are measured:

  - the API: `build_direct_upload_router` (the router `apps/api/app/main.py` mounts) on a real
    uvicorn server in its own process (`serve`), with the route proofs' test principals;
  - the import worker: `read_dataset_records` (the reader the training mount reads every record
    through, `workers/training/training_data_mount.py:262-270`) in its own process (`import`).

The run, for N records:

  1. a deterministic generator streams N JSONL records (prompt / completion) straight into the
     upload parts -- nothing is written to disk -- after a first pass that computes the exact
     size, the SHA-256 and the ordered digest of every record's canonical content;
  2. POST upload-sessions, POST part-urls, PUT each part to its presigned URL (the bytes never
     pass through the API); half-way the client is dropped and resumes from GET .../parts;
  3. POST finalize: the API streams the stored object, verifies size and SHA-256, sniffs and
     decodes it, and creates the Dataset version;
  4. the import worker reads every record of that version (parse, mapping, schema, FTF-0506
     normalized hash; the reader re-verifies the object's size and SHA-256 when exhausted).

Validation (`validate_import`): accepted == N, nothing rejected, the stored object's SHA-256 is
the generator's, and the ordered digest of the parsed records' content equals the generator's.
A count-only upload or a parser that does not really parse cannot satisfy it.

The envelope (`ENVELOPE`) is checked on the measured values: the import's wall time, the worker's
and the API's peak RSS (VmHWM), the object size. "The API never loads all records": every API
request body is <= 64 KiB, no record byte is sent to the API, and the API's and the worker's peaks
do not grow with N (`--compare`: the same run at a smaller N; a peak grows by at most
`RSS_SLACK_BYTES` and the import time by at most `TIME_RATIO_LIMIT` times the record ratio's
twelve-to-ten, see `scale_findings`).

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.

Run: uv run python3 tests/performance/dataset_million_record_import_test.py [--records N]
     [--compare M] [--json OUT]
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import json
import os
import random
import resource
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

CID = "FTF-1402"
MIB = 1 << 20
GIB = 1 << 30
# Q28 (FINE_TUNING_FACTORY_RELEASE_1.md Sections 49-50, the dataset row of the scale table):
# "1,000,000 canonical records, median encoded size 2KiB, p95<=8KiB, bounded to 4GiB; source
# worker 4 vCPU/8GiB | Parse/schema/hash import<=45min, RSS<=6GiB, no whole file in API memory;
# resumable after interruption".
ENVELOPE: Mapping[str, Any] = {
    "records": 1_000_000,
    "median_record_bytes": 2 * 1024,
    "p95_record_bytes": 8 * 1024,
    "max_object_bytes": 4 * GIB,
    "max_import_seconds": 45 * 60,
    "max_worker_rss_bytes": 6 * GIB,
    # "no whole file in API memory": the API's peak must stay far below the object it verified
    # (set at an eighth of the 4 GiB bound) and must not grow with N (the scale check)
    "max_api_rss_bytes": 512 * MIB,
}
# the scale check: a peak may grow by at most this from the smaller run to the larger one
RSS_SLACK_BYTES = 128 * MIB
# ... and the import's wall time by at most 1.2x the record ratio (1M vs 100k: <= 12x)
TIME_RATIO_LIMIT = 1.2
# the routes' JSON body cap (`_MAX_BODY_BYTES`, direct_object_storage_upload_routes.py)
MAX_API_BODY_BYTES = 64 * 1024
CONTENT_TYPE = "application/jsonl"
MAPPING_DOCUMENT = {
    "shape": "prompt_completion",
    "prompt": {"key": "prompt"},
    "completion": {"key": "completion"},
}
# record sizes: ~2 KiB median, a tail to ~8 KiB (p95 well under it)
_WORDS = tuple(f"w{n:04d}" for n in range(4096))


# ------------------------------------------------------------------------------- generator


def _sizes(rng: random.Random) -> int:
    roll = rng.random()
    if roll < 0.90:
        return rng.randint(1200, 3000)
    if roll < 0.99:
        return rng.randint(3000, 6000)
    return rng.randint(6000, 7800)


def records(n: int, seed: int = 1402) -> Iterator[tuple[str, str]]:
    """N (prompt, completion) pairs, deterministic for (n, seed), every one distinct."""
    rng = random.Random(seed)
    for index in range(n):
        target = _sizes(rng)
        words = rng.choices(_WORDS, k=max(4, target // 6))
        cut = max(2, len(words) // 3)
        prompt = f"record {index} " + " ".join(words[:cut])
        completion = " ".join(words[cut:])
        yield prompt, completion


def encode(prompt: str, completion: str) -> bytes:
    return (
        json.dumps({"prompt": prompt, "completion": completion}, separators=(",", ":")).encode()
        + b"\n"
    )


def content_hash(prompt: str, completion: str) -> bytes:
    """One record's canonical content: what the generator wrote and the parser must give back."""
    return hashlib.sha256(json.dumps([prompt, completion], ensure_ascii=False).encode()).digest()


@dataclass
class Expected:
    records: int
    size_bytes: int
    sha256: str
    content_digest: str
    median_record_bytes: int
    p95_record_bytes: int
    max_record_bytes: int


def expected(n: int, seed: int = 1402) -> Expected:
    """The first pass: exact size, SHA-256 and ordered content digest of the stream."""
    whole, digest, size = hashlib.sha256(), hashlib.sha256(), 0
    lengths: list[int] = []
    for prompt, completion in records(n, seed):
        line = encode(prompt, completion)
        whole.update(line)
        digest.update(content_hash(prompt, completion))
        size += len(line)
        lengths.append(len(line))
    lengths.sort()
    return Expected(
        records=n,
        size_bytes=size,
        sha256=whole.hexdigest(),
        content_digest=digest.hexdigest(),
        median_record_bytes=lengths[len(lengths) // 2],
        p95_record_bytes=lengths[min(len(lengths) - 1, (len(lengths) * 95) // 100)],
        max_record_bytes=lengths[-1],
    )


def byte_stream(n: int, seed: int = 1402) -> Iterator[bytes]:
    for prompt, completion in records(n, seed):
        yield encode(prompt, completion)


# ------------------------------------------------------------------------------ validation


def message_text(content: Mapping[str, Any], role: str) -> str:
    """The text of the reader's canonical message of `role` (a string or text parts)."""
    for message in content.get("messages", ()):
        if message.get("role") != role:
            continue
        body = message.get("content")
        if isinstance(body, str):
            return body
        return "".join(part.get("text", "") for part in body if isinstance(part, Mapping))
    return ""


@dataclass
class Observed:
    accepted: int
    rejected: int
    object_sha256: str | None
    content_digest: str
    error: str | None = None


def observe(parsed: Iterator[Mapping[str, Any]]) -> tuple[int, str]:
    """Count and digest of the parser's records (their canonical content, in order)."""
    digest, accepted = hashlib.sha256(), 0
    for content in parsed:
        digest.update(
            content_hash(message_text(content, "user"), message_text(content, "assistant"))
        )
        accepted += 1
    return accepted, digest.hexdigest()


def validate_import(want: Expected, got: Observed) -> list[str]:
    """Every reason the import does not satisfy validation; empty means it does."""
    out = []
    if got.error is not None:
        out.append(f"the import failed: {got.error}")
    if got.accepted != want.records:
        out.append(f"accepted {got.accepted} records, not {want.records}")
    if got.rejected != 0:
        out.append(f"{got.rejected} records rejected")
    if got.object_sha256 != want.sha256:
        out.append("the stored object's sha256 is not the generator's")
    if got.content_digest != want.content_digest:
        out.append("the parsed records' content is not the generator's (count-only or fake parse)")
    return out


# ---------------------------------------------------------------------------- the envelope


@dataclass
class Measured:
    records: int
    object_bytes: int
    upload_seconds: float
    finalize_seconds: float
    import_seconds: float
    api_peak_rss_bytes: int
    worker_peak_rss_bytes: int
    max_api_body_bytes: int
    record_bytes_through_api: int
    resumed_after_part: int | None
    part_count: int = 0
    distribution: dict[str, int] = field(default_factory=dict)


def envelope_findings(m: Measured, *, full: bool) -> list[str]:
    """What breaks Q28's envelope; `full` adds the 1M-only bounds (record count, wall time)."""
    out = []
    if full and m.records != ENVELOPE["records"]:
        out.append(f"{m.records} records, not exactly {ENVELOPE['records']}")
    if m.object_bytes > ENVELOPE["max_object_bytes"]:
        out.append(f"object {m.object_bytes} B over {ENVELOPE['max_object_bytes']} B")
    if full and m.import_seconds > ENVELOPE["max_import_seconds"]:
        out.append(f"import {m.import_seconds:.0f} s over {ENVELOPE['max_import_seconds']} s")
    if m.worker_peak_rss_bytes > ENVELOPE["max_worker_rss_bytes"]:
        out.append(
            f"worker RSS {m.worker_peak_rss_bytes} B over {ENVELOPE['max_worker_rss_bytes']} B"
        )
    if m.api_peak_rss_bytes > ENVELOPE["max_api_rss_bytes"]:
        out.append(f"API RSS {m.api_peak_rss_bytes} B over {ENVELOPE['max_api_rss_bytes']} B")
    if m.max_api_body_bytes > MAX_API_BODY_BYTES:
        out.append(f"an API request body of {m.max_api_body_bytes} B")
    if m.record_bytes_through_api != 0:
        out.append(f"{m.record_bytes_through_api} record bytes were sent to the API")
    if m.part_count > 1 and m.resumed_after_part is None:
        out.append("the upload was not interrupted and resumed")
    if full and m.part_count < 2:
        out.append("the full run's upload has fewer than two parts: resume was not exercised")
    d = m.distribution
    if d and (
        d.get("median_record_bytes", 0) > ENVELOPE["median_record_bytes"] * 1.25
        or d.get("median_record_bytes", 0) < ENVELOPE["median_record_bytes"] * 0.75
    ):
        out.append(f"median record {d.get('median_record_bytes')} B is not ~2 KiB")
    if d and d.get("p95_record_bytes", 0) > ENVELOPE["p95_record_bytes"]:
        out.append(f"p95 record {d.get('p95_record_bytes')} B over 8 KiB")
    return out


def scale_findings(small: Measured, large: Measured) -> list[str]:
    """Bounded memory independent of N, and no worse than linear time."""
    out = []
    for name in ("api_peak_rss_bytes", "worker_peak_rss_bytes"):
        grew = getattr(large, name) - getattr(small, name)
        if grew > RSS_SLACK_BYTES:
            out.append(f"{name} grew by {grew} B from {small.records} to {large.records} records")
    ratio = large.records / small.records
    limit = TIME_RATIO_LIMIT * ratio
    if large.import_seconds > limit * max(small.import_seconds, 1e-9):
        out.append(
            f"import time {large.import_seconds:.1f} s is over {limit:.1f}x the {small.records}-record {small.import_seconds:.1f} s"
        )
    return out


# ------------------------------------------------------------------------ peak RSS readers


def vm_hwm(pid: int) -> int:
    """A process's peak resident set (VmHWM), in bytes."""
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("no VmHWM")


def own_peak_rss() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


# ------------------------------------------------------------------- the two subprocesses


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def serve(config: Mapping[str, Any]) -> None:
    """The API process: the upload router on uvicorn, principals as the route proofs have them."""
    import uvicorn
    from fastapi import FastAPI
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.datasets.direct_object_storage_upload import UploadStorageSettings
    from app.datasets.direct_object_storage_upload_routes import build_direct_upload_router
    from app.services.storage_semantics_client import S3Credentials, S3Endpoint

    p1 = _load(
        "ftf_0501_p1_for_1402",
        ROOT / "tests" / "integration" / "test_ftf_0501_p1_dataset_uploads.py",
    )
    fixture = p1._Fixture({"org1": uuid.UUID(config["org"])})
    endpoint = S3Endpoint(**config["endpoint"])
    settings = UploadStorageSettings(
        endpoint, S3Credentials(**config["credentials"]), config["bucket"]
    )
    factory = sessionmaker(bind=create_engine(config["app_url"]), expire_on_commit=False)
    app = FastAPI()
    app.include_router(
        build_direct_upload_router(
            factory,
            principal_resolver=fixture.principal_resolver,
            role_lookup=fixture.role_lookup,
            storage_factory=lambda: settings,
        )
    )
    uvicorn.run(app, host="127.0.0.1", port=int(config["port"]), log_level="warning")


def import_worker(config: Mapping[str, Any]) -> None:
    """The import worker process: every record of the version through the shared reader."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from workers.data import import_common as ic

    from app.datasets.dataset_object_source import DatasetObjectStorage
    from app.datasets.dataset_record_reader import read_dataset_records
    from app.datasets.direct_object_storage_upload import UploadStorageSettings
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for
    from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint

    endpoint = S3Endpoint(**config["endpoint"])
    credentials = S3Credentials(**config["credentials"])
    del UploadStorageSettings
    storage = DatasetObjectStorage(
        client=S3Client(endpoint, credentials, timeout_seconds=300.0), bucket=config["bucket"]
    )
    factory = sessionmaker(bind=create_engine(config["app_url"]), expire_on_commit=False)
    context = TenantContext(uuid.UUID(config["org"]))
    mapping = ic.mapping_from_object(config.get("mapping", MAPPING_DOCUMENT))
    started = time.monotonic()
    result: dict[str, Any] = {}
    try:
        with tenant_scoped_session_for(factory, context) as session:
            opened = read_dataset_records(
                session,
                context,
                project_id=uuid.UUID(config["project"]),
                dataset_id=uuid.UUID(config["dataset"]),
                mapping=mapping,
                storage=storage,
            )
            last_source_index = -1

            def contents() -> Iterator[Mapping[str, Any]]:
                nonlocal last_source_index
                for record in opened.records:
                    last_source_index = record.source_index
                    yield record.content

            accepted, digest = observe(contents())
            result = {
                "accepted": accepted,
                # rows the importer saw but did not accept (it numbers every row it read)
                "rejected": (last_source_index + 1) - accepted if accepted else 0,
                "object_sha256": opened.dataset_sha256,
                "content_digest": digest,
                "error": None,
            }
    except Exception as exc:  # noqa: BLE001 -- reported, the validation fails on it
        result = {
            "accepted": 0,
            "rejected": 0,
            "object_sha256": None,
            "content_digest": "",
            "error": getattr(exc, "code", None) or type(exc).__name__,
        }
    result["seconds"] = time.monotonic() - started
    result["peak_rss_bytes"] = own_peak_rss()
    print(json.dumps(result), flush=True)


# ------------------------------------------------------------------------------ the driver


class Api:
    """The API process and the client calls made to it (every body size recorded)."""

    def __init__(self, config: Mapping[str, Any], env: Mapping[str, str]) -> None:
        self.port = int(config["port"])
        self.max_body = 0
        log = env.get("SOVRA_1402_API_LOG")
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "serve", json.dumps(config)],
            cwd=str(ROOT),
            env=dict(env),
            stderr=open(log, "ab") if log else None,  # noqa: SIM115 -- closed with the process
        )
        for _ in range(300):
            try:
                with socketless(self.port):
                    break
            except OSError:
                time.sleep(0.1)

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        self.max_body = max(self.max_body, len(data or b""))
        headers = {"X-Test-Principal": "org1:ml_engineer"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3600)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw.decode(errors="replace")
        finally:
            conn.close()

    def peak_rss(self) -> int:
        return vm_hwm(self.proc.pid)

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class socketless:
    """Connect-and-close probe for the API's port."""

    def __init__(self, port: int) -> None:
        self.port = port

    def __enter__(self) -> None:
        import socket

        socket.create_connection(("127.0.0.1", self.port), timeout=1).close()

    def __exit__(self, *_: Any) -> None:
        return None


def put_part(url: str, data: bytes) -> int:
    parsed = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=600)
    try:
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        conn.request("PUT", path, body=data, headers={"Content-Length": str(len(data))})
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def parts_of(stream: Iterator[bytes], part_size: int) -> Iterator[bytes]:
    """The byte stream cut into parts of `part_size` (the last one shorter)."""
    buffer = bytearray()
    for chunk in stream:
        buffer += chunk
        while len(buffer) >= part_size:
            yield bytes(buffer[:part_size])
            del buffer[:part_size]
    if buffer:
        yield bytes(buffer)


def upload(
    api: Api,
    base: str,
    connection: str,
    want: Expected,
    n: int,
    name: str,
    *,
    interrupt: bool = True,
) -> dict[str, Any]:
    """create -> part-urls -> PUT parts (interrupted half-way, resumed from GET parts) -> finalize."""
    out: dict[str, Any] = {"resumed_after_part": None, "part_count": 0}
    started = time.monotonic()
    status, created = api.call(
        "POST",
        base,
        {
            "dataset_source_connection_id": connection,
            "purpose": "training",
            "declared_size_bytes": want.size_bytes,
            "declared_sha256": want.sha256,
            "declared_content_type": CONTENT_TYPE,
        },
    )
    if status != 201:
        raise RuntimeError(f"create {status} {created}")
    session = f"{base}/{created['id']}"
    part_size, part_count = int(created["part_size_bytes"]), int(created["part_count"])
    out["part_count"] = part_count
    stop_after = part_count // 2 if interrupt and part_count > 1 else part_count

    def send(number: int, data: bytes) -> None:
        status, grants = api.call("POST", f"{session}/part-urls", {"part_numbers": [number]})
        if status != 200:
            raise RuntimeError(f"part-urls {status} {grants}")
        grant = grants["parts"][0]
        if grant["content_length"] != len(data):
            raise RuntimeError(
                f"part {number}: signed for {grant['content_length']} B, have {len(data)}"
            )
        code = put_part(grant["url"], data)
        if code != 200:
            raise RuntimeError(f"PUT part {number}: {code}")

    for number, data in enumerate(parts_of(byte_stream(n), part_size), start=1):
        if number > stop_after:
            break  # the client goes away mid-upload
        send(number, data)
    if stop_after < part_count:
        # a new client resumes: it asks which parts the store already holds
        status, listing = api.call("GET", f"{session}/parts")
        if status != 200:
            raise RuntimeError(f"parts {status} {listing}")
        held = {p["part_number"]: p["size_bytes"] for p in listing["parts"]}
        if sorted(held) != list(range(1, stop_after + 1)) or any(
            v != part_size for v in held.values()
        ):
            raise RuntimeError(f"the store holds parts {sorted(held)} after {stop_after} were sent")
        out["resumed_after_part"] = stop_after
        for number, data in enumerate(parts_of(byte_stream(n), part_size), start=1):
            if number in held:
                continue
            send(number, data)
    out["upload_seconds"] = time.monotonic() - started
    started = time.monotonic()
    status, finalized = api.call("POST", f"{session}/finalize", {"dataset_name": name})
    out["finalize_seconds"] = time.monotonic() - started
    out["finalize_status"] = status
    out["finalized"] = finalized
    return out


def run_import(config: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "import", json.dumps(config)],
        cwd=str(ROOT),
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    if proc.returncode != 0 or not lines:
        return {
            "error": f"worker exit {proc.returncode}: {proc.stderr[-800:]}",
            "seconds": time.monotonic() - started,
        }
    return json.loads(lines[-1])


@dataclass
class World:
    org: str
    project: str
    connection: str
    app_url: str
    endpoint: dict[str, Any]
    credentials: dict[str, str]
    bucket: str


def seed_world() -> tuple[World, Any]:
    """Migrations, one organization / project / upload connection, the bucket."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from app.auth.organization_workspace_schema import Organization, Workspace
    from app.projects.project_schema import Project
    from app.services.storage_semantics_client import S3Client

    p1 = _load(
        "ftf_0501_p1_for_1402",
        ROOT / "tests" / "integration" / "test_ftf_0501_p1_dataset_uploads.py",
    )
    s3lab = _load(
        "ftf_0501_s3_for_1402", ROOT / "tests" / "integration" / "test_ftf_0501_direct_upload_s3.py"
    )
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    done = p1._alembic(["upgrade", "head"], migration_url)
    if done.returncode != 0:
        raise RuntimeError(f"alembic upgrade head failed: {done.stderr[-600:]}")
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-ftf1402-{uuid.uuid4().hex[:12]}"
    S3Client(endpoint, credentials, timeout_seconds=60.0).create_bucket(bucket)
    owner = create_engine(migration_url)
    with Session(owner) as session:
        org = Organization(name="FTF-1402", slug=f"ftf-1402-{uuid.uuid4().hex[:8]}")
        session.add(org)
        session.flush()
        ws = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(ws)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=ws.id,
            name="million",
            project_type="generic_model_tuning",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.commit()
        org_id, project_id = org.id, project.id
    connection = uuid.uuid4()
    with owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO dataset_source_connections (id, organization_id, project_id, "
                "source_type, display_name, allowed_purposes_json, security_classification, "
                "connection_status, created_by) VALUES (:id, :org, :project, 'upload', "
                ":name, CAST(:purposes AS jsonb), 'internal', 'active', 'seed')"
            ),
            {
                "id": connection,
                "org": org_id,
                "project": project_id,
                "name": f"upload-{connection.hex[:6]}",
                "purposes": json.dumps(["training"]),
            },
        )
    world = World(
        org=str(org_id),
        project=str(project_id),
        connection=str(connection),
        app_url=p1._app_role_url(migration_url, app_password),
        endpoint={
            "scheme": endpoint.scheme,
            "host": endpoint.host,
            "port": endpoint.port,
            "region": endpoint.region,
        },
        credentials={"access_key": credentials.access_key, "secret_key": credentials.secret_key},
        bucket=bucket,
    )
    return world, owner


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def measure(
    world: World, n: int, *, label: str
) -> tuple[Measured, Expected, Observed, dict[str, Any]]:
    """One full run at N records: generate, upload (with resume), finalize, import."""
    want = expected(n)
    env = {**os.environ}
    config = {**asdict(world), "port": _free_port()}
    api = Api(config, env)
    try:
        base = f"/api/v1/organizations/{world.org}/projects/{world.project}/upload-sessions"
        up = upload(
            api, base, world.connection, want, n, f"ftf-1402-{label}-{uuid.uuid4().hex[:6]}"
        )
        api_peak = api.peak_rss()
        max_body = api.max_body
    finally:
        api.stop()
    if up["finalize_status"] != 201:
        raise RuntimeError(f"finalize {up['finalize_status']} {up['finalized']}")
    dataset = up["finalized"]["id"]
    worker = run_import({**asdict(world), "dataset": dataset}, env)
    got = Observed(
        accepted=int(worker.get("accepted", 0)),
        rejected=int(worker.get("rejected", 0)),
        object_sha256=worker.get("object_sha256"),
        content_digest=worker.get("content_digest", ""),
        error=worker.get("error"),
    )
    measured = Measured(
        records=n,
        object_bytes=want.size_bytes,
        upload_seconds=round(up["upload_seconds"], 2),
        finalize_seconds=round(up["finalize_seconds"], 2),
        import_seconds=round(float(worker.get("seconds", 0.0)), 2),
        api_peak_rss_bytes=api_peak,
        worker_peak_rss_bytes=int(worker.get("peak_rss_bytes", 0)),
        max_api_body_bytes=max_body,
        record_bytes_through_api=0,  # every part went to its presigned URL, never to the API
        resumed_after_part=up["resumed_after_part"],
        part_count=up["part_count"],
        distribution={
            "median_record_bytes": want.median_record_bytes,
            "p95_record_bytes": want.p95_record_bytes,
            "max_record_bytes": want.max_record_bytes,
        },
    )
    return measured, want, got, {"dataset_id": dataset}


def count_only_negative(world: World, n: int, *, lines: bytes) -> list[str]:
    """A count-only upload: `lines` holds n lines that are not records, declared with the size and
    SHA-256 of what is really uploaded. Returns why it does not satisfy import validation against
    the real n-record expectation (expected non-empty): finalize refuses it, or the import does."""
    want_real = expected(n)
    env = {**os.environ}
    config = {**asdict(world), "port": _free_port()}
    api = Api(config, env)
    try:
        base = f"/api/v1/organizations/{world.org}/projects/{world.project}/upload-sessions"
        status, created = api.call(
            "POST",
            base,
            {
                "dataset_source_connection_id": world.connection,
                "purpose": "training",
                "declared_size_bytes": len(lines),
                "declared_sha256": hashlib.sha256(lines).hexdigest(),
                "declared_content_type": CONTENT_TYPE,
            },
        )
        session = f"{base}/{created['id']}"
        _, grants = api.call("POST", f"{session}/part-urls", {"part_numbers": [1]})
        put_part(grants["parts"][0]["url"], lines)
        status, finalized = api.call(
            "POST", f"{session}/finalize", {"dataset_name": f"count-only-{uuid.uuid4().hex[:6]}"}
        )
    finally:
        api.stop()
    if status != 201:
        return [f"finalize refused the bytes ({status} {finalized})"]
    worker = run_import({**asdict(world), "dataset": finalized["id"]}, env)
    got = Observed(
        accepted=int(worker.get("accepted", 0)),
        rejected=int(worker.get("rejected", 0)),
        object_sha256=worker.get("object_sha256"),
        content_digest=worker.get("content_digest", ""),
        error=worker.get("error"),
    )
    return validate_import(want_real, got)


def training_chain(n_train: int) -> dict[str, Any]:
    """Part B: the training mount's own consumer, `training-job prepare` (its entry,
    `workers.training.__main__.main`), over a locked split manifest whose training dataset holds
    `n_train` records -- the certified FTF-R003-P5b chain (real upload store, mapping proposed and
    approved, split manifest proposed and locked through the store, the live SeaweedFS bucket, a
    CPU lease, the tiny base model) with only the training / validation sizes raised. The largest
    N that fits is bounded by the split leakage scan (FTF-0513-F1), not by the mount."""
    p5b = _load(
        "ftf_r003_p5b_for_1402", ROOT / "tests" / "integration" / "test_ftf_r003_p5b_prepare_run.py"
    )
    p5a, split_proof = p5b.p5a, p5b.split_proof
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    real_upload = p5a.Proof.upload
    sizes = {"p5a-train": n_train, "p5a-val": max(20, n_train // 10)}

    def upload(self: Any, name: str, purpose: str, count: int, **kw: Any) -> Any:
        return real_upload(self, name, purpose, sizes.get(name, count), **kw)

    p5a.Proof.upload = upload

    def put_multipart(self: Any, client: Any, bucket: str, key: str, data: bytes) -> None:
        """The P5b harness PUTs each dataset whole; this SeaweedFS (64 MB volumes) refuses a
        single object that large, so the bytes go up as a multipart upload instead."""
        from app.datasets.direct_object_storage_upload import plan_parts

        plan = plan_parts(len(data))
        upload_id = client.create_multipart_upload(bucket, key, content_type="application/jsonl")
        tags = []
        for number in range(1, plan.part_count + 1):
            start = (number - 1) * plan.part_size_bytes
            tags.append(
                (
                    number,
                    client.upload_part(
                        bucket, key, upload_id, number, data[start : start + plan.part_size_bytes]
                    ),
                )
            )
        client.complete_multipart_upload(bucket, key, upload_id, tags)

    def upload_datasets(self: Any) -> None:
        from app.datasets.dataset_object_source import DatasetObjectStorage
        from app.datasets.direct_object_storage_upload import UploadStorageSettings

        settings = UploadStorageSettings.from_env(self.environ)
        client = settings.client()
        client.create_bucket(settings.bucket)
        for key, data in self.proof.storage.objects.items():
            put_multipart(self, client, settings.bucket, key, data)
        self.live_storage = DatasetObjectStorage(client=client, bucket=settings.bucket)

    p5b.Live._upload_datasets = upload_datasets
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    done = split_proof._alembic(["upgrade", "head"], migration_url)
    if done.returncode != 0:
        raise RuntimeError(f"alembic upgrade head failed: {done.stderr[-600:]}")
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    env.factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    split_proof.seed(env)
    started = time.monotonic()
    live = p5b.Live(env, app_url, "seaweedfs")
    seed_seconds = time.monotonic() - started
    lease, holder = live.lease()
    started = time.monotonic()
    code, prepared = live.prepare(lease, holder, str(uuid.uuid4()))
    prepare_seconds = time.monotonic() - started
    directory = live.work / live.experiment.config_sha256
    train_file = directory / "data" / "train.jsonl"
    mounted = sum(1 for _ in train_file.open("rb")) if train_file.exists() else 0
    return {
        "training_records_requested": n_train,
        "status": prepared.get("status"),
        "code": prepared.get("code"),
        "exit_code": code,
        "role_counts": dict(live.proof.role_count),
        "train_records_mounted": mounted,
        "seed_and_split_seconds": round(seed_seconds, 2),
        "prepare_seconds": round(prepare_seconds, 2),
        "process_peak_rss_bytes": own_peak_rss(),
        "prepared": code == 0
        and prepared.get("status") == "PREPARED"
        and mounted == live.proof.role_count.get("train"),
    }


def _write_json(path: str, text: str) -> None:
    """The result JSON, its directory created first (a fresh runner has no `reports/`)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", nargs="?", default="run", choices=("run", "serve", "import"))
    parser.add_argument("config", nargs="?")
    parser.add_argument("--records", type=int, default=ENVELOPE["records"])
    parser.add_argument("--compare", type=int, default=100_000)
    parser.add_argument("--json", dest="json_out")
    parser.add_argument(
        "--chain", type=int, default=0, help="also run part B, training-job prepare at N records"
    )
    options = parser.parse_args()
    if options.mode == "serve":
        return serve(json.loads(options.config))
    if options.mode == "import":
        return import_worker(json.loads(options.config))
    if options.records == 0 and options.chain:
        chain = training_chain(options.chain)
        print(json.dumps(chain), flush=True)
        if options.json_out:
            _write_json(
                options.json_out, json.dumps({"task": CID, "training_chain": chain}, indent=2)
            )
        sys.exit(0 if chain["prepared"] else 1)

    failures: list[str] = []
    world, _owner = seed_world()
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True
    ).stdout.strip()
    report: dict[str, Any] = {"task": CID, "commit": commit, "envelope": dict(ENVELOPE), "runs": {}}

    for label, lines in (
        ("numbered lines", b"".join(b"%d\n" % i for i in range(5000))),
        ("JSON objects that are not records", b"".join(b'{"n":%d}\n' % i for i in range(5000))),
    ):
        count_only = count_only_negative(world, 5000, lines=lines)
        report.setdefault("count_only_upload_validation", {})[label] = count_only
        if not count_only:
            failures.append(f"a count-only upload ({label}) satisfied import validation")

    runs: dict[int, Measured] = {}
    for n in sorted({options.compare, options.records}):
        measured, want, got, extra = measure(world, n, label=str(n))
        problems = validate_import(want, got)
        findings = envelope_findings(
            measured, full=n == options.records and n == ENVELOPE["records"]
        )
        report["runs"][str(n)] = {
            "measured": asdict(measured),
            "expected": asdict(want),
            "observed": asdict(got),
            "validation_failures": problems,
            "envelope_findings": findings,
            **extra,
        }
        failures += [f"[{n}] {p}" for p in problems + findings]
        runs[n] = measured
        print(f"{CID} {n} records: {json.dumps(asdict(measured))}", flush=True)
    if options.compare < options.records:
        scale = scale_findings(runs[options.compare], runs[options.records])
        report["scale_findings"] = scale
        failures += scale
    report["failures"] = failures
    if options.json_out:
        _write_json(options.json_out, json.dumps(report, indent=2))
    if failures:
        for failure in failures:
            print(f"FAIL [{CID}] {failure}", file=sys.stderr)
        sys.exit(1)
    print(
        f"{CID} million-record import: within the envelope ({options.records} vs {options.compare} records)"
    )


if __name__ == "__main__":
    main()
