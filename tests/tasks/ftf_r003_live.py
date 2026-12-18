"""The live training commands for the proofs (FTF-R003-P5b): `python -m workers.training
training-job prepare` then `training-job run`, driven through `workers.training.__main__.main`
exactly as a supervisor would run them, on an FTF-R003 fixture case.

What stands in, and only at the commands' own seams (the module attributes the entry point reads):
the stored job (`JOB_SOURCE`: the fixture's verified config, artifact row and splits in place of
PostgreSQL), the object store behind the base-artifact fetch (`ARTIFACT_FETCH`: the fixture's
store), the heartbeat store (`HEARTBEAT_STORE`: every token verified with the server's own
`verify_heartbeat`, the real first-beat binding rule), the lease row and the stored hardware
profile. Nothing inside `prepare_job`, `prepare_training_job`, the compile, `run_compiled_job` or
the supervisor is replaced. The real stores are proved on PostgreSQL by
tests/integration/test_ftf_r003_p5b_prepare_run.py.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ftf_r003_fixture as fix
from ftf_checkpoint_doubles import RecordingCheckpoints  # FTF-0712-P3
from packages.component_contracts.lease_heartbeat import verify_heartbeat
from workers.training import __main__ as cli
from workers.training import training_job_prepare as tp
from workers.training import worker_heartbeat as wh
from workers.training.object_store_probe import ENV_VARS

KEY = b"k" * 48
ORG = "aaaaaaaa-1111-4111-8111-111111111111"
PROJECT = "bbbbbbbb-2222-4222-8222-222222222222"
JOB = "33333333-3333-4333-8333-333333333333"
LEASE = "44444444-4444-4444-8444-444444444444"
EXPERIMENT = "66666666-6666-4666-8666-666666666666"
# `source=NO_JOB_STORE`: the entry point's job-store seam answers None (no database configured).
NO_JOB_STORE: Any = object()
# `fetch=PRODUCTION_FETCH`: the entry point's fetch seam is left at None, as in production, so the
# base artifact goes through prepare_job's own default (the boundary-routed fetch).
PRODUCTION_FETCH: Any = object()
HOLDER = "holder-1"
WORKER = "worker-1"
DEVICE_UUID = "GPU-leased"


class Store:
    """The heartbeat store as the commands see it (`SqlHeartbeatStore`'s `lease` / `binding` /
    `beat` / `recorder` / `settings`). Every token is verified with the server's own
    `verify_heartbeat`; like the real store, the first accepted beat binds the lease to its
    project, job and worker and a later beat for another is `worker_mismatch`; after
    `fail_after` beats it answers `lease_not_active`."""

    def __init__(
        self,
        *,
        facts: Any = None,
        bound: tuple[str, str, str] | None = None,
        refuse: str | None = None,
        fail_after: int | None = None,
        # A beat every second and a long expiry: `prepare` beats from the command's thread while
        # its work (the first import of the tokenizer stack included) runs in another.
        interval_seconds: int = 1,
        expiry_seconds: int = 30,
    ) -> None:
        self.facts = facts or SimpleNamespace(
            provider="local_nvidia",
            resource_id=None,
            holder_ref=HOLDER,
            fencing_epoch=7,
            state="active",
        )
        self.settings = SimpleNamespace(
            interval_seconds=interval_seconds, expiry_seconds=expiry_seconds
        )
        self.bound = bound
        self.refuse = refuse
        self.fail_after = fail_after
        self.beats: list[Any] = []
        self.asked: list[uuid.UUID] = []
        self.recorded: list[tuple[uuid.UUID, str, int, Any]] = []
        # Called with each accepted beat, after it is recorded (a proof's observation point).
        self.on_beat: Callable[[Any], None] | None = None

    def recorder(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> Callable[[Any], None]:
        def record(identity: Any) -> None:
            self.recorded.append((lease_id, holder_ref, fencing_epoch, identity))

        return record

    def lease(self, lease_id: uuid.UUID) -> Any:
        self.asked.append(lease_id)
        if isinstance(self.facts, BaseException):
            raise self.facts
        return self.facts

    def binding(self, lease_id: uuid.UUID) -> tuple[str, str, str] | None:
        self.asked.append(lease_id)
        return self.bound

    def record_run_metrics(self, lease_id: uuid.UUID, **written: Any) -> int:
        """FTF-0711-P1: the run's metrics as the real store would receive them; `refuse_metrics`
        answers with that store code instead (nothing kept)."""
        refusal = getattr(self, "refuse_metrics", None)
        if refusal is not None:
            raise wh.HeartbeatRefused(refusal)
        if not hasattr(self, "metrics_written"):
            self.metrics_written: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.metrics_written.append((lease_id, written))
        end = 1 if written.get("end_step") is not None else 0
        return len(written["train"]) + len(written["evals"]) + len(written["memory"]) + end

    def beat(self, token: str) -> Any:
        message = verify_heartbeat(token, KEY)
        if self.refuse is not None:
            raise wh.HeartbeatRefused(self.refuse)
        if self.fail_after is not None and len(self.beats) >= self.fail_after:
            raise wh.HeartbeatRefused("lease_not_active")
        binding = (str(message.project_id), str(message.job_id), message.worker_id)
        if self.bound is None:
            self.bound = binding
        elif self.bound != binding:
            raise wh.HeartbeatRefused("worker_mismatch")
        self.beats.append(message)
        if self.on_beat is not None:
            self.on_beat(message)
        return "accepted"


class Profiles:
    """The stored FTF-0705 profile reader (`SqlHardwareProfiles`): `gpu` for the leased device."""

    def __init__(self, gpu: Any = None) -> None:
        self.gpu = gpu
        self.asked: list[tuple[str, str]] = []

    def leased_profile(self, worker_id: str, device_uuid: str) -> Any:
        self.asked.append((worker_id, device_uuid))
        return self.gpu


class Source:
    """The stored job (`SqlJobSource`) over one fixture case: its verified config and artifact
    row, the fixture mount and the case's splits. `refuse` answers a typed refusal instead."""

    def __init__(
        self,
        case: fix.Case,
        *,
        mount: Callable[[Path], Any] = fix.mount,
        splits: Callable[[fix.Case], Sequence[Any]] | None = None,
        refuse: str | None = None,
    ) -> None:
        self.case = case
        self.mount = mount
        self.splits = splits
        self.refuse = refuse
        self.asked: list[tuple[uuid.UUID, uuid.UUID]] = []

    def resolve(self, project_id: uuid.UUID, experiment_id: uuid.UUID) -> tp.JobInputs:
        self.asked.append((project_id, experiment_id))
        if self.refuse is not None:
            raise tp.PrepareRefused(self.refuse)
        case = self.case
        return tp.JobInputs(
            config=case.config,
            artifact=case.artifact,
            mount=self.mount,
            splits_of=lambda _mounted: case.splits() if self.splits is None else self.splits(case),
        )


def storage_environment() -> dict[str, str]:
    """The `SOVRA_STORAGE_S3_*` variables of the fixture's connection (`fix.fx.CONNECTION`)."""
    connection = fix.fx.CONNECTION
    values = {
        "scheme": connection.endpoint.scheme,
        "host": connection.endpoint.host,
        "port": str(connection.endpoint.port),
        "region": connection.endpoint.region,
        "access_key": connection.credentials.access_key,
        "secret_key": connection.credentials.secret_key,
    }
    return {ENV_VARS[name]: value for name, value in values.items()}


# `training-job prepare` waits on its work thread. A fault that stops that thread from starting
# or from reporting leaves the command waiting for ever, so a proof bounds it: past the bound the
# proof process ends RED at once (the longest real prepare in these proofs is seconds).
PREPARE_BOUND_SECONDS = 15.0


def _hung(what: str, bound: float) -> None:
    os.write(2, f"FAIL [FTF-R003-P5b] `{what}` did not return within {bound:.0f}s\n".encode())
    os._exit(1)


@contextlib.contextmanager
def bounded(what: str, bound: float = PREPARE_BOUND_SECONDS) -> Iterator[None]:
    """A prepare that never returns fails the proof in `bound` seconds, with a typed line,
    instead of hanging until whoever runs the proof gives up."""
    watchdog = threading.Timer(bound, _hung, (what, bound))
    watchdog.daemon = True
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()


def _command(
    argv: list[str], patches: dict[str, Any], env: dict[str, str], bound: float | None = None
) -> tuple[int, dict[str, Any]]:
    saved = {name: getattr(cli, name) for name in patches}
    out, err = io.StringIO(), io.StringIO()
    guard = bounded(" ".join(argv[:2]), bound) if bound is not None else contextlib.nullcontext()
    try:
        for name, value in patches.items():
            setattr(cli, name, value)
        with guard, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, env=env)
    finally:
        for name, value in saved.items():
            setattr(cli, name, value)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else {"stderr": err.getvalue()})


class RecordingPackager:
    """The run's final adapter packager (`training_job.JobPackager`) where a proof is about the
    lease and the run, not the package: it records each call and registers nothing. The package
    itself (the base facts, the store, the registry) is FTF-0715-P3's: tests/tasks/
    test_ftf_0715_p3.py and tests/integration/test_ftf_0715_p3_real_run.py use the real one."""

    VERSION: dict[str, Any] = {"model_version_id": "recorded-by-the-packager-double"}

    def __init__(self) -> None:
        self.calls: list[tuple[str, Path]] = []

    def check(self, job: Any, request: Any) -> None:
        self.calls.append(("check", request.job_directory))

    def package(self, job: Any, request: Any) -> dict[str, Any]:
        self.calls.append(("package", request.job_directory))
        return dict(self.VERSION)


def _seams(
    store: Any, key: Any, profiles: Any, device_uuid: str | None, packager: Any = None
) -> dict[str, Any]:
    lease_rows = SimpleNamespace(get=lambda _id: SimpleNamespace(device_uuid=device_uuid))
    chosen = RecordingPackager() if packager is None else packager
    return {
        "BYOC_IDENTITY_KEY": lambda environ: key,
        "HEARTBEAT_STORE": lambda environ, org, server_key: store,
        "LEASE_STORE": lambda environ, org: lease_rows,
        "HARDWARE_PROFILES": lambda environ, org: profiles,
        "ADAPTER_PACKAGER": lambda environ: chosen,
        # FTF-0712-P3: the run's checkpoint publishing (its real-storage proof is FTF-0712-P3's)
        "CHECKPOINT_PUBLISHING": lambda environ: RecordingCheckpoints(),
    }


def prepare_command(
    case: fix.Case,
    *,
    store: Any = None,
    key: Any = KEY,
    device: str = "cpu",
    profiles: Any = None,
    device_uuid: str | None = DEVICE_UUID,
    source: Any = None,
    fetch: Callable[..., Any] | None = None,
    environ: dict[str, str] | None = None,
    **over: str,
) -> tuple[int, dict[str, Any]]:
    """`training-job prepare` for the case. `fetch=None` is the fixture's object store; pass
    `cli.ARTIFACT_FETCH`'s own default with `fetch=...` only to prove the default itself."""
    connection = fix.fx.CONNECTION
    flags = {
        "--organization-id": ORG,
        "--project-id": PROJECT,
        "--experiment-id": EXPERIMENT,
        "--job-id": JOB,
        "--lease-id": LEASE,
        "--holder-ref": HOLDER,
        "--worker-id": WORKER,
        "--artifact-bucket": connection.expected_bucket,
        "--tenant-key-prefix": connection.tenant_key_prefix,
        "--device": device,
        "--work-dir": str(case.root),
    }
    flags.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
    argv = ["training-job", "prepare"] + [x for pair in flags.items() for x in pair]
    patches = _seams(store, key, profiles, device_uuid)
    reader = Source(case) if source is None else source
    patches["JOB_SOURCE"] = lambda environ, org: None if reader is NO_JOB_STORE else reader
    patches["ARTIFACT_FETCH"] = (
        None if fetch is PRODUCTION_FETCH else case.store.fetch if fetch is None else fetch
    )
    return _command(
        argv,
        patches,
        storage_environment() if environ is None else environ,
        PREPARE_BOUND_SECONDS,
    )


def run_command(
    job: Path | str,
    digest: str,
    *,
    store: Any = None,
    key: Any = KEY,
    interpreter: str = sys.executable,
    device: str = "cpu",
    profiles: Any = None,
    device_uuid: str | None = DEVICE_UUID,
    packager: Any = None,
    **over: str,
) -> tuple[int, dict[str, Any]]:
    """`training-job run` on a prepared job directory and its inputs digest (`packager`: the
    run's packager, a `RecordingPackager` unless given)."""
    flags = {
        "--job-directory": str(job),
        "--inputs-sha256": digest,
        "--organization-id": ORG,
        "--project-id": PROJECT,
        "--job-id": JOB,
        "--lease-id": LEASE,
        "--holder-ref": HOLDER,
        "--worker-id": WORKER,
        "--device": device,
    }
    flags.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
    argv = ["training-job", "run"] + [x for pair in flags.items() for x in pair]
    patches = _seams(store, key, profiles, device_uuid, packager)
    patches["TRAINING_INTERPRETER"] = lambda: interpreter
    return _command(argv, patches, {})


class Refused(Exception):
    """A command that did not end PREPARED / COMPLETED: its typed code, reason and state, and
    which command (`stage`: `prepare` or `run`) said so."""

    def __init__(self, stage: str, exit_code: int, result: dict[str, Any]) -> None:
        super().__init__(f"{stage}: {result}")
        self.stage = stage
        self.exit_code = exit_code
        self.result = result
        self.status = result.get("status")
        self.code = result.get("code")
        self.reason = result.get("reason")
        self.state = {"BLOCKED": "blocked", "FAILED": "failed"}.get(str(self.status))


@dataclass
class Trained:
    """A job trained by the two commands: what each printed, and where the job is."""

    case: fix.Case
    job_directory: Path
    inputs_sha256: str
    prepared: dict[str, Any]
    result: dict[str, Any]
    store: Any
    receipt: dict[str, Any] = field(default_factory=dict)


def prepare(case: fix.Case, **kwargs: Any) -> tuple[Path, str]:
    """`training-job prepare`, which must end PREPARED (or ALREADY_PREPARED): the job directory
    and inputs digest it printed. Raises `Refused` otherwise."""
    kwargs.setdefault("store", Store())
    code, result = prepare_command(case, **kwargs)
    if code != cli.EXIT_SUPPORTED or result.get("status") not in ("PREPARED", "ALREADY_PREPARED"):
        raise Refused("prepare", code, result)
    return Path(result["job_directory"]), result["inputs_sha256"]


def train(
    case: fix.Case,
    *,
    device: str = "cpu",
    store: Any = None,
    profiles: Any = None,
    device_uuid: str | None = DEVICE_UUID,
    interpreter: str = sys.executable,
    source: Any = None,
    fetch: Callable[..., Any] | None = None,
) -> Trained:
    """`training-job prepare` then `training-job run` for the case, under one lease. Raises
    `Refused` (with the command that refused) unless both end well."""
    lease = Store() if store is None else store
    shared = {"store": lease, "device": device, "profiles": profiles, "device_uuid": device_uuid}
    code, prepared = prepare_command(case, source=source, fetch=fetch, **shared)
    if code != cli.EXIT_SUPPORTED or prepared.get("status") != "PREPARED":
        raise Refused("prepare", code, prepared)
    job, digest = Path(prepared["job_directory"]), prepared["inputs_sha256"]
    code, result = run_command(job, digest, interpreter=interpreter, **shared)
    if code != cli.EXIT_SUPPORTED or result.get("status") != "COMPLETED":
        raise Refused("run", code, result)
    return Trained(
        case=case,
        job_directory=job,
        inputs_sha256=digest,
        prepared=prepared,
        result=result,
        store=lease,
        receipt=result.get("receipt", {}),
    )


__all__ = [
    "DEVICE_UUID",
    "EXPERIMENT",
    "HOLDER",
    "JOB",
    "KEY",
    "LEASE",
    "NO_JOB_STORE",
    "PRODUCTION_FETCH",
    "ORG",
    "PROJECT",
    "WORKER",
    "Profiles",
    "RecordingPackager",
    "Refused",
    "Source",
    "Store",
    "Trained",
    "prepare",
    "prepare_command",
    "run_command",
    "storage_environment",
    "train",
]
