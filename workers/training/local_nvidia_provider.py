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

FTF-0803-P2 (this module's second slice) adds the durable, exclusive device lease:

- `provision(request)`: re-probes the real machine (`validate_now`), offers only the QUALIFIED
  devices whose real free VRAM covers the request to the lease store, and returns the
  `ComputeLease` the store granted. A BLOCKED machine returns its `ProviderBlocked` (no lease is
  ever granted on a machine that cannot prove its GPU); every other refusal is a typed
  `LeaseRefused`.
- `get_status(lease_id)`: store-only; it never probes the GPU. Another organization's lease and
  an unknown id are the same `lease_not_found`.
- `terminate(lease_id, holder_ref=, fencing_epoch=)` (FTF-0802-F1): kill and verify, then release.
  The lease must be the caller's (holder and fencing epoch); every trainer group recorded for it
  (`TerminationFacts`, migration 0058) is killed and verified gone on THIS host by its pid + start
  ticks identity (`process_identity`); a lease with no recorded trainer must be past its expiry
  plus the reap grace; this host's nvidia-smi must list the lease's device and show no compute
  process on it. Only then is the lease released, bound to the same holder and epoch. Anything
  that cannot be verified (no facts, a probe that cannot be read, another host's device or
  trainer, a trainer that will not die) is a typed `TerminationBlocked` and the lease is kept: a
  machine whose driver is gone can no longer have its leases released on a guess.

Exclusivity, tenant isolation and the one-way lifecycle belong to the database (migration
0043, `app.compute.device_lease_store`, bound for the worker by
`workers/training/device_lease_binding.py`); this module sees the store only through the
`LeaseStore` port, so it carries no SQL and does not import the API package. With no store
configured every lease operation is `lease_store_not_configured`, never a fabricated lease.
FTF-0806 adds `estimate(request)`: the machine is probed again (`validate_now`), and the pure
`compute_estimation.estimate_compute` estimates the job on the selected real device with the dated
rate profile; a BLOCKED machine gives a typed `BlockedEstimate`, never a guessed one.
FTF-0807 adds `get_cost(query)`: the lease's actual cost reconciled from the stores behind the
`CostReader` port (`actual_compute_cost.read_cost`), or a typed BLOCKED; with no reader it is
`cost_store_not_configured`, never a guessed cost.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, Protocol

from workers.training.actual_compute_cost import (
    ActualCost,
    BlockedCost,
    CostQuery,
    CostReader,
    read_cost,
)
from workers.training.compute_estimation import (
    BlockedEstimate,
    ComputeEstimate,
    EstimateRequest,
    estimate_compute,
)
from workers.training.nvidia_environment_validation import (
    PROBE_ORDER,
    BlockedEnvironment,
    EnvironmentRequirements,
    HostAccess,
    ObjectStoreProbe,
    RealHostAccess,
    SupportedNvidiaProfile,
    blocked_by_gpu_absence,
    validate_nvidia_environment,
)
from workers.training.process_identity import (
    ANOTHER_HOST,
    GONE,
    TrainerIdentity,
    kill_group_and_verify,
)

__all__ = [
    "APPROVED_ROOTS_ENV",
    "AVAILABLE",
    "BLOCKED",
    "LEASE_OPERATIONS",
    "LEASE_REFUSAL_CODES",
    "LEASE_STATES",
    "ComputeLease",
    "ComputeRequest",
    "ComputeStatus",
    "LeaseRefused",
    "LeaseRow",
    "LeaseStore",
    "LeaseStoreRefused",
    "ProvisionResult",
    "TerminationResult",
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
LEASE_OPERATIONS: tuple[str, ...] = ("provision", "get_status", "terminate")
LEASE_STATES: tuple[str, ...] = ("active", "released")
# The store's refusals, passed through unchanged, plus the provider's own.
LEASE_REFUSAL_CODES: tuple[str, ...] = (
    "invalid_request",
    "lease_store_not_configured",
    "no_device_with_capacity",
    "device_busy",
    "holder_conflict",
    "lease_not_found",
    "lease_holder_mismatch",
    "stale_epoch",
)
# FTF-0802-F1: why a local terminate could not verify the device free. Each is a BLOCKED answer:
# verified termination keeps the lease and its charge open (RECONCILIATION_REQUIRED), never CLEARED.
TERMINATION_BLOCKED_CODES: tuple[str, ...] = (
    "trainer_store_not_configured",
    "trainer_store_unavailable",
    "gpu_probe_unreadable",
    "lease_on_another_host",
    "trainer_unverified",
    "lease_not_expired",
    "device_still_in_use",
)
NVIDIA_SMI_SECONDS = 30.0
MAX_HOLDER_REF_CHARS = 128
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
        and len(path) <= MAX_PATH_CHARS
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
        return cls(tuple(part for part in raw.split(os.pathsep) if part))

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
# Leases (frozen in packages/contracts/jsonschema/08-domain.schema.json)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ComputeRequest:
    """What a job asks of the machine: one device with at least `min_vram_bytes` free. `holder_ref`
    is the job's own printable reference; asking again with the same reference replays the lease."""

    holder_ref: str
    min_vram_bytes: int


# The one GPU compute-process query of this host (FTF-0802-F1's free-device check and
# FTF-0809-P3's per-pass sweeper check share it, with `compute_app_devices` as the one parser).
COMPUTE_APPS_QUERY: Final = (
    "nvidia-smi",
    "--query-compute-apps=gpu_uuid,pid",
    "--format=csv,noheader",
)


def compute_app_devices(stdout: str) -> tuple[str, ...] | None:
    """The device UUID of each compute process in `COMPUTE_APPS_QUERY`'s answer, one per process.
    The pid is read only to check the row's shape and is never returned. None when any line is
    not exactly `<device>, <pid>`."""
    # Blank lines carry no process (`line.split()` is empty for a whitespace-only line).
    rows = [line.split(",") for line in stdout.splitlines() if line.split()]
    if any(len(row) != 2 for row in rows):
        return None
    return tuple(row[0].strip() for row in rows)


@dataclass(frozen=True)
class LeaseRow:
    """One stored lease as plain values (the `LeaseStore` port's currency)."""

    lease_id: str
    holder_ref: str
    state: str
    device_index: int
    device_uuid: str
    device_name: str
    device_memory_total_bytes: int
    min_vram_bytes: int
    fencing_epoch: int
    acquired_at: str
    released_at: str | None


class LeaseStoreRefused(Exception):
    """A store refusal; `code` is one of `LEASE_REFUSAL_CODES`."""

    def __init__(self, code: str) -> None:
        if code not in LEASE_REFUSAL_CODES:
            raise ValueError(f"unknown lease refusal code {code!r}")
        self.code = code
        super().__init__(code)


class LeaseStore(Protocol):
    """The durable store the provider leases through. The implementation owns exclusivity and
    tenant isolation (database constraints and row-level security); it is bound to one
    organization, so no method takes one. Methods block; the provider runs them off the loop."""

    def acquire(
        self, holder_ref: str, min_vram_bytes: int, devices: Sequence[InventoryDevice]
    ) -> tuple[LeaseRow, bool]: ...

    def get(self, lease_id: uuid.UUID) -> LeaseRow: ...

    def release(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> tuple[LeaseRow, bool]: ...


@dataclass(frozen=True)
class ComputeLease:
    provider: Literal["local_nvidia"]
    status: Literal["LEASED"]
    lease_id: str
    holder_ref: str
    state: Literal["active"]
    device_index: int
    device_uuid: str
    device_name: str
    device_memory_total_bytes: int
    min_vram_bytes: int
    fencing_epoch: int
    acquired_at: str
    replayed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "holder_ref": self.holder_ref,
            "state": self.state,
            "device_index": self.device_index,
            "device_uuid": self.device_uuid,
            "device_name": self.device_name,
            "device_memory_total_bytes": self.device_memory_total_bytes,
            "min_vram_bytes": self.min_vram_bytes,
            "fencing_epoch": self.fencing_epoch,
            "acquired_at": self.acquired_at,
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class ComputeStatus:
    provider: Literal["local_nvidia"]
    status: Literal["STATUS"]
    lease_id: str
    holder_ref: str
    state: Literal["active", "released"]
    device_index: int
    device_uuid: str
    fencing_epoch: int
    acquired_at: str
    released_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "holder_ref": self.holder_ref,
            "state": self.state,
            "device_index": self.device_index,
            "device_uuid": self.device_uuid,
            "fencing_epoch": self.fencing_epoch,
            "acquired_at": self.acquired_at,
            "released_at": self.released_at,
        }


@dataclass(frozen=True)
class TerminationResult:
    provider: Literal["local_nvidia"]
    status: Literal["TERMINATED"]
    lease_id: str
    state: Literal["released"]
    released_at: str
    already_released: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "lease_id": self.lease_id,
            "state": self.state,
            "released_at": self.released_at,
            "already_released": self.already_released,
        }


@dataclass(frozen=True)
class LeaseRefused:
    provider: Literal["local_nvidia"]
    status: Literal["REFUSED"]
    operation: str
    code: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "operation": self.operation,
            "code": self.code,
            "detail": self.detail,
        }


ProvisionResult = ComputeLease | ProviderBlocked | LeaseRefused

_REFUSAL_DETAILS: dict[str, str] = {
    "invalid_request": "the request is malformed",
    "lease_store_not_configured": "no durable lease store is configured for this provider",
    "no_device_with_capacity": "no qualified device has enough free VRAM",
    "device_busy": "every eligible device already carries an active lease",
    "holder_conflict": "the holder already holds an active lease for a different request",
    "lease_not_found": "no such lease",
    "lease_holder_mismatch": "the lease is held by another holder",
    "stale_epoch": "the lease is at another fencing epoch",
}

_BLOCKED_DETAILS: dict[str, str] = {
    "trainer_store_not_configured": "no trainer store is configured; the device cannot be verified",
    "trainer_store_unavailable": "the lease's recorded trainers cannot be read",
    "gpu_probe_unreadable": "nvidia-smi could not be read on this host",
    "lease_on_another_host": "the lease's device or trainer is not on this host",
    "trainer_unverified": "the lease's trainer group could not be verified gone",
    "lease_not_expired": "no trainer was recorded and the lease is not past its expiry and grace",
    "device_still_in_use": "a compute process still runs on the lease's device",
}


@dataclass(frozen=True)
class TerminationBlocked:
    """FTF-0802-F1: the lease was NOT released because the device could not be verified free."""

    provider: Literal["local_nvidia"]
    status: Literal["BLOCKED"]
    operation: str
    code: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "status": self.status,
            "operation": self.operation,
            "code": self.code,
            "detail": self.detail,
        }


# A trainer's kill-and-verify verdict -> the block it means (None: verified gone). A verdict not
# listed here is `trainer_unverified`.
_VERDICT_BLOCKS: Final[Mapping[str, str | None]] = MappingProxyType(
    {GONE: None, ANOTHER_HOST: "lease_on_another_host"}
)


def _termination_blocked(code: str) -> TerminationBlocked:
    return TerminationBlocked(
        provider="local_nvidia",
        status="BLOCKED",
        operation="terminate",
        code=code,
        detail=_BLOCKED_DETAILS[code],
    )


class TerminationFacts(Protocol):
    """What a local terminate needs beyond the lease row (FTF-0802-F1): the trainer groups recorded
    for the lease, and whether a lease with none is past its expiry plus the reap grace (the
    database's clock). Bound to one organization; methods block."""

    def trainers(self, lease_id: uuid.UUID) -> Sequence[TrainerIdentity]: ...

    def reap_due(self, lease_id: uuid.UUID) -> bool: ...


def _refused(operation: str, code: str) -> LeaseRefused:
    return LeaseRefused(
        provider="local_nvidia",
        status="REFUSED",
        operation=operation,
        code=code,
        detail=_REFUSAL_DETAILS[code],
    )


# A stored lease state is exactly one of the two; anything else is a store fault (KeyError).
_LEASE_STATE: dict[str, Literal["active", "released"]] = {
    "active": "active",
    "released": "released",
}


def _lease_uuid(lease_id: object) -> uuid.UUID | None:
    if not isinstance(lease_id, str) or len(lease_id) != 36:
        return None
    try:
        parsed = uuid.UUID(lease_id)
    except ValueError:
        return None
    return parsed if str(parsed) == lease_id else None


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
        lease_store: LeaseStore | None = None,
        cost_reader: CostReader | None = None,
        termination_facts: TerminationFacts | None = None,
        kill_and_verify: Callable[[TrainerIdentity], str] = kill_group_and_verify,
    ) -> None:
        if type(min_free_storage_bytes) is not int or min_free_storage_bytes < 1:
            raise ValueError("min_free_storage_bytes must be a positive int")
        self._approved = approved_paths
        self._work_dir = work_dir
        self._min_free_storage_bytes = min_free_storage_bytes
        self._object_store = object_store
        self._allow_development_host = allow_development_host
        self._host = host
        self._lease_store = lease_store
        self._cost_reader = cost_reader
        self._facts = termination_facts
        self._kill_and_verify = kill_and_verify

    async def get_cost(self, query: CostQuery) -> ActualCost | BlockedCost:
        """Section 18 `get_cost` (FTF-0807): the lease's reconciled actual cost, not an estimate."""
        return await asyncio.to_thread(self.get_cost_now, query)

    def get_cost_now(self, query: CostQuery) -> ActualCost | BlockedCost:
        return read_cost(self._cost_reader, PROVIDER_KIND, query)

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

    async def estimate(self, request: EstimateRequest) -> ComputeEstimate | BlockedEstimate:
        """Section 18 `estimate`: the job on one selected device of the real inventory (FTF-0806).
        The machine is probed again here, so the device and its memory are never stale."""
        return await asyncio.to_thread(self.estimate_now, request)

    def estimate_now(self, request: EstimateRequest) -> ComputeEstimate | BlockedEstimate:
        inventory = self.validate_now()
        if isinstance(inventory, ProviderBlocked):
            return BlockedEstimate(
                provider="local_nvidia",
                code=inventory.code,
                detail=inventory.detail,
                blocked_external=inventory.blocked_external,
            )
        return estimate_compute(inventory.devices, request)

    async def provision(self, request: ComputeRequest) -> ProvisionResult:
        """Section 18 `provision`: lease one qualified device with enough real free VRAM, or a
        typed refusal. The machine is probed again here, so the device list is never stale."""
        return await asyncio.to_thread(self.provision_now, request)

    def provision_now(self, request: ComputeRequest) -> ProvisionResult:
        if self._lease_store is None:
            return _refused("provision", "lease_store_not_configured")
        if (
            not isinstance(request, ComputeRequest)
            or not isinstance(request.holder_ref, str)
            or not 0 < len(request.holder_ref) <= MAX_HOLDER_REF_CHARS
            or type(request.min_vram_bytes) is not int
            or request.min_vram_bytes < 1
        ):
            return _refused("provision", "invalid_request")
        inventory = self.validate_now()
        if isinstance(inventory, ProviderBlocked):
            return inventory
        devices = tuple(d for d in inventory.devices if d.qualified)
        if not devices:
            return _refused("provision", "no_device_with_capacity")
        try:
            row, replayed = self._lease_store.acquire(
                request.holder_ref, request.min_vram_bytes, devices
            )
        except LeaseStoreRefused as refused:
            return _refused("provision", refused.code)
        return ComputeLease(
            provider="local_nvidia",
            status="LEASED",
            lease_id=row.lease_id,
            holder_ref=row.holder_ref,
            state="active",
            device_index=row.device_index,
            device_uuid=row.device_uuid,
            device_name=row.device_name,
            device_memory_total_bytes=row.device_memory_total_bytes,
            min_vram_bytes=row.min_vram_bytes,
            fencing_epoch=row.fencing_epoch,
            acquired_at=row.acquired_at,
            replayed=replayed,
        )

    async def get_status(self, lease_id: str) -> ComputeStatus | LeaseRefused:
        """Section 18 `get_status`: the stored lease. Never probes the GPU."""
        return await asyncio.to_thread(self.get_status_now, lease_id)

    def get_status_now(self, lease_id: str) -> ComputeStatus | LeaseRefused:
        if self._lease_store is None:
            return _refused("get_status", "lease_store_not_configured")
        parsed = _lease_uuid(lease_id)
        if parsed is None:
            return _refused("get_status", "invalid_request")
        try:
            row = self._lease_store.get(parsed)
        except LeaseStoreRefused as refused:
            return _refused("get_status", refused.code)
        return ComputeStatus(
            provider="local_nvidia",
            status="STATUS",
            lease_id=row.lease_id,
            holder_ref=row.holder_ref,
            state=_LEASE_STATE[row.state],
            device_index=row.device_index,
            device_uuid=row.device_uuid,
            fencing_epoch=row.fencing_epoch,
            acquired_at=row.acquired_at,
            released_at=row.released_at,
        )

    async def terminate(
        self, lease_id: str, *, holder_ref: str, fencing_epoch: int
    ) -> TerminationResult | LeaseRefused | TerminationBlocked:
        """Section 18 `terminate` (FTF-0802-F1): stop whatever runs under the lease ON THIS HOST,
        verify the device free, and only then release the lease at the caller's holder and epoch
        (once; a second call is a replay). See `terminate_now`."""
        return await asyncio.to_thread(
            self.terminate_now, lease_id, holder_ref=holder_ref, fencing_epoch=fencing_epoch
        )

    def _device_uuids(self) -> set[str] | None:
        host = self._host or RealHostAccess()
        done = host.run(
            ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"), NVIDIA_SMI_SECONDS
        )
        if done.returncode != 0:
            return None
        return {line.strip() for line in done.stdout.splitlines() if line.strip()}

    def _device_busy(self, device_uuid: str) -> bool | None:
        host = self._host or RealHostAccess()
        done = host.run(COMPUTE_APPS_QUERY, NVIDIA_SMI_SECONDS)
        if done.returncode != 0:
            return None
        devices = compute_app_devices(done.stdout)
        if devices is None:
            return None
        return device_uuid in devices

    def _verify_free(
        self,
        row: LeaseRow,
        parsed: uuid.UUID,
        started: Sequence[TrainerIdentity] | None = None,
    ) -> TerminationBlocked | None:
        """None when the lease's device is verified free on this host, else why not."""
        facts = self._facts
        if facts is None:
            return _termination_blocked("trainer_store_not_configured")
        devices = self._device_uuids()
        if devices is None:
            return _termination_blocked("gpu_probe_unreadable")
        # Only THIS host's nvidia-smi listing the device counts: a device this host does not have
        # is another host's lease, never "empty".
        if row.device_uuid not in devices:
            return _termination_blocked("lease_on_another_host")
        try:
            trainers = list(facts.trainers(parsed))
            due = None if trainers or started is not None else facts.reap_due(parsed)
        except Exception:  # noqa: BLE001 -- unreadable facts never release a lease
            return _termination_blocked("trainer_store_unavailable")
        for trainer in [*trainers, *(started or ())]:
            # Only an exact `gone` passes; any other verdict (or an unknown one) blocks.
            blocked = _VERDICT_BLOCKS.get(self._kill_and_verify(trainer), "trainer_unverified")
            if blocked is not None:
                return _termination_blocked(blocked)
        # A lease with no recorded trainer must be past its expiry + grace, unless the in-process
        # caller attests exactly what it started under the lease (`started`, verified gone above).
        if not trainers and started is None and due is not True:
            return _termination_blocked("lease_not_expired")
        busy = self._device_busy(row.device_uuid)
        if busy is None:
            return _termination_blocked("gpu_probe_unreadable")
        if busy:
            return _termination_blocked("device_still_in_use")
        return None

    def terminate_now(
        self,
        lease_id: str,
        *,
        holder_ref: str,
        fencing_epoch: int,
        started: Sequence[TrainerIdentity] | None = None,
    ) -> TerminationResult | LeaseRefused | TerminationBlocked:
        """Kill and verify, then release (FTF-0802-F1):

        1. the stored lease must be this caller's: same holder (`lease_holder_mismatch`) and
           fencing epoch (`stale_epoch`); a released one is a replay and touches nothing;
        2. this host's nvidia-smi must list the lease's device (else `lease_on_another_host`);
        3. every trainer group recorded for the lease is killed and verified gone by its
           (host, boot, pgid, leader pid + start ticks) identity; a lease with NO recorded
           trainer must be past its expiry plus the reap grace (database clock);
        4. no compute process may remain on the device (nvidia-smi --query-compute-apps);
        5. only then is the lease released, bound to the same holder and epoch.

        `started` is for an in-process caller that itself started (and stopped) the lease's
        workload, e.g. the serving controller's engine: those groups are verified gone too and
        stand in for step 3's expiry rule. It is never taken from a CLI. The serving controller
        may rebuild it from its own run file (pid and start ticks) after losing its process;
        that identity is still killed and verified gone here, and the device check applies.

        Anything that cannot be verified is a typed `TerminationBlocked`: the lease stays held and
        verified termination keeps its charge open (RECONCILIATION_REQUIRED)."""
        if self._lease_store is None:
            return _refused("terminate", "lease_store_not_configured")
        parsed = _lease_uuid(lease_id)
        if (
            parsed is None
            or type(holder_ref) is not str
            or not holder_ref
            or type(fencing_epoch) is not int
            or fencing_epoch < 1
        ):
            return _refused("terminate", "invalid_request")
        try:
            current = self._lease_store.get(parsed)
        except LeaseStoreRefused as refused:
            return _refused("terminate", refused.code)
        if current.holder_ref != holder_ref:
            return _refused("terminate", "lease_holder_mismatch")
        if current.fencing_epoch != fencing_epoch:
            return _refused("terminate", "stale_epoch")
        # Anything but a stored "released" is verified first (an unknown state fails closed).
        if current.state != "released":
            blocked = self._verify_free(current, parsed, started)
            if blocked is not None:
                return blocked
        try:
            row, already = self._lease_store.release(
                parsed, holder_ref=holder_ref, fencing_epoch=fencing_epoch
            )
        except LeaseStoreRefused as refused:
            return _refused("terminate", refused.code)
        if row.state != "released" or row.released_at is None:
            # A store that reports success without a released lease must never read as released.
            return _refused("terminate", "lease_not_found")
        return TerminationResult(
            provider="local_nvidia",
            status="TERMINATED",
            lease_id=row.lease_id,
            state="released",
            released_at=row.released_at,
            already_released=already,
        )
