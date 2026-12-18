"""`training-job prepare`: one job prepared and compiled on Factory data, under its device lease
(FTF-R003-P5b; FINE_TUNING_FACTORY_RELEASE_1.md Sections 16, 17, 19, 67, 78).

The step before `training-job run` (`training_job.py`). A job is one stored training experiment
(FTF-0701: an immutable resolved configuration that names its base artifact and its split
manifest); its approved dataset version is that split manifest, locked, with the frozen hash the
experiment was created against. `prepare` resolves both as the application role, prepares the job
directory through FTF-0706's `prepare_training_job` with the dataset mounted by
`TrainingDataMount` (FTF-R003-P5a), compiles it (`compile_axolotl_inputs`, which records the
organization, the project and the launch gate) and prints the job directory and the inputs digest
`training-job run` takes. In this order:

  1. what is known before any work, each refusal BLOCKED with NO beat sent and nothing written:
     the device; the job identity key and the heartbeat store; the lease, read only, exactly as
     `run` reads it (this organization's ACTIVE `local_nvidia` lease at `holder_ref`, not bound
     to another project, job or worker); the experiment (`experiment_not_found`,
     `config_integrity_failed`) and its base artifact (`artifact_not_found`); the dataset
     version: missing, another project's and another organization's are one
     `dataset_version_not_found`, not locked is `dataset_version_not_approved`, a frozen hash
     that is not the experiment's is `dataset_version_changed`, and the split store's own
     refusals keep their code; then Law 12 on every served row and source
     (`TrainingDataMount.check_sources`: `heldout_split_refused`, `dataset_purpose_refused`,
     `dataset_not_found`, `mapping_purpose_refused`); the device rule: `cpu` only for an fp32
     LoRA job (`cpu_proof_not_eligible`), `cuda` only on the worker's stored SUPPORTED profile
     for the leased GPU (`profile_missing`);
  2. the job directory, all-or-none (see "The job directory" below);
     the compile records the template and quantization fingerprint (FTF-H014-P2,
     `template_quantization_fingerprint.py`) that `run` and every resume recompute;
  3. the work, in its own thread: the base artifact and its chat template (FTF-0706 / FTF-0707:
     an unverified base never sees data), then the first `starting` beat -- sent only when the
     mount is about to begin; it binds the lease to this project, job and worker or is refused --
     then the mount, every training conversation through the renderer, the CPU parameter cap
     (`cpu_proof_not_eligible`) or the QLoRA gate on the leased profile (`qlora_*`), and the
     compile. From that first beat the command beats on the lease's interval through the one
     beat schedule `run` uses (`supervisor.wait_beating` inside `worker_heartbeat.beating`); a
     lost lease ends the command FAILED `lease_lost`.

A refusal before the first beat is BLOCKED; after it the outcome is FAILED (or BLOCKED when the
refusing step says the state is blocked), as `run` reports its own. Either way the job directory
and its marker are removed: nothing is left behind. The one exception is a lost lease whose work
does not stop within `CANCEL_GRACE_SECONDS` (a hung read): the command then returns
`lease_lost` and leaves the directory and its marker as they are, for an operator.

The job directory. `<workspace>/<config_sha256>` (FTF-0706's name) is prepared under an owner
marker `<workspace>/<config_sha256>.preparing` (organization, project, lease, config hash),
created exclusively BEFORE the directory and held under an exclusive lock while the command
works; it is removed when the command ends, prepared or not. A later prepare finds:

  - a complete directory (its `axolotl/compiled.json` verifies in full and records this
    organization and project): ALREADY_PREPARED with the same inputs digest; nothing is mounted,
    compiled or beaten again;
  - this lease's own marker and no complete directory (a killed prepare): the unfinished
    directory is removed and the job prepared again -- a prepare only ever removes its own
    unfinished work;
  - a marker that is locked, or one that was removed between being opened and being locked
    (its prepare just finished): `prepare_in_progress`; the directory is looked at again under
    the lock, so a prepare that completed in between is ALREADY_PREPARED, never redone;
  - anything else (a directory with no marker, another organization's, project's or lease's
    marker, a complete directory of another owner): `job_directory_exists`, nothing touched.
    An operator removes a dead lease's directory and marker.

It acquires, releases and reserves nothing. Disclosed remainder (FTF-0801): the signed job-spec
receive, admission, the Temporal activity that invokes `prepare` then `run`, retries and
cancellation. The first beat is at the mount, by the Control plane's ruling, so the base artifact's
download still counts against the lease's first-beat window.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from workers.training import final_adapter_packaging as fp
from workers.training import training_job as tj
from workers.training import worker_heartbeat as wh
from workers.training.adapters.axolotl_adapter.config_compiler import (
    COMPILE_DIRECTORY,
    INPUTS_MANIFEST,
    AxolotlConfigError,
    DatasetSplit,
    compile_axolotl_inputs,
    inputs_sha256,
    load_compiled_inputs,
)
from workers.training.adapters.axolotl_adapter.supervisor import (
    AxolotlRunError,
    base_manifest_sha256,
    wait_beating,
)
from workers.training.base_artifact_loading import BaseArtifactLoadError, _fetch_in_boundary
from workers.training.chat_template_validation import (
    ChatTemplateValidationError,
    TrainingConversation,
)
from workers.training.qlora_eligibility import (
    QloraIneligible,
    gate_inputs_of,
    qlora_eligibility_of,
)
from workers.training.training_config_schema import ResolvedTrainingConfig
from workers.training.training_data_mount import TrainingDataMount, TrainingDataMountError
from workers.training.training_job_preparation import prepare_training_job

__all__ = [
    "CANCEL_GRACE_SECONDS",
    "CPU_PROOF_MAX_PARAMETERS",
    "MARKER_SUFFIX",
    "JobInputs",
    "JobSource",
    "PrepareOutcome",
    "PrepareRefused",
    "PrepareRequest",
    "SqlJobSource",
    "prepare_job",
]

CPU_PROOF_MAX_PARAMETERS: Final = 1_000_000
MARKER_SUFFIX: Final = ".preparing"
# How long a cancelled prepare may take to stop after its lease is lost.
CANCEL_GRACE_SECONDS: Final = 30.0
_ON_GPU: Final = {"cpu": False, "cuda": True}
# The methods whose eligibility is judged on the leased GPU before the compile (FTF-0709).
_GATED_ON_THE_LEASED_PROFILE: Final = frozenset({"qlora"})
# The split store's refusals that are about the version as a whole: one answer for a version this
# caller may not see, one for a version that is not approved (locked).
# The experiment store's refusals: a broken stored document keeps its code, anything else is one
# "not found".
_EXPERIMENT_CODES: Final = {"config_integrity_failed": "config_integrity_failed"}
_VERSION_CODES: Final = {
    "manifest_not_found": "dataset_version_not_found",
    "manifest_not_locked": "dataset_version_not_approved",
}


@dataclass(frozen=True)
class PrepareRequest:
    organization_id: uuid.UUID
    project_id: str
    experiment_id: str
    job_id: str
    lease_id: str
    holder_ref: str
    worker_id: str
    workspace_root: Path
    device: str


@dataclass(frozen=True)
class PrepareOutcome:
    """What the command prints: `PREPARED` / `ALREADY_PREPARED` (exit 0, with the job directory
    and the inputs digest `training-job run` takes), `BLOCKED` (exit 3, refused before the first
    beat) or `FAILED` (exit 3, refused or failed after it)."""

    status: str
    code: str | None = None
    reason: str | None = None
    job_directory: str | None = None
    inputs_sha256: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("PREPARED", "ALREADY_PREPARED")

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


class PrepareRefused(Exception):
    """A typed refusal of the job's stored inputs. `code` is static."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class JobInputs:
    """One job's stored inputs, resolved and checked before any work: the verified configuration,
    the base artifact row, and the dataset mount with its splits reader."""

    config: ResolvedTrainingConfig
    artifact: Any
    mount: Callable[[Path], Any]
    splits_of: Callable[[Any], Sequence[DatasetSplit]]


class JobSource(Protocol):
    def resolve(self, project_id: uuid.UUID, experiment_id: uuid.UUID) -> JobInputs: ...


def _blocked(code: str, reason: str | None = None) -> PrepareOutcome:
    return PrepareOutcome(status="BLOCKED", code=code, reason=reason)


# -- the stored job (app role, row-level security) ----------------------------------------------


class SqlJobSource:
    """The experiment, its base artifact and its approved dataset version, read in the
    organization's tenant-scoped session; the mount it returns is `TrainingDataMount` over the
    rows `load_training_split` served, already checked source by source (Law 12)."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        organization_id: uuid.UUID,
        *,
        storage: Callable[[], Any],
    ) -> None:
        self._factory = session_factory
        self._org = organization_id
        self._storage = storage

    def resolve(self, project_id: uuid.UUID, experiment_id: uuid.UUID) -> JobInputs:
        from app.artifacts.artifact_crud import ArtifactNotFoundError, get_artifact
        from app.datasets.dataset_split_manifest_store import (
            SplitManifestError,
            load_training_split,
        )
        from app.db.tenant_context import TenantContext, tenant_scoped_session_for
        from app.training.training_experiment_store import (
            TrainingExperimentError,
            get_training_experiment,
        )

        context = TenantContext(organization_id=self._org)
        with tenant_scoped_session_for(self._factory, context) as session:
            try:
                experiment = get_training_experiment(session, context, project_id, experiment_id)
            except TrainingExperimentError as refused:
                raise PrepareRefused(
                    _EXPERIMENT_CODES.get(refused.code, "experiment_not_found")
                ) from None
            config = ResolvedTrainingConfig(
                doc=experiment.config_json, config_sha256=experiment.config_sha256
            )
            frozen = experiment.frozen_manifest_sha256
            try:
                artifact = get_artifact(session, context, experiment.trainable_artifact_id)
            except ArtifactNotFoundError:
                raise PrepareRefused("artifact_not_found") from None
            session.expunge(artifact)
            try:
                split = load_training_split(
                    session,
                    context,
                    project_id=project_id,
                    manifest_id=experiment.split_manifest_id,
                )
            except SplitManifestError as refused:
                raise PrepareRefused(_VERSION_CODES.get(refused.code, refused.code)) from None
        if split.frozen_manifest_sha256 != frozen:
            # Locked, but not the version the experiment was created against.
            raise PrepareRefused("dataset_version_changed")
        storage = self._storage()
        if storage is None:
            raise PrepareRefused("storage_not_configured")
        server = config.doc["server"]
        mount = TrainingDataMount(
            self._factory,
            organization_id=self._org,
            project_id=project_id,
            rows=split.rows,
            role_sha256={
                "train": server["train_role_sha256"],
                "validation": server["validation_role_sha256"],
            },
            storage=storage,
        )
        try:
            # Law 12, before any work: every served row's role, every source's purpose, project
            # and approved mapping. Nothing is read and nothing is written here.
            mount.check_sources()
        except TrainingDataMountError as refused:
            raise PrepareRefused(refused.code) from None
        return JobInputs(
            config=config, artifact=artifact, mount=mount.mount, splits_of=mount.splits_of
        )


# -- the job directory: marker, lock, all-or-none -----------------------------------------------


class _Marker:
    """The owner marker beside a job directory, held under an exclusive lock."""

    def __init__(self, path: Path, descriptor: int) -> None:
        self.path = path
        self._descriptor = descriptor

    def remove(self) -> None:
        """Removes the marker (still locked, so nobody else can have taken it) and unlocks."""
        try:
            self.path.unlink(missing_ok=True)
        finally:
            self.release()

    def release(self) -> None:
        os.close(self._descriptor)


def _owner(request: PrepareRequest, config_sha256: str) -> dict[str, str]:
    return {
        "organization_id": str(request.organization_id),
        "project_id": request.project_id,
        "lease_id": request.lease_id,
        "config_sha256": config_sha256,
    }


def _take_marker(path: Path, owner: Mapping[str, str]) -> tuple[_Marker, bool] | PrepareOutcome:
    """This prepare's marker, locked, and whether it was already there: created exclusively, or
    an existing one that is exactly this owner's (a killed prepare of the same lease). A locked
    marker is `prepare_in_progress`; any other marker is `job_directory_exists` and is left as
    it is."""
    text = json.dumps(dict(owner), sort_keys=True)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    created = True
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        created = False
        try:
            descriptor = os.open(path, flags)
        except OSError:
            return _blocked("job_directory_exists", "marker_unreadable")
    except OSError:
        return _blocked("workspace_unavailable", "marker_not_creatable")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        return _blocked("prepare_in_progress")
    if not _still_at(descriptor, path):
        # The marker was removed (its prepare finished) between the open and the lock: what is
        # locked is no longer the marker on disk, so it proves nothing about the directory.
        os.close(descriptor)
        return _blocked("prepare_in_progress", "marker_changed_while_it_was_taken")
    if created:
        os.write(descriptor, text.encode("ascii"))
    elif os.read(descriptor, 4096) != text.encode("ascii"):
        os.close(descriptor)
        return _blocked("job_directory_exists", "marker_of_another_owner_or_lease")
    return _Marker(path, descriptor), not created


def _still_at(descriptor: int, path: Path) -> bool:
    """Whether the open file is still the one at `path` (same device and inode)."""
    held = os.fstat(descriptor)
    try:
        on_disk = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (on_disk.st_dev, on_disk.st_ino)


def _complete(request: PrepareRequest, job_directory: Path) -> str | None:
    """The inputs digest of a complete directory of this organization and project, or None: the
    manifest must verify in full (`load_compiled_inputs` on its own digest, every file it names)
    and record this owner."""
    manifest = job_directory / COMPILE_DIRECTORY / INPUTS_MANIFEST
    try:
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        job = load_compiled_inputs(job_directory, digest)
    except (OSError, AxolotlConfigError):
        return None
    if (job.organization_id, job.project_id) != (str(request.organization_id), request.project_id):
        return None
    return digest


# -- the work and its beats ---------------------------------------------------------------------


def _base_facts(config: ResolvedTrainingConfig, artifact: Any, base: Any) -> dict[str, Any]:
    """FTF-0715-P3: what this prepare verified about the base, recorded for the package: the
    artifact, its pinned revision and weights digest, the manifest of the verified base files,
    the tokenizer revision and the FTF-0706 digests of its files, the chat template digest, the
    license and the organization's acceptance of it (the artifact row's, which the FTF-0706 load
    just required). A base it cannot record whole stops the prepare (`base_unresolved`)."""
    accepted_at = artifact.license_accepted_at
    try:
        return fp.base_facts(
            fp.BaseRefs(
                trainable_artifact_id=base.artifact_id,
                base_model_revision=base.base_revision,
                weights_digest=base.weights_digest,
                base_manifest_sha256=base_manifest_sha256(base.directory),
                tokenizer_revision=config.doc["tokenizer"]["revision"],
                chat_template_sha256=base.tokenizer_config.chat_template_sha256,
                license_id=artifact.license_id,
                tokenizer_files=tuple(
                    (item.path, item.sha256)
                    for item in sorted(base.files, key=lambda f: f.path)
                    if item.path in fp.TOKENIZER_FILES
                ),
            ),
            license_accepted_by=str(artifact.license_accepted_by or ""),
            license_accepted_at="" if accepted_at is None else accepted_at.isoformat(),
        )
    except fp.PackagingError as refused:
        raise _Stop(
            PrepareOutcome(status="FAILED", code=refused.code, reason=refused.reason)
        ) from None


class _Stop(Exception):
    """The work stops: its lease's first beat was refused, or the command cancelled it."""

    def __init__(self, outcome: PrepareOutcome) -> None:
        super().__init__(outcome.code)
        self.outcome = outcome


class _Work:
    """The prepare and compile in their own thread, so that the command's thread can beat. It is
    what `wait_beating` waits on; `beater` is set once the first beat was accepted."""

    def __init__(self, body: Callable[[_Work], str]) -> None:
        self.beater: wh.Heartbeater | None = None
        self.digest: str | None = None
        self.error: BaseException | None = None
        self.cancelled = threading.Event()
        self.began_or_done = threading.Event()
        self._done = threading.Event()
        self._body = body
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:
            self.digest = self._body(self)
        except BaseException as error:  # noqa: BLE001 -- handed to the command's thread
            self.error = error
        finally:
            self._done.set()
            self.began_or_done.set()

    def began(self, beater: wh.Heartbeater) -> None:
        self.beater = beater
        self.began_or_done.set()

    def check(self) -> None:
        if self.cancelled.is_set():
            raise _Stop(PrepareOutcome(status="FAILED", code="lease_lost"))

    def done(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("training-job prepare", 0.0)
        return 0


def _status_of(error: BaseException, beaten: bool) -> str:
    return "FAILED" if beaten and getattr(error, "state", "failed") != "blocked" else "BLOCKED"


_TYPED: Final = (
    BaseArtifactLoadError,
    ChatTemplateValidationError,
    TrainingDataMountError,
    AxolotlConfigError,
    AxolotlRunError,
    QloraIneligible,
)


def prepare_job(
    request: PrepareRequest,
    *,
    server_key: bytes | None,
    store: tj.LeaseFactsPort | None,
    source: Callable[[], JobSource | None],
    connection: Callable[[], Any],
    leased_device_uuid: Callable[[], str | None],
    profiles: Callable[[], tj.HardwareProfiles | None],
    policy: Any = None,
    # The base-artifact fetch goes through the private boundary on `training` when one is
    # configured (plain FTF-H006 `guarded_fetch` when not) -- prepare_training_job's own default.
    fetch: Callable[..., Any] = _fetch_in_boundary,
) -> PrepareOutcome:
    """Prepares and compiles one job under its lease; see the module docstring."""
    on_gpu = _ON_GPU.get(request.device)
    if on_gpu is None:
        return _blocked("device_invalid")
    if server_key is None:
        return _blocked("key_not_configured")
    if store is None:
        return _blocked("heartbeat_store_not_configured")
    facts = tj._lease_facts(request, store)
    if isinstance(facts, tj.JobOutcome):
        return _blocked(str(facts.code), facts.reason)
    reader = source()
    if reader is None:
        return _blocked("job_store_not_configured")
    try:
        inputs = reader.resolve(uuid.UUID(request.project_id), uuid.UUID(request.experiment_id))
    except PrepareRefused as refused:
        return _blocked(refused.code)
    config = inputs.config
    precision = config.doc["precision"]["compute_dtype"]
    profile = None
    if on_gpu:
        device_uuid = leased_device_uuid()
        stored = profiles()
        if device_uuid is not None and stored is not None:
            profile = stored.leased_profile(request.worker_id, device_uuid)
        if profile is None:
            return _blocked("profile_missing")
    elif (config.method, precision) != ("lora", "fp32"):
        # `cpu` is a real CPU run of an fp32 LoRA job, never a GPU job's stand-in.
        return _blocked("cpu_proof_not_eligible", "cpu_runs_fp32_lora_only")

    workspace = request.workspace_root
    job_directory = workspace / config.config_sha256
    done = _complete(request, job_directory)
    if done is not None:
        return PrepareOutcome(
            status="ALREADY_PREPARED", job_directory=str(job_directory), inputs_sha256=done
        )
    taken = _take_marker(
        workspace / (config.config_sha256 + MARKER_SUFFIX), _owner(request, config.config_sha256)
    )
    if isinstance(taken, PrepareOutcome):
        return taken
    marker, found = taken
    # Under the lock, look again: a prepare that held the marker until a moment ago may have
    # completed the directory since the first look. A complete directory is never redone.
    done = _complete(request, job_directory)
    if done is not None:
        marker.remove()
        return PrepareOutcome(
            status="ALREADY_PREPARED", job_directory=str(job_directory), inputs_sha256=done
        )
    if found:
        # This lease's own marker was already there: the directory is its unfinished work (a
        # complete one returned above), so it goes and the job is prepared again.
        shutil.rmtree(job_directory, ignore_errors=True)
    elif job_directory.exists() or job_directory.is_symlink():
        # A directory nobody marked: not this prepare's to touch.
        marker.remove()
        return _blocked("job_directory_exists", "directory_without_a_marker")

    def body(work: _Work) -> str:
        def mount(data_dir: Path) -> Any:
            # The base artifact and its chat template passed: the mount is about to begin, so
            # this is the first beat. It binds the lease to this job and worker, or is refused.
            beater = tj._first_beat(request, store, server_key, facts)
            if isinstance(beater, tj.JobOutcome):
                raise _Stop(_blocked(str(beater.code), beater.reason))
            work.began(beater)
            return inputs.mount(data_dir)

        def training_conversations(mounted: Any) -> Sequence[TrainingConversation]:
            by_role: dict[str, Sequence[TrainingConversation]] = {}
            for split in inputs.splits_of(mounted):
                by_role.setdefault(split.role, list(split.conversations))
            return by_role.get("train", [])

        prepared = prepare_training_job(
            config,
            inputs.artifact,
            connection=connection(),
            workspace_root=workspace,
            mount_datasets=mount,
            training_conversations=training_conversations,
            policy=policy,
            fetch=fetch,
        )
        try:
            work.check()
            if not on_gpu:
                parameters = sum(
                    math.prod(info.shape)
                    for _, header in prepared.base.weights
                    for _, info in header.tensors
                )
                if parameters > CPU_PROOF_MAX_PARAMETERS:
                    raise _Stop(
                        PrepareOutcome(
                            status="FAILED",
                            code="cpu_proof_not_eligible",
                            reason="base_model_too_large_for_cpu_proof",
                        )
                    )
            elif config.method in _GATED_ON_THE_LEASED_PROFILE:
                # Judged on the leased device before anything is compiled; `run` judges the
                # recorded gate again on the device it is given.
                qlora_eligibility_of(config.doc, prepared.base, profile)
            compiled = compile_axolotl_inputs(
                config,
                job_directory=prepared.job_directory,
                base_directory=prepared.base.directory,
                renderer=prepared.chat_renderer,
                splits=inputs.splits_of(prepared.datasets),
                organization_id=str(request.organization_id),
                project_id=request.project_id,
                launch_gate=gate_inputs_of(config.doc, prepared.base),
                base_facts=_base_facts(config, inputs.artifact, prepared.base),
                # FTF-H014-P2: the template and quantization fingerprint, recorded for `run`.
                tokenizer_revision=config.doc["tokenizer"]["revision"],
            )
            return inputs_sha256(compiled)
        except BaseException:
            shutil.rmtree(prepared.job_directory, ignore_errors=True)
            raise

    work = _Work(body)
    work.start()
    work.began_or_done.wait()
    beater = work.beater
    if beater is not None:
        try:
            with wh.beating(beater, "starting"):
                wait_beating(work, math.inf, time.monotonic())
        except AxolotlRunError as lost:
            work.cancelled.set()
            if not work.done(CANCEL_GRACE_SECONDS):
                # The work is still writing: its directory and marker stay, for an operator.
                marker.release()
                return PrepareOutcome(
                    status="FAILED", code=lost.code, reason="prepare_did_not_stop_in_time"
                )
            if work.error is None:
                # It finished (or was compiling) while the lease was lost: nothing is handed to
                # `run`, and the directory it made goes.
                shutil.rmtree(job_directory, ignore_errors=True)
                work.error = lost
    work.done()
    error = work.error
    if error is None:
        marker.remove()
        return PrepareOutcome(
            status="PREPARED", job_directory=str(job_directory), inputs_sha256=work.digest
        )
    # The work removed the directory it made (`prepare_training_job` and `body` each remove
    # their own on failure); a directory this prepare did not make is never removed here.
    marker.remove()
    if isinstance(error, _Stop):
        return error.outcome
    if isinstance(error, _TYPED):
        return PrepareOutcome(
            status=_status_of(error, beater is not None),
            code=error.code,
            reason=getattr(error, "reason", None),
        )
    raise error
