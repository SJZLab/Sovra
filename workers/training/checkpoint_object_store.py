"""The checkpoint object store: FTF-0712's `ObjectStore` port on private S3 storage (FTF-0712-P3;
FINE_TUNING_FACTORY_RELEASE_1.md Section 17).

`S3CheckpointStore` implements `atomic_checkpoints.ObjectStore` (`put` / `get` / `head`) on
`app.services.storage_semantics_client.S3Client`, under the FTF-0715 storage rules
(`adapter_package_registration.py`):

- keys: one organization's only. A checkpoint lives under
  `organizations/<org>/checkpoints/<job>/<generation>/<attempt>/step-<N>` (`checkpoint_prefix`), and
  the store accepts no other key: `<prefix>/manifest.json` and `<prefix>/shards/<name>` (the
  protocol's own layout) of THIS store's organization. Another organization's key, a malformed
  one, or one outside `checkpoints/` is refused before anything is sent (`key_outside_tenant`);
- every object is written and read with the customer key (SSE-C), exactly as the adapter package
  and the evaluation case artifacts are;
- write only when absent: a key that exists is never overwritten. The write is conditional
  (`If-None-Match: *`; a server that refuses it answers 412) AND preceded by a HEAD, so a server
  that ignores the condition still never has an existing key written over by this store
  (`object_exists`);
- read back after every write: the object is streamed back and its length and sha256 must be
  what was written (`read_back_mismatch`), before `put` returns;
- bounded memory: reads are streamed in Range windows (`S3Client.stream_object_windows`, one
  object version only); `get` refuses an object larger than `max_object_bytes` before reading it
  (`object_too_large`), and `get_to_file` streams one object to disk in `chunk_bytes` pieces,
  hashing as it goes, never holding the object in memory, and keeps the file only when its size
  and sha256 are the ones expected (`download_size_mismatch`, `download_digest_mismatch`).

Every refusal or store failure is a `CheckpointStoreError` (an `OSError`, so the protocol maps a
failed write to `checkpoint_upload_failed` and a failed read to `store_unavailable`) whose `code`
is a stable name and never carries content. A 404 is not a failure: `get` and `head` answer None.

Live caller: FTF-0712-P3's checkpoint publisher inside `training-job run` (not yet wired; this
module is its storage half, disclosed UNWIRED until the publisher lands after FTF-0712-P2).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from app.services.storage_semantics_client import (
    S3Credentials,
    S3Endpoint,
    S3Error,
    S3ObjectChanged,
)

__all__ = [
    "CHECKPOINT_RESOURCE",
    "CheckpointStorage",
    "CheckpointStoreError",
    "S3CheckpointStore",
    "checkpoint_prefix",
]

CHECKPOINT_RESOURCE: Final = "checkpoints"
DEFAULT_MAX_OBJECT_BYTES: Final = 1 << 30
DEFAULT_CHUNK_BYTES: Final = 1 << 20
DEFAULT_WINDOW_BYTES: Final = 8 << 20
_SSE_C_KEY_BYTES: Final = 32
_NOT_FOUND: Final = 404
_PRECONDITION_FAILED: Final = 412
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_UUID: Final = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_INT: Final = r"(?:0|[1-9][0-9]{0,17})"
_SHARD: Final = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")


class CheckpointStoreError(OSError):
    """A refused or failed store operation. `code` is static; no key, byte or value is in it."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Client(Protocol):
    def put_object(self, bucket: str, key: str, body: bytes, **kwargs: Any) -> Any: ...

    def head_object(self, bucket: str, key: str, **kwargs: Any) -> Mapping[str, str]: ...

    def stream_object_windows(self, bucket: str, key: str, **kwargs: Any) -> Iterator[bytes]: ...


@dataclass(frozen=True)
class CheckpointStorage:
    """The private bucket and the customer key every checkpoint object is encrypted with."""

    endpoint: S3Endpoint
    credentials: S3Credentials
    bucket: str
    sse_c_key: bytes

    def __post_init__(self) -> None:
        if type(self.sse_c_key) is not bytes or len(self.sse_c_key) != _SSE_C_KEY_BYTES:
            raise ValueError("the SSE-C key must be 32 bytes")
        if type(self.bucket) is not str or not _BUCKET.fullmatch(self.bucket):
            raise ValueError("the bucket name is not a valid bucket name")

    def __repr__(self) -> str:
        return f"CheckpointStorage(bucket={self.bucket!r})"

    def client(self) -> Any:
        from app.services.storage_semantics_client import S3Client

        return S3Client(self.endpoint, self.credentials, timeout_seconds=60.0)

    def sse_c_headers(self) -> dict[str, str]:
        digest = hashlib.md5(self.sse_c_key, usedforsecurity=False).digest()
        return {
            "x-amz-server-side-encryption-customer-algorithm": "AES256",
            "x-amz-server-side-encryption-customer-key": base64.b64encode(self.sse_c_key).decode(),
            "x-amz-server-side-encryption-customer-key-MD5": base64.b64encode(digest).decode(),
        }


def checkpoint_prefix(
    organization_id: uuid.UUID,
    job_id: uuid.UUID,
    generation: int,
    attempt_id: uuid.UUID,
    step: int,
) -> str:
    """`organizations/<org>/checkpoints/<job>/<generation>/<attempt>/step-<N>`: the one way a
    checkpoint's prefix is built. Refuses anything that is not a real UUID or a non-negative int
    (`key_outside_tenant`), never sanitizes."""
    for value in (organization_id, job_id, attempt_id):
        if not isinstance(value, uuid.UUID):
            raise CheckpointStoreError("key_outside_tenant")
    for number in (generation, step):
        if type(number) is not int or not re.fullmatch(_INT, str(number)):
            raise CheckpointStoreError("key_outside_tenant")
    return (
        f"organizations/{organization_id}/{CHECKPOINT_RESOURCE}/{job_id}/{generation}/"
        f"{attempt_id}/step-{step}"
    )


class S3CheckpointStore:
    """`atomic_checkpoints.ObjectStore` for one organization's checkpoints; see the module
    docstring. `client` is the S3 client (default: `storage.client()`)."""

    def __init__(
        self,
        storage: CheckpointStorage,
        organization_id: uuid.UUID,
        *,
        client: _Client | None = None,
        max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        window_bytes: int = DEFAULT_WINDOW_BYTES,
    ) -> None:
        if not isinstance(organization_id, uuid.UUID):
            raise ValueError("organization_id must be a uuid.UUID")
        if min(max_object_bytes, chunk_bytes, window_bytes) <= 0:
            raise ValueError("sizes must be positive")
        self._storage = storage
        self._client: _Client = client if client is not None else storage.client()
        self._max = max_object_bytes
        self._chunk = chunk_bytes
        self._window = window_bytes
        self._key = re.compile(
            rf"organizations/{organization_id}/{CHECKPOINT_RESOURCE}/{_UUID}/{_INT}/{_UUID}/"
            rf"step-{_INT}/(?:manifest\.json|shards/{_SHARD})"
        )

    def __repr__(self) -> str:
        return f"S3CheckpointStore(bucket={self._storage.bucket!r})"

    def _owned(self, key: object) -> str:
        if type(key) is not str or not self._key.fullmatch(key) or "/../" in key:
            raise CheckpointStoreError("key_outside_tenant")
        return key

    def head(self, key: str) -> int | None:
        """The object's size, or None when it is absent."""
        key = self._owned(key)
        try:
            headers = self._client.head_object(
                self._storage.bucket, key, sse_c_headers=self._storage.sse_c_headers()
            )
        except S3Error as exc:
            if exc.status_code == _NOT_FOUND:
                return None
            raise CheckpointStoreError("store_refused") from None
        except OSError:
            raise CheckpointStoreError("store_unreachable") from None
        size = str(headers.get("content-length", ""))
        if not size.isdigit():
            raise CheckpointStoreError("store_answer_invalid")
        return int(size)

    def put(self, key: str, data: bytes) -> None:
        """Writes `data` at `key` only when the key is absent, then reads it back."""
        key = self._owned(key)
        if not isinstance(data, bytes):
            raise CheckpointStoreError("object_invalid")
        if len(data) > self._max:
            raise CheckpointStoreError("object_too_large")
        if self.head(key) is not None:
            raise CheckpointStoreError("object_exists")
        try:
            self._client.put_object(
                self._storage.bucket,
                key,
                data,
                sse_c_headers=self._storage.sse_c_headers(),
                if_none_match=True,
            )
        except S3Error as exc:
            if exc.status_code == _PRECONDITION_FAILED:
                raise CheckpointStoreError("object_exists") from None
            raise CheckpointStoreError("store_refused") from None
        except OSError:
            raise CheckpointStoreError("store_unreachable") from None
        size, digest = self._digest_of(key)
        if size != len(data) or not hmac.compare_digest(digest, hashlib.sha256(data).hexdigest()):
            raise CheckpointStoreError("read_back_mismatch")

    def get(self, key: str) -> bytes | None:
        """The object's bytes, or None when it is absent; an object larger than
        `max_object_bytes` is refused before it is read."""
        key = self._owned(key)
        size = self.head(key)
        if size is None:
            return None
        if size > self._max:
            raise CheckpointStoreError("object_too_large")
        body = bytearray()
        for chunk in self._stream(key):
            body += chunk
            if len(body) > size:
                raise CheckpointStoreError("download_size_mismatch")
        if len(body) != size:
            raise CheckpointStoreError("download_size_mismatch")
        return bytes(body)

    def get_to_file(
        self, key: str, destination: Path, *, expected_size: int, expected_sha256: str
    ) -> None:
        """Streams one object to `destination` (which must not exist) in `chunk_bytes` pieces,
        hashing as it goes; the file is kept only when its size and sha256 are the expected
        ones. Memory stays bounded by the chunk, whatever the object's size."""
        key = self._owned(key)
        if type(expected_size) is not int or expected_size < 0:
            raise CheckpointStoreError("download_expectation_invalid")
        if type(expected_sha256) is not str or not _SHA256.fullmatch(expected_sha256):
            raise CheckpointStoreError("download_expectation_invalid")
        partial = destination.with_name(destination.name + ".partial")
        try:
            descriptor = os.open(
                partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except OSError:
            raise CheckpointStoreError("download_target_unavailable") from None
        digest = hashlib.sha256()
        written = 0
        try:
            with os.fdopen(descriptor, "wb") as handle:
                for chunk in self._stream(key):
                    written += len(chunk)
                    if written > expected_size:
                        raise CheckpointStoreError("download_size_mismatch")
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            if written != expected_size:
                raise CheckpointStoreError("download_size_mismatch")
            if not hmac.compare_digest(digest.hexdigest(), expected_sha256):
                raise CheckpointStoreError("download_digest_mismatch")
            try:
                os.link(partial, destination)
            except OSError:
                raise CheckpointStoreError("download_target_unavailable") from None
        finally:
            # the partial file goes either way; the destination exists only once it verified
            partial.unlink(missing_ok=True)

    def _digest_of(self, key: str) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        for chunk in self._stream(key):
            size += len(chunk)
            digest.update(chunk)
        return size, digest.hexdigest()

    def _stream(self, key: str) -> Iterator[bytes]:
        """The object's bytes in bounded pieces, one object version only."""
        try:
            yield from self._client.stream_object_windows(
                self._storage.bucket,
                key,
                window_bytes=self._window,
                chunk_size=self._chunk,
                sse_c_headers=self._storage.sse_c_headers(),
            )
        except S3ObjectChanged:
            raise CheckpointStoreError("object_changed_while_read") from None
        except S3Error as exc:
            if exc.status_code == _NOT_FOUND:
                raise CheckpointStoreError("object_missing") from None
            raise CheckpointStoreError("store_refused") from None
        except CheckpointStoreError:
            raise
        except OSError:
            raise CheckpointStoreError("store_unreachable") from None
