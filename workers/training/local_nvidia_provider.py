"""Local NVIDIA compute provider (FTF-0803; FINE_TUNING_FACTORY_RELEASE_1.md Sections 18-19, 70.2,
77.6; AF-19; Q11, Q13-Q15).

`LocalNvidiaProvider` is the `local_nvidia` implementation of the Section 18 `ComputeProvider`
interface. It runs ONLY inside the training worker, the isolated local runtime agent that owns
the host's approved GPU access (Section 70.2: "Local runtime agent uses approved Docker/GPU
access isolated from public API; do not give web processes a host Docker socket"). Nothing in
`apps/api` or `apps/web` imports it; the phase-08 contract is internal to the worker (no browser
route).

This slice (FTF-0803-P1) builds:

- `validate()`: the provider's real inventory. The configured work directory must resolve inside
  an operator-approved local root (`ApprovedLocalPaths`); then FTF-0705's
  `validate_nvidia_environment` probes the REAL machine (nvidia-smi, driver, container GPU
  exposure, PyTorch CUDA, bf16, memory, storage, object store). Every device and number in a
  `ComputeInventory` comes from those probes. Anything else is a typed `ProviderBlocked` naming
  the failed probe and its stable code, and `blocked_external` is true exactly when the machine
  has no NVIDIA GPU stack at all. There is no simulated GPU and no default-to-available
  (Laws 11, 17).
- `ApprovedLocalPaths`: an unauthorized local path fails closed. A path is accepted only when it
  is absolute, resolves (symlinks followed) inside one approved root, and is an existing
  directory. With no approved root every path is refused.

FTF-0803-P2 adds the durable, exclusive device lease (`provision`, `get_status`, `terminate`)
under the same `contracts:08` lock. `estimate` is FTF-0806 and `get_cost` is FTF-0807; neither
is declared here because neither is built (no placeholder).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from workers.training.nvidia_environment_validation import (
    PROBE_ORDER,
    BlockedEnvironment,
    EnvironmentRequirements,
    HostAccess,
    ObjectStoreProbe,
    SupportedNvidiaProfile,
    blocked_by_gpu_absence,
    validate_nvidia_environment,
)

__all__ = [
    "APPROVED_ROOTS_ENV",
    "AVAILABLE",
    "BLOCKED",
    "LOCAL_PATH_PROBE",
    "PROVIDER_BLOCKED_CODES",
    "PROVIDER_KIND",
    "PROVIDER_PROBES",
    "ApprovedLocalPaths",
    "ComputeInventory",
    "InventoryDevice",
    "LocalNvidiaProvider",
    "LocalPathRefused",
    "ProviderBlocked",
    "ProviderValidation",
]

PROVIDER_KIND = "local_nvidia"
AVAILABLE = "AVAILABLE"
BLOCKED = "BLOCKED"
APPROVED_ROOTS_ENV = "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS"
LOCAL_PATH_PROBE = "local_path"
# The provider's own probe runs first, then FTF-0705's probes in their fixed order.
PROVIDER_PROBES: tuple[str, ...] = (LOCAL_PATH_PROBE, *PROBE_ORDER)
# Codes the provider itself emits. Every other blocked code is FTF-0705's probe code, passed
# through unchanged.
PROVIDER_BLOCKED_CODES: tuple[str, ...] = (
    "no_approved_local_roots",
    "local_path_invalid",
    "local_path_not_approved",
)
# The worker needs at least one GiB of VRAM to list a device as usable at all; a job's own
# minimum is checked again when it asks for a lease (FTF-0803-P2).
INVENTORY_MIN_GPU_VRAM_GB = 1
MAX_APPROVED_ROOTS = 16
MAX_PATH_CHARS = 4096


# --------------------------------------------------------------------------------------------
# Approved local paths
# --------------------------------------------------------------------------------------------


class LocalPathRefused(Exception):
    """A local path the provider will not touch. `code` is one of `PROVIDER_BLOCKED_CODES`."""

    def __init__(self, code: str, detail: str) -> None:
        if code not in PROVIDER_BLOCKED_CODES:
            raise ValueError(f"unknown refusal code {code!r}")
        self.code = code
        self.detail = detail
        super().__init__(code)


def _plain_absolute(path: object) -> bool:
    return (
        isinstance(path, str)
        and 0 < len(path) <= MAX_PATH_CHARS
        and "\x00" not in path
        and os.path.isabs(path)
    )


@dataclass(frozen=True)
class ApprovedLocalPaths:
    """The operator-approved local roots the provider may use. Approval is explicit: there is no
    default root, and the filesystem root itself can never be approved."""

    roots: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.roots, tuple) or len(self.roots) > MAX_APPROVED_ROOTS:
            raise ValueError(f"roots must be a tuple of at most {MAX_APPROVED_ROOTS} paths")
        for root in self.roots:
            if not _plain_absolute(root):
                raise ValueError("every approved root must be an absolute path")
            if os.path.realpath(root) == os.path.realpath(os.sep):
                raise ValueError("the filesystem root cannot be an approved root")

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> ApprovedLocalPaths:
        raw = env.get(APPROVED_ROOTS_ENV, "")
        return cls(tuple(part for part in raw.split(os.pathsep) if part.strip()))

    def resolve(self, path: object) -> str:
        """The real directory `path` names, or `LocalPathRefused`."""
        if not self.roots:
            raise LocalPathRefused(
                "no_approved_local_roots", f"{APPROVED_ROOTS_ENV} approves no local root"
            )
        if not _plain_absolute(path):
            raise LocalPathRefused("local_path_invalid", "the path is not a plain absolute path")
        assert isinstance(path, str)
        real = os.path.realpath(path)
        inside = False
        for root in self.roots:
            real_root = os.path.realpath(root)
            if os.path.commonpath([real_root, real]) == real_root:
                inside = True
                break
        if not inside:
            raise LocalPathRefused(
                "local_path_not_approved", "the path resolves outside every approved root"
            )
        if not os.path.isdir(real):
            raise LocalPathRefused("local_path_invalid", "the path is not an existing directory")
        return real


# --------------------------------------------------------------------------------------------
# Typed results (frozen in packages/contracts/jsonschema/08-domain.schema.json)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class InventoryDevice:
    index: int
    name: str
    uuid: str
    driver_version: str
    memory_total_bytes: int
    memory_free_bytes: int
    compute_capability: tuple[int, int]
    qualified: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "name": self.name,
            "uuid": self.uuid,
            "driver_version": self.driver_version,
            "memory_total_bytes": self.memory_total_bytes,
            "memory_free_bytes": self.memory_free_bytes,
            "compute_capability": list(self.compute_capability),
            "qualified": self.qualified,
        }


@dataclass(frozen=True)
class ComputeInventory:
    provider: Literal["local_nvidia"]
    status: Literal["AVAILABLE"]
    host_profile: Literal["linux", "wsl2_development"]
    in_container: bool
    driver_version: str
    cuda_version: str
    torch_version: str
    bf16_supported: bool
    work_dir: str
    work_dir_free_bytes: int
    object_store_bucket: str
    devices: tuple[InventoryDevice, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "host_profile": self.host_profile,
            "in_container": self.in_container,
            "driver_version": self.driver_version,
            "cuda_version": self.cuda_version,
            "torch_version": self.torch_version,
            "bf16_supported": self.bf16_supported,
            "work_dir": self.work_dir,
            "work_dir_free_bytes": self.work_dir_free_bytes,
            "object_store_bucket": self.object_store_bucket,
            "devices": [d.to_dict() for d in self.devices],
        }


@dataclass(frozen=True)
class ProviderBlocked:
    provider: Literal["local_nvidia"]
    status: Literal["BLOCKED"]
    failed_probe: str
    code: str
    detail: str
    blocked_external: bool
    failed_probes: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "failed_probe": self.failed_probe,
            "code": self.code,
            "detail": self.detail,
            "blocked_external": self.blocked_external,
            "failed_probes": list(self.failed_probes),
        }


ProviderValidation = ComputeInventory | ProviderBlocked


def _inventory(profile: SupportedNvidiaProfile) -> ComputeInventory:
    qualified = set(profile.qualified_device_indices)
    return ComputeInventory(
        provider="local_nvidia",
        status="AVAILABLE",
        host_profile=profile.host_profile,
        in_container=profile.in_container,
        driver_version=profile.driver_version,
        cuda_version=profile.cuda_version,
        torch_version=profile.torch_version,
        bf16_supported=profile.bf16_supported,
        work_dir=profile.storage_path,
        work_dir_free_bytes=profile.storage_free_bytes,
        object_store_bucket=profile.object_store_bucket,
        devices=tuple(
            InventoryDevice(
                index=g.index,
                name=g.name,
                uuid=g.uuid,
                driver_version=g.driver_version,
                memory_total_bytes=g.memory_total_bytes,
                memory_free_bytes=g.memory_free_bytes,
                compute_capability=g.compute_capability,
                qualified=g.index in qualified,
            )
            for g in profile.gpus
        ),
    )


def _blocked(result: BlockedEnvironment) -> ProviderBlocked:
    return ProviderBlocked(
        provider="local_nvidia",
        status="BLOCKED",
        failed_probe=result.failed_probe,
        code=result.code,
        detail=result.detail,
        blocked_external=blocked_by_gpu_absence(result),
        failed_probes=result.failed_probes,
    )


# --------------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------------


class LocalNvidiaProvider:
    """`local_nvidia` ComputeProvider. `host` is for tests only; the product path leaves it None
    so FTF-0705 probes the real machine."""

    kind = PROVIDER_KIND

    def __init__(
        self,
        *,
        approved_paths: ApprovedLocalPaths,
        work_dir: str,
        min_free_storage_bytes: int,
        object_store: ObjectStoreProbe | None,
        allow_development_host: bool = False,
        host: HostAccess | None = None,
    ) -> None:
        if type(min_free_storage_bytes) is not int or min_free_storage_bytes < 1:
            raise ValueError("min_free_storage_bytes must be a positive int")
        self._approved = approved_paths
        self._work_dir = work_dir
        self._min_free_storage_bytes = min_free_storage_bytes
        self._object_store = object_store
        self._allow_development_host = allow_development_host
        self._host = host

    async def validate(self) -> ProviderValidation:
        """Section 18 `validate`: the machine's real inventory, or BLOCKED. The probes block on
        subprocesses for up to minutes, so they run off the event loop."""
        return await asyncio.to_thread(self.validate_now)

    def validate_now(self) -> ProviderValidation:
        try:
            work_dir = self._approved.resolve(self._work_dir)
        except LocalPathRefused as refused:
            return ProviderBlocked(
                provider="local_nvidia",
                status="BLOCKED",
                failed_probe=LOCAL_PATH_PROBE,
                code=refused.code,
                detail=refused.detail,
                blocked_external=False,
                failed_probes=(LOCAL_PATH_PROBE,),
            )
        requirements = EnvironmentRequirements(
            min_gpu_vram_gb=INVENTORY_MIN_GPU_VRAM_GB,
            require_bf16=False,
            storage_path=work_dir,
            min_free_storage_bytes=self._min_free_storage_bytes,
            object_store=self._object_store,
            allow_development_host=self._allow_development_host,
        )
        result = validate_nvidia_environment(requirements, self._host)
        if isinstance(result, SupportedNvidiaProfile):
            return _inventory(result)
        return _blocked(result)
