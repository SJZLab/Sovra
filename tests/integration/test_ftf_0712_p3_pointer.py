#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0712-P3 on the real stores: the in-run publisher against real PostgreSQL 16 (the pointer as
the restricted `sovra_app` role, through `SqlCheckpointPointer` over FTF-0712-P2's store and guard)
and the real object store (`--object-store seaweedfs`: the live SeaweedFS S3 API, SSE-C, a fresh
private bucket; without the flag the FTF-0712-P3 S3 stand-in, so the database half runs anywhere).

Leases are real rows (an ACTIVE lease and the heartbeat that binds it to the project and job, as
FTF-0712-P2's proof seeds them); every pointer write is the store's, as `sovra_app`.

  - R1 after checkpoint 4 is published the head is step 4 (generation 1) with the sha256 of the
    manifest stored at its prefix; then checkpoint 8 chains from it;
  - R2 a truncated acknowledgement and a lost shard leave the pointer where it was (the protocol's
    read-back: `checkpoint_shard_unverified`; the store adapter's own: `checkpoint_upload_failed`);
  - R3 a manifest published without a pointer row is never read as resumable: the reader goes
    only through the pointer (`no_pointer`) and a manifest swapped at the pointer's key is refused
    (`manifest_not_the_pointer`);
  - R4 the database refuses the pointer to a stale worker (another epoch: `stale_epoch`) and to a
    released lease (`lease_not_active`), and nothing advances;
  - R5 with the lease lost before the publication, nothing reaches the store;
  - S1 (seaweedfs only) the store's rules on the real service: an absent key is a 404 (head None),
    an SSE-C object is not served without its key, a written key is never written over.

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD; `--object-store seaweedfs`
also the compose `s3` service (booted when it is not reachable). Run as CI does:
uv run --no-sync python3 tests/integration/test_ftf_0712_p3_pointer.py --object-store seaweedfs
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import secrets
import sys
import tempfile
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

EXERCISES = (
    "workers.training.checkpoint_publisher",
    "workers.training.checkpoint_publishing",
    "workers.training.checkpoint_object_store",
    "apps.api.app.training.checkpoint_pointer_store",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


ptr = _load("ftf0712p2_for_0712p3", "tests/integration/test_ftf_0712_p2_pointer.py")
p2 = ptr.p2

from ftf_checkpoint_doubles import MemoryStore  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import atomic_checkpoints as ac  # noqa: E402
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import (  # noqa: E402
    checkpoint_entry,
)
from workers.training.checkpoint_object_store import (  # noqa: E402
    CheckpointStorage,
    CheckpointStoreError,
    S3CheckpointStore,
)
from workers.training.checkpoint_publisher import (  # noqa: E402
    CheckpointPublisher,
    read_through_pointer,
)
from workers.training.checkpoint_publishing import SqlCheckpointPointer  # noqa: E402

from app.db.tenant_context import tenant_scoped_session_for  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    S3Client,
    S3Credentials,
    S3Endpoint,
    S3Error,
)
from app.training.checkpoint_pointer_store import checkpoint_head  # noqa: E402

CID = "FTF-0712-P3"
FAILURES: list[str] = []
CHECKS = [0]
KEY = secrets.token_bytes(32)
CONFIG = {"seed": 7, "sample_packing": False, "dataloader_num_workers": 0}
FILES = {
    "adapter_model.safetensors": b"A" * 4096,
    "adapter_config.json": b"{}",
    "optimizer.pt": b"O" * 2048,
    "scheduler.pt": b"S" * 64,
    "rng_state.pth": b"R" * 64,
    "trainer_state.json": b'{"global_step": 4}',
    "training_args.bin": b"T" * 32,
}


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(("ok   " if condition else "FAIL ") + description)
    if not condition:
        FAILURES.append(description)


class Stores:
    """The object store this run uses: the live SeaweedFS bucket, or the S3 stand-in."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.storage: CheckpointStorage
        self.raw: Any = None
        if kind == "seaweedfs":
            s3 = _load(
                "ftf_0501_direct_upload_s3_for_0712p3",
                "tests/integration/test_ftf_0501_direct_upload_s3.py",
            )
            endpoint, credentials = s3._load_endpoint_and_credentials()
            try:
                s3._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
            except TimeoutError:
                s3.compose("up", "-d", "s3")
                s3._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
            s3._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
            bucket = f"sovra-ckpt-{uuid.uuid4().hex[:12]}"
            self.raw = S3Client(endpoint, credentials, timeout_seconds=60.0)
            self.raw.create_bucket(bucket)
            self.storage = CheckpointStorage(
                endpoint=endpoint,
                credentials=credentials,
                bucket=bucket,
                sse_c_key=secrets.token_bytes(32),
            )
        else:
            t3 = _load("ftf_0712_p3_task_for_int", "tests/tasks/test_ftf_0712_p3.py")
            self.fake = t3.FakeS3()
            self.storage = CheckpointStorage(
                endpoint=S3Endpoint("http", "localhost", 8333), credentials=S3Credentials("a", "s" * 8),
                bucket=t3.BUCKET, sse_c_key=secrets.token_bytes(32),
            )  # fmt: skip

    def store(self, org: uuid.UUID) -> S3CheckpointStore:
        if self.kind == "seaweedfs":
            return S3CheckpointStore(self.storage, org)
        return S3CheckpointStore(self.storage, org, client=self.fake)

    def stored(self, key: str) -> bytes | None:
        return self.store(uuid.UUID(key.split("/")[1])).get(key)


def checkpoint(out: Path, step: int) -> None:
    directory = out / f"checkpoint-{step}"
    directory.mkdir(parents=True)
    for name, data in FILES.items():
        (directory / name).write_bytes(data)


def publisher(
    w: Any,
    stores: Stores,
    lease: dict[str, Any],
    out: Path,
    *,
    store: Any = None,
    alive: Any = None,
) -> CheckpointPublisher:
    pointer = SqlCheckpointPointer(
        w.env.factory, organization_id=w.org_a, project_id=w.project, job_id=lease["job"],
        lease_id=lease["lease_id"], holder_ref=lease["holder_ref"], fencing_epoch=lease["fencing_epoch"],
        request_id="req-0712p3",
    )  # fmt: skip
    return CheckpointPublisher(
        store=store or stores.store(w.org_a), pointer=pointer, signing_key=KEY, organization_id=w.org_a,
        job_id=lease["job"], attempt_id=uuid.uuid4(), generation=1, fencing_epoch=lease["fencing_epoch"],
        output_directory=out, entry_for=lambda step, files: checkpoint_entry(step, files, CONFIG),
        content_check=lambda step, d: None, lease_alive=alive or (lambda: True), poll_seconds=0.01,
    )  # fmt: skip


def settle(p: CheckpointPublisher) -> None:
    p.poll()
    p.poll()


def head(w: Any, job: uuid.UUID) -> Any:
    with tenant_scoped_session_for(w.env.factory, w.ctx_a) as session:
        return checkpoint_head(session, w.ctx_a, job)


def out_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="ftf0712p3int-")) / "output"


def section_publish(w: Any, stores: Stores) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-p3-{uuid.uuid4().hex[:8]}")
    out = out_dir()
    p = publisher(w, stores, lease, out)
    checkpoint(out, 4)
    settle(p)
    h = head(w, job)
    manifest = stores.stored(f"{h.manifest_prefix}/manifest.json") if h else None
    check(
        f"R1 after checkpoint 4 the real head is step 4, generation 1 ({h})",
        h is not None and h.step == 4 and h.generation == 1,
    )
    check(
        "R1 the head's sha is the manifest stored at its prefix",
        manifest is not None and hashlib.sha256(manifest).hexdigest() == h.manifest_sha256,
    )
    first = h.manifest_sha256 if h else None
    checkpoint(out, 8)
    settle(p)
    h8 = head(w, job)
    check(
        "R1 checkpoint 8 advances the head and chains from step 4",
        h8 is not None and h8.step == 8 and h8.previous_manifest_sha256 == first,
    )
    got = read_through_pointer(
        store=stores.store(w.org_a),
        manifest_prefix=h8.manifest_prefix,
        manifest_sha256=h8.manifest_sha256,
        run_id=str(job),
        min_epoch=lease["fencing_epoch"],
        signing_key=KEY,
    )
    check(
        "R1 the pointer's checkpoint reads back whole", got.step == 8 and dict(got.shards) == FILES
    )

    # R3 a manifest without a pointer row; a manifest swapped at the pointer's key
    orphan = f"organizations/{w.org_a}/checkpoints/{job}/1/{uuid.uuid4()}/step-12"
    ac.publish_checkpoint(
        store=stores.store(w.org_a),
        prefix=orphan,
        run_id=str(job),
        step=12,
        epoch=lease["fencing_epoch"],
        shards=FILES,
        signing_key=KEY,
        generation=1,
        checkpoint={"step": 12},
    )
    check(
        "R3 a manifest published without a pointer row leaves the head at step 8",
        head(w, job).step == 8,
    )
    code = None
    try:
        read_through_pointer(
            store=stores.store(w.org_a),
            manifest_prefix=orphan,
            manifest_sha256=None,
            run_id=str(job),
            min_epoch=0,
            signing_key=KEY,
        )
    except ac.CheckpointRefused as refused:
        code = refused.code
    check(f"R3 it is never read as resumable: no_pointer ({code})", code == "no_pointer")
    swapped = MemoryStore()
    for name, data in FILES.items():
        swapped.objects[f"{h8.manifest_prefix}/shards/{name}"] = data
    orphan_manifest = stores.stored(f"{orphan}/manifest.json")
    check("R4 the orphan manifest was stored", orphan_manifest is not None)
    swapped.objects[f"{h8.manifest_prefix}/manifest.json"] = orphan_manifest or b""
    code = None
    try:
        read_through_pointer(
            store=swapped,
            manifest_prefix=h8.manifest_prefix,
            manifest_sha256=h8.manifest_sha256,
            run_id=str(job),
            min_epoch=0,
            signing_key=KEY,
        )
    except ac.CheckpointRefused as refused:
        code = refused.code
    check(
        f"R3 another validly signed manifest at the pointer's key is refused ({code})",
        code == "manifest_not_the_pointer",
    )


class _Truncating:
    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def head(self, key: str) -> Any:
        return self.inner.head(key)

    def get(self, key: str) -> Any:
        return self.inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        self.inner.put(key, data[:-1] if "/shards/" in key else data)


class _Losing(_Truncating):
    def get(self, key: str) -> Any:
        return None if "/shards/" in key else self.inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        self.inner.put(key, data)


def section_failures(w: Any, stores: Stores) -> None:
    for label, wrapper in (("a truncated acknowledgement", _Truncating), ("a lost shard", _Losing)):
        job = uuid.uuid4()
        lease = w.lease(w.org_a, job, f"holder-p3f-{uuid.uuid4().hex[:8]}")
        out = out_dir()
        p = publisher(w, stores, lease, out, store=wrapper(stores.store(w.org_a)))
        checkpoint(out, 4)
        settle(p)
        check(
            f"R2 {label} leaves the pointer empty ({p.outcome()})",
            head(w, job) is None
            and p.outcome().code in ("checkpoint_shard_unverified", "checkpoint_upload_failed"),
        )

    # R4 a stale worker and a released lease: refused by the database
    job = uuid.uuid4()
    old = w.lease(w.org_a, job, f"holder-old-{uuid.uuid4().hex[:8]}")
    out = out_dir()
    stale = dict(old, fencing_epoch=old["fencing_epoch"] + 1000)
    p = publisher(w, stores, stale, out)
    checkpoint(out, 4)
    settle(p)
    check(
        f"R4 a worker of another epoch: stale_epoch, no row ({p.outcome()})",
        head(w, job) is None and p.outcome().code == "stale_epoch",
    )
    job2 = uuid.uuid4()
    released = w.lease(w.org_a, job2, f"holder-rel-{uuid.uuid4().hex[:8]}")
    w.set_state(released["lease_id"], "released")
    out = out_dir()
    p = publisher(w, stores, released, out)
    checkpoint(out, 4)
    settle(p)
    check(
        f"R4 a released lease: lease_not_active, no row ({p.outcome()})",
        head(w, job2) is None and p.outcome().code == "lease_not_active",
    )

    # R5 the lease lost before the publication: nothing reaches the store
    job3 = uuid.uuid4()
    lease = w.lease(w.org_a, job3, f"holder-lost-{uuid.uuid4().hex[:8]}")
    out = out_dir()
    counting = _Counting(stores.store(w.org_a))
    p = publisher(w, stores, lease, out, store=counting, alive=lambda: False)
    checkpoint(out, 4)
    settle(p)
    check(
        f"R5 with the lease lost nothing is written ({counting.puts} puts, {p.outcome()})",
        counting.puts == 0 and head(w, job3) is None and p.outcome().code == "lease_lost",
    )


class _Counting(_Truncating):
    def __init__(self, inner: Any) -> None:
        super().__init__(inner)
        self.puts = 0

    def put(self, key: str, data: bytes) -> None:
        self.puts += 1
        self.inner.put(key, data)


def section_store(w: Any, stores: Stores) -> None:
    store = stores.store(w.org_a)
    key = (
        f"organizations/{w.org_a}/checkpoints/{uuid.uuid4()}/1/{uuid.uuid4()}/step-4/manifest.json"
    )
    check("S1 an absent key: head None on the real service", store.head(key) is None)
    store.put(key, b"manifest-bytes")
    check("S1 a written key reads back with the customer key", store.get(key) == b"manifest-bytes")
    try:
        stores.raw.get_object(stores.storage.bucket, key)
        served = True
    except S3Error:
        served = False
    check("S1 the SSE-C object is not served without its customer key", not served)
    code = None
    try:
        store.put(key, b"other")
    except CheckpointStoreError as refused:
        code = refused.code
    check(
        f"S1 a written key is never written over ({code})",
        code == "object_exists" and store.get(key) == b"manifest-bytes",
    )
    try:
        stores.raw.put_object(
            stores.storage.bucket,
            key,
            b"x",
            sse_c_headers=stores.storage.sse_c_headers(),
            if_none_match=True,
        )
        honoured = False
    except S3Error as error:
        honoured = error.status_code == 412
    print(
        f"note S1 the live service {'honours' if honoured else 'ignores'} If-None-Match (the store's HEAD keeps it write-once either way)"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object-store", choices=("standin", "seaweedfs"), default="standin")
    args = parser.parse_args()
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stderr[-600:]}", done.returncode == 0)
    if FAILURES:
        sys.exit(1)
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(p2._app_role_url(migration_url, app_password)))
    w = ptr.World(p2.Env(owner, factory))
    stores = Stores(args.object_store)
    # The guard's lease lock and advisory lock hold under READ COMMITTED (migrations 0072, 0076):
    # the pointer's own session must not run at a stricter isolation level.
    probe = SqlCheckpointPointer(
        factory, organization_id=w.org_a, project_id=w.project, job_id=uuid.uuid4(),
        lease_id=uuid.uuid4(), holder_ref="probe", fencing_epoch=1, request_id="req-0712p3",
    )  # fmt: skip
    _context, opened = probe._session()
    with opened as session:
        level = session.execute(text("SHOW transaction_isolation")).scalar()
    check(f"the pointer's session runs READ COMMITTED ({level})", level == "read committed")
    section_publish(w, stores)
    section_failures(w, stores)
    if args.object_store == "seaweedfs":
        section_store(w, stores)
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} the publisher on the real pointer ({args.object_store}): all {CHECKS[0]} checks passed"
    )


if __name__ == "__main__":
    main()
