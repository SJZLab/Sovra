#!/usr/bin/env python3
"""FTF-0712-P1 -- atomic checkpoint publication and the verified reader (no-network task test).

Acceptance (FTF-0712): "Write checkpoint shards, hash then publish immutable complete manifest".
Negative: "Partial upload/object-store non-atomic rename never exposes incomplete checkpoint as
resumable." (Section 17: shards are immutable objects, verified by length and digest; the signed
manifest is written LAST; object-store rename is never assumed atomic; readers use only complete,
signed manifests whose every shard verifies.)

This slice is the publication protocol over an object-store port. The database pointer with its
generation, the fencing of a late worker's commit and the S3 adapter are later slices (P2, P3).

Suites:
- A (publish and read): the manifest names every shard with its size and sha256, carries the run,
  step and fencing epoch, and is signed; the reader returns the shards byte for byte.
- B (partial publication): a crash between shards, a store that keeps a truncated shard, a store
  that loses the read-back: no manifest exists, so no checkpoint is resumable.
- C (reader refusals): a manifest with a lost, truncated or flipped shard, a forged or edited
  manifest, an unsigned-complete flag, another run, a stale epoch, a duplicate-key or non-finite
  document: each is a typed refusal and nothing is returned.
- D (immutability, input): a second publication never overwrites a shard; unsafe names, bools,
  empty and oversized input are refused before any object is written.

Run: uv run python3 tests/tasks/test_ftf_0712_p1.py
"""

from __future__ import annotations

import functools
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from workers.training.atomic_checkpoints import (  # noqa: E402
    CheckpointPublishError,
    CheckpointRefused,
    PublishedCheckpoint,
    ResumableCheckpoint,
    publish_checkpoint,
    read_checkpoint,
)

FAILURES: list[str] = []
KEY = b"k" * 32
OTHER_KEY = b"o" * 32


def check(cid: str, ok: bool, detail: str = "") -> None:
    if not ok:
        FAILURES.append(f"FAIL {cid}: {detail}")


class MemoryStore:
    """An in-memory object store with injectable faults (the port's test double)."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.crash_after_puts: int | None = None
        self.truncate_key_containing: str | None = None
        self.lose_key_containing: str | None = None
        self.append_to_key_containing: str | None = None

    def put(self, key: str, data: bytes) -> None:
        if self.crash_after_puts is not None and len(self.puts) >= self.crash_after_puts:
            raise OSError("connection reset")
        self.puts.append(key)
        if self.truncate_key_containing and self.truncate_key_containing in key:
            data = data[: len(data) // 2]
        self.objects[key] = data

    def get(self, key: str) -> bytes | None:
        if self.lose_key_containing and self.lose_key_containing in key:
            return None
        data = self.objects.get(key)
        marker = self.append_to_key_containing
        if data is not None and marker and marker in key:
            return data + b"\n"
        return data

    def head(self, key: str) -> int | None:
        if self.lose_key_containing and self.lose_key_containing in key:
            return None
        data = self.objects.get(key)
        return None if data is None else len(data)


SHARDS = {
    "adapter_model.safetensors": b"A" * 100,
    "optimizer.pt": b"O" * 64,
    "trainer_state.json": b'{"global_step": 40}',
}
BASE = "runs/r1"


def publish(store: MemoryStore, **overrides: object) -> PublishedCheckpoint:
    args: dict[str, object] = {
        "store": store,
        "prefix": BASE,
        "run_id": "run-1",
        "step": 40,
        "epoch": 3,
        "shards": SHARDS,
        "signing_key": KEY,
    }
    args.update(overrides)
    return publish_checkpoint(**args)  # type: ignore[arg-type]


def refusal(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except CheckpointRefused as exc:
        return exc.code
    return None


def publish_refusal(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except CheckpointPublishError as exc:
        return exc.code
    return None


def read(store: MemoryStore, manifest_key: str, **overrides: object) -> ResumableCheckpoint:
    args: dict[str, object] = {
        "store": store,
        "prefix": manifest_key.removesuffix("/manifest.json"),
        "run_id": "run-1",
        "min_epoch": 3,
        "signing_key": KEY,
    }
    args.update(overrides)
    return read_checkpoint(**args)  # type: ignore[arg-type]


def resign(manifest: dict[str, object], key: bytes = KEY) -> bytes:
    from workers.training.atomic_checkpoints import _sign

    body = {k: v for k, v in manifest.items() if k != "signature"}
    return json.dumps({**body, "signature": _sign(body, key)}).encode()


def suite_a() -> None:
    store = MemoryStore()
    published = publish(store)
    mkey = published.manifest_key
    check("A1", mkey in store.objects, "manifest object exists")
    check("A2", store.puts[-1] == mkey, "the manifest is the LAST object written")
    manifest = json.loads(store.objects[mkey])
    check("A3", manifest["run_id"] == "run-1" and manifest["step"] == 40, str(manifest))
    check("A4", manifest["epoch"] == 3 and manifest["complete"] is True, str(manifest))
    names = [s["name"] for s in manifest["shards"]]
    check("A5", names == sorted(SHARDS), str(names))
    for shard in manifest["shards"]:
        data = SHARDS[shard["name"]]
        check(
            "A6",
            shard["size"] == len(data) and shard["sha256"] == hashlib.sha256(data).hexdigest(),
            str(shard),
        )
    check(
        "A7",
        published.manifest_sha256 == hashlib.sha256(store.objects[mkey]).hexdigest(),
        "receipt digest is the manifest object's",
    )
    check(
        "A7b",
        (published.run_id, published.step, published.epoch) == ("run-1", 40, 3),  # noqa: E501
        "receipt carries run, step and epoch",
    )
    got = read(store, mkey)
    check("A8", got.shards == SHARDS, "reader returns every shard byte for byte")
    check("A9", got.step == 40 and got.epoch == 3, "reader carries step and epoch")
    check("A10", read(store, mkey, min_epoch=2) is not None, "an epoch above the minimum reads")
    check(
        "A11", publish(MemoryStore()).manifest_sha256 == published.manifest_sha256, "deterministic"
    )


def suite_e() -> None:
    # Boundaries: step 0 and epoch 0 are valid; names keep their exact spelling.
    store = MemoryStore()
    mixed = {"Adapter_Model.bin": b"a", "b.txt": b"b"}
    published = publish(store, step=0, epoch=0, shards=mixed)
    got = read(store, published.manifest_key, min_epoch=0)
    check("E1", got.step == 0 and got.epoch == 0 and got.shards == mixed, "step 0, epoch 0, case")
    # Exactly the shard cap publishes and reads; one more is refused on both sides.
    store = MemoryStore()
    cap = {f"s{i}": b"x" for i in range(1024)}
    published = publish(store, shards=cap)
    check("E2", len(read(store, published.manifest_key).shards) == 1024, "1024 shards read")
    doc = json.loads(store.objects[published.manifest_key])
    doc["shards"].append({"name": "extra", "size": 1, "sha256": "0" * 64})
    store.objects[published.manifest_key] = resign(doc)
    check(
        "E3",
        refusal(lambda: read(store, published.manifest_key)) == "manifest_malformed",
        "1025 shards in a manifest",
    )
    # A reader names the run exactly: case and surrounding space are other runs.
    store = MemoryStore()
    mkey = publish(store).manifest_key
    for cid, run in (("E4", "RUN-1"), ("E5", " run-1"), ("E6", "run-1 ")):
        check(
            cid,
            refusal(functools.partial(read, store, mkey, run_id=run)) == "manifest_run_mismatch",
            run,
        )  # noqa: E501
    # Names with whitespace are refused whole, never trimmed.
    for cid, bad in (("E7", " a"), ("E8", "a\n"), ("E9", "a ")):
        store = MemoryStore()
        code = publish_refusal(functools.partial(publish, store, shards={bad: b"x"}))
        check(cid, code == "checkpoint_input_invalid" and not store.puts, f"{bad!r}: {code}")
    # A non-string shard name is refused, not coerced.
    store = MemoryStore()
    code = publish_refusal(functools.partial(publish, store, shards={5: b"x"}))
    check("E17", code == "checkpoint_input_invalid" and not store.puts, f"{code}")
    # Immutability, one rule at a time: shards without a manifest (a crashed first try), and a
    # manifest over other shards.
    store = MemoryStore()
    store.crash_after_puts = 1
    publish_refusal(lambda: publish(store))
    store.crash_after_puts = None
    before = dict(store.objects)
    code = publish_refusal(
        lambda: publish(store, shards={**SHARDS, "adapter_model.safetensors": b"Z"})
    )  # noqa: E501
    check("E10", code == "checkpoint_shard_exists" and store.objects == before, f"{code}")
    store = MemoryStore()
    publish(store)
    before = dict(store.objects)
    code = publish_refusal(lambda: publish(store, shards={"other.bin": b"x"}))
    check("E11", code == "checkpoint_manifest_exists" and store.objects == before, f"{code}")
    # A store that answers the manifest read-back with extra bytes is not trusted.
    store = MemoryStore()
    store.append_to_key_containing = "manifest.json"
    code = publish_refusal(lambda: publish(store))
    check("E12", code == "checkpoint_manifest_unverified", f"{code}")
    # Reader refusals on a validly SIGNED but ill-shaped or duplicated document.
    store = MemoryStore()
    mkey = publish(store).manifest_key
    good = store.objects[mkey]
    store.objects[mkey] = b'{"step": 1, ' + good[1:]
    check("E13", refusal(lambda: read(store, mkey)) == "manifest_malformed", "duplicate step key")
    store.objects[mkey] = b"[1, 2]"
    check("E14", refusal(lambda: read(store, mkey)) == "manifest_malformed", "a list document")
    doc = json.loads(good)
    store.objects[mkey] = resign({**doc, "extra": 1})
    check("E15", refusal(lambda: read(store, mkey)) == "manifest_malformed", "extra key")
    del doc["step"]
    store.objects[mkey] = resign(doc)
    check("E16", refusal(lambda: read(store, mkey)) == "manifest_malformed", "missing key")


class RaisingStore(MemoryStore):
    def get(self, key: str) -> bytes | None:
        raise RuntimeError("boom")


class OddStore(MemoryStore):
    def get(self, key: str) -> bytes | None:
        return memoryview(self.objects[key])


class MutableStore(MemoryStore):
    def get(self, key: str) -> bytes | None:
        data = self.objects.get(key)
        return None if data is None else bytearray(data)


def suite_f() -> None:
    store = MemoryStore()
    mkey = publish(store).manifest_key
    raising = RaisingStore()
    raising.objects = store.objects
    check("F1", refusal(lambda: read(raising, mkey)) == "store_unavailable", "store error typed")
    odd = OddStore()
    odd.objects = store.objects
    check("F2", refusal(lambda: read(odd, mkey)) == "store_unavailable", "non-bytes typed")
    for cid, bad in (("F3", None), ("F4", "0"), ("F5", -5), ("F6", True), ("F7", 1.5)):
        code = refusal(functools.partial(read, store, mkey, min_epoch=bad))
        check(cid, code == "min_epoch_invalid", f"{bad!r}: {code}")
    check(
        "F8",
        refusal(
            functools.partial(
                read_checkpoint,
                store=store,
                prefix="a/../b",
                run_id="run-1",
                min_epoch=0,
                signing_key=KEY,
            )
        )
        == "prefix_invalid",
        "prefix",
    )  # noqa: E501
    # a manifest copied to another prefix is not found there; shards are not borrowed
    store.objects["runs/r2/manifest.json"] = store.objects[mkey]
    check("F9", refusal(lambda: read(store, "runs/r2/manifest.json")) == "shard_missing", "copied")
    # a returned bytearray is snapshotted: later mutation of the store's buffer changes nothing
    mutable = MutableStore()
    mutable.objects = store.objects
    got = read(mutable, mkey)
    check("F10", all(type(v) is bytes for v in got.shards.values()), "shards are bytes")
    try:
        got.shards["x"] = b""  # type: ignore[index]
        check("F11", False, "shards mapping is read-only")
    except TypeError:
        pass
    store2 = MemoryStore()
    code = publish_refusal(
        functools.partial(publish, store2, shards={"A.bin": b"1", "a.bin": b"2"})
    )
    check("F12", code == "checkpoint_input_invalid" and not store2.puts, f"{code}")


def suite_b() -> None:
    # B1: a crash after the first shard leaves no manifest; nothing is resumable.
    store = MemoryStore()
    store.crash_after_puts = 1
    code = publish_refusal(lambda: publish(store))
    check("B1", code == "checkpoint_upload_failed", str(code))
    check("B2", f"{BASE}/manifest.json" not in store.objects, "no manifest after a crash")
    check(
        "B3",
        refusal(lambda: read(store, f"{BASE}/manifest.json")) == "manifest_missing",
        "the reader refuses a prefix with only some shards",
    )
    # B4: a crash on the manifest write itself.
    store = MemoryStore()
    store.crash_after_puts = len(SHARDS)
    code = publish_refusal(lambda: publish(store))
    check("B4", code == "checkpoint_upload_failed", str(code))
    check("B5", f"{BASE}/manifest.json" not in store.objects, "no manifest when its write failed")
    # B6: a store that keeps a truncated shard (partial upload acknowledged).
    store = MemoryStore()
    store.truncate_key_containing = "optimizer.pt"
    code = publish_refusal(lambda: publish(store))
    check("B6", code == "checkpoint_shard_unverified", str(code))
    check("B7", f"{BASE}/manifest.json" not in store.objects, "no manifest over a truncated shard")
    # B8: a store whose read-back loses the shard.
    store = MemoryStore()
    store.lose_key_containing = "trainer_state.json"
    code = publish_refusal(lambda: publish(store))
    check("B8", code == "checkpoint_shard_unverified", str(code))
    check("B9", f"{BASE}/manifest.json" not in store.objects, "no manifest over a lost shard")
    # B10: a truncated MANIFEST (non-atomic write) is never resumable.
    store = MemoryStore()
    mkey = publish(store).manifest_key
    store.objects[mkey] = store.objects[mkey][:-10]
    check("B10", refusal(lambda: read(store, mkey)) == "manifest_malformed", "truncated manifest")
    # B11: a store that truncates the manifest on write is caught at publication.
    store = MemoryStore()
    store.truncate_key_containing = "manifest.json"
    code = publish_refusal(lambda: publish(store))
    check("B11", code == "checkpoint_manifest_unverified", str(code))


def suite_c() -> None:
    def fresh() -> tuple[MemoryStore, str]:
        store = MemoryStore()
        return store, publish(store).manifest_key

    store, mkey = fresh()
    del store.objects[f"{BASE}/shards/optimizer.pt"]
    check("C1", refusal(lambda: read(store, mkey)) == "shard_missing", "lost shard")

    store, mkey = fresh()
    store.objects[f"{BASE}/shards/optimizer.pt"] = b"O" * 10
    check("C2", refusal(lambda: read(store, mkey)) == "shard_size_mismatch", "truncated shard")

    store, mkey = fresh()
    store.objects[f"{BASE}/shards/optimizer.pt"] = b"X" * 64
    check("C3", refusal(lambda: read(store, mkey)) == "shard_digest_mismatch", "flipped shard")

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["step"] = 41
    store.objects[mkey] = json.dumps(doc).encode()
    check("C4", refusal(lambda: read(store, mkey)) == "manifest_signature_invalid", "edited step")

    store, mkey = fresh()
    check(
        "C5",
        refusal(lambda: read(store, mkey, signing_key=OTHER_KEY)) == "manifest_signature_invalid",
        "wrong key",
    )

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["complete"] = False
    store.objects[mkey] = resign(doc)
    check(
        "C6", refusal(lambda: read(store, mkey)) == "manifest_incomplete", "signed but incomplete"
    )

    store, mkey = fresh()
    check(
        "C7", refusal(lambda: read(store, mkey, run_id="run-2")) == "manifest_run_mismatch", "run"
    )

    store, mkey = fresh()
    check("C8", refusal(lambda: read(store, mkey, min_epoch=4)) == "manifest_stale_epoch", "epoch")

    store, mkey = fresh()
    store.objects[mkey] = b'{"schema": "x", "schema": "y"}'
    check("C9", refusal(lambda: read(store, mkey)) == "manifest_malformed", "duplicate keys")

    store, mkey = fresh()
    store.objects[mkey] = store.objects[mkey].replace(b'"step": 40', b'"step": NaN')
    check("C10", refusal(lambda: read(store, mkey)) == "manifest_malformed", "non-finite number")

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["shards"][0]["name"] = "../escape"
    store.objects[mkey] = resign(doc)
    check("C11", refusal(lambda: read(store, mkey)) == "manifest_malformed", "unsafe shard name")

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["shards"].append(dict(doc["shards"][0]))
    store.objects[mkey] = resign(doc)
    check("C12", refusal(lambda: read(store, mkey)) == "manifest_malformed", "duplicate shard")

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["shards"] = []
    store.objects[mkey] = resign(doc)
    check("C13", refusal(lambda: read(store, mkey)) == "manifest_malformed", "no shards")

    store, mkey = fresh()
    doc = json.loads(store.objects[mkey])
    doc["shards"][0]["size"] = True
    store.objects[mkey] = resign(doc)
    check("C14", refusal(lambda: read(store, mkey)) == "manifest_malformed", "bool size")

    store, mkey = fresh()
    store.objects[mkey] = b"\xff\xfe not json"
    check("C15", refusal(lambda: read(store, mkey)) == "manifest_malformed", "not json")

    store, mkey = fresh()
    check("C16", refusal(lambda: read(store, mkey + ".none")) == "manifest_missing", "absent")

    store, mkey = fresh()
    check(
        "C17",
        refusal(lambda: read(store, mkey, signing_key=b"short")) == "signing_key_invalid",
        "short key",
    )

    # C18: the real default path with the attack input present: a verified read never returns a
    # checkpoint whose shard differs from its manifest, whatever else is in the store.
    store, mkey = fresh()
    store.objects[f"{BASE}/shards/adapter_model.safetensors"] = b"B" * 100
    check("C18", refusal(lambda: read(store, mkey)) == "shard_digest_mismatch", "same-size swap")


def suite_d() -> None:
    store = MemoryStore()
    first = publish(store)
    before = dict(store.objects)
    code = publish_refusal(lambda: publish(store, shards={**SHARDS, "optimizer.pt": b"Z" * 64}))
    check("D1", code == "checkpoint_shard_exists", str(code))
    check("D2", store.objects == before, "a refused second publication changes nothing")
    check("D3", read(store, first.manifest_key).shards == SHARDS, "the first still reads")

    for cid, bad in (
        ("D4", "../x"),
        ("D5", "a/b"),
        ("D6", ""),
        ("D7", ".."),
        ("D8", "a\x00b"),
        ("D9", "x" * 300),
        ("D10", "a b"),
    ):
        store = MemoryStore()
        code = publish_refusal(functools.partial(publish, store, shards={bad: b"x"}))
        check(cid, code == "checkpoint_input_invalid" and not store.puts, f"{bad!r}: {code}")

    for cid, kw in (
        ("D11", {"step": True}),
        ("D12", {"step": -1}),
        ("D13", {"epoch": -1}),
        ("D14", {"epoch": 1.5}),
        ("D15", {"shards": {}}),
        ("D16", {"shards": {"a": "text"}}),
        ("D17", {"run_id": ""}),
        ("D18", {"prefix": "a/../b"}),
        ("D19", {"prefix": "/abs"}),
        ("D20", {"signing_key": b"short"}),
        ("D21", {"run_id": "bad id"}),
    ):
        store = MemoryStore()
        code = publish_refusal(functools.partial(publish, store, **kw))
        check(cid, code is not None and not store.puts, f"{kw}: {code}")

    store = MemoryStore()
    many = {f"s{i}": b"x" for i in range(1025)}
    code = publish_refusal(lambda: publish(store, shards=many))
    check("D22", code == "checkpoint_input_invalid" and not store.puts, str(code))


def main() -> None:
    suite_a()
    suite_b()
    suite_c()
    suite_d()
    suite_e()
    suite_f()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} FTF-0712-P1 check(s) failed")
        sys.exit(1)
    print("FTF-0712-P1 atomic checkpoints: all checks passed")


if __name__ == "__main__":
    main()
