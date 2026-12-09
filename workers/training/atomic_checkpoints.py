"""Atomic checkpoint publication and the verified reader (FTF-0712, Section 17).

Object-store rename is never assumed atomic, so nothing here renames. A checkpoint is published in
this order and a reader trusts only the last step:

1. every shard is written to its own immutable key and read back; its length and sha256 must match
   what was written (a store that acknowledges a truncated or lost upload is caught here);
2. only then is the manifest written (`complete: true`, every shard's name, size and sha256, the
   run, the step and the fencing epoch, signed with HMAC-SHA256) and read back.

A crash or a refusal at any point leaves shards without a manifest: no reader finds a checkpoint.
`read_checkpoint` re-verifies the signature, the completeness flag, the run, the epoch floor and
EVERY shard's length and digest, and returns the shard bytes; any failure is one typed
`CheckpointRefused` and never a partial result (a store error is `store_unavailable`). A
publication refuses to write over an existing key; that check is best effort, not race-safe
(P3's adapter needs a conditional put). The reader takes the prefix, not a free-form key; P2 must
also compare the manifest sha256 held by the DB pointer, since the signature does not bind location.

Scope: this module is the protocol over the `ObjectStore` port. The database pointer with its
generation, the late-worker fence and the S3 adapter are later slices of FTF-0712 (P2, P3).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

__all__ = [
    "MANIFEST_SCHEMA",
    "CheckpointPublishError",
    "CheckpointRefused",
    "ObjectStore",
    "PublishedCheckpoint",
    "ResumableCheckpoint",
    "publish_checkpoint",
    "read_checkpoint",
]

MANIFEST_SCHEMA = "ftf.atomic_checkpoint.v1"
MAX_SHARDS = 1024
MIN_KEY_BYTES = 32
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MANIFEST_KEYS = {"schema", "run_id", "step", "epoch", "complete", "shards", "signature"}


class ObjectStore(Protocol):
    """The three operations the protocol needs; no rename, no overwrite."""

    def put(self, key: str, data: bytes) -> None: ...

    def get(self, key: str) -> bytes | None: ...

    def head(self, key: str) -> int | None: ...


class CheckpointPublishError(Exception):
    """A publication was refused; `code` is a stable name and never carries content."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class CheckpointRefused(Exception):
    """A checkpoint is not resumable; `code` is a stable name and never carries content."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PublishedCheckpoint:
    manifest_key: str
    manifest_sha256: str
    run_id: str
    step: int
    epoch: int


@dataclass(frozen=True)
class ResumableCheckpoint:
    run_id: str
    step: int
    epoch: int
    shards: Mapping[str, bytes]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _canonical(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sign(body: Mapping[str, Any], key: bytes) -> str:
    return hmac.new(key, _canonical(body), hashlib.sha256).hexdigest()


def _manifest_key(prefix: str) -> str:
    return f"{prefix}/manifest.json"


def _shard_key(prefix: str, name: str) -> str:
    return f"{prefix}/shards/{name}"


def _valid_key(key: object) -> bool:
    return isinstance(key, bytes) and len(key) >= MIN_KEY_BYTES


def publish_checkpoint(
    *,
    store: ObjectStore,
    prefix: str,
    run_id: str,
    step: int,
    epoch: int,
    shards: Mapping[str, bytes],
    signing_key: bytes,
) -> PublishedCheckpoint:
    """Write the shards, verify them, then write the signed complete manifest last."""
    if (
        not isinstance(prefix, str)
        or not _PREFIX.fullmatch(prefix)
        or ".." in prefix.split("/")
        or not isinstance(run_id, str)
        or not _ID.fullmatch(run_id)
        or not _is_int(step)
        or not _is_int(epoch)
        or not _valid_key(signing_key)
        or not isinstance(shards, Mapping)
        or not 0 < len(shards) <= MAX_SHARDS
    ):
        raise CheckpointPublishError("checkpoint_input_invalid")
    for name, data in shards.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise CheckpointPublishError("checkpoint_input_invalid")
        if not isinstance(data, bytes):
            raise CheckpointPublishError("checkpoint_input_invalid")
    names = sorted(shards)
    if len({n.lower() for n in names}) != len(names):
        raise CheckpointPublishError("checkpoint_input_invalid")
    # Immutable keys: a second publication never overwrites an existing shard or manifest.
    for name in names:
        if store.head(_shard_key(prefix, name)) is not None:
            raise CheckpointPublishError("checkpoint_shard_exists")
    if store.head(_manifest_key(prefix)) is not None:
        raise CheckpointPublishError("checkpoint_manifest_exists")
    entries = []
    for name in names:
        data = shards[name]
        key = _shard_key(prefix, name)
        try:
            store.put(key, data)
            written = store.get(key)
        except OSError as exc:
            raise CheckpointPublishError("checkpoint_upload_failed") from exc
        if written is None or written != data:
            raise CheckpointPublishError("checkpoint_shard_unverified")
        entries.append(
            {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )
    body: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "run_id": run_id,
        "step": step,
        "epoch": epoch,
        "complete": True,
        "shards": entries,
    }
    document = json.dumps({**body, "signature": _sign(body, signing_key)}, sort_keys=True).encode()
    manifest_key = _manifest_key(prefix)
    try:
        store.put(manifest_key, document)
        written = store.get(manifest_key)
    except OSError as exc:
        raise CheckpointPublishError("checkpoint_upload_failed") from exc
    if written != document:
        raise CheckpointPublishError("checkpoint_manifest_unverified")
    return PublishedCheckpoint(
        manifest_key=manifest_key,
        manifest_sha256=hashlib.sha256(document).hexdigest(),
        run_id=run_id,
        step=step,
        epoch=epoch,
    )


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _parse(raw: bytes) -> dict[str, Any]:
    try:
        # NaN / Infinity parse to floats, which no manifest field accepts (`_shape`).
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise CheckpointRefused("manifest_malformed") from exc
    if not isinstance(doc, dict) or set(doc) != _MANIFEST_KEYS:
        raise CheckpointRefused("manifest_malformed")
    return doc


def _shape(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    shards = doc["shards"]
    if (
        doc["schema"] != MANIFEST_SCHEMA
        or not isinstance(doc["run_id"], str)
        or not _ID.fullmatch(doc["run_id"])
        or not _is_int(doc["step"])
        or not _is_int(doc["epoch"])
        or not isinstance(doc["complete"], bool)
        or not isinstance(doc["signature"], str)
        or not _SHA256.fullmatch(doc["signature"])
        or not isinstance(shards, list)
        or not 0 < len(shards) <= MAX_SHARDS
    ):
        raise CheckpointRefused("manifest_malformed")
    seen: set[str] = set()
    for entry in shards:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "size", "sha256"}
            or not isinstance(entry["name"], str)
            or not _NAME.fullmatch(entry["name"])
            or entry["name"] in seen
            or not _is_int(entry["size"])
            or not isinstance(entry["sha256"], str)
            or not _SHA256.fullmatch(entry["sha256"])
        ):
            raise CheckpointRefused("manifest_malformed")
        seen.add(entry["name"])
    return shards


def _fetch(store: ObjectStore, key: str) -> bytes | None:
    """One store read as an immutable copy; a store failure or a non-bytes answer is typed."""
    try:
        data = store.get(key)
    except Exception as exc:
        raise CheckpointRefused("store_unavailable") from exc
    if data is None:
        return None
    if not isinstance(data, bytes | bytearray):
        raise CheckpointRefused("store_unavailable")
    return bytes(data)


def read_checkpoint(
    *,
    store: ObjectStore,
    prefix: str,
    run_id: str,
    min_epoch: int,
    signing_key: bytes,
) -> ResumableCheckpoint:
    """Return a checkpoint only if its signed complete manifest and every shard verify."""
    if not _valid_key(signing_key):
        raise CheckpointRefused("signing_key_invalid")
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix) or ".." in prefix.split("/"):
        raise CheckpointRefused("prefix_invalid")
    if not _is_int(min_epoch):
        raise CheckpointRefused("min_epoch_invalid")
    raw = _fetch(store, _manifest_key(prefix))
    if raw is None:
        raise CheckpointRefused("manifest_missing")
    doc = _parse(raw)
    shards = _shape(doc)
    body = dict(doc)
    del body["signature"]
    if not hmac.compare_digest(_sign(body, signing_key), doc["signature"]):
        raise CheckpointRefused("manifest_signature_invalid")
    if doc["complete"] is not True:
        raise CheckpointRefused("manifest_incomplete")
    if doc["run_id"] != run_id:
        raise CheckpointRefused("manifest_run_mismatch")
    if doc["epoch"] < min_epoch:
        raise CheckpointRefused("manifest_stale_epoch")
    verified: dict[str, bytes] = {}
    for entry in shards:
        data = _fetch(store, _shard_key(prefix, entry["name"]))
        if data is None:
            raise CheckpointRefused("shard_missing")
        if len(data) != entry["size"]:
            raise CheckpointRefused("shard_size_mismatch")
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), entry["sha256"]):
            raise CheckpointRefused("shard_digest_mismatch")
        verified[entry["name"]] = data
    return ResumableCheckpoint(
        run_id=doc["run_id"],
        step=doc["step"],
        epoch=doc["epoch"],
        shards=MappingProxyType(verified),
    )
