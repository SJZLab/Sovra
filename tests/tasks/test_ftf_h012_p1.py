#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,misc,union-attr,no-any-return,var-annotated,operator,return-value,method-assign,list-item"
"""FTF-H012-P1 -- task proof (pure; the real-service proof is
tests/integration/test_ftf_h012_p1_s3_ingestion.py on PostgreSQL 16, SeaweedFS and OpenBao).

Runnable without a database or network. The S3 wire, the Factory's storage client and the secret
manager are replaced by in-memory doubles (isolated unit/fault tests only); every Factory module
under test is the real one. Parts:

K  the shared contract (`apps/api/app/datasets/source_ingestion.py`): stable codes, the watermark shape,
   `advance_extract` -- fixed-size parts, a resume from every committed watermark rebuilds exactly
   the same bytes (no omission, no duplication), bounded parts per step, empty / too large / a
   source that shrank under the watermark, the source stream is closed when a step stops early
G  the S3 grant: exactly endpoint/region/bucket/prefix and a key pair, nothing else; the H006 policy
S  the snapshot through FTF-0500B's listing: latest live versions only, pinned, sorted; every
   listing verdict mapped to a stable code; bounded; content type from the suffix
J  a stored snapshot is re-checked against its own digest
W  reading pinned versions: `versionId` and `Range` on every window (no If-Match); a deleted or
   replaced version, a wrong range or ETag is `source_changed`; a cut body is transient; separators
   between JSONL shards; a resume at a separator position
T  the transport: the declared boundary's `source` surface when set, FTF-H006 otherwise
D  the store over SQLite: create / replay / reused key, the lease and its fencing, expiry,
   revocation, completion through the FTF-0501 dataset path, held-out visibility
V  the runner end to end with doubles: completion with the exact bytes and SHA-256, resume after a
   crash between a part and its commit, a lost multipart upload, an already-completed upload, a
   content refusal, outages stay `blocked`, verdicts are `failed`
R  the routes: every status code and stable code, held-out rules, no locating value in a response
M  migration 0050's shape (each rule shown able to fail by editing the file text)
C  the 05 contract declares every route, method and status code; `create_app` mounts the routes;
   the upload sweeper dates a planned extract by its ingestion
Run: python3 tests/tasks/test_ftf_h012_p1.py
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import yaml  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402
from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from packages.security.security_profile_enforcement import (  # noqa: E402
    RouteBlockedByProfileError,
    RouteNotAuthorizedError,
)
from packages.security.url_policy import OutboundPolicyError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID as PG_UUID  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.datasets import dataset_source_connection_crud as crud  # noqa: E402
from app.datasets import dataset_source_ingestion_routes as routes  # noqa: E402
from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import dataset_source_ingestion_store as store  # noqa: E402
from app.datasets import dataset_upload_store as ustore  # noqa: E402
from app.datasets import source_ingestion as si  # noqa: E402
from app.datasets import source_s3 as s3  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint, S3Error  # noqa: E402

FAILURES: list[str] = []
MIB = 1024**2
PART = 5 * MIB


class WorkerDied(BaseException):
    """A process death in a test: not an `Exception`, so nothing in the runner catches it."""


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [FTF-H012-P1 {criterion}] {description}")


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except si.SourceIngestionError as exc:
        return exc.code + ("~" if exc.transient else "")
    except store.IngestionStoreError as exc:
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


# ------------------------------------------------------------------------------------------------
# K: the shared contract
# ------------------------------------------------------------------------------------------------


def chunked(data: bytes, size: int) -> Any:
    """A connector over `data` whose position is a byte offset and whose chunks are `size` long
    from wherever it starts -- the chunking after a resume differs from the first run's."""

    closed: list[bool] = []

    def chunks_from(position: object) -> Any:
        assert isinstance(position, int)

        def gen() -> Any:
            try:
                offset = position
                while offset < len(data):
                    yield si.ExtractChunk(data[offset : offset + size], offset)
                    offset += size
            finally:
                closed.append(True)

        return gen()

    chunks_from.closed = closed
    return chunks_from


class PartSink:
    def __init__(self) -> None:
        self.parts: dict[int, bytes] = {}
        self.commits: list[dict[str, Any]] = []

    def upload(self, number: int, data: bytes) -> str:
        self.parts[number] = data
        return hashlib.md5(data, usedforsecurity=False).hexdigest()

    def commit(self, progress: si.ExtractProgress) -> None:
        self.commits.append(json.loads(json.dumps(progress.to_json())))

    def joined(self) -> bytes:
        return b"".join(self.parts[n] for n in sorted(self.parts))


def part_k() -> None:
    error = si.SourceIngestionError("source_changed")
    check(
        "K-CODE",
        "a code is kept verbatim and not transient by default",
        (error.code, error.transient, str(error)) == ("source_changed", False, "source_changed"),
    )
    check(
        "K-CODE",
        "a transient code says so",
        si.SourceIngestionError("x_y", transient=True).transient is True,
    )
    for bad in ("", "Bad", "has space", "1x", "a" * 65, None, "code\n"):
        check(
            "K-CODE",
            f"a malformed code {bad!r} is refused",
            str(code_of(lambda bad=bad: si.SourceIngestionError(bad))).startswith("ValueError"),
        )
    check(
        "K-CODE",
        "a 64-character code is allowed",
        code_of(lambda: si.SourceIngestionError("a" * 64)) is None,
    )

    good = {
        "position": [0, 0],
        "skip": 3,
        "parts": [[1, 5, "e1"], [2, 7, "e2"]],
        "bytes_written": 12,
        "done": False,
    }
    progress = si.ExtractProgress.from_json(good)
    check("K-WM", "a watermark round-trips", progress.to_json() == good)
    bad_cases = {
        "not a dict": [],
        "missing key": {k: v for k, v in good.items() if k != "done"},
        "extra key": {**good, "x": 1},
        "negative skip": {**good, "skip": -1},
        "bool skip": {**good, "skip": True},
        "negative bytes": {**good, "bytes_written": -1, "parts": []},
        "float bytes": {**good, "bytes_written": 12.0},
        "str done": {**good, "done": "no"},
        "parts not a list": {**good, "parts": {}},
        "part not a list": {**good, "parts": [(1, 5, "e1"), [2, 7, "e2"]]},
        "part too short": {**good, "parts": [[1, 5], [2, 7, "e2"]]},
        "parts out of order": {**good, "parts": [[2, 5, "e1"], [1, 7, "e2"]]},
        "zero size": {**good, "parts": [[1, 0, "e1"], [2, 12, "e2"]]},
        "bool size": {**good, "parts": [[1, True, "e1"], [2, 11, "e2"]]},
        "empty etag": {**good, "parts": [[1, 5, ""], [2, 7, "e2"]]},
        "etag not str": {**good, "parts": [[1, 5, 5], [2, 7, "e2"]]},
        "sum differs": {**good, "bytes_written": 13},
    }
    for label, value in bad_cases.items():
        check(
            "K-WM",
            f"{label}: watermark_invalid",
            code_of(lambda value=value: si.ExtractProgress.from_json(value)) == "watermark_invalid",
        )
    check(
        "K-WM",
        "a fresh watermark is valid",
        si.ExtractProgress.from_json(
            {"position": None, "skip": 0, "parts": [], "bytes_written": 0, "done": True}
        ).done
        is True,
    )

    data = bytes(range(256)) * (PART * 3 // 256 + 1000)  # three full parts and a tail
    sink = PartSink()
    source = chunked(data, 1_000_003)
    progress = si.advance_extract(
        source,
        si.ExtractProgress(position=0),
        part_bytes=PART,
        max_parts=100,
        upload_part=sink.upload,
        commit=sink.commit,
    )
    check(
        "K-ADV", "one run stores every byte once, in order", sink.joined() == data and progress.done
    )
    check(
        "K-ADV",
        "every part but the last is exactly part_bytes",
        [len(sink.parts[n]) for n in sorted(sink.parts)][:-1] == [PART] * (len(sink.parts) - 1),
    )
    check(
        "K-ADV",
        "the watermark is committed after every part",
        len(sink.commits) == len(sink.parts) and sink.commits[-1]["done"] is True,
    )
    check(
        "K-ADV",
        "bytes_written counts every part",
        progress.bytes_written == len(data)
        and progress.to_json()["parts"][-1][0] == len(sink.parts),
    )
    check("K-ADV", "the connector was closed", source.closed == [True])

    # Resume from every committed watermark, with a different chunking: same bytes.
    for index, committed in enumerate(sink.commits[:-1]):
        resumed = PartSink()
        resumed.parts = {n: sink.parts[n] for n in range(1, index + 2)}
        state = si.ExtractProgress.from_json(committed)
        state = si.advance_extract(
            chunked(data, 777_777),
            state,
            part_bytes=PART,
            max_parts=100,
            upload_part=resumed.upload,
            commit=resumed.commit,
        )
        check(
            "K-RESUME",
            f"a resume after part {index + 1} rebuilds exactly the source",
            resumed.joined() == data and state.done,
        )

    # Bounded steps.
    sink = PartSink()
    state = si.ExtractProgress(position=0)
    steps = 0
    while not state.done and steps < 20:
        source = chunked(data, 3 * MIB)
        state = si.advance_extract(
            source,
            si.ExtractProgress.from_json(state.to_json()),
            part_bytes=PART,
            max_parts=1,
            upload_part=sink.upload,
            commit=sink.commit,
        )
        steps += 1
        check("K-STEP", f"step {steps} closed its source", source.closed == [True])
    check(
        "K-STEP",
        "one part per step: exactly four steps, exact bytes",
        steps == 4 and sink.joined() == data,
    )
    check(
        "K-STEP",
        "a finished progress is returned untouched",
        si.advance_extract(
            lambda _p: (_ for _ in ()).throw(AssertionError("read")),
            state,
            part_bytes=PART,
            max_parts=1,
            upload_part=sink.upload,
            commit=sink.commit,
        )
        is state,
    )

    # Exactly a multiple of the part size: the final commit marks done without an empty part.
    exact = b"z" * (2 * PART)
    sink = PartSink()
    state = si.advance_extract(
        chunked(exact, PART),
        si.ExtractProgress(position=0),
        part_bytes=PART,
        max_parts=2,
        upload_part=sink.upload,
        commit=sink.commit,
    )
    check(
        "K-EXACT",
        "two full parts, a stop at max_parts, not yet done",
        len(sink.parts) == 2 and not state.done,
    )
    state = si.advance_extract(
        chunked(exact, PART),
        state,
        part_bytes=PART,
        max_parts=2,
        upload_part=sink.upload,
        commit=sink.commit,
    )
    check(
        "K-EXACT",
        "the next step marks it done and stores no empty part",
        state.done
        and len(sink.parts) == 2
        and sink.commits[-1]["done"] is True
        and sink.joined() == exact,
    )

    sink = PartSink()
    check(
        "K-EMPTY",
        "a source with no bytes is source_empty",
        code_of(
            lambda: si.advance_extract(
                chunked(b"", 10),
                si.ExtractProgress(position=0),
                part_bytes=PART,
                max_parts=1,
                upload_part=sink.upload,
                commit=sink.commit,
            )
        )
        == "source_empty",
    )
    check("K-EMPTY", "and nothing was stored or committed", not sink.parts and not sink.commits)
    check(
        "K-LIMIT",
        "an extract past max_bytes is source_too_large",
        code_of(
            lambda: si.advance_extract(
                chunked(b"x" * 100, 10),
                si.ExtractProgress(position=0),
                part_bytes=PART,
                max_parts=1,
                upload_part=sink.upload,
                commit=sink.commit,
                max_bytes=99,
            )
        )
        == "source_too_large",
    )
    check(
        "K-LIMIT",
        "exactly max_bytes is allowed",
        code_of(
            lambda: si.advance_extract(
                chunked(b"x" * 100, 10),
                si.ExtractProgress(position=0),
                part_bytes=PART,
                max_parts=1,
                upload_part=PartSink().upload,
                commit=PartSink().commit,
                max_bytes=100,
            )
        )
        is None,
    )
    shrunk = si.ExtractProgress(position=0, skip=50, parts=[[1, PART, "e"]], bytes_written=PART)
    check(
        "K-SHRUNK",
        "a source that ends before the watermark is source_changed",
        code_of(
            lambda: si.advance_extract(
                chunked(b"x" * 10, 4),
                shrunk,
                part_bytes=PART,
                max_parts=1,
                upload_part=PartSink().upload,
                commit=PartSink().commit,
            )
        )
        == "source_changed",
    )
    for label, kwargs in (
        ("part_bytes below 5 MiB", {"part_bytes": PART - 1, "max_parts": 1}),
        ("max_parts 0", {"part_bytes": PART, "max_parts": 0}),
    ):
        check(
            "K-ARGS",
            f"{label} is refused",
            code_of(
                lambda kwargs=kwargs: si.advance_extract(
                    chunked(b"x", 1),
                    si.ExtractProgress(position=0),
                    upload_part=PartSink().upload,
                    commit=PartSink().commit,
                    **kwargs,
                )
            ).startswith("ValueError"),
        )
    check(
        "K-ARGS",
        "exactly 5 MiB parts are allowed",
        code_of(
            lambda: si.advance_extract(
                chunked(b"x", 1),
                si.ExtractProgress(position=0),
                part_bytes=PART,
                max_parts=1,
                upload_part=PartSink().upload,
                commit=PartSink().commit,
            )
        )
        is None,
    )
    # A connector without close() is fine.
    plain = si.advance_extract(
        lambda _p: iter([si.ExtractChunk(b"abc", 0)]),
        si.ExtractProgress(position=0),
        part_bytes=PART,
        max_parts=1,
        upload_part=PartSink().upload,
        commit=PartSink().commit,
    )
    check("K-ITER", "a plain iterator works", plain.done and plain.bytes_written == 3)
    # The position after a cut is the chunk the cut fell in, and the offset inside it.
    sink = PartSink()
    si.advance_extract(
        chunked(b"q" * (PART + 10), 4 * MIB),
        si.ExtractProgress(position=0),
        part_bytes=PART,
        max_parts=1,
        upload_part=sink.upload,
        commit=sink.commit,
    )
    check(
        "K-POS",
        f"the watermark names the chunk and the in-chunk offset ({sink.commits[0]})",
        sink.commits[0]["position"] == 4 * MIB
        and sink.commits[0]["skip"] == PART - 4 * MIB
        and sink.commits[0]["done"] is False,
    )


# ------------------------------------------------------------------------------------------------
# G: the grant
# ------------------------------------------------------------------------------------------------

CONFIG = {
    "endpoint": "https://s3.customer.example:9443",
    "region": "eu-west-1",
    "bucket": "corp-data",
    "prefix": "teams/a/",
}
CREDENTIAL = json.dumps({"access_key_id": "AKIDEXAMPLE", "secret_access_key": "SECRETEXAMPLE"})


def part_g() -> None:
    grant = s3.parse_s3_source_grant(CONFIG, CREDENTIAL)
    check(
        "G-OK",
        "the grant carries exactly the configured endpoint, bucket, prefix and keys",
        (grant.endpoint, grant.bucket, grant.prefix, grant.credentials)
        == (
            S3Endpoint("https", "s3.customer.example", 9443, "eu-west-1"),
            "corp-data",
            "teams/a/",
            S3Credentials("AKIDEXAMPLE", "SECRETEXAMPLE"),
        ),
    )
    check(
        "G-OK",
        "a default port follows the scheme",
        s3.parse_s3_source_grant(
            {**CONFIG, "endpoint": "http://minio.internal"}, CREDENTIAL
        ).endpoint.port
        == 80,
    )
    check(
        "G-OK",
        "a trailing slash on the endpoint is allowed",
        s3.parse_s3_source_grant(
            {**CONFIG, "endpoint": "https://h.example/"}, CREDENTIAL
        ).endpoint.port
        == 443,
    )
    bad_configs = {
        "not a mapping": "x",
        "missing prefix": {k: v for k, v in CONFIG.items() if k != "prefix"},
        "extra key": {**CONFIG, "role": "r"},
        "ftp endpoint": {**CONFIG, "endpoint": "ftp://h.example"},
        "no host": {**CONFIG, "endpoint": "https://"},
        "user info": {**CONFIG, "endpoint": "https://u:p@h.example"},
        "user only": {**CONFIG, "endpoint": "https://u@h.example"},
        "a path": {**CONFIG, "endpoint": "https://h.example/bucket"},
        "a query": {**CONFIG, "endpoint": "https://h.example?x=1"},
        "a fragment": {**CONFIG, "endpoint": "https://h.example#f"},
        "bad port": {**CONFIG, "endpoint": "https://h.example:99999"},
        "root prefix": {**CONFIG, "prefix": "/"},
        "slashes prefix": {**CONFIG, "prefix": "//"},
        "absolute prefix": {**CONFIG, "prefix": "/teams/"},
        "traversal prefix": {**CONFIG, "prefix": "teams/../b/"},
        "blank prefix": {**CONFIG, "prefix": ""},
        "padded prefix": {**CONFIG, "prefix": " teams/"},
        "bad bucket": {**CONFIG, "bucket": "Corp_Data"},
        "short bucket": {**CONFIG, "bucket": "ab"},
        "bad region": {**CONFIG, "region": "EU WEST"},
        "region not str": {**CONFIG, "region": 1},
        "endpoint padded": {**CONFIG, "endpoint": " https://h.example"},
    }
    for label, config in bad_configs.items():
        check(
            "G-BAD",
            f"{label}: source_config_invalid",
            code_of(lambda config=config: s3.parse_s3_source_grant(config, CREDENTIAL))
            == "source_config_invalid",
        )
    bad_credentials = {
        "not json": "AKID:SECRET",
        "not a str": {"access_key_id": "a", "secret_access_key": "b"},
        "a list": json.dumps(["a", "b"]),
        "missing secret": json.dumps({"access_key_id": "a"}),
        "extra key": json.dumps({"access_key_id": "a", "secret_access_key": "b", "token": "t"}),
        "blank key": json.dumps({"access_key_id": "", "secret_access_key": "b"}),
        "padded secret": json.dumps({"access_key_id": "a", "secret_access_key": "b "}),
    }
    for label, credential in bad_credentials.items():
        check(
            "G-BAD",
            f"credential {label}: source_config_invalid",
            code_of(lambda credential=credential: s3.parse_s3_source_grant(CONFIG, credential))
            == "source_config_invalid",
        )

    policy = s3.source_policy(grant, ())
    check(
        "G-POLICY",
        "the policy allows only the grant's scheme and port, no redirects, no private network",
        (
            policy.allowed_schemes,
            policy.allowed_ports,
            policy.allow_redirects,
            policy.explicit_private_allowlist,
            policy.name,
        )
        == (frozenset({"https"}), frozenset({9443}), False, (), "dataset_source_ingestion"),
    )
    nets = service.parse_private_networks(" 10.0.0.0/8 , 127.0.0.0/8")
    check(
        "G-NETS",
        "private networks are parsed from the deployment list",
        [str(n) for n in nets] == ["10.0.0.0/8", "127.0.0.0/8"]
        and s3.source_policy(grant, nets).explicit_private_allowlist == nets,
    )
    check(
        "G-NETS",
        "unset or blank is no private network",
        service.parse_private_networks(None) == () and service.parse_private_networks("  ") == (),
    )
    check(
        "G-NETS",
        "a malformed entry fails closed",
        code_of(lambda: service.parse_private_networks("10.0.0.0/8,not-a-net")).startswith(
            "ValueError"
        ),
    )


# ------------------------------------------------------------------------------------------------
# A fake S3 wire (isolated unit/fault double): ListObjectVersions and versioned range GETs.
# ------------------------------------------------------------------------------------------------


class FakeS3:
    def __init__(self) -> None:
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.versioned = True
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.override: dict[str, Any] = {}
        self.page_size: int | None = None
        self.counter = 0

    def put(self, key: str, data: bytes, *, delete_marker: bool = False) -> str:
        self.counter += 1
        version = f"v{self.counter:04d}" if self.versioned else "null"
        for entry in self.versions.get(key, []):
            entry["latest"] = False
        self.versions.setdefault(key, []).append(
            {
                "id": version,
                "data": data,
                "etag": hashlib.md5(data, usedforsecurity=False).hexdigest(),
                "latest": True,
                "marker": delete_marker,
            }
        )
        return version

    def drop(self, key: str, version: str) -> None:
        self.versions[key] = [v for v in self.versions[key] if v["id"] != version]

    def listing(self, query: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        prefix = query.get("prefix", "")
        entries = [
            (key, v)
            for key in sorted(self.versions)
            if key.startswith(prefix)
            for v in reversed(self.versions[key])
        ]
        start = 0
        if query.get("key-marker"):
            start = (
                next(
                    i
                    for i, (k, v) in enumerate(entries)
                    if (k, v["id"]) == (query["key-marker"], query["version-id-marker"])
                )
                + 1
            )
        size = self.page_size or len(entries) or 1
        page = entries[start : start + size]
        truncated = start + size < len(entries)
        body = [
            '<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
            f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>",
        ]
        if truncated:
            body.append(
                f"<NextKeyMarker>{page[-1][0]}</NextKeyMarker><NextVersionIdMarker>{page[-1][1]['id']}</NextVersionIdMarker>"
            )
        for key, v in page:
            tag = "DeleteMarker" if v["marker"] else "Version"
            body.append(
                f'<{tag}><Key>{key}</Key><VersionId>{v["id"]}</VersionId><IsLatest>{"true" if v["latest"] else "false"}</IsLatest><LastModified>2026-12-01T00:00:00Z</LastModified><ETag>"{v["etag"]}"</ETag><Size>{len(v["data"])}</Size></{tag}>'
            )
        body.append("</ListVersionsResult>")
        return 200, {}, "".join(body).encode()

    def handle(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        self.requests.append((url, dict(headers)))
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        path = unquote(parts.path).lstrip("/")
        if "/" not in path:
            return self.override.get("listing") or self.listing(query)
        key = path.split("/", 1)[1]
        version = next(
            (v for v in self.versions.get(key, []) if v["id"] == query.get("versionId")), None
        )
        if version is None:
            return 404, {}, b"<Error><Code>NoSuchVersion</Code></Error>"
        if "if-match" in headers:
            # SeaweedFS 3.99 (the repository's pinned stand-in) refuses If-Match on a versioned
            # bucket even for the right ETag; the double does the same.
            return 412, {}, b""
        if self.override.get("ignore_version"):
            # A server that ignores versionId and serves the latest live version instead.
            version = next(v for v in reversed(self.versions[key]) if not v["marker"])
        first, last = (int(x) for x in headers["range"].removeprefix("bytes=").split("-"))
        data = version["data"]
        body = data[first : last + 1]
        response_headers = {
            "Content-Range": f"bytes {first}-{last}/{len(data)}",
            "ETag": f'"{version["etag"]}"',
            "x-amz-version-id": version["id"],
        }
        if "status" in self.override:
            return self.override["status"], response_headers, body
        response_headers.update(self.override.get("headers", {}))
        return 206, response_headers, body[: self.override.get("cut", len(body))]


class FakeStream:
    def __init__(
        self,
        status: int,
        headers: dict[str, str],
        body: bytes,
        *,
        raise_on_read: BaseException | None = None,
    ) -> None:
        self.status = status
        self.headers = headers
        self._body = body
        self.closed = False
        self.raise_on_read = raise_on_read

    def read_chunk(self, size: int) -> bytes:
        if self.raise_on_read is not None:
            raise self.raise_on_read
        data, self._body = self._body[:size], self._body[size:]
        return data

    def close(self) -> None:
        self.closed = True


@contextlib.contextmanager
def wire(
    fake: FakeS3,
    *,
    stream_error: BaseException | None = None,
    fetch_error: BaseException | None = None,
) -> Any:
    """Routes source_s3's FTF-H006 calls to the fake (no boundary)."""
    saved = (s3.guarded_fetch, s3.guarded_stream_fetch)
    streams: list[FakeStream] = []

    def fetch(
        url: str,
        policy: Any,
        *,
        method: str,
        headers: dict[str, str] | None,
        timeout: float,
        deadline: float,
        body_budget: Any,
    ) -> GuardedResponse:
        # FTF-H012-P3-F1: every source request carries a finite deadline and body budget.
        assert 0 < deadline <= 60 and 0 < body_budget.total_s <= 60
        if fetch_error is not None:
            raise fetch_error
        status, h, body = fake.handle(url, headers or {})
        return GuardedResponse(status=status, headers=h, body=body, final_url=url)

    def stream(
        url: str,
        policy: Any,
        *,
        method: str,
        headers: dict[str, str],
        timeout: float,
        deadline: float,
        body_budget: Any,
    ) -> FakeStream:
        # FTF-H012-P3-F1: a streamed source body has the step's time and the rate floor.
        assert 0 < deadline <= 60 and body_budget.min_rate_bps == si.SOURCE_MIN_RATE_BPS
        if stream_error is not None:
            raise stream_error
        assert method == "GET" and policy.name == "dataset_source_ingestion"
        status, h, body = fake.handle(url, headers)
        made = FakeStream(status, h, body)
        streams.append(made)
        return made

    s3.guarded_fetch, s3.guarded_stream_fetch = fetch, stream
    try:
        yield streams
    finally:
        s3.guarded_fetch, s3.guarded_stream_fetch = saved


def grant_for(prefix: str = "teams/a/") -> s3.S3SourceGrant:
    return s3.parse_s3_source_grant({**CONFIG, "prefix": prefix}, CREDENTIAL)


def transport_for(grant: s3.S3SourceGrant) -> s3.SourceTransport:
    return s3.SourceTransport(s3.source_policy(grant, ()), None)


def snapshot(fake: FakeS3, prefix: str = "teams/a/") -> s3.S3Snapshot:
    grant = grant_for(prefix)
    with wire(fake):
        return s3.snapshot_s3_source(grant, transport_for(grant))


def part_s() -> None:
    fake = FakeS3()
    fake.put("teams/a/b.jsonl", b'{"b":1}\n')
    old = fake.put("teams/a/a.jsonl", b'{"old":1}\n')
    new = fake.put("teams/a/a.jsonl", b'{"a":1}\n')
    fake.put("teams/a/gone.jsonl", b'{"gone":1}\n')
    fake.put("teams/a/gone.jsonl", b"", delete_marker=True)
    fake.put("teams/ab/outside.jsonl", b"{}\n")
    snap = snapshot(fake)
    check(
        "S-PIN",
        f"the latest live version of every key, sorted ({snap.objects})",
        [(o.key, o.version_id) for o in snap.objects]
        == [("teams/a/a.jsonl", new), ("teams/a/b.jsonl", snap.objects[1].version_id)]
        and old != new,
    )
    check(
        "S-PIN",
        "sizes and ETags are pinned",
        [(o.size_bytes, o.etag) for o in snap.objects]
        == [
            (8, hashlib.md5(b'{"a":1}\n', usedforsecurity=False).hexdigest()),
            (8, hashlib.md5(b'{"b":1}\n', usedforsecurity=False).hexdigest()),
        ],
    )
    check(
        "S-PIN",
        "total bytes and JSONL type",
        snap.total_bytes == 16 and snap.content_type == "application/jsonl",
    )
    check(
        "S-PIN",
        "the digest covers objects and type",
        snap.manifest_sha256
        == hashlib.sha256(
            json.dumps(snap.to_json(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    check(
        "S-PIN",
        "the capture time is the listing's own",
        bool(re.fullmatch(r"\d{4}-\d\d-\d\dT.*", snap.captured_at)),
    )
    check(
        "S-PIN",
        "the listing asked only for the grant's prefix",
        all("prefix=teams%2Fa%2F" in url for url, _ in fake.requests),
    )
    fake.page_size = 1
    paged = snapshot(fake)
    check(
        "S-PAGE",
        "a paginated listing pins the same snapshot",
        paged.manifest_sha256 == snap.manifest_sha256,
    )
    fake.page_size = None

    for suffix, content_type in (
        (".jsonl", "application/jsonl"),
        (".ndjson", "application/jsonl"),
        (".json", "application/json"),
        (".csv", "text/csv"),
        (".xlsx", s3.XLSX_CONTENT_TYPE),
        (".JSONL", "application/jsonl"),
    ):
        one = FakeS3()
        one.put(f"p/x/file{suffix}", b"{}")
        check(
            "S-TYPE",
            f"a single {suffix} object is {content_type}",
            snapshot(one, "p/x/").content_type == content_type,
        )
    for keys, code in (
        (("p/x/a.csv", "p/x/b.csv"), "unsupported_multi_object_format"),
        (("p/x/a.jsonl", "p/x/b.json"), "unsupported_multi_object_format"),
        (("p/x/a.parquet",), "unsupported_object_type"),
        (("p/x/noext",), "unsupported_object_type"),
        (("p/x/a.jsonl", "p/x/b"), "unsupported_object_type"),
    ):
        many = FakeS3()
        for key in keys:
            many.put(key, b"{}\n")
        check(
            "S-TYPE", f"{keys}: {code}", code_of(lambda many=many: snapshot(many, "p/x/")) == code
        )
    two = FakeS3()
    two.put("p/x/a.ndjson", b"{}\n")
    two.put("p/x/b.jsonl", b"{}\n")
    check(
        "S-TYPE",
        "several .jsonl/.ndjson shards are one JSONL extract",
        snapshot(two, "p/x/").content_type == "application/jsonl",
    )

    empty = FakeS3()
    empty.put("p/x/a.jsonl", b"")
    empty.put("p/x/a.jsonl", b"", delete_marker=True)
    check(
        "S-EMPTY",
        "only deleted keys: source_empty",
        code_of(lambda: snapshot(empty, "p/x/")) == "source_empty",
    )
    check(
        "S-EMPTY",
        "nothing at all: source_empty",
        code_of(lambda: snapshot(FakeS3(), "p/x/")) == "source_empty",
    )

    unversioned = FakeS3()
    unversioned.versioned = False
    unversioned.put("p/x/a.jsonl", b"{}\n")
    check(
        "S-VERDICT",
        "versioning disabled",
        code_of(lambda: snapshot(unversioned, "p/x/")) == "versioning_disabled",
    )
    verdicts = {
        "a key outside the prefix": (
            200,
            b'<ListVersionsResult><IsTruncated>false</IsTruncated><Version><Key>p/xy/a.jsonl</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><ETag>"e"</ETag><Size>1</Size></Version></ListVersionsResult>',
            "cross_tenant_prefix",
        ),
        "a duplicate version": (
            200,
            b"<ListVersionsResult><IsTruncated>false</IsTruncated>"
            + b'<Version><Key>p/x/a.jsonl</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><ETag>"e"</ETag><Size>1</Size></Version>'
            * 2
            + b"</ListVersionsResult>",
            "snapshot_unstable",
        ),
        "an error answer": (500, b"", "source_unavailable~"),
        "an error document": (
            200,
            b"<Error><Code>InternalError</Code></Error>",
            "source_unavailable~",
        ),
        "no etag": (
            200,
            b"<ListVersionsResult><IsTruncated>false</IsTruncated><Version><Key>p/x/a.jsonl</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><Size>1</Size></Version></ListVersionsResult>",
            "source_unexpected_response",
        ),
    }
    for label, (status, body, code) in verdicts.items():
        broken = FakeS3()
        broken.override["listing"] = (status, {}, body)
        check(
            "S-VERDICT",
            f"{label}: {code}",
            code_of(lambda broken=broken: snapshot(broken, "p/x/")) == code,
        )
    changed = FakeS3()
    pages = [
        b'<ListVersionsResult><IsTruncated>true</IsTruncated><NextKeyMarker>p/x/a.jsonl</NextKeyMarker><NextVersionIdMarker>v1</NextVersionIdMarker><Version><Key>p/x/a.jsonl</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><ETag>"e"</ETag><Size>1</Size></Version></ListVersionsResult>',
        b'<ListVersionsResult><IsTruncated>false</IsTruncated><Version><Key>p/x/a.jsonl</Key><VersionId>v2</VersionId><IsLatest>true</IsLatest><ETag>"f"</ETag><Size>1</Size></Version></ListVersionsResult>',
    ]
    changed.listing = lambda query: (200, {}, pages[1] if query.get("key-marker") else pages[0])
    check(
        "S-VERDICT",
        "a listing that changed between pages: snapshot_unstable",
        code_of(lambda: snapshot(changed, "p/x/")) == "snapshot_unstable",
    )
    grant = grant_for("p/x/")
    with wire(FakeS3(), fetch_error=OutboundGuardError("dns")):
        check(
            "S-VERDICT",
            "an unreachable endpoint is transient",
            code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant)))
            == "source_unavailable~",
        )
    with wire(FakeS3(), fetch_error=OutboundPolicyError("private")):
        check(
            "S-VERDICT",
            "a policy refusal is source_refused_by_policy",
            code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant)))
            == "source_refused_by_policy",
        )
    with wire(FakeS3(), fetch_error=pb.DestinationOutsideBoundaryError("x")):
        check(
            "S-VERDICT",
            "a boundary refusal is source_outside_boundary",
            code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant)))
            == "source_outside_boundary",
        )
    with wire(FakeS3(), fetch_error=RouteBlockedByProfileError("x")):
        check(
            "S-VERDICT",
            "a profile refusal is source_outside_boundary",
            code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant)))
            == "source_outside_boundary",
        )
    saved = s3.validate_and_preview_s3_minio_source
    for exc, code in (
        (s3.OverlyBroadGrantError("x"), "source_config_invalid"),
        (s3.S3MinioSourceValidationError("x"), "source_config_invalid"),
    ):
        s3.validate_and_preview_s3_minio_source = lambda *a, exc=exc, **k: (_ for _ in ()).throw(
            exc
        )
        check(
            "S-VERDICT",
            f"{type(exc).__name__}: {code}",
            code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant))) == code,
        )
    captured: dict[str, Any] = {}

    def capture(config: Any, **kwargs: Any) -> Any:
        captured.update(config=config, **kwargs)
        return SimpleNamespace(truncated=True, objects=(), captured_at="t")

    s3.validate_and_preview_s3_minio_source = capture
    check(
        "S-BOUND",
        "a listing past the bound is source_too_large",
        code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant))) == "source_too_large",
    )
    config = captured["config"]
    check(
        "S-BOUND",
        "the listing is bounded and scoped to the grant",
        (
            config.max_preview_records,
            config.page_size,
            config.max_page_fetches,
            config.bucket,
            config.tenant_key_prefix,
            config.endpoint,
            config.credentials,
        )
        == (10_000, 1000, 11, grant.bucket, "p/x/", grant.endpoint, grant.credentials),
    )
    transport = transport_for(grant)
    code_of(lambda: s3.snapshot_s3_source(grant, transport))
    check(
        "S-BOUND",
        "the transport's policy and fetch are the ones used",
        captured["policy"] is transport.policy and captured["fetch"] == transport.fetch,
    )

    def huge(config: Any, **kwargs: Any) -> Any:
        objects = tuple(
            SimpleNamespace(
                key=f"p/x/{i}.jsonl",
                version_id=f"v{i}",
                size_bytes=si.MAX_EXTRACT_BYTES // 2,
                etag_raw="e",
                is_latest=True,
                is_delete_marker=False,
            )
            for i in range(2)
        )
        return SimpleNamespace(truncated=False, objects=objects, captured_at="t")

    s3.validate_and_preview_s3_minio_source = huge
    check(
        "S-BOUND",
        "two halves of the limit plus a separator are source_too_large",
        code_of(lambda: s3.snapshot_s3_source(grant, transport_for(grant))) == "source_too_large",
    )

    def exact(config: Any, **kwargs: Any) -> Any:
        objects = (
            SimpleNamespace(
                key="p/x/0.jsonl",
                version_id="v",
                size_bytes=si.MAX_EXTRACT_BYTES,
                etag_raw="e",
                is_latest=True,
                is_delete_marker=False,
            ),
        )
        return SimpleNamespace(truncated=False, objects=objects, captured_at="t")

    s3.validate_and_preview_s3_minio_source = exact
    check(
        "S-BOUND",
        "one object of exactly the limit is allowed",
        s3.snapshot_s3_source(grant, transport_for(grant)).total_bytes == si.MAX_EXTRACT_BYTES,
    )
    s3.validate_and_preview_s3_minio_source = saved


def part_j() -> None:
    fake = FakeS3()
    fake.put("teams/a/a.jsonl", b'{"a":1}\n')
    fake.put("teams/a/b.jsonl", b"")
    snap = snapshot(fake)
    back = s3.snapshot_from_json(
        json.loads(json.dumps(snap.to_json())), snap.manifest_sha256, "2026-12-01T00:00:00+00:00"
    )
    check(
        "J-OK",
        "a stored snapshot reloads exactly",
        (back.objects, back.content_type, back.total_bytes, back.captured_at)
        == (snap.objects, snap.content_type, 8, "2026-12-01T00:00:00+00:00"),
    )
    document = snap.to_json()
    bad = {
        "not a dict": [],
        "extra key": {**document, "x": 1},
        "no objects": {**document, "objects": []},
        "objects not a list": {**document, "objects": {}},
        "type not str": {**document, "content_type": 1},
        "short entry": {**document, "objects": [document["objects"][0][:3]]},
        "entry not a list": {**document, "objects": [tuple(document["objects"][0])]},
        "blank key": {**document, "objects": [["", *document["objects"][0][1:]]]},
        "blank version": {
            **document,
            "objects": [[document["objects"][0][0], "", *document["objects"][0][2:]]],
        },
        "blank etag": {**document, "objects": [[*document["objects"][0][:3], ""]]},
        "negative size": {
            **document,
            "objects": [[*document["objects"][0][:2], -1, document["objects"][0][3]]],
        },
        "bool size": {
            **document,
            "objects": [[*document["objects"][0][:2], True, document["objects"][0][3]]],
        },
        "tampered": {
            **document,
            "objects": [
                [*document["objects"][0][:2], 9, document["objects"][0][3]],
                document["objects"][1],
            ],
        },
    }
    for label, value in bad.items():
        check(
            "J-BAD",
            f"{label}: snapshot_invalid",
            code_of(lambda value=value: s3.snapshot_from_json(value, snap.manifest_sha256, "t"))
            == "snapshot_invalid",
        )
    check(
        "J-BAD",
        "a zero-size object is allowed",
        s3.snapshot_from_json(document, snap.manifest_sha256, "t").objects[1].size_bytes == 0,
    )


def extract(
    fake: FakeS3, snap: s3.S3Snapshot, position: object = None, **wire_kwargs: Any
) -> tuple[bytes, list[Any], list[Any]]:
    grant = grant_for()
    with wire(fake, **wire_kwargs) as streams:
        chunks = list(
            s3.s3_extract_chunks(
                grant, snap, transport_for(grant), [0, 0] if position is None else position
            )
        )
    return b"".join(c.data for c in chunks), chunks, streams


def part_w() -> None:
    old_window = s3.WINDOW_BYTES
    s3.WINDOW_BYTES = 10
    try:
        fake = FakeS3()
        a = b'{"a":1}\n{"a":2}\n{"a":3}\n'  # 24 bytes: three windows
        b = b'{"b":1}'  # no trailing newline
        c = b'{"c":1}\n'
        fake.put("teams/a/1.jsonl", a)
        fake.put("teams/a/2.jsonl", b)
        fake.put("teams/a/3.jsonl", b"")
        fake.put("teams/a/4.jsonl", c)
        snap = snapshot(fake)
        fake.requests.clear()
        data, chunks, streams = extract(fake, snap)
        check(
            "W-BYTES",
            f"the extract is the shards in order with one inserted newline ({data!r})",
            data == a + b + b"\n" + c,
        )
        check(
            "W-POS",
            "each chunk names [object, offset]",
            [c.position for c in chunks] == [[0, 0], [0, 10], [0, 20], [1, 0], [1, 7], [3, 0]],
        )
        url, headers = fake.requests[0]
        check(
            "W-PIN",
            "every read names the pinned version",
            all(
                f"versionId={o.version_id}" in u
                for (u, _h), o in zip(
                    fake.requests,
                    [snap.objects[0]] * 3 + [snap.objects[1], snap.objects[3]],
                    strict=True,
                )
            ),
        )
        check(
            "W-PIN",
            "every read sends a bounded Range and no If-Match",
            "if-match" not in headers
            and headers["range"] == "bytes=0-9"
            and fake.requests[2][1]["range"] == "bytes=20-23",
        )
        check(
            "W-PIN",
            "no Host header is forwarded and the request is signed",
            "host" not in headers and headers["authorization"].startswith("AWS4-HMAC-SHA256"),
        )
        check("W-PIN", "every stream was closed", streams and all(s.closed for s in streams))
        resumed, chunks, _ = extract(fake, snap, [0, 13])
        check(
            "W-RESUME",
            "a resume inside an object starts at that byte",
            resumed == (a + b + b"\n" + c)[13:] and chunks[0].position == [0, 13],
        )
        sep, chunks, _ = extract(fake, snap, [1, 7])
        check(
            "W-RESUME",
            "a resume at a separator position re-reads the last byte and re-emits the newline",
            sep == b"\n" + c
            and chunks[0].position == [1, 7]
            and fake.requests[-2][1]["range"] == "bytes=6-6",
        )
        no_sep, _, _ = extract(fake, snap, [0, 24])
        check(
            "W-RESUME",
            "after a shard that ends with a newline nothing is inserted",
            no_sep == b + b"\n" + c,
        )
        last, _, _ = extract(fake, snap, [3, 0])
        check("W-RESUME", "the last shard gets no separator", last == c)
        for position in ([4, 0], [0, 25], [-1, 0], [0, -1], [0], "0,0", [0, "0"], [True, 0]):
            check(
                "W-WM",
                f"position {position!r} is watermark_invalid",
                code_of(lambda position=position: extract(fake, snap, position))
                == "watermark_invalid",
            )

        one = FakeS3()
        one.put("teams/a/x.jsonl", b"abc")
        single = snapshot(one)
        check(
            "W-ONE",
            "a single object without a newline gets none",
            extract(one, single)[0] == b"abc",
        )
        ends_at_end = FakeS3()
        ends_at_end.put("teams/a/1.jsonl", b"x")
        ends_at_end.put("teams/a/2.jsonl", b"y")
        check(
            "W-ONE",
            "a one-byte shard without newline is followed by one",
            extract(ends_at_end, snapshot(ends_at_end))[0] == b"x\ny",
        )

        verdicts = [
            (
                "a deleted version",
                lambda f, s: f.drop("teams/a/1.jsonl", s.objects[0].version_id),
                "source_changed",
            ),
            ("412", lambda f, s: f.override.update(status=412), "source_changed"),
            (
                "a server that ignores versionId and serves a newer version of the same size",
                lambda f, s: (
                    f.put("teams/a/1.jsonl", f.versions["teams/a/1.jsonl"][0]["data"][::-1]),
                    f.override.update(ignore_version=True),
                ),
                "source_changed",
            ),
            ("416", lambda f, s: f.override.update(status=416), "source_changed"),
            ("409", lambda f, s: f.override.update(status=409), "source_changed"),
            ("403", lambda f, s: f.override.update(status=403), "source_access_denied"),
            ("401", lambda f, s: f.override.update(status=401), "source_access_denied"),
            ("429", lambda f, s: f.override.update(status=429), "source_unavailable~"),
            ("500", lambda f, s: f.override.update(status=500), "source_unavailable~"),
            ("503", lambda f, s: f.override.update(status=503), "source_unavailable~"),
            (
                "200 instead of 206",
                lambda f, s: f.override.update(status=200),
                "source_unexpected_response",
            ),
            ("302", lambda f, s: f.override.update(status=302), "source_unexpected_response"),
            ("499", lambda f, s: f.override.update(status=499), "source_unexpected_response"),
            (
                "another ETag",
                lambda f, s: f.override.update(headers={"ETag": '"other"'}),
                "source_changed",
            ),
            (
                "an unquoted wrong ETag",
                lambda f, s: f.override.update(headers={"ETag": "other"}),
                "source_changed",
            ),
            ("no ETag", lambda f, s: f.override.update(headers={"ETag": ""}), "source_changed"),
            (
                "another version id",
                lambda f, s: f.override.update(headers={"x-amz-version-id": "vX"}),
                "source_changed",
            ),
            (
                "another total size",
                lambda f, s: f.override.update(headers={"Content-Range": "bytes 0-9/99"}),
                "source_changed",
            ),
            (
                "another range",
                lambda f, s: f.override.update(headers={"Content-Range": "bytes 1-10/24"}),
                "source_changed",
            ),
            (
                "another end",
                lambda f, s: f.override.update(headers={"Content-Range": "bytes 0-8/24"}),
                "source_changed",
            ),
            (
                "a malformed range",
                lambda f, s: f.override.update(headers={"Content-Range": "bytes */24"}),
                "source_changed",
            ),
            (
                "no range",
                lambda f, s: f.override.update(headers={"Content-Range": ""}),
                "source_changed",
            ),
            ("a cut body", lambda f, s: f.override.update(cut=3), "source_truncated~"),
            (
                "an upper-cased ETag",
                lambda f, s: f.override.update(headers={"ETag": f'"{s.objects[0].etag.upper()}"'}),
                "source_changed",
            ),
            (
                "an upper-cased version id",
                lambda f, s: f.override.update(
                    headers={"x-amz-version-id": s.objects[0].version_id.upper()}
                ),
                "source_changed",
            ),
        ]
        for label, breaker, code in verdicts:
            broken = FakeS3()
            broken.put("teams/a/1.jsonl", a)
            snap_b = snapshot(broken)
            breaker(broken, snap_b)
            check(
                "W-VERDICT",
                f"{label}: {code}",
                code_of(lambda broken=broken, snap_b=snap_b: extract(broken, snap_b)) == code,
            )
        quoted = FakeS3()
        quoted.put("teams/a/1.jsonl", a)
        snap_q = snapshot(quoted)
        plain_handle = quoted.handle

        def padded(url: str, headers: dict[str, str]) -> Any:
            status, h, body = plain_handle(url, headers)
            h["Content-Range"], h["ETag"] = f" {h['Content-Range']} ", f" {h['ETag']} "
            return status, h, body

        quoted.handle = padded
        check(
            "W-OK",
            "surrounding whitespace on Content-Range and ETag is tolerated",
            extract(quoted, snap_q)[0] == a,
        )
        shouting = FakeS3()
        shouting.put("teams/a/1.jsonl", a)
        entry = shouting.versions["teams/a/1.jsonl"][0]
        entry["etag"], entry["id"] = entry["etag"].upper(), entry["id"].upper()
        snap_u = snapshot(shouting)
        check(
            "W-OK",
            "a server with upper-case ETags and version ids is pinned and read exactly as listed",
            snap_u.objects[0].etag.isupper() and extract(shouting, snap_u)[0] == a,
        )
        noversion = FakeS3()
        noversion.put("teams/a/1.jsonl", a)
        snap_n = snapshot(noversion)
        original = noversion.handle

        def without_version(url: str, headers: dict[str, str]) -> Any:
            status, h, body = original(url, headers)
            h.pop("x-amz-version-id", None)
            return status, h, body

        noversion.handle = without_version
        check(
            "W-OK",
            "a server that omits x-amz-version-id is accepted (the range and ETag still pin it)",
            extract(noversion, snap_n)[0] == a,
        )
        for exc, code in (
            (OutboundGuardError("x"), "source_unavailable~"),
            (OSError("x"), "source_unavailable~"),
            (OutboundPolicyError("x"), "source_refused_by_policy"),
            (pb.ResolvedOutsideBoundaryError("x"), "source_outside_boundary"),
            (RouteNotAuthorizedError("x"), "source_outside_boundary"),
            (pb.InvalidBoundaryRequestError("x"), "source_refused_by_policy"),
        ):
            check(
                "W-OPEN",
                f"{type(exc).__name__} opening a window: {code}",
                code_of(lambda exc=exc: extract(fake, snap, stream_error=exc)) == code,
            )
        for exc in (OSError("reset"), pb.BoundaryTransportError("x")):
            reader = FakeS3()
            reader.put("teams/a/1.jsonl", a)
            snap_r = snapshot(reader)
            grant = grant_for()
            saved = s3.guarded_stream_fetch
            made: list[FakeStream] = []

            def failing(
                url: str,
                policy: Any,
                *,
                method: str,
                headers: dict[str, str],
                timeout: float,
                deadline: float,
                body_budget: Any,
                exc: BaseException = exc,
                reader: FakeS3 = reader,
                made: list[FakeStream] = made,
            ) -> FakeStream:
                status, h, body = reader.handle(url, headers)
                made.append(FakeStream(status, h, body, raise_on_read=exc))
                return made[-1]

            s3.guarded_stream_fetch = failing
            try:
                got = code_of(
                    lambda grant=grant, snap_r=snap_r: list(
                        s3.s3_extract_chunks(grant, snap_r, transport_for(grant), [0, 0])
                    )
                )
            finally:
                s3.guarded_stream_fetch = saved
            check(
                "W-READ",
                f"{type(exc).__name__} while reading the body is source_truncated (transient)",
                got == "source_truncated~",
            )
            check("W-READ", "the failed stream was closed", made and made[-1].closed)
    finally:
        s3.WINDOW_BYTES = old_window
    check(
        "W-SIZE",
        "windows are 8 MiB and reads 1 MiB",
        (s3.WINDOW_BYTES, s3._READ_BYTES) == (8 * MIB, MIB),
    )
    window_url, window_headers = s3._window(
        grant_for(), s3.S3ObjectPin("teams/a/dir name/ü.jsonl", "v 1", 5, "etag"), 0, 4
    )
    check(
        "W-URL",
        f"the wire path is percent-encoded like the signature ({window_url})",
        window_url.startswith(
            "https://s3.customer.example:9443/corp-data/teams/a/dir%20name/%C3%BC.jsonl?versionId=v%201"
        ),
    )


def part_t() -> None:
    grant = grant_for()
    policy = s3.source_policy(grant, ())
    doc = yaml.safe_load((ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text())
    boundary = pb.parse_private_boundary(doc)
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    saved = (s3.boundary_fetch, s3.open_boundary_stream, s3.guarded_fetch, s3.guarded_stream_fetch)

    class BStream:
        status = 206
        headers = {"ETag": '"e"'}

        def __init__(self) -> None:
            self.closed = False

        def read(self, size: int) -> bytes:
            return b"x" * min(size, 2)

        def close(self) -> None:
            self.closed = True

    made = BStream()

    def bfetch(*args: Any, **kwargs: Any) -> Any:
        calls.append(("boundary_fetch", args, kwargs))
        return SimpleNamespace(status=200, headers={"a": "b"}, body=b"listing")

    def bstream(*args: Any, **kwargs: Any) -> Any:
        calls.append(("open_boundary_stream", args, kwargs))
        return made

    def gfetch(*args: Any, **kwargs: Any) -> Any:
        calls.append(("guarded_fetch", args, kwargs))
        return GuardedResponse(status=200, headers={}, body=b"g", final_url=args[0])

    def gstream(*args: Any, **kwargs: Any) -> Any:
        calls.append(("guarded_stream_fetch", args, kwargs))
        return FakeStream(206, {"X-Y": "z"}, b"abc")

    s3.boundary_fetch, s3.open_boundary_stream, s3.guarded_fetch, s3.guarded_stream_fetch = (
        bfetch,
        bstream,
        gfetch,
        gstream,
    )
    try:
        through = s3.SourceTransport(policy, boundary)
        answer = through.fetch(
            "http://h/x",
            policy,
            method="GET",
            headers={"Host": "h", "authorization": "sig"},
            timeout=5.0,
        )
        name, args, kwargs = calls[-1]
        check(
            "T-BOUNDARY",
            "with a boundary the listing goes through boundary_fetch on the source surface",
            name == "boundary_fetch" and args == (boundary, "source", "http://h/x"),
        )
        check(
            "T-BOUNDARY",
            "the Host header is dropped (the boundary sets it), others are kept",
            kwargs["headers"] == {"authorization": "sig"}
            and kwargs["method"] == "GET"
            and kwargs["timeout"] == 5.0,
        )
        check(
            "T-BOUNDARY",
            "the boundary's own profiles are passed",
            all(
                kwargs[k] == boundary.profile
                for k in ("organization_profile", "project_profile", "job_profile")
            ),
        )
        check(
            "T-BOUNDARY",
            "the answer is a GuardedResponse",
            (answer.status, dict(answer.headers), answer.body, answer.final_url)
            == (200, {"a": "b"}, b"listing", "http://h/x"),
        )
        through.fetch("http://h/x", policy)
        check("T-BOUNDARY", "no headers is an empty header set", calls[-1][2]["headers"] == {})
        stream = through.open("http://h/o", {"range": "bytes=0-1"})
        name, args, kwargs = calls[-1]
        check(
            "T-BOUNDARY",
            "a window goes through open_boundary_stream on the source surface",
            name == "open_boundary_stream"
            and args == (boundary, "source", "http://h/o")
            and kwargs["headers"] == {"range": "bytes=0-1"}
            and kwargs["timeout"] == 30.0,
        )
        check(
            "T-BOUNDARY",
            "the boundary's own profiles are passed to the stream",
            all(
                kwargs[k] == boundary.profile
                for k in ("organization_profile", "project_profile", "job_profile")
            ),
        )
        check(
            "T-BOUNDARY",
            "the stream answers status, lower-cased headers and reads",
            stream.status == 206 and stream.header("etag") == '"e"' and stream.read(10) == b"xx",
        )
        stream.close()
        check("T-BOUNDARY", "closing closes the boundary stream", made.closed)

        def raising(*_a: Any, **_k: Any) -> Any:
            raise pb.BoundaryTransportError("x")

        s3.boundary_fetch = raising
        check(
            "T-BOUNDARY",
            "a boundary transport failure is an OutboundGuardError (an outage)",
            code_of(lambda: through.fetch("http://h/x", policy)).startswith("OutboundGuardError"),
        )
        direct = s3.SourceTransport(policy, None)
        answer = direct.fetch(
            "http://h/x", policy, method="GET", headers={"Host": "h"}, timeout=7.0
        )
        name, args, kwargs = calls[-1]
        check(
            "T-GUARD",
            "without a boundary the listing goes through guarded_fetch with the given policy",
            name == "guarded_fetch"
            and args == ("http://h/x", policy)
            and {k: v for k, v in kwargs.items() if k not in ("deadline", "body_budget")}
            == {"method": "GET", "headers": {"Host": "h"}, "timeout": 7.0}
            # FTF-H012-P3-F1: a listing page has the guard's header deadline and a body total
            # no longer than the guard's non-stream one, both inside the step.
            and kwargs["deadline"] == 60.0
            and kwargs["body_budget"].total_s == 60.0
            and kwargs["body_budget"].min_rate_bps is None
            and answer.body == b"g",
        )
        stream = direct.open("http://h/o", {"range": "r"})
        name, args, kwargs = calls[-1]
        check(
            "T-GUARD",
            "a window goes through guarded_stream_fetch with the grant policy",
            name == "guarded_stream_fetch"
            and args == ("http://h/o", policy)
            and {k: v for k, v in kwargs.items() if k not in ("deadline", "body_budget")}
            == {"method": "GET", "headers": {"range": "r"}, "timeout": 30.0}
            # FTF-H012-P3-F1: a window's body has the step's time left and the rate floor.
            and kwargs["deadline"] == 60.0
            and 200 < kwargs["body_budget"].total_s <= si.STEP_BUDGET_S
            and kwargs["body_budget"].min_rate_bps == si.SOURCE_MIN_RATE_BPS
            and kwargs["body_budget"].window_s == si.SOURCE_RATE_WINDOW_S,
        )
        check(
            "T-GUARD",
            "the guarded stream reads with read_chunk and lower-cases headers",
            stream.read(2) == b"ab"
            and stream.header("x-y") == "z"
            and stream.header("X-Y") is None,
        )
    finally:
        s3.boundary_fetch, s3.open_boundary_stream, s3.guarded_fetch, s3.guarded_stream_fetch = (
            saved
        )
    for exc, code in (
        (pb.DestinationOutsideBoundaryError("x"), "source_outside_boundary"),
        (pb.BoundaryTransportError("x"), "source_unavailable~"),
        (TimeoutError("x"), "source_unavailable~"),
        (s3.HTTPException("x"), "source_unavailable~"),
        (ValueError("x"), "source_refused_by_policy"),
    ):
        verdict = s3._refusal(exc)
        check(
            "T-REFUSAL",
            f"{type(exc).__name__}: {code}",
            verdict.code + ("~" if verdict.transient else "") == code,
        )


# ------------------------------------------------------------------------------------------------
# The SQLite world: the real store, upload store and service; the tenant guard, the audit writer,
# the connection authorization and the secret manager are replaced.
# ------------------------------------------------------------------------------------------------

ORG = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
ACTOR = ustore.UploadActor(actor_type="user", actor_id="user-ml", request_id="req-1")


class Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, session: Session, **kwargs: Any) -> None:
        self.events.append(kwargs)

    def actions(self) -> list[str]:
        return [e["action"] for e in self.events]


def passthrough(
    session: Session, organization_id: uuid.UUID, statement: Any, params: Any = None
) -> Any:
    assert organization_id == ORG
    return session.execute(statement) if params is None else session.execute(statement, params)


class FactoryStorage:
    """The Factory's own dataset bucket (an isolated double of S3Client's multipart surface)."""

    def __init__(self) -> None:
        self.uploads: dict[str, dict[str, Any]] = {}
        self.objects: dict[str, bytes] = {}
        self.fail: dict[str, BaseException] = {}
        self.calls: list[str] = []

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def create_multipart_upload(
        self, bucket: str, key: str, *, content_type: str | None = None
    ) -> str:
        self._maybe_fail("create")
        upload_id = f"up-{len(self.uploads) + 1}"
        self.uploads[upload_id] = {"key": key, "parts": {}, "content_type": content_type}
        return upload_id

    def upload_part(self, bucket: str, key: str, upload_id: str, number: int, data: bytes) -> str:
        self._maybe_fail("upload_part")
        upload = self.uploads[upload_id]
        assert upload["key"] == key
        etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
        upload["parts"][number] = (data, etag)
        return etag

    def list_parts(self, bucket: str, key: str, upload_id: str) -> list[dict[str, str]]:
        self._maybe_fail("list_parts")
        if upload_id not in self.uploads:
            raise S3Error(404, "NoSuchUpload", "")
        return [
            {"PartNumber": str(n), "Size": str(len(d)), "ETag": f'"{e}"'}
            for n, (d, e) in sorted(self.uploads[upload_id]["parts"].items())
        ]

    def complete_multipart_upload(
        self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> str:
        self._maybe_fail("complete")
        if upload_id not in self.uploads:
            raise S3Error(404, "NoSuchUpload", "")
        stored = self.uploads[upload_id]["parts"]
        # Like S3: the named parts must be stored with those ETags; parts not named are discarded.
        if any(stored.get(n, (b"", None))[1] != etag for n, etag in parts) or [
            n for n, _ in parts
        ] != sorted(n for n, _ in parts):
            raise S3Error(400, "InvalidPart", "")
        del self.uploads[upload_id]
        self.objects[key] = b"".join(stored[n][0] for n, _ in parts)
        return "etag"

    def abort_multipart_upload(self, bucket: str, key: str, upload_id: str) -> None:
        self._maybe_fail("abort")
        self.uploads.pop(upload_id, None)

    def list_multipart_uploads(self, bucket: str, *, prefix: str) -> list[dict[str, str]]:
        self._maybe_fail("list_uploads")
        return [
            {"Key": u["key"], "UploadId": i}
            for i, u in self.uploads.items()
            if u["key"].startswith(prefix)
        ]

    def head_object(self, bucket: str, key: str) -> dict[str, str]:
        self._maybe_fail("head")
        if key not in self.objects:
            raise S3Error(404, "NoSuchKey", "")
        return {"content-length": str(len(self.objects[key]))}

    def stream_object_windows(
        self, bucket: str, key: str, *, chunk_size: int = MIB, **_kw: Any
    ) -> Any:
        # FTF-0501-F4: the finalize hash and verify read in windows; the same object, the
        # same injected stream fault
        return self.stream_object(bucket, key, chunk_size=chunk_size)

    def stream_object(self, bucket: str, key: str, *, chunk_size: int = MIB) -> Any:
        self._maybe_fail("stream")
        if key not in self.objects:
            raise S3Error(404, "NoSuchKey", "")
        data = self.objects[key]
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

    def delete_object(
        self, bucket: str, key: str, *, version_id: str | None = None
    ) -> dict[str, str]:
        self._maybe_fail("delete")
        self.objects.pop(key, None)
        return {}


class World:
    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.audit = Audit()
        self.connections: dict[uuid.UUID, Any] = {}
        self.secrets: dict[str, Any] = {}
        self.source = FakeS3()
        self.storage = FactoryStorage()
        self.settings = SimpleNamespace(bucket="factory", client=lambda: self.storage)
        self.clock = [NOW]
        self.ctx = SimpleNamespace(organization_id=ORG)

    def runtime(self, **kw: Any) -> service.IngestionRuntime:
        args: dict[str, Any] = {
            "storage": self.settings,
            "secret_config": SimpleNamespace(),
            "part_bytes": PART,
            "max_parts_per_step": 1,
            "clock": lambda: self.clock[0],
        }
        args.update(kw)
        return service.IngestionRuntime(**args)

    def connect(
        self,
        source_type: str = "s3",
        *,
        prefix: str = "teams/a/",
        purposes: tuple[str, ...] = ("training", "held_out_evaluation"),
        project: uuid.UUID = PROJECT,
        config: Any = None,
    ) -> uuid.UUID:
        cid = uuid.uuid4()
        config_ref, cred_ref = (
            f"openbao://secret/c/{cid}/config_json",
            f"openbao://secret/c/{cid}/credential",
        )
        self.secrets[config_ref] = json.dumps(
            config if config is not None else {**CONFIG, "prefix": prefix}
        )
        self.secrets[cred_ref] = CREDENTIAL
        self.connections[cid] = SimpleNamespace(
            id=cid,
            project_id=project,
            source_type=source_type,
            allowed_purposes_json=list(purposes),
            connection_status="active",
            connection_config_encrypted_ref=config_ref,
            credential_secret_ref=cred_ref,
        )
        return cid

    def authorize(
        self,
        _session: Session,
        _context: Any,
        project_id: uuid.UUID,
        connection_id: uuid.UUID,
        purpose: str,
    ) -> Any:
        connection = self.connections.get(connection_id)
        if connection is None or connection.project_id != project_id:
            raise crud.DatasetSourceConnectionNotFoundError(str(connection_id))
        crud.authorize_purpose_use(connection, purpose)
        return connection

    def resolve(self, ref: str, *, config: Any) -> str:
        value = self.secrets[ref]
        if isinstance(value, BaseException):
            raise value
        return value

    @contextlib.contextmanager
    def scoped(self, _factory: Any, context: Any) -> Any:
        assert context.organization_id == ORG
        session = Session(self.engine)
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    def rows(self) -> list[store.DatasetSourceIngestion]:
        with Session(self.engine) as session:
            rows = list(session.query(store.DatasetSourceIngestion))
            session.expunge_all()
            return rows

    def start(
        self,
        cid: uuid.UUID,
        key: str = "key-0001",
        *,
        purpose: str = "training",
        name: str = "ds",
        encoding: str = "utf-8",
        runtime: Any = None,
    ) -> tuple[dict[str, Any], bool]:
        with wire(self.source):
            return service.start_ingestion(
                None,
                self.ctx,
                project_id=PROJECT,
                connection_id=cid,
                purpose=purpose,
                dataset_name=name,
                encoding=encoding,
                idempotency_key=key,
                runtime=runtime or self.runtime(),
                actor=ACTOR,
            )

    def run(
        self,
        cid: uuid.UUID,
        ingestion: str,
        *,
        runtime: Any = None,
        include_held_out: bool = True,
        **wire_kwargs: Any,
    ) -> dict[str, Any]:
        with wire(self.source, **wire_kwargs):
            return service.run_ingestion_step(
                None,
                self.ctx,
                project_id=PROJECT,
                connection_id=cid,
                ingestion_id=uuid.UUID(ingestion),
                include_held_out=include_held_out,
                runtime=runtime or self.runtime(),
                actor=ACTOR,
            )

    def run_to_end(
        self, cid: uuid.UUID, ingestion: str, limit: int = 30, **kw: Any
    ) -> list[dict[str, Any]]:
        views = []
        for _ in range(limit):
            views.append(self.run(cid, ingestion, **kw))
            if views[-1]["status"] != "capturing":
                break
        return views


@compiles(PG_UUID, "sqlite")
def _uuid_as_text(_type: Any, _compiler: Any, **_kw: Any) -> str:
    """SQLite gives a column declared `UUID` NUMERIC affinity, so a random hex id made only of
    digits and one `e` would be stored as a REAL and read back as a float (a flaky harness, not a
    product path: PostgreSQL stores a real `uuid`). Declared as CHAR(32), it keeps TEXT affinity."""
    return "CHAR(32)"


@contextlib.contextmanager
def sqlite_world() -> Any:
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    for model in (ustore.Dataset, ustore.DatasetUploadSession, store.DatasetSourceIngestion):
        model.__table__.create(engine)
    w = World(engine)
    patches = [
        (store, "execute_tenant_scoped", passthrough),
        (ustore, "execute_tenant_scoped", passthrough),
        (store, "write_audit_event", w.audit),
        (ustore, "write_audit_event", w.audit),
        (store, "authorize_dataset_source_purpose", w.authorize),
        (ustore, "authorize_dataset_source_purpose", w.authorize),
        (service, "authorize_dataset_source_purpose", w.authorize),
        (service, "tenant_scoped_session_for", w.scoped),
        (routes, "tenant_scoped_session_for", w.scoped),
        (service, "resolve_secret_ref", w.resolve),
    ]
    saved = [(module, name, getattr(module, name)) for module, name, _ in patches]
    for module, name, value in patches:
        setattr(module, name, value)
    try:
        yield w
    finally:
        for module, name, value in saved:
            setattr(module, name, value)
        engine.dispose()


def snapshot_record(**kw: Any) -> store.SnapshotRecord:
    args: dict[str, Any] = {
        "document": {"objects": [["k", "v", 1, "e"]], "content_type": "application/jsonl"},
        "sha256": "a" * 64,
        "object_count": 1,
        "source_bytes": 1,
        "captured_at": NOW,
        "content_type": "application/jsonl",
        "encoding": "utf-8",
        "initial_position": [0, 0],
    }
    args.update(kw)
    return store.SnapshotRecord(**args)


def part_d() -> None:
    with sqlite_world() as w:
        cid = w.connect()
        ids = None
        with w.scoped(None, w.ctx) as session:
            row = store.create_ingestion(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=cid,
                purpose="training",
                dataset_name="ds",
                idempotency_key="k-1",
                request_sha256="f" * 64,
                snapshot=snapshot_record(),
                part_size_bytes=PART,
                now=NOW,
                actor=ACTOR,
            )
            ids = (PROJECT, cid, row.id)
            check(
                "D-CREATE",
                "a capturing row with the snapshot, planned session and a fresh watermark",
                (
                    row.status,
                    row.source_type,
                    row.snapshot_sha256,
                    row.snapshot_object_count,
                    row.extract_upload_id,
                    row.watermark_json,
                    row.expires_at,
                    row.created_by,
                )
                == (
                    "capturing",
                    "s3",
                    "a" * 64,
                    1,
                    None,
                    {"position": [0, 0], "skip": 0, "parts": [], "bytes_written": 0, "done": False},
                    NOW + timedelta(hours=24),
                    "user-ml",
                ),
            )
            check(
                "D-CREATE",
                "the planned key is the upload-session key shape from ids only",
                store.extract_object_key(row)
                == f"tenants/{ORG}/projects/{PROJECT}/uploads/{row.extract_session_id}/source",
            )
        event = w.audit.events[-1]
        check(
            "D-CREATE",
            "one content-free create event",
            w.audit.actions() == ["dataset_source_ingestion.create"]
            and event["details"]
            == {
                "project_id": str(PROJECT),
                "dataset_source_connection_id": str(cid),
                "purpose": "training",
                "snapshot_sha256": "a" * 64,
                "object_count": 1,
            }
            and event["resource_type"] == "dataset_source_ingestion"
            and event["actor_id"] == "user-ml"
            and event["request_id"] == "req-1"
            and event["organization_id"] == ORG,
        )
        with w.scoped(None, w.ctx) as session:
            check(
                "D-KEY",
                "a replay finds the row",
                store.find_ingestion_by_key(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    idempotency_key="k-1",
                    request_sha256="f" * 64,
                ).id
                == ids[2],
            )
            check(
                "D-KEY",
                "another request under the key is idempotency_key_reused",
                code_of(
                    lambda: store.find_ingestion_by_key(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=cid,
                        idempotency_key="k-1",
                        request_sha256="e" * 64,
                    )
                )
                == "idempotency_key_reused",
            )
            check(
                "D-KEY",
                "an unknown key is None",
                store.find_ingestion_by_key(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    idempotency_key="k-2",
                    request_sha256="f" * 64,
                )
                is None,
            )
            check(
                "D-KEY",
                "the key is matched exactly (another case is another key)",
                store.find_ingestion_by_key(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    idempotency_key="K-1",
                    request_sha256="f" * 64,
                )
                is None,
            )
            check(
                "D-KEY",
                "the fingerprint is matched exactly (an upper-case copy is another request)",
                code_of(
                    lambda: store.find_ingestion_by_key(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=cid,
                        idempotency_key="k-1",
                        request_sha256="F" * 64,
                    )
                )
                == "idempotency_key_reused",
            )
            check(
                "D-KEY",
                "the key is scoped to the connection",
                store.find_ingestion_by_key(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=w.connect(),
                    idempotency_key="k-1",
                    request_sha256="e" * 64,
                )
                is None,
            )
            check(
                "D-KEY",
                "and to the project",
                store.find_ingestion_by_key(
                    session,
                    w.ctx,
                    project_id=OTHER_PROJECT,
                    connection_id=cid,
                    idempotency_key="k-1",
                    request_sha256="e" * 64,
                )
                is None,
            )
        for bad in ("", "has space", "x" * 129, None, "é"):
            with w.scoped(None, w.ctx) as session:
                check(
                    "D-KEY",
                    f"key {bad!r} is idempotency_key_invalid",
                    code_of(
                        lambda bad=bad, session=session: store.create_ingestion(
                            session,
                            w.ctx,
                            project_id=PROJECT,
                            connection_id=cid,
                            purpose="training",
                            dataset_name="ds",
                            idempotency_key=bad,
                            request_sha256="f" * 64,
                            snapshot=snapshot_record(),
                            part_size_bytes=PART,
                            now=NOW,
                            actor=ACTOR,
                        )
                    )
                    == "idempotency_key_invalid",
                )
        with w.scoped(None, w.ctx) as session:
            check(
                "D-KEY",
                "128 characters of the allowed set are a valid key",
                store.create_ingestion(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    purpose="training",
                    dataset_name="ds",
                    idempotency_key="A-z.0_:" + "x" * 121,
                    request_sha256="f" * 64,
                    snapshot=snapshot_record(),
                    part_size_bytes=PART,
                    now=NOW,
                    actor=ACTOR,
                )
                is not None,
            )
        got = None
        try:
            with w.scoped(None, w.ctx) as session:
                store.create_ingestion(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    purpose="training",
                    dataset_name="ds",
                    idempotency_key="k-1",
                    request_sha256="f" * 64,
                    snapshot=snapshot_record(),
                    part_size_bytes=PART,
                    now=NOW,
                    actor=ACTOR,
                )
        except store.IngestionStoreError as exc:
            got = exc.code
        check(
            "D-KEY",
            "a duplicate insert of the key is idempotency_key_conflict",
            got == "idempotency_key_conflict",
        )
        for label, purpose, project in (
            ("an ungranted purpose", "validation", PROJECT),
            ("another project", "training", OTHER_PROJECT),
        ):
            before = len(w.rows())
            with w.scoped(None, w.ctx) as session:
                outcome = code_of(
                    lambda purpose=purpose, project=project, session=session: (
                        store.create_ingestion(
                            session,
                            w.ctx,
                            project_id=project,
                            connection_id=cid,
                            purpose=purpose,
                            dataset_name="ds",
                            idempotency_key="k-9",
                            request_sha256="f" * 64,
                            snapshot=snapshot_record(),
                            part_size_bytes=PART,
                            now=NOW,
                            actor=ACTOR,
                        )
                    )
                )
            check(
                "D-GRANT",
                f"{label} is refused by FTF-0500 and writes nothing ({outcome})",
                outcome is not None
                and outcome.startswith(
                    ("DatasetSourceAuthorizationError", "DatasetSourceConnectionNotFoundError")
                )
                and len(w.rows()) == before,
            )

        project_id, connection_id, ingestion_id = ids
        lookup = {
            "project_id": project_id,
            "connection_id": connection_id,
            "ingestion_id": ingestion_id,
        }
        with w.scoped(None, w.ctx) as session:
            check(
                "D-READ",
                "get finds the row",
                store.get_ingestion(session, w.ctx, include_held_out=False, **lookup).id
                == ingestion_id,
            )
            for label, change in (
                ("another project", {"project_id": OTHER_PROJECT}),
                ("another connection", {"connection_id": uuid.uuid4()}),
                ("another id", {"ingestion_id": uuid.uuid4()}),
            ):
                check(
                    "D-READ",
                    f"{label} is not_found",
                    code_of(
                        lambda change=change, session=session: store.get_ingestion(
                            session, w.ctx, include_held_out=True, **{**lookup, **change}
                        )
                    )
                    == "not_found",
                )
            listed = store.list_ingestions(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=cid,
                include_held_out=False,
                limit=200,
            )
            check(
                "D-READ",
                "list returns the connection's rows",
                len(listed) == 2 and all(r.dataset_source_connection_id == cid for r in listed),
            )
            check(
                "D-READ",
                "list is bounded",
                len(
                    store.list_ingestions(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=cid,
                        include_held_out=False,
                        limit=1,
                    )
                )
                == 1,
            )
            for limit in (0, 201, True, "5"):
                check(
                    "D-READ",
                    f"limit {limit!r} is invalid_limit",
                    code_of(
                        lambda limit=limit, session=session: store.list_ingestions(
                            session,
                            w.ctx,
                            project_id=PROJECT,
                            connection_id=cid,
                            include_held_out=False,
                            limit=limit,
                        )
                    )
                    == "invalid_limit",
                )
            check(
                "D-READ",
                "list is scoped to the project",
                store.list_ingestions(
                    session,
                    w.ctx,
                    project_id=OTHER_PROJECT,
                    connection_id=cid,
                    include_held_out=True,
                    limit=10,
                )
                == [],
            )
            held = store.create_ingestion(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=cid,
                purpose="held_out_evaluation",
                dataset_name="sealed",
                idempotency_key="k-held",
                request_sha256="f" * 64,
                snapshot=snapshot_record(),
                part_size_bytes=PART,
                now=NOW + timedelta(seconds=1),
                actor=ACTOR,
            )
            held_id = held.id
        with w.scoped(None, w.ctx) as session:
            check(
                "D-HELD",
                "a held-out ingestion is not_found without permission",
                code_of(
                    lambda: store.get_ingestion(
                        session,
                        w.ctx,
                        include_held_out=False,
                        project_id=PROJECT,
                        connection_id=cid,
                        ingestion_id=held_id,
                    )
                )
                == "not_found",
            )
            check(
                "D-HELD",
                "and visible with it",
                store.get_ingestion(
                    session,
                    w.ctx,
                    include_held_out=True,
                    project_id=PROJECT,
                    connection_id=cid,
                    ingestion_id=held_id,
                ).id
                == held_id,
            )
            check(
                "D-HELD",
                "the list hides it without permission",
                held_id
                not in [
                    r.id
                    for r in store.list_ingestions(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=cid,
                        include_held_out=False,
                        limit=10,
                    )
                ],
            )
            check(
                "D-HELD",
                "and lists it (newest first) with permission",
                store.list_ingestions(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=cid,
                    include_held_out=True,
                    limit=10,
                )[0].id
                == held_id,
            )
            check(
                "D-HELD",
                "a claim on it is not_found without permission",
                code_of(
                    lambda: store.claim_step(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=cid,
                        ingestion_id=held_id,
                        include_held_out=False,
                        now=NOW,
                        actor=ACTOR,
                    )
                )
                == "not_found",
            )

        def claim(now: datetime = NOW) -> tuple[Any, Any]:
            with w.scoped(None, w.ctx) as session:
                row, token = store.claim_step(
                    session, w.ctx, include_held_out=True, now=now, actor=ACTOR, **lookup
                )
                return (row.status, row.failure_code, row.lease_expires_at), token

        (status, _code, lease), token = claim()
        check(
            "D-LEASE",
            "a claim takes a 5 minute lease",
            status == "capturing"
            and token is not None
            and store._aware(lease) == NOW + timedelta(minutes=5),
        )
        check(
            "D-LEASE",
            "a second claim inside the lease is ingestion_in_progress",
            code_of(lambda: claim(NOW + timedelta(minutes=4, seconds=59)))
            == "ingestion_in_progress",
        )
        (_s, _c, _l), token2 = claim(NOW + timedelta(minutes=5))
        check(
            "D-LEASE",
            "an expired lease can be claimed again with a new token",
            token2 is not None and token2 != token,
        )
        with w.scoped(None, w.ctx) as session:
            check(
                "D-FENCE",
                "the old token's commit is lease_lost",
                code_of(
                    lambda: store.commit_progress(
                        session,
                        w.ctx,
                        row_ids=ids,
                        token=token,
                        watermark={},
                        upload_id="u",
                        now=NOW,
                    )
                )
                == "lease_lost",
            )
        with w.scoped(None, w.ctx) as session:
            store.commit_progress(
                session,
                w.ctx,
                row_ids=ids,
                token=token2,
                watermark={
                    "position": [0, 9],
                    "skip": 1,
                    "parts": [[1, PART, "e"]],
                    "bytes_written": PART,
                    "done": False,
                },
                upload_id="up-9",
                now=NOW + timedelta(minutes=6),
            )
        row = next(r for r in w.rows() if r.id == ingestion_id)
        check(
            "D-FENCE",
            "a fenced commit stores the watermark and upload id and renews the lease",
            (
                row.watermark_json["position"],
                row.extract_upload_id,
                row.status,
                row.last_error,
                store._aware(row.lease_expires_at),
            )
            == ([0, 9], "up-9", "capturing", None, NOW + timedelta(minutes=11)),
        )
        with w.scoped(None, w.ctx) as session:
            blocked = store.record_outcome(
                session,
                w.ctx,
                row_ids=ids,
                token=token2,
                code="source_unavailable",
                transient=True,
                now=NOW + timedelta(minutes=7),
                actor=ACTOR,
            )
            check(
                "D-OUTCOME",
                "a transient outcome is blocked with last_error and no lease",
                (
                    blocked.status,
                    blocked.last_error,
                    blocked.failure_code,
                    blocked.lease_token,
                    blocked.lease_expires_at,
                )
                == ("blocked", "source_unavailable", None, None, None),
            )
        check(
            "D-OUTCOME",
            "with a content-free block event",
            w.audit.events[-1]["action"] == "dataset_source_ingestion.block"
            and w.audit.events[-1]["details"] == {"code": "source_unavailable"},
        )
        with w.scoped(None, w.ctx) as session:
            check(
                "D-FENCE",
                "a released lease fences everything",
                code_of(lambda: store.release(session, w.ctx, row_ids=ids, token=token2, now=NOW))
                == "lease_lost",
            )
        (status, _c, _l), token3 = claim(NOW + timedelta(minutes=8))
        check(
            "D-LEASE",
            "a blocked row is claimable again (no wait: its lease was released)",
            status == "blocked" and token3 is not None,
        )
        with w.scoped(None, w.ctx) as session:
            released = store.release(
                session, w.ctx, row_ids=ids, token=token3, now=NOW + timedelta(minutes=9)
            )
            check(
                "D-RELEASE",
                "release drops the lease and keeps progress",
                (released.lease_token, released.lease_expires_at, released.status)
                == (None, None, "blocked"),
            )
        (_s, _c, _l), token4 = claim(NOW + timedelta(minutes=10))
        with w.scoped(None, w.ctx) as session:
            failed = store.record_outcome(
                session,
                w.ctx,
                row_ids=ids,
                token=token4,
                code="source_changed",
                transient=False,
                now=NOW + timedelta(minutes=11),
                actor=ACTOR,
            )
            check(
                "D-OUTCOME",
                "a verdict is failed with failure_code and clears last_error",
                (failed.status, failed.failure_code, failed.last_error, failed.lease_token)
                == ("failed", "source_changed", None, None),
            )
        check(
            "D-OUTCOME",
            "with a fail event",
            w.audit.events[-1]["action"] == "dataset_source_ingestion.fail",
        )
        (status, code, _l), token5 = claim(NOW + timedelta(hours=1))
        check(
            "D-FINAL",
            "a failed row is returned without a lease",
            (status, code, token5) == ("failed", "source_changed", None),
        )
        with w.scoped(None, w.ctx) as session:
            check(
                "D-FENCE",
                "a final row cannot be written even with a matching token",
                code_of(
                    lambda: store.commit_progress(
                        session,
                        w.ctx,
                        row_ids=ids,
                        token=token4,
                        watermark={},
                        upload_id="u",
                        now=NOW,
                    )
                )
                == "lease_lost",
            )

        def fresh(name: str, at: datetime = NOW) -> tuple[uuid.UUID, uuid.UUID]:
            c = w.connect()
            with w.scoped(None, w.ctx) as session:
                r = store.create_ingestion(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=c,
                    purpose="training",
                    dataset_name=name,
                    idempotency_key=f"k-{name}",
                    request_sha256="f" * 64,
                    snapshot=snapshot_record(),
                    part_size_bytes=PART,
                    now=at,
                    actor=ACTOR,
                )
                return c, r.id

        c, rid = fresh("expiring")
        with w.scoped(None, w.ctx) as session:
            row, token = store.claim_step(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=c,
                ingestion_id=rid,
                include_held_out=True,
                now=NOW + timedelta(hours=23, minutes=59),
                actor=ACTOR,
            )
            check("D-EXPIRY", "inside 24 h the claim succeeds", token is not None)
        c, rid = fresh("expired")
        with w.scoped(None, w.ctx) as session:
            row, token = store.claim_step(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=c,
                ingestion_id=rid,
                include_held_out=True,
                now=NOW + timedelta(hours=24),
                actor=ACTOR,
            )
            check(
                "D-EXPIRY",
                "at 24 h the claim fails it as ingestion_expired",
                (token, row.status, row.failure_code) == (None, "failed", "ingestion_expired"),
            )
        check(
            "D-EXPIRY",
            "with a fail event naming the code",
            w.audit.events[-1]["action"] == "dataset_source_ingestion.fail"
            and w.audit.events[-1]["details"] == {"code": "ingestion_expired"},
        )
        for label, change in (
            ("revoked", {"connection_status": "revoked"}),
            ("narrowed", {"allowed_purposes_json": ["validation"]}),
        ):
            c, rid = fresh(label)
            for key, value in change.items():
                setattr(w.connections[c], key, value)
            with w.scoped(None, w.ctx) as session:
                row, token = store.claim_step(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=c,
                    ingestion_id=rid,
                    include_held_out=True,
                    now=NOW,
                    actor=ACTOR,
                )
                check(
                    "D-REVOKE",
                    f"a {label} grant fails the claim as source_revoked",
                    (token, row.status, row.failure_code, row.lease_token)
                    == (None, "failed", "source_revoked", None),
                )
        c, rid = fresh("leased")
        with w.scoped(None, w.ctx) as session:
            store.claim_step(
                session,
                w.ctx,
                project_id=PROJECT,
                connection_id=c,
                ingestion_id=rid,
                include_held_out=True,
                now=NOW,
                actor=ACTOR,
            )
        w.connections[c].connection_status = "revoked"
        with w.scoped(None, w.ctx) as session:
            check(
                "D-LEASE",
                "a live lease wins over a later revocation check (the running step re-checks at completion)",
                code_of(
                    lambda: store.claim_step(
                        session,
                        w.ctx,
                        project_id=PROJECT,
                        connection_id=c,
                        ingestion_id=rid,
                        include_held_out=True,
                        now=NOW + timedelta(minutes=1),
                        actor=ACTOR,
                    )
                )
                == "ingestion_in_progress",
            )
    check(
        "D-AWARE",
        "naive datetimes read back are UTC",
        store._aware(datetime(2026, 1, 1)) == datetime(2026, 1, 1, tzinfo=UTC)
        and store._aware(NOW) is NOW,
    )


def shards() -> tuple[bytes, bytes, bytes]:
    a = b"".join(
        json.dumps(
            {"conversation": [{"role": "human", "content": f"a {i}"}], "pad": "x" * 100}
        ).encode()
        + b"\n"
        for i in range(40_000)
    )
    b = b"\n".join(
        json.dumps({"conversation": [{"role": "human", "content": f"b {i}"}]}).encode()
        for i in range(80_000)
    )
    c = b'{"conversation": [{"role": "human", "content": "c"}]}\n'
    return a, b, c


def part_v() -> None:
    a, b, c = shards()
    expected = a + b + b"\n" + c
    with sqlite_world() as w:
        w.source.put("teams/a/1.jsonl", a)
        w.source.put("teams/a/2.jsonl", b)
        w.source.put("teams/a/3.jsonl", c)
        w.source.put("teams/ab/x.jsonl", b"{}\n")
        cid = w.connect()
        view, created = w.start(cid)
        check(
            "V-START",
            f"start stores a capturing ingestion ({view['status']})",
            created
            and view["status"] == "capturing"
            and view["snapshot_object_count"] == 3
            and view["snapshot_source_bytes"] == len(a) + len(b) + len(c),
        )
        check(
            "V-START",
            "the view shows the declared type, encoding and part size and no progress",
            (
                view["extract_content_type"],
                view["extract_encoding"],
                view["part_size_bytes"],
                view["parts_stored"],
                view["extract_bytes_written"],
                view["dataset_id"],
                view["content_sha256"],
                view["completed_at"],
            )
            == ("application/jsonl", "utf-8", PART, 0, 0, None, None, None),
        )
        check(
            "V-START",
            "the view carries exactly the documented fields",
            set(view)
            == {
                "id",
                "project_id",
                "dataset_source_connection_id",
                "source_type",
                "purpose",
                "dataset_name",
                "status",
                "failure_code",
                "last_error",
                "snapshot_sha256",
                "snapshot_object_count",
                "snapshot_source_bytes",
                "captured_at",
                "extract_content_type",
                "extract_encoding",
                "part_size_bytes",
                "parts_stored",
                "extract_bytes_written",
                "stalled_steps",
                # FTF-H012-P4: back-off, cancel and de-duplication.
                "not_before",
                "cancel_requested",
                "duplicates_dropped",
                "content_sha256",
                "dataset_id",
                "dataset_version",
                "created_at",
                "expires_at",
                "completed_at",
            },
        )
        check(
            "V-START",
            "ids and times are strings",
            view["project_id"] == str(PROJECT)
            and view["dataset_source_connection_id"] == str(cid)
            and view["created_at"].startswith("2026-12-02T10:00")
            and view["expires_at"].startswith("2026-12-03T10:00"),
        )
        requests = len(w.source.requests)
        again, created = w.start(cid)
        check(
            "V-REPLAY",
            "a replay returns the same ingestion and reads nothing",
            (again["id"], created, len(w.source.requests)) == (view["id"], False, requests),
        )
        check(
            "V-REPLAY",
            "another request under the key is idempotency_key_reused",
            code_of(lambda: w.start(cid, name="other")) == "idempotency_key_reused",
        )
        check(
            "V-REPLAY",
            "another encoding is another request",
            code_of(lambda: w.start(cid, encoding="utf-16-le")) == "idempotency_key_reused",
        )
        check(
            "V-REPLAY",
            "another purpose is another request",
            code_of(lambda: w.start(cid, purpose="held_out_evaluation"))
            == "idempotency_key_reused",
        )
        views = w.run_to_end(cid, view["id"])
        statuses = [v["status"] for v in views]
        check(
            "V-RUN",
            f"one part per step, then completed ({statuses})",
            statuses[-1] == "completed"
            and [v["parts_stored"] for v in views[:-1]] == list(range(1, len(views)))
            and len(views) == -(-len(expected) // PART),
        )
        final = views[-1]
        check(
            "V-RUN",
            "the content sha256 is the sha256 of exactly the shards",
            final["content_sha256"] == hashlib.sha256(expected).hexdigest()
            and final["extract_bytes_written"] == len(expected),
        )
        rows = w.rows()
        row = next(r for r in rows if str(r.id) == view["id"])
        key = store.extract_object_key(row)
        check(
            "V-RUN",
            "the Factory object at the planned key is byte-for-byte the extract",
            w.storage.objects.get(key) == expected and not w.storage.uploads,
        )
        with Session(w.engine) as session:
            dataset = session.get(ustore.Dataset, row.dataset_id)
            upload = session.get(ustore.DatasetUploadSession, row.upload_session_id)
            check(
                "V-RUN",
                "the dataset version is verified with the extract's sha, size, purpose and name",
                (
                    dataset.verified_sha256,
                    dataset.verified_size_bytes,
                    dataset.purpose,
                    dataset.name,
                    dataset.version,
                    final["dataset_id"],
                    final["dataset_version"],
                )
                == (
                    final["content_sha256"],
                    len(expected),
                    "training",
                    "ds",
                    1,
                    str(dataset.id),
                    1,
                ),
            )
            check(
                "V-RUN",
                "its upload session is the planned one, on the s3 connection, at the planned key",
                (
                    upload.id,
                    upload.object_key,
                    upload.dataset_source_connection_id,
                    upload.status,
                    upload.verified_content_type,
                    upload.declared_encoding,
                    store._aware(upload.expires_at),
                )
                == (
                    row.extract_session_id,
                    key,
                    cid,
                    "verified",
                    "application/jsonl",
                    "utf-8",
                    store._aware(row.expires_at),
                ),
            )
        actions = w.audit.actions()
        check(
            "V-RUN",
            f"audit: create, then the dataset, then complete ({actions})",
            actions[0] == "dataset_source_ingestion.create"
            and actions[-2:] == ["dataset.create", "dataset_source_ingestion.complete"],
        )
        check(
            "V-RUN",
            "the complete event is content-free",
            w.audit.events[-1]["details"]
            == {
                "dataset_id": final["dataset_id"],
                "content_sha256": final["content_sha256"],
                "size_bytes": len(expected),
            },
        )
        check(
            "V-RUN",
            "running a completed ingestion changes nothing and reads nothing",
            w.run(cid, view["id"]) == final,
        )
        check(
            "V-RUN",
            "every source read was a pinned version of the grant's prefix",
            all(
                "teams/a/" in unquote(url) and "teams/ab" not in unquote(url)
                for url, _h in w.source.requests
            ),
        )

        # Crash between a part upload and its commit: the part is re-uploaded, never duplicated.
        cid2 = w.connect()
        second, _ = w.start(cid2, "key-crash", name="crash")
        w.run(cid2, second["id"])
        saved_commit = store.commit_progress
        state = {"n": 0}

        def crashing(*args: Any, **kwargs: Any) -> None:
            state["n"] += 1
            raise WorkerDied("worker died")

        store.commit_progress = crashing
        try:
            crashed = code_of(lambda: w.run(cid2, second["id"]))
        finally:
            store.commit_progress = saved_commit
        check(
            "V-CRASH",
            "a process death after uploading part 2 propagates (the lease is left to expire)",
            crashed == "WorkerDied: worker died" and state["n"] == 1,
        )
        check(
            "V-CRASH",
            "storage holds two parts while the watermark names one",
            len(next(iter(w.storage.uploads.values()))["parts"]) == 2
            and next(r for r in w.rows() if str(r.id) == second["id"]).watermark_json[
                "bytes_written"
            ]
            == PART,
        )
        check(
            "V-CRASH",
            "inside the lease the next step is ingestion_in_progress",
            code_of(lambda: w.run(cid2, second["id"])) == "ingestion_in_progress",
        )
        w.clock[0] = NOW + timedelta(minutes=6)
        views = w.run_to_end(cid2, second["id"])
        check(
            "V-CRASH",
            f"after the lease the ingestion resumes and completes with exactly the bytes ({views[-1]['status']})",
            views[-1]["status"] == "completed"
            and views[-1]["content_sha256"] == final["content_sha256"],
        )
        check(
            "V-CRASH",
            "the second dataset of the same content is its own version of its own name",
            views[-1]["dataset_version"] == 1,
        )

        # A lost multipart upload restarts from the first byte; foreign parts restart too.
        for label, breaker in (
            ("lost", lambda: w.storage.uploads.clear()),
            (
                "foreign parts",
                lambda: next(iter(w.storage.uploads.values()))["parts"].update(
                    {1: (b"x" * PART, "bad")}
                ),
            ),
        ):
            w.clock[0] = NOW + timedelta(minutes=10)
            cid3 = w.connect()
            third, _ = w.start(cid3, f"key-{label.replace(' ', '-')}", name=f"lost-{label}")
            w.run(cid3, third["id"])
            w.run(cid3, third["id"])
            breaker()
            restarted = w.run(cid3, third["id"])
            check(
                "V-LOST",
                f"{label}: the next step restarts the extract under a new upload ({restarted['parts_stored']})",
                restarted["parts_stored"] == 1
                and restarted["status"] == "capturing"
                and len(w.storage.uploads) == 1,
            )
            views = w.run_to_end(cid3, third["id"])
            check(
                "V-LOST",
                f"{label}: the restarted extract is exactly the source",
                views[-1]["status"] == "completed"
                and views[-1]["content_sha256"] == final["content_sha256"],
            )
        check("V-LOST", "the foreign upload was aborted", "abort" in w.storage.calls)

        # Crash after completing the multipart upload, before the database: finalize again.
        small = FakeS3()
        w.source = small
        small.put("teams/a/1.jsonl", c)
        cid4 = w.connect()
        fourth, _ = w.start(cid4, "key-done", name="done")
        saved_complete = store.complete_ingestion
        store.complete_ingestion = lambda *a, **k: (_ for _ in ()).throw(WorkerDied("db gone"))
        try:
            check(
                "V-DONE",
                "a process death after the upload completed propagates",
                code_of(lambda: w.run(cid4, fourth["id"])) == "WorkerDied: db gone",
            )
        finally:
            store.complete_ingestion = saved_complete
        w.clock[0] = NOW + timedelta(minutes=30)
        done = w.run(cid4, fourth["id"])
        # An ordinary unexpected exception mid-step is recorded, never left leased without a code.
        cid5 = w.connect()
        fifth, _ = w.start(cid5, "key-internal", name="internal")
        saved_commit = store.commit_progress
        store.commit_progress = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("bug sovra-secret-detail")
        )
        logged: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                logged.append(record.getMessage())

        capture = _Capture()
        service_log = logging.getLogger(service.__name__)
        service_log.addHandler(capture)
        try:
            hurt = w.run(cid5, fifth["id"])
        finally:
            store.commit_progress = saved_commit
            service_log.removeHandler(capture)
        check(
            "V-INTERNAL",
            f"only the exception type is logged, never its text ({logged})",
            any("RuntimeError" in line for line in logged)
            and not any("sovra-secret-detail" in line for line in logged),
        )
        check(
            "V-INTERNAL",
            f"an unexpected exception is blocked / internal_error with the lease released ({hurt['status']}, {hurt['last_error']})",
            (hurt["status"], hurt["last_error"]) == ("blocked", "internal_error")
            and next(r for r in w.rows() if str(r.id) == fifth["id"]).lease_token is None,
        )
        check(
            "V-INTERNAL",
            "and the next step resumes to completion",
            w.run_to_end(cid5, fifth["id"])[-1]["status"] == "completed",
        )
        check(
            "V-DONE",
            "the next step finds the completed upload (404) and finishes from the stored object",
            done["status"] == "completed"
            and done["content_sha256"] == hashlib.sha256(c).hexdigest(),
        )

        def single(
            data: bytes, key: str = "teams/a/1.jsonl", **start_kw: Any
        ) -> tuple[uuid.UUID, dict[str, Any]]:
            w.source = FakeS3()
            w.source.put(key, data)
            connection = w.connect()
            started, _ = w.start(
                connection,
                f"k-{uuid.uuid4().hex[:8]}",
                name=f"n-{uuid.uuid4().hex[:6]}",
                **start_kw,
            )
            return connection, started

        cid5, fifth = single(b"name,value\nCANARY,1\n")
        refused = w.run(cid5, fifth["id"])
        check(
            "V-REJECT",
            f"a .jsonl key holding CSV fails content_type_mismatch ({refused['failure_code']})",
            (refused["status"], refused["failure_code"], refused["dataset_id"])
            == ("failed", "content_type_mismatch", None),
        )
        fifth_key = store.extract_object_key(next(r for r in w.rows() if str(r.id) == fifth["id"]))
        check(
            "V-REJECT",
            "the refused object and upload are gone",
            fifth_key not in w.storage.objects and not w.storage.uploads,
        )
        check(
            "V-REJECT",
            "the run event is a fail event with the code",
            w.audit.events[-1]["action"] == "dataset_source_ingestion.fail"
            and w.audit.events[-1]["details"] == {"code": "content_type_mismatch"},
        )

        cid6, sixth = single(c)
        w.source.drop("teams/a/1.jsonl", next(iter(w.source.versions["teams/a/1.jsonl"]))["id"])
        drifted = w.run(cid6, sixth["id"])
        check(
            "V-DRIFT",
            "a deleted pinned version fails source_changed",
            (drifted["status"], drifted["failure_code"]) == ("failed", "source_changed"),
        )
        check("V-DRIFT", "the partial upload was aborted", not w.storage.uploads)

        cid7, seventh = single(c)
        blocked = w.run(cid7, seventh["id"], stream_error=OSError("reset"))
        check(
            "V-BLOCK",
            "a source outage is blocked/source_unavailable, resumable",
            (blocked["status"], blocked["last_error"], blocked["failure_code"])
            == ("blocked", "source_unavailable", None),
        )
        check("V-BLOCK", "a blocked step keeps its upload", len(w.storage.uploads) == 1)
        creates = w.storage.calls.count("create")
        check(
            "V-BLOCK",
            "running again completes",
            w.run(cid7, seventh["id"])["status"] == "completed",
        )
        check(
            "V-BLOCK",
            "the upload of the blocked step was reused, not orphaned",
            not w.storage.uploads and w.storage.calls.count("create") == creates,
        )

        cid8, eighth = single(c)
        w.storage.fail["upload_part"] = S3Error(500, "InternalError", "")
        blocked = w.run(cid8, eighth["id"])
        check(
            "V-BLOCK",
            "a storage outage is blocked/storage_unavailable",
            (blocked["status"], blocked["last_error"]) == ("blocked", "storage_unavailable"),
        )
        w.storage.fail["upload_part"] = OSError("down")
        check(
            "V-BLOCK",
            "an unreachable store is storage_unavailable too",
            w.run(cid8, eighth["id"])["last_error"] == "storage_unavailable",
        )
        del w.storage.fail["upload_part"]
        for name, exc in (
            ("list_parts", S3Error(500, "x", "")),
            ("list_parts", OSError("x")),
            ("create", S3Error(500, "x", "")),
            ("complete", S3Error(500, "x", "")),
            ("complete", OSError("x")),
            ("stream", S3Error(500, "x", "")),
            ("stream", OSError("x")),
        ):
            if name == "list_parts":
                # list_parts is asked only once an upload holds a committed part.
                cid9, ninth = single(b"{}\n" * (PART // 3 + 10))
                w.run(cid9, ninth["id"])
            else:
                cid9, ninth = single(c)
            w.storage.fail[name] = exc
            view9 = w.run(cid9, ninth["id"])
            del w.storage.fail[name]
            check(
                "V-STORAGE",
                f"{name} failing with {type(exc).__name__} is blocked/storage_unavailable ({view9['status']} {view9['last_error']})",
                (view9["status"], view9["last_error"]) == ("blocked", "storage_unavailable"),
            )
            check(
                "V-STORAGE",
                f"after {name} recovers the ingestion completes",
                w.run_to_end(cid9, ninth["id"])[-1]["status"] == "completed",
            )
        cid10, tenth = single(c)
        w.storage.fail["stream"] = S3Error(404, "NoSuchKey", "")
        lost = w.run(cid10, tenth["id"])
        del w.storage.fail["stream"]
        check(
            "V-STORAGE",
            "a completed object that vanished before hashing is failed/extract_lost",
            (lost["status"], lost["failure_code"]) == ("failed", "extract_lost"),
        )
        cid11, eleventh = single(c)
        w.storage.fail["abort"] = OSError("down")
        w.source.drop("teams/a/1.jsonl", next(iter(w.source.versions["teams/a/1.jsonl"]))["id"])
        failed = w.run(cid11, eleventh["id"])
        del w.storage.fail["abort"]
        check(
            "V-CLEANUP",
            "a verdict is recorded even when cleanup storage is down",
            (failed["status"], failed["failure_code"]) == ("failed", "source_changed"),
        )

        cid12, twelfth = single(c)
        w.connections[cid12].connection_status = "revoked"
        revoked = w.run(cid12, twelfth["id"])
        check(
            "V-REVOKE",
            "a revoked grant fails the next step",
            (revoked["status"], revoked["failure_code"]) == ("failed", "source_revoked"),
        )
        cid13, thirteenth = single(c)
        saved_verified = ustore.authorize_dataset_source_purpose
        calls = {"n": 0}

        def revoke_at_completion(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            raise crud.DatasetSourceAuthorizationError("revoked")

        ustore.authorize_dataset_source_purpose = revoke_at_completion
        try:
            late = w.run(cid13, thirteenth["id"])
        finally:
            ustore.authorize_dataset_source_purpose = saved_verified
        check(
            "V-REVOKE",
            "a grant revoked during the step fails at completion; no dataset, object removed",
            (late["status"], late["failure_code"], late["dataset_id"], calls["n"])
            == ("failed", "source_revoked", None, 1)
            and not w.storage.objects.get(
                store.extract_object_key(next(r for r in w.rows() if str(r.id) == thirteenth["id"]))
            ),
        )
        cid14, fourteenth = single(c)
        saved_complete = store.complete_ingestion
        store.complete_ingestion = lambda *a, **k: (_ for _ in ()).throw(
            ustore.DatasetVersionConflictError("x")
        )
        try:
            conflict = w.run(cid14, fourteenth["id"])
        finally:
            store.complete_ingestion = saved_complete
        check(
            "V-CONFLICT",
            "a concurrent version of the name is blocked/dataset_version_conflict",
            (conflict["status"], conflict["last_error"]) == ("blocked", "dataset_version_conflict"),
        )
        cid15, fifteenth = single(c)
        w.clock[0] = w.clock[0] + timedelta(hours=25)
        expired = w.run(cid15, fifteenth["id"])
        check(
            "V-EXPIRE",
            "an ingestion past 24 h fails ingestion_expired",
            (expired["status"], expired["failure_code"]) == ("failed", "ingestion_expired"),
        )
        w.clock[0] = NOW + timedelta(hours=1)
        for exc, code in (
            (service.UploadExpired(), "ingestion_expired"),
            (service.UploadIncomplete((1,)), "extract_lost"),
        ):
            cid16, sixteenth = single(c)
            saved_verify = service.verify_and_complete
            service.verify_and_complete = lambda *a, exc=exc, **k: (_ for _ in ()).throw(exc)
            try:
                outcome = w.run(cid16, sixteenth["id"])
            finally:
                service.verify_and_complete = saved_verify
            check(
                "V-VERIFY",
                f"{type(exc).__name__} from the finalize check fails {code}",
                (outcome["status"], outcome["failure_code"]) == ("failed", code),
            )
        cid17, seventeenth = single(c)
        saved_digest = service._stored_digest
        service._stored_digest = lambda runtime, key, verifier: (len(c) + 1, "0" * 64)
        try:
            mismatch = w.run(cid17, seventeenth["id"])
        finally:
            service._stored_digest = saved_digest
        check(
            "V-VERIFY",
            "a stored size other than the bytes written fails extract_mismatch",
            (mismatch["status"], mismatch["failure_code"]) == ("failed", "extract_mismatch"),
        )
        cid18, eighteenth = single(c)
        with Session(w.engine) as session:
            r = session.get(store.DatasetSourceIngestion, uuid.UUID(eighteenth["id"]))
            r.watermark_json = {
                "position": [0, 0],
                "skip": 0,
                "parts": [[1, 5, "e"]],
                "bytes_written": 5,
                "done": True,
            }
            session.commit()
        check(
            "V-WM",
            "a finished watermark without an upload id fails watermark_invalid",
            w.run(cid18, eighteenth["id"])["failure_code"] == "watermark_invalid",
        )

        csv_conn, csv_view = single(b"a,b\n1,2\n", "teams/a/x.csv", encoding="windows-1256")
        check(
            "V-CSV",
            "a single CSV object keeps the requested encoding",
            csv_view["extract_encoding"] == "windows-1256"
            and csv_view["extract_content_type"] == "text/csv",
        )
        done = w.run(csv_conn, csv_view["id"])
        check("V-CSV", "and completes as text/csv", done["status"] == "completed")
        w.source = FakeS3()
        w.source.put("teams/a/x.jsonl", c)
        check(
            "V-ENC",
            "an encoding the type does not allow is encoding_not_allowed",
            code_of(lambda: w.start(w.connect(), "k-enc", encoding="latin-1"))
            == "encoding_not_allowed",
        )
        xlsx = FakeS3()
        xlsx.put("teams/a/x.xlsx", b"PK\x03\x04")
        w.source = xlsx
        check(
            "V-ENC",
            "a workbook takes only utf-8",
            code_of(lambda: w.start(w.connect(), "k-xlsx", encoding="utf-16-le"))
            == "encoding_not_allowed",
        )
        w.source = FakeS3()
        w.source.put("teams/a/x.jsonl", c)
        requests = len(w.source.requests)
        for source_type, code in (
            ("ftp", "connector_not_available"),
            ("upload", "not_an_ingestion_source"),
        ):
            check(
                "V-TYPE",
                f"a {source_type} connection is {code}",
                code_of(lambda source_type=source_type: w.start(w.connect(source_type), "k-type"))
                == code,
            )
        check("V-TYPE", "and no source was read", len(w.source.requests) == requests)
        check(
            "V-TYPE", "minio is an S3 connector", w.start(w.connect("minio"), "k-minio")[1] is True
        )
        for variant in ("S3", " s3", "Upload", "upload ", "Database", "database "):
            check(
                "V-TYPE",
                f"source type {variant!r} is matched exactly (connector_not_available)",
                code_of(lambda variant=variant: w.start(w.connect(variant), "k-variant"))
                == "connector_not_available",
            )
        for label, mutate, code in (
            (
                "no config ref",
                lambda c_: setattr(w.connections[c_], "connection_config_encrypted_ref", None),
                "source_config_invalid",
            ),
            (
                "no credential ref",
                lambda c_: setattr(w.connections[c_], "credential_secret_ref", None),
                "source_config_invalid",
            ),
            (
                "config not JSON",
                lambda c_: w.secrets.update(
                    {w.connections[c_].connection_config_encrypted_ref: "not json"}
                ),
                "source_config_invalid",
            ),
            (
                "secret backend down",
                lambda c_: w.secrets.update(
                    {w.connections[c_].credential_secret_ref: service.SecretBackendError("x")}
                ),
                "secret_manager_unavailable~",
            ),
            (
                "secret access denied",
                lambda c_: w.secrets.update(
                    {w.connections[c_].credential_secret_ref: service.SecretAccessDeniedError("x")}
                ),
                "secret_manager_unavailable~",
            ),
            (
                "secret missing",
                lambda c_: w.secrets.update(
                    {
                        w.connections[
                            c_
                        ].connection_config_encrypted_ref: service.SecretManagerError("x")
                    }
                ),
                "source_credential_unavailable",
            ),
            (
                "a config the grant parser refuses",
                lambda c_: w.secrets.update(
                    {
                        w.connections[c_].connection_config_encrypted_ref: json.dumps(
                            {**CONFIG, "prefix": "/"}
                        )
                    }
                ),
                "source_config_invalid",
            ),
        ):
            connection = w.connect()
            mutate(connection)
            check(
                "V-SECRET",
                f"{label}: {code}",
                code_of(lambda connection=connection: w.start(connection, "k-secret")) == code,
            )
        connection = w.connect()
        started, _ = w.start(connection, "k-secret-run", name="secret-run")
        w.secrets[w.connections[connection].credential_secret_ref] = service.SecretBackendError("x")
        outcome = w.run(connection, started["id"])
        check(
            "V-SECRET",
            "an unreachable secret manager during a step is blocked",
            (outcome["status"], outcome["last_error"]) == ("blocked", "secret_manager_unavailable"),
        )
        check(
            "V-GRANT",
            "an ungranted purpose is refused by FTF-0500",
            code_of(lambda: w.start(w.connect(purposes=("validation",)), "k-grant")).startswith(
                "DatasetSourceAuthorizationError"
            ),
        )
        check(
            "V-GRANT",
            "a connection of another project is not found",
            code_of(lambda: w.start(w.connect(project=OTHER_PROJECT), "k-proj")).startswith(
                "DatasetSourceConnectionNotFoundError"
            ),
        )

        # The create race: a concurrent create of the same key wins; this one replays it.
        connection = w.connect()
        winner, _ = w.start(connection, "k-race", name="race")
        saved_find, saved_create = store.find_ingestion_by_key, store.create_ingestion
        seen = {"finds": 0}

        def first_miss(*args: Any, **kwargs: Any) -> Any:
            seen["finds"] += 1
            return None if seen["finds"] == 1 else saved_find(*args, **kwargs)

        store.find_ingestion_by_key = first_miss
        store.create_ingestion = lambda *a, **k: (_ for _ in ()).throw(store.IngestionKeyConflict())
        try:
            replayed, created = w.start(connection, "k-race", name="race")
        finally:
            store.find_ingestion_by_key, store.create_ingestion = saved_find, saved_create
        check(
            "V-RACE",
            "a lost create race replays the winner",
            (replayed["id"], created) == (winner["id"], False),
        )
        store.find_ingestion_by_key = lambda *a, **k: None
        store.create_ingestion = lambda *a, **k: (_ for _ in ()).throw(store.IngestionKeyConflict())
        try:
            check(
                "V-RACE",
                "a conflict with no row to replay stays a conflict",
                code_of(lambda: w.start(connection, "k-race2")) == "idempotency_key_conflict",
            )
        finally:
            store.find_ingestion_by_key, store.create_ingestion = saved_find, saved_create
        check(
            "V-RACE",
            "other create refusals propagate",
            code_of(lambda: w.start(connection, "bad key")) == "idempotency_key_invalid",
        )

        # The runtime.
        env = {
            "SOVRA_UPLOAD_S3_ENDPOINT": "http://127.0.0.1:8333",
            "SOVRA_UPLOAD_S3_BUCKET": "b",
            "SOVRA_UPLOAD_S3_ACCESS_KEY": "a",
            "SOVRA_UPLOAD_S3_SECRET_KEY": "s",
            "SOVRA_OPENBAO_ADDR": "https://bao.internal",
            "SOVRA_OPENBAO_TOKEN": "t",
            service.PRIVATE_NETWORKS_ENV: "10.0.0.0/8",
        }
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            runtime = service.IngestionRuntime.from_env()
            check(
                "V-ENV",
                "the runtime reads upload storage, the secret manager and the private networks",
                (
                    runtime.storage.bucket,
                    runtime.secret_config.address,
                    [str(n) for n in runtime.private_networks],
                    runtime.boundary,
                    runtime.part_bytes,
                    runtime.max_parts_per_step,
                )
                == ("b", "https://bao.internal", ["10.0.0.0/8"], None, si.EXTRACT_PART_BYTES, 16),
            )
            check(
                "V-ENV",
                "its clock is UTC now",
                abs((runtime.clock() - datetime.now(UTC)).total_seconds()) < 60,
            )
            transport = runtime.transport(grant_for())
            check(
                "V-ENV",
                "its transport carries the grant policy with the networks and no boundary",
                transport.boundary is None
                and transport.policy.explicit_private_allowlist == runtime.private_networks
                and transport.policy.allowed_ports == frozenset({9443}),
            )
            for name in (
                "SOVRA_UPLOAD_S3_ENDPOINT",
                "SOVRA_UPLOAD_S3_BUCKET",
                "SOVRA_UPLOAD_S3_ACCESS_KEY",
                "SOVRA_UPLOAD_S3_SECRET_KEY",
            ):
                os.environ.pop(name)
            check(
                "V-ENV",
                "without upload storage there is no runtime",
                service.IngestionRuntime.from_env() is None,
            )
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    check("V-SIZE", "16 parts per step by default", service.MAX_PARTS_PER_STEP == 16)
    target = service._target(
        SimpleNamespace(key="k", content_type="text/csv", expires_at=NOW, encoding="windows-1256"),
        3,
        "a" * 64,
    )
    check(
        "V-TARGET",
        "the finalize target is the planned key with the stored size and sha",
        (
            target.object_key,
            target.declared_size_bytes,
            target.declared_sha256,
            target.declared_content_type,
            target.expires_at,
            target.declared_encoding,
        )
        == ("k", 3, "a" * 64, "text/csv", NOW, "windows-1256"),
    )
    check(
        "V-PARTS",
        "a malformed parts listing is a storage outage",
        code_of(
            lambda: service._held_parts([{"PartNumber": "x", "Size": "1", "ETag": "e"}])
        ).startswith("UploadStorageUnavailableError")
        and code_of(lambda: service._held_parts([{"Size": "1"}])).startswith(
            "UploadStorageUnavailableError"
        ),
    )
    check(
        "V-PARTS",
        "a parts listing is read as (number, size, unquoted etag)",
        service._held_parts([{"PartNumber": "2", "Size": "7", "ETag": '"e"'}]) == {(2, 7, "e")},
    )
    check(
        "V-FP",
        "the request fingerprint is the canonical sha256 of purpose, name and encoding",
        service._fingerprint("training", "ds", "utf-8")
        == hashlib.sha256(
            b'{"dataset_name":"ds","encoding":"utf-8","purpose":"training"}'
        ).hexdigest(),
    )


# ------------------------------------------------------------------------------------------------
# R: the routes
# ------------------------------------------------------------------------------------------------


def part_r() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    roles = {
        "user-ml": Role.ML_ENGINEER,
        "user-admin": Role.WORKSPACE_ADMIN,
        "user-org": Role.ORGANIZATION_ADMIN,
        "user-viewer": Role.VIEWER,
    }

    def resolver(request: Any) -> Any:
        subject = request.headers.get("x-test-principal")
        return (
            None
            if subject is None
            else AuthenticatedPrincipal(issuer="https://issuer.example", subject=subject)
        )

    def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Any:
        return roles.get(subject) if organization_id == ORG else None

    a, _b, c = shards()
    with sqlite_world() as w:
        runtime_box: dict[str, Any] = {"runtime": w.runtime(max_parts_per_step=4)}
        app = FastAPI()
        app.include_router(
            routes.build_dataset_source_ingestion_router(
                None,
                principal_resolver=resolver,
                role_lookup=lookup,
                runtime_factory=lambda: runtime_box["runtime"],
            )
        )
        client = TestClient(app)
        bodies: list[str] = []

        def call(
            method: str,
            path: str,
            body: Any = None,
            who: str = "user-admin",
            key: str | None = None,
            raw: bytes | None = None,
        ) -> tuple[int, Any]:
            headers = {"x-test-principal": who} if who else {}
            if key is not None:
                headers["Idempotency-Key"] = key
            with wire(w.source):
                response = client.request(
                    method,
                    path,
                    headers=headers,
                    content=raw
                    if raw is not None
                    else (json.dumps(body).encode() if body is not None else None),
                )
            bodies.append(response.text)
            try:
                return response.status_code, response.json()
            except ValueError:
                return response.status_code, response.text

        w.source.put("teams/a/1.jsonl", a)
        w.source.put("teams/a/2.jsonl", c)
        cid = w.connect()
        base = f"/api/v1/organizations/{ORG}/projects/{PROJECT}/dataset-sources/{cid}/ingestions"
        status, created = call(
            "POST", base, {"purpose": "training", "dataset_name": "routed"}, key="r-1"
        )
        check(
            "R-CREATE",
            f"create answers 201 capturing ({status})",
            status == 201
            and created["status"] == "capturing"
            and created["dataset_name"] == "routed"
            and created["extract_encoding"] == "utf-8",
        )
        status, again = call(
            "POST", base, {"purpose": "training", "dataset_name": "routed"}, key="r-1"
        )
        check(
            "R-CREATE",
            "a replay answers 200 with the same ingestion",
            status == 200 and again["id"] == created["id"],
        )
        cases = [
            (
                "no key",
                {"purpose": "training", "dataset_name": "x"},
                None,
                None,
                "user-admin",
                400,
                "idempotency_key_required",
            ),
            (
                "a reused key",
                {"purpose": "training", "dataset_name": "other"},
                "r-1",
                None,
                "user-admin",
                409,
                "idempotency_key_reused",
            ),
            (
                "an invalid key",
                {"purpose": "training", "dataset_name": "x"},
                "bad key",
                None,
                "user-admin",
                400,
                "idempotency_key_invalid",
            ),
            ("not JSON", None, "r-2", b"{", "user-admin", 400, "invalid_body"),
            ("not UTF-8", None, "r-2", b"\xff", "user-admin", 400, "invalid_body"),
            ("a list", None, "r-2", b"[]", "user-admin", 400, "invalid_body"),
            (
                "a missing name",
                {"purpose": "training"},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "an extra field",
                {"purpose": "training", "dataset_name": "x", "bucket": "b"},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "an unknown purpose",
                {"purpose": "everything", "dataset_name": "x"},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a trailing-space name",
                {"purpose": "training", "dataset_name": "x "},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "an empty name",
                {"purpose": "training", "dataset_name": ""},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a padded name",
                {"purpose": "training", "dataset_name": " x"},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a blank name",
                {"purpose": "training", "dataset_name": "  "},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a long name",
                {"purpose": "training", "dataset_name": "x" * 201},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a name not a string",
                {"purpose": "training", "dataset_name": 5},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "an encoding not a string",
                {"purpose": "training", "dataset_name": "x", "encoding": 8},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "a purpose not a string",
                {"purpose": ["training"], "dataset_name": "x"},
                "r-2",
                None,
                "user-admin",
                400,
                "invalid_body",
            ),
            (
                "an encoding JSONL may not take",
                {"purpose": "training", "dataset_name": "x", "encoding": "latin-1"},
                "r-3",
                None,
                "user-admin",
                422,
                "encoding_not_allowed",
            ),
            (
                "an ungranted purpose",
                {"purpose": "validation", "dataset_name": "x"},
                "r-4",
                None,
                "user-admin",
                403,
                "purpose_not_granted",
            ),
            (
                "held-out by ml_engineer",
                {"purpose": "held_out_evaluation", "dataset_name": "x"},
                "r-5",
                None,
                "user-ml",
                403,
                "purpose_forbidden",
            ),
            (
                "held-out with padding by ml_engineer",
                {"purpose": " held_out_evaluation", "dataset_name": "x"},
                "r-5",
                None,
                "user-ml",
                400,
                "invalid_body",
            ),
            (
                "a viewer",
                {"purpose": "training", "dataset_name": "x"},
                "r-6",
                None,
                "user-viewer",
                403,
                None,
            ),
            (
                "no principal",
                {"purpose": "training", "dataset_name": "x"},
                "r-6",
                None,
                "",
                401,
                None,
            ),
        ]
        before = len(w.rows())
        for label, body, key, raw, who, want, code in cases:
            status, answer = call("POST", base, body, who=who, key=key, raw=raw)
            check(
                "R-REFUSE",
                f"{label}: {want} {code} (got {status} {answer})",
                status == want and (code is None or answer == {"detail": code}),
            )
        status, answer = call("POST", base, raw=b"{" + b" " * (16 * 1024) + b"}", key="r-7")
        check(
            "R-REFUSE",
            f"a body over 16 KiB is 413 (got {status})",
            status == 413 and answer == {"detail": "request_too_large"},
        )
        status, answer = call(
            "POST",
            base,
            raw=json.dumps({"purpose": "training", "dataset_name": "y" * 100})
            .encode()
            .ljust(16 * 1024),
            key="r-7b",
        )
        check("R-REFUSE", f"a body of exactly 16 KiB is read (got {status})", status == 201)
        status, answer = call(
            "POST", base, {"purpose": "training", "dataset_name": "n" * 200}, key="r-7c"
        )
        check("R-REFUSE", f"a 200-character name is accepted (got {status})", status == 201)
        event = w.audit.events[-1]
        check(
            "R-AUDIT",
            "a route-created ingestion is audited as the user principal",
            (event["actor_type"], event["actor_id"], len(event["request_id"]))
            == ("user", "user-admin", 32),
        )
        check("R-REFUSE", "refusals stored nothing", len(w.rows()) == before + 2)
        status, answer = call(
            "POST",
            f"/api/v1/organizations/{ORG}/projects/{OTHER_PROJECT}/dataset-sources/{cid}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            key="r-8",
        )
        check(
            "R-SCOPE",
            "a connection of another project is 404",
            status == 404 and answer == {"detail": "not_found"},
        )
        status, answer = call(
            "POST",
            f"/api/v1/organizations/{ORG}/projects/{PROJECT}/dataset-sources/{uuid.uuid4()}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            key="r-8",
        )
        check(
            "R-SCOPE",
            "an unknown connection is 404",
            status == 404 and answer == {"detail": "not_found"},
        )
        status, answer = call(
            "POST",
            f"/api/v1/organizations/{uuid.uuid4()}/projects/{PROJECT}/dataset-sources/{cid}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            key="r-8",
        )
        check("R-SCOPE", "an organization without membership is 403", status == 403)
        for source_type, want, code in (
            ("ftp", 409, "connector_not_available"),
            ("upload", 409, "not_an_ingestion_source"),
        ):
            other = w.connect(source_type)
            status, answer = call(
                "POST",
                f"/api/v1/organizations/{ORG}/projects/{PROJECT}/dataset-sources/{other}/ingestions",
                {"purpose": "training", "dataset_name": "x"},
                key="r-9",
            )
            check(
                "R-TYPE",
                f"{source_type}: {want} {code} (got {status} {answer})",
                status == want and answer == {"detail": code},
            )
        unversioned = w.connect(prefix="flat/")
        w.source.versioned = False
        w.source.put("flat/a.jsonl", c)
        w.source.versioned = True
        status, answer = call(
            "POST",
            f"/api/v1/organizations/{ORG}/projects/{PROJECT}/dataset-sources/{unversioned}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            key="r-10",
        )
        check(
            "R-VERDICT",
            f"a source verdict is 422 with its code (got {status} {answer})",
            status == 422 and answer == {"detail": "versioning_disabled"},
        )
        down = w.connect()
        w.secrets[w.connections[down].credential_secret_ref] = service.SecretBackendError("x")
        status, answer = call(
            "POST",
            f"/api/v1/organizations/{ORG}/projects/{PROJECT}/dataset-sources/{down}/ingestions",
            {"purpose": "training", "dataset_name": "x"},
            key="r-11",
        )
        check(
            "R-VERDICT",
            f"a transient condition is 503 with its code (got {status} {answer})",
            status == 503 and answer == {"detail": "secret_manager_unavailable"},
        )

        item = f"{base}/{created['id']}"
        status, one = call("GET", item)
        check(
            "R-READ",
            "get answers 200 with the ingestion",
            status == 200 and one["id"] == created["id"],
        )
        status, listed = call("GET", base)
        check(
            "R-READ",
            "list answers the items",
            status == 200 and {i["id"] for i in listed["items"]} >= {created["id"]},
        )
        status, listed = call("GET", base + "?limit=1")
        check("R-READ", "list honours limit", status == 200 and len(listed["items"]) == 1)
        status, answer = call("GET", base + "?limit=0")
        check(
            "R-READ",
            "a bad limit is 400 invalid_limit",
            status == 400 and answer == {"detail": "invalid_limit"},
        )
        status, answer = call("GET", f"{base}/{uuid.uuid4()}")
        check("R-READ", "an unknown id is 404", status == 404 and answer == {"detail": "not_found"})
        status, held = call(
            "POST", base, {"purpose": "held_out_evaluation", "dataset_name": "sealed"}, key="r-held"
        )
        check("R-HELD", "an admin starts a held-out ingestion", status == 201)
        status, answer = call("GET", f"{base}/{held['id']}", who="user-ml")
        check(
            "R-HELD",
            "ml_engineer reads it as 404",
            status == 404 and answer == {"detail": "not_found"},
        )
        status, answer = call("POST", f"{base}/{held['id']}/run", who="user-ml")
        check(
            "R-HELD",
            "ml_engineer cannot run it (404)",
            status == 404 and answer == {"detail": "not_found"},
        )
        status, listed = call("GET", base, who="user-ml")
        check(
            "R-HELD",
            "ml_engineer's list hides it",
            status == 200 and held["id"] not in {i["id"] for i in listed["items"]},
        )
        status, listed = call("GET", base, who="user-org")
        check(
            "R-HELD",
            "an organization admin's list shows it",
            status == 200 and held["id"] in {i["id"] for i in listed["items"]},
        )
        status, one = call("GET", f"{base}/{held['id']}", who="user-org")
        check("R-HELD", "an organization admin reads it", status == 200)

        statuses = []
        for _ in range(10):
            status, view = call("POST", f"{item}/run", who="user-ml")
            statuses.append((status, view["status"]))
            if view["status"] != "capturing":
                break
        check(
            "R-RUN",
            f"run advances to completed ({statuses})",
            statuses[-1] == (200, "completed")
            and view["content_sha256"] == hashlib.sha256(a + c).hexdigest(),
        )
        status, again = call("POST", f"{item}/run")
        check(
            "R-RUN",
            "running it again answers the same completed ingestion",
            status == 200 and again == view,
        )
        status, answer = call("POST", f"{base}/{uuid.uuid4()}/run")
        check(
            "R-RUN",
            "running an unknown id is 404",
            status == 404 and answer == {"detail": "not_found"},
        )
        status, other = call(
            "POST", base, {"purpose": "training", "dataset_name": "leased"}, key="r-lease"
        )
        with Session(w.engine) as session:
            row = session.get(store.DatasetSourceIngestion, uuid.UUID(other["id"]))
            row.lease_token, row.lease_expires_at = uuid.uuid4(), NOW + timedelta(minutes=5)
            session.commit()
        status, answer = call("POST", f"{base}/{other['id']}/run")
        check(
            "R-RUN",
            "a run inside another step's lease is 409 ingestion_in_progress",
            status == 409 and answer == {"detail": "ingestion_in_progress"},
        )
        saved = routes.run_ingestion_step
        routes.run_ingestion_step = lambda *a, **k: (_ for _ in ()).throw(
            store.IngestionStoreError("lease_lost")
        )
        try:
            status, answer = call("POST", f"{item}/run")
        finally:
            routes.run_ingestion_step = saved
        check(
            "R-RUN",
            "a lost lease is 409 lease_lost",
            status == 409 and answer == {"detail": "lease_lost"},
        )
        for label, fn_name, exc in (
            ("get", "get_ingestion", routes.TenantContextError("x")),
            ("list", "list_ingestions", routes.TenantContextError("x")),
            ("run", "run_ingestion_step", routes.TenantContextError("x")),
            ("create", "start_ingestion", routes.TenantContextError("x")),
            ("create", "start_ingestion", routes.ProjectNotFoundError("x")),
        ):
            module = routes if fn_name in ("run_ingestion_step", "start_ingestion") else store
            saved = getattr(module, fn_name)
            setattr(module, fn_name, lambda *a, exc=exc, **k: (_ for _ in ()).throw(exc))
            try:
                if label == "create":
                    status, answer = call(
                        "POST", base, {"purpose": "training", "dataset_name": "x"}, key="r-tc"
                    )
                elif label == "run":
                    status, answer = call("POST", f"{item}/run")
                elif label == "list":
                    status, answer = call("GET", base)
                else:
                    status, answer = call("GET", item)
            finally:
                setattr(module, fn_name, saved)
            check(
                "R-TENANT",
                f"{label}: {type(exc).__name__} is 404",
                status == 404 and answer == {"detail": "not_found"},
            )
        saved = routes.start_ingestion
        routes.start_ingestion = lambda *a, **k: (_ for _ in ()).throw(
            store.IngestionStoreError("some_new_refusal")
        )
        try:
            status, answer = call(
                "POST", base, {"purpose": "training", "dataset_name": "x"}, key="r-new"
            )
        finally:
            routes.start_ingestion = saved
        check(
            "R-MAP",
            "an unmapped refusal code is a 409 with its code",
            status == 409 and answer == {"detail": "some_new_refusal"},
        )
        check(
            "R-MAP",
            "the refusal table",
            routes._REFUSAL_STATUS
            == {
                "connector_not_available": 409,
                "not_an_ingestion_source": 409,
                "idempotency_key_reused": 409,
                "idempotency_key_conflict": 409,
                "ingestion_in_progress": 409,
                "ingestion_not_cancellable": 409,  # FTF-H012-P4
                "lease_lost": 409,
                "idempotency_key_invalid": 400,
                "invalid_limit": 400,
                "not_found": 404,
            },
        )
        runtime_box["runtime"] = None
        for method, path in (("POST", base), ("POST", f"{item}/run")):
            status, answer = call(
                method,
                path,
                {"purpose": "training", "dataset_name": "x"} if path == base else None,
                key="r-none",
            )
            check(
                "R-RUNTIME",
                f"{method} {path.rsplit('/', 1)[-1]} without storage is 503 storage_not_configured",
                status == 503 and answer == {"detail": "storage_not_configured"},
            )
        status, _ = call("GET", item)
        check("R-RUNTIME", "reads need no storage", status == 200)
    leaks = [
        b
        for b in bodies
        if any(
            n in b
            for n in (
                "corp-data",
                "teams/a",
                "AKIDEXAMPLE",
                "SECRETEXAMPLE",
                "s3.customer.example",
                ":9443",
                "tenants/",
                "openbao://",
                '"up-',
            )
        )
    ]
    check(
        "R-LEAK",
        f"no response carries a bucket, prefix, key, endpoint, storage key, secret ref or upload id ({leaks[:2]})",
        not leaks,
    )
    env = {
        "SOVRA_UPLOAD_S3_ENDPOINT": "http://127.0.0.1:8333",
        "SOVRA_UPLOAD_S3_BUCKET": "b",
        "SOVRA_UPLOAD_S3_ACCESS_KEY": "a",
        "SOVRA_UPLOAD_S3_SECRET_KEY": "s",
    }
    saved_env = {k: os.environ.get(k) for k in (*env, "SOVRA_OPENBAO_ADDR", "SOVRA_OPENBAO_TOKEN")}
    os.environ.update(env)
    os.environ.pop("SOVRA_OPENBAO_ADDR", None)
    try:
        check(
            "R-RUNTIME",
            "a missing secret manager is 503 storage_not_configured",
            code_of(routes._default_runtime_factory).startswith("HTTPException: 503"),
        )
        os.environ.update(
            {
                "SOVRA_OPENBAO_ADDR": "https://bao",
                "SOVRA_OPENBAO_TOKEN": "t",
                "SOVRA_UPLOAD_S3_ENDPOINT": "ftp://x",
            }
        )
        check(
            "R-RUNTIME",
            "a malformed storage endpoint is 503 storage_not_configured",
            code_of(routes._default_runtime_factory).startswith("HTTPException: 503"),
        )
        os.environ["SOVRA_UPLOAD_S3_ENDPOINT"] = "http://127.0.0.1:8333"
        check(
            "R-RUNTIME",
            "a configured environment builds the runtime",
            isinstance(routes._default_runtime_factory(), service.IngestionRuntime),
        )
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ------------------------------------------------------------------------------------------------
# M: migration 0050
# ------------------------------------------------------------------------------------------------

MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0050_dataset_source_ingestions.py"


def migration_findings(src: str) -> list[str]:
    findings = []
    if (
        'revision = "0050_dataset_source_ingestions"' not in src
        or 'down_revision = "0049_evaluation_case_artifacts"' not in src
    ):
        findings.append("chain")
    for statement in (
        "ALTER TABLE dataset_source_ingestions ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE dataset_source_ingestions FORCE ROW LEVEL SECURITY",
        "CREATE POLICY tenant_isolation ON dataset_source_ingestions FOR ALL",
    ):
        if statement not in src:
            findings.append(statement)
    if (
        "USING (organization_id = {_TENANT_SETTING})" not in src
        or "WITH CHECK (organization_id = {_TENANT_SETTING})" not in src
    ):
        findings.append("policy")
    if (
        re.search(r"GRANT[^\n]*DELETE", src)
        or 'GRANT SELECT, INSERT, UPDATE ON dataset_source_ingestions TO "{APP_ROLE_NAME}"'
        not in src
    ):
        findings.append("grant")
    if "IF OLD.status IN ('completed', 'failed') THEN" not in src:
        findings.append("final")
    progress = re.search(r"_PROGRESS = \((.*?)\)\n", src, re.S)
    allowed = {
        "status",
        "failure_code",
        "last_error",
        "extract_upload_id",
        "watermark_json",
        "lease_token",
        "lease_expires_at",
        "content_sha256",
        "upload_session_id",
        "dataset_id",
        "dataset_version",
        "completed_at",
        "updated_at",
    }
    if progress is None or set(re.findall(r'"([a-z0-9_]+)"', progress.group(1))) != allowed:
        findings.append("progress columns")
    for name in (
        "ck_dataset_source_ingestions_completed_complete",
        "ck_dataset_source_ingestions_failed_has_code",
        "ck_dataset_source_ingestions_blocked_has_error",
        "ck_dataset_source_ingestions_planned_session",
        "ck_dataset_source_ingestions_expiry_within_24h",
        "fk_dataset_source_ingestions_dataset_lineage",
        "fk_dataset_source_ingestions_org_project_connection",
        "fk_dataset_source_ingestions_org_upload_session",
        "uq_dataset_source_ingestions_connection_key",
        "uq_dataset_source_ingestions_extract_session_id",
    ):
        if f'name="{name}"' not in src:
            findings.append(name)
    if "expires_at <= created_at + interval '24 hours'" not in src:
        findings.append("expiry")
    if "part_size_bytes >= 5242880" not in src:
        findings.append("part size")
    if (
        'op.drop_table("dataset_source_ingestions")' not in src
        or "DROP POLICY IF EXISTS tenant_isolation ON dataset_source_ingestions" not in src
    ):
        findings.append("downgrade")
    return findings


def part_m() -> None:
    src = MIGRATION.read_text()
    check(
        "M-SHAPE",
        f"migration 0050 has its full shape ({migration_findings(src)})",
        migration_findings(src) == [],
    )
    faults = {
        "another parent": src.replace(
            'down_revision = "0049_evaluation_case_artifacts"',
            'down_revision = "0048_review_export_binding"',
        ),
        "no FORCE": src.replace(
            "ALTER TABLE dataset_source_ingestions FORCE ROW LEVEL SECURITY", "SELECT 1"
        ),
        "no ENABLE": src.replace(
            "ALTER TABLE dataset_source_ingestions ENABLE ROW LEVEL SECURITY", "SELECT 1"
        ),
        "allow-all policy": src.replace(
            "USING (organization_id = {_TENANT_SETTING})", "USING (true)"
        ),
        "DELETE granted": src.replace(
            "GRANT SELECT, INSERT, UPDATE ON", "GRANT SELECT, INSERT, UPDATE, DELETE ON"
        ),
        "a frozen column made progress": src.replace(
            '    "status",\n    "failure_code",',
            '    "status",\n    "snapshot_json",\n    "failure_code",',
        ),
        "final rows editable": src.replace(
            "IF OLD.status IN ('completed', 'failed') THEN", "IF false THEN"
        ),
        "no lineage FK": src.replace(
            'name="fk_dataset_source_ingestions_dataset_lineage"', 'name="x"'
        ),
        "no 24 h bound": src.replace("expires_at <= created_at + interval '24 hours'", "true"),
        "tiny parts": src.replace("part_size_bytes >= 5242880", "part_size_bytes >= 1"),
        "no downgrade drop": src.replace('op.drop_table("dataset_source_ingestions")', "pass"),
    }
    for label, mutated in faults.items():
        check(
            "M-FAULT",
            f"the shape rule catches: {label}",
            mutated != src and migration_findings(mutated) != [],
        )
    namespace: dict[str, Any] = {}
    executed: list[str] = []
    created_items: list[Any] = []

    def create_table(name: str, *items: Any, **_k: Any) -> None:
        executed.append(f"create {name}")
        created_items.extend(items)

    fake_op = SimpleNamespace(
        create_table=create_table,
        execute=lambda sql: executed.append(sql),
        drop_table=lambda name: executed.append(f"drop {name}"),
    )
    code = compile(src.replace("from alembic import op", ""), str(MIGRATION), "exec")
    namespace["op"] = fake_op
    exec(code, namespace)  # noqa: S102 - the repository's own migration file
    namespace["upgrade"]()
    check(
        "M-RUN",
        "upgrade creates the table, grants, enables/forces RLS, a policy and the trigger",
        executed[0] == "create dataset_source_ingestions"
        and len([e for e in executed if "TRIGGER" in e or "FUNCTION" in e]) == 2,
    )
    columns = {
        c.name: c
        for c in created_items
        if hasattr(c, "nullable") and hasattr(c, "name") and not hasattr(c, "sqltext")
    }
    check(
        "M-RUN",
        "required uuid columns are NOT NULL, optional ones nullable",
        all(
            columns[n].nullable is False
            for n in ("project_id", "dataset_source_connection_id", "extract_session_id")
        )
        and all(
            columns[n].nullable is True for n in ("lease_token", "upload_session_id", "dataset_id")
        ),
    )
    checks_sql = " ".join(str(c.sqltext) for c in created_items if hasattr(c, "sqltext"))
    check(
        "M-RUN",
        "the status / source type / purpose CHECKs list their values",
        "status IN ('capturing', 'blocked', 'completed', 'failed')" in checks_sql
        and "source_type IN ('s3', 'minio', 'database', 'api', 'agent_traces', 'production_conversations')"
        in checks_sql
        and "purpose IN ('training', 'validation', 'held_out_evaluation', 'candidate_development', 'baseline_only')"
        in checks_sql,
    )
    guard = namespace["_GUARD_FUNCTION"]
    check(
        "M-RUN",
        "the guard freezes every non-progress column",
        all(f"- '{c}'" in guard for c in namespace["_PROGRESS"]) and "IS DISTINCT FROM" in guard,
    )
    executed.clear()
    namespace["downgrade"]()
    check(
        "M-RUN",
        "downgrade drops the trigger, function, policy and table",
        executed[-1] == "drop dataset_source_ingestions"
        and any("DROP TRIGGER" in e for e in executed)
        and any("REVOKE ALL" in e for e in executed),
    )


# ------------------------------------------------------------------------------------------------
# C: the contract, the app wiring and the sweeper
# ------------------------------------------------------------------------------------------------


def part_c() -> None:
    contract = yaml.safe_load(
        (ROOT / "packages" / "contracts" / "openapi" / "05-interface.yaml").read_text()
    )
    base = "/api/v1/organizations/{organization_id}/projects/{project_id}/dataset-sources/{connection_id}/ingestions"
    expected = {
        base: {
            "post": {"201", "200", "400", "401", "403", "404", "409", "413", "422", "503"},
            "get": {"200", "400", "401", "403", "404"},
        },
        base + "/{ingestion_id}": {"get": {"200", "401", "403", "404"}},
        base + "/{ingestion_id}/run": {"post": {"200", "401", "403", "404", "409", "503"}},
    }
    for path, methods in expected.items():
        for method, codes in methods.items():
            declared = set(contract["paths"].get(path, {}).get(method, {}).get("responses", {}))
            check(
                "C-CONTRACT",
                f"{method.upper()} {path.rsplit('/', 1)[-1]} declares {sorted(codes)} (got {sorted(declared)})",
                declared == codes,
            )
    header = [
        p for p in contract["paths"][base]["post"]["parameters"] if p["name"] == "Idempotency-Key"
    ]
    check(
        "C-CONTRACT",
        "the create declares a required Idempotency-Key with the store's own pattern",
        header
        and header[0]["required"] is True
        and re.compile(header[0]["schema"]["pattern"]).fullmatch("A-z.0_:x")
        and not re.compile(header[0]["schema"]["pattern"]).fullmatch("bad key"),
    )
    schema = contract["components"]["schemas"]["DatasetSourceIngestion"]
    with sqlite_world() as w:
        w.source.put("teams/a/1.jsonl", b"{}\n")
        view, _ = w.start(w.connect())
    check(
        "C-CONTRACT",
        "the response schema names exactly the view's fields, all required, nothing else",
        set(schema["required"]) == set(view) == set(schema["properties"])
        and schema["additionalProperties"] is False,
    )
    request = contract["components"]["schemas"]["DatasetSourceIngestionCreateRequest"]
    check(
        "C-CONTRACT",
        "the request schema is exactly purpose, dataset_name and an optional encoding",
        set(request["properties"]) == {"purpose", "dataset_name", "encoding"}
        and request["required"] == ["purpose", "dataset_name"]
        and request["additionalProperties"] is False,
    )
    check(
        "C-CONTRACT",
        "the encodings are the upload encodings",
        request["properties"]["encoding"]["enum"] == list(service.encodings_for("text/csv")),
    )
    main_src = (ROOT / "apps" / "api" / "app" / "main.py").read_text()
    check(
        "C-WIRE",
        "create_app includes the ingestion router with the session factory, resolver and role lookup",
        "build_dataset_source_ingestion_router(\n            session_factory, principal_resolver=principal_resolver, role_lookup=role_lookup\n        )"
        in main_src,
    )
    env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:s3cr3t@db.internal:5432/sovra",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": "http://idp.internal.example",
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": "http://factory.internal.example/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.internal.example/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "http://idp.internal.example/token",
        "SOVRA_OIDC_JWKS_URI": "http://idp.internal.example/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "http://factory.internal.example",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": "not-a-real-signing-key",
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        from fastapi.testclient import TestClient

        import app.main as main_module

        client = TestClient(main_module.create_app())
        connection = f"/api/v1/organizations/{uuid.uuid4()}/projects/{uuid.uuid4()}/dataset-sources/{uuid.uuid4()}/ingestions"
        for method, path in (
            ("POST", connection),
            ("GET", connection),
            ("GET", f"{connection}/{uuid.uuid4()}"),
            ("POST", f"{connection}/{uuid.uuid4()}/run"),
        ):
            got = client.request(method, path).status_code
            check(
                "C-WIRE",
                f"{method} {path.rsplit('/', 1)[-1]} is mounted on the real app behind authentication (401, got {got})",
                got == 401,
            )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    from app.auth import tenant_isolation_query_guards as guards
    from app.datasets import upload_sweeper

    with sqlite_world() as w:
        planned_session = uuid.uuid4()
        session_id = uuid.uuid4()
        with Session(w.engine) as session:
            session.add(
                store.DatasetSourceIngestion(
                    id=uuid.uuid4(),
                    organization_id=ORG,
                    project_id=PROJECT,
                    dataset_source_connection_id=uuid.uuid4(),
                    source_type="s3",
                    purpose="training",
                    dataset_name="d",
                    idempotency_key="k",
                    request_sha256="f" * 64,
                    snapshot_json={},
                    snapshot_sha256="a" * 64,
                    snapshot_object_count=1,
                    snapshot_source_bytes=1,
                    captured_at=NOW,
                    extract_content_type="application/jsonl",
                    extract_encoding="utf-8",
                    part_size_bytes=PART,
                    extract_session_id=planned_session,
                    watermark_json={},
                    status="capturing",
                    created_by="x",
                    created_at=NOW,
                    expires_at=NOW + timedelta(hours=24),
                    updated_at=NOW,
                )
            )
            session.add(
                ustore.DatasetUploadSession(
                    id=session_id,
                    organization_id=ORG,
                    project_id=PROJECT,
                    dataset_source_connection_id=uuid.uuid4(),
                    purpose="training",
                    object_key="k",
                    declared_size_bytes=1,
                    max_bytes=1,
                    declared_sha256="a" * 64,
                    declared_content_type="application/jsonl",
                    status="open",
                    created_by="x",
                    created_at=NOW,
                    expires_at=NOW + timedelta(hours=2),
                    updated_at=NOW,
                )
            )
            session.commit()

        @contextlib.contextmanager
        def tenant_session(_factory: Any, organization_id: uuid.UUID) -> Any:
            assert organization_id == ORG
            with Session(w.engine) as session:
                yield session

        saved_guards = (guards.tenant_scoped_session, guards.execute_tenant_scoped)
        saved_create = upload_sweeper.__dict__.get("create_engine")
        import sqlalchemy

        saved_sa = sqlalchemy.create_engine
        guards.tenant_scoped_session, guards.execute_tenant_scoped = tenant_session, passthrough
        sqlalchemy.create_engine = lambda url: w.engine
        try:
            lookup, cleanup = upload_sweeper._database_expiry_lookup("sqlite://")
            found = lookup(ORG, session_id)
            planned = lookup(ORG, planned_session)
            unknown = lookup(ORG, uuid.uuid4())
        finally:
            guards.tenant_scoped_session, guards.execute_tenant_scoped = saved_guards
            sqlalchemy.create_engine = saved_sa
        del saved_create
        check(
            "C-SWEEP",
            "an upload session is dated by its own expiry",
            store._aware(found) == NOW + timedelta(hours=2),
        )
        check(
            "C-SWEEP",
            "a planned extract key is dated by its ingestion's expiry",
            store._aware(planned) == NOW + timedelta(hours=24),
        )
        check("C-SWEEP", "an unknown key stays undated", unknown is None)


def part_x() -> None:
    """Exact-match and fallback rules the parts above leave implicit."""
    for endpoint, want in (
        ("https://s3.customer.example:0", "source_config_invalid"),
        ("https://s3.customer.example:1", None),
        ("https://s3.customer.example", None),
    ):
        check(
            "X-PORT",
            f"endpoint {endpoint}: {want} (an explicit :0 is not the default port)",
            code_of(
                lambda endpoint=endpoint: s3.parse_s3_source_grant(
                    {**CONFIG, "endpoint": endpoint}, CREDENTIAL
                )
            )
            == want,
        )
    http_policy = s3.source_policy(
        s3.parse_s3_source_grant({**CONFIG, "endpoint": "http://minio.internal:9000"}, CREDENTIAL),
        (),
    )
    check(
        "X-POLICY",
        "an http grant allows only http on its own port, no redirects",
        (http_policy.allowed_schemes, http_policy.allowed_ports, http_policy.allow_redirects)
        == (frozenset({"http"}), frozenset({9000}), False),
    )
    check(
        "X-NETS",
        "a whitespace-only or empty list is no networks",
        service.parse_private_networks(" \t") == () and service.parse_private_networks("") == (),
    )
    for exc in (OSError("x"), TimeoutError("x"), S3Error(500, "x", "")):
        check(
            "X-STORAGE",
            f"_storage turns {type(exc).__name__} into a storage outage",
            str(
                code_of(lambda exc=exc: service._storage(lambda: (_ for _ in ()).throw(exc), "op"))
            ).startswith("UploadStorageUnavailableError"),
        )
    check(
        "X-STORAGE",
        "_storage returns the call's answer",
        service._storage(lambda: "ok", "op") == "ok",
    )

    def digest(document: Any) -> str:
        return hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    good = {"objects": [["k/a.jsonl", "v", 1, "e"]], "content_type": "application/jsonl"}
    check(
        "X-SNAP",
        "a self-consistent snapshot reloads with its digest",
        s3.snapshot_from_json(good, digest(good), "t").manifest_sha256 == digest(good),
    )
    check(
        "X-SNAP",
        "the digest is compared exactly (an upper-case copy is refused)",
        code_of(lambda: s3.snapshot_from_json(good, digest(good).upper(), "t"))
        == "snapshot_invalid",
    )
    for label, value in {
        "objects a number": {"objects": 5, "content_type": "application/jsonl"},
        "objects empty": {"objects": [], "content_type": "application/jsonl"},
        "type a number": {"objects": good["objects"], "content_type": 7},
        "key a number": {"objects": [[5, "v", 1, "e"]], "content_type": "application/jsonl"},
        "version blank": {"objects": [["k", "", 1, "e"]], "content_type": "application/jsonl"},
        "etag a number": {"objects": [["k", "v", 1, 9]], "content_type": "application/jsonl"},
    }.items():
        check(
            "X-SNAP",
            f"{label} (with a matching digest): snapshot_invalid",
            code_of(lambda value=value: s3.snapshot_from_json(value, digest(value), "t"))
            == "snapshot_invalid",
        )
    check(
        "X-ENDPOINT",
        "an endpoint path of '/ ' (hidden behind an empty query) is refused, not normalised",
        code_of(
            lambda: s3.parse_s3_source_grant(
                {**CONFIG, "endpoint": "https://s3.customer.example:9443/ ?"}, CREDENTIAL
            )
        )
        == "source_config_invalid",
    )
    with sqlite_world() as w:
        connection = w.connect()

        def odd_status(name: str, status: str) -> uuid.UUID:
            with w.scoped(None, w.ctx) as session:
                row = store.create_ingestion(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=connection,
                    purpose="training",
                    dataset_name=name,
                    idempotency_key=f"k-{name}",
                    request_sha256="f" * 64,
                    snapshot=snapshot_record(),
                    part_size_bytes=PART,
                    now=NOW,
                    actor=ACTOR,
                )
                row.status = status
                return row.id

        def claim(rid: uuid.UUID) -> Any:
            with w.scoped(None, w.ctx) as session:
                return store.claim_step(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=connection,
                    ingestion_id=rid,
                    include_held_out=True,
                    now=NOW,
                    actor=ACTOR,
                )

        rid = odd_status("odd-claim", "COMPLETED")
        check(
            "X-STATUS",
            "only the exact final statuses end a claim ('COMPLETED' is not 'completed')",
            claim(rid)[1] is not None,
        )
        locks: list[bool] = []

        def recording(session: Session, organization_id: uuid.UUID, statement: Any) -> Any:
            locks.append(statement._for_update_arg is not None)
            return passthrough(session, organization_id, statement)

        rid = odd_status("read-only", "capturing")
        store.execute_tenant_scoped = recording
        try:
            with w.scoped(None, w.ctx) as session:
                store.get_ingestion(
                    session,
                    w.ctx,
                    project_id=PROJECT,
                    connection_id=connection,
                    ingestion_id=rid,
                    include_held_out=True,
                )
            claim(rid)
        finally:
            store.execute_tenant_scoped = passthrough
        check(
            "X-LOCK",
            "a read takes no row lock; a claim locks the row it fences",
            locks[0] is False and locks[1] is True,
        )
        rid = odd_status("odd-fence", "capturing")
        _, token = claim(rid)
        with w.scoped(None, w.ctx) as session:
            session.get(store.DatasetSourceIngestion, rid).status = "Failed"
        with w.scoped(None, w.ctx) as session:
            check(
                "X-STATUS",
                "the lease fence matches final statuses exactly ('Failed' keeps the lease)",
                code_of(
                    lambda: store.release(
                        session, w.ctx, row_ids=(PROJECT, connection, rid), token=token, now=NOW
                    )
                )
                is None,
            )
    with sqlite_world() as w:
        w.source.put("teams/a/x.jsonl", b"{}\n")
        for variant in ("UTF-8", " utf-8"):
            check(
                "X-ENC",
                f"encoding {variant!r} is matched exactly",
                code_of(lambda variant=variant: w.start(w.connect(), "k-enc", encoding=variant))
                == "encoding_not_allowed",
            )


def _bound_runaways() -> None:
    """A mutant that turns a read/part loop into an endless one must die fast, not starve the
    machine: the proof runs in ~5 s, so 120 s of wall clock and 4 GiB of address space are far
    above its real needs and far below a CI runner's limits."""
    import resource
    import signal

    signal.alarm(120)
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = 4 * 1024**3
    if hard == resource.RLIM_INFINITY or hard > limit:
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))


def main() -> None:
    _bound_runaways()
    part_x()
    part_k()
    part_g()
    part_s()
    part_j()
    part_w()
    part_t()
    part_d()
    part_v()
    part_r()
    part_m()
    part_c()
    if FAILURES:
        print(f"FTF-H012-P1 task proof: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-H012-P1 task proof: all checks passed")


if __name__ == "__main__":
    main()
