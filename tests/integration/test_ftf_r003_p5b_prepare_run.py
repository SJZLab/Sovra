#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index,method-assign"
"""FTF-R003-P5b -- `training-job prepare` then `training-job run` on real PostgreSQL 16, as the
restricted `sovra_app` role, with the real pinned Axolotl on CPU.

Both commands are started through the worker's own entry point
(`workers.training.__main__.main`) with the environment a worker has (`SOVRA_DATABASE_URL` = the
application role, `SOVRA_UPLOAD_S3_*`, `SOVRA_STORAGE_S3_*`, `SOVRA_TRAINING_WORK_DIR`). Real, written by the real stores:

  - four datasets created through the FTF-0501 upload store with REAL JSONL bytes, their
    mappings proposed and approved, a split manifest proposed and locked through the FTF-0519
    store (tests/integration/test_ftf_r003_p5a_mount.py's chain);
  - a ready, licensed `private_s3` base artifact row (the FTF-R003 tiny model) and a training
    experiment created through `create_training_experiment` against that manifest;
  - a device lease acquired through `SqlLeaseStore` (a SIMULATED inventory device; the run is on
    CPU) and the real heartbeat store (`compute_lease_heartbeats`).

Where the bytes live. `--object-store seaweedfs` (the CI job `training-prepare-integration`): the
dataset bytes are in the live SeaweedFS bucket and the command reads them with the upload-store
client it builds itself from the upload-store settings `SOVRA_UPLOAD_S3_*`, the names the API
uses, separate from the artifact store's `SOVRA_STORAGE_S3_*` (no seam). Without the flag (a
machine with no object store): the dataset bytes are in the P5a storage stand-in behind a
read-only client (the windowed read only: a prepare that needed a write could not make one),
handed to the REAL `SqlJobSource`
the command would build.

The base artifact (FTF-R003-P5c): no fetch is substituted. Every command runs inside an enforced
private boundary loaded from a manifest FILE (`SOVRA_PRIVATE_BOUNDARY`), as a deployed placement
has, declaring the platform database (and, with a live object store, the upload store) on `data`
and the artifact store on `training`; the command fetches the base with its own production fetch
under the policy it derives from that declaration. With `--object-store seaweedfs` the artifact is
in a real versioned SeaweedFS bucket; without it, in the FTF-0706 fixture store behind a real
loopback HTTP server. L6: with the artifact store not declared on `training`, or with no boundary
at all, prepare is BLOCKED `artifact_location_denied` and not one request reaches the store. The
job identity key is the secret manager's, swapped (as tests/integration/test_ftf_r003_p4_lease.py
does).

  - L1 prepare: PREPARED; `data/` holds exactly the locked manifest's train / validation records
    (the reader's canonical messages, in row order); the first beat is a real row binding the
    lease to this project, job and worker; nothing but heartbeat rows was written;
  - L2 run: COMPLETED on CPU by the real pinned Axolotl, on the config the experiment stored;
    the publication exists; the lease kept beating;
  - L3 a second prepare: ALREADY_PREPARED, the same digest, no new beat;
  - L4 Law 12 and scope, each refused before anything is mounted, with no beat, nothing in the
    work directory and no row written: a dataset version of another project and of another
    organization, one that is not approved (not locked), one whose frozen hash is not the
    experiment's, a tampered assignment (a train row turned final-qualification), a source
    dataset turned held-out after the lock; another organization's or project's caller; another
    organization's lease;
  - L5 a fault after the first beat (the stored bytes changed after the lock): typed, the lease
    beaten once, and nothing left in the work directory.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_r003_p5b_prepare_run.py
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))
from ftf_checkpoint_doubles import RecordingCheckpoints  # noqa: E402  (FTF-0712-P3)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


import ftf_r003_fixture as fix  # noqa: E402
import test_ftf_0519_p1_split_manifests as split_proof  # noqa: E402

p5a = _load("ftf_r003_p5a_live", "tests/integration/test_ftf_r003_p5a_mount.py")
exp = _load("ftf_0701_p2_live", "tests/integration/test_ftf_0701_p2_training_experiments.py")
auto = _load("ftf_0702_p2_live", "tests/integration/test_ftf_0702_p2_auto_inputs.py")

from packages.security import privacy_boundary as pb  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import auto_input_recording as recording  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import training_job_prepare as tp  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402

from app.datasets.dataset_object_source import DatasetObjectStorage  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Client, S3Endpoint  # noqa: E402

CID = "FTF-R003-P5b"
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1 << 30
HOLDER, WORKER = "holder-r003p5b", "worker-r003p5b"
HEARTBEATS = "compute_lease_heartbeats"


def _check_published_checkpoints(
    live: Any, job: str, directory: Path, result: dict[str, Any]
) -> None:
    """FTF-0712-P3 on the real stores: the run published its checkpoints to the live SeaweedFS
    bucket and advanced the real pointer; the head is the last checkpoint, its sha the stored
    manifest's, and the pointer's checkpoint reads back whole through `read_through_pointer`."""
    from workers.training.checkpoint_object_store import CheckpointStorage, S3CheckpointStore
    from workers.training.checkpoint_publisher import read_through_pointer

    from app.db.tenant_context import tenant_scoped_session_for
    from app.training.checkpoint_pointer_store import checkpoint_head

    steps = sorted(
        int(p.name.split("-")[1]) for p in (directory / "output").iterdir()
        if p.name.startswith("checkpoint-")
    )  # fmt: skip
    outcome = result.get("checkpoints") or {}
    check(
        f"L2 FTF-0712-P3 the run published its checkpoints ({outcome}, local {steps})",
        outcome.get("status") == "PUBLISHED" and steps and outcome.get("last_step") == steps[-1],
    )
    if not steps:
        return
    factory = live.env.factory
    with tenant_scoped_session_for(factory, live.w.ctx) as session:
        head = checkpoint_head(session, live.w.ctx, uuid.UUID(job))
    check(
        f"L2 FTF-0712-P3 the real pointer's head is the last checkpoint ({head})",
        head is not None and head.step == steps[-1] and head.generation == 1,
    )
    if head is None:
        return
    endpoint = dataclasses.replace(live.artifact_endpoint)
    storage = CheckpointStorage(
        endpoint=endpoint, credentials=live.checkpoint_credentials,
        bucket=live.checkpoint_bucket, sse_c_key=live.checkpoint_sse_c,
    )  # fmt: skip
    raw = S3Client(endpoint, live.checkpoint_credentials)
    manifest, _meta = raw.get_object(
        live.checkpoint_bucket, f"{head.manifest_prefix}/manifest.json",
        sse_c_headers=storage.sse_c_headers(),
    )  # fmt: skip
    check(
        "L2 FTF-0712-P3 the head's sha is the stored manifest's (SSE-C, live bucket)",
        hashlib.sha256(manifest).hexdigest() == head.manifest_sha256,
    )
    got = read_through_pointer(
        store=S3CheckpointStore(storage, live.org), manifest_prefix=head.manifest_prefix,
        manifest_sha256=head.manifest_sha256, run_id=job, min_epoch=head.fencing_epoch,
        signing_key=live.signing_key,
    )  # fmt: skip
    local = directory / "output" / f"checkpoint-{steps[-1]}"
    check(
        "L2 FTF-0712-P3 the pointer's checkpoint reads back whole and equals the local files",
        got.step == steps[-1]
        and {n: d for n, d in got.shards.items()}
        == {p.name: p.read_bytes() for p in local.iterdir()},
    )


def s3_fixture() -> tuple[Any, Any]:
    """The live SeaweedFS S3 endpoint and its identity, booted from the compose `s3` service when
    it is not already reachable (tests/integration/test_ftf_0706_base_artifact_loading_s3.py's
    own helpers). No docker and no reachable store is a failure here, never a skip."""
    s3 = _load("ftf_0706_s3_live", "tests/integration/test_ftf_0706_base_artifact_loading_s3.py")
    endpoint, credentials = s3._endpoint_and_credentials()
    try:
        s3._wait_for_tcp(endpoint.host, endpoint.port, 3.0)
    except TimeoutError:
        s3.compose("up", "-d", "s3")
        s3._wait_for_tcp(endpoint.host, endpoint.port, 90.0)
    s3._wait_for_http(endpoint)
    return endpoint, credentials


def _store_evidence(bucket: str, key: str, refused: BaseException) -> None:
    """Prints what the live object store says about a refused write: the request, the store's
    recent log (the compose `s3` service) and the runner's free disk. Diagnostics only."""
    import subprocess

    print(f"object store refused PUT {bucket}/{key}: {refused!r}", flush=True)
    for argv in (
        ["df", "-h", "/", "/var/lib/docker"],
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "infra/docker/docker-compose.yml"),
            "logs",
            "--tail",
            "80",
            "s3",
        ],
    ):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
            print(f"$ {' '.join(argv)}\n{done.stdout}{done.stderr}", flush=True)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"$ {' '.join(argv)}: {error!r}", flush=True)


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    FAILURES.extend(p5a.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} prepare then run on real PostgreSQL: all {CHECKS[0]} checks passed")
    sys.exit(0)


class ReadOnlyClient:
    """The upload store as a read-only identity sees it: the windowed object read
    `open_dataset_source` uses, and nothing else. Any other call (a put, a multipart upload, a
    delete, a listing) is not there to make, so a prepare that needed one would fail. Every key
    read is recorded."""

    def __init__(self, objects: Any, reads: list[str]) -> None:
        self._objects = objects
        self._reads = reads

    def stream_object_windows(self, bucket: str, key: str, **kwargs: Any) -> Any:
        self._reads.append(key)
        return self._objects.stream_object_windows(bucket, key, **kwargs)


class LoopbackArtifactStore:
    """Without a live object store: the FTF-0706 fixture store behind a real HTTP server on
    127.0.0.1, so the command fetches the base artifact with its own production fetch (no seam).
    Every request path is recorded."""

    def __init__(self, store: Any) -> None:
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                answer = store.fetch(
                    f"http://127.0.0.1:{outer.port}{self.path}",
                    None,
                    headers=dict(self.headers.items()),
                )
                self.send_response(answer.status)
                for name, value in answer.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(answer.body)))
                self.end_headers()
                self.wfile.write(answer.body)

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *_a: None
        self.port: int = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class LiveBucketStore:
    """With a live object store: the `put` the artifact fixture calls, into a real versioned
    bucket; the version ids are the ones the server returned."""

    def __init__(self, client: Any, bucket: str) -> None:
        self.client, self.bucket = client, bucket

    def put(self, key: str, body: bytes) -> str:
        version: str = self.client.put_object(self.bucket, key, body)["version_id"]
        return version


def _literal(host: str) -> str:
    return "127.0.0.1" if host == "localhost" else host


def _network_of(host: str) -> str:
    """The network a declared endpoint's address must lie in: the address itself for a literal,
    loopback for a local name (the CI services are published on localhost)."""
    try:
        return f"{ipaddress.ip_address(host)}/32"
    except ValueError:
        return "127.0.0.0/8"


class Live:
    """Everything the sections share."""

    def __init__(self, env: Any, app_url: str, object_store: str) -> None:
        self.env = env
        # as the worker is configured: the database by its literal address (see `_literal`)
        url = make_url(app_url)
        self.app_url = url.set(host=_literal(str(url.host))).render_as_string(hide_password=False)
        self.object_store = object_store
        self.proof = p5a.Proof(env)
        self.proof.seed()
        self.w = self.proof.w
        self.org = env.org1
        self.project = self.w.project_id
        self.work = Path(tempfile.mkdtemp(prefix="ftf-r003-p5b-"))
        self.server_key = os.urandom(32)
        self.suffix = uuid.uuid4().hex[:8]
        self.devices = 0
        self.reads: list[str] = []
        self.leases = SqlLeaseStore(env.factory, self.org, request_id="req-r003p5b")
        # the experiment fixture of FTF-0701-P2, on the P5a world (its datasets hold real bytes)
        fx = exp.Fixture.__new__(exp.Fixture)
        fx.env, fx.world, fx.ctx, fx.project_id = env, self.w, self.w.ctx, self.project
        fx.manifest_id = self.proof.manifest_id
        fx.frozen = env.scalar(
            "SELECT frozen_manifest_sha256 FROM dataset_split_manifests WHERE id=:m",
            m=self.proof.manifest_id,
        )
        self.fx = fx
        self.artifact_endpoint, artifact_credentials = self._publish_artifact()
        self.environ = {
            **{k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")},
            "SOVRA_DATABASE_URL": self.app_url,
            "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "5",
            "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "60",
            "SOVRA_TRAINING_WORK_DIR": str(self.work),
            **self._storage_environment(artifact_credentials),
            **self._checkpoint_environment(artifact_credentials),
        }
        self.boundary_file = self._write_boundary(training=True)
        self.boundary_without_training = self._write_boundary(training=False)
        self.boundary: Path | None = self.boundary_file
        self.seam_seen: list[Any] = []
        # FTF-0715-P3: `training-job run` packages the adapter it published. This proof is about
        # prepare and the run, so its runs use a recording packager; the real package store and
        # registry are tests/integration/test_ftf_0715_p3_real_run.py's (`real_packager = True`).
        self.real_packager = False
        self.packaged: list[str] = []
        fx.budget()
        self.experiment = self.create_experiment("p5b-experiment")
        if object_store == "seaweedfs":
            self._upload_datasets()

    # ---- storage ---------------------------------------------------------------------------
    def _publish_artifact(self) -> tuple[Any, Any]:
        """The ready, licensed base artifact row and where its bytes are: the live bucket, or
        the fixture store behind a loopback HTTP server. Returns the artifact store's endpoint
        and credentials: what `SOVRA_STORAGE_S3_*` name for the worker."""
        files = fix.model_files()
        if self.object_store == "seaweedfs":
            endpoint, credentials = s3_fixture()
            # The boundary pins a name only when EVERY address it resolves to is in the declared
            # network, and `localhost` is also ::1: the worker is configured with the literal.
            endpoint = dataclasses.replace(endpoint, host=_literal(endpoint.host))
            client = S3Client(endpoint, credentials)
            try:
                client.create_bucket(auto.t6.BUCKET)
            except Exception as exists:  # noqa: BLE001 -- the fixed-name bucket may be there
                check(
                    f"the artifact bucket exists or was created ({exists!r})",
                    "exist" in repr(exists).lower() or "owned" in repr(exists).lower(),
                )
            client.put_bucket_versioning(auto.t6.BUCKET, enabled=True)
            real_store = auto.t6.Store
            auto.t6.Store = lambda: LiveBucketStore(client, auto.t6.BUCKET)
            try:
                self.artifact = auto.Artifact(self.fx, "p5b-base", files)
            finally:
                auto.t6.Store = real_store
            self.artifact_server = None
        else:
            self.artifact = auto.Artifact(self.fx, "p5b-base", files)
            self.artifact_server = LoopbackArtifactStore(self.artifact.store)
            endpoint = S3Endpoint(scheme="http", host="127.0.0.1", port=self.artifact_server.port)
            credentials = fix.fx.CONNECTION.credentials
        self.fx.artifact_id = self.artifact.id
        return endpoint, credentials

    def _storage_environment(self, artifact_credentials: Any) -> dict[str, str]:
        """`SOVRA_STORAGE_S3_*`: the artifact store. `SOVRA_UPLOAD_S3_*` (with a live object
        store): the upload store's endpoint and a bucket of this run."""
        endpoint = self.artifact_endpoint
        environ = {
            "SOVRA_STORAGE_S3_SCHEME": endpoint.scheme,
            "SOVRA_STORAGE_S3_HOST": endpoint.host,
            "SOVRA_STORAGE_S3_PORT": str(endpoint.port),
            "SOVRA_STORAGE_S3_REGION": endpoint.region,
            "SOVRA_STORAGE_S3_ACCESS_KEY": artifact_credentials.access_key,
            "SOVRA_STORAGE_S3_SECRET_KEY": artifact_credentials.secret_key,
        }
        if self.object_store == "seaweedfs":
            environ.update(
                {
                    "SOVRA_UPLOAD_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
                    "SOVRA_UPLOAD_S3_REGION": endpoint.region,
                    "SOVRA_UPLOAD_S3_BUCKET": f"ftf-r003-p5b-{uuid.uuid4().hex[:12]}",
                    "SOVRA_UPLOAD_S3_ACCESS_KEY": artifact_credentials.access_key,
                    "SOVRA_UPLOAD_S3_SECRET_KEY": artifact_credentials.secret_key,
                }
            )
        return environ

    def _checkpoint_environment(self, credentials: Any) -> dict[str, str]:
        """FTF-0712-P3, with a live object store: the run publishes its checkpoints for real, to a
        private checkpoint bucket of this run on the same SeaweedFS (`SOVRA_CHECKPOINT_*`), with
        the pointer in the real database. The signing key is the secret manager's, swapped (as
        the identity key is)."""
        self.signing_key = secrets.token_bytes(32)
        self.checkpoint_sse_c = secrets.token_bytes(32)
        if self.object_store != "seaweedfs":
            return {}
        endpoint = self.artifact_endpoint
        self.checkpoint_bucket = f"ftf-ckpt-{uuid.uuid4().hex[:12]}"
        S3Client(endpoint, credentials).create_bucket(self.checkpoint_bucket)
        self.checkpoint_credentials = credentials
        return {
            "SOVRA_CHECKPOINT_STORE_SCHEME": endpoint.scheme,
            "SOVRA_CHECKPOINT_STORE_HOST": endpoint.host,
            "SOVRA_CHECKPOINT_STORE_PORT": str(endpoint.port),
            "SOVRA_CHECKPOINT_STORE_REGION": endpoint.region,
            "SOVRA_CHECKPOINT_STORE_ACCESS_KEY": credentials.access_key,
            "SOVRA_CHECKPOINT_STORE_SECRET_KEY": credentials.secret_key,
            "SOVRA_CHECKPOINT_STORE_BUCKET": self.checkpoint_bucket,
            "SOVRA_CHECKPOINT_SSE_C_KEY": base64.b64encode(self.checkpoint_sse_c).decode(),
            "SOVRA_CHECKPOINT_SIGNING_KEY_REF": "openbao://secret/data/ftf-r003-p5b#checkpoint",
        }

    def _checkpoints(self, environ: Any) -> Any:
        if self.object_store != "seaweedfs":
            return RecordingCheckpoints()
        from workers.training.checkpoint_publishing import publishing_from_environment

        return publishing_from_environment(
            environ,
            request_id=f"ftf-r003-p5b-{uuid.uuid4()}",
            resolve_signing_key=lambda _environ: self.signing_key,  # the secret manager, swapped
        )

    def _write_boundary(self, *, training: bool) -> Path:
        """A private boundary manifest FILE, as a deployed placement has: the platform database
        and (with a live object store) the upload store on `data`, the artifact store on
        `training` -- or, for the refusal checks, not declared there at all."""
        database = make_url(self.app_url)
        store = self.artifact_endpoint
        object_store = {
            "scheme": store.scheme,
            "host": store.host,
            "port": store.port,
            "network": _network_of(store.host),
        }
        surfaces: dict[str, list[dict[str, Any]]] = {name: [] for name in pb.BOUNDARY_SURFACES}
        surfaces["data"].append(
            {
                "name": "platform-database",
                "scheme": "tcp",
                "host": database.host,
                "port": database.port or 5432,
                "network": _network_of(str(database.host)),
            }
        )
        if self.object_store == "seaweedfs":
            surfaces["data"].append({"name": "upload-store", **object_store})
        if training:
            surfaces["training"].append({"name": "artifact-store", **object_store})
        document = {
            "schema_version": 1,
            "boundary_id": f"ftf-r003-p5c-{self.suffix}",
            "profile": "zero_egress",
            "deployment": {
                "account": "ci",
                "cluster": "none",
                "network": "loopback",
                "storage": "local",
                "region": "local",
                "operator_identities": ["ci"],
            },
            "threat_model_exclusions": [
                "authorized_operator_access",
                "model_memorization",
                "privileged_host_compromise",
                "ciphertext_only_capture",
            ],
            "surfaces": surfaces,
        }
        name = f"{self.work.name}-boundary-{'with' if training else 'without'}-training.json"
        path = self.work.parent / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _upload_datasets(self) -> None:
        """The datasets' real bytes into the live bucket, under each upload session's own key."""
        settings = UploadStorageSettings.from_env(self.environ)
        assert settings is not None, "the upload-store variables must name the live object store"
        client = settings.client()
        client.create_bucket(settings.bucket)
        for key, data in self.proof.storage.objects.items():
            try:
                client.put_object(settings.bucket, key, data)
            except Exception as refused:
                # FTF-0711-F1 (3): CI refused a dataset upload here with SeaweedFS 400
                # InvalidRequest before any check ran (job 154374364362). The store's own evidence
                # (its log tail and the runner's free disk) is printed before the error is raised
                # unchanged, so the next failure names its cause.
                _store_evidence(settings.bucket, key, refused)
                raise
        self.live_storage = DatasetObjectStorage(client=client, bucket=settings.bucket)
        check(
            "the dataset bytes are in the live object store (read back through its S3 API)",
            all(
                client.get_object(settings.bucket, key)[0] == data
                for key, data in self.proof.storage.objects.items()
            ),
        )

    def put(self, key: str, data: bytes) -> None:
        """Replaces a dataset's stored bytes wherever the command reads them."""
        self.proof.storage.objects[key] = data
        if self.object_store == "seaweedfs":
            self.live_storage.client.put_object(self.live_storage.bucket, key, data)

    # ---- seeding ---------------------------------------------------------------------------
    def create_experiment(self, name: str, **over: Any) -> Any:
        body = self.fx.body(
            hyperparameters__max_seq_length=1024,
            hyperparameters__micro_batch_size=2,
            hyperparameters__gradient_accumulation_steps=1,
            hyperparameters__epochs=1,
            hyperparameters__learning_rate="0.001",
            hyperparameters__warmup_ratio="0",
            hyperparameters__weight_decay="0",
            hyperparameters__gradient_checkpointing=False,
            hyperparameters__checkpoint_interval_steps=10,
            hyperparameters__max_checkpoints=50,
            adapter__lora_rank=4,
            adapter__lora_alpha=8,
            adapter__lora_dropout="0",
            precision__compute_dtype="fp32",
            method="lora",
            budget__max_wall_clock_seconds=900,
        )
        body["tokenizer"]["revision"] = self.artifact.version
        for path, value in over.items():
            section, key = path.split("__")
            body[section][key] = value
        created, error = self.fx.create(name, body, f"key-{name}-{self.suffix}")
        if error is not None:
            raise error
        return created.experiment

    def lease(self) -> Any:
        n = self.devices
        self.devices += 1
        device = lp.InventoryDevice(
            n, "SIMULATED GPU (FTF-R003-P5b)", f"GPU-sim-r003p5b-{self.suffix}-{n}", "550",
            80 * GIB, 79 * GIB, (8, 0), True,
        )  # fmt: skip
        held, _ = self.leases.acquire(f"{HOLDER}-{n}", 10 * GIB, (device,))
        return held, f"{HOLDER}-{n}"

    def owner_forced(self, sql: str, **params: Any) -> None:
        """One statement as the migration owner with every trigger off for its transaction
        (`session_replication_role = replica`): how this proof makes a state the database's own
        guards refuse, to show the command refuses it too."""
        from sqlalchemy import text

        with self.env.owner.begin() as connection:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(text(sql), params)

    def forced_experiment(self, label: str, **change: Any) -> uuid.UUID:
        """A copy of the real experiment row with `change` applied. The plain insert (the owner,
        guards on) is tried first and its outcome recorded; the row is then written with the
        guards off."""
        new_id = uuid.uuid4()
        columns = [
            r[0]
            for r in self.env.rows(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='training_experiments' ORDER BY ordinal_position"
            )
        ]
        change = {"id": new_id, "name": f"copy-{new_id.hex[:8]}", "idempotency_key": f"copy-{new_id.hex}", **change}  # fmt: skip
        select = ", ".join(f":{c}" if c in change else c for c in columns)
        sql = (
            f"INSERT INTO training_experiments ({', '.join(columns)}) "
            f"SELECT {select} FROM training_experiments WHERE id=:source"
        )
        refusal: str | None = None
        try:
            self.env.execute(sql, source=self.experiment.id, **change)
        except Exception as refused:  # noqa: BLE001 -- the database's own guard
            refusal = type(refused).__name__
        else:
            self.env.execute("DELETE FROM training_experiments WHERE id=:i", i=new_id)
        check(
            f"{label}: the database itself refuses to store such an experiment ({refusal})",
            refusal is not None,
        )
        self.owner_forced(sql, source=self.experiment.id, **change)
        return new_id

    # ---- the commands ----------------------------------------------------------------------
    def _job_source(self, environ: Any, organization_id: uuid.UUID) -> Any:
        """Without a live object store: the REAL SqlJobSource the command would build (its own
        session factory from the environment), reading dataset bytes from the stand-in."""
        return tp.SqlJobSource(
            recording.session_factory_from_environment(environ),
            organization_id,
            storage=lambda: DatasetObjectStorage(
                client=ReadOnlyClient(self.proof.storage, self.reads), bucket="bucket"
            ),
        )

    def command(self, *argv: str) -> tuple[int, dict[str, Any]]:
        """One worker command through `main`, inside the process's private boundary (the
        manifest file `SOVRA_PRIVATE_BOUNDARY` names; `self.boundary = None` is a process with
        none). The fetch seam is left exactly as production has it."""
        patches: dict[str, Any] = {
            "BYOC_IDENTITY_KEY": lambda environ: self.server_key,  # the secret manager, swapped
        }
        if self.object_store != "seaweedfs":
            patches["JOB_SOURCE"] = self._job_source
        if not self.real_packager:
            patches["ADAPTER_PACKAGER"] = lambda environ: _RecordingPackager(self.packaged)
        # FTF-0712-P3: with a live object store the run publishes its checkpoints to real storage
        # and the real pointer; without one, to the in-memory doubles
        patches["CHECKPOINT_PUBLISHING"] = self._checkpoints
        saved = {name: getattr(cli, name) for name in patches}
        saved_boundary = os.environ.get(pb.BOUNDARY_ENV_VAR)
        out, err = io.StringIO(), io.StringIO()
        try:
            for name, value in patches.items():
                setattr(cli, name, value)
            pb._RUNTIME.clear()
            if self.boundary is None:
                os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
            else:
                os.environ[pb.BOUNDARY_ENV_VAR] = str(self.boundary)
            self.seam_seen.append(cli.ARTIFACT_FETCH)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv), self.environ)
        finally:
            for name, value in saved.items():
                setattr(cli, name, value)
            pb._RUNTIME.clear()
            if saved_boundary is None:
                os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
            else:
                os.environ[pb.BOUNDARY_ENV_VAR] = saved_boundary
        try:
            return code, json.loads(out.getvalue())
        except ValueError:
            return code, {"stderr": err.getvalue()[-600:]}

    def prepare(self, lease: Any, holder: str, job: str, **over: str) -> tuple[int, dict[str, Any]]:
        flags = {
            "--organization-id": str(self.org),
            "--project-id": str(self.project),
            "--experiment-id": str(self.experiment.id),
            "--job-id": job,
            "--lease-id": lease.lease_id,
            "--holder-ref": holder,
            "--worker-id": WORKER,
            "--artifact-bucket": auto.t6.BUCKET,
            "--tenant-key-prefix": auto.t6.TENANT,
            "--device": "cpu",
        }
        flags.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
        return self.command("training-job", "prepare", *[x for p in flags.items() for x in p])

    def run(
        self, lease: Any, holder: str, job: str, directory: str, digest: str
    ) -> tuple[int, dict[str, Any]]:
        flags = {
            "--job-directory": directory,
            "--inputs-sha256": digest,
            "--organization-id": str(self.org),
            "--project-id": str(self.project),
            "--job-id": job,
            "--lease-id": lease.lease_id,
            "--holder-ref": holder,
            "--worker-id": WORKER,
            "--device": "cpu",
        }
        return self.command("training-job", "run", *[x for p in flags.items() for x in p])

    # ---- observations ----------------------------------------------------------------------
    def beats(self, lease_id: str) -> list[dict[str, Any]]:
        return [
            dict(r._mapping)
            for r in self.env.rows(
                "SELECT project_id::text AS p, job_id::text AS j, worker_id AS w, provider, "
                f"holder_ref, last_state, seq FROM {HEARTBEATS} WHERE lease_id = CAST(:l AS uuid)",
                l=lease_id,
            )
        ]

    def counts(self) -> tuple[int, ...]:
        tables = (*p5a.COUNTED, "training_experiments", "trainable_artifacts", HEARTBEATS)
        return tuple(int(self.env.scalar(f"SELECT count(*) FROM {t}") or 0) for t in tables)

    def left(self) -> list[str]:
        return sorted(p.name for p in self.work.iterdir())

    def refused(self, label: str, code: str, **over: str) -> None:
        """Refused before any work: BLOCKED with the code, no beat on a fresh lease, nothing in
        the work directory, no row written anywhere."""
        lease, holder = self.lease()
        before, left = self.counts(), self.left()
        exit_code, result = self.prepare(lease, holder, str(uuid.uuid4()), **over)
        check(
            f"{label}: BLOCKED {code}, exit 3 ({exit_code} {result})",
            exit_code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") == code,
        )
        check(f"{label}: the lease was not beaten", self.beats(lease.lease_id) == [])
        check(f"{label}: nothing new in the work directory ({self.left()})", self.left() == left)
        check(f"{label}: no row was written", self.counts() == before)


class _RecordingPackager:
    """`training_job.JobPackager` that records the run's calls and registers nothing."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def check(self, job: Any, request: Any) -> None:
        self.calls.append("check")

    def package(self, job: Any, request: Any) -> dict[str, Any]:
        self.calls.append("package")
        return {"model_version_id": "recorded-by-the-packager-double"}


# ----------------------------------------------------------------------------------------
def section_prepare_and_run(live: Live) -> None:
    proof, env = live.proof, live.env
    lease, holder = live.lease()
    job = str(uuid.uuid4())
    before = live.counts()
    started = time.monotonic()
    code, prepared = live.prepare(lease, holder, job)
    prepare_seconds = time.monotonic() - started
    directory = live.work / live.experiment.config_sha256
    check(
        f"L1 prepare: PREPARED, exit 0, the job directory is <work>/<config_sha256> ({code} {prepared})",
        code == cli.EXIT_SUPPORTED
        and prepared.get("status") == "PREPARED"
        and prepared.get("job_directory") == str(directory),
    )
    if FAILURES:
        finish()
    print(f"prepare on the fixture took {prepare_seconds:.2f} s", flush=True)
    digest = prepared["inputs_sha256"]
    check(
        "L1 the digest is the compiled manifest's, and the manifest records this organization and project",
        digest == hashlib.sha256((directory / "axolotl" / "compiled.json").read_bytes()).hexdigest()
        and (lambda j: (j.organization_id, j.project_id))(
            cc.load_compiled_inputs(directory, digest)
        )
        == (str(live.org), str(live.project)),
    )
    for role in ("train", "validation"):
        rows = [r for r in proof.view.rows if r.role == role]
        lines = (directory / "data" / f"{role}.jsonl").read_text("ascii").splitlines()
        check(
            f"L1 data/{role}.jsonl holds exactly the locked manifest's {len(rows)} {role} records, in row order",
            len(rows) == proof.role_count[role]
            and [json.loads(line)["messages"] for line in lines]
            == [p5a._plain(proof.content[r.record_id]["messages"]) for r in rows],
        )
    check(
        f"L1 data/ holds the two training roles only ({sorted(p.name for p in (directory / 'data').iterdir())})",
        sorted(p.name for p in (directory / "data").iterdir())
        == ["train.jsonl", "validation.jsonl"],
    )
    check(
        "L1 the compiled train file holds one tokenized row per mounted record",
        len((directory / "axolotl" / "train.jsonl").read_text().splitlines())
        == proof.role_count["train"],
    )
    beat = live.beats(lease.lease_id)
    check(
        f"L1 a real heartbeat row binds the lease to this project, job and worker, `starting` ({beat})",
        len(beat) == 1
        and (
            beat[0]["p"],
            beat[0]["j"],
            beat[0]["w"],
            beat[0]["provider"],
            beat[0]["holder_ref"],
            beat[0]["last_state"],
        )
        == (str(live.project), job, WORKER, "local_nvidia", holder, "starting"),
    )
    after = live.counts()
    names = (*p5a.COUNTED, "training_experiments", "trainable_artifacts", HEARTBEATS)
    grew = {n: b - a for n, a, b in zip(names, before, after, strict=True) if a != b}
    check(
        f"L1 prepare wrote one heartbeat row and its audit event, nothing else ({grew})",
        grew == {"audit_events": 1, HEARTBEATS: 1},
    )
    check(
        f"L1 no marker is left in the work directory ({live.left()})",
        live.left() == [directory.name],
    )
    prepare_seq = beat[0]["seq"]

    code, again = live.prepare(lease, holder, job)
    check(
        f"L3 a second prepare: ALREADY_PREPARED with the same digest ({code} {again})",
        code == cli.EXIT_SUPPORTED
        and again
        == {"status": "ALREADY_PREPARED", "job_directory": str(directory), "inputs_sha256": digest},
    )
    check(
        "L3 ...and no new beat",
        [b["seq"] for b in live.beats(lease.lease_id)] == [prepare_seq],
    )

    started = time.monotonic()
    code, result = live.run(lease, holder, job, str(directory), digest)
    receipt = result.get("receipt", {})
    steps = -(-proof.role_count["train"] // 2)
    check(
        f"L2 run: COMPLETED on cpu by the real pinned Axolotl, {steps} steps on the stored config "
        f"({code} {result}, {time.monotonic() - started:.0f} s)",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and receipt.get("device") == "cpu"
        and receipt.get("global_step") == steps
        and receipt.get("training_config_sha256") == live.experiment.config_sha256
        and receipt.get("publication_generation") == 1,
    )
    if live.object_store == "seaweedfs":
        _check_published_checkpoints(live, job, directory, result)
    check(
        "L2 the publication the receipt names exists",
        (directory / "publication.json").is_file()
        and receipt.get("publication_sha256")
        == hashlib.sha256((directory / "publication.json").read_bytes()).hexdigest(),
    )
    beat = live.beats(lease.lease_id)
    check(
        f"L2 the lease prepare bound kept beating for the same job through the run ({beat})",
        len(beat) == 1 and beat[0]["j"] == job and beat[0]["seq"] > prepare_seq,
    )
    from sqlalchemy import text

    recorded = [
        dict(r._mapping)
        for r in env.rows(
            "SELECT organization_id::text AS o, holder_ref, fencing_epoch, pgid, leader_pid, "
            "leader_start_ticks, host_id, boot_id FROM compute_lease_trainers "
            "WHERE lease_id = CAST(:l AS uuid)",
            l=lease.lease_id,
        )
    ]
    check(
        f"L2 the real store recorded the supervised trainers for the lease: this organization, "
        f"holder and fencing epoch, a real process group ({recorded})",
        len(recorded) >= 1
        and all(
            (r["o"], r["holder_ref"], r["fencing_epoch"])
            == (str(live.org), holder, lease.fencing_epoch)
            and r["pgid"] > 1
            and r["leader_pid"] > 1
            and r["leader_start_ticks"] > 0
            and r["host_id"]
            and r["boot_id"]
            for r in recorded
        ),
    )

    def visible(ctx: Any) -> int:
        count, error = env.run(
            ctx,
            lambda s: s.execute(
                text(
                    "SELECT count(*) FROM compute_lease_trainers WHERE lease_id = CAST(:l AS uuid)"
                ),
                {"l": lease.lease_id},
            ).scalar(),
        )
        if error is not None:
            raise error
        return int(count or 0)

    check(
        f"L2 as sovra_app the trainer record is this organization's only: {visible(live.w.ctx)} "
        f"row(s) in its own session, {visible(env.ctx2)} in another organization's",
        visible(live.w.ctx) == len(recorded) and visible(env.ctx2) == 0,
    )
    trainable = {proof.keys[proof.train.id], proof.keys[proof.val.id]}
    if live.object_store != "seaweedfs":
        check(
            f"L2 a read-only identity on the upload store is enough: prepare only read, and only "
            f"the training and validation datasets' objects, never the held-out or development "
            f"ones ({sorted(set(live.reads))})",
            len(live.reads) >= 2 and set(live.reads) == trainable,
        )
    else:
        client, bucket = live.live_storage.client, live.live_storage.bucket
        check(
            "L2 after prepare and run every dataset object in the live upload store is "
            "byte-identical to what was uploaded (nothing overwritten or deleted)",
            all(
                client.get_object(bucket, key)[0] == data
                for key, data in proof.storage.objects.items()
            ),
        )
    check(
        "L2 the base artifact was fetched by the command's own production fetch: the fetch seam "
        "was None at every command",
        live.seam_seen != [] and all(seam is None for seam in live.seam_seen),
    )
    if live.artifact_server is not None:
        asked = live.artifact_server.requests
        dataset_keys = set(proof.keys.values())
        check(
            f"L2 ...over real HTTP from the artifact store declared on `training` "
            f"({len(asked)} requests), and never for a dataset object",
            len(asked) >= 3
            and all(path.lstrip("/").startswith(auto.t6.BUCKET) for path in asked)
            and not any(key in path for path in asked for key in dataset_keys),
        )
    check(
        f"L2 ...inside the enforced boundary, which refused nothing ({pb.refusal_events()[-3:]})",
        live.boundary == live.boundary_file and len(pb.refusal_events()) == 0,
    )
    other = str(uuid.uuid4())
    code, refused = live.run(lease, holder, other, str(directory), digest)
    check(
        f"L2 the same lease for another job: BLOCKED lease_not_found ({refused})",
        code == cli.EXIT_BLOCKED and refused.get("code") == "lease_not_found",
    )


def section_law12(live: Live) -> None:
    env, proof = live.env, live.proof
    other = env.world(f"p5b-other-{live.suffix}")
    foreign = env.world(f"p5b-foreign-{live.suffix}", org=2)

    # scope of the caller
    live.refused(
        "L4 another project's caller asks for this experiment",
        "experiment_not_found",
        project_id=str(other.project_id),
    )
    lease, holder = live.lease()
    before = live.counts()
    code, result = live.prepare(
        lease,
        holder,
        str(uuid.uuid4()),
        organization_id=str(env.org2),
        project_id=str(foreign.project_id),
    )
    check(
        f"L4 another organization's caller with this organization's lease and experiment: "
        f"BLOCKED lease_not_found ({code} {result})",
        code == cli.EXIT_BLOCKED and result.get("code") == "lease_not_found",
    )
    check(
        "L4 ...no beat, no row, nothing left",
        live.beats(lease.lease_id) == [] and live.counts() == before,
    )

    # Dataset versions the store and the database both refuse to bind to an experiment: each is
    # forced by the migration owner with the guards off, then refused by the command.
    elsewhere = live.forced_experiment(
        "L4 an experiment in another project on this project's dataset version",
        project_id=other.project_id,
    )
    live.refused(
        "L4 a dataset version approved for another project",
        "dataset_version_not_found",
        project_id=str(other.project_id),
        experiment_id=str(elsewhere),
    )
    abroad = live.forced_experiment(
        "L4 an experiment in another organization on this organization's dataset version",
        organization_id=env.org2,
        project_id=foreign.project_id,
    )
    lease2 = SqlLeaseStore(env.factory, env.org2, request_id="req-r003p5b-org2")
    device = lp.InventoryDevice(
        0, "SIMULATED GPU (FTF-R003-P5b)", f"GPU-sim-r003p5b-{live.suffix}-org2", "550",
        80 * GIB, 79 * GIB, (8, 0), True,
    )  # fmt: skip
    held2, _ = lease2.acquire("holder-org2", 10 * GIB, (device,))
    before, left = live.counts(), live.left()
    code, result = live.prepare(
        held2,
        "holder-org2",
        str(uuid.uuid4()),
        organization_id=str(env.org2),
        project_id=str(foreign.project_id),
        experiment_id=str(abroad),
    )
    check(
        f"L4 an experiment row of another organization on this organization's artifact and "
        f"dataset version: BLOCKED at the first thing it cannot see, artifact_not_found "
        f"({code} {result})",
        code == cli.EXIT_BLOCKED and result.get("code") == "artifact_not_found",
    )
    check(
        "L4 ...no beat, no row, nothing mounted",
        live.beats(held2.lease_id) == [] and live.counts() == before and live.left() == left,
    )

    # Not approved: the locked manifest forced back to `proposed` (its lock columns cleared, as
    # the table's own check requires), then restored exactly.
    saved = dict(
        env.rows(
            "SELECT locked_at, approved_by, frozen_manifest_sha256, "
            "reviewed_leakage_report_sha256 FROM dataset_split_manifests WHERE id=:m",
            m=proof.manifest_id,
        )[0]._mapping
    )
    live.owner_forced(
        "UPDATE dataset_split_manifests SET status='proposed', locked_at=NULL, approved_by=NULL, "
        "frozen_manifest_sha256=NULL, reviewed_leakage_report_sha256=NULL WHERE id=:m",
        m=proof.manifest_id,
    )
    try:
        live.refused(
            "L4 a dataset version whose approval is missing (proposed, not locked)",
            "dataset_version_not_approved",
        )
    finally:
        live.owner_forced(
            "UPDATE dataset_split_manifests SET status='locked', locked_at=:locked_at, "
            "approved_by=:approved_by, frozen_manifest_sha256=:frozen_manifest_sha256, "
            "reviewed_leakage_report_sha256=:reviewed_leakage_report_sha256 WHERE id=:m",
            m=proof.manifest_id,
            **saved,
        )
    changed = live.forced_experiment(
        "L4 an experiment whose frozen hash is not its locked manifest's",
        frozen_manifest_sha256="0" * 64,
    )
    live.refused(
        "L4 a locked version whose frozen hash is not the experiment's",
        "dataset_version_changed",
        experiment_id=str(changed),
    )
    # Law 12: held-out data inside the version, forced after the lock.
    victim = next(r for r in proof.view.rows if r.role == "train")
    live.owner_forced(
        "UPDATE dataset_split_assignments SET role='final_qualification' "
        "WHERE manifest_id=:m AND record_id=:r",
        m=proof.manifest_id,
        r=victim.record_id,
    )
    try:
        live.refused(
            "L4 Law 12: a train record of the locked version turned final-qualification",
            "manifest_tampered",
        )
    finally:
        live.owner_forced(
            "UPDATE dataset_split_assignments SET role='train' "
            "WHERE manifest_id=:m AND record_id=:r",
            m=proof.manifest_id,
            r=victim.record_id,
        )
    live.owner_forced(
        "UPDATE datasets SET purpose='held_out_evaluation' WHERE id=:d", d=proof.train.id
    )
    try:
        live.refused(
            "L4 Law 12: a source dataset of the train rows turned held-out",
            "dataset_purpose_refused",
        )
    finally:
        live.owner_forced("UPDATE datasets SET purpose='training' WHERE id=:d", d=proof.train.id)
    lease, holder = live.lease()
    code, result = live.prepare(lease, holder, str(uuid.uuid4()))
    check(
        f"L4 with every forced change undone the version is served again ({code} {result})",
        code == cli.EXIT_SUPPORTED and result.get("status") == "ALREADY_PREPARED",
    )


def section_boundary(live: Live) -> None:
    """FTF-R003-P5c: the private artifact store is reachable only where the enforced boundary
    declares it on `training`."""
    saved_experiment, saved_boundary = live.experiment, live.boundary
    # another config hash, so another job directory: nothing is already prepared
    live.experiment = live.create_experiment("p5c-denied", hyperparameters__max_checkpoints=48)
    try:
        for label, boundary in (
            (
                "L6 the artifact store not declared on `training` (database and upload store still declared)",
                live.boundary_without_training,
            ),
            ("L6 no private boundary at all (the default policy)", None),
        ):
            live.boundary = boundary
            lease, holder = live.lease()
            before, left = live.counts(), live.left()
            asked = [] if live.artifact_server is None else list(live.artifact_server.requests)
            code, result = live.prepare(lease, holder, str(uuid.uuid4()))
            check(
                f"{label}: BLOCKED artifact_location_denied, exit 3 ({code} {result})",
                code == cli.EXIT_BLOCKED
                and (result.get("status"), result.get("code"))
                == ("BLOCKED", "artifact_location_denied"),
            )
            check(
                f"{label}: no beat, nothing in the work directory, no row written",
                live.beats(lease.lease_id) == []
                and live.left() == left
                and live.counts() == before,
            )
            if live.artifact_server is not None:
                check(
                    f"{label}: not one request reached the artifact store",
                    live.artifact_server.requests == asked,
                )
        live.boundary = saved_boundary
        lease, holder = live.lease()
        code, result = live.prepare(lease, holder, str(uuid.uuid4()))
        check(
            f"L6 the same job with the store declared on `training`: PREPARED ({code} {result})",
            code == cli.EXIT_SUPPORTED and result.get("status") == "PREPARED",
        )
    finally:
        live.experiment, live.boundary = saved_experiment, saved_boundary


def section_fault(live: Live) -> None:
    """Last: it changes the stored bytes of the training dataset."""
    proof = live.proof
    key = proof.keys[proof.train.id]
    original = proof.storage.objects[key]
    lease, holder = live.lease()
    job = str(uuid.uuid4())
    # a new experiment (another config hash, so another job directory) on the same version
    saved = live.experiment
    live.experiment = live.create_experiment("p5b-fault", hyperparameters__max_checkpoints=49)
    try:
        live.put(key, original.replace(b"prompt", b"prompt ", 1))
        left = live.left()
        code, result = live.prepare(lease, holder, job)
        check(
            f"L5 the stored bytes changed after the lock: typed refusal from the mount ({code} {result})",
            code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") in ("source_unreadable", "record_content_changed"),
        )
        beat = live.beats(lease.lease_id)
        check(
            f"L5 ...after the first beat (one real row, `starting`) ({beat})",
            len(beat) == 1 and beat[0]["last_state"] == "starting" and beat[0]["j"] == job,
        )
        check(
            f"L5 ...and nothing is left in the work directory ({live.left()})", live.left() == left
        )
        live.put(key, original)
        code, result = live.prepare(lease, holder, job)
        check(
            f"L5 with the bytes restored the same lease prepares the job ({code} {result})",
            code == cli.EXIT_SUPPORTED and result.get("status") == "PREPARED",
        )
    finally:
        live.put(key, original)
        live.experiment = saved


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object-store", choices=("standin", "seaweedfs"), default="standin")
    options = parser.parse_args()
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    done = split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    live = Live(env, app_url, options.object_store)
    try:
        section_prepare_and_run(live)
        section_law12(live)
        section_boundary(live)
        section_fault(live)
    finally:
        shutil.rmtree(live.work, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
