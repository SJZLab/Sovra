"""`training-job run`: one compiled job run under its device lease (FTF-R003-P4; FINE_TUNING_FACTORY
_RELEASE_1.md Sections 16, 17, 19, 70, 78.1).

The training worker's entry point for a job that is already compiled (`compile_axolotl_inputs`
wrote `<job>/axolotl/` and its manifest `compiled.json`, whose digest the caller recorded). It is
the command FTF-0801's activity will invoke. In this order, every refusal BLOCKED with a stable
code and nothing launched:

  1. what needs no lease: `load_compiled_inputs` against `--inputs-sha256` (`inputs_missing` /
     `inputs_tampered`; the wall-clock budget is the one recorded at compile time, never a flag);
     the organization and project the compile recorded, when it recorded them, must be the
     request's (`inputs_not_this_project`); `--device cpu` only for a job compiled for one --
     fp32 LoRA, else `cpu_proof_not_eligible` (the base-model size cap stays with the stage that
     compiles a cpu job, `training-job prepare`);
  2. the lease, read only: the job identity key is resolved by reference through the secret
     manager (FTF-0202, never a plain value) and the heartbeat store opened as the app role; the
     lease must be this organization's (row-level security), `local_nvidia`, ACTIVE and held by
     `holder_ref`. The lease is the job's authority and fence -- holder, fencing epoch,
     heartbeat -- so every run needs it, `--device cpu` included;
  3. `cuda`: the latest unexpired SUPPORTED FTF-0705 hardware profile this worker recorded for
     the organization must qualify the leased device (`profile_missing`); its GPU is the leased
     one only;
  4. what is published: a publication of another config, or one with no intact checkpoint left
     to resume from, is refused (`resume_incompatible`);
  5. the first beat (`starting`), a real beat of the run about to start: it binds the lease to
     this project, job and worker (FTF-0802's first-beat rule) or is refused. An unknown lease and
     one of another organization, provider, holder, project or job all answer exactly
     `lease_not_found`;
  6. a complete publication is not run again (`ALREADY_PUBLISHED`, exit 0: the caller may
     retry); one whose later files are gone resumes from its latest intact published checkpoint
     (`resume_axolotl_run`); none runs the job (`supervise_axolotl_run`), inside
     `worker_heartbeat.beating`: every supervised child's process group is recorded for the lease
     before it may start (FTF-0802-F1's trainer store; an unrecorded child never starts), beats
     on the interval, and a lost lease kills it (`lease_lost`);
  7. FTF-0715-P3, the final adapter package: before anything runs, the job's packager must be
     configured (`adapter_package_storage_unconfigured`, BLOCKED, nothing launched) and, after
     the first beat, the base facts `prepare` recorded must read back whole (else FAILED
     `artifact_validation_failed`, nothing launched); once the publication is complete (a run
     that just finished, or `ALREADY_PUBLISHED`) one `finishing` beat must be accepted
     (`lease_lost`) and the packager builds, stores and registers the candidate adapter version,
     which the outcome reports (`version`). A package that cannot be built, stored or registered
     ends FAILED `artifact_validation_failed` with the packager's own code as the reason (and its
     audit event) -- never COMPLETED without a version. Packaging the same publication again is
     the same version, nothing new written.

  8. FTF-0711-P1/P2: the run's numeric metrics -- the trainer's per-step series and
     evaluations as FTF-0708-P1's strict parser accepted them, and the preflight step's peak
     memory per device -- are written as `sovra_app` (`training_run_metrics`, migrations 0065,
     0067) under the lease the run holds, at its holder and fencing epoch, for the publication
     generation it will produce, as one attempt (a fresh `attempt_id` per invocation): each
     published checkpoint's steps while it runs (`run_metrics_ingest.MetricsIngest`), and, when
     it COMPLETED, the rest with the attempt's `end` row while the lease still beats. The
     database refuses a stale epoch, a lease no longer active, expired or reaped, a replaced
     worker, another job, an older generation and anything after the attempt's end. The outcome
     is printed as `metrics` (RECORDED / PARTIAL / REFUSED / FAILED, typed, content-free) and
     never changes the run's status, exit code or receipt.

Every refusal is BLOCKED with nothing launched. A refusal before step 5 sends no beat: the lease is
left exactly as it was. After step 5 the command sends no further beat once it returns (a complete
publication, a finished or failed run), so the lease stops beating and expires by FTF-0802's rules,
where `reap-expired` takes it through verified termination.

It acquires, releases and reserves nothing: the caller owns the lease's life. Disclosed remainder
(FTF-0801): the signed job-spec receive, admission, the Temporal activity that invokes
`training-job prepare` (`training_job_prepare.py`, which produces the job directory) and then
this command, retries and cancellation, the training-run state transitions; and a project column on
the lease itself -- until then the project binding is the heartbeat row's, made by the first beat.
The BYOC Job that would invoke this command is FTF-0804 / FTF-0801.
"""

from __future__ import annotations

import dataclasses
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Protocol

from workers.training import worker_heartbeat as wh
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import checkpoint_entry
from workers.training.adapters.axolotl_adapter.config_compiler import (
    AxolotlConfigError,
    CompiledJob,
    load_compiled_inputs,
)
from workers.training.adapters.axolotl_adapter.supervisor import (
    AxolotlRunError,
    EngineRunReceipt,
    QualifiedGpu,
    checkpoint_content_check,
    published_state,
    require_compiled_base,
    resume_axolotl_run,
    supervise_axolotl_run,
)
from workers.training.checkpoint_publisher import CheckpointsUnconfigured
from workers.training.nvidia_environment_validation import SupportedNvidiaProfile
from workers.training.qlora_eligibility import QloraIneligible, judge_launch_gate
from workers.training.run_metrics_ingest import CPU_DEVICE_INDEX as CPU_DEVICE_INDEX
from workers.training.run_metrics_ingest import MetricsIngest, metric_points

__all__ = [
    "DEVICES",
    "LEASE_PROVIDER",
    "HardwareProfiles",
    "JobOutcome",
    "JobRequest",
    "LeaseFactsPort",
    "run_compiled_job",
]

LEASE_PROVIDER: Final = "local_nvidia"
DEVICES: Final = ("cpu", "cuda")
# The device decided once, exactly as given: cpu or cuda, nothing in between.
_ON_GPU: Final = MappingProxyType({"cpu": False, "cuda": True})
ACTIVE: Final = "active"
# A heartbeat refusal that means "not this caller's lease": it answers like an unknown lease.
_NOT_FOUND: Final = frozenset({"lease_not_found", "worker_mismatch"})


@dataclass(frozen=True)
class JobRequest:
    organization_id: uuid.UUID
    project_id: str
    job_id: str
    lease_id: str
    holder_ref: str
    worker_id: str
    job_directory: Path
    inputs_sha256: str
    device: str


@dataclass(frozen=True)
class JobOutcome:
    """What the command prints: `COMPLETED` (exit 0), `ALREADY_PUBLISHED` (exit 0, nothing run),
    `BLOCKED` (exit 3, nothing launched) or `FAILED` (exit 3, the run failed or lost its lease,
    or its adapter package was refused). `version` is the registered candidate adapter version
    (FTF-0715-P3) of a COMPLETED / ALREADY_PUBLISHED job."""

    status: str
    code: str | None = None
    reason: str | None = None
    receipt: Mapping[str, Any] | None = None
    # FTF-0711-P1: what became of the run's numeric metrics (a COMPLETED run only): RECORDED with
    # the number of points and the generation, or REFUSED / FAILED with a code. It never changes
    # `status`, `code` or `receipt`.
    metrics: Mapping[str, Any] | None = None
    version: Mapping[str, Any] | None = None
    # FTF-0712-P3: what became of the run's in-run checkpoint publications (PUBLISHED / PARTIAL /
    # FAILED / NONE, the last step the pointer names, the first failure's code). It never changes
    # `status`, `code` or `receipt`.
    checkpoints: Mapping[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("COMPLETED", "ALREADY_PUBLISHED")

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


ARTIFACT_VALIDATION_FAILED: Final = "artifact_validation_failed"


class PackagingRefused(Exception):
    """The job's adapter package was not built, stored or registered: the packager's own stable
    code and reason (its audit event already written)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class PackagerUnconfigured:
    """The worker has no package storage to give the run (`adapter_package_storage_unconfigured`
    with this reason): the run never starts."""

    reason: str


class JobPackager(Protocol):
    """FTF-0715-P3: the final adapter package of a job (`job_packaging.StoragePackager`): `check`
    reads back the base facts the job recorded, whole; `package` builds, stores and registers the
    published adapter and returns the registered version. Each raises `PackagingRefused` after
    recording the refusal."""

    def check(self, job: CompiledJob, request: JobRequest) -> None: ...

    def package(self, job: CompiledJob, request: JobRequest) -> Mapping[str, Any]: ...


class LeaseFactsPort(Protocol):
    """The heartbeat store's view of a lease (`SqlHeartbeatStore`): `lease`, plus the `beat`
    and `settings` a `Heartbeater` needs."""

    settings: Any

    def lease(self, lease_id: uuid.UUID) -> Any: ...

    def binding(self, lease_id: uuid.UUID) -> tuple[str, str, str] | None: ...

    def recorder(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> Callable[[Any], None]: ...

    def beat(self, token: str) -> Any: ...

    def record_run_metrics(
        self,
        lease_id: uuid.UUID,
        *,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        holder_ref: str,
        fencing_epoch: int,
        publication_generation: int,
        attempt_id: uuid.UUID,
        train: Sequence[tuple[int, float, float, float, float, int]],
        evals: Sequence[tuple[int, float]],
        memory: Sequence[tuple[int, int]],
        end_step: int | None = None,
    ) -> int: ...


class HardwareProfiles(Protocol):
    def leased_profile(self, worker_id: str, device_uuid: str) -> SupportedNvidiaProfile | None: ...


def _blocked(code: str, reason: str | None = None) -> JobOutcome:
    return JobOutcome(status="BLOCKED", code=code, reason=reason)


def _receipt(receipt: EngineRunReceipt) -> dict[str, Any]:
    return {
        "status": receipt.status,
        "training_config_sha256": receipt.training_config_sha256,
        "config_sha256": receipt.config_sha256,
        "device": receipt.device,
        "gpu_indices": list(receipt.gpu_indices),
        "global_step": receipt.global_step,
        "final_loss": receipt.final_loss,
        "artifact_manifest_sha256": receipt.artifact.manifest_sha256,
        "publication_sha256": receipt.publication_sha256,
        "publication_generation": receipt.publication_generation,
        "resumed_from_step": receipt.resumed_from_step,
        # FTF-0713-P2: the checkpoint hash manifest's own sha256 (the publication's `manifest`,
        # `checkpoint_manifest.manifest_sha256`) and the base model directory's manifest sha256
        # the run checked before launch and after it: what a caller keeps to detect a publication
        # whose manifest was rewritten together with its hash.
        "manifest_sha256": receipt.manifest_sha256,
        "base_manifest_sha256": receipt.base_manifest_sha256,
    }


def _cpu_eligible(config: Mapping[str, Any]) -> bool:
    return (
        config.get("adapter") == "lora"
        and config.get("load_in_4bit", False) is False
        and config.get("bf16") is False
        and config.get("fp16") is False
    )


class LeaseClaim(Protocol):
    """Whose lease a command claims: `training-job run`'s request, or `prepare`'s."""

    @property
    def organization_id(self) -> uuid.UUID: ...
    @property
    def project_id(self) -> str: ...
    @property
    def job_id(self) -> str: ...
    @property
    def lease_id(self) -> str: ...
    @property
    def holder_ref(self) -> str: ...
    @property
    def worker_id(self) -> str: ...


def _lease_facts(request: LeaseClaim, store: LeaseFactsPort) -> Any:
    """The stored lease, read only (no beat): this caller's ACTIVE local_nvidia lease at its
    holder, or a refusal. Anything not this caller's reads `lease_not_found`."""
    try:
        facts = store.lease(uuid.UUID(request.lease_id))
    except wh.HeartbeatRefused as refused:
        return _blocked("lease_not_found" if refused.code in _NOT_FOUND else refused.code)
    if (facts.provider, facts.resource_id, facts.holder_ref) != (
        LEASE_PROVIDER,
        None,
        request.holder_ref,
    ):
        return _blocked("lease_not_found")
    # Bound by an earlier first beat to another project, job or worker: not this caller's lease,
    # answered before its state (or the profile or publication) could tell it apart.
    try:
        bound = store.binding(uuid.UUID(request.lease_id))
    except wh.HeartbeatRefused:
        return _blocked("lease_not_found")
    if bound is not None and bound != (request.project_id, request.job_id, request.worker_id):
        return _blocked("lease_not_found")
    if facts.state != ACTIVE:
        return _blocked("lease_not_active")
    return facts


def _first_beat(
    request: LeaseClaim, store: LeaseFactsPort, server_key: bytes, facts: Any
) -> wh.Heartbeater | JobOutcome:
    """The run's first real beat (`starting`), sent only once every read-only check passed and
    the run is about to start: it binds the lease to this project, job and worker (FTF-0802's
    first-beat rule) or is refused. After it nothing is refused before the run starts; a run that
    ends (or a complete publication) sends no further beat, so the lease goes stale by FTF-0802's
    expiry and the reaper (`reap-expired`) takes it."""
    from packages.component_contracts.lease_heartbeat import derive_lease_key

    binding = wh.LeaseBinding(
        organization_id=str(request.organization_id),
        project_id=request.project_id,
        job_id=request.job_id,
        lease_id=request.lease_id,
        provider=LEASE_PROVIDER,
        holder_ref=facts.holder_ref,
        fencing_epoch=facts.fencing_epoch,
        worker_id=request.worker_id,
    )
    key = derive_lease_key(
        server_key, request.organization_id, uuid.UUID(request.lease_id), facts.fencing_epoch
    )
    try:
        beater = wh.Heartbeater(
            binding,
            key,
            store,
            interval_seconds=store.settings.interval_seconds,
            expiry_seconds=store.settings.expiry_seconds,
        )
        first = beater.beat("starting")
    except wh.LeaseLost as lost:
        return _blocked("lease_not_found" if lost.code in _NOT_FOUND else lost.code)
    except ValueError:
        return _blocked("invalid_heartbeat_settings")
    if first.status != "ACCEPTED":
        return _blocked("heartbeat_unconfirmed", getattr(first, "code", None))
    return beater


def run_compiled_job(
    request: JobRequest,
    *,
    server_key: bytes | None,
    store: LeaseFactsPort | None,
    leased_device_uuid: Callable[[], str | None],
    profiles: Callable[[], HardwareProfiles | None],
    interpreter: str,
    packager: JobPackager | PackagerUnconfigured,
    checkpoints: Any,
) -> JobOutcome:
    """Runs one compiled job under its lease; see the module docstring. Every refusal that needs
    no lease (the device, the inputs and their owner, CPU eligibility) comes first, then the
    read-only lease and profile checks and the publication; the first beat is the last step
    before the run."""
    on_gpu = _ON_GPU.get(request.device)
    if on_gpu is None:
        return _blocked("device_invalid")
    device = "cuda" if on_gpu else "cpu"
    try:
        job = load_compiled_inputs(request.job_directory, request.inputs_sha256)
    except AxolotlConfigError as refused:
        return _blocked(refused.code, refused.reason)
    compiled = job.inputs
    recorded = (
        (job.organization_id, str(request.organization_id)),
        (job.project_id, request.project_id),
    )
    if any(owner is not None and owner != claimed for owner, claimed in recorded):
        # The compile recorded whom the inputs are for (P5's `prepare` always does): a run claimed
        # for another organization or project never starts.
        return _blocked("inputs_not_this_project", "compiled_for_another_organization_or_project")
    if not on_gpu and not _cpu_eligible(compiled.config):
        # `cpu` is a real CPU run of a job compiled for one (fp32 LoRA), never a GPU job's stand-in.
        return _blocked("cpu_proof_not_eligible", "cpu_runs_fp32_lora_only")
    # FTF-R003-P4-F1: the base on disk is the base the job was compiled against (FTF-0706 verified
    # it at prepare); a compile that recorded none is never run on trust.
    if job.base_manifest_sha256 is None:
        return _blocked("base_manifest_missing", "job_compiled_without_its_base_manifest")
    try:
        require_compiled_base(compiled.config, job.base_manifest_sha256)
    except AxolotlRunError as refused:
        return _blocked(refused.code, refused.reason)
    if server_key is None:
        return _blocked("key_not_configured")
    if store is None:
        return _blocked("heartbeat_store_not_configured")
    if isinstance(packager, PackagerUnconfigured):
        return _blocked("adapter_package_storage_unconfigured", packager.reason)
    # FTF-0712-P3: every checkpoint the run writes is published to private storage and the
    # pointer; a run that cannot publish never starts.
    if isinstance(checkpoints, CheckpointsUnconfigured):
        return _blocked("checkpoint_storage_unconfigured", checkpoints.reason)
    facts = _lease_facts(request, store)
    if isinstance(facts, JobOutcome):
        return facts
    gpus: tuple[QualifiedGpu, ...] = ()
    if on_gpu:
        device_uuid = leased_device_uuid()
        reader = profiles()
        profile = (
            None
            if device_uuid is None or reader is None
            else reader.leased_profile(request.worker_id, device_uuid)
        )
        if profile is None:
            return _blocked("profile_missing")
        leased = profile.gpus[0]
        gpus = (
            QualifiedGpu(
                index=leased.index, name=leased.name, memory_total_bytes=leased.memory_total_bytes
            ),
        )
        # FTF-R003-P4-F1: the job is judged on THIS device (FTF-0709's gate on the inputs the
        # compile recorded), before anything is beaten or started.
        try:
            judge_launch_gate(job.launch_gate, compiled.config, profile)
        except QloraIneligible as refused:
            return _blocked(refused.code, refused.reason)
    try:
        state = published_state(request.job_directory, compiled.training_config_sha256)
    except AxolotlRunError as refused:
        return _blocked(refused.code, refused.reason)
    beater = _first_beat(request, store, server_key, facts)
    if isinstance(beater, JobOutcome):
        return beater
    try:
        packager.check(job, request)
    except PackagingRefused as refused:
        return _validation_failed(refused)
    if state is not None and state.complete:
        return _packaged(
            JobOutcome(
                status="ALREADY_PUBLISHED",
                code="publication_complete",
                receipt={"publication_generation": state.generation},
            ),
            beater,
            packager,
            job,
            request,
        )
    # FTF-0711-P2: this invocation is one attempt of the generation it will publish (the
    # first, or the one after the publication it resumes); it reports while it runs.
    ingest = MetricsIngest(
        store,
        lease_id=uuid.UUID(request.lease_id),
        project_id=uuid.UUID(request.project_id),
        job_id=uuid.UUID(request.job_id),
        holder_ref=facts.holder_ref,
        fencing_epoch=facts.fencing_epoch,
        publication_generation=(state.generation if state is not None else 0) + 1,
        output_directory=request.job_directory / "output",
        poll_seconds=float(store.settings.interval_seconds),
    )
    # FTF-0712-P3: the in-run publisher, for the same generation and attempt as the metrics.
    publisher = checkpoints.publisher(
        organization_id=request.organization_id,
        project_id=uuid.UUID(request.project_id),
        job_id=uuid.UUID(request.job_id),
        lease_id=uuid.UUID(request.lease_id),
        holder_ref=facts.holder_ref,
        fencing_epoch=facts.fencing_epoch,
        generation=ingest.publication_generation,
        attempt_id=ingest.attempt_id,
        output_directory=request.job_directory / "output",
        entry_for=lambda step, files: checkpoint_entry(step, files, compiled.config),
        content_check=checkpoint_content_check(request.job_directory, interpreter=interpreter),
        lease_alive=lambda: time.monotonic() < beater.deadline(),
        poll_seconds=float(store.settings.interval_seconds),
    )
    try:
        # FTF-0802-F1: every supervised child's process group is recorded for the lease (holder,
        # fencing epoch) before it may start, so a reap can find, kill and verify an orphan.
        record = store.recorder(
            uuid.UUID(request.lease_id),
            holder_ref=facts.holder_ref,
            fencing_epoch=facts.fencing_epoch,
        )
        with wh.beating(beater, record_trainer=record):
            with ingest.watching(), publisher.watching():
                if state is None:
                    receipt = supervise_axolotl_run(
                        compiled,
                        job_directory=request.job_directory,
                        device=device,
                        gpus=gpus,
                        wall_clock_seconds=job.max_wall_clock_seconds,
                        interpreter=interpreter,
                        compiled_base_sha256=job.base_manifest_sha256,
                    )
                else:
                    assert state.resume_step is not None
                    receipt = resume_axolotl_run(
                        compiled,
                        job_directory=request.job_directory,
                        step=state.resume_step,
                        device=device,
                        gpus=gpus,
                        wall_clock_seconds=job.max_wall_clock_seconds,
                        interpreter=interpreter,
                        compiled_base_sha256=job.base_manifest_sha256,
                    )
            # FTF-0711-P2 (A6): the last write and the attempt's end row while the lease still
            # beats, so it cannot lose a race with the lease's own expiry.
            metrics = ingest.finish(receipt)
    except (AxolotlRunError, AxolotlConfigError) as failed:
        status = "BLOCKED" if failed.state == "blocked" else "FAILED"
        return JobOutcome(
            status=status,
            code=failed.code,
            reason=failed.reason,
            metrics=ingest.partial(),
            checkpoints=publisher.outcome().to_dict(),
        )
    # FTF-0711-P2 then FTF-0715-P3: the metrics end while the lease still beats (they never
    # change the status), then the adapter package; a refused package is FAILED and still
    # reports the metrics written.
    completed = JobOutcome(
        status="COMPLETED",
        receipt=_receipt(receipt),
        metrics=metrics,
        checkpoints=publisher.outcome().to_dict(),
    )
    return _packaged(completed, beater, packager, job, request)


def _validation_failed(
    refused: PackagingRefused, metrics: Mapping[str, Any] | None = None
) -> JobOutcome:
    return JobOutcome(
        status="FAILED", code=ARTIFACT_VALIDATION_FAILED, reason=refused.code, metrics=metrics
    )


def _packaged(
    published: JobOutcome,
    beater: wh.Heartbeater,
    packager: JobPackager,
    job: CompiledJob,
    request: JobRequest,
) -> JobOutcome:
    """The published job's adapter package registered (FTF-0715-P3): `published` with the version,
    or FAILED. A worker whose `finishing` beat is not accepted registers nothing (`lease_lost`:
    the caller retries, and a complete publication is packaged then)."""
    try:
        accepted = beater.beat("finishing").status == "ACCEPTED"
    except wh.LeaseLost:
        accepted = False
    if not accepted:
        return JobOutcome(
            status="FAILED",
            code="lease_lost",
            reason="lease_unconfirmed_before_packaging",
            metrics=published.metrics,
            checkpoints=published.checkpoints,
        )
    try:
        version = packager.package(job, request)
    except PackagingRefused as refused:
        return dataclasses.replace(
            _validation_failed(refused, published.metrics), checkpoints=published.checkpoints
        )
    return dataclasses.replace(published, version=dict(version))


# FTF-0711-P1's names, kept: the receipt's numbers and the CPU device index now live with the
# ingest (`run_metrics_ingest`).
_metric_points = metric_points


# -- the stored FTF-0705 hardware profile (app role, row-level security) -----------------------


class SqlHardwareProfiles:
    """The latest unexpired `worker_hardware_profiles` row this worker recorded for the
    organization, read in its tenant-scoped session; the leased device must be one it qualified,
    and the profile is returned narrowed to that device (FTF-R003-P4-F1)."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        organization_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._factory = session_factory
        self._org = organization_id
        self._now = now

    def leased_profile(self, worker_id: str, device_uuid: str) -> SupportedNvidiaProfile | None:
        from sqlalchemy import select

        from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
        from app.db.tenant_context import TenantContext, tenant_scoped_session_for
        from app.training.auto_inputs_store import WorkerHardwareProfileRow
        from workers.training.auto_input_derivation import hardware_profile_from_dict

        statement = (
            select(WorkerHardwareProfileRow)
            .where(
                WorkerHardwareProfileRow.organization_id == self._org,
                WorkerHardwareProfileRow.worker_id == worker_id,
            )
            .order_by(
                WorkerHardwareProfileRow.recorded_at.desc(), WorkerHardwareProfileRow.id.desc()
            )
            .limit(1)
        )
        with tenant_scoped_session_for(
            self._factory, TenantContext(organization_id=self._org)
        ) as session:
            row = execute_tenant_scoped(session, self._org, statement).scalars().first()
            if row is None:
                return None
            expires = row.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires <= self._now() or row.status != "SUPPORTED":
                return None
            try:
                profile = hardware_profile_from_dict(row.profile_json)
            except (KeyError, TypeError, ValueError):
                return None
        if not isinstance(profile, SupportedNvidiaProfile):
            return None
        for gpu in profile.gpus:
            if gpu.uuid == device_uuid and gpu.index in profile.qualified_device_indices:
                # The profile narrowed to the leased GPU: what the launch gate judges.
                return dataclasses.replace(
                    profile, gpus=(gpu,), qualified_device_indices=(gpu.index,)
                )
        return None
