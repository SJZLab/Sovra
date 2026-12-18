#!/usr/bin/env python3
"""FTF-0712-P3 (storage half) -- the checkpoint object store on private S3 storage.

`workers/training/checkpoint_object_store.py` implements FTF-0712's `ObjectStore` port on
`S3Client` under the FTF-0715 storage rules. The store here is an in-memory S3 stand-in that
enforces what the adapter relies on: an SSE-C object is served only to the same customer key, a
conditional write (`If-None-Match: *`) of an existing key answers 412 unless the stand-in is told to
ignore it, an absent key is a 404, and reads come in Range windows of at most `chunk_size` bytes.
The real SeaweedFS run is the publisher slice's integration proof (after FTF-0712-P2).

  KEYS       `checkpoint_prefix` builds `organizations/<org>/checkpoints/<job>/<gen>/<attempt>/
             step-<N>` and refuses anything that is not a UUID or a non-negative int; the store
             accepts only `<prefix>/manifest.json` and `<prefix>/shards/<name>` of ITS organization:
             another organization's key, one outside `checkpoints/`, a bad suffix or a traversal
             is `key_outside_tenant` before any request is sent
  SSEC       every HEAD, PUT and streamed read carries this store's customer key; an object
             written under another key cannot be read (`store_refused`)
  WRITEONCE  an existing key is never written (`object_exists`, no PUT sent); the PUT is
             conditional; a server that ignores the condition still never has a key written over
             (the HEAD), and one that answers 412 is `object_exists`
  READBACK   every write is read back: a truncated acknowledgement, a corrupted object of the same
             length and an object lost after the write are refused (`read_back_mismatch`,
             `object_missing`)
  BOUNDED    `get` refuses an object larger than `max_object_bytes` before reading it;
             `get_to_file` streams a 64 MiB object with a peak allocation under 4 MiB, keeps the
             file only when its size and sha256 are the expected ones, leaves no partial file,
             never writes over an existing destination, and refuses an object changed while read
  ERRORS     a 404 is None for `head` and `get`; a refusal is `store_refused`, an unreachable store
             `store_unreachable`, an unusable answer `store_answer_invalid`
  PROTOCOL   `atomic_checkpoints.publish_checkpoint` then `read_checkpoint` round-trip through the
             store; a truncated shard acknowledgement fails the publication
             (`checkpoint_upload_failed`) and no manifest is written

  CLIENT     the real `S3Client` (against a local HTTP endpoint that records headers) sends
             `If-None-Match: *` exactly when asked, the customer key on HEAD and on every Range
             window, and raises on a 412

  CONSTRUCT  the storage refuses a key that is not 32 bytes and a bucket that is not one, the store
             a non-UUID organization and a non-positive size, the client has a 60 s timeout, no
             repr shows the key; the cap is inclusive; `get` holds the object to HEAD's size;
             `get_to_file` stops a longer stream early, accepts an empty object and never writes
             over a partial file; a typed error raised while streaming keeps its code

Criterion ids FTF-0712-P3-CONSTRUCT, -KEYS, -SSEC, -WRITEONCE, -READBACK, -BOUNDED, -ERRORS,
-PROTOCOL, -CLIENT. Every fault (applied to a copy of the module, or to the client) must turn it
RED.
Run: uv run python3 tests/tasks/test_ftf_0712_p3.py
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import importlib.util
import io
import sys
import tempfile
import tracemalloc
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.training import atomic_checkpoints as ac  # noqa: E402

from app.services.storage_semantics_client import (  # noqa: E402
    S3Credentials,
    S3Endpoint,
    S3Error,
    S3ObjectChanged,
)

MODULE = ROOT / "workers" / "training" / "checkpoint_object_store.py"
FAILURES: list[str] = []
ORG = uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111")
OTHER_ORG = uuid.UUID("bbbbbbbb-2222-4222-8222-222222222222")
JOB = uuid.UUID("33333333-3333-4333-8333-333333333333")
ATTEMPT = uuid.UUID("44444444-4444-4444-8444-444444444444")
BUCKET = "sovra-checkpoints"
SIGNING_KEY = b"s" * 32
# Every scratch file of this proof lives under one directory, removed when the process exits.
SCRATCH = tempfile.TemporaryDirectory(prefix="ftf0712p3-")


def check(cid: str, description: str, condition: bool) -> None:
    if condition:
        print(f"ok   [{cid}] {description}")
    else:
        FAILURES.append(f"[{cid}] {description}")
        print(f"FAIL [{cid}] {description}")


def load(source: str | None = None) -> Any:
    """The module, or a copy of it with one change (a fault)."""
    path = MODULE
    if source is not None:
        path = Path(tempfile.mkdtemp(dir=SCRATCH.name)) / "checkpoint_object_store.py"
        path.write_text(source, encoding="utf-8")
    name = f"cos_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up while the class is built
    spec.loader.exec_module(module)
    return module


# -- the S3 stand-in -----------------------------------------------------------------------------


class FakeS3:
    """In-memory S3: SSE-C enforced, conditional writes, 404 for absent keys, windowed reads."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}
        self.calls: list[tuple[str, str, Mapping[str, str], dict[str, Any]]] = []
        self.ignore_condition = False
        self.truncate_put = False
        self.corrupt_put = False
        self.lose_after_put = False
        self.race_412 = False
        self.fail: dict[str, BaseException] = {}
        self.change_mid_read = False
        self.length_header: str | None = None
        self.largest_chunk = 0
        self.chunks_yielded = 0

    @staticmethod
    def customer_key(headers: Mapping[str, str] | None) -> str | None:
        headers = dict(headers or {})
        key = headers.get("x-amz-server-side-encryption-customer-key")
        if key is None:
            return None
        md5 = base64.b64encode(
            hashlib.md5(base64.b64decode(key), usedforsecurity=False).digest()
        ).decode()
        ok = (
            headers.get("x-amz-server-side-encryption-customer-algorithm") == "AES256"
            and headers.get("x-amz-server-side-encryption-customer-key-MD5") == md5
        )
        return key if ok else "malformed"

    def _check_key(self, bucket: str, key: str, headers: Mapping[str, str] | None) -> bytes:
        if (bucket, key) not in self.objects:
            raise S3Error(404, "NoSuchKey", "absent")
        body, sse = self.objects[(bucket, key)]
        if sse is not None and self.customer_key(headers) != sse:
            raise S3Error(400, "InvalidRequest", "SSE-C key required")
        return body

    def put_object(
        self,
        bucket: str,
        key: str,
        body: bytes,
        *,
        sse_c_headers: Mapping[str, str] | None = None,
        if_none_match: bool = False,
        **more: Any,
    ) -> dict[str, str]:
        self.calls.append(("PUT", key, dict(sse_c_headers or {}), {"if_none_match": if_none_match}))
        if "put" in self.fail:
            raise self.fail["put"]
        if self.race_412 or (
            if_none_match and not self.ignore_condition and (bucket, key) in self.objects
        ):
            raise S3Error(412, "PreconditionFailed", "exists")
        stored = bytes(body)
        if self.truncate_put:
            stored = stored[:-1]
        if self.corrupt_put and stored:
            stored = bytes([stored[0] ^ 1]) + stored[1:]
        if not self.lose_after_put:
            self.objects[(bucket, key)] = (stored, self.customer_key(sse_c_headers))
        return {"etag": "e", "version_id": "", "status": "200"}

    def head_object(
        self, bucket: str, key: str, *, sse_c_headers: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        self.calls.append(("HEAD", key, dict(sse_c_headers or {}), {}))
        if "head" in self.fail:
            raise self.fail["head"]
        body = self._check_key(bucket, key, sse_c_headers)
        return {"content-length": self.length_header or str(len(body))}

    def stream_object_windows(
        self,
        bucket: str,
        key: str,
        *,
        window_bytes: int = 8 << 20,
        chunk_size: int = 1 << 20,
        sse_c_headers: Mapping[str, str] | None = None,
    ) -> Iterator[bytes]:
        self.calls.append(("GET", key, dict(sse_c_headers or {}), {"chunk_size": chunk_size}))
        if "get" in self.fail:
            raise self.fail["get"]
        body = self._check_key(bucket, key, sse_c_headers)
        view = memoryview(body)
        for offset in range(0, len(body), chunk_size):
            if self.change_mid_read and offset > 0:
                raise S3ObjectChanged
            piece = bytes(view[offset : offset + chunk_size])
            self.largest_chunk = max(self.largest_chunk, len(piece))
            self.chunks_yielded += 1
            yield piece


def storage(module: Any, key: bytes = b"k" * 32) -> Any:
    return module.CheckpointStorage(
        endpoint=S3Endpoint("http", "localhost", 8333),
        credentials=S3Credentials("access", "s" * 8),
        bucket=BUCKET,
        sse_c_key=key,
    )


def store_of(module: Any, s3: FakeS3, **kwargs: Any) -> Any:
    return module.S3CheckpointStore(storage(module), ORG, client=s3, **kwargs)


def prefix_of(module: Any, org: uuid.UUID = ORG, step: int = 4) -> str:
    return str(module.checkpoint_prefix(org, JOB, 1, ATTEMPT, step))


def _code(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return str(getattr(exc, "code", type(exc).__name__))
    return None


# -- criteria ------------------------------------------------------------------------------------


def keys_problems(m: Any) -> list[str]:
    found: list[str] = []
    prefix = prefix_of(m)
    if prefix != f"organizations/{ORG}/checkpoints/{JOB}/1/{ATTEMPT}/step-4":
        found.append(f"the prefix is {prefix}")
    for label, args in (
        ("a string organization", (str(ORG), JOB, 1, ATTEMPT, 4)),
        ("a string job", (ORG, str(JOB), 1, ATTEMPT, 4)),
        ("a string attempt", (ORG, JOB, 1, str(ATTEMPT), 4)),
        ("a negative generation", (ORG, JOB, -1, ATTEMPT, 4)),
        ("a negative step", (ORG, JOB, 1, ATTEMPT, -1)),
        ("a boolean step", (ORG, JOB, 1, ATTEMPT, True)),
        ("a float generation", (ORG, JOB, 1.0, ATTEMPT, 4)),
    ):
        if _code(functools.partial(m.checkpoint_prefix, *args)) != "key_outside_tenant":
            found.append(f"checkpoint_prefix accepts {label}")
    s3 = FakeS3()
    store = store_of(m, s3)
    for label, key in (
        ("another organization's manifest", f"{prefix_of(m, OTHER_ORG)}/manifest.json"),
        ("a key outside checkpoints", f"organizations/{ORG}/adapter-packages/{JOB}/manifest.json"),
        ("a bad suffix", f"{prefix}/other.json"),
        ("a nested shard path", f"{prefix}/shards/a/b"),
        ("a traversal", f"{prefix}/shards/../manifest.json"),
        ("a prefix alone", prefix),
        (
            "an uppercase organization",
            f"{prefix}/manifest.json".replace(str(ORG), str(ORG).upper()),
        ),
        ("a non-string key", 7),
    ):
        for op, call in (
            ("head", lambda k=key: store.head(k)),
            ("get", lambda k=key: store.get(k)),
            ("put", lambda k=key: store.put(k, b"x")),
        ):
            if _code(call) != "key_outside_tenant":
                found.append(f"{op} accepts {label}")
    if s3.calls:
        found.append(f"a refused key still reached the store ({len(s3.calls)} calls)")
    if _code(lambda: store.put(f"{prefix}/manifest.json", b"x")) is not None:
        found.append("the store refuses its own manifest key")
    if _code(lambda: store.put(f"{prefix}/shards/adapter_model.safetensors", b"y")) is not None:
        found.append("the store refuses its own shard key")
    return found


def ssec_problems(m: Any) -> list[str]:
    found: list[str] = []
    s3 = FakeS3()
    store = store_of(m, s3)
    key = f"{prefix_of(m)}/shards/a.bin"
    store.put(key, b"payload")
    store.get(key)
    store.head(key)
    expected = storage(m).sse_c_headers()
    for method, _key, headers, _extra in s3.calls:
        if headers != expected:
            found.append(f"a {method} without this store's customer key")
    if s3.objects[(BUCKET, key)][1] is None:
        found.append("the object was stored without SSE-C")
    other = m.S3CheckpointStore(storage(m, b"o" * 32), ORG, client=s3)
    if _code(lambda: other.get(key)) != "store_refused":
        found.append("an object is readable with another customer key")
    return found


def writeonce_problems(m: Any) -> list[str]:
    found: list[str] = []
    s3 = FakeS3()
    store = store_of(m, s3)
    key = f"{prefix_of(m)}/manifest.json"
    store.put(key, b"first")
    puts = [c for c in s3.calls if c[0] == "PUT"]
    if not puts or puts[0][3].get("if_none_match") is not True:
        found.append("the PUT is not conditional (If-None-Match)")
    s3.calls.clear()
    if _code(lambda: store.put(key, b"second")) != "object_exists":
        found.append("an existing key is written again")
    if any(c[0] == "PUT" for c in s3.calls):
        found.append("a PUT was sent for an existing key")
    s3.ignore_condition = True
    store.put(f"{prefix_of(m)}/shards/s", b"one")
    if _code(lambda: store.put(f"{prefix_of(m)}/shards/s", b"two")) != "object_exists":
        found.append("a server ignoring the condition lets a key be written over")
    if s3.objects[(BUCKET, f"{prefix_of(m)}/shards/s")][0] != b"one":
        found.append("the first object was overwritten")
    raced = FakeS3()
    raced.race_412 = True
    if _code(lambda: store_of(m, raced).put(key, b"x")) != "object_exists":
        found.append("a 412 from the server is not object_exists")
    return found


def readback_problems(m: Any) -> list[str]:
    found: list[str] = []
    key = f"{prefix_of(m)}/shards/w"
    for label, knob, code in (
        ("a truncated acknowledgement", "truncate_put", "read_back_mismatch"),
        ("a corrupted object of the same length", "corrupt_put", "read_back_mismatch"),
        ("an object lost after the write", "lose_after_put", "object_missing"),
    ):
        s3 = FakeS3()
        setattr(s3, knob, True)
        got = _code(functools.partial(store_of(m, s3).put, key, b"checkpoint bytes"))
        if got != code:
            found.append(f"{label}: {got} (want {code})")
    s3 = FakeS3()
    store_of(m, s3).put(key, b"checkpoint bytes")
    if not any(c[0] == "GET" for c in s3.calls):
        found.append("the write is not read back")
    return found


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def bounded_problems(m: Any) -> list[str]:
    found: list[str] = []
    s3 = FakeS3()
    big = f"{prefix_of(m)}/shards/big"
    blob = hashlib.sha256(b"seed").digest() * (2 * 1024 * 1024)  # 64 MiB
    s3.objects[(BUCKET, big)] = (blob, FakeS3.customer_key(storage(m).sse_c_headers()))
    capped = store_of(m, s3, max_object_bytes=1 << 20)
    s3.calls.clear()
    if _code(lambda: capped.get(big)) != "object_too_large":
        found.append("get reads an object larger than its cap")
    if any(c[0] == "GET" for c in s3.calls):
        found.append("the oversized object was streamed before being refused")
    store = store_of(m, s3, chunk_bytes=1 << 20)
    work = Path(tempfile.mkdtemp(dir=SCRATCH.name))
    target = work / "big"
    digest = hashlib.sha256(blob).hexdigest()
    tracemalloc.start()
    try:
        error = _code(
            lambda: store.get_to_file(big, target, expected_size=len(blob), expected_sha256=digest)
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    if error is not None:
        found.append(f"get_to_file of a good object: {error}")
    if peak >= 4 << 20:
        found.append(f"get_to_file peaked at {peak} bytes for a 64 MiB object")
    if not target.is_file() or _file_sha256(target) != digest:
        found.append("the downloaded file is not the object")
    target.unlink(missing_ok=True)
    for label, kwargs, code in (
        (
            "a wrong size",
            {"expected_size": len(blob) - 1, "expected_sha256": digest},
            "download_size_mismatch",
        ),
        (
            "a larger size",
            {"expected_size": len(blob) + 1, "expected_sha256": digest},
            "download_size_mismatch",
        ),
        (
            "a wrong digest",
            {"expected_size": len(blob), "expected_sha256": "0" * 64},
            "download_digest_mismatch",
        ),
        (
            "a malformed digest",
            {"expected_size": len(blob), "expected_sha256": "x"},
            "download_expectation_invalid",
        ),
        (
            "a negative size",
            {"expected_size": -1, "expected_sha256": digest},
            "download_expectation_invalid",
        ),
    ):
        dest = work / f"t-{uuid.uuid4().hex}"
        got = _code(functools.partial(store.get_to_file, big, dest, **kwargs))
        if got != code:
            found.append(f"get_to_file with {label}: {got} (want {code})")
        if dest.exists() or dest.with_name(dest.name + ".partial").exists():
            found.append(f"get_to_file with {label} left a file behind")
    existing = work / "existing"
    existing.write_bytes(b"keep")
    got = _code(
        lambda: store.get_to_file(big, existing, expected_size=len(blob), expected_sha256=digest)
    )
    if got != "download_target_unavailable" or existing.read_bytes() != b"keep":
        found.append(f"get_to_file over an existing file: {got}")
    s3.change_mid_read = True
    dest = work / "changed"
    got = _code(
        lambda: store.get_to_file(big, dest, expected_size=len(blob), expected_sha256=digest)
    )
    if got != "object_changed_while_read" or dest.exists():
        found.append(f"an object changed while read: {got}")
    return found


def errors_problems(m: Any) -> list[str]:
    found: list[str] = []
    key = f"{prefix_of(m)}/manifest.json"
    s3 = FakeS3()
    store = store_of(m, s3)
    if store.head(key) is not None or store.get(key) is not None:
        found.append("an absent key is not None")
    for op, which, exc, code in (
        ("head", "head", S3Error(500, "InternalError", "x"), "store_refused"),
        ("head", "head", ConnectionRefusedError("x"), "store_unreachable"),
        ("put", "put", S3Error(500, "InternalError", "x"), "store_refused"),
        ("put", "put", ConnectionRefusedError("x"), "store_unreachable"),
        ("get", "get", S3Error(500, "InternalError", "x"), "store_refused"),
        ("get", "get", ConnectionRefusedError("x"), "store_unreachable"),
    ):
        failing = FakeS3()
        if op == "get":
            failing.objects[(BUCKET, key)] = (b"m", FakeS3.customer_key(storage(m).sse_c_headers()))
        failing.fail[which] = exc
        target = store_of(m, failing)
        call = {
            "head": lambda t=target: t.head(key),
            "put": lambda t=target: t.put(key, b"x"),
            "get": lambda t=target: t.get(key),
        }[op]
        got = _code(call)
        if got != code:
            found.append(f"{op} with {type(exc).__name__}: {got} (want {code})")
    odd = FakeS3()
    odd.objects[(BUCKET, key)] = (b"m", FakeS3.customer_key(storage(m).sse_c_headers()))
    odd.length_header = "-1"
    if _code(lambda: store_of(m, odd).head(key)) != "store_answer_invalid":
        found.append("an unusable content-length is accepted")
    if _code(lambda: store.put(key, "text")) != "object_invalid":
        found.append("a non-bytes object is accepted")
    if (
        _code(lambda: store_of(m, FakeS3(), max_object_bytes=2).put(key, b"xyz"))
        != "object_too_large"
    ):
        found.append("an object larger than the cap is written")
    if "sse_c_key" in repr(storage(m)) or "kkkk" in repr(storage(m)):
        found.append("the storage repr shows the key")
    return found


def protocol_problems(m: Any) -> list[str]:
    found: list[str] = []
    s3 = FakeS3()
    store = store_of(m, s3)
    prefix = prefix_of(m)
    shards = {"adapter_model.safetensors": b"A" * 1000, "optimizer.pt": b"B" * 500}
    published = ac.publish_checkpoint(
        store=store,
        prefix=prefix,
        run_id="run-1",
        step=4,
        epoch=2,
        shards=shards,
        signing_key=SIGNING_KEY,
    )
    read = ac.read_checkpoint(
        store=store, prefix=prefix, run_id="run-1", min_epoch=2, signing_key=SIGNING_KEY
    )
    if dict(read.shards) != shards or read.step != 4:
        found.append("the checkpoint does not round-trip through the store")
    manifest = s3.objects[(BUCKET, published.manifest_key)][0]
    if hashlib.sha256(manifest).hexdigest() != published.manifest_sha256:
        found.append("the stored manifest is not the published one")
    bad = FakeS3()
    bad.truncate_put = True
    try:
        ac.publish_checkpoint(
            store=store_of(m, bad), prefix=prefix_of(m, step=8), run_id="run-1", step=8, epoch=2,
            shards=shards, signing_key=SIGNING_KEY,
        )  # fmt: skip
        found.append("a truncated shard acknowledgement publishes")
    except ac.CheckpointPublishError as error:
        if error.code != "checkpoint_upload_failed":
            found.append(f"a truncated shard acknowledgement: {error.code}")
    if any(key.endswith("manifest.json") for _b, key in bad.objects):
        found.append("a manifest was written after a failed shard")
    try:
        ac.publish_checkpoint(
            store=store, prefix=prefix_of(m, OTHER_ORG), run_id="run-1", step=4, epoch=2,
            shards=shards, signing_key=SIGNING_KEY,
        )  # fmt: skip
        found.append("a publication under another organization's prefix succeeds")
    except ac.CheckpointPublishError:
        pass
    except m.CheckpointStoreError as error:
        if error.code != "key_outside_tenant":
            found.append(f"another organization's prefix: {error.code}")
    return found


class _Recorder:
    """A local HTTP endpoint that records each request's method and headers and answers like S3:
    PUT 200 (412 when asked), HEAD with a length, GET as 206 Range windows with an ETag."""

    def __init__(self, body: bytes) -> None:
        import http.server
        import threading

        recorder = self
        self.body = body
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.answer_412 = False

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return None

            def _record(self) -> None:
                recorder.requests.append(
                    (self.command, {k.lower(): v for k, v in self.headers.items()})
                )

            def do_PUT(self) -> None:  # noqa: N802
                self._record()
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(412 if recorder.answer_412 else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self) -> None:  # noqa: N802
                self._record()
                self.send_response(200)
                self.send_header("Content-Length", str(len(recorder.body)))
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                self._record()
                first, last = (int(x) for x in self.headers["range"].split("=")[1].split("-"))
                last = min(last, len(recorder.body) - 1)
                piece = recorder.body[first : last + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {first}-{last}/{len(recorder.body)}")
                self.send_header("ETag", '"e1"')
                self.send_header("Content-Length", str(len(piece)))
                self.end_headers()
                self.wfile.write(piece)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client(self, client_module: Any = None) -> Any:
        if client_module is None:
            import app.services.storage_semantics_client as shared

            client_module = shared
        S3Client = client_module.S3Client  # noqa: N806
        endpoint = S3Endpoint("http", "127.0.0.1", self.server.server_address[1])
        return S3Client(endpoint, S3Credentials("access", "s" * 8), boundary=None)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def client_problems(m: Any, client_module: Any = None) -> list[str]:
    """The real `S3Client`: the conditional write header, and the customer key on HEAD and on
    every Range window -- the additions this slice makes to it."""
    found: list[str] = []
    sse = storage(m).sse_c_headers()
    recorder = _Recorder(b"z" * 2500)
    try:
        s3 = recorder.client(client_module)
        s3.put_object(BUCKET, "k", b"x", sse_c_headers=sse, if_none_match=True)
        s3.put_object(BUCKET, "k2", b"x", sse_c_headers=sse)
        s3.head_object(BUCKET, "k", sse_c_headers=sse)
        body = b"".join(
            s3.stream_object_windows(
                BUCKET, "k", window_bytes=1000, chunk_size=100, sse_c_headers=sse
            )
        )
        recorder.answer_412 = True
        refused = _code(
            lambda: s3.put_object(BUCKET, "k", b"x", sse_c_headers=sse, if_none_match=True)
        )
    finally:
        recorder.close()
    puts = [h for method, h in recorder.requests if method == "PUT"]
    if len(puts) < 2 or puts[0].get("if-none-match") != "*" or "if-none-match" in puts[1]:
        found.append("the conditional write header is not sent exactly when asked")
    customer = "x-amz-server-side-encryption-customer-key"
    heads = [h for method, h in recorder.requests if method == "HEAD"]
    if not heads or heads[0].get(customer) != sse[customer]:
        found.append("HEAD does not carry the customer key")
    windows = [h for method, h in recorder.requests if method == "GET"]
    if len(windows) != 3 or any(h.get(customer) != sse[customer] for h in windows):
        found.append(f"a Range window without the customer key ({len(windows)} windows)")
    if body != b"z" * 2500:
        found.append("the windows do not reassemble the object")
    if refused is None:
        found.append("a 412 answer to a conditional write is not an error")
    return found


def construct_problems(m: Any) -> list[str]:
    """The storage, the store and their refusals at construction; the client they build."""
    found: list[str] = []

    def refused(label: str, fn: Callable[[], object]) -> None:
        try:
            fn()
        except ValueError:
            return
        found.append(f"{label} is accepted")

    refused("a 31-byte customer key", lambda: storage(m, b"k" * 31))
    refused("a text customer key", lambda: storage(m, "k" * 32))  # type: ignore[arg-type]
    for bucket in ("A_B", "x", 7):
        refused(
            f"the bucket {bucket!r}",
            functools.partial(
                m.CheckpointStorage,
                endpoint=S3Endpoint("http", "localhost", 8333),
                credentials=S3Credentials("access", "s" * 8),
                bucket=bucket,
                sse_c_key=b"k" * 32,
            ),
        )
    refused(
        "a text organization", lambda: m.S3CheckpointStore(storage(m), str(ORG), client=FakeS3())
    )
    for name in ("max_object_bytes", "chunk_bytes", "window_bytes"):
        refused(f"{name}=0", functools.partial(store_of, m, FakeS3(), **{name: 0}))
    client = storage(m).client()
    if type(client).__name__ != "S3Client" or getattr(client, "_timeout", None) != 60.0:
        found.append("the storage does not build its S3 client with a 60 s timeout")
    shown = repr(store_of(m, FakeS3()))
    if BUCKET not in shown or "k" * 8 in shown:
        found.append(f"the store's repr is {shown!r}")
    if BUCKET not in repr(storage(m)) or "k" * 8 in repr(storage(m)):
        found.append("the storage's repr shows the key or hides the bucket")
    # the cap is inclusive: an object of exactly the cap is written
    key = f"{prefix_of(m)}/shards/cap"
    if _code(lambda: store_of(m, FakeS3(), max_object_bytes=3).put(key, b"xyz")) is not None:
        found.append("an object of exactly the cap is refused")
    # `get` holds the object to the size HEAD announced, in both directions
    for label, header in (("longer", "3"), ("shorter", "99")):
        s3 = FakeS3()
        s3.objects[(BUCKET, key)] = (b"0123456789", FakeS3.customer_key(storage(m).sse_c_headers()))
        s3.length_header = header
        if _code(functools.partial(store_of(m, s3).get, key)) != "download_size_mismatch":
            found.append(f"get accepts an object {label} than HEAD announced")
    # `get` stops reading a stream longer than HEAD announced instead of buffering it all
    s3 = FakeS3()
    s3.objects[(BUCKET, key)] = (b"x" * 10_000, FakeS3.customer_key(storage(m).sse_c_headers()))
    s3.length_header = "150"
    s3.chunks_yielded = 0
    got = _code(functools.partial(store_of(m, s3, chunk_bytes=100, window_bytes=100).get, key))
    if got != "download_size_mismatch" or s3.chunks_yielded > 3:
        found.append(f"get reads a longer stream to its end ({got}, {s3.chunks_yielded} chunks)")
    # `get_to_file`: an empty object of expected size 0; a stream longer than expected stops early;
    # a partial file already there is never written over
    s3 = FakeS3()
    sse = FakeS3.customer_key(storage(m).sse_c_headers())
    s3.objects[(BUCKET, key)] = (b"", sse)
    work = Path(tempfile.mkdtemp(dir=SCRATCH.name))
    empty = hashlib.sha256(b"").hexdigest()
    if (
        _code(
            lambda: store_of(m, s3).get_to_file(
                key, work / "e", expected_size=0, expected_sha256=empty
            )
        )
        is not None
    ):  # noqa: E501
        found.append("an empty object of expected size 0 is refused")
    s3.objects[(BUCKET, key)] = (b"x" * 10_000, sse)
    s3.chunks_yielded = 0
    got = _code(
        lambda: store_of(m, s3, chunk_bytes=100).get_to_file(
            key, work / "long", expected_size=150, expected_sha256=empty
        )
    )
    if got != "download_size_mismatch" or s3.chunks_yielded > 3:
        found.append(f"a longer stream is read to its end ({got}, {s3.chunks_yielded} chunks)")
    (work / "busy.partial").write_bytes(b"other download")
    got = _code(
        lambda: store_of(m, s3).get_to_file(
            key, work / "busy", expected_size=1, expected_sha256=empty
        )
    )  # noqa: E501
    if (
        got != "download_target_unavailable"
        or (work / "busy.partial").read_bytes() != b"other download"
    ):  # noqa: E501
        found.append(f"a partial file already there: {got}")
    # a typed store error raised while streaming keeps its own code
    failing = FakeS3()
    failing.objects[(BUCKET, key)] = (b"m", sse)
    failing.fail["get"] = m.CheckpointStoreError("object_missing")
    if _code(lambda: store_of(m, failing).get(key)) != "object_missing":
        found.append("a typed error from the stream loses its code")
    return found


CRITERIA: tuple[tuple[str, Callable[[Any], list[str]]], ...] = (
    ("FTF-0712-P3-CONSTRUCT", construct_problems),
    ("FTF-0712-P3-KEYS", keys_problems),
    ("FTF-0712-P3-SSEC", ssec_problems),
    ("FTF-0712-P3-WRITEONCE", writeonce_problems),
    ("FTF-0712-P3-READBACK", readback_problems),
    ("FTF-0712-P3-BOUNDED", bounded_problems),
    ("FTF-0712-P3-ERRORS", errors_problems),
    ("FTF-0712-P3-PROTOCOL", protocol_problems),
    ("FTF-0712-P3-CLIENT", client_problems),
)


def all_problems(m: Any) -> list[str]:
    found: list[str] = []
    for _cid, fn in CRITERIA:
        try:
            found.extend(fn(m))
        except Exception as exc:  # noqa: BLE001 -- a crash under a fault is a finding
            found.append(f"crashed: {type(exc).__name__}: {exc}")
    return found


FAULTS: tuple[tuple[str, str, str], ...] = (
    ("the PUT not conditional", "if_none_match=True", "if_none_match=False"),
    ("no HEAD before the PUT", "if self.head(key) is not None:\n", "if False:\n"),
    (
        "a 412 not object_exists",
        '== _PRECONDITION_FAILED:\n                raise CheckpointStoreError("object_exists")',
        '== _PRECONDITION_FAILED:\n                raise CheckpointStoreError("store_refused")',
    ),
    (
        "the read-back skipped",
        "        size, digest = self._digest_of(key)\n        if size != len(data) or",
        "        size, digest = len(data), hashlib.sha256(data).hexdigest()\n"
        "        if size != len(data) or",
    ),
    (
        "the read-back compares the size only",
        "if size != len(data) or not hmac.compare_digest("
        "digest, hashlib.sha256(data).hexdigest()):",
        "if size != len(data):",
    ),
    (
        "no SSE-C on HEAD",
        "self._storage.bucket, key, sse_c_headers=self._storage.sse_c_headers()\n",
        "self._storage.bucket, key\n",
    ),
    (
        "no SSE-C on reads",
        "                chunk_size=self._chunk,\n"
        "                sse_c_headers=self._storage.sse_c_headers(),\n",
        "                chunk_size=self._chunk,\n",
    ),
    (
        "any organization's keys accepted",
        'rf"organizations/{organization_id}/{CHECKPOINT_RESOURCE}/{_UUID}',
        'rf"organizations/{_UUID}/{CHECKPOINT_RESOURCE}/{_UUID}',
    ),
    (
        "the get size cap removed",
        "        if size > self._max:\n"
        '            raise CheckpointStoreError("object_too_large")\n'
        "        body",
        "        body",
    ),
    (
        "the download digest unchecked",
        "            if not hmac.compare_digest(digest.hexdigest(), expected_sha256):",
        "            if False:",
    ),
    (
        "the download size unchecked",
        "            if written != expected_size:\n",
        "            if False:\n",
    ),
    (
        "the download held in memory",
        "                for chunk in self._stream(key):\n"
        "                    written += len(chunk)",
        '                for chunk in [b"".join(self._stream(key))]:\n'
        "                    written += len(chunk)",
    ),
    (
        "the partial file kept",
        "            partial.unlink(missing_ok=True)\n",
        "            pass\n",
    ),
    (
        "a changed object not refused",
        "        except S3ObjectChanged:\n"
        '            raise CheckpointStoreError("object_changed_while_read") from None\n',
        "",
    ),
    (
        "a 404 on HEAD not None",
        "            if exc.status_code == _NOT_FOUND:\n                return None\n",
        "",
    ),
    (
        "an unusable content-length accepted",
        "        if not size.isdigit():\n",
        "        if False:\n",
    ),
    (
        "the prefix accepts a negative number",
        "if type(number) is not int or not re.fullmatch(_INT, str(number)):",
        "if type(number) is not int:",
    ),
)


CLIENT_SOURCE = ROOT / "apps" / "api" / "app" / "services" / "storage_semantics_client.py"
CLIENT_FAULTS: tuple[tuple[str, str, str], ...] = (
    (
        "the conditional header never sent",
        '            headers["if-none-match"] = "*"\n',
        "            pass\n",
    ),
    (
        "HEAD without the customer key",
        'self._request("HEAD", bucket, key, headers=sse_c_headers or {})',
        'self._request("HEAD", bucket, key)',
    ),
    ("windows without the customer key", "                **(sse_c_headers or {}),\n", ""),
)


def _client_fault(old: str, new: str) -> list[str]:
    """The client with one change, loaded as a copy (the shared file is never edited)."""
    original = CLIENT_SOURCE.read_text(encoding="utf-8")
    if original.count(old) != 1:
        return []
    path = Path(tempfile.mkdtemp(dir=SCRATCH.name)) / "storage_semantics_client.py"
    path.write_text(original.replace(old, new), encoding="utf-8")
    name = f"s3c_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    copy = importlib.util.module_from_spec(spec)
    sys.modules[name] = copy
    spec.loader.exec_module(copy)
    return client_problems(load(), copy)


def main() -> int:
    module = load()
    for cid, fn in CRITERIA:
        with contextlib.redirect_stdout(io.StringIO()):
            found = fn(module)
        check(cid, f"holds ({found})", found == [])
    source = MODULE.read_text(encoding="utf-8")
    for label, old, new in FAULTS:
        if source.count(old) != 1:
            check("FTF-0712-P3-FAULT", f"fault applies once: {label} ({source.count(old)})", False)
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            found = all_problems(load(source.replace(old, new)))
        check("FTF-0712-P3-FAULT", f"fault -> RED: {label} ({found[:1]})", bool(found))
    for label, old, new in CLIENT_FAULTS:
        with contextlib.redirect_stdout(io.StringIO()):
            found = _client_fault(old, new)
        check("FTF-0712-P3-FAULT", f"client fault -> RED: {label} ({found[:1]})", bool(found))
    if FAILURES:
        print(f"FTF-0712-P3: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-0712-P3: all checks passed ({len(FAULTS) + len(CLIENT_FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
