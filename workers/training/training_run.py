"""Training run stage (FTF-R003-P2; FINE_TUNING_FACTORY_RELEASE_1.md Sections 16, 19, 78.1).

The stage after FTF-0706's `prepare_training_job`: it runs one resolved job through the pinned
Axolotl adapter, with the worker's preflights on the real path in this order, each stopping the
job with a typed reason (Control-plane ruling 5):

  1. `validate_nvidia_environment` (FTF-0705). A job with `profile="gpu"` runs only on a SUPPORTED
     NVIDIA profile; anything else is `gpu_unavailable` (state `blocked`). `profile="cpu_proof"` is
     the explicit tiny CPU proof profile: it is allowed only for a LoRA job in fp32 whose base
     model has at most `CPU_PROOF_MAX_PARAMETERS` parameters (`cpu_proof_not_eligible` otherwise),
     and it never touches a GPU. The environment result is still recorded on the run;
  2. `prepare_training_job` (FTF-0706 `load_base_artifact`, then FTF-0707 `validate_chat_template`
     before any data is mounted, then every training conversation through the one renderer);
  2a. for a QLoRA job, `qlora_eligibility_of` (FTF-0709-P1): the qualified GPUs, the compute dtype,
     the verified base artifact's facts and FTF-0702's memory rule must allow a 4-bit NF4 run, or
     the job stops with a typed `qlora_*` code before anything is compiled or launched (the
     in-trainer probe that the weights really are 4-bit is the supervisor's preflight);
  3. `compile_axolotl_inputs` (FTF-R003-P1): a held-out split (`final_qualification`, ...) is
     refused there before any of its conversations is read (Law 12);
  4. `supervise_axolotl_run` (FTF-R003-P2): the pinned release, launched and supervised.

`splits_of(mounted)` names the job's mounted splits (role, declared identity, conversations, and
the split's served FTF-0519 assignment rows); it is called twice (training conversations for the
FTF-0707 check, then the compile), so its conversations must be re-readable. The identity bound to
the frozen manifest is the one the compiler computes from the served rows, never the declared one.
Disclosed remainder: the rows bind the split's membership (record ids, record / normalized hashes,
groups) and count; re-hashing each conversation to its row's `normalized_sha256` needs the
record's FTF-0506 metadata, which `TrainingConversation` does not carry -- that per-record content
binding belongs to the mount (FTF-0801 receive), which serves conversations from those rows.

Disclosed: the signed job-spec receive and the dispatcher that calls this stage on a claimed job
are FTF-0801 (with the FTF-0803-P2 lease and FTF-0802 heartbeat); this stage is their entry into
the Axolotl adapter.
"""

from __future__ import annotations

import math
import shutil
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, TypeVar

from packages.security.outbound_guard import GuardedResponse
from packages.security.url_policy import ConnectionPolicy

from app.artifacts.artifact_schema import TrainableArtifact
from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig
from workers.training.adapters.axolotl_adapter.config_compiler import (
    COMPILE_DIRECTORY,
    DatasetSplit,
    compile_axolotl_inputs,
)
from workers.training.adapters.axolotl_adapter.supervisor import (
    EngineRunReceipt,
    QualifiedGpu,
    supervise_axolotl_run,
)
from workers.training.base_artifact_loading import _fetch_in_boundary
from workers.training.chat_template_validation import TrainingConversation
from workers.training.nvidia_environment_validation import (
    EnvironmentRequirements,
    HostAccess,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.qlora_eligibility import (
    QloraEligibility,
    QloraIneligible,
    gate_inputs_of,
    qlora_eligibility_of,
)
from workers.training.training_config_schema import ResolvedTrainingConfig
from workers.training.training_job_preparation import prepare_training_job

__all__ = [
    "CPU_PROOF_MAX_PARAMETERS",
    "PROFILES",
    "TrainingRun",
    "TrainingRunError",
    "run_training_job",
]

# profile -> whether it runs on the GPU worker
_ON_GPU: Final = MappingProxyType({"gpu": True, "cpu_proof": False})
PROFILES: Final = tuple(_ON_GPU)
CPU_PROOF_MAX_PARAMETERS: Final = 1_000_000

MountT = TypeVar("MountT")


class TrainingRunError(Exception):
    def __init__(self, code: str, reason: str, *, state: str = "failed") -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = state


@dataclass(frozen=True)
class TrainingRun:
    profile: str
    environment_status: str
    environment_code: str
    receipt: EngineRunReceipt
    # FTF-0709-P1: the facts a QLoRA launch was allowed on (None for a LoRA job)
    qlora: QloraEligibility | None = None


def _train_conversations(splits: Sequence[DatasetSplit]) -> Iterable[TrainingConversation]:
    by_role: dict[str, Iterable[TrainingConversation]] = {}
    for split in splits:
        by_role.setdefault(split.role, split.conversations)
    return by_role.get("train", ())


def _qualified_gpus(profile: SupportedNvidiaProfile) -> tuple[QualifiedGpu, ...]:
    """The GPUs FTF-0705 qualified, in its order, by host index (never "GPU 0" by default)."""
    by_index = {gpu.index: gpu for gpu in profile.gpus}
    return tuple(
        QualifiedGpu(
            index=i, name=by_index[i].name, memory_total_bytes=by_index[i].memory_total_bytes
        )
        for i in profile.qualified_device_indices
    )


def run_training_job(
    config: ResolvedTrainingConfig,
    artifact: TrainableArtifact,
    *,
    profile: str,
    environment: EnvironmentRequirements,
    connection: PrivateS3ConnectionConfig,
    workspace_root: Path,
    mount_datasets: Callable[[Path], MountT],
    splits_of: Callable[[MountT], Sequence[DatasetSplit]],
    host: HostAccess | None = None,
    policy: ConnectionPolicy | None = None,
    # The base-artifact fetch goes through the private boundary on `training` when one is
    # configured (plain FTF-H006 `guarded_fetch` when not) -- prepare_training_job's own default.
    fetch: Callable[..., GuardedResponse] = _fetch_in_boundary,
    interpreter: str = sys.executable,
) -> TrainingRun:
    """Preflights, prepares, compiles and runs one job; see the module docstring."""
    if profile not in PROFILES:
        raise TrainingRunError("profile_invalid", "profile_must_be_gpu_or_cpu_proof")
    on_gpu = _ON_GPU[profile]
    probed = validate_nvidia_environment(environment, host)
    supported = isinstance(probed, SupportedNvidiaProfile)
    environment_code = "supported" if supported else str(getattr(probed, "code", "blocked"))
    gpus: tuple[QualifiedGpu, ...] = ()
    gpu_profile: SupportedNvidiaProfile | None = None
    if on_gpu:
        if not isinstance(probed, SupportedNvidiaProfile):
            raise TrainingRunError(
                "gpu_unavailable", "no_supported_nvidia_profile", state="blocked"
            )
        gpu_profile = probed
        gpus = _qualified_gpus(probed)
    if not on_gpu and (config.method, config.doc["precision"]["compute_dtype"]) != ("lora", "fp32"):
        raise TrainingRunError("cpu_proof_not_eligible", "cpu_proof_runs_fp32_lora_only")

    prepared = prepare_training_job(
        config,
        artifact,
        connection=connection,
        workspace_root=workspace_root,
        mount_datasets=mount_datasets,
        training_conversations=lambda mounted: _train_conversations(splits_of(mounted)),
        policy=policy,
        fetch=fetch,
    )
    try:
        if not on_gpu:
            parameters = sum(
                math.prod(info.shape)
                for _, header in prepared.base.weights
                for _, info in header.tensors
            )
            if parameters > CPU_PROOF_MAX_PARAMETERS:
                raise TrainingRunError(
                    "cpu_proof_not_eligible", "base_model_too_large_for_cpu_proof"
                )
        qlora: QloraEligibility | None = None
        if config.method == "qlora":
            # Only a GPU job reaches here (the CPU proof refuses QLoRA above), so the profile is the
            # SUPPORTED one whose qualified GPUs the supervisor will launch on; the gate refuses a
            # missing one itself.
            try:
                qlora = qlora_eligibility_of(config.doc, prepared.base, gpu_profile)
            except QloraIneligible as refused:
                raise TrainingRunError(refused.code, refused.reason, state=refused.state) from None
        compiled = compile_axolotl_inputs(
            config,
            job_directory=prepared.job_directory,
            base_directory=prepared.base.directory,
            renderer=prepared.chat_renderer,
            splits=splits_of(prepared.datasets),
            launch_gate=gate_inputs_of(config.doc, prepared.base),
        )
        receipt = supervise_axolotl_run(
            compiled,
            job_directory=prepared.job_directory,
            device="cuda" if on_gpu else "cpu",
            gpus=gpus,
            wall_clock_seconds=float(config.doc["budget"]["max_wall_clock_seconds"]),
            interpreter=interpreter,
        )
    except BaseException:
        # Nothing stays mounted after a failed run (FTF-0706): the mounted splits and the
        # compiled token files go; the run log and quarantined output stay for diagnosis.
        for directory in ("data", COMPILE_DIRECTORY):
            shutil.rmtree(prepared.job_directory / directory, ignore_errors=True)
        raise
    return TrainingRun(
        profile=profile,
        environment_status="SUPPORTED" if supported else "BLOCKED",
        environment_code=environment_code,
        receipt=receipt,
        qlora=qlora,
    )
