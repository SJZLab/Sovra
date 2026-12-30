"""FTF-R003-P4 on real PostgreSQL 16, as the restricted `sovra_app` role: the lease half of
`python -m workers.training training-job run` through the worker's real entry point, with the real
device lease store (FTF-0803-P2), the real heartbeat store (FTF-0802) and the real stored FTF-0705
hardware profiles.

  - a refusal that needs no lease (a wrong inputs digest) leaves the lease untouched: no beat;
  - a real ACTIVE local_nvidia lease held by the holder is accepted on a job whose publication is
    complete: one real `starting` beat is recorded, binding the lease to this project, job and
    worker in `compute_lease_heartbeats`, and the command answers `ALREADY_PUBLISHED`, launching
    nothing;
  - left by the command, the beaten lease stops beating, expires by FTF-0802's rule and the
    existing `device-lease reap-expired` takes it through verified termination (released); a lease
    refused before its first beat stays never-beaten, the orphan sweep's (FTF-0809-P2);
  - the same lease asked for another project or job (the heartbeat row's binding), by another
    holder, from another organization (row-level security), and an unknown lease all answer the
    identical `lease_not_found`; a released lease is `lease_not_active`;
  - `SqlHardwareProfiles.leased_profile`: the latest unexpired SUPPORTED profile this worker
    recorded qualifies the leased device (and is returned narrowed to it); another worker's,
    another organization's, an expired one, a device a later profile no longer qualifies and a
    device it does not list give nothing.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_r003_p4_lease.py`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_real_for_r003p4", "tests/integration/test_ftf_0803_p2_device_leases.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli_module  # noqa: E402
from workers.training import auto_input_recording as recording  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402
from workers.training.heartbeat_binding import SqlHeartbeatStore  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    BlockedEnvironment,
    GpuDevice,
    ProbeOutcome,
    SupportedNvidiaProfile,
)
from workers.training.template_quantization_fingerprint import (  # noqa: E402
    template_quantization_fingerprint,
)
from workers.training.training_job import SqlHardwareProfiles  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute.lease_heartbeat_store import HeartbeatSettings  # noqa: E402

CID = "FTF-R003-P4"
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1 << 30


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _profile(suffix: str, *, qualified: tuple[int, ...] = (0, 1)) -> SupportedNvidiaProfile:
    gpus = tuple(
        GpuDevice(
            index=n,
            name="SIMULATED GPU (FTF-R003-P4)",
            uuid=f"GPU-sim-r003p4-{suffix}-{n}",
            driver_version="550.54.15",
            memory_total_bytes=80 * GIB,
            memory_free_bytes=79 * GIB,
            compute_capability=(8, 0),
        )
        for n in (0, 1)
    )
    return SupportedNvidiaProfile(
        status="SUPPORTED",
        host_profile="linux",
        in_container=True,
        driver_version="550.54.15",
        cuda_version="12.4",
        torch_version="2.4.0",
        gpus=gpus,
        qualified_device_indices=qualified,
        bf16_supported=True,
        storage_path="/srv/sovra",
        storage_free_bytes=500 * GIB,
        object_store_bucket="sovra-artifacts",
        probes=(),
    )


def _canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _published_job() -> tuple[Path, str]:
    """A compiled job whose files hash to its manifest and whose publication is complete, built
    without the Axolotl extra (this job has none): the command's lease half runs end to end on it
    and stops at `ALREADY_PUBLISHED` without launching anything."""
    training_sha = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    job = Path(tempfile.mkdtemp(prefix="ftfr003p4-")) / training_sha
    inputs = job / "axolotl"
    inputs.mkdir(parents=True)
    # FTF-R003-P4-F1: the run requires the base the compile recorded, so the job has a real one.
    base = job.parent / "base"
    base.mkdir()
    (base / "weights.bin").write_bytes(b"base weights")
    # FTF-H014-P2: the run recomputes the template and quantization fingerprint, so the base has
    # a tokenizer config and the manifest records the fingerprint `prepare` would.
    (base / "tokenizer_config.json").write_text('{"chat_template": "{{ m }}", "eos_token": "</s>"}')
    document = {
        "adapter": "lora",
        "base_model": str(base),
        "bf16": False,
        "fp16": False,
        "load_in_4bit": False,
    }
    config = _canonical(document)
    (inputs / "config.yml").write_bytes(config)
    datasets = []
    for role in ("train", "validation"):
        body = b'{"input_ids":[1,2],"labels":[-100,2]}\n'
        (inputs / f"{role}.jsonl").write_bytes(body)
        datasets.append(
            {
                "role": role,
                "role_sha256": "e" * 64,
                "file": f"{role}.jsonl",
                "sha256": hashlib.sha256(body).hexdigest(),
                "rows": 1,
                "tokens": 2,
                "supervised_tokens": 1,
            }
        )
    manifest = _canonical(
        {
            "base_manifest_sha256": sv.base_manifest_sha256(base),
            "template_quantization_fingerprint": {
                "sha256": template_quantization_fingerprint(document, base, "rev-lease"),
                "tokenizer_revision": "rev-lease",
            },
            "format": 1,
            "max_wall_clock_seconds": 60.0,
            "training_config_sha256": training_sha,
            "config": {"file": "config.yml", "sha256": hashlib.sha256(config).hexdigest()},
            "datasets": datasets,
            "effective_hyperparameters": {},
            "dependency_tuple": {},
        }
    )
    (inputs / "compiled.json").write_bytes(manifest)
    out = job / "output"
    (out / "checkpoint-4").mkdir(parents=True)
    (out / "checkpoint-4" / "adapter_model.safetensors").write_bytes(b"checkpoint")
    (out / "adapter_model.safetensors").write_bytes(b"adapter")
    publication = {
        "generation": 1,
        "training_config_sha256": training_sha,
        "artifact": {"files": [list(f) for f in sv._publish(out, None).files]},
        "checkpoints": [
            {"step": 4, "files": [list(f) for f in sv._publish(out / "checkpoint-4", 4).files]}
        ],
    }
    (job / "publication.json").write_text(json.dumps(publication), "ascii")
    return job, hashlib.sha256(manifest).hexdigest()


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    owner = create_engine(migration_url)
    app_url = p2._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url))
    env = p2.Env(owner, factory)

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme R003P4 {suffix}", slug=f"acme-r003p4-{suffix}"),
            Organization(name=f"Globex R003P4 {suffix}", slug=f"globex-r003p4-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id
    server_key = os.urandom(32)
    leases = SqlLeaseStore(factory, org_a, request_id="req-r003p4")

    def device(n: int) -> Any:
        return lp.InventoryDevice(
            n, "SIMULATED GPU (FTF-R003-P4)", f"GPU-sim-r003p4-{suffix}-{n}", "550",
            80 * GIB, 79 * GIB, (8, 0), True,
        )  # fmt: skip

    held, _ = leases.acquire("holder-r003p4", 10 * GIB, (device(0),))
    project, job, other = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    job_directory, digest = _published_job()
    cli_env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "5",
        "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "10",
    }

    def run(**over: str) -> tuple[int, dict[str, Any]]:
        flags = {
            "--job-directory": str(job_directory),
            "--inputs-sha256": digest,
            "--organization-id": str(org_a),
            "--project-id": project,
            "--job-id": job,
            "--lease-id": held.lease_id,
            "--holder-ref": "holder-r003p4",
            "--worker-id": "worker-r003p4",
            "--device": "cpu",
        }
        flags.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
        return cli("training-job", "run", *[x for p in flags.items() for x in p])

    class SimulatedGpuHost:
        """FTF-0802-F1: the reap's local termination verifies the device free on THIS host. The
        simulated GPU (as tests/integration/test_ftf_0802_heartbeat.py): nvidia-smi lists the
        leased simulated devices and no compute process on them."""

        def run(self, argv: Any, timeout: float) -> Any:
            from workers.training.nvidia_environment_validation import CommandResult

            if "--query-gpu=uuid" in argv:
                return CommandResult(0, "".join(f"{device(n).uuid}\n" for n in range(2)), "")
            if "--query-compute-apps=gpu_uuid,pid" in argv:
                return CommandResult(0, "", "")
            return CommandResult(None, "", "unexpected")

    class RecordingPackager:
        """FTF-0715-P3: the run's adapter packager where this proof is about the lease: it
        records each call and registers nothing (the package store and registry are
        tests/integration/test_ftf_0715_p3_real_run.py's)."""

        def check(self, job: Any, request: Any) -> None:
            return None

        def package(self, job: Any, request: Any) -> dict[str, Any]:
            return {"model_version_id": "recorded-by-the-packager-double"}

    def cli(*argv: str) -> tuple[int, dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        saved = cli_module.BYOC_IDENTITY_KEY, cli_module.ADAPTER_PACKAGER
        cli_module.BYOC_IDENTITY_KEY = lambda environ: server_key  # the secret manager, swapped
        cli_module.ADAPTER_PACKAGER = lambda environ: RecordingPackager()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli_module.main(list(argv), cli_env, host=cast(Any, SimulatedGpuHost()))
        finally:
            cli_module.BYOC_IDENTITY_KEY, cli_module.ADAPTER_PACKAGER = saved
        try:
            return rc, json.loads(out.getvalue())
        except ValueError:
            return rc, {"stderr": err.getvalue()[-300:]}

    def beats_of(lease_id: str) -> list[dict[str, Any]]:
        return env.rows(
            "SELECT project_id::text AS p, job_id::text AS j, worker_id AS w, provider, "
            "holder_ref, last_state, seq FROM compute_lease_heartbeats "
            "WHERE lease_id = CAST(:l AS uuid)",
            l=lease_id,
        )

    # Refusals that need no lease touch nothing: no heartbeat row appears.
    rc, tampered = run(inputs_sha256="0" * 64)
    check(
        f"a wrong inputs digest: BLOCKED inputs_tampered ({rc} {tampered})",
        rc == cli_module.EXIT_BLOCKED and tampered.get("code") == "inputs_tampered",
    )
    check("...the lease was not beaten (no heartbeat row)", beats_of(held.lease_id) == [])

    # FTF-R003-P4-F1: a base that is not the compiled one is refused before the first beat.
    weights = job_directory.parent / "base" / "weights.bin"
    weights.write_bytes(b"other weights")
    rc, modified = run()
    check(
        f"the base changed after the compile: BLOCKED base_modified ({rc} {modified})",
        rc == cli_module.EXIT_BLOCKED and modified.get("code") == "base_modified",
    )
    check("...the lease was not beaten (no heartbeat row)", beats_of(held.lease_id) == [])
    weights.write_bytes(b"base weights")

    rc, result = run()
    check(
        f"a real ACTIVE lease of the holder, a complete publication: ALREADY_PUBLISHED ({result})",
        rc == cli_module.EXIT_SUPPORTED
        and result
        == {
            "status": "ALREADY_PUBLISHED",
            "code": "publication_complete",
            "receipt": {"publication_generation": 1},
            # FTF-0715-P3: a complete publication's adapter package is registered (here by the
            # recording packager) and reported.
            "version": {"model_version_id": "recorded-by-the-packager-double"},
        },
    )
    beat = beats_of(held.lease_id)
    check(
        f"...real beats bound the lease to this project, job and worker: the first (`starting`), "
        f"then one `finishing` before the adapter package (FTF-0715-P3), the row's latest ({beat})",
        len(beat) == 1
        and (
            beat[0]["p"],
            beat[0]["j"],
            beat[0]["w"],
            beat[0]["provider"],
            beat[0]["holder_ref"],
            beat[0]["last_state"],
        )
        == (project, job, "worker-r003p4", "local_nvidia", "holder-r003p4", "finishing"),
    )
    first_seq = beat[0]["seq"]
    rc, again = run()
    check(f"the same project, job and worker again: accepted ({again})", again == result)

    answers = {
        "another project": run(project_id=other),
        "another job": run(job_id=other),
        "another holder": run(holder_ref="holder-other"),
        "another organization (row-level security)": run(organization_id=str(org_b)),
        "an unknown lease": run(lease_id=str(uuid.uuid4())),
    }
    for label, (rc, answer) in answers.items():
        check(
            f"{label}: BLOCKED lease_not_found, exactly like an unknown lease ({rc} {answer})",
            rc == cli_module.EXIT_BLOCKED
            and answer == {"status": "BLOCKED", "code": "lease_not_found"},
        )
    bound = beats_of(held.lease_id)
    check(
        "...none of them rebound the lease: still this project's, job's and worker's",
        len(bound) == 1 and (bound[0]["p"], bound[0]["j"], bound[0]["w"])
        == (project, job, "worker-r003p4"),
    )  # fmt: skip
    check("...the last accepted beat is the second run's", bound[0]["seq"] > first_seq)
    # Whatever would refuse next, a lease bound to another project answers only lease_not_found.
    broken, broken_digest = _published_job()
    shutil.rmtree(broken / "output")
    rc, own_broken = run(job_directory=str(broken), inputs_sha256=broken_digest)
    check(
        f"this project, a broken publication: resume_incompatible ({own_broken})",
        own_broken.get("code") == "resume_incompatible",
    )
    rc, own_cuda = run(device="cuda")
    check(f"this project, cuda with no profile: profile_missing ({own_cuda})",
          own_cuda == {"status": "BLOCKED", "code": "profile_missing"})  # fmt: skip
    for label, over in (
        ("cuda with no profile", {"device": "cuda"}),
        ("a broken publication", {"job_directory": str(broken), "inputs_sha256": broken_digest}),
    ):
        rc, answer = run(project_id=other, **over)
        check(
            f"another project, {label}: exactly lease_not_found ({rc} {answer})",
            rc == cli_module.EXIT_BLOCKED
            and answer == {"status": "BLOCKED", "code": "lease_not_found"},
        )

    # A lease refused before its first beat stays never-beaten; one beaten and left goes stale.
    never, _ = leases.acquire("holder-r003p4-b", 10 * GIB, (device(1),))
    rc, _r = run(lease_id=never.lease_id, holder_ref="holder-r003p4-b", inputs_sha256="1" * 64)
    check("a second lease refused on its inputs is never beaten", beats_of(never.lease_id) == [])
    time.sleep(16)  # past the 10-second expiry plus the 5-second reap grace (FTF-0802-F1, 0058)
    store = SqlHeartbeatStore(
        factory,
        org_a,
        settings=HeartbeatSettings(interval_seconds=5, expiry_seconds=10),
        server_key=server_key,
        request_id="req-r003p4",
    )
    expired = [e.lease_id for e in store.expired("local_nvidia")]
    check(
        f"the beaten lease, left by the command, stopped beating and expired ({expired})",
        held.lease_id in expired and never.lease_id not in expired,
    )
    check(
        "the never-beaten lease is the orphan sweep's (unbeaten), as before the command",
        never.lease_id in store.unbeaten("local_nvidia"),
    )
    rc, reaped = cli("device-lease", "reap-expired", "--organization-id", str(org_a))
    entries = {e["lease_id"]: e for e in reaped.get("entries", [])}
    check(
        f"the existing reaper takes it through verified termination ({rc} {reaped})",
        rc == 0
        and reaped.get("status") == "REAPED"
        and entries.get(held.lease_id, {}).get("status") == "CLEARED",
    )
    state = env.rows(
        "SELECT state FROM compute_device_leases WHERE id = CAST(:l AS uuid)", l=held.lease_id
    )
    check("...the lease is released", state == [{"state": "released"}])
    rc, released = run()
    check(
        f"a released lease: BLOCKED lease_not_active ({rc} {released})",
        rc == cli_module.EXIT_BLOCKED
        and released == {"status": "BLOCKED", "code": "lease_not_active"},
    )
    rc, elsewhere = run(project_id=other)
    check(
        f"the released lease asked for by another project: lease_not_found ({rc} {elsewhere})",
        rc == cli_module.EXIT_BLOCKED
        and elsewhere == {"status": "BLOCKED", "code": "lease_not_found"},
    )

    # --- the stored FTF-0705 profile of the leased device ---
    for org in (org_a, org_b):
        recording.record_hardware_profile_result(
            factory, org, _profile(suffix), worker_id="worker-r003p4", request_id="req-r003p4"
        )
    reader = SqlHardwareProfiles(factory, org_a)
    gpu = reader.leased_profile("worker-r003p4", f"GPU-sim-r003p4-{suffix}-0")
    check(
        f"the recorded SUPPORTED profile qualifies the leased device ({gpu})",
        gpu is not None
        and (gpu.gpus[0].index, gpu.gpus[0].memory_total_bytes, gpu.qualified_device_indices)
        == (0, 80 * GIB, (0,)),
    )
    check(
        "another worker's profile gives nothing",
        reader.leased_profile("worker-other", f"GPU-sim-r003p4-{suffix}-0") is None,
    )
    check(
        "a device the profile does not list gives nothing",
        reader.leased_profile("worker-r003p4", "GPU-other") is None,
    )
    other_org = SqlHardwareProfiles(factory, uuid.uuid4())
    check(
        "an organization with no profile of its own sees none (row-level security)",
        other_org.leased_profile("worker-r003p4", f"GPU-sim-r003p4-{suffix}-0") is None,
    )
    recording.record_hardware_profile_result(
        factory, org_a, _profile(suffix, qualified=(1,)), worker_id="worker-r003p4",
        request_id="req-r003p4",
    )  # fmt: skip
    check(
        "the latest profile decides: a device it no longer qualifies gives nothing",
        reader.leased_profile("worker-r003p4", f"GPU-sim-r003p4-{suffix}-0") is None
        and reader.leased_profile("worker-r003p4", f"GPU-sim-r003p4-{suffix}-1") is not None,
    )
    later = SqlHardwareProfiles(
        factory, org_a, now=lambda: datetime.now(UTC) + timedelta(days=3650)
    )
    check(
        "an expired profile gives nothing",
        later.leased_profile("worker-r003p4", f"GPU-sim-r003p4-{suffix}-1") is None,
    )
    check(
        "...while organization B's own profile is still read for B",
        SqlHardwareProfiles(factory, org_b).leased_profile(
            "worker-r003p4", f"GPU-sim-r003p4-{suffix}-0"
        )
        is not None,
    )
    # The latest profile decides: a newer BLOCKED one leaves nothing qualified.
    recording.record_hardware_profile_result(
        factory, org_b, _blocked(), worker_id="worker-r003p4", request_id="req-r003p4"
    )
    check(
        "a newer BLOCKED profile after a SUPPORTED one gives nothing",
        SqlHardwareProfiles(factory, org_b).leased_profile(
            "worker-r003p4", f"GPU-sim-r003p4-{suffix}-0"
        )
        is None,
    )
    # Expiry is exclusive of its instant: at expires_at the profile is already expired.
    latest = env.rows(
        "SELECT expires_at FROM worker_hardware_profiles WHERE organization_id = :o "
        "ORDER BY recorded_at DESC, id DESC LIMIT 1",
        o=org_a,
    )[0]["expires_at"]
    at = SqlHardwareProfiles(factory, org_a, now=lambda: latest)
    before = SqlHardwareProfiles(factory, org_a, now=lambda: latest - timedelta(microseconds=1))
    device1 = f"GPU-sim-r003p4-{suffix}-1"
    check(
        "a profile is read until its expiry instant and not at it",
        before.leased_profile("worker-r003p4", device1) is not None
        and at.leased_profile("worker-r003p4", device1) is None,
    )
    finish()


def _blocked() -> BlockedEnvironment:
    return BlockedEnvironment(
        status="BLOCKED",
        failed_probe="nvidia_smi",
        code="nvidia_smi_missing",
        detail="nvidia-smi is not installed",
        failed_probes=("nvidia_smi",),
        probes=(ProbeOutcome(probe="nvidia_smi", status="failed", code="nvidia_smi_missing"),),
    )


def finish() -> None:
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} lease check(s) failed")
        sys.exit(1)
    print(f"{CID} training-job run on the live database: all {CHECKS[0]} checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
