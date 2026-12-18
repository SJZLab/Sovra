#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,misc,union-attr"
# ruff: noqa: E501
"""FTF-0501-F4 -- upload finalize and the ingestion finalize hash against the REAL SeaweedFS S3
API when reading the object takes longer than the server lets one response stream.

SeaweedFS ends a response that has streamed for more than ~10 s. Here every read is slowed to
`SECONDS_PER_MIB` (a verifier on a slow host or a large object), so reading the whole object takes
well over that:

  R1  premise: the same slowed reader through ONE GET (`stream_object`) is cut by the server
      (ShortRead) -- what upload finalize did before this fix;
  R2  `verify_and_complete` (upload finalize) completes the real multipart upload and verifies
      the object -- size, SHA-256, content type -- reading it in Range windows, taking > 10 s;
  R3  the ingestion finalize hash (`_stored_digest`) of the same object: its size and SHA-256,
      also > 10 s.
  R4  FTF-0501-F4-A: the object is overwritten on the real store between two windows (same size,
      other bytes): upload finalize rejects it `verification_mismatch` -- not `sha256_mismatch`,
      the verdict a spliced read would reach -- and the object is deleted;
  R5  the ingestion hash of an object overwritten between two windows: `extract_mismatch`,
      never a digest of two versions spliced together.

Boots the compose `s3` service when nothing answers (as test_ftf_0501_direct_upload_s3.py).

Run: uv run python3 tests/integration/test_ftf_0501_f4_windowed_finalize.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.services import storage_semantics_client as s3  # noqa: E402

CID = "FTF-0501-F4-R"
FAILURES: list[str] = []
MIB = 1 << 20
SIZE = 160 * MIB
SECONDS_PER_MIB = 0.1  # 160 MiB -> ~16 s, over the ~10 s a single response may stream


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


s3lab = _load("test_ftf_0501_direct_upload_s3.py")


class SlowClient(s3.S3Client):
    """The real client; every chunk handed to the caller costs `SECONDS_PER_MIB` per MiB."""

    def _slow(self, chunks: Any) -> Any:
        for chunk in chunks:
            time.sleep(SECONDS_PER_MIB * len(chunk) / MIB)
            yield chunk

    def stream_object(self, bucket: str, key: str, **kw: Any) -> Any:
        return self._slow(super().stream_object(bucket, key, **kw))

    def stream_object_windows(self, bucket: str, key: str, **kw: Any) -> Any:
        return self._slow(super().stream_object_windows(bucket, key, **kw))


class OverwritingClient(s3.S3Client):
    """The real client; once the first Range window (`WINDOW` bytes) has been read, the object is
    overwritten on the store with `replacement` (same size, other bytes) by a separate multipart
    upload. Every object here is multipart: SeaweedFS 3.99 answers 412 to If-Match with its own
    ETag on a single-PUT object of 8 MiB or more, which would fail the windows with no overwrite."""

    replacement: bytes = b""

    def stream_object_windows(self, bucket: str, key: str, **kw: Any) -> Any:
        read, swapped = 0, False
        for chunk in super().stream_object_windows(bucket, key, window_bytes=WINDOW, **kw):
            read += len(chunk)
            yield chunk
            if read >= WINDOW and not swapped:
                swapped = True
                _store(
                    s3.S3Client(self._endpoint, self._credentials), bucket, key, self.replacement
                )


WINDOW = 8 * MIB
SWAP_SIZE = 3 * WINDOW  # three windows


def _upload(client: s3.S3Client, bucket: str, key: str, body: bytes) -> tuple[str, list]:
    """Starts a multipart upload of the session's plan and uploads every part (not completed)."""
    plan = dos.plan_parts(len(body))
    upload_id = client.create_multipart_upload(bucket, key, content_type="application/jsonl")
    tags = []
    for number in range(1, plan.part_count + 1):
        start = (number - 1) * plan.part_size_bytes
        part = body[start : start + plan.part_size_bytes]
        tags.append((number, client.upload_part(bucket, key, upload_id, number, part)))
    return upload_id, tags


def _store(client: s3.S3Client, bucket: str, key: str, body: bytes) -> None:
    """A completed multipart object (see OverwritingClient for why never one PUT)."""
    upload_id, tags = _upload(client, bucket, key, body)
    client.complete_multipart_upload(bucket, key, upload_id, tags)


def overwritten_between_windows(
    endpoint: Any, credentials: Any, bucket: str, settings: Any
) -> None:
    """R4 and R5: a real overwrite between two windows on the real store."""
    original = _body()[:SWAP_SIZE]
    replacement = original.replace(b"the record says so", b"THE RECORD SAYS NO")
    assert len(replacement) == len(original) and replacement != original
    swapping = OverwritingClient(endpoint, credentials, timeout_seconds=60.0)
    swapping.replacement = replacement
    plain = s3.S3Client(endpoint, credentials, timeout_seconds=60.0)

    target = dos.UploadTarget(
        object_key=f"tenants/{uuid.uuid4()}/projects/{uuid.uuid4()}/uploads/{uuid.uuid4()}/source",
        declared_size_bytes=len(original),
        declared_sha256=hashlib.sha256(original).hexdigest(),
        declared_content_type="application/jsonl",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    _upload(plain, bucket, target.object_key, original)
    try:
        outcome: Any = dos.verify_and_complete(swapping, settings, target)
    except dos.UploadRejection as exc:
        outcome = exc
    except Exception as exc:  # noqa: BLE001 -- the check reports it
        outcome = exc
    reason = getattr(outcome, "reason", "")
    check(
        f"R4 overwritten between two windows: finalize rejects verification_mismatch ({type(outcome).__name__} {reason})",
        isinstance(outcome, dos.UploadRejection) and reason == "verification_mismatch",
    )
    try:
        plain.head_object(bucket, target.object_key)
        gone = False
    except s3.S3Error as exc:
        gone = exc.status_code == 404
    check("R4 ... and the rejected object is deleted from the store", gone)
    if not gone:  # leave nothing behind when the rejection failed to delete it
        try:
            plain.delete_object(bucket, target.object_key)
        except s3.S3Error:
            pass

    key = f"tenants/{uuid.uuid4()}/extracts/{uuid.uuid4()}/source"
    _store(plain, bucket, key, original)
    control = service.IngestionRuntime(
        storage=SimpleNamespace(bucket=bucket, client=lambda: plain),
        secret_config=SimpleNamespace(),
    )
    try:
        size, sha = service._stored_digest(control, key, None)
    except Exception as exc:  # noqa: BLE001
        size, sha = -1, type(exc).__name__
    check(
        f"R5 control: the same object, not overwritten, hashes to its own digest ({size} B)",
        size == len(original) and sha == hashlib.sha256(original).hexdigest(),
    )
    runtime = service.IngestionRuntime(
        storage=SimpleNamespace(bucket=bucket, client=lambda: swapping),
        secret_config=SimpleNamespace(),
    )
    try:
        size, sha = service._stored_digest(runtime, key, None)
        result: Any = f"a digest ({size} B, {sha[:12]})"
    except service.SourceIngestionError as exc:
        result = exc.code
    except Exception as exc:  # noqa: BLE001
        result = type(exc).__name__
    check(
        f"R5 the ingestion hash of an object overwritten between windows: extract_mismatch ({result})",
        result == "extract_mismatch",
    )
    stored = b"".join(plain.stream_object_windows(bucket, key))
    check("R5 ... the overwrite really landed on the store (premise)", stored == replacement)
    try:
        plain.delete_object(bucket, key)
    except s3.S3Error:
        pass


def _body() -> bytes:
    line = b'{"prompt": "what is in the record", "completion": "the record says so"}\n'
    return (line * (SIZE // len(line) + 1))[:SIZE].rsplit(b"\n", 1)[0] + b"\n"


def main() -> None:
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    booted = False
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        booted = True
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-f4-{uuid.uuid4().hex[:12]}"
    plain = s3.S3Client(endpoint, credentials, timeout_seconds=60.0)
    plain.create_bucket(bucket)
    settings = dos.UploadStorageSettings(endpoint, credentials, bucket)
    slow = SlowClient(endpoint, credentials, timeout_seconds=60.0)
    body = _body()
    digest = hashlib.sha256(body).hexdigest()

    # R1: the premise, on a completed copy of the same bytes
    copy = "premise/object"
    # multipart: this SeaweedFS (64 MB volumes) refuses one PUT of the whole object
    copy_plan = dos.plan_parts(len(body))
    copy_id = plain.create_multipart_upload(bucket, copy, content_type="application/jsonl")
    tags = []
    for number in range(1, copy_plan.part_count + 1):
        start = (number - 1) * copy_plan.part_size_bytes
        tags.append(
            (
                number,
                plain.upload_part(
                    bucket, copy, copy_id, number, body[start : start + copy_plan.part_size_bytes]
                ),
            )
        )
    plain.complete_multipart_upload(bucket, copy, copy_id, tags)
    started = time.monotonic()
    try:
        got = sum(len(c) for c in slow.stream_object(bucket, copy))
        outcome = f"read {got} of {len(body)} bytes"
    except s3.S3Error as exc:
        outcome = exc.code
    check(
        f"R1 premise: one slowed GET is cut by the server ({outcome}, {time.monotonic() - started:.1f} s)",
        outcome == "ShortRead",
    )

    # R2: upload finalize, a real multipart upload of the session's plan
    target = dos.UploadTarget(
        object_key=f"tenants/{uuid.uuid4()}/projects/{uuid.uuid4()}/uploads/{uuid.uuid4()}/source",
        declared_size_bytes=len(body),
        declared_sha256=digest,
        declared_content_type="application/jsonl",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    plan = dos.plan_parts(len(body))
    upload_id = plain.create_multipart_upload(
        bucket, target.object_key, content_type="application/jsonl"
    )
    for number in range(1, plan.part_count + 1):
        start = (number - 1) * plan.part_size_bytes
        plain.upload_part(
            bucket, target.object_key, upload_id, number, body[start : start + plan.part_size_bytes]
        )
    started = time.monotonic()
    try:
        verified: Any = dos.verify_and_complete(slow, settings, target)
    except Exception as exc:  # noqa: BLE001 -- the check reports it
        verified = exc
    took = time.monotonic() - started
    check(
        f"R2 finalize verifies the object through the slowed reader ({type(verified).__name__} {verified})",
        isinstance(verified, dos.VerifiedObject)
        and verified.size_bytes == len(body)
        and verified.sha256 == digest,
    )
    check(f"R2 ... reading longer than one response may stream ({took:.1f} s > 10 s)", took > 10)

    # R3: the ingestion finalize hash of the same stored object
    runtime = service.IngestionRuntime(
        storage=SimpleNamespace(bucket=bucket, client=lambda: slow),
        secret_config=SimpleNamespace(),
    )
    started = time.monotonic()
    try:
        size, sha = service._stored_digest(runtime, target.object_key, None)
    except Exception as exc:  # noqa: BLE001
        size, sha = -1, type(exc).__name__
    took = time.monotonic() - started
    check(
        f"R3 the ingestion hash: size and SHA-256 of the object ({size} B, {took:.1f} s > 10 s)",
        size == len(body) and sha == digest and took > 10,
    )

    try:
        overwritten_between_windows(endpoint, credentials, bucket, settings)
    except Exception as exc:  # noqa: BLE001 -- reported, and the cleanup below still runs
        check(f"R4/R5 ran to the end ({type(exc).__name__} {exc})", False)

    # leave nothing behind: both objects are 160 MiB
    for key in (copy, target.object_key):
        try:
            plain.delete_object(bucket, key)
        except s3.S3Error:
            pass
    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        sys.exit(1)
    print(f"{CID} windowed finalize against the real S3 API: all checks passed")


if __name__ == "__main__":
    main()
