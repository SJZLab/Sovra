#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
"""FTF-0712-P3 (publisher half) -- in-run checkpoint publication, the v2 manifest and the pointer.

`workers/training/checkpoint_publisher.py` publishes each `checkpoint-<N>` the trainer writes
inside `training-job run`'s beating window. Proven here offline; the store is the real
`S3CheckpointStore` over the FTF-0712-P3 S3 stand-in (SSE-C, conditional writes, windowed reads)
or a plain in-memory store, the pointer an in-memory compare-and-swap (the database guard is
FTF-0712-P2's proof; the real SeaweedFS + PostgreSQL run is
tests/integration/test_ftf_0712_p3_pointer.py):

  ORDER     a stable checkpoint is published (v2 manifest: generation and its FTF-0713 entry,
            signed) and only then is the pointer advanced to it: after checkpoint 4 the head is
            step 4 with the manifest's sha; steps are published in order, each row's previous
            sha the one before
  STABLE    a directory still being written (its files changing between polls) is not
            published until two polls agree
  CHECKS    a checkpoint the content check refuses is not published (`partial_checkpoint`) and
            the pointer stays; the signed entry is the FTF-0713 entry of the files as hashed
  STORE     a truncated acknowledgement and a lost shard leave the pointer where it was
            (`checkpoint_upload_failed`); a file over the cap is `checkpoint_shard_too_large`
  ROTATION  a directory removed or changed while it is published (save_total_limit) is a failed
            publish of that step (`checkpoint_changed_during_publish`), never a crash, never a row
  LEASE     with the lease lost nothing is written; lost between upload and pointer, no row
  POINTER   a refused pointer write (`stale_epoch`) is the step's failure; an unreadable head
            publishes nothing
  READER    `read_through_pointer` reads only the manifest the pointer names and compares its sha:
            a manifest swapped at its key, or published without a pointer row, is never resumable
  OUTCOME   NONE / PUBLISHED / PARTIAL / FAILED with the last step and the first code; a run whose
            publishing fails is still COMPLETED (the outcome never changes the status)
  CONFIG    `publishing_from_environment` refuses missing / invalid store settings, a missing or
            invalid customer key, a missing, unresolvable or short signing-key reference and a
            missing database, each with its reason; `training-job run` with unconfigured
            publishing is BLOCKED `checkpoint_storage_unconfigured` before the lease is read
  CONTEXT   the content check runs in the publisher thread with the trainer-record hook and no
            heartbeat hook (a check child is recorded for the lease and never beats)
  MANIFEST  P1's protocol, v2: generation and entry are signed (an edit is refused), the pointer's
            sha is enforced (`manifest_not_the_pointer`), v1 manifests still read
  FINAL     after the trainer exits, the last checkpoints are published while the run's own thread
            keeps beating the lease; past `final_seconds` the outcome is `checkpoint_publisher_stuck`
            at once (never blocked behind the upload) and the abandoned publication never advances
            the pointer; a lease lost meanwhile is `lease_lost` with no pointer row
  MIGRATION 0076 replaces the pointer guard with 0072's guard changed in exactly two places: the
            lease read FOR SHARE (a release waits for an open pointer insert; an insert that meets
            an uncommitted release reads it released) and `search_path = pg_catalog, public`;
            downgrade restores 0072's guard; the revision id fits alembic_version (32). The live
            two-session proof is tests/integration/test_ftf_0712_p2_pointer.py L7.
  WIRING    `training-job run` builds its publisher with the lease deadline (`lease_alive` is False
            past it), the FTF-0713 content judge (a refused checkpoint is never published and the
            run stays COMPLETED) and the run's own generation (a resumed run publishes generation
            2); a store slow enough to outlast the lease expiry during the final publication
            leaves the run COMPLETED with every checkpoint PUBLISHED

Criterion ids FTF-0712-P3-PUB-<NAME>. Every fault (a copy of the module with one change) must turn
it RED. Run: uv run --no-sync python3 tests/tasks/test_ftf_0712_p3_publish.py
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

from ftf_checkpoint_doubles import MemoryPointer, MemoryStore, RecordingCheckpoints  # noqa: E402
from workers.training import atomic_checkpoints as ac  # noqa: E402
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import (  # noqa: E402
    checkpoint_entry,
)

from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

PUBLISHER = ROOT / "workers" / "training" / "checkpoint_publisher.py"
PUBLISHING = ROOT / "workers" / "training" / "checkpoint_publishing.py"
TRAINING_JOB = ROOT / "workers" / "training" / "training_job.py"
SUPERVISOR = ROOT / "workers" / "training" / "adapters" / "axolotl_adapter" / "supervisor.py"
VERSIONS = ROOT / "apps" / "api" / "alembic" / "versions"
M0072 = VERSIONS / "0072_checkpoint_publications.py"
M0076 = VERSIONS / "0076_checkpoint_pointer_share.py"
FAILURES: list[str] = []
SCRATCH = tempfile.TemporaryDirectory(prefix="ftf0712p3pub-")
ORG = uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111")
JOB = uuid.UUID("33333333-3333-4333-8333-333333333333")
ATTEMPT = uuid.UUID("44444444-4444-4444-8444-444444444444")
KEY = b"k" * 32
CONFIG = {"seed": 7, "sample_packing": False, "dataloader_num_workers": 0}
FILES = {
    "adapter_model.safetensors": b"A" * 300,
    "adapter_config.json": b"{}",
    "optimizer.pt": b"O" * 200,
    "scheduler.pt": b"S" * 20,
    "rng_state.pth": b"R" * 20,
    "trainer_state.json": b'{"global_step": 4}',
    "training_args.bin": b"T" * 10,
}


def check(cid: str, description: str, condition: bool) -> None:
    if condition:
        print(f"ok   [{cid}] {description}")
    else:
        FAILURES.append(f"[{cid}] {description}")
        print(f"FAIL [{cid}] {description}")


def load(path: Path, source: str | None = None) -> Any:
    if source is not None:
        copy = Path(tempfile.mkdtemp(dir=SCRATCH.name)) / path.name
        copy.write_text(source, encoding="utf-8")
        path = copy
    name = f"pub_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def output() -> Path:
    out = Path(tempfile.mkdtemp(dir=SCRATCH.name)) / "output"
    out.mkdir()
    return out


def write_checkpoint(out: Path, step: int, files: dict[str, bytes] | None = None) -> Path:
    directory = out / f"checkpoint-{step}"
    directory.mkdir()
    for name, data in (files or FILES).items():
        (directory / name).write_bytes(data)
    return directory


class World:
    """One publisher over a store and a pointer; `content` is the content check's behaviour."""

    def __init__(self, pub: Any, *, store: Any = None, pointer: Any = None, **over: Any) -> None:
        self.out = output()
        self.store = store if store is not None else MemoryStore()
        self.pointer = pointer if pointer is not None else MemoryPointer()
        self.checked: list[int] = []
        self.alive = True
        self.on_check: Callable[[int, Path], None] | None = None
        kwargs: dict[str, Any] = {
            "store": self.store,
            "pointer": self.pointer,
            "signing_key": KEY,
            "organization_id": ORG,
            "job_id": JOB,
            "attempt_id": ATTEMPT,
            "generation": 1,
            "fencing_epoch": 3,
            "output_directory": self.out,
            "entry_for": lambda step, files: checkpoint_entry(step, files, CONFIG),
            "content_check": self._check,
            "lease_alive": lambda: self.alive,
            "poll_seconds": 0.01,
        }
        kwargs.update(over)
        self.publisher = pub.CheckpointPublisher(**kwargs)

    def _check(self, step: int, directory: Path) -> None:
        self.checked.append(step)
        if self.on_check is not None:
            self.on_check(step, directory)

    def settle(self) -> None:
        self.publisher.poll()
        self.publisher.poll()


def _code(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return str(getattr(exc, "code", type(exc).__name__))
    return None


# -- criteria ------------------------------------------------------------------------------------


def order_problems(pub: Any) -> list[str]:
    found: list[str] = []
    calls: list[str] = []

    class Tracing(MemoryStore):
        def put(self, key: str, data: bytes) -> None:
            calls.append("put:" + key.rsplit("/", 1)[-1])
            super().put(key, data)

    class TracingPointer(MemoryPointer):
        def advance(self, **row: Any) -> None:
            calls.append("pointer")
            super().advance(**row)

    w = World(pub, store=Tracing(), pointer=TracingPointer())
    write_checkpoint(w.out, 4)
    w.settle()
    if len(w.pointer.rows) != 1:
        return [f"after checkpoint 4 the pointer has {len(w.pointer.rows)} rows"]
    row = w.pointer.rows[0]
    prefix = f"organizations/{ORG}/checkpoints/{JOB}/1/{ATTEMPT}/step-4"
    manifest = w.store.objects.get(f"{prefix}/manifest.json")
    if row["step"] != 4 or row["manifest_prefix"] != prefix or manifest is None:
        found.append(f"the head is not step 4 at its prefix ({row})")
    elif row["manifest_sha256"] != hashlib.sha256(manifest).hexdigest():
        found.append("the head's sha is not the stored manifest's")
    if calls.index("pointer") < calls.index("put:manifest.json"):
        found.append("the pointer advanced before the manifest was written")
    if calls[-1] != "pointer":
        found.append("something was written after the pointer")
    document = json.loads(manifest or b"{}")
    if document.get("schema") != ac.MANIFEST_SCHEMA_V2 or document.get("generation") != 1:
        found.append("the manifest is not v2 with the generation")
    write_checkpoint(w.out, 8)
    write_checkpoint(w.out, 6)
    w.settle()
    steps = [r["step"] for r in w.pointer.rows]
    if steps != [4, 6, 8]:
        found.append(f"steps published out of order: {steps}")
    if w.pointer.rows[1]["previous_manifest_sha256"] != w.pointer.rows[0]["manifest_sha256"]:
        found.append("a row's previous sha is not the head before it")
    return found


def stable_problems(pub: Any) -> list[str]:
    found: list[str] = []
    w = World(pub)
    directory = write_checkpoint(w.out, 4)
    w.publisher.poll()
    (directory / "optimizer.pt").write_bytes(b"O" * 250)  # still being written
    w.publisher.poll()
    if w.pointer.rows or w.checked:
        found.append("a directory still being written was published or checked")
    w.publisher.poll()
    if [r["step"] for r in w.pointer.rows] != [4]:
        found.append("a stable directory was not published after two agreeing polls")
    return found


def checks_problems(pub: Any) -> list[str]:
    found: list[str] = []
    w = World(pub)

    class Refused(Exception):
        code = "partial_checkpoint"

    def refuse(step: int, directory: Path) -> None:
        raise Refused

    w.on_check = refuse
    write_checkpoint(w.out, 4)
    w.settle()
    if w.pointer.rows or any(k.endswith("manifest.json") for k in w.store.objects):
        found.append("a refused checkpoint was published")
    if w.publisher.outcome().code != "partial_checkpoint":
        found.append(f"the refusal is {w.publisher.outcome().code}")
    ok = World(pub)
    write_checkpoint(ok.out, 4)
    ok.settle()
    if ok.checked != [4]:
        found.append("the content check did not run on the published checkpoint")
    prefix = ok.pointer.rows[0]["manifest_prefix"] if ok.pointer.rows else ""
    document = json.loads(ok.store.objects.get(f"{prefix}/manifest.json", b"{}"))
    files = [
        [name, len(data), hashlib.sha256(data).hexdigest()] for name, data in sorted(FILES.items())
    ]
    if document.get("checkpoint") != checkpoint_entry(4, files, CONFIG):
        found.append("the signed entry is not the FTF-0713 entry of the files")
    return found


def _s3_store(**knobs: Any) -> Any:
    t3 = load(ROOT / "tests" / "tasks" / "test_ftf_0712_p3.py")
    s3 = t3.FakeS3()
    for name, value in knobs.items():
        setattr(s3, name, value)
    cos = load(ROOT / "workers" / "training" / "checkpoint_object_store.py")
    return cos.S3CheckpointStore(t3.storage(cos), ORG, client=s3), s3


def store_problems(pub: Any) -> list[str]:
    found: list[str] = []
    for label, knob in (
        ("a truncated acknowledgement", "truncate_put"),
        ("a lost shard", "lose_after_put"),
    ):
        store, _s3 = _s3_store(**{knob: True})
        w = World(pub, store=store)
        write_checkpoint(w.out, 4)
        w.settle()
        if w.pointer.rows:
            found.append(f"{label} advanced the pointer")
        if w.publisher.outcome().code != "checkpoint_upload_failed":
            found.append(f"{label}: {w.publisher.outcome().code}")
    store, s3 = _s3_store()
    good = World(pub, store=store)
    write_checkpoint(good.out, 4)
    good.settle()
    if [r["step"] for r in good.pointer.rows] != [4]:
        found.append(f"a good store does not publish ({good.publisher.outcome()})")
    capped = World(pub, max_shard_bytes=100)
    write_checkpoint(capped.out, 4)
    capped.settle()
    if capped.pointer.rows or capped.publisher.outcome().code != "checkpoint_shard_too_large":
        found.append(f"a shard over the cap: {capped.publisher.outcome().code}")
    return found


def _on_dir(action: Callable[[Path], object]) -> Callable[[int, Path], None]:
    def run(_step: int, directory: Path) -> None:
        action(directory)

    return run


def rotation_problems(pub: Any) -> list[str]:
    found: list[str] = []
    for label, action in (
        ("removed during the check", lambda d: shutil.rmtree(d)),
        (
            "a file rewritten during the check",
            lambda d: (d / "optimizer.pt").write_bytes(b"X" * 200),
        ),
    ):
        w = World(pub)
        w.on_check = _on_dir(action)
        write_checkpoint(w.out, 4)
        try:
            w.settle()
        except Exception as exc:  # noqa: BLE001
            found.append(f"{label}: crashed ({type(exc).__name__})")
            continue
        if w.pointer.rows:
            found.append(f"{label}: the pointer advanced")
        if w.publisher.outcome().code != "checkpoint_changed_during_publish":
            found.append(f"{label}: {w.publisher.outcome().code}")
    # the check fails BECAUSE the directory was rotated away: reported as changed, not refused
    w = World(pub)

    def rotate_then_refuse(step: int, d: Path) -> None:
        shutil.rmtree(d)
        raise RuntimeError("check child found no files")

    w.on_check = rotate_then_refuse
    write_checkpoint(w.out, 4)
    w.settle()
    if w.publisher.outcome().code != "checkpoint_changed_during_publish":
        found.append(f"a check failing on a rotated directory: {w.publisher.outcome().code}")
    # a file changed after it was uploaded (only the post-upload snapshot sees it)
    w = World(pub)

    class Rotating(MemoryStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            target = w.out / "checkpoint-4" / "adapter_model.safetensors"
            if key.endswith("manifest.json") and target.exists():
                target.write_bytes(b"Z" * 300)

    w.store = w.publisher._store = Rotating()
    write_checkpoint(w.out, 4)
    w.settle()
    if w.pointer.rows or w.publisher.outcome().code != "checkpoint_changed_during_publish":
        found.append(
            f"changed after upload: {w.publisher.outcome().code}, rows {len(w.pointer.rows)}"
        )
    # a later shard rewritten with the same size and mtime (only the shard re-verification sees it)
    w2 = World(pub)

    class Sneaky(MemoryStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            target = w2.out / "checkpoint-4" / "training_args.bin"
            if key.endswith("adapter_config.json") and target.exists():
                info = target.stat()
                target.write_bytes(b"Q" * info.st_size)
                os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))

    w2.store = w2.publisher._store = Sneaky()
    write_checkpoint(w2.out, 4)
    w2.settle()
    if w2.pointer.rows or w2.publisher.outcome().code != "checkpoint_changed_during_publish":
        found.append(
            f"a same-size rewrite: {w2.publisher.outcome().code}, rows {len(w2.pointer.rows)}"
        )
    return found


def lease_problems(pub: Any) -> list[str]:
    found: list[str] = []
    w = World(pub)
    w.alive = False
    write_checkpoint(w.out, 4)
    w.settle()
    if w.store.objects or w.pointer.rows or w.publisher.outcome().code != "lease_lost":
        found.append("with the lease lost something was written")
    late = World(pub)

    class LosesLease(MemoryStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            if key.endswith("manifest.json"):
                late.alive = False

    late.store = late.publisher._store = LosesLease()
    write_checkpoint(late.out, 4)
    late.settle()
    if late.pointer.rows or late.publisher.outcome().code != "lease_lost":
        found.append("a lease lost after the upload still advanced the pointer")
    return found


def pointer_problems(pub: Any) -> list[str]:
    found: list[str] = []

    class Refusing(MemoryPointer):
        def advance(self, **row: Any) -> None:
            raise pub.PointerRefused("stale_epoch")

    w = World(pub, pointer=Refusing())
    write_checkpoint(w.out, 4)
    w.settle()
    if w.publisher.outcome().code != "stale_epoch" or w.publisher.outcome().status != "FAILED":
        found.append(f"a refused pointer write: {w.publisher.outcome()}")

    class Unreadable(MemoryPointer):
        def head_sha256(self) -> str | None:
            raise ConnectionError("db down")

    u = World(pub, pointer=Unreadable())
    write_checkpoint(u.out, 4)
    u.settle()
    if u.store.objects or u.publisher.outcome().code != "pointer_unavailable":
        found.append(f"an unreadable head: {u.publisher.outcome()}")
    resumed = MemoryPointer()
    resumed.rows.append({"manifest_sha256": "e" * 64})
    r = World(pub, pointer=resumed)
    write_checkpoint(r.out, 4)
    r.settle()
    if len(resumed.rows) != 2 or resumed.rows[1]["previous_manifest_sha256"] != "e" * 64:
        found.append("the first row does not chain from the existing head")
    return found


def reader_problems(pub: Any) -> list[str]:
    found: list[str] = []
    w = World(pub)
    write_checkpoint(w.out, 4)
    w.settle()
    row = w.pointer.rows[0]
    got = pub.read_through_pointer(
        store=w.store,
        manifest_prefix=row["manifest_prefix"],
        manifest_sha256=row["manifest_sha256"],
        run_id=str(JOB),
        min_epoch=3,
        signing_key=KEY,
    )
    if got.step != 4 or got.generation != 1 or dict(got.shards) != FILES:
        found.append("the pointer's checkpoint does not read back whole")
    # another manifest, validly signed, swapped in at the pointer's key
    other = MemoryStore()
    ac.publish_checkpoint(
        store=other, prefix=row["manifest_prefix"], run_id=str(JOB), step=4, epoch=9,
        shards=FILES, signing_key=KEY, generation=1, checkpoint={"step": 4},
    )  # fmt: skip
    swapped = MemoryStore()
    swapped.objects = {**w.store.objects}
    key = f"{row['manifest_prefix']}/manifest.json"
    swapped.objects[key] = other.objects[key]
    code = _code(
        lambda: pub.read_through_pointer(
            store=swapped, manifest_prefix=row["manifest_prefix"],
            manifest_sha256=row["manifest_sha256"], run_id=str(JOB), min_epoch=3, signing_key=KEY,
        )
    )  # fmt: skip
    if code != "manifest_not_the_pointer":
        found.append(f"a swapped manifest: {code}")
    if (
        _code(
            lambda: pub.read_through_pointer(
                store=w.store,
                manifest_prefix=row["manifest_prefix"],
                manifest_sha256=None,
                run_id=str(JOB),
                min_epoch=3,
                signing_key=KEY,
            )
        )
        != "no_pointer"
    ):  # noqa: E501
        found.append("a read without a pointer row is not refused")
    return found


def outcome_problems(pub: Any) -> list[str]:
    found: list[str] = []
    none = World(pub)
    none.settle()
    if none.publisher.outcome().status != "NONE":
        found.append("nothing written is not NONE")
    full = World(pub)
    write_checkpoint(full.out, 4)
    full.settle()
    o = full.publisher.outcome()
    if (o.status, o.last_step, o.code, o.published) != ("PUBLISHED", 4, None, 1):
        found.append(f"one published: {o}")
    part = World(pub)
    write_checkpoint(part.out, 4)
    part.settle()
    part.on_check = lambda step, d: (_ for _ in ()).throw(RuntimeError("refused"))
    write_checkpoint(part.out, 8)
    part.settle()
    o = part.publisher.outcome()
    if o.status != "PARTIAL" or o.last_step != 4 or o.code is None:
        found.append(f"one published, one failed: {o}")
    return found


def context_problems(pub: Any) -> list[str]:
    from workers.training import worker_heartbeat as wh

    found: list[str] = []
    seen: list[tuple[Any, Any]] = []
    w = World(pub)
    w.on_check = lambda step, d: seen.append((wh.RUN_TRAINER_RECORD.get(), wh.RUN_HEARTBEAT.get()))
    recorder = object()
    heartbeat = (lambda: True, 1.0, lambda: 9e9)
    token_r = wh.RUN_TRAINER_RECORD.set(recorder)  # type: ignore[arg-type]
    token_h = wh.RUN_HEARTBEAT.set(heartbeat)
    try:
        with w.publisher.watching():
            write_checkpoint(w.out, 4)
            done = threading.Event()
            for _ in range(200):
                if w.pointer.rows:
                    break
                done.wait(0.01)
    finally:
        wh.RUN_HEARTBEAT.reset(token_h)
        wh.RUN_TRAINER_RECORD.reset(token_r)
    if not seen:
        return ["the content check never ran in the publisher"]
    if seen[0][0] is not recorder:
        found.append("the check child would not be recorded for the lease")
    if seen[0][1] is not None:
        found.append("the publisher thread would beat")
    return found


def manifest_problems(pub: Any) -> list[str]:
    found: list[str] = []
    store = MemoryStore()
    published = ac.publish_checkpoint(
        store=store, prefix="p/step-4", run_id="r", step=4, epoch=1, shards={"a": b"1"},
        signing_key=KEY, generation=2, checkpoint={"step": 4},
    )  # fmt: skip
    got = ac.read_checkpoint(
        store=store, prefix="p/step-4", run_id="r", min_epoch=1, signing_key=KEY,
        expected_manifest_sha256=published.manifest_sha256,
    )  # fmt: skip
    if got.generation != 2 or dict(got.checkpoint or {}) != {"step": 4}:
        found.append("v2 does not round-trip")
    doc = json.loads(store.objects["p/step-4/manifest.json"])
    doc["generation"] = 3
    store.objects["p/step-4/manifest.json"] = json.dumps(doc).encode()
    if (
        _code(
            lambda: ac.read_checkpoint(
                store=store, prefix="p/step-4", run_id="r", min_epoch=1, signing_key=KEY
            )
        )
        != "manifest_signature_invalid"
    ):  # noqa: E501
        found.append("an edited generation is accepted")
    if (
        _code(
            lambda: ac.read_checkpoint(
                store=store,
                prefix="p/step-4",
                run_id="r",
                min_epoch=1,
                signing_key=KEY,
                expected_manifest_sha256=published.manifest_sha256,
            )
        )
        != "manifest_not_the_pointer"
    ):  # noqa: E501
        found.append("a manifest that is not the pointer's is read")
    if (
        _code(
            lambda: ac.read_checkpoint(
                store=store,
                prefix="p/step-4",
                run_id="r",
                min_epoch=1,
                signing_key=KEY,
                expected_manifest_sha256="x",
            )
        )
        != "expected_manifest_sha256_invalid"
    ):  # noqa: E501
        found.append("a malformed pointer sha is accepted")
    v1 = MemoryStore()
    ac.publish_checkpoint(
        store=v1, prefix="q", run_id="r", step=1, epoch=1, shards={"a": b"1"}, signing_key=KEY
    )  # noqa: E501
    if (
        ac.read_checkpoint(
            store=v1, prefix="q", run_id="r", min_epoch=1, signing_key=KEY
        ).generation
        is not None
    ):  # noqa: E501
        found.append("a v1 manifest is not read as v1")
    if (
        _code(
            lambda: ac.publish_checkpoint(
                store=MemoryStore(),
                prefix="z",
                run_id="r",
                step=1,
                epoch=1,
                shards={"a": b"1"},
                signing_key=KEY,
                generation=1,
            )
        )
        != "checkpoint_input_invalid"
    ):  # noqa: E501
        found.append("a generation without its entry is accepted")
    return found


def snapshot_problems(pub: Any) -> list[str]:
    """Only a plain directory of plain files is ever published: anything else, once stable, is the
    step's failure (`checkpoint_not_plain_files`); an empty one is not published either. An
    unexpected error while a step is published is that step's failure, and the next publishes."""
    found: list[str] = []
    for label, build in (
        ("a symlinked checkpoint directory", "symlink_dir"),
        ("a symlink inside the checkpoint", "symlink_file"),
        ("a subdirectory inside the checkpoint", "subdir"),
        ("an empty checkpoint directory", "empty"),
    ):
        w = World(pub)
        if build == "symlink_dir":
            real = write_checkpoint(w.out.parent, 4)
            (w.out / "checkpoint-4").symlink_to(real, target_is_directory=True)
        elif build == "empty":
            (w.out / "checkpoint-4").mkdir()
        else:
            d = write_checkpoint(w.out, 4)
            if build == "symlink_file":
                (d / "extra.bin").symlink_to(d / "optimizer.pt")
            else:
                (d / "nested").mkdir()
        w.settle()
        w.settle()
        if w.pointer.rows or w.store.objects or w.checked:
            found.append(f"{label} was published or checked")
        want = ("NONE", None) if build == "empty" else ("FAILED", "checkpoint_not_plain_files")
        outcome = w.publisher.outcome()
        if (outcome.status, outcome.code) != want:
            found.append(f"{label}: {outcome}")
    entries: list[int] = []

    def entry_for(step: int, files: Any) -> Any:
        entries.append(step)
        if step == 4:
            raise RuntimeError("unexpected")
        return checkpoint_entry(step, files, CONFIG)

    w = World(pub, entry_for=entry_for)
    write_checkpoint(w.out, 4)
    write_checkpoint(w.out, 8)
    try:
        w.settle()
    except Exception as exc:  # noqa: BLE001
        found.append(f"an unexpected error escaped the poll: {exc!r}")
    outcome = w.publisher.outcome()
    if (outcome.status, outcome.code, [r["step"] for r in w.pointer.rows]) != (
        "PARTIAL",
        "checkpoint_publish_failed",
        [8],
    ):
        found.append(
            f"an unexpected error while step 4 is published: {outcome} {len(w.pointer.rows)} rows"
        )
    return found


def gone_problems(pub: Any) -> list[str]:
    """A file gone while it is hashed or read, or changed while hashed: the step's failure."""
    found: list[str] = []
    w = World(pub)

    class Deleting(MemoryStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            target = w.out / "checkpoint-4" / "training_args.bin"
            if key.endswith("adapter_config.json") and target.exists():
                target.unlink()

    w.store = w.publisher._store = Deleting()
    write_checkpoint(w.out, 4)
    try:
        w.settle()
    except Exception as exc:  # noqa: BLE001
        return [f"a file gone during the upload crashed ({type(exc).__name__})"]
    if w.pointer.rows or w.publisher.outcome().code != "checkpoint_changed_during_publish":
        found.append(f"a file gone during the upload: {w.publisher.outcome()}")
    real_hash = pub._sha256_file
    for label, action in (
        ("a file gone while hashed", lambda d: (d / "training_args.bin").unlink()),
        ("a file grown while hashed", lambda d: (d / "training_args.bin").write_bytes(b"T" * 99)),
    ):
        w = World(pub)
        directory = write_checkpoint(w.out, 4)
        fired: list[bool] = []

        def hashing(
            path: Path,
            a: Callable[[Path], object] = action,
            fired: list[bool] = fired,
            directory: Path = directory,
        ) -> str:
            if not fired:
                fired.append(True)
                a(directory)
            return real_hash(path)

        pub._sha256_file = hashing
        try:
            w.settle()
        except Exception as exc:  # noqa: BLE001
            found.append(f"{label}: crashed ({type(exc).__name__})")
            continue
        finally:
            pub._sha256_file = real_hash
        if w.pointer.rows or w.publisher.outcome().code != "checkpoint_changed_during_publish":
            found.append(f"{label}: {w.publisher.outcome()}")
    # the reader's epoch floor; a pointer that raises anything is pointer_unavailable
    w = World(pub)
    write_checkpoint(w.out, 4)
    w.settle()
    row = w.pointer.rows[0] if w.pointer.rows else None
    if row is not None:
        code = _code(
            lambda: pub.read_through_pointer(
                store=w.store, manifest_prefix=row["manifest_prefix"],
                manifest_sha256=row["manifest_sha256"], run_id=str(JOB), min_epoch=4, signing_key=KEY,
            )
        )  # fmt: skip
        if code != "manifest_stale_epoch":
            found.append(f"a manifest below the epoch floor: {code}")

    class Raising(MemoryPointer):
        def advance(self, **row: Any) -> None:
            raise ConnectionError("down")

    r = World(pub, pointer=Raising())
    write_checkpoint(r.out, 4)
    try:
        r.settle()
    except Exception as exc:  # noqa: BLE001
        return [*found, f"a raising pointer crashed ({type(exc).__name__})"]
    if r.publisher.outcome().code != "pointer_unavailable":
        found.append(f"a raising pointer: {r.publisher.outcome()}")
    return found


def _recording(log: list[Any], answer: Any) -> Callable[..., Any]:
    """A stand-in that records its first argument and answers `answer`."""

    def call(first: Any, *_rest: Any, **_kw: Any) -> Any:
        log.append(first)
        return answer

    return call


class _Session:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.log.append("closed")

    def commit(self) -> None:
        self.log.append("commit")


def publishing_problems(_pub: Any, cp: Any = None) -> list[str]:
    """The SQL pointer port, the publisher factory and the environment's success path."""
    import packages.security.boundary_database as boundary
    from workers.training.checkpoint_object_store import S3CheckpointStore
    from workers.training.checkpoint_publisher import PointerRefused as RealPointerRefused

    import app.auth.tenant_isolation_query_guards as guards
    import app.db.tenant_context as tenant
    import app.training.checkpoint_pointer_store as store_module

    cp = cp if cp is not None else load(PUBLISHING)
    found: list[str] = []
    log: list[str] = []
    calls: list[dict[str, Any]] = []
    head_value: list[Any] = [None]

    def head(session: Any, context: Any, job: Any) -> Any:
        calls.append({"head": job, "org": context.organization_id})
        return head_value[0]

    def advance(session: Any, context: Any, **kwargs: Any) -> Any:
        calls.append({"advance": kwargs, "org": context.organization_id})
        if kwargs["step"] == 99:
            raise store_module.CheckpointPointerError("stale_epoch")
        return None

    lease = uuid.uuid4()
    pointer = cp.SqlCheckpointPointer(
        lambda: None, organization_id=ORG, project_id=JOB, job_id=ATTEMPT, lease_id=lease,
        holder_ref="h", fencing_epoch=5, request_id="req-1",
    )  # fmt: skip
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            _patched(tenant, "tenant_scoped_session_for", lambda f, c: _Session(log))
        )
        stack.enter_context(_patched(store_module, "checkpoint_head", head))
        stack.enter_context(_patched(store_module, "advance_pointer", advance))
        if pointer.head_sha256() is not None:
            found.append("no head is not None")
        head_value[0] = type("H", (), {"manifest_sha256": "f" * 64})()
        if pointer.head_sha256() != "f" * 64:
            found.append("the head's sha is not returned")
        pointer.advance(
            generation=2,
            step=8,
            manifest_prefix="p",
            manifest_sha256="a" * 64,
            previous_manifest_sha256="b" * 64,
        )  # noqa: E501
        try:
            pointer.advance(
                generation=2,
                step=99,
                manifest_prefix="p",
                manifest_sha256="a" * 64,
                previous_manifest_sha256=None,
            )  # noqa: E501
            found.append("a refused pointer write is not raised")
        except RealPointerRefused as refused:
            if refused.code != "stale_epoch":
                found.append(f"a refused pointer write: {refused.code}")
    sent = [c["advance"] for c in calls if "advance" in c]
    expected = {
        "project_id": JOB, "job_id": ATTEMPT, "lease_id": lease, "holder_ref": "h", "fencing_epoch": 5,
        "generation": 2, "step": 8, "manifest_prefix": "p", "manifest_sha256": "a" * 64,
        "previous_manifest_sha256": "b" * 64,
    }  # fmt: skip
    if not sent or {k: v for k, v in sent[0].items() if k != "actor"} != expected:
        found.append(f"the pointer write sends {sent[:1]}")
    elif sent[0]["actor"].request_id != "req-1" or sent[0]["actor"].actor_type != "worker":
        found.append("the pointer write's actor is not this worker's request")
    if [c.get("org") for c in calls] != [ORG] * len(calls) or log.count("commit") != 1:
        found.append(
            f"the pointer's sessions are not this organization's, or not committed once ({log})"
        )
    # the factory hands every value to the publisher, over the real store and pointer
    storage = load(ROOT / "workers" / "training" / "checkpoint_object_store.py").CheckpointStorage(
        endpoint=S3Endpoint("http", "localhost", 8333), credentials=S3Credentials("a", "s" * 8),
        bucket="sovra-checkpoints", sse_c_key=b"k" * 32,
    )  # fmt: skip
    publishing = cp.CheckpointPublishing(
        storage=storage, signing_key=KEY, session_factory=lambda: None, request_id="req-2"
    )  # noqa: E501

    def entry(step: int, files: Any) -> dict[str, Any]:
        return {}

    def check_(step: int, directory: Path) -> None:
        return None

    def alive() -> bool:
        return True

    out = output()
    made = publishing.publisher(
        organization_id=ORG, project_id=JOB, job_id=ATTEMPT, lease_id=lease, holder_ref="h2",
        fencing_epoch=6, generation=3, attempt_id=JOB, output_directory=out, entry_for=entry,
        content_check=check_, lease_alive=alive, poll_seconds=7.0,
    )  # fmt: skip
    wired = (
        made._org, made._job, made._attempt, made._generation, made._epoch, made._output,
        made._entry_for, made._content_check, made._lease_alive, made._poll, made._key,
    )  # fmt: skip
    if wired != (ORG, ATTEMPT, JOB, 3, 6, out, entry, check_, alive, 7.0, KEY):
        found.append(f"the publisher is not built with the run's values ({wired})")
    if (
        type(made._store).__name__ != S3CheckpointStore.__name__
        or made._store._storage is not storage
    ):
        found.append("the publisher's store is not the checkpoint bucket's")
    p = made._pointer
    if (p._org, p._project, p._job, p._lease, p._holder, p._epoch, p._request_id) != (
        ORG,
        JOB,
        ATTEMPT,
        lease,
        "h2",
        6,
        "req-2",
    ):  # noqa: E501
        found.append("the publisher's pointer is not this lease's")
    # the environment: whitespace trimmed, port bounds, the success path
    import base64

    env = {
        **{
            var: f" {v} "
            for var, v in zip(
                cp.ENV_VARS.values(),
                ["http", "localhost", "65535", "us-east-1", "a", "s" * 8, "sovra-checkpoints"],
                strict=True,
            )
        },  # noqa: E501
        cp.SSE_C_KEY_ENV: " " + base64.b64encode(b"k" * 32).decode() + " ",
        cp.SIGNING_KEY_REF_ENV: " openbao://x ",
        "SOVRA_DATABASE_URL": " postgresql+psycopg://u@localhost:1/db ",
    }
    engines: list[Any] = []
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            _patched(
                boundary,
                "create_platform_engine",
                _recording(engines, object()),
            )
        )  # noqa: E501
        stack.enter_context(
            _patched(
                guards, "install_tenant_pool_reset_guard", lambda engine: engines.append("guarded")
            )
        )  # noqa: E501
        got = cp.publishing_from_environment(
            env, request_id="req-3", resolve_signing_key=lambda e: b"s" * 32
        )  # noqa: E501
    if not isinstance(got, cp.CheckpointPublishing):
        found.append(f"a padded, valid environment is refused ({got})")
    else:
        if (got.storage.endpoint.port, got.storage.bucket, got.storage.endpoint.host) != (
            65535,
            "sovra-checkpoints",
            "localhost",
        ):  # noqa: E501
            found.append("the storage is not the environment's")
        if got.signing_key != b"s" * 32 or got.request_id != "req-3" or got.session_factory is None:
            found.append("the publishing is not built with its key, request and sessions")
        if engines != ["postgresql+psycopg://u@localhost:1/db", "guarded"]:
            found.append(f"the database engine is not the environment's, guarded ({engines})")
    for port in ("0", "65536"):
        bad = {**env, cp.ENV_VARS["port"]: port}
        got = cp.publishing_from_environment(
            bad, request_id="r", resolve_signing_key=lambda e: b"s" * 32
        )  # noqa: E501
        if getattr(got, "reason", None) != "object_store_settings_invalid":
            found.append(f"port {port} is accepted")
    with contextlib.ExitStack() as stack:
        import packages.litellm_client.secret_manager_integration as smi

        seen: list[str] = []
        stack.enter_context(_patched(smi, "resolve_secret_ref", _recording(seen, "x" * 40)))  # noqa: E501
        stack.enter_context(_patched(smi.OpenBaoConfig, "from_env", staticmethod(lambda e: None)))
        cp._resolve_signing_key({cp.SIGNING_KEY_REF_ENV: " openbao://x "})
        if seen != ["openbao://x"]:
            found.append(f"the signing reference is not trimmed ({seen})")
    return found


def config_problems(_pub: Any, cp: Any = None) -> list[str]:
    import base64

    cp = cp if cp is not None else load(PUBLISHING)
    found: list[str] = []
    good = {
        **{
            var: v
            for var, v in zip(
                cp.ENV_VARS.values(),
                ["http", "localhost", "8333", "us-east-1", "a", "s" * 8, "sovra-checkpoints"],
                strict=True,
            )
        },  # noqa: E501
        cp.SSE_C_KEY_ENV: base64.b64encode(b"k" * 32).decode(),
        cp.SIGNING_KEY_REF_ENV: "openbao://secret/data/ckpt#key",
    }

    def reason(env: dict[str, str], key: bytes | str = b"s" * 32) -> str | None:
        got = cp.publishing_from_environment(
            env,
            request_id="r",
            resolve_signing_key=lambda e: key
            if e.get(cp.SIGNING_KEY_REF_ENV)
            else "signing_key_ref_missing",
        )  # noqa: E501
        return getattr(got, "reason", None)

    cases: list[tuple[str, dict[str, str], bytes | str, str]] = [
        (
            "no bucket",
            {k: v for k, v in good.items() if k != cp.ENV_VARS["bucket"]},
            b"s" * 32,
            "object_store_settings_missing",
        ),  # noqa: E501
        (
            "a bad scheme",
            {**good, cp.ENV_VARS["scheme"]: "ftp"},
            b"s" * 32,
            "object_store_settings_invalid",
        ),  # noqa: E501
        (
            "a bad port",
            {**good, cp.ENV_VARS["port"]: "99999"},
            b"s" * 32,
            "object_store_settings_invalid",
        ),  # noqa: E501
        (
            "a bad bucket",
            {**good, cp.ENV_VARS["bucket"]: "A_B"},
            b"s" * 32,
            "object_store_settings_invalid",
        ),  # noqa: E501
        (
            "no customer key",
            {k: v for k, v in good.items() if k != cp.SSE_C_KEY_ENV},
            b"s" * 32,
            "checkpoint_key_missing",
        ),  # noqa: E501
        (
            "a short customer key",
            {**good, cp.SSE_C_KEY_ENV: base64.b64encode(b"k" * 31).decode()},
            b"s" * 32,
            "checkpoint_key_invalid",
        ),  # noqa: E501
        (
            "a non-base64 customer key",
            {**good, cp.SSE_C_KEY_ENV: "!!"},
            b"s" * 32,
            "checkpoint_key_invalid",
        ),  # noqa: E501
        (
            "no signing reference",
            {k: v for k, v in good.items() if k != cp.SIGNING_KEY_REF_ENV},
            b"s" * 32,
            "signing_key_ref_missing",
        ),  # noqa: E501
        ("an unresolved reference", good, "signing_key_unresolved", "signing_key_unresolved"),
        ("no database", good, b"s" * 32, "database_not_configured"),
    ]
    for label, env, key, want in cases:
        got = reason(env, key)
        if got != want:
            found.append(f"{label}: {got} (want {want})")
    env_ref = {cp.SIGNING_KEY_REF_ENV: "openbao://x"}
    with contextlib.ExitStack() as stack:
        import packages.litellm_client.secret_manager_integration as smi

        stack.enter_context(_patched(smi, "resolve_secret_ref", lambda ref, config: "short"))
        stack.enter_context(_patched(smi.OpenBaoConfig, "from_env", staticmethod(lambda env: None)))
        if cp._resolve_signing_key(env_ref) != "signing_key_too_short":
            found.append("a short signing key is accepted")
        stack.enter_context(_patched(smi, "resolve_secret_ref", lambda ref, config: "x" * 40))
        if cp._resolve_signing_key(env_ref) != b"x" * 40:
            found.append("a good signing reference does not resolve")
        stack.enter_context(_patched(smi, "resolve_secret_ref", _raise))
        if cp._resolve_signing_key(env_ref) != "signing_key_unresolved":
            found.append("a failing secret manager is not signing_key_unresolved")
    if cp._resolve_signing_key({}) != "signing_key_ref_missing":
        found.append("a missing reference is not signing_key_ref_missing")
    return found


def _raise(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("down")


@contextlib.contextmanager
def _patched(target: Any, name: str, value: Any) -> Any:
    old = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, old)


def run_problems(_pub: Any) -> list[str]:
    """`training-job run`: BLOCKED before the lease read when publishing is unconfigured; a run
    whose publishing fails is still COMPLETED with the failure in `checkpoints`."""
    spec = importlib.util.spec_from_file_location(
        "t4_pub", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py"
    )
    assert spec and spec.loader
    t4: Any = importlib.util.module_from_spec(spec)
    sys.modules["t4_pub"] = t4
    spec.loader.exec_module(t4)
    from workers.training import training_job as tj
    from workers.training.checkpoint_publisher import CheckpointsUnconfigured

    found: list[str] = []
    _c, job, digest = t4.compiled()
    store = t4.Store()
    outcome = tj.run_compiled_job(
        tj.JobRequest(
            organization_id=uuid.UUID(t4.ORG), project_id=t4.PROJECT, job_id=t4.JOB,
            lease_id=t4.LEASE, holder_ref=t4.HOLDER, worker_id=t4.WORKER, job_directory=job,
            inputs_sha256=digest, device="cpu",
        ),
        server_key=t4.KEY, store=store, leased_device_uuid=lambda: None, profiles=lambda: None,
        interpreter="/nonexistent", packager=t4.RecordingPackager(),
        checkpoints=CheckpointsUnconfigured("checkpoint_key_missing"),
    )  # fmt: skip
    if (outcome.status, outcome.code, outcome.reason) != (
        "BLOCKED",
        "checkpoint_storage_unconfigured",
        "checkpoint_key_missing",
    ):  # noqa: E501
        found.append(f"unconfigured publishing: {outcome}")
    if store.asked or store.beats:
        found.append("unconfigured publishing still read the lease")

    class FailingCheckpoints(t4.RecordingCheckpoints):
        def __init__(self) -> None:
            super().__init__()

            class Down(MemoryStore):
                def put(self, key: str, data: bytes) -> None:
                    raise ConnectionError("down")

            self.store = Down()

    record = t4.t3.scratch("rec")
    first = t4.t2.synthetic_output(t4.t3.scratch("syn") / "output", steps=(4, 8))
    interp = t4.t3.trainer(first, job / "output", record)
    saved = t4.RecordingCheckpoints
    t4.RecordingCheckpoints = FailingCheckpoints
    try:
        code, result = t4.run_command(job, digest, store=t4.Store(), interpreter=interp)
    finally:
        t4.RecordingCheckpoints = saved
    checkpoints = result.get("checkpoints") or {}
    if result.get("status") != "COMPLETED" or checkpoints.get("status") != "FAILED":
        found.append(f"a run whose publishing fails: {result.get('status')} {checkpoints}")
    return found


# Set while faults run (and against a mutant): a fault is RED at its first failed check, so the
# slow criteria return at their first failed sub-check and the fault loop stops at the first RED
# criterion. The unfaulted run always runs and reports every check.
FIRST_ONLY = [False]


def _done(found: list[str]) -> bool:
    return bool(found) and FIRST_ONLY[0]


class SlowStore(MemoryStore):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    def put(self, key: str, data: bytes) -> None:
        time.sleep(self.delay)
        super().put(key, data)


def _publisher_thread_done(seconds: float) -> bool:
    end = time.monotonic() + seconds
    for thread in threading.enumerate():
        if thread.name == "checkpoint-publisher":
            thread.join(max(0.0, end - time.monotonic()))
            if thread.is_alive():
                return False
    return True


def final_problems(pub: Any) -> list[str]:
    """The final publication beats the lease from the run's thread, is bounded, and an abandoned
    one never advances the pointer."""
    from workers.training.worker_heartbeat import RUN_HEARTBEAT

    found: list[str] = []

    def hooked(w: Any, answer: bool, beats: list[str]) -> None:
        def beat() -> bool:
            beats.append(threading.current_thread().name)
            return answer

        token = RUN_HEARTBEAT.set((beat, 0.1, lambda: time.monotonic() + 60))
        try:
            with w.publisher.watching():
                write_checkpoint(w.out, 4)
        finally:
            RUN_HEARTBEAT.reset(token)

    beats: list[str] = []
    w = World(pub, store=SlowStore(0.1), poll_seconds=5.0)
    hooked(w, True, beats)
    outcome = w.publisher.outcome()
    if outcome.status != "PUBLISHED" or [r["step"] for r in w.pointer.rows] != [4]:
        found.append(f"the last checkpoint was not published after the trainer exited ({outcome})")
    if not beats or "checkpoint-publisher" in beats:
        found.append(f"the final publication did not beat the lease from the run's side ({beats})")
    if _done(found):
        return found
    # bounded: past final_seconds the outcome is reported at once and the late upload is abandoned
    w = World(pub, store=SlowStore(0.4), poll_seconds=5.0, final_seconds=0.3)
    with w.publisher.watching():
        write_checkpoint(w.out, 4)
    started = time.monotonic()
    outcome = w.publisher.outcome()
    took = time.monotonic() - started
    if outcome.code != "checkpoint_publisher_stuck" or outcome.published or took > 0.3:
        found.append(f"a publication past final_seconds: {outcome} after {took:.1f}s")
    if not _publisher_thread_done(30):
        found.append("the abandoned publication never ended")
    if w.pointer.rows or w.publisher.outcome().published:
        found.append("an abandoned publication advanced the pointer after the outcome")

    if _done(found):
        return found
    # abandoned during the first final poll: no further poll starts (the checkpoint that only
    # becomes stable on the second is never uploaded)
    w = World(pub, store=SlowStore(0.4), poll_seconds=5.0, final_seconds=0.3)
    write_checkpoint(w.out, 4)
    w.publisher.poll()  # step 4 seen while the trainer runs
    with w.publisher.watching():
        write_checkpoint(w.out, 8)
    _publisher_thread_done(30)
    late = [k for k in w.store.objects if "/step-8/" in k]
    if late or w.pointer.rows:
        found.append(
            f"an abandoned publication went on polling: {len(late)} step-8 objects, {len(w.pointer.rows)} rows"
        )

    if _done(found):
        return found

    # abandoned while a pointer write is still running: the outcome reported is the pointer's
    # final state (the write finishes before the outcome, or never happens)
    class SlowPointer(MemoryPointer):
        def advance(self, **row: Any) -> None:
            time.sleep(0.5)
            super().advance(**row)

    for final in (0.3, 0.45, 0.6, 0.8, 1.0):
        w = World(
            pub, store=SlowStore(0.05), pointer=SlowPointer(), poll_seconds=5.0, final_seconds=final
        )
        with w.publisher.watching():
            write_checkpoint(w.out, 4)
            write_checkpoint(w.out, 8)
        reported = w.publisher.outcome()
        _publisher_thread_done(30)
        steps = [r["step"] for r in w.pointer.rows]
        if (reported.published, reported.last_step) != (len(steps), steps[-1] if steps else None):
            found.append(
                f"abandoned at {final}s during a pointer write: reported {reported}, pointer steps {steps}"
            )
            break
    if _done(found):
        return found
    # a lease lost during the final publication: lease_lost, no row
    beats = []
    w = World(pub, store=SlowStore(0.1), poll_seconds=5.0)
    hooked(w, False, beats)
    _publisher_thread_done(30)
    if w.pointer.rows or w.publisher.outcome().code != "lease_lost":
        found.append(
            f"a lease lost during the final publication: {w.publisher.outcome()} {len(w.pointer.rows)} rows"
        )
    return found


def _migration(source: str | None = None) -> Any:
    """0076 (or a changed copy of it beside 0072) with alembic's `op` recording its statements."""
    import importlib.machinery

    path = M0076
    if source is not None:
        folder = Path(tempfile.mkdtemp(dir=SCRATCH.name))
        shutil.copy(M0072, folder / M0072.name)
        path = folder / M0076.name
        path.write_text(source, encoding="utf-8")
    loader = importlib.machinery.SourceFileLoader(f"m0076_{uuid.uuid4().hex}", str(path))
    module: Any = type(sys)(loader.name)
    module.__file__ = loader.path
    loader.exec_module(module)
    executed: list[str] = []
    module.op = SimpleNamespace(execute=executed.append)
    module.executed = executed
    return module


def migration_problems(m: Any) -> list[str]:
    """0076: 0072's guard with the lease read FOR SHARE and a pinned search path, nothing else."""
    import importlib.machinery

    loader = importlib.machinery.SourceFileLoader(f"m0072_{uuid.uuid4().hex}", str(M0072))
    m72: Any = type(sys)(loader.name)
    m72.__file__ = loader.path
    loader.exec_module(m72)
    found: list[str] = []
    guard = m72.GUARD
    lease_read = f"FROM {m72.LEASES} WHERE id = NEW.lease_id; "
    want = (
        m72.GUARD_SQL.replace(lease_read, lease_read.replace("; ", " FOR SHARE; "))
        .replace("$$ LANGUAGE plpgsql", "$$ LANGUAGE plpgsql SET search_path = pg_catalog, public")
        .replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    )
    if want == m72.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1):
        found.append("0072's guard no longer has the lease read 0076 changes")
    m.executed.clear()
    m.upgrade()
    if m.executed != [want]:
        found.append(
            f"upgrade is not 0072's guard with the lease FOR SHARE and a pinned search path ({[x[:60] for x in m.executed]})"
        )
    if not all(x.startswith(f"CREATE OR REPLACE FUNCTION {guard}()") for x in m.executed):
        found.append("upgrade does not replace the guard function in place")
    m.executed.clear()
    m.downgrade()
    if m.executed != [m72.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)]:
        found.append(f"downgrade does not restore 0072's guard ({[x[:60] for x in m.executed]})")
    if not 0 < len(m.revision) <= 32 or not m.revision.startswith("0076_"):
        found.append(f"the revision id {m.revision!r} does not fit alembic_version (32)")
    return found


MIGRATION_FAULTS: tuple[tuple[str, str, str], ...] = (
    (
        "the lease read without FOR SHARE",
        'WHERE id = NEW.lease_id FOR SHARE; "',
        'WHERE id = NEW.lease_id; "',
    ),
    (
        "the search path not pinned",
        '_PINNED = "$$ LANGUAGE plpgsql SET search_path = pg_catalog, public"',
        '_PINNED = "$$ LANGUAGE plpgsql"',
    ),
    ("upgrade a no-op", "    op.execute(GUARD_SQL)\n", "    pass\n"),
    ("downgrade a no-op", "    op.execute(RESTORE_GUARD_0072)\n", "    pass\n"),
    (
        "the guard created, not replaced",
        '.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)\n)',
        ")",
    ),
)


_T4: list[Any] = []


def _t4() -> Any:
    if not _T4:
        spec = importlib.util.spec_from_file_location(
            "t4_wiring", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py"
        )
        assert spec and spec.loader
        module: Any = importlib.util.module_from_spec(spec)
        sys.modules["t4_wiring"] = module
        spec.loader.exec_module(module)
        _T4.append(module)
    return _T4[0]


@contextlib.contextmanager
def _as_training_job(module: Any) -> Any:
    """`training-job run` runs `module` as workers.training.training_job."""
    import workers.training as package

    name = "workers.training.training_job"
    saved = sys.modules[name]
    sys.modules[name] = module
    package.training_job = module
    try:
        yield
    finally:
        sys.modules[name] = saved
        package.training_job = saved


def load_training_job(source: str | None = None) -> Any:
    copy = Path(tempfile.mkdtemp(dir=SCRATCH.name)) / "training_job.py"
    copy.write_text(
        source if source is not None else TRAINING_JOB.read_text(encoding="utf-8"), encoding="utf-8"
    )
    spec = importlib.util.spec_from_file_location("workers.training.training_job", copy)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wiring_problems(tj: Any) -> list[str]:
    """`training-job run` (module `tj`) wires its publisher to the lease, the FTF-0713 judge and
    its own generation, and keeps the lease beating through a slow final publication."""
    t4 = _t4()
    found: list[str] = []
    made: list[Any] = []
    delay = [0.0]

    class Capturing(RecordingCheckpoints):
        def __init__(self) -> None:
            super().__init__()
            self.store = SlowStore(delay[0])
            self.kwargs: dict[str, Any] = {}
            made.append(self)

        def publisher(self, **kwargs: Any) -> Any:
            self.kwargs = dict(kwargs)
            return super().publisher(**kwargs)

    def run(job: Path, digest: str, store: Any, interpreter: str) -> tuple[int, dict[str, Any]]:
        with _as_training_job(tj), _patched(t4, "RecordingCheckpoints", Capturing):
            return t4.run_command(job, digest, store=store, interpreter=interpreter)

    # the lease deadline, the run's generation on a fresh run and on a resume
    _c, job, digest = t4.compiled()
    out = job / "output"
    record = t4.t3.scratch("rec")
    store = t4.Store()
    first = t4.t2.synthetic_output(t4.t3.scratch("syn") / "output", steps=(4, 8))
    code, result = run(job, digest, store, t4.t3.trainer(first, out, record))
    ran = made[-1]
    if result.get("status") != "COMPLETED" or [r["generation"] for r in ran.pointer.rows] != [1, 1]:
        found.append(
            f"a fresh run: {result.get('status')} {[r['generation'] for r in ran.pointer.rows]}"
        )
    if _done(found):
        return found
    with _patched(tj, "time", SimpleNamespace(monotonic=lambda: 1e15)):
        if ran.kwargs.get("lease_alive", lambda: True)():
            found.append("the run's publisher sees the lease alive past its deadline")
    if _done(found):
        return found
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    full = t4.t2.synthetic_output(t4.t3.scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    code, result = run(job, digest, store, t4.t3.trainer(full, out, record))
    rows = made[-1].pointer.rows
    if (
        (result.get("receipt") or {}).get("publication_generation") != 2
        or not rows
        or {r["generation"] for r in rows} != {2}
    ):
        found.append(
            f"a resumed run (generation 2) published generations {[r['generation'] for r in rows]}"
        )
    if _done(found):
        return found
    # the FTF-0713 judge: refused for the publisher (its own run directory) only
    _c, job, digest = t4.compiled()
    refusing = f'case "$PWD" in */publish/cwd) exit 3;; esac; shift 2; exec {sys.executable} {t4.t2.CHECKPOINT_STUB} "$@"'
    first = t4.t2.synthetic_output(t4.t3.scratch("syn") / "output", steps=(4, 8))
    code, result = run(
        job,
        digest,
        t4.Store(),
        t4.t3.trainer(first, job / "output", t4.t3.scratch("rec"), checkpoints=refusing),
    )
    checkpoints = result.get("checkpoints") or {}
    if (
        result.get("status") != "COMPLETED"
        or checkpoints.get("published")
        or checkpoints.get("code") != "partial_checkpoint"
        or made[-1].pointer.rows
    ):
        found.append(f"a checkpoint the judge refuses: {result.get('status')} {checkpoints}")
    if _done(found):
        return found
    # a store slow enough to outlast the lease expiry (3 s) during the final publication
    delay[0] = 0.4
    _c, job, digest = t4.compiled()
    first = t4.t2.synthetic_output(t4.t3.scratch("syn") / "output", steps=(4, 8))
    code, result = run(
        job, digest, t4.Store(), t4.t3.trainer(first, job / "output", t4.t3.scratch("rec"))
    )
    checkpoints = result.get("checkpoints") or {}
    if (code, result.get("status"), checkpoints.get("status"), checkpoints.get("published")) != (
        0,
        "COMPLETED",
        "PUBLISHED",
        2,
    ):
        found.append(
            f"a slow final publication: rc {code} {result.get('status')} {result.get('code')} {checkpoints}"
        )
    return found


CRITERIA: tuple[tuple[str, Callable[[Any], list[str]]], ...] = (
    ("FTF-0712-P3-PUB-ORDER", order_problems),
    ("FTF-0712-P3-PUB-STABLE", stable_problems),
    ("FTF-0712-P3-PUB-CHECKS", checks_problems),
    ("FTF-0712-P3-PUB-STORE", store_problems),
    ("FTF-0712-P3-PUB-ROTATION", rotation_problems),
    ("FTF-0712-P3-PUB-LEASE", lease_problems),
    ("FTF-0712-P3-PUB-POINTER", pointer_problems),
    ("FTF-0712-P3-PUB-READER", reader_problems),
    ("FTF-0712-P3-PUB-OUTCOME", outcome_problems),
    ("FTF-0712-P3-PUB-CONTEXT", context_problems),
    ("FTF-0712-P3-PUB-MANIFEST", manifest_problems),
    ("FTF-0712-P3-PUB-CONFIG", config_problems),
    ("FTF-0712-P3-PUB-SNAPSHOT", snapshot_problems),
    ("FTF-0712-P3-PUB-GONE", gone_problems),
    ("FTF-0712-P3-PUB-PUBLISHING", publishing_problems),
    ("FTF-0712-P3-PUB-FINAL", final_problems),
)
RUN_CRITERION = ("FTF-0712-P3-PUB-RUN", run_problems)

# (label, module, old, new): a fault in the run path, each must turn WIRING RED
WIRING_FAULTS: tuple[tuple[str, Path, str, str], ...] = (
    (
        "the run publishes after its lease is lost",
        TRAINING_JOB,
        "        lease_alive=lambda: time.monotonic() < beater.deadline(),\n",
        "        lease_alive=lambda: True,\n",
    ),
    (
        "the run skips the content check",
        TRAINING_JOB,
        "        content_check=checkpoint_content_check(request.job_directory, interpreter=interpreter),\n",
        "        content_check=lambda step, directory: None,\n",
    ),
    (
        "the run publishes generation 1 on a resume",
        TRAINING_JOB,
        "        generation=ingest.publication_generation,\n",
        "        generation=1,\n",
    ),
    (
        "the in-run content judge accepts anything",
        SUPERVISOR,
        "    def check(step: int, checkpoint: Path) -> None:\n        for sub in",
        "    def check(step: int, checkpoint: Path) -> None:\n        return\n        for sub in",
    ),
)

# (label, module, old, new): each must turn some criterion RED
FAULTS: tuple[tuple[str, Path, str, str], ...] = (
    (
        "pointer advanced before the manifest is verified",
        PUBLISHER,
        "        except ac.CheckpointPublishError as refused:\n            raise _Failed(refused.code) from None\n",
        "        except ac.CheckpointPublishError as refused:\n            self._pointer.advance(generation=self._generation, step=step, manifest_prefix=prefix, manifest_sha256='0' * 64, previous_manifest_sha256=self._previous)\n            raise _Failed(refused.code) from None\n",
    ),  # noqa: E501
    (
        "a still-being-written directory published",
        PUBLISHER,
        "                if self._seen.get(step) != now:\n                    self._seen[step] = now\n                    continue  # stable only once two polls agree\n",
        "",
    ),  # noqa: E501
    (
        "publish after lease loss",
        PUBLISHER,
        '                if not self._lease_alive():\n                    self._fail("lease_lost")\n                    continue\n',
        "",
    ),  # noqa: E501
    (
        "pointer after lease loss",
        PUBLISHER,
        '        if not self._lease_alive():\n            raise _Failed("lease_lost")\n',
        "",
    ),
    (
        "the content check skipped",
        PUBLISHER,
        "            self._content_check(step, directory)\n",
        "            pass\n",
    ),  # noqa: E501
    (
        "rotation during upload not detected",
        PUBLISHER,
        "        if _snapshot(directory) != snapshot:\n            # rotated",
        "        if False:\n            # rotated",
    ),  # noqa: E501
    (
        "rotation during the check not detected",
        PUBLISHER,
        '            if _snapshot(directory) != snapshot:\n                raise _Failed("checkpoint_changed_during_publish") from None\n',
        "",
    ),  # noqa: E501
    (
        "a shard not re-verified when read",
        PUBLISHER,
        "        if len(data) != size or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), sha):",
        "        if False:",
    ),  # noqa: E501
    ("the shard cap removed", PUBLISHER, "        if size > self._cap:\n", "        if False:\n"),
    (
        "the entry not signed (v1)",
        PUBLISHER,
        "                generation=self._generation,\n                checkpoint=entry,\n",
        "",
    ),  # noqa: E501
    (
        "read without the pointer's sha",
        PUBLISHER,
        "        expected_manifest_sha256=manifest_sha256,\n",
        "",
    ),  # noqa: E501
    (
        "read without a pointer row allowed",
        PUBLISHER,
        '    if manifest_sha256 is None:\n        raise ac.CheckpointRefused("no_pointer")\n',
        "",
    ),  # noqa: E501
    (
        "the previous sha not chained",
        PUBLISHER,
        "        self._previous = published.manifest_sha256\n",
        "",
    ),  # noqa: E501
    (
        "the heartbeat hook kept in the thread",
        PUBLISHER,
        "            RUN_HEARTBEAT.set(None)\n",
        "",
    ),  # noqa: E501
    (
        "the final publication not beating the lease",
        PUBLISHER,
        "                wait_beating(_Joined(thread), self._final, time.monotonic())\n",
        "                _Joined(thread).wait(self._final)\n",
    ),
    (
        "the final publication unbounded",
        PUBLISHER,
        "        self._final = final_seconds\n",
        "        self._final = 1e9\n",
    ),
    (
        "an abandoned publication advances the pointer",
        PUBLISHER,
        "            if self._abandoned:\n                # the outcome",
        "            if False:\n                # the outcome",
    ),
    (
        "the pointer written outside the outcome lock",
        PUBLISHER,
        "        with self._state:\n            if self._abandoned:",
        "        if True:\n            if self._abandoned:",
    ),
    (
        "the outcome waits for the upload",
        PUBLISHER,
        "    def outcome(self) -> CheckpointsOutcome:\n        with self._state:",
        "    def outcome(self) -> CheckpointsOutcome:\n        with self._lock:",
    ),
    (
        "a non-plain checkpoint not reported",
        PUBLISHER,
        '                if now == _NOT_PLAIN:\n                    self._fail("checkpoint_not_plain_files")\n                    continue\n',
        "",
    ),
    (
        "an unexpected error ends the publisher",
        PUBLISHER,
        "                except Exception:  # noqa: BLE001 -- the step's failure, never the thread's end\n                    self._fail(\"checkpoint_publish_failed\")\n",
        "",
    ),
    (
        "a missing customer key accepted",
        PUBLISHING,
        '        return "checkpoint_key_missing"\n',
        '        return "object_store_settings_missing"\n',
    ),  # noqa: E501
    (
        "a short signing key accepted",
        PUBLISHING,
        '    return key if len(key) >= MIN_SIGNING_KEY_BYTES else "signing_key_too_short"',
        "    return key",
    ),  # noqa: E501
)


def all_problems(pub: Any) -> list[str]:
    found: list[str] = []
    for _cid, fn in CRITERIA:
        try:
            found.extend(fn(pub))
        except Exception as exc:  # noqa: BLE001
            found.append(f"crashed: {type(exc).__name__}: {exc}")
        if _done(found):
            break
    return found


def main() -> int:
    pub = load(PUBLISHER)
    # Against a mutant (scripts/mutation_gate.py) the first failed criterion is the verdict: the
    # rest, and the fault runs, add nothing to it.
    mutant = os.environ.get("MUTATION_GATE_MUTANT") == "1"
    FIRST_ONLY[0] = mutant
    criteria: list[tuple[str, Callable[[], list[str]]]] = [
        (cid, functools.partial(fn, pub)) for cid, fn in (*CRITERIA, RUN_CRITERION)
    ]
    criteria.append(("FTF-0712-P3-PUB-MIGRATION", lambda: migration_problems(_migration())))
    criteria.append(("FTF-0712-P3-PUB-WIRING", lambda: wiring_problems(load_training_job())))
    for cid, fn in criteria:
        with contextlib.redirect_stdout(io.StringIO()):
            found = fn()
        check(cid, f"holds ({found})", found == [])
        if mutant and FAILURES:
            return 1
    FIRST_ONLY[0] = True
    migration = M0076.read_text(encoding="utf-8")
    for label, old, new in MIGRATION_FAULTS:
        if migration.count(old) != 1:
            check(
                "FTF-0712-P3-PUB-FAULT",
                f"fault applies once: {label} ({migration.count(old)})",
                False,
            )
            continue
        found = migration_problems(_migration(migration.replace(old, new)))
        check("FTF-0712-P3-PUB-FAULT", f"fault -> RED: {label} ({found[:1]})", bool(found))
    for label, path, old, new in WIRING_FAULTS:
        source = path.read_text(encoding="utf-8")
        if source.count(old) != 1:
            check(
                "FTF-0712-P3-PUB-FAULT", f"fault applies once: {label} ({source.count(old)})", False
            )
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            if path == TRAINING_JOB:
                found = wiring_problems(load_training_job(source.replace(old, new)))
            else:
                tj = load_training_job()
                tj.checkpoint_content_check = load(
                    SUPERVISOR, source.replace(old, new)
                ).checkpoint_content_check
                found = wiring_problems(tj)
        check("FTF-0712-P3-PUB-FAULT", f"fault -> RED: {label} ({found[:1]})", bool(found))
    sources = {
        PUBLISHER: PUBLISHER.read_text(encoding="utf-8"),
        PUBLISHING: PUBLISHING.read_text(encoding="utf-8"),
    }  # noqa: E501
    for label, path, old, new in FAULTS:
        source = sources[path]
        if source.count(old) != 1:
            check(
                "FTF-0712-P3-PUB-FAULT", f"fault applies once: {label} ({source.count(old)})", False
            )
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            if path == PUBLISHER:
                found = all_problems(load(PUBLISHER, source.replace(old, new)))
            else:
                faulty = load(PUBLISHING, source.replace(old, new))
                found = config_problems(pub, faulty) + publishing_problems(pub, faulty)
        check("FTF-0712-P3-PUB-FAULT", f"fault -> RED: {label} ({found[:1]})", bool(found))
    if FAILURES:
        print(f"FTF-0712-P3-PUB: {len(FAILURES)} failure(s)")
        return 1
    print(
        f"FTF-0712-P3-PUB: all checks passed ({len(FAULTS) + len(WIRING_FAULTS) + len(MIGRATION_FAULTS)} faults RED)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
