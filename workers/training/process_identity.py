"""The identity of a local trainer process group, and killing it without ever touching a stranger
(FTF-0802-F1; Sections 18-19, 70.2).

A trainer is named by the host it runs on, that host's boot, its process group id and its group
leader's (pid, start time in clock ticks since boot). A pid alone is never an identity: the kernel
reuses pids, and a reused pid must never count as the trainer nor be signalled. So:

- `read_stat(pid)` parses `/proc/<pid>/stat` (state, process group, start ticks); the command name
  in parentheses may itself contain ")" and spaces, so fields are taken after the LAST ")".
- `members(identity)` lists the live processes of the recorded group: process group equal to the
  recorded one and started no earlier than the recorded leader. When a process now holds the
  leader's pid with OTHER start ticks, the pid (and with it the group id) was reused: the recorded
  group is gone and its "members" are a stranger's, so the answer is empty.
- `signal_members` opens a pidfd for each member, re-reads its stat through the pinned pid and
  signals it through the pidfd only when it still is that member: a process that exited and whose
  pid was reused between the listing and the signal is never hit.
- `kill_group_and_verify`: TERM, a grace, KILL, then the group must be empty (zombies count as
  dead). Anything this module cannot read is "unverified", never "gone".

Linux only (procfs, pidfd_open). On any other platform every answer is unverified, so a lease is
never released on a guess.
"""

from __future__ import annotations

import hashlib
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

__all__ = [
    "ANOTHER_HOST",
    "GONE",
    "UNVERIFIED",
    "ProcStat",
    "TrainerIdentity",
    "current_boot_id",
    "current_host_id",
    "identity_of",
    "kill_group_and_verify",
    "members",
    "read_stat",
]

GONE: Final = "gone"
UNVERIFIED: Final = "unverified"
ANOTHER_HOST: Final = "another_host"
PROC: Final = "/proc"
MACHINE_ID_PATH: Final = "/etc/machine-id"
BOOT_ID_PATH: Final = "/proc/sys/kernel/random/boot_id"
DEFAULT_GRACE_SECONDS: Final = 10.0
POLL_SECONDS: Final = 0.05
_DEAD_STATES: Final = frozenset({"Z", "X", "x"})


@dataclass(frozen=True)
class ProcStat:
    pid: int
    state: str
    pgrp: int
    start_ticks: int


@dataclass(frozen=True)
class TrainerIdentity:
    """Where and which trainer group runs. `host_id` is the sha256 of the host's machine id."""

    host_id: str
    boot_id: str
    pgid: int
    leader_pid: int
    leader_start_ticks: int


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="strict") as handle:
            return handle.read()
    except (OSError, ValueError):
        return None


def current_host_id() -> str | None:
    """sha256 of /etc/machine-id (never the raw id), or None when it cannot be read."""
    raw = _read(MACHINE_ID_PATH)
    if raw is None or not raw.strip():
        return None
    return hashlib.sha256(raw.strip().encode("ascii")).hexdigest()


def current_boot_id() -> str | None:
    raw = _read(BOOT_ID_PATH)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def read_stat(pid: int, *, proc: str = PROC) -> ProcStat | None:
    """The process's state, group and start ticks, or None when it does not exist (or cannot be
    parsed, which is reported by callers as unverified, never as gone)."""
    raw = _read(f"{proc}/{pid}/stat")
    if raw is None:
        return None
    head, sep, tail = raw.rpartition(")")
    if not sep or not head:
        return None
    fields = tail.split()
    # After the command: state(3) ppid(4) pgrp(5) ... starttime(22) -> indices 0, 1, 2 ... 19.
    if len(fields) < 20:
        return None
    try:
        return ProcStat(
            pid=pid, state=fields[0], pgrp=int(fields[2]), start_ticks=int(fields[19])
        )
    except ValueError:
        return None


def identity_of(pid: int, *, proc: str = PROC) -> TrainerIdentity | None:
    """The identity of a freshly started group leader (its own process group), or None."""
    host, boot, stat = current_host_id(), current_boot_id(), read_stat(pid, proc=proc)
    if host is None or boot is None or stat is None or stat.pgrp != pid:
        return None
    return TrainerIdentity(
        host_id=host,
        boot_id=boot,
        pgid=pid,
        leader_pid=pid,
        leader_start_ticks=stat.start_ticks,
    )


def _pids(proc: str) -> list[int] | None:
    try:
        names = os.listdir(proc)
    except OSError:
        return None
    return [int(name) for name in names if name.isdigit()]


def members(identity: TrainerIdentity, *, proc: str = PROC) -> list[ProcStat] | None:
    """The live processes of the recorded group, [] when it is gone, None when unreadable."""
    leader = read_stat(identity.leader_pid, proc=proc)
    if leader is not None and leader.start_ticks != identity.leader_start_ticks:
        return []  # the leader's pid now names another process: the recorded group is gone
    pids = _pids(proc)
    if pids is None:
        return None
    found = []
    for pid in pids:
        stat = read_stat(pid, proc=proc)
        if (
            stat is not None
            and stat.pgrp == identity.pgid
            and stat.start_ticks >= identity.leader_start_ticks
            and stat.state not in _DEAD_STATES
        ):
            found.append(stat)
    return found


def _signal_one(member: ProcStat, sig: int, proc: str) -> None:
    try:
        fd = os.pidfd_open(member.pid)
    except (ProcessLookupError, OSError, AttributeError):
        return  # gone already (or no pidfd: the verify step then decides)
    try:
        # The pidfd pins this pid: re-check it is still the member before signalling.
        again = read_stat(member.pid, proc=proc)
        if again is None or (again.pgrp, again.start_ticks) != (member.pgrp, member.start_ticks):
            return
        signal.pidfd_send_signal(fd, sig)
    except (ProcessLookupError, OSError):
        return
    finally:
        os.close(fd)


def signal_members(identity: TrainerIdentity, sig: int, *, proc: str = PROC) -> bool:
    """Signal every member; False when the group cannot be read."""
    found = members(identity, proc=proc)
    if found is None:
        return False
    for member in found:
        _signal_one(member, sig, proc)
    return True


def kill_group_and_verify(
    identity: TrainerIdentity,
    *,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    proc: str = PROC,
    host_id: Callable[[], str | None] = current_host_id,
    boot_id: Callable[[], str | None] = current_boot_id,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """`gone` once no member of the recorded group is alive, else `unverified`. A group recorded
    on another host is never touched (`another_host`); one recorded in an earlier boot of THIS
    host died with that boot (`gone`)."""
    here = host_id()
    if here is None:
        return UNVERIFIED
    if here != identity.host_id:
        return ANOTHER_HOST
    current = boot_id()
    if current is None:
        return UNVERIFIED
    if current != identity.boot_id:
        return GONE
    for sig, wait in ((signal.SIGTERM, grace_seconds), (signal.SIGKILL, grace_seconds)):
        if not signal_members(identity, sig, proc=proc):
            return UNVERIFIED
        until = monotonic() + wait
        while True:
            left = members(identity, proc=proc)
            if left is None:
                return UNVERIFIED
            if not left:
                return GONE
            if monotonic() >= until:
                break
            sleep(POLL_SECONDS)
    return UNVERIFIED
