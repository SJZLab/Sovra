"""Worker heartbeat and the reaping of leases that stopped beating (FTF-0802; Sections 18-20,
41-43, 70.2).

The packet names `services/workflow-worker/activities/worker_heartbeat.py`; this repository has no
`services/` tree, and the activities that hold compute leases are the training worker's
(`workers/training`), so the module lives next to them (the same refinement FTF-R002 made for
`packages/component_contracts/job_identity.py`).

Beating. A `Heartbeater` beats ONE lease at its fencing epoch for ONE worker. Each beat is a signed
`LeaseHeartbeat` (`packages.component_contracts.lease_heartbeat`) under the per-lease key, with a
sequence number that only grows and a `valid_until` of the server's expiry. The store (FTF-0802's
`compute_lease_heartbeats`) decides with the database's clock; this module only reacts:

- accepted: the lease is confirmed alive until the store's `expires_at`;
- a fencing refusal (the lease is gone, released, at another epoch, beaten by another worker,
  expired, claimed for reaping, or the signature or key is unusable) raises `LeaseLost`: the worker
  must stop its job now, because someone else may already own the resource;
- anything else (the store unreachable, a stale sequence, a message that arrived too late) is a
  missed beat. Misses are tolerated only until the worker's own deadline: the send time of the
  last confirmed beat (or of the grant, `granted_at`) plus the expiry MINUS one interval. Then the
  worker can no longer know it still holds the lease and `LeaseLost("heartbeat_unconfirmed")` is
  raised.

The margin (FTF-0802-F1). The server's expiry counts from when the database RECEIVED the beat,
which is never earlier than when the worker sent it, so the worker's deadline is always at least
one interval before the server's expiry; and the reaper does not claim a lease until a further
grace of one interval past that expiry (0058). The supervisor (`beating`) checks the deadline on
its own clock and runs each beat in a separate thread joined only up to the deadline, so a beat
that hangs (a stalled database) cannot hold the trainer past it: at the deadline the trainer's
whole process group is killed, whatever the beat call is doing. A worker that is itself killed
cannot do any of this; its trainer then dies with it (the parent-death guard,
`adapters/axolotl_adapter/trainer_guard.py`), and the reap's local termination finds whatever is
left through the identity recorded for the lease (`process_identity`) and kills and verifies it
before the lease is released (FTF-0808).

Reaping. `reap_expired` takes the leases the store reports as stopped (expired and unclaimed, or
claimed earlier and still active), claims each unclaimed one (a lease that beats in the meantime
is `not_expired` and left alone: the beat and the claim serialize on one row), and hands each
claimed lease to FTF-0808's verified termination through the `terminate` callable. It never
releases a lease itself, so a lease with an open charge is never dropped silently: an unverified
termination stays `RECONCILIATION_REQUIRED` with its pending charge, and the claimed lease is
re-driven by the next reap. Leases that never beat (`unbeaten`) are only reported: with no beat
there is no signed job identity to terminate under; FTF-0809's orphan sweep owns them.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from packages.component_contracts.lease_heartbeat import (
    LAST_STATES,
    HeartbeatError,
    make_heartbeat,
    sign_heartbeat,
)

__all__ = [
    "RUN_TRAINER_RECORD",
    "BYOC_BEAT_STATES",
    "LAST_STATES",
    "FENCED_CODES",
    "BeatOutcome",
    "HeartbeatPort",
    "HeartbeatRefused",
    "Heartbeater",
    "LeaseBinding",
    "LeaseLost",
    "RUN_HEARTBEAT",
    "ReapEntry",
    "ReapReport",
    "ReaperPort",
    "beating",
    "byoc_beat_state",
    "reap_expired",
]

# A refusal that means "this worker may no longer hold the lease": stop now.
FENCED_CODES: Final = frozenset(
    {
        "lease_not_found",
        "lease_not_active",
        "stale_epoch",
        "worker_mismatch",
        "lease_expired",
        "lease_reaped",
        "bad_signature",
        "key_not_configured",
        "malformed_heartbeat",
        "invalid_heartbeat_settings",
    }
)
# A claim refusal that means "nothing to reap here" (a beat won the race, or someone else holds
# the claim, or the lease is gone or already released).
_LEFT_ALONE: Final = frozenset(
    {"not_expired", "lease_reaped", "lease_not_found", "lease_not_active"}
)
# The BYOC Job states (FTF-0804 `get_status`) in which the submitting worker still beats, and the
# heartbeat state each one reports. A finished Job (succeeded / failed) is not beaten: its lease
# expires and is reaped through verified termination like any other.
BYOC_BEAT_STATES: Final = {
    "pending": "starting",
    "running": "running",
    "succeeding": "finishing",
    "failing": "finishing",
    "terminating": "finishing",
}


class HeartbeatRefused(Exception):
    """A store refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LeaseLost(Exception):
    """The worker no longer holds its lease (or can no longer know that it does): stop the job."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LeaseBinding:
    """The lease a worker beats, exactly as the store recorded it."""

    organization_id: str
    project_id: str
    job_id: str
    lease_id: str
    provider: str
    holder_ref: str
    fencing_epoch: int
    worker_id: str


class HeartbeatPort(Protocol):
    def beat(self, token: str) -> object: ...


@dataclass(frozen=True)
class BeatOutcome:
    status: str  # ACCEPTED | MISSED
    lease_id: str
    seq: int
    code: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ACCEPTED"

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"status": self.status, "lease_id": self.lease_id, "seq": self.seq}
        if self.code is not None:
            out["code"] = self.code
        return out


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Heartbeater:
    def __init__(
        self,
        binding: LeaseBinding,
        lease_key: bytes,
        port: HeartbeatPort,
        *,
        interval_seconds: int,
        expiry_seconds: int,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = _utcnow,
        granted_at: float | None = None,
    ) -> None:
        if type(binding) is not LeaseBinding:
            raise TypeError("binding must be a LeaseBinding")
        if (
            type(interval_seconds) is not int
            or type(expiry_seconds) is not int
            or interval_seconds <= 0
            or expiry_seconds < 2 * interval_seconds
        ):
            raise ValueError("the expiry must be at least twice a positive interval")
        self._binding = binding
        self._key = lease_key
        self._port = port
        self._interval = interval_seconds
        self.interval_seconds = interval_seconds
        self._expiry = expiry_seconds
        self._monotonic = monotonic
        self._wall = wall
        self._seq = 0
        self._sent: float | None = None
        # Holding the lease was confirmed when it was granted (`granted_at`, on this clock; the
        # caller passes the acquire time); the first miss counts from there, never from later.
        now = monotonic()
        self._confirmed = now if granted_at is None else min(granted_at, now)

    def due(self) -> bool:
        """True when the interval has passed since the last beat (or none was sent yet)."""
        return self._sent is None or self._monotonic() - self._sent >= self._interval

    def deadline(self) -> float:
        """The monotonic time after which this worker no longer counts on its lease: the last
        confirmed send (or the grant) plus the expiry, minus one interval of margin."""
        return self._confirmed + self._expiry - self._interval

    def beat(self, state: str) -> BeatOutcome:
        """One signed beat. Raises `LeaseLost` when the worker must stop."""
        now = self._monotonic()
        if now >= self.deadline():
            raise LeaseLost("heartbeat_unconfirmed")
        sent_at = self._wall()
        # Strictly increasing, also across processes beating the same lease in turn.
        seq = max(self._seq + 1, int(sent_at.timestamp() * 1_000_000))
        self._seq, self._sent = seq, now
        b = self._binding
        try:
            message = make_heartbeat(
                organization_id=b.organization_id,
                project_id=b.project_id,
                job_id=b.job_id,
                lease_id=b.lease_id,
                provider=b.provider,
                holder_ref=b.holder_ref,
                fencing_epoch=b.fencing_epoch,
                worker_id=b.worker_id,
                seq=seq,
                last_state=state,
                sent_at=sent_at,
                valid_until=sent_at + timedelta(seconds=self._expiry),
            )
            token = sign_heartbeat(message, self._key)
        except HeartbeatError as refused:
            raise LeaseLost(refused.code) from None
        try:
            self._port.beat(token)
        except HeartbeatRefused as refused:
            if refused.code in FENCED_CODES:
                raise LeaseLost(refused.code) from None
            return self._missed(now, seq, refused.code)
        except Exception:  # noqa: BLE001 -- an unreachable store is a missed beat, never a success
            return self._missed(now, seq, "store_unavailable")
        self._confirmed = now
        return BeatOutcome(status="ACCEPTED", lease_id=b.lease_id, seq=seq)

    def _missed(self, now: float, seq: int, code: str) -> BeatOutcome:
        # `beat` refused to send at or past the deadline, so a miss is always before it; the next
        # beat at the deadline raises `LeaseLost("heartbeat_unconfirmed")`.
        return BeatOutcome(status="MISSED", lease_id=self._binding.lease_id, seq=seq, code=code)


# The supervisor's wait loop (workers/training/adapters/axolotl_adapter/supervisor.py `_run_child`)
# beats through this: (beat, period seconds, deadline). Unset, the supervisor waits as before.
RUN_HEARTBEAT: ContextVar[tuple[Callable[[], bool], float, Callable[[], float]] | None] = (
    ContextVar("axolotl_run_heartbeat", default=None)
)
# ... and records the trainer group's identity for the lease through this BEFORE the trainer may
# start (a call that raises means no trainer). Unset: no lease, nothing to record.
RUN_TRAINER_RECORD: ContextVar[Callable[[Any], None] | None] = ContextVar(
    "axolotl_run_trainer_record", default=None
)


@contextmanager
def beating(
    heartbeater: Heartbeater,
    state: str = "running",
    *,
    record_trainer: Callable[[Any], None] | None = None,
) -> Iterator[None]:
    """Beat `heartbeater` on its interval while a supervised trainer runs inside this block. The
    supervisor calls `beat()` each period, in its own thread joined at most up to `deadline()`;
    False (the lease is lost: fenced, expired, reaped or unconfirmed), or a beat still running at
    the deadline, makes it kill the trainer's whole process group and end the run failed
    `lease_lost`. A missed beat is True (keep running) until the deadline. `record_trainer` (the
    lease's trainer store) receives the trainer group's `TrainerIdentity` before the trainer may
    start."""

    def beat() -> bool:
        try:
            heartbeater.beat(state)
        except LeaseLost:
            return False
        return True

    token = RUN_HEARTBEAT.set((beat, float(heartbeater.interval_seconds), heartbeater.deadline))
    recorded = RUN_TRAINER_RECORD.set(record_trainer)
    try:
        yield
    finally:
        RUN_TRAINER_RECORD.reset(recorded)
        RUN_HEARTBEAT.reset(token)


def byoc_beat_state(job_state: object) -> str | None:
    """The heartbeat state for a verified BYOC Job state, or None (finished or unknown: no beat)."""
    return BYOC_BEAT_STATES.get(job_state) if isinstance(job_state, str) else None


# --- reaping --------------------------------------------------------------------------------


class _Stopped(Protocol):
    @property
    def lease_id(self) -> str: ...

    @property
    def project_id(self) -> str: ...

    @property
    def claimed(self) -> bool: ...


class ReaperPort(Protocol):
    def expired(self, provider: str) -> Sequence[_Stopped]: ...

    def unbeaten(self, provider: str) -> Sequence[str]: ...

    def claim(self, lease_id: uuid.UUID, provider: str) -> _Stopped: ...


class _Terminated(Protocol):
    @property
    def status(self) -> str: ...

    @property
    def code(self) -> str: ...

    def to_dict(self) -> dict[str, object]: ...


@dataclass(frozen=True)
class ReapEntry:
    lease_id: str
    status: str  # LEFT_ALONE, or the verified termination's own status
    code: str | None = None
    termination: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"lease_id": self.lease_id, "status": self.status}
        if self.code is not None:
            out["code"] = self.code
        if self.termination is not None:
            out["termination"] = self.termination
        return out


@dataclass(frozen=True)
class ReapReport:
    provider: str
    entries: tuple[ReapEntry, ...] = ()
    unbeaten: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        """Every claimed lease was verified gone (CLEARED); nothing is left unresolved."""
        return all(e.status in ("CLEARED", "LEFT_ALONE") for e in self.entries)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "REAPED" if self.ok else "RECONCILIATION_REQUIRED",
            "provider": self.provider,
            "entries": [e.to_dict() for e in self.entries],
            "unbeaten": list(self.unbeaten),
        }


def reap_expired(
    port: ReaperPort,
    provider: str,
    terminate: Callable[[Any], _Terminated],
    *,
    project_id: str | None = None,
) -> ReapReport:
    """Claim and terminate (through FTF-0808) every lease of `provider` that stopped beating.
    With `project_id`, a lease of another project is not claimed (a reaper bound to one project's
    cluster scope must not take another project's lease it cannot terminate)."""
    entries: list[ReapEntry] = []
    for stopped in port.expired(provider):
        if project_id is not None and stopped.project_id != project_id:
            continue
        target = stopped
        if not stopped.claimed:
            try:
                target = port.claim(uuid.UUID(stopped.lease_id), provider)
            except HeartbeatRefused as refused:
                if refused.code not in _LEFT_ALONE:
                    raise
                entries.append(
                    ReapEntry(lease_id=stopped.lease_id, status="LEFT_ALONE", code=refused.code)
                )
                continue
        result = terminate(target)
        entries.append(
            ReapEntry(
                lease_id=stopped.lease_id,
                status=result.status,
                code=result.code,
                termination=result.to_dict(),
            )
        )
    return ReapReport(
        provider=provider, entries=tuple(entries), unbeaten=tuple(port.unbeaten(provider))
    )
