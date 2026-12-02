"""Verified termination compensation and reconciliation (FTF-0808; Sections 18-20, 70.2-70.4).

The cleanup step of a job's cancellation (Section 70.2: "terminate owned compute -> verify ->
record residual charges"). `terminate_and_verify` runs ONE termination to a verified end, or to a
persisted reconciliation record plus an alert. It never says "cleared" on the strength of a
termination call alone:

- Write-ahead. A `TERMINATING` record is stored BEFORE the first provider call. If it cannot be
  stored nothing is terminated (`REFUSED reconciliation_store_unavailable`): a later reader then
  never meets a termination with no trace.
- Verified. `CLEARED` needs BOTH the provider's own verified termination (or a "not found" for a
  resource this activity already recorded an intent for) AND an independent read-back of the
  provider's inventory that shows the resource gone. A read-back that shows the resource, or that
  cannot be read, is not success: the attempt is retried while the error is transient.
- Bounded. At most `max_attempts` attempts inside `deadline_seconds` (both capped), with a capped
  doubling back-off. Only classified transient results are retried; a refusal such as
  `holder_conflict` stops at once.
- Unknown is not success (Law 17). When the attempts are spent, or a non-transient result stops
  the run, the result is `RECONCILIATION_REQUIRED`: the record keeps `pending_charges_open` true
  until a later run clears it, and one content-free alert is raised. If the alert cannot be
  delivered the result says so (`alert_delivered` false); it never changes the state.
- Replay. A stored `CLEARED` is returned as a replay with no provider call. A stored
  `RECONCILIATION_REQUIRED` or `TERMINATING` record is worked again, so a crashed activity is
  resumed, never forgotten.
- Cleanup authority. A local request must name its holder (a BYOC request must not); the lease is
  terminated only when a readable pre-read shows exactly that holder. Another holder is
  `cleanup_owner_mismatch`, an unreadable owner `cleanup_owner_unverified`: both refuse before any
  write or terminate. The BYOC provider answers a Job whose signed
  identity is not this tenant's, project's or lease's with `job_not_found` (the same answer as no
  Job), and that answer clears only with this activity's own recorded intent AND a read-back that
  shows the resource absent.

The module owns the activity; it does not own the provider (FTF-0803/FTF-0804), the durable record
(a store behind `ReconciliationStore`; no schema change is made here) or the alert transport. Those
are injected ports, none with a default that would let a missing one pass. A scheduled sweep of
resources nobody asked about is FTF-0809, not this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Final, Literal, Protocol, cast

__all__ = [
    "CLEARED",
    "ERROR_CODES",
    "MAX_ATTEMPTS_CAP",
    "RECONCILIATION_REQUIRED",
    "ScopeMismatchError",
    "scope_digest",
    "REFUSED",
    "TERMINATING",
    "AlertSink",
    "Inventory",
    "InventoryKind",
    "OutcomeKind",
    "ProviderPort",
    "ReconciliationAlert",
    "ReconciliationRecord",
    "ReconciliationStore",
    "TerminationOutcome",
    "TerminationRequest",
    "TerminationResult",
    "adapt_byoc_provider",
    "adapt_local_nvidia_provider",
    "bind_port",
    "terminate_and_verify",
]

CLEARED: Final = "CLEARED"
RECONCILIATION_REQUIRED: Final = "RECONCILIATION_REQUIRED"
REFUSED: Final = "REFUSED"
TERMINATING: Final = "TERMINATING"
STATES: Final = (TERMINATING, CLEARED, RECONCILIATION_REQUIRED)

_NEEDS_HOLDER: Final = {"local_nvidia": True, "byoc_kubernetes": False}
MAX_FENCING_EPOCH: Final = 2**63 - 1
MAX_ATTEMPTS_CAP: Final = 5
DEADLINE_CAP_SECONDS: Final = 900.0
BACKOFF_CAP_SECONDS: Final = 60.0
DEFAULT_MAX_ATTEMPTS: Final = 3
DEFAULT_DEADLINE_SECONDS: Final = 300.0
DEFAULT_BACKOFF_SECONDS: Final = 2.0

# Provider answers that may differ on the next attempt. Everything else stops the run.
TRANSIENT_CODES: Final = frozenset(
    {
        "cluster_unreachable",
        "job_state_unknown",
        "termination_unverified",
        "lease_store_unavailable",
        "provider_error",
        "inventory_present",
        "inventory_unreadable",
    }
)
# A terminate that answers "no such resource": the resource may already be gone.
NOT_FOUND_CODES: Final = frozenset({"job_not_found", "lease_not_found"})

ERROR_CODES: Final = (
    "invalid_request",
    "reconciliation_store_unavailable",
    "cleanup_owner_mismatch",
    "cleanup_owner_unverified",
)
RECONCILIATION_CODES: Final = (
    "attempts_exhausted",
    "deadline_exceeded",
    "termination_refused",
    "termination_blocked",
    "reconciliation_record_unwritten",
)

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ScopeMismatchError(RuntimeError):
    """A stored record (or lease) belongs to another scope than this run's; the text is the
    stable code `reconciliation_scope_mismatch` (FTF-0808-P2)."""

    def __init__(self) -> None:
        super().__init__("reconciliation_scope_mismatch")


def scope_digest(provider: str, *parts: str) -> str:
    """Where a resource lives, as a content-free digest: the provider, then (BYOC) the cluster's
    identity and namespace. Newline-joined; no part may contain a newline. Kept here, free of any
    database import, so the worker entry can compute it before `apps/api` is on the path."""
    if any("\n" in part for part in (provider, *parts)):
        raise ValueError("a scope part cannot contain a newline")
    return hashlib.sha256("\n".join((provider, *parts)).encode("utf-8")).hexdigest()


class TerminationRequestError(ValueError):
    """The request is malformed; the text is the stable code only."""


@dataclass(frozen=True)
class TerminationRequest:
    organization_id: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    request_id: str
    holder_ref: str | None = None
    # FTF-0802-F1: the lease's fencing epoch (required for a local lease), so a stale caller can
    # never terminate (and release) a replacement lease at a later epoch.
    fencing_epoch: int | None = None
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS

    def key(self) -> str:
        return f"{self.organization_id}/{self.job_id}/{self.lease_id}"

    def validate(self) -> None:
        for value in (
            self.organization_id,
            self.project_id,
            self.job_id,
            self.lease_id,
            self.request_id,
        ):
            if not isinstance(value, str) or _ID.fullmatch(value) is None:
                raise TerminationRequestError("invalid_request")
        if self.holder_ref is not None and (
            not isinstance(self.holder_ref, str) or _ID.fullmatch(self.holder_ref) is None
        ):
            raise TerminationRequestError("invalid_request")
        # A local lease needs its holder; a BYOC Job's authority is the provider's signed identity.
        needs_holder = _NEEDS_HOLDER.get(self.provider)
        if needs_holder is None or needs_holder != (self.holder_ref is not None):
            raise TerminationRequestError("invalid_request")
        # FTF-0802-F1: a local lease is terminated only at its holder AND fencing epoch. A BYOC
        # request may carry the epoch (the CLI always does; the port then refuses a Job whose
        # lease is at another epoch); the sweeper's BYOC paths name no epoch, their authority is
        # the signed identity plus the newest-lease check (FTF-0809).
        # (`needs_holder` is True exactly for a local lease: the provider is one of the two keys.)
        if (self.fencing_epoch is None and needs_holder) or (
            self.fencing_epoch is not None
            and (
                type(self.fencing_epoch) is not int
                or not 1 <= self.fencing_epoch <= MAX_FENCING_EPOCH
            )
        ):
            raise TerminationRequestError("invalid_request")
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= MAX_ATTEMPTS_CAP
        ):
            raise TerminationRequestError("invalid_request")
        for number, cap in (
            (self.deadline_seconds, DEADLINE_CAP_SECONDS),
            (self.backoff_seconds, BACKOFF_CAP_SECONDS),
        ):
            if (
                isinstance(number, bool)
                or not isinstance(number, int | float)
                or not 0 < number <= cap
            ):
                raise TerminationRequestError("invalid_request")


class OutcomeKind(Enum):
    TERMINATED = "terminated"
    REFUSED = "refused"
    BLOCKED = "blocked"


class InventoryKind(Enum):
    ABSENT = "absent"
    PRESENT = "present"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TerminationOutcome:
    """What one provider terminate call said, normalized across providers.

    `verified` is true only when the provider itself confirmed the resource is gone."""

    kind: OutcomeKind
    code: str = ""
    verified: bool = False


@dataclass(frozen=True)
class Inventory:
    """What an independent read of the provider's inventory showed for one lease."""

    kind: InventoryKind
    holder_ref: str | None = None
    code: str = ""


class ProviderPort(Protocol):
    async def terminate(self, lease_id: str) -> TerminationOutcome: ...

    async def inventory(self, lease_id: str) -> Inventory: ...


@dataclass(frozen=True)
class ReconciliationRecord:
    key: str
    organization_id: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    state: str
    attempts: int
    last_code: str
    pending_charges_open: bool
    request_id: str

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError("unknown reconciliation state")
        if self.state == CLEARED and self.pending_charges_open:
            raise ValueError("a cleared resource has no open pending charge")
        if self.state == RECONCILIATION_REQUIRED and not self.pending_charges_open:
            raise ValueError("an unresolved resource keeps its pending charge open")

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
            "lease_id": self.lease_id,
            "provider": self.provider,
            "state": self.state,
            "attempts": self.attempts,
            "last_code": self.last_code,
            "pending_charges_open": self.pending_charges_open,
            "request_id": self.request_id,
        }


class ReconciliationStore(Protocol):
    async def read(self, key: str) -> ReconciliationRecord | None: ...

    async def write(self, record: ReconciliationRecord) -> None: ...


@dataclass(frozen=True)
class ReconciliationAlert:
    organization_id: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    code: str
    attempts: int
    request_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
            "lease_id": self.lease_id,
            "provider": self.provider,
            "code": self.code,
            "attempts": self.attempts,
            "request_id": self.request_id,
        }


class AlertSink(Protocol):
    async def raise_alert(self, alert: ReconciliationAlert) -> None: ...


@dataclass(frozen=True)
class TerminationResult:
    status: Literal["CLEARED", "RECONCILIATION_REQUIRED", "REFUSED"]
    code: str
    attempts: int
    replayed: bool = False
    pending_charges_open: bool = False
    alert_raised: bool = False
    alert_delivered: bool = False
    record: ReconciliationRecord | None = None
    events: tuple[Mapping[str, object], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "code": self.code,
            "attempts": self.attempts,
            "replayed": self.replayed,
            "pending_charges_open": self.pending_charges_open,
            "alert_raised": self.alert_raised,
            "alert_delivered": self.alert_delivered,
            "record": None if self.record is None else self.record.to_dict(),
        }


_discard: Callable[[Mapping[str, object]], None] = lambda _event: None  # noqa: E731


def _refused(code: str) -> TerminationResult:
    return TerminationResult(status=REFUSED, code=code, attempts=0)


def _record(
    request: TerminationRequest, state: str, attempts: int, code: str
) -> ReconciliationRecord:
    return ReconciliationRecord(
        key=request.key(),
        organization_id=request.organization_id,
        project_id=request.project_id,
        job_id=request.job_id,
        lease_id=request.lease_id,
        provider=request.provider,
        state=state,
        attempts=attempts,
        last_code=code,
        pending_charges_open=state != CLEARED,
        request_id=request.request_id,
    )


async def _safe_inventory(port: ProviderPort, lease_id: str) -> Inventory:
    try:
        reading = await port.inventory(lease_id)
    except Exception:  # noqa: BLE001 -- an unreadable inventory is unknown, never "gone"
        return Inventory(kind=InventoryKind.UNKNOWN, code="inventory_unreadable")
    if not isinstance(reading, Inventory) or not isinstance(reading.kind, InventoryKind):
        return Inventory(kind=InventoryKind.UNKNOWN, code="inventory_unreadable")
    return reading


async def terminate_and_verify(
    request: TerminationRequest,
    *,
    provider: ProviderPort,
    store: ReconciliationStore,
    alerts: AlertSink,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    on_event: Callable[[Mapping[str, object]], None] = _discard,
) -> TerminationResult:
    try:
        request.validate()
    except TerminationRequestError:
        return _refused("invalid_request")

    def emit(name: str, attempt: int, code: str) -> None:
        try:
            on_event(
                {
                    "event": name,
                    "request_id": request.request_id,
                    "job_id": request.job_id,
                    "provider": request.provider,
                    "attempt": attempt,
                    "code": code,
                }
            )
        except Exception:  # noqa: BLE001 -- a failing event sink never changes a result
            return

    provider = bind_port(provider, request)
    try:
        prior = await store.read(request.key())
    except Exception:  # noqa: BLE001
        return _refused("reconciliation_store_unavailable")
    if prior is not None and prior.state == CLEARED:
        return TerminationResult(
            status=CLEARED, code="cleared", attempts=prior.attempts, replayed=True, record=prior
        )

    # Cleanup authority (fail closed): a local lease is terminated only when the pre-read is
    # readable and its holder is exactly the request's. An unreadable owner is not ours to release.
    if request.holder_ref is not None:
        pre = await _safe_inventory(provider, request.lease_id)
        if pre.kind is InventoryKind.UNKNOWN or pre.holder_ref != request.holder_ref:
            code = (
                "cleanup_owner_unverified"
                if pre.kind is InventoryKind.UNKNOWN
                else "cleanup_owner_mismatch"
            )
            emit("termination_refused", 0, code)
            return _refused(code)

    try:
        await store.write(_record(request, TERMINATING, 0, "intent"))
    except Exception:  # noqa: BLE001
        return _refused("reconciliation_store_unavailable")

    started = monotonic()
    attempts = 0
    final = "attempts_exhausted"
    while attempts < request.max_attempts:
        if attempts and monotonic() - started >= request.deadline_seconds:
            final = "deadline_exceeded"
            break
        attempts += 1
        code, cleared, retry = await _one_attempt(request, provider, emit, attempts)
        if cleared:
            record = _record(request, CLEARED, attempts, code)
            try:
                await store.write(record)
            except Exception:  # noqa: BLE001
                return await _unresolved(
                    request, store, alerts, attempts, "reconciliation_record_unwritten", emit
                )
            return TerminationResult(
                status=CLEARED, code="cleared", attempts=attempts, record=record
            )
        if not retry:
            final = code
            break
        if attempts < request.max_attempts:
            await sleep(min(request.backoff_seconds * 2 ** (attempts - 1), BACKOFF_CAP_SECONDS))
    return await _unresolved(request, store, alerts, attempts, final, emit)


async def _one_attempt(
    request: TerminationRequest,
    provider: ProviderPort,
    emit: Callable[[str, int, str], None],
    attempt: int,
) -> tuple[str, bool, bool]:
    """One terminate plus one read-back. Returns (code, cleared, retry): `retry` is true only for
    a classified transient answer."""
    try:
        outcome = await provider.terminate(request.lease_id)
    except Exception:  # noqa: BLE001 -- an unknown outcome is retried, never read as success
        emit("terminate_unknown", attempt, "provider_error")
        return "provider_error", False, True
    if not isinstance(outcome, TerminationOutcome):
        emit("terminate_unknown", attempt, "provider_error")
        return "provider_error", False, True
    if outcome.kind is OutcomeKind.TERMINATED and outcome.verified:
        reading = await _safe_inventory(provider, request.lease_id)
        if reading.kind is InventoryKind.ABSENT:
            emit("cleared", attempt, "verified_absent")
            return "verified_absent", True, False
        code = (
            "inventory_present" if reading.kind is InventoryKind.PRESENT else "inventory_unreadable"
        )
        emit("not_verified", attempt, code)
        return code, False, True
    if outcome.kind is OutcomeKind.TERMINATED:
        emit("not_verified", attempt, "termination_unverified")
        return "termination_unverified", False, True
    if not isinstance(outcome.kind, OutcomeKind):
        emit("terminate_unknown", attempt, "provider_error")
        return "provider_error", False, True
    if outcome.kind is OutcomeKind.REFUSED and outcome.code in NOT_FOUND_CODES:
        reading = await _safe_inventory(provider, request.lease_id)
        if reading.kind is InventoryKind.ABSENT:
            emit("cleared", attempt, "already_absent")
            return "already_absent", True, False
        emit("not_verified", attempt, "inventory_unreadable")
        return "inventory_unreadable", False, True
    if outcome.code in TRANSIENT_CODES:
        emit("terminate_retry", attempt, outcome.code)
        return outcome.code, False, True
    # A provider code outside the classified set is never copied into an event or a record.
    stop = "termination_blocked" if outcome.kind is OutcomeKind.BLOCKED else "termination_refused"
    emit("terminate_stopped", attempt, stop)
    return stop, False, False


async def _unresolved(
    request: TerminationRequest,
    store: ReconciliationStore,
    alerts: AlertSink,
    attempts: int,
    code: str,
    emit: Callable[[str, int, str], None],
) -> TerminationResult:
    record = _record(request, RECONCILIATION_REQUIRED, attempts, code)
    record_saved = True
    try:
        await store.write(record)
    except Exception:  # noqa: BLE001 -- reported below, never hidden
        record_saved = False
    delivered = False
    try:
        await alerts.raise_alert(
            ReconciliationAlert(
                organization_id=request.organization_id,
                project_id=request.project_id,
                job_id=request.job_id,
                lease_id=request.lease_id,
                provider=request.provider,
                code=code,
                attempts=attempts,
                request_id=request.request_id,
            )
        )
        delivered = True
    except Exception:  # noqa: BLE001
        delivered = False
    emit("reconciliation_required", attempts, code)
    return TerminationResult(
        status=RECONCILIATION_REQUIRED,
        code=code if record_saved else "reconciliation_record_unwritten",
        attempts=attempts,
        pending_charges_open=True,
        alert_raised=True,
        alert_delivered=delivered,
        record=record if record_saved else None,
    )


# --- Provider adapters -------------------------------------------------------------------------


class _LocalProvider(Protocol):
    async def terminate(self, lease_id: str, *, holder_ref: str, fencing_epoch: int) -> object: ...

    async def get_status(self, lease_id: str) -> object: ...


class _ByocProvider(Protocol):
    async def terminate(self, lease_id: str, *, fencing_epoch: int | None = None) -> object: ...

    async def get_status(self, lease_id: str) -> object: ...

    async def job_lease_state(self, lease_id: str) -> str: ...


def _attr(obj: object, name: str) -> object:
    return getattr(obj, name, None)


class _LocalNvidiaPort:
    def __init__(
        self,
        provider: _LocalProvider,
        holder_ref: str | None = None,
        fencing_epoch: int | None = None,
    ) -> None:
        self._provider = provider
        self._holder_ref = holder_ref
        self._fencing_epoch = fencing_epoch

    def bound(self, request: TerminationRequest) -> _LocalNvidiaPort:
        return _LocalNvidiaPort(self._provider, request.holder_ref, request.fencing_epoch)

    async def terminate(self, lease_id: str) -> TerminationOutcome:
        # FTF-0802-F1: the provider kills and verifies the lease's trainer and the device free on
        # this host BEFORE it releases; TERMINATED + released therefore means verified free. A
        # port not bound to a request's holder and epoch never terminates anything.
        if self._holder_ref is None or self._fencing_epoch is None:
            return TerminationOutcome(kind=OutcomeKind.REFUSED, code="invalid_request")
        result = await self._provider.terminate(
            lease_id, holder_ref=self._holder_ref, fencing_epoch=self._fencing_epoch
        )
        status = _attr(result, "status")
        if status == "TERMINATED" and _attr(result, "state") == "released":
            return TerminationOutcome(kind=OutcomeKind.TERMINATED, verified=True)
        return _unsuccessful(result)

    async def inventory(self, lease_id: str) -> Inventory:
        result = await self._provider.get_status(lease_id)
        if _attr(result, "status") != "STATUS":
            return Inventory(
                kind=InventoryKind.UNKNOWN,
                code=str(_attr(result, "code") or "inventory_unreadable"),
            )
        holder = _attr(result, "holder_ref")
        holder_ref = holder if isinstance(holder, str) else None
        state = _attr(result, "state")
        if state == "released":
            return Inventory(kind=InventoryKind.ABSENT, holder_ref=holder_ref)
        if state == "active":
            return Inventory(kind=InventoryKind.PRESENT, holder_ref=holder_ref)
        return Inventory(
            kind=InventoryKind.UNKNOWN, holder_ref=holder_ref, code="inventory_unreadable"
        )


class _ByocPort:
    def __init__(self, provider: _ByocProvider, fencing_epoch: int | None = None) -> None:
        self._provider = provider
        self._fencing_epoch = fencing_epoch

    def bound(self, request: TerminationRequest) -> _ByocPort:
        return _ByocPort(self._provider, request.fencing_epoch)

    async def terminate(self, lease_id: str) -> TerminationOutcome:
        result = await self._provider.terminate(lease_id, fencing_epoch=self._fencing_epoch)
        if _attr(result, "status") == "TERMINATED" and _attr(result, "verified") is True:
            return TerminationOutcome(kind=OutcomeKind.TERMINATED, verified=True)
        return _unsuccessful(result)

    async def inventory(self, lease_id: str) -> Inventory:
        result = await self._provider.get_status(lease_id)
        status = _attr(result, "status")
        if status == "STATUS":
            return Inventory(kind=InventoryKind.PRESENT)
        if status == "REFUSED" and _attr(result, "code") == "job_not_found":
            # "Not found" here only means not found in THIS cluster and namespace. It is
            # believed only when the shared lease store, which every scope sees alike, shows the
            # Job's lease released; a live lease means the Job may run somewhere else.
            lease = await self._provider.job_lease_state(lease_id)
            if (lease,) == ("released",):
                return Inventory(kind=InventoryKind.ABSENT)
            return Inventory(kind=InventoryKind.UNKNOWN, code=f"job_lease_{lease}")
        return Inventory(
            kind=InventoryKind.UNKNOWN, code=str(_attr(result, "code") or "inventory_unreadable")
        )


def _unsuccessful(result: object) -> TerminationOutcome:
    status = _attr(result, "status")
    code = _attr(result, "code")
    code = code if isinstance(code, str) else "provider_error"
    if status == "REFUSED":
        return TerminationOutcome(kind=OutcomeKind.REFUSED, code=code)
    if status == "BLOCKED":
        return TerminationOutcome(kind=OutcomeKind.BLOCKED, code=code)
    return TerminationOutcome(kind=OutcomeKind.BLOCKED, code="provider_error")


def adapt_local_nvidia_provider(provider: _LocalProvider) -> ProviderPort:
    """The local port. `terminate_and_verify` binds it to each request's holder and fencing
    epoch (`bound`); unbound it refuses every terminate."""
    return _LocalNvidiaPort(provider)


def adapt_byoc_provider(provider: _ByocProvider) -> ProviderPort:
    """The BYOC port. Bound to a request (by `terminate_and_verify`), it terminates only a Job
    whose lease is at the request's fencing epoch (`stale_epoch` otherwise)."""
    return _ByocPort(provider)


def bind_port(port: ProviderPort, request: TerminationRequest) -> ProviderPort:
    """The port bound to `request` when it can be (a port with `bound`), else the port itself."""
    bound = getattr(port, "bound", None)
    if callable(bound):
        return cast(ProviderPort, bound(request))
    return port
