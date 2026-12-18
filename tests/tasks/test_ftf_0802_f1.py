# ruff: noqa: E501
"""FTF-0802-F1 task proof: the local trainer is killed and verified gone before its lease is
released (no database; real processes; a simulated GPU).

Parts (each check bound to the returned finding it proves):
P  `workers.training.process_identity`: /proc stat parsing, the recorded group's members, a
   reused pid never counted or signalled, kill (TERM, grace, KILL) and verify on real process
   groups, another host / earlier boot / unreadable answers (B1 condition v);
G  the parent-death guard `workers/training/adapters/axolotl_adapter/trainer_guard.py` and the
   supervisor (`supervisor._run_child`): the trainer runs only under the guard (iii), only after
   its identity was recorded (iv), dies with its supervisor (b), and the lease deadline and a
   hung beat stop it (c, A4);
L  `LocalNvidiaProvider.terminate_now`: kill and verify, then release, with every unverifiable
   case BLOCKED and the lease kept (a, i, ii) and the release bound to holder and epoch (B3);
V  `workers.training.verified_termination`: the request's fencing epoch, ports bound per request;
C  the CLI (`workers.training.__main__`): `--holder-ref` / `--fencing-epoch`, the trainer facts.

Simulated GPU per CLAUDE.md "GPU evidence until release": nvidia-smi answers are scripted; the
real-GPU command is in the PR body (gpu-owed). Production code never fakes a GPU.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as cli  # noqa: E402
import workers.training.adapters.axolotl_adapter.supervisor as sup  # noqa: E402
import workers.training.local_nvidia_provider as lnp  # noqa: E402
import workers.training.process_identity as pi  # noqa: E402
import workers.training.verified_termination as vt  # noqa: E402
import workers.training.worker_heartbeat as wh  # noqa: E402
from workers.training.nvidia_environment_validation import CommandResult  # noqa: E402

CID = "FTF-0802-F1"
FAILURES: list[str] = []
CHECKS = [0]
GUARD = ROOT / "workers/training/adapters/axolotl_adapter/trainer_guard.py"  # trainer_guard
LEASE = "e5555555-5555-4555-8555-55555555555e"
ORG = "a1111111-1111-4111-8111-11111111111a"
DEVICE = "GPU-0f0f0f0f-1111-2222-3333-444444444444"
OTHER_DEVICE = "GPU-9a9a9a9a-1111-2222-3333-444444444444"
HOST = "a" * 64
BOOT = "01234567-89ab-cdef-0123-456789abcdef"
FAKE_PID = 4_194_400  # above Linux's pid_max: never a real process


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


def alive(pid: int) -> bool:
    stat = pi.read_stat(pid)
    return stat is not None and stat.state not in ("Z", "X", "x")


def wait_until(predicate: Any, seconds: float) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def stat_line(pid: int, comm: str, state: str, pgrp: int, ticks: int) -> str:
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime
    # cutime cstime priority nice num_threads itrealvalue starttime ...
    rest = [state, "1", str(pgrp), str(pgrp), "0", "-1", "0"] + ["0"] * 12 + [str(ticks), "0"]
    return f"{pid} ({comm}) " + " ".join(rest) + "\n"


def fake_proc(entries: dict[int, str]) -> str:
    root = Path(tempfile.mkdtemp(prefix="ftf0802f1-proc-"))
    for pid, line in entries.items():
        (root / str(pid)).mkdir()
        (root / str(pid) / "stat").write_text(line)
    (root / "self").mkdir()
    return str(root)


def group(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(["sh", "-c", script], start_new_session=True)  # noqa: S603


def ident(**over: Any) -> pi.TrainerIdentity:
    values: dict[str, Any] = {
        "host_id": HOST,
        "boot_id": BOOT,
        "pgid": FAKE_PID,
        "leader_pid": FAKE_PID,
        "leader_start_ticks": 100,
    }
    values.update(over)
    return pi.TrainerIdentity(**values)


# ---------------------------------------------------------------------------------------------
# P: process identity
# ---------------------------------------------------------------------------------------------


def part_p() -> None:
    proc = fake_proc(
        {
            11: stat_line(11, "py) (x", "S", 11, 500),
            12: "12 (short) S 1 12\n",
            13: stat_line(13, "x", "S", 13, 500).replace(" 500 ", " notint "),
            14: "garbage without parens",
        }
    )
    got = pi.read_stat(11, proc=proc)
    check(
        "P1",
        "read_stat takes fields after the LAST ')' (a command name may hold ') (')",
        got == pi.ProcStat(pid=11, state="S", pgrp=11, start_ticks=500),
    )
    check(
        "P1",
        "a short, non-numeric, unparenthesised or missing stat reads as None (never as gone)",
        [pi.read_stat(p, proc=proc) for p in (12, 13, 14, 99)] == [None] * 4,
    )

    leader, member, early, other, zombie = 100, 101, 102, 103, 104
    entries = {
        leader: stat_line(leader, "guard", "S", leader, 1000),
        member: stat_line(member, "trainer", "R", leader, 1005),
        early: stat_line(early, "old", "S", leader, 999),
        other: stat_line(other, "stranger", "S", 7, 2000),
        zombie: stat_line(zombie, "dead", "Z", leader, 1010),
    }
    proc = fake_proc(entries)
    recorded = ident(pgid=leader, leader_pid=leader, leader_start_ticks=1000)
    found = pi.members(recorded, proc=proc)
    check(
        "P2",
        "members: the recorded group, started no earlier than its leader, not zombies",
        found is not None and sorted(m.pid for m in found) == [leader, member],
    )
    reused = dict(entries)
    reused[leader] = stat_line(leader, "stranger", "S", leader, 5000)
    check(
        "P2",
        "a leader pid now holding OTHER start ticks: the recorded group is gone (a reused pid is never the trainer)",
        pi.members(recorded, proc=fake_proc(reused)) == [],
    )
    check(
        "P2",
        "an unreadable /proc is None (unverified), not []",
        pi.members(recorded, proc="/nonexistent-proc") is None,
    )

    # real process groups
    p = group("sleep 60 & sleep 60")
    time.sleep(0.2)
    real = pi.identity_of(p.pid)
    check(
        "P3",
        "identity_of a fresh group leader: this host, this boot, pgid = leader pid, its start ticks",
        real is not None
        and real.host_id == pi.current_host_id()
        and real.boot_id == pi.current_boot_id()
        and real.pgid == real.leader_pid == p.pid
        and real.leader_start_ticks == pi.read_stat(p.pid).start_ticks,  # type: ignore[union-attr]
    )
    child = subprocess.Popen(["sleep", "60"])  # noqa: S603  # not a group leader
    check(
        "P3",
        "a process that is not its own group leader has no trainer identity",
        pi.identity_of(child.pid) is None,
    )
    child.kill()
    child.wait()
    members = pi.members(real) if real else None
    kids = [m.pid for m in members or [] if m.pid != p.pid]
    check(
        "P3",
        "the live group lists its leader and its children",
        bool(members) and len(kids) >= 1 and p.pid in [m.pid for m in members or []],
    )

    stranger_ticks = real.leader_start_ticks + 1 if real else 0
    verdict = pi.kill_group_and_verify(
        pi.TrainerIdentity(real.host_id, real.boot_id, real.pgid, real.leader_pid, stranger_ticks)
        if real
        else ident(),
        grace_seconds=0.3,
    )
    check(
        "P4",
        "an identity whose start ticks do not match the live leader is GONE without signalling anyone",
        verdict == pi.GONE and alive(p.pid) and all(alive(k) for k in kids),
    )
    other_host = pi.kill_group_and_verify(
        pi.TrainerIdentity(
            "b" * 64, real.boot_id, real.pgid, real.leader_pid, real.leader_start_ticks
        )
        if real
        else ident(),
        grace_seconds=0.3,
    )
    check(
        "P4",
        "a group recorded on another host is ANOTHER_HOST and is never touched",
        other_host == pi.ANOTHER_HOST and alive(p.pid),
    )
    old_boot = pi.kill_group_and_verify(
        pi.TrainerIdentity(
            real.host_id, "f" * 8 + BOOT[8:], real.pgid, real.leader_pid, real.leader_start_ticks
        )
        if real
        else ident(),
        grace_seconds=0.3,
    )
    check(
        "P4",
        "a group recorded in an earlier boot of this host died with it (GONE), and nothing is signalled",
        old_boot == pi.GONE and alive(p.pid),
    )
    check(
        "P4",
        "an unreadable host id or boot id is UNVERIFIED",
        pi.kill_group_and_verify(real or ident(), host_id=lambda: None) == pi.UNVERIFIED
        and pi.kill_group_and_verify(real or ident(), boot_id=lambda: None) == pi.UNVERIFIED,
    )
    started = time.monotonic()
    gone = pi.kill_group_and_verify(real, grace_seconds=5.0) if real else None
    p.wait(timeout=5)
    check(
        "P5",
        f"kill and verify a real group: GONE, leader and child dead ({time.monotonic() - started:.1f}s)",
        gone == pi.GONE and not alive(p.pid) and not any(alive(k) for k in kids),
    )
    stubborn = group("trap '' TERM; sleep 60 & trap '' TERM; wait")
    time.sleep(0.3)
    sid = pi.identity_of(stubborn.pid)
    started = time.monotonic()
    gone = pi.kill_group_and_verify(sid, grace_seconds=0.4) if sid else None
    took = time.monotonic() - started
    stubborn.wait(timeout=5)
    check(
        "P5",
        f"a group that ignores TERM is KILLed after the grace and verified GONE ({took:.1f}s)",
        gone == pi.GONE and 0.35 <= took < 3,
    )
    stuck = fake_proc({FAKE_PID: stat_line(FAKE_PID, "ghost", "S", FAKE_PID, 100)})
    verdict = pi.kill_group_and_verify(
        ident(host_id=pi.current_host_id(), boot_id=pi.current_boot_id()),
        proc=stuck,
        grace_seconds=0.1,
    )
    check(
        "P6",
        "a member that never goes away (TERM and KILL both fail) is UNVERIFIED, never GONE",
        verdict == pi.UNVERIFIED,
    )
    verdict = pi.kill_group_and_verify(
        ident(host_id=pi.current_host_id(), boot_id=pi.current_boot_id()),
        proc="/nonexistent-proc",
        grace_seconds=0.1,
    )
    check("P6", "an unreadable /proc is UNVERIFIED", verdict == pi.UNVERIFIED)
    check(
        "P6",
        "the host id is a sha256 of the machine id, never the raw id",
        (pi.current_host_id() or "").isalnum() and len(pi.current_host_id() or "") == 64,
    )


# ---------------------------------------------------------------------------------------------
# G: the guard and the supervisor
# ---------------------------------------------------------------------------------------------


def run_child(
    argv: list[str], seconds: float, hook: Any = None, record: Any = None
) -> tuple[Any, float, Path]:
    work = Path(tempfile.mkdtemp(prefix="ftf0802f1-run-"))
    token = wh.RUN_HEARTBEAT.set(hook)
    recorded = wh.RUN_TRAINER_RECORD.set(record)
    started = time.monotonic()
    try:
        result: Any = sup._run_child(
            argv,
            environment={"PATH": os.environ.get("PATH", "")},
            cwd=work,
            log_path=work / "log",
            seconds=seconds,
        )
    except sup.AxolotlRunError as exc:
        result = exc
    finally:
        wh.RUN_TRAINER_RECORD.reset(recorded)
        wh.RUN_HEARTBEAT.reset(token)
    return result, time.monotonic() - started, work


def code(result: Any) -> str | None:
    return result.code if isinstance(result, sup.AxolotlRunError) else None


def no_identity(pid: int) -> pi.TrainerIdentity | None:
    return None


def part_g() -> None:
    marker = Path(tempfile.mkdtemp(prefix="ftf0802f1-m-")) / "ran"
    seen: list[Any] = []

    def record(identity: Any) -> None:
        seen.append((identity, marker.exists(), pi.identity_of(identity.leader_pid)))

    result, _, _ = run_child(["sh", "-c", f"touch {marker}; exit 4"], 30.0, record=record)
    identity, ran_before, live = seen[0] if seen else (None, None, None)
    check(
        "G1",
        "under a lease the trainer group's identity is recorded BEFORE the trainer runs (iv)",
        len(seen) == 1 and ran_before is False and marker.exists() and result == result,
    )
    check(
        "G1",
        "...the recorded identity is the guard's live group (this host, this boot, pgid = leader)",
        identity is not None
        and live == identity
        and identity.pgid == identity.leader_pid
        and identity.host_id == pi.current_host_id(),
    )
    check(
        "G1",
        "the trainer's exit code passes through the guard",
        isinstance(result, tuple) and result[0] == 4,
    )

    marker.unlink(missing_ok=True)

    def refuse(identity: Any) -> None:
        raise wh.HeartbeatRefused("stale_epoch")

    result, took, _ = run_child(["sh", "-c", f"touch {marker}; sleep 30"], 30.0, record=refuse)
    time.sleep(0.3)
    check(
        "G2",
        f"a failed record means NO trainer: trainer_identity_unrecorded, the trainer never ran ({took:.1f}s)",
        code(result) == "trainer_identity_unrecorded" and not marker.exists() and took < 10,
    )
    real_identity_of = sup.identity_of
    sup.identity_of = no_identity  # type: ignore[assignment]
    try:
        result, _, _ = run_child(["sh", "-c", f"touch {marker}"], 30.0, record=record)
    finally:
        sup.identity_of = real_identity_of
    check(
        "G2",
        "an unreadable identity is trainer_identity_unrecorded and the trainer never runs",
        code(result) == "trainer_identity_unrecorded" and not marker.exists(),
    )

    fake_guard = Path(tempfile.mkdtemp(prefix="ftf0802f1-g-")) / "noguard.py"
    fake_guard.write_text("import os, sys\nos.write(int(sys.argv[1]), b'noguard')\nsys.exit(70)\n")
    real_guard = sup.TRAINER_GUARD
    sup.TRAINER_GUARD = fake_guard  # type: ignore[misc]
    try:
        result, _, _ = run_child(["sh", "-c", f"touch {marker}"], 30.0)
    finally:
        sup.TRAINER_GUARD = real_guard  # type: ignore[misc]
    check(
        "G3",
        "a guard that cannot set the parent-death signal: trainer_guard_unavailable, never run unguarded (iii)",
        code(result) == "trainer_guard_unavailable" and not marker.exists(),
    )
    silent = fake_guard.with_name("silent.py")
    silent.write_text("import time\ntime.sleep(30)\n")
    sup.TRAINER_GUARD = silent  # type: ignore[misc]
    ready = sup.GUARD_READY_SECONDS
    sup.GUARD_READY_SECONDS = 0.5  # type: ignore[misc]
    try:
        result, took, _ = run_child(["sh", "-c", f"touch {marker}"], 30.0)
    finally:
        sup.TRAINER_GUARD = real_guard  # type: ignore[misc]
        sup.GUARD_READY_SECONDS = ready  # type: ignore[misc]
    check(
        "G3",
        f"a guard that never reports ready is unavailable within the bound ({took:.1f}s)",
        code(result) == "trainer_guard_unavailable" and took < 5 and not marker.exists(),
    )
    check(
        "G3",
        "the declared run codes include both new refusals",
        {"trainer_guard_unavailable", "trainer_identity_unrecorded"}
        <= set(sup.AXOLOTL_RUN_ERROR_CODES),
    )
    usage = subprocess.run([sys.executable, "-I", str(GUARD), "x"], check=False)  # noqa: S603
    check(
        "G3",
        "the guard refuses malformed arguments (exit 64) and runs nothing",
        usage.returncode == 64,
    )

    result, _, _ = run_child(["sh", "-c", "kill -TERM $$"], 30.0)
    check(
        "G4",
        "a trainer killed by a signal is still seen as a signal death through the guard",
        isinstance(result, tuple) and result[0] == -signal.SIGTERM,
    )

    # the trainer dies with its supervisor (b): a worker process running _run_child is SIGKILLed
    tmp = Path(tempfile.mkdtemp(prefix="ftf0802f1-w-"))
    worker = tmp / "worker.py"
    worker.write_text(
        textwrap.dedent(
            f"""
            import os, sys
            from pathlib import Path
            sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / "apps" / "api")!r})
            import workers.training.adapters.axolotl_adapter.supervisor as sup
            work = Path({str(tmp)!r})
            sup._run_child(
                ["sh", "-c", "sleep 600 & echo $! > {tmp}/grand; echo $$ > {tmp}/trainer; wait"],
                environment={{"PATH": os.environ["PATH"]}}, cwd=work, log_path=work / "log",
                seconds=900,
            )
            """
        )
    )
    proc = subprocess.Popen([sys.executable, str(worker)])  # noqa: S603
    up = wait_until(lambda: (tmp / "grand").exists() and (tmp / "trainer").exists(), 20)
    trainer = int((tmp / "trainer").read_text()) if up else -1
    grand = int((tmp / "grand").read_text()) if up else -1
    both_alive = up and alive(trainer) and alive(grand)
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    died = wait_until(lambda: not alive(trainer) and not alive(grand), sup.GUARD_GRACE_SECONDS + 5)
    check(
        "G5",
        "SIGKILL of the supervising worker: the trainer AND its child die with it (parent-death guard)",
        both_alive and died,
    )

    # the lease deadline and a hung beat (c, A4)
    def hang() -> bool:
        time.sleep(30)
        return True

    pid_file = tmp / "deadline-grand"
    deadline = time.monotonic() + 0.8
    result, took, _ = run_child(
        ["sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"], 60.0, (hang, 0.2, lambda: deadline)
    )
    grand = int(pid_file.read_text()) if pid_file.exists() else -1
    check(
        "G6",
        f"a beat that hangs past the lease deadline: lease_lost at the deadline, not after the beat ({took:.1f}s)",
        code(result) == "lease_lost" and 0.7 <= took < 3,
    )
    check(
        "G6",
        "...and the whole group is killed",
        grand > 0 and wait_until(lambda: not alive(grand), 3),
    )
    beats: list[float] = []

    def ok() -> bool:
        beats.append(time.monotonic())
        return True

    deadline = time.monotonic() + 0.6
    result, took, _ = run_child(["sh", "-c", "sleep 30"], 60.0, (ok, 10.0, lambda: deadline))
    check(
        "G6",
        "the wait never sleeps past the lease deadline even with a long beat period; it beats "
        f"early (half a period before the deadline) and, the deadline unmoved, stops at it ({took:.1f}s)",
        code(result) == "lease_lost" and 0.5 <= took < 3 and len(beats) == 1,
    )
    beats.clear()
    result, took, _ = run_child(
        ["sh", "-c", "sleep 30"], 60.0, (ok, 0.2, lambda: time.monotonic() - 1)
    )
    check(
        "G6",
        "a deadline already passed stops the trainer at once, without beating",
        code(result) == "lease_lost" and took < 3 and beats == [],
    )
    moving = [time.monotonic() + 0.5]

    def extend() -> bool:
        moving[0] = time.monotonic() + 0.5
        return True

    result, took, _ = run_child(
        ["sh", "-c", "sleep 1.2; exit 0"], 60.0, (extend, 0.2, lambda: moving[0])
    )
    check(
        "G6",
        "accepted beats move the deadline: the trainer runs to its exit",
        isinstance(result, tuple) and result[0] == 0,
    )
    tight = [time.monotonic() + 0.3]
    tight_beats: list[float] = []

    def at_twice_interval() -> bool:
        # expiry = 2 x interval: each accepted beat gives a deadline exactly one period away
        tight_beats.append(time.monotonic())
        tight[0] = time.monotonic() + 0.3
        return True

    result, took, _ = run_child(
        ["sh", "-c", "sleep 1.5; exit 0"], 60.0, (at_twice_interval, 0.3, lambda: tight[0])
    )
    check(
        "G6",
        "the smallest setting (expiry = 2 x interval: the deadline one period after a beat) still "
        f"runs to its exit: the beat comes half a period early ({len(tight_beats)} beats)",
        isinstance(result, tuple) and result[0] == 0 and len(tight_beats) >= 4,
    )
    missed: list[float] = []

    def miss() -> bool:
        missed.append(time.monotonic())
        return True  # a MISSED beat: the deadline does not move

    fixed = time.monotonic() + 1.0
    result, took, _ = run_child(["sh", "-c", "sleep 30"], 60.0, (miss, 0.4, lambda: fixed))
    gaps = [b - a for a, b in zip(missed, missed[1:], strict=False)]
    check(
        "G6",
        f"after a missed beat the retry is paced (no tighter than a quarter period) until the deadline ({len(missed)} beats)",
        code(result) == "lease_lost" and 1 <= len(missed) <= 6 and all(g >= 0.09 for g in gaps),
    )


# ---------------------------------------------------------------------------------------------
# L: the local terminate
# ---------------------------------------------------------------------------------------------


class Host:
    def __init__(self, gpus: Any = (DEVICE,), apps: Any = ()) -> None:
        self.gpus, self.apps = gpus, apps
        self.calls: list[tuple[str, ...]] = []

    def _answer(self, value: Any) -> CommandResult:
        if value is None:
            return CommandResult(1, "", "nvidia-smi failed")
        if callable(value):
            value = value()
        if isinstance(value, str):
            return CommandResult(0, value, "")
        return CommandResult(0, "".join(f"{v}\n" for v in value), "")

    def run(self, argv: Any, timeout: float) -> CommandResult:
        self.calls.append(tuple(argv))
        if tuple(argv) == ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"):
            return self._answer(self.gpus)
        if tuple(argv) == (
            "nvidia-smi",
            "--query-compute-apps=gpu_uuid,pid",
            "--format=csv,noheader",
        ):
            return self._answer(self.apps)
        return CommandResult(None, "", "unexpected")


class Store:
    def __init__(self, state: str = "active", holder: str = "holder-1", epoch: int = 7) -> None:
        self.state, self.holder, self.epoch = state, holder, epoch
        self.released: list[tuple[uuid.UUID, str, int]] = []

    def row(self) -> lnp.LeaseRow:
        return lnp.LeaseRow(
            lease_id=LEASE,
            holder_ref=self.holder,
            state=self.state,
            device_index=0,
            device_uuid=DEVICE,
            device_name="sim",
            device_memory_total_bytes=1,
            min_vram_bytes=1,
            fencing_epoch=self.epoch,
            acquired_at="2026-12-02T00:00:00+00:00",
            released_at=None if self.state == "active" else "2026-12-02T00:01:00+00:00",
        )

    def get(self, lease_id: uuid.UUID) -> lnp.LeaseRow:
        return self.row()

    def release(self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int) -> Any:
        self.released.append((lease_id, holder_ref, fencing_epoch))
        already = self.state == "released"
        self.state = "released"
        return self.row(), already


class Facts:
    def __init__(self, trainers: Any = (), due: Any = True) -> None:
        self._trainers, self._due = trainers, due
        self.calls: list[tuple[str, uuid.UUID]] = []

    def trainers(self, lease_id: uuid.UUID) -> list[Any]:
        self.calls.append(("trainers", lease_id))
        if isinstance(self._trainers, BaseException):
            raise self._trainers
        return list(self._trainers)

    def reap_due(self, lease_id: uuid.UUID) -> bool:
        self.calls.append(("due", lease_id))
        if isinstance(self._due, BaseException):
            raise self._due
        return self._due


def provider(store: Store, host: Host, facts: Any, kill: Any = None) -> lnp.LocalNvidiaProvider:
    return lnp.LocalNvidiaProvider(
        approved_paths=lnp.ApprovedLocalPaths(()),
        work_dir="",
        min_free_storage_bytes=1,
        object_store=None,
        host=host,  # type: ignore[arg-type]
        lease_store=store,  # type: ignore[arg-type]
        termination_facts=facts,
        kill_and_verify=kill or (lambda identity: pi.GONE),
    )


def term(p: lnp.LocalNvidiaProvider, holder: str = "holder-1", epoch: int = 7) -> Any:
    return p.terminate_now(LEASE, holder_ref=holder, fencing_epoch=epoch)


def outcome(result: Any) -> tuple[str, str | None]:
    return result.status, getattr(result, "code", None)


def part_l() -> None:
    trainer = ident()
    cases = [
        (
            "no trainer facts configured",
            Store(),
            Host(),
            None,
            None,
            ("BLOCKED", "trainer_store_not_configured"),
        ),
        (
            "nvidia-smi unreadable",
            Store(),
            Host(gpus=None),
            Facts([trainer]),
            None,
            ("BLOCKED", "gpu_probe_unreadable"),
        ),
        (
            "the device is not on this host (i)",
            Store(),
            Host(gpus=[OTHER_DEVICE]),
            Facts([trainer]),
            None,
            ("BLOCKED", "lease_on_another_host"),
        ),
        (
            "an empty GPU list is not 'empty': another host",
            Store(),
            Host(gpus=[]),
            Facts(),
            None,
            ("BLOCKED", "lease_on_another_host"),
        ),
        (
            "the trainer cannot be verified gone",
            Store(),
            Host(),
            Facts([trainer]),
            lambda i: pi.UNVERIFIED,
            ("BLOCKED", "trainer_unverified"),
        ),
        (
            "the trainer was recorded on another host",
            Store(),
            Host(),
            Facts([trainer]),
            lambda i: pi.ANOTHER_HOST,
            ("BLOCKED", "lease_on_another_host"),
        ),
        (
            "no trainer and not past expiry + grace (ii)",
            Store(),
            Host(),
            Facts([], due=False),
            None,
            ("BLOCKED", "lease_not_expired"),
        ),
        (
            "reap_due answering anything but True",
            Store(),
            Host(),
            Facts([], due=1),
            None,
            ("BLOCKED", "lease_not_expired"),
        ),
        (
            "unreadable trainer facts",
            Store(),
            Host(),
            Facts(RuntimeError("db")),
            None,
            ("BLOCKED", "trainer_store_unavailable"),
        ),
        (
            "unreadable reap-due",
            Store(),
            Host(),
            Facts([], due=RuntimeError("db")),
            None,
            ("BLOCKED", "trainer_store_unavailable"),
        ),
        (
            "a compute process still on the device",
            Store(),
            Host(apps=[f"{DEVICE}, 4242"]),
            Facts([trainer]),
            None,
            ("BLOCKED", "device_still_in_use"),
        ),
        (
            "compute-apps unreadable",
            Store(),
            Host(apps=None),
            Facts([trainer]),
            None,
            ("BLOCKED", "gpu_probe_unreadable"),
        ),
        (
            "compute-apps malformed",
            Store(),
            Host(apps="garbage-without-comma\n"),
            Facts([trainer]),
            None,
            ("BLOCKED", "gpu_probe_unreadable"),
        ),
    ]
    for label, store, host, facts, kill, expected in cases:
        result = term(provider(store, host, facts, kill))
        check(
            "L1",
            f"{label}: {expected[1]}, the lease is NOT released",
            outcome(result) == expected and store.released == [] and store.state == "active",
        )
    blocked = term(provider(Store(), Host(), None))
    check(
        "L1",
        "a BLOCKED terminate is typed, with its operation and a fixed detail",
        isinstance(blocked, lnp.TerminationBlocked)
        and blocked.to_dict()
        == {
            "provider": "local_nvidia",
            "status": "BLOCKED",
            "operation": "terminate",
            "code": "trainer_store_not_configured",
            "detail": blocked.detail,
        }
        and set(lnp.TERMINATION_BLOCKED_CODES) >= {c[5][1] for c in cases},
    )

    order: list[str] = []
    store = Store()
    host = Host(apps=lambda: "".join(f"{DEVICE}, 99\n" for _ in order if not order))

    def kill_in_order(identity: Any) -> str:
        order.append("kill")
        return pi.GONE

    def release(lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int) -> Any:
        order.append("release")
        return Store.release(store, lease_id, holder_ref=holder_ref, fencing_epoch=fencing_epoch)

    store.release = release  # type: ignore[method-assign]
    facts = Facts([trainer, ident(leader_pid=FAKE_PID + 1, pgid=FAKE_PID + 1)])
    result = term(provider(store, host, facts, kill_in_order))
    check(
        "L2",
        "every recorded trainer is killed and verified, the device probed empty, THEN released (in that order)",
        outcome(result) == ("TERMINATED", None)
        and result.state == "released"
        and order == ["kill", "kill", "release"]
        and store.released == [(uuid.UUID(LEASE), "holder-1", 7)],
    )
    check(
        "L2",
        "...the probes asked this host's nvidia-smi for its GPUs, then for the device's compute apps",
        [c[1] for c in host.calls] == ["--query-gpu=uuid", "--query-compute-apps=gpu_uuid,pid"],
    )
    store = Store()
    result = term(provider(store, Host(apps=[f"{OTHER_DEVICE}, 7"]), Facts([], due=True)))
    check(
        "L2",
        "no trainer recorded, past expiry + grace, and only another device busy: released",
        outcome(result) == ("TERMINATED", None) and len(store.released) == 1,
    )
    bad_args: list[tuple[str, dict[str, Any], str]] = [
        ("another holder", {"holder": "holder-2"}, "lease_holder_mismatch"),
        ("a stale epoch", {"epoch": 6}, "stale_epoch"),
        ("an epoch of 0", {"epoch": 0}, "invalid_request"),
        ("a bool epoch", {"epoch": True}, "invalid_request"),
        ("an empty holder", {"holder": ""}, "invalid_request"),
    ]
    for label, kwargs, want_code in bad_args:
        store = Store()
        facts = Facts([trainer])
        killed: list[Any] = []
        result = term(
            provider(store, Host(), facts, lambda i, k=killed: k.append(i) or pi.GONE), **kwargs
        )
        check(
            "L3",
            f"{label}: REFUSED {want_code}, nothing killed, probed or released (B3)",
            outcome(result) == ("REFUSED", want_code)
            and killed == []
            and facts.calls == []
            and store.released == [],
        )
    store = Store(state="released")
    facts = Facts([trainer])
    result = term(provider(store, Host(gpus=None), facts))
    check(
        "L3",
        "a lease already released is a replay: no kill, no probe, already_released",
        outcome(result) == ("TERMINATED", None)
        and result.already_released is True
        and facts.calls == [],
    )
    result = provider(Store(), Host(), Facts()).terminate_now(
        "not-a-uuid", holder_ref="h", fencing_epoch=1
    )
    check(
        "L3",
        "a malformed lease id is invalid_request",
        outcome(result) == ("REFUSED", "invalid_request"),
    )

    # A real trainer that is still running: killed and verified gone, then released.
    trainer_proc = group("sleep 600 & wait")
    time.sleep(0.3)
    real = pi.identity_of(trainer_proc.pid)
    kids = [
        m.pid
        for m in (pi.members(real) if real else None) or []
        if real and m.pid != real.leader_pid
    ]
    store = Store()

    def apps() -> str:
        return f"{DEVICE}, {trainer_proc.pid}\n" if alive(trainer_proc.pid) else ""

    reaped: list[int] = []

    def kill_real(identity: Any) -> str:
        verdict = pi.kill_group_and_verify(identity, grace_seconds=2.0)
        trainer_proc.poll()
        reaped.append(1)
        return verdict

    result = term(provider(store, Host(apps=apps), Facts([real] if real else []), kill_real))
    trainer_proc.wait(timeout=5)
    check(
        "L4",
        "a REAL still-running trainer group: killed and verified gone, the device free, then released",
        outcome(result) == ("TERMINATED", None)
        and store.released == [(uuid.UUID(LEASE), "holder-1", 7)]
        and not alive(trainer_proc.pid)
        and kids != []
        and not any(alive(k) for k in kids),
    )
    survivor = group("trap '' TERM; sleep 600 & trap '' TERM; wait")
    time.sleep(0.3)
    sid = pi.identity_of(survivor.pid)
    store = Store()
    result = term(provider(store, Host(), Facts([sid] if sid else []), lambda i: pi.UNVERIFIED))
    check(
        "L4",
        "a trainer that cannot be verified gone keeps the lease (BLOCKED trainer_unverified), its group untouched",
        outcome(result) == ("BLOCKED", "trainer_unverified")
        and store.released == []
        and alive(survivor.pid),
    )
    os.killpg(survivor.pid, signal.SIGKILL)
    survivor.wait()


# ---------------------------------------------------------------------------------------------
# V: verified termination
# ---------------------------------------------------------------------------------------------


def request(**over: Any) -> vt.TerminationRequest:
    values: dict[str, Any] = {
        "organization_id": ORG,
        "project_id": ORG,
        "job_id": LEASE,
        "lease_id": LEASE,
        "provider": "local_nvidia",
        "request_id": "req-1",
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
    }
    values.update(over)
    return vt.TerminationRequest(**values)


def valid(r: vt.TerminationRequest) -> bool:
    try:
        r.validate()
    except vt.TerminationRequestError:
        return False
    return True


class LocalSeen:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    async def terminate(self, lease_id: str, *, holder_ref: str, fencing_epoch: int) -> Any:
        self.calls.append((lease_id, holder_ref, fencing_epoch))
        return SimpleNamespace(status="TERMINATED", state="released")

    async def get_status(self, lease_id: str) -> Any:
        return SimpleNamespace(status="STATUS", state="released", holder_ref="holder-1")


class ByocSeen:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []

    async def terminate(self, lease_id: str, *, fencing_epoch: int | None = None) -> Any:
        self.calls.append((lease_id, fencing_epoch))
        return SimpleNamespace(status="REFUSED", code="stale_epoch")

    async def get_status(self, lease_id: str) -> Any:
        return SimpleNamespace(status="STATUS")

    async def job_lease_state(self, lease_id: str) -> str:
        return "active"


class Records:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def read(self, key: str) -> Any:
        return self.rows.get(key)

    async def write(self, record: Any) -> None:
        self.rows[record.key] = record


class Alerts:
    async def raise_alert(self, alert: Any) -> bool:
        return True


async def no_sleep(_: float) -> None:
    return None


def part_v() -> None:
    check("V1", "a local request with its epoch is valid", valid(request()))
    check(
        "V1",
        "a local request without an epoch is invalid (B1/B3)",
        not valid(request(fencing_epoch=None)),
    )
    for bad in (0, -1, True, 1.0, "7", 2**63):
        check("V1", f"a local epoch {bad!r} is invalid", not valid(request(fencing_epoch=bad)))
    check("V1", "the largest epoch is valid", valid(request(fencing_epoch=2**63 - 1)))
    check(
        "V1",
        "a BYOC request may name an epoch or not (the sweeper's authority is the signed identity)",
        valid(request(provider="byoc_kubernetes", holder_ref=None, fencing_epoch=None))
        and valid(request(provider="byoc_kubernetes", holder_ref=None, fencing_epoch=3))
        and not valid(request(provider="byoc_kubernetes", holder_ref=None, fencing_epoch=0)),
    )
    seen = LocalSeen()
    port = vt.adapt_local_nvidia_provider(seen)
    unbound = asyncio.run(port.terminate(LEASE))
    check(
        "V2",
        "an UNBOUND local port refuses invalid_request and never calls the provider",
        unbound.kind is vt.OutcomeKind.REFUSED
        and unbound.code == "invalid_request"
        and seen.calls == [],
    )
    bound = vt.bind_port(port, request(holder_ref="holder-9", fencing_epoch=42))
    asyncio.run(bound.terminate(LEASE))
    check(
        "V2",
        "bind_port binds the local port to the request's holder and epoch",
        bound is not port and seen.calls == [(LEASE, "holder-9", 42)],
    )
    plain = SimpleNamespace(terminate=None)
    check("V2", "a port without `bound` is returned as is", vt.bind_port(plain, request()) is plain)
    seen = LocalSeen()
    result = asyncio.run(
        vt.terminate_and_verify(
            request(holder_ref="holder-1", fencing_epoch=13),
            provider=vt.adapt_local_nvidia_provider(seen),
            store=Records(),
            alerts=cast(Any, Alerts()),
            sleep=no_sleep,
        )
    )
    check(
        "V2",
        "terminate_and_verify binds the port to ITS request (holder and epoch reach the provider)",
        result.status == vt.CLEARED and seen.calls == [(LEASE, "holder-1", 13)],
    )
    byoc = ByocSeen()
    result = asyncio.run(
        vt.terminate_and_verify(
            request(provider="byoc_kubernetes", holder_ref=None, fencing_epoch=5),
            provider=vt.adapt_byoc_provider(byoc),
            store=Records(),
            alerts=cast(Any, Alerts()),
            sleep=no_sleep,
        )
    )
    check(
        "V3",
        "the BYOC port passes the request's epoch; a stale_epoch refusal is never CLEARED",
        byoc.calls == [(LEASE, 5)] and result.status == vt.RECONCILIATION_REQUIRED,
    )
    blocked_provider = SimpleNamespace(
        terminate=lambda *a, **k: _async(
            SimpleNamespace(status="BLOCKED", code="trainer_unverified")
        ),
        get_status=lambda *a, **k: _async(
            SimpleNamespace(status="STATUS", state="active", holder_ref="holder-1")
        ),
    )
    records = Records()
    result = asyncio.run(
        vt.terminate_and_verify(
            request(),
            provider=vt.adapt_local_nvidia_provider(blocked_provider),
            store=records,
            alerts=cast(Any, Alerts()),
            sleep=no_sleep,
        )
    )
    check(
        "V3",
        "a BLOCKED local terminate stays RECONCILIATION_REQUIRED with the charge open, never CLEARED",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.pending_charges_open is True
        and [r.state for r in records.rows.values()] == [vt.RECONCILIATION_REQUIRED],
    )


async def _async(value: Any) -> Any:
    return value


# ---------------------------------------------------------------------------------------------
# C: the CLI
# ---------------------------------------------------------------------------------------------


def run_cli(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, Any, str]:
    out, err = os.dup(1), os.dup(2)
    path = Path(tempfile.mkdtemp(prefix="ftf0802f1-cli-"))
    with open(path / "o", "w") as o, open(path / "e", "w") as e:
        os.dup2(o.fileno(), 1)
        os.dup2(e.fileno(), 2)
        try:
            sys.stdout.flush()
            rc = cli.main(argv, env or {}, host=Host())  # type: ignore[arg-type]
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os.dup2(out, 1)
            os.dup2(err, 2)
    text = (path / "o").read_text().strip().splitlines()
    return rc, (json.loads(text[-1]) if text else None), (path / "e").read_text()


def part_c() -> None:
    base = ["device-lease", "terminate", "--organization-id", ORG, "--lease-id", LEASE]
    rc, _, _ = run_cli(base)
    check(
        "C1",
        "`device-lease terminate` without --holder-ref/--fencing-epoch is a usage error",
        rc == cli.EXIT_USAGE,
    )
    for bad in ("0", "-1", "1.0", "x", " 1", "٣", "9223372036854775808", "99999999999999999999"):
        rc, _, _ = run_cli([*base, "--holder-ref", "h", "--fencing-epoch", bad])
        check("C1", f"--fencing-epoch {bad!r} is a usage error", rc == cli.EXIT_USAGE)
    store = Store()
    facts = Facts([], due=True)
    built: list[Any] = []
    real_facts = cli.TRAINER_FACTS

    def fake_facts(environ: Any, org: Any) -> Any:
        built.append(org)
        return facts

    cli.TRAINER_FACTS = fake_facts  # type: ignore[assignment]
    try:
        rc = cli.main(
            [*base, "--holder-ref", "holder-1", "--fencing-epoch", "7"],
            {},
            host=Host(),  # type: ignore[arg-type]
            lease_store=store,  # type: ignore[arg-type]
        )
        rc_stale = cli.main(
            [*base, "--holder-ref", "holder-1", "--fencing-epoch", "6"],
            {},
            host=Host(),  # type: ignore[arg-type]
            lease_store=Store(),  # type: ignore[arg-type]
        )
    finally:
        cli.TRAINER_FACTS = real_facts
    check(
        "C2",
        "`device-lease terminate` builds the trainer facts for the organization and releases only after verifying",
        rc == cli.EXIT_SUPPORTED
        and store.released == [(uuid.UUID(LEASE), "holder-1", 7)]
        and [str(o) for o in built[:1]] == [ORG],
    )
    check(
        "C2",
        "...a stale --fencing-epoch is refused (exit 3) and releases nothing",
        rc_stale == cli.EXIT_BLOCKED,
    )
    check(
        "C3",
        "with no database the trainer facts are None: the terminate is BLOCKED, never a release",
        cli._sql_trainer_facts({}, uuid.UUID(ORG)) is None,
    )
    store = Store()
    rc = cli.main(
        [*base, "--holder-ref", "holder-1", "--fencing-epoch", "7"],
        {},
        host=Host(),  # type: ignore[arg-type]
        lease_store=store,  # type: ignore[arg-type]
    )
    check(
        "C3",
        "...end to end: exit 3 and the lease kept",
        rc == cli.EXIT_BLOCKED and store.released == [],
    )
    for verb in (
        [
            "device-lease",
            "terminate-verified",
            "--organization-id",
            ORG,
            "--project-id",
            ORG,
            "--job-id",
            LEASE,
            "--lease-id",
            LEASE,
            "--holder-ref",
            "h",
        ],
        ["device-lease", "reconcile", "--organization-id", ORG, "--key", "k", "--holder-ref", "h"],
    ):
        rc, _, _ = run_cli(verb)
        check("C4", f"`{' '.join(verb[:2])}` requires --fencing-epoch", rc == cli.EXIT_USAGE)
    from workers.training import heartbeat_binding as hb

    check(
        "C5",
        "the worker's database connections are bounded (A4): connect timeout and a statement timeout",
        hb.STORE_CONNECT_ARGS == {"connect_timeout": 5, "options": "-c statement_timeout=5000"},
    )


# ---------------------------------------------------------------------------------------------
# S: the stores, without a database (pinned SQL, validation, refusal mapping)
# ---------------------------------------------------------------------------------------------

REAP_DUE_SQL = (
    "SELECT now() >= coalesce(compute_lease_heartbeats.expires_at + make_interval(%(make_interval_1)s, "
    "%(make_interval_2)s, %(make_interval_3)s, %(make_interval_4)s, %(make_interval_5)s, "
    "%(make_interval_6)s, compute_lease_heartbeats.interval_seconds), compute_device_leases.acquired_at "
    "+ make_interval(%(make_interval_7)s, %(make_interval_8)s, %(make_interval_9)s, %(make_interval_10)s, "
    "%(make_interval_11)s, %(make_interval_12)s, compute_device_leases.first_beat_seconds + "
    "%(first_beat_seconds_1)s)) AS anon_1 \nFROM "
    "compute_device_leases LEFT OUTER JOIN compute_lease_heartbeats ON "
    "compute_lease_heartbeats.lease_id = compute_device_leases.id \nWHERE "
    "compute_device_leases.organization_id = %(organization_id_1)s::UUID AND "
    "compute_device_leases.id = %(id_1)s::UUID"
)
TRAINERS_SQL = (
    "SELECT compute_lease_trainers.lease_id, compute_lease_trainers.organization_id, "
    "compute_lease_trainers.holder_ref, compute_lease_trainers.fencing_epoch, "
    "compute_lease_trainers.host_id, compute_lease_trainers.boot_id, compute_lease_trainers.pgid, "
    "compute_lease_trainers.leader_pid, compute_lease_trainers.leader_start_ticks, "
    "compute_lease_trainers.recorded_at \nFROM compute_lease_trainers \nWHERE "
    "compute_lease_trainers.organization_id = %(organization_id_1)s::UUID AND "
    "compute_lease_trainers.lease_id = %(lease_id_1)s::UUID ORDER BY "
    "compute_lease_trainers.recorded_at, compute_lease_trainers.leader_pid"
)


class _Rows:
    def __init__(self, value: Any) -> None:
        self.value = value
        self.rowcount = 1 if value else 0

    def scalar_one_or_none(self) -> Any:
        return self.value

    def scalars(self) -> _Rows:
        return self

    def all(self) -> Any:
        return self.value

    def first(self) -> Any:
        return self.value


class _Patched:
    """Swaps a store module's database entry points for recorders for one block."""

    def __init__(self, module: Any, answers: list[Any]) -> None:
        self.module, self.answers = module, answers
        self.calls: list[tuple[Any, str, dict[str, Any]]] = []
        self.audits: list[dict[str, Any]] = []

    def __enter__(self) -> _Patched:
        from sqlalchemy.dialects import postgresql

        self.saved = (self.module.execute_tenant_scoped, self.module.write_audit_event)

        def execute(session: Any, org: Any, statement: Any) -> Any:
            compiled = statement.compile(dialect=postgresql.dialect())
            self.calls.append((org, str(compiled), dict(compiled.params)))
            return _Rows(self.answers.pop(0))

        self.module.execute_tenant_scoped = execute
        self.module.write_audit_event = lambda session, **kw: self.audits.append(kw)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.module.execute_tenant_scoped, self.module.write_audit_event = self.saved


class _Session:
    def __init__(self, error: BaseException | None = None) -> None:
        self.added: list[Any] = []
        self.error = error
        self.nested = 0
        self.refreshed: list[Any] = []

    def begin_nested(self) -> Any:
        import contextlib

        @contextlib.contextmanager
        def block() -> Any:
            self.nested += 1
            yield

        return block()

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        if self.error is not None:
            raise self.error

    def refresh(self, row: Any) -> None:
        self.refreshed.append(row)


def store_code(fn: Any) -> str | None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - the stable code is the assertion
        return getattr(exc, "code", type(exc).__name__)
    return None


def part_s() -> None:
    from sqlalchemy.exc import DBAPIError

    from app.compute import device_lease_store as dls
    from app.compute import lease_heartbeat_store as hs
    from app.compute import lease_trainer_store as ts

    org, lease = uuid.UUID(ORG), uuid.UUID(LEASE)
    ctx = SimpleNamespace(organization_id=org)
    actor = dls.DeviceLeaseActor(
        actor_type="service", actor_id="worker-1", request_id="req-f1-0001"
    )

    # lease_reap_due: pinned, bound to this organization and lease, grace = expiry + interval
    settings = hs.HeartbeatSettings(10, 25)
    for answer, expected in ((True, True), (False, False)):
        with _Patched(hs, [answer]) as p:
            due = hs.lease_reap_due(cast(Any, None), cast(Any, ctx), lease, settings=settings)
        check("S1", f"lease_reap_due returns the database's answer ({answer})", due is expected)
    sql, params = p.calls[0][1], p.calls[0][2]
    check(
        "S1",
        "lease_reap_due's statement is pinned (row grace, else the lease's own window + grace)",
        sql == REAP_DUE_SQL,
    )
    check(
        "S1",
        "...with exactly these parameters (the server interval 10 on top of the lease's window, this organization and lease)",
        params
        == {
            **{f"make_interval_{i}": 0 for i in range(1, 13)},
            "first_beat_seconds_1": 10,
            "organization_id_1": org,
            "id_1": lease,
        }
        and p.calls[0][0] == org,
    )
    with _Patched(hs, [None]) as p:
        missing = store_code(
            lambda: hs.lease_reap_due(cast(Any, None), cast(Any, ctx), lease, settings=settings)
        )
    check(
        "S1",
        "a lease that is not this organization's is lease_not_found",
        missing == "lease_not_found",
    )
    with _Patched(hs, []) as p:
        bad = store_code(
            lambda: hs.lease_reap_due(
                cast(Any, None), cast(Any, ctx), cast(Any, LEASE), settings=settings
            )
        )
    check(
        "S1",
        "a lease id that is not a UUID is invalid_request, before any query",
        bad == "invalid_request" and p.calls == [],
    )

    # lease_trainer_store: validation boundaries
    def gi(**over: Any) -> Any:
        values: dict[str, Any] = {"pgid": 4242, "leader_pid": 4242, "leader_start_ticks": 0}
        values.update(over)
        return SimpleNamespace(**{**vars(ident()), **values})

    good = gi()

    def rec(session: Any = None, **over: Any) -> Any:
        args: dict[str, Any] = {
            "lease_id": lease,
            "holder_ref": "Holder-1",
            "fencing_epoch": 1,
            "identity": good,
        }
        args.update(over)
        return ts.record_trainer(
            session if session is not None else _Session(),
            cast(Any, ctx),
            args.pop("lease_id"),
            actor=actor,
            **args,
        )

    max_pid = ts.MAX_PID
    for label, over in (
        ("a lease id that is a string", {"lease_id": LEASE}),
        ("a holder that is not a str", {"holder_ref": 7}),
        ("an empty holder", {"holder_ref": ""}),
        ("a holder of 129 characters", {"holder_ref": "h" * 129}),
        ("an epoch of 0", {"fencing_epoch": 0}),
        ("an epoch that is a bool", {"fencing_epoch": True}),
        ("an epoch that is a float", {"fencing_epoch": 1.0}),
        ("a host that is not a str", {"identity": gi(host_id=None)}),
        ("a host that is not 64 hex", {"identity": gi(host_id="A" * 64)}),
        ("a boot id that is not a str", {"identity": gi(boot_id=None)}),
        ("a boot id that is not a uuid", {"identity": gi(boot_id="x" * 36)}),
        ("a pgid of 1", {"identity": gi(pgid=1, leader_pid=1)}),
        ("a pgid above MAX_PID", {"identity": gi(pgid=max_pid + 1, leader_pid=max_pid + 1)}),
        ("a pgid that is a bool", {"identity": gi(pgid=True, leader_pid=True)}),
        ("a leader that is not the group leader", {"identity": gi(pgid=4242, leader_pid=4243)}),
        ("start ticks that are a str", {"identity": gi(leader_start_ticks="5")}),
        ("negative start ticks", {"identity": gi(leader_start_ticks=-1)}),
    ):
        session = _Session()
        with _Patched(ts, []) as p:
            got = store_code(lambda s=session, o=over: rec(s, **o))
        check(
            "S2",
            f"record_trainer refuses {label} as invalid_request, writing nothing",
            got == "invalid_request" and session.added == [] and p.audits == [],
        )
    for label, over in (
        ("a holder of exactly 128 characters", {"holder_ref": "h" * 128}),
        (
            "a pgid of exactly MAX_PID",
            {
                "identity": gi(
                    host_id=HOST,
                    boot_id=BOOT,
                    pgid=max_pid,
                    leader_pid=max_pid,
                    leader_start_ticks=0,
                )
            },
        ),
        (
            "a pgid of 2",
            {
                "identity": gi(
                    host_id=HOST, boot_id=BOOT, pgid=2, leader_pid=2, leader_start_ticks=0
                )
            },
        ),
    ):
        with _Patched(ts, []):
            got = store_code(lambda o=over: rec(**o))
        check("S2", f"record_trainer accepts {label}", got is None)

    # record_trainer: the row, the savepoint, the audit, the result
    session = _Session()
    with _Patched(ts, []) as p:
        recorded = rec(
            session,
            identity=gi(
                host_id=HOST, boot_id=BOOT, pgid=4242, leader_pid=4242, leader_start_ticks=99
            ),
        )
    row = session.added[0] if session.added else None
    check(
        "S3",
        "record_trainer adds one row inside a savepoint with this organization, holder, epoch and identity",
        session.nested == 1
        and len(session.added) == 1
        and (
            row.lease_id,
            row.organization_id,
            row.holder_ref,
            row.fencing_epoch,
            row.host_id,
            row.boot_id,
            row.pgid,
            row.leader_pid,
            row.leader_start_ticks,
        )
        == (lease, org, "Holder-1", 1, HOST, BOOT, 4242, 4242, 99),
    )
    check(
        "S3",
        "...and returns exactly what it recorded",
        recorded
        == ts.RecordedTrainer(
            lease_id=LEASE,
            host_id=HOST,
            boot_id=BOOT,
            pgid=4242,
            leader_pid=4242,
            leader_start_ticks=99,
        ),
    )
    check(
        "S3",
        "...and writes one content-free audit event",
        p.audits
        == [
            {
                "organization_id": org,
                "actor_type": "service",
                "actor_id": "worker-1",
                "action": "compute_lease_trainer.record",
                "resource_type": "compute_device_lease",
                "resource_id": LEASE,
                "request_id": "req-f1-0001",
                "details": {"fencing_epoch": 1, "pgid": 4242},
            }
        ],
    )
    for trigger in ("lease_not_found", "lease_not_active", "stale_epoch"):
        error = DBAPIError("INSERT", {}, Exception(f"lease_trainer_{trigger}\nCONTEXT: PL/pgSQL"))
        with _Patched(ts, []) as p:
            got = store_code(lambda e=error: rec(_Session(e)))
        check(
            "S3",
            f"the trigger's lease_trainer_{trigger} is the typed {trigger}, no audit",
            got == trigger and p.audits == [],
        )
    other = DBAPIError("INSERT", {}, Exception("duplicate key value violates unique constraint"))
    with _Patched(ts, []) as p:
        try:
            rec(_Session(other))
            raised: BaseException | None = None
        except BaseException as exc:  # noqa: BLE001 - the exception itself is the assertion
            raised = exc
    check(
        "S3",
        "any other database error propagates unchanged (not a typed refusal)",
        raised is other and p.audits == [],
    )
    check(
        "S3",
        "LeaseTrainerError carries its code as its text",
        str(ts.LeaseTrainerError("stale_epoch")) == "stale_epoch"
        and ts.LeaseTrainerError("stale_epoch").code == "stale_epoch",
    )

    # trainers_for: pinned, mapped, typed
    rows = [
        ts.LeaseTrainerRow(
            lease_id=lease,
            organization_id=org,
            holder_ref="h",
            fencing_epoch=1,
            host_id=HOST,
            boot_id=BOOT,
            pgid=pid,
            leader_pid=pid,
            leader_start_ticks=pid * 10,
        )
        for pid in (300, 400)
    ]
    with _Patched(ts, [rows]) as p:
        found = ts.trainers_for(cast(Any, None), cast(Any, ctx), lease)
    check(
        "S4",
        "trainers_for's statement is pinned (this organization and lease, in record order)",
        p.calls[0][1] == TRAINERS_SQL
        and p.calls[0][2] == {"organization_id_1": org, "lease_id_1": lease}
        and p.calls[0][0] == org,
    )
    check(
        "S4",
        "...and maps every row to a RecordedTrainer",
        found
        == [
            ts.RecordedTrainer(
                lease_id=LEASE,
                host_id=HOST,
                boot_id=BOOT,
                pgid=pid,
                leader_pid=pid,
                leader_start_ticks=pid * 10,
            )
            for pid in (300, 400)
        ],
    )
    with _Patched(ts, []) as p:
        got = store_code(lambda: ts.trainers_for(cast(Any, None), cast(Any, ctx), cast(Any, LEASE)))
    check(
        "S4",
        "trainers_for refuses a lease id that is not a UUID before any query",
        got == "invalid_request" and p.calls == [],
    )

    # _release_lease: the read-back compares the holder exactly (no normalisation)
    statements: list[Any] = []

    def released(stored: str, given: str, epoch: int = 7, rowcount: int = 1) -> Any:
        statements.clear()
        lease_row = SimpleNamespace(id=lease, holder_ref=stored, fencing_epoch=7)
        update = SimpleNamespace(rowcount=rowcount)
        with _Patched(dls, []) as p:
            answers = [update, _Rows(lease_row)]
            dlsm: Any = dls
            dlsm.execute_tenant_scoped = lambda s, o, st: note(statements, st, answers.pop(0))
            dlsm._audit_details = lambda row: {}
            return store_code(
                lambda: dls.release_device_lease(
                    cast(Any, _Session()),
                    cast(Any, ctx),
                    actor,
                    lease,
                    holder_ref=given,
                    fencing_epoch=epoch,
                )
            ), p.audits

    saved_details = dls._audit_details
    try:
        got, audits = released("JOB-1", "JOB-1")
        check(
            "S5",
            "release by the exact holder (mixed case) is a release, audited once",
            got is None and len(audits) == 1,
        )
        from sqlalchemy.dialects import postgresql

        update_sql = statements[0].compile(dialect=postgresql.dialect())
        check(
            "S5",
            "the release UPDATE itself is bound to this organization, provider, lease, active "
            "state, holder and fencing epoch (not only the read-back)",
            str(update_sql).startswith("UPDATE compute_device_leases SET")
            and "compute_device_leases.holder_ref = %(holder_ref_1)s" in str(update_sql)
            and "compute_device_leases.fencing_epoch = %(fencing_epoch_1)s" in str(update_sql)
            and {
                k: v
                for k, v in update_sql.params.items()
                if k
                in (
                    "organization_id_1",
                    "provider_1",
                    "id_1",
                    "state_1",
                    "holder_ref_1",
                    "fencing_epoch_1",
                )
            }
            == {
                "organization_id_1": org,
                "provider_1": "local_nvidia",
                "id_1": lease,
                "state_1": "active",
                "holder_ref_1": "JOB-1",
                "fencing_epoch_1": 7,
            },
        )
        got, _ = released("job-1", "JOB-1")
        check(
            "S5",
            "a holder differing only in case is lease_holder_mismatch",
            got == "lease_holder_mismatch",
        )
        got, _ = released(" job-1", "job-1")
        check(
            "S5",
            "a holder differing only in spaces is lease_holder_mismatch",
            got == "lease_holder_mismatch",
        )
        got, _ = released("job-1", "job-1", epoch=8, rowcount=0)
        check("S5", "the right holder at another epoch is stale_epoch", got == "stale_epoch")
    finally:
        dlsm_restore: Any = dls
        dlsm_restore._audit_details = saved_details


# ---------------------------------------------------------------------------------------------
# M: migration 0058, without a database
# ---------------------------------------------------------------------------------------------

VERSIONS = ROOT / "apps/api/alembic/versions"


class _Ops:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self.calls.append((name, args))


def _load(name: str, alias: str) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(alias, VERSIONS / name)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def part_m() -> None:
    m58 = _load("0058_lease_fencing_and_trainers.py", "f1_0058")
    m57 = _load("0057_unbeaten_lease_claims.py", "f1_0057")
    check(
        "M1",
        "0058 revises 0057 (chain 0056 -> 0057 -> 0058)",
        (m58.revision, m58.down_revision, m57.down_revision)
        == (
            "0058_lease_fencing_and_trainers",
            "0057_unbeaten_lease_claims",
            "0056_compute_lease_heartbeats",
        ),
    )
    check(
        "M1",
        "_previous loads 0057 itself: its guard text is 0057's byte for byte",
        m58._previous().GUARD_0057 == m57.GUARD_0057 and m58.GUARD_0057 == m57.GUARD_0057,
    )
    check(
        "M1",
        "the 0058 guard differs from 0057's in exactly: the lease's window read with the lease, "
        "the two claim conditions (grace; a never-beaten claim judged by the lease's window), and "
        "the first beat judged by the lease's window",
        m58.GUARD_0058
        == m57.GUARD_0057.replace(
            "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at INTO l ",
            "SELECT organization_id, provider, holder_ref, fencing_epoch, state, acquired_at, "
            "first_beat_seconds INTO l ",
        )
        .replace(
            "IF now() < OLD.expires_at THEN ",
            "IF now() < OLD.expires_at + make_interval(secs => OLD.interval_seconds) THEN ",
        )
        .replace(
            "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN ",
            "IF now() < l.acquired_at + make_interval(secs => l.first_beat_seconds) "
            "+ make_interval(secs => NEW.interval_seconds) THEN ",
        )
        .replace(
            "IF now() >= l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN ",
            "IF now() >= l.acquired_at + make_interval(secs => l.first_beat_seconds) THEN ",
        )
        and m58.GUARD_0058 != m57.GUARD_0057
        and "NEW.expiry_seconds) THEN" not in m58.GUARD_0058,
    )
    check(
        "M1",
        "the one-way trigger also freezes the window; the downgrade restores 0054's exactly",
        m58.ONE_WAY_0058
        == m58.ONE_WAY_0054.replace(
            "OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest ",
            "OR NEW.scope_digest IS DISTINCT FROM OLD.scope_digest "
            "OR NEW.first_beat_seconds IS DISTINCT FROM OLD.first_beat_seconds ",
        )
        and m58.ONE_WAY_0058 != m58.ONE_WAY_0054,
    )
    check(
        "M1",
        "the trainer guard refuses a lease already claimed for reaping (a reaped heartbeat or claim row)",
        "IF EXISTS (SELECT 1 FROM compute_lease_heartbeats hb WHERE hb.lease_id = NEW.lease_id "
        "AND hb.reaped_at IS NOT NULL) THEN RAISE EXCEPTION 'lease_trainer_lease_not_active'"
        in m58.TRAINER_SQL,
    )
    ops = _Ops()
    m58.op = ops
    m58.upgrade()
    up = ops.calls
    check(
        "M2",
        "upgrade: the window column (before the catalog-read grant), its CHECK and the one-way "
        "trigger; epoch trigger, column grants, trainer table, guard, RLS, then the 0058 guard",
        [name for name, _ in up]
        == ["add_column", "create_check_constraint", "execute"]
        + ["execute"] * 4
        + ["create_table", "create_index"]
        + ["execute"] * 7
        and up[0][1][0] == "compute_device_leases"
        and up[0][1][1].name == "first_beat_seconds"
        and up[0][1][1].nullable is False
        and str(up[0][1][1].server_default.arg) == "1800"
        and up[1][1]
        == (
            "ck_compute_device_leases_first_beat_seconds",
            "compute_device_leases",
            "first_beat_seconds BETWEEN 10 AND 1800",
        )
        and up[2][1][0] == m58.ONE_WAY_0058
        and up[3][1][0] == m58.EPOCH_SQL
        and up[5][1][0] == 'REVOKE INSERT ON compute_device_leases FROM "sovra_app"'
        and up[6][1][0] == m58._COLUMN_GRANT
        and up[9][1][0] == m58.TRAINER_SQL
        and up[-1][1][0] == m58.GUARD_0058,
    )
    ops = _Ops()
    m58.op = ops
    m58.downgrade()
    check(
        "M3",
        "downgrade restores 0057's guard first, then drops everything 0058 added, restores 0054's one-way trigger and drops the window",
        ops.calls
        == [
            ("execute", (m57.GUARD_0057,)),
            ("execute", ("DROP POLICY IF EXISTS tenant_isolation ON compute_lease_trainers",)),
            ("execute", ('REVOKE ALL ON compute_lease_trainers FROM "sovra_app"',)),
            (
                "execute",
                ("DROP TRIGGER IF EXISTS compute_lease_trainers_guard ON compute_lease_trainers",),
            ),
            ("execute", ("DROP FUNCTION IF EXISTS compute_lease_trainers_guard()",)),
            ("drop_index", ("ix_compute_lease_trainers_organization_id",)),
            ("drop_table", ("compute_lease_trainers",)),
            ("execute", ('REVOKE INSERT ON compute_device_leases FROM "sovra_app"',)),
            ("execute", ('GRANT INSERT ON compute_device_leases TO "sovra_app"',)),
            (
                "execute",
                ("DROP TRIGGER IF EXISTS compute_device_leases_epoch ON compute_device_leases",),
            ),
            ("execute", ("DROP FUNCTION IF EXISTS compute_device_leases_epoch()",)),
            ("execute", (m58.ONE_WAY_0054,)),
            (
                "drop_constraint",
                ("ck_compute_device_leases_first_beat_seconds", "compute_device_leases"),
            ),
            ("drop_column", ("compute_device_leases", "first_beat_seconds")),
        ],
    )


def part_e() -> None:
    """The serving engine's identity: none (never a guess) when this host's identity is unreadable."""
    import workers.deploy.adapters.vllm_adapter.vllm_serving_controller as _vsc

    vsc: Any = _vsc

    saved = (vsc.current_host_id, vsc.current_boot_id)
    try:
        for host, boot, label in (
            (None, BOOT, "the host id"),
            (HOST, None, "the boot id"),
            (None, None, "both"),
        ):
            vsc.current_host_id, vsc.current_boot_id = (lambda h=host: h), (lambda b=boot: b)
            check(
                "E1",
                f"no engine identity when {label} cannot be read",
                vsc._engine_identity(4242, 99) is None,
            )
        vsc.current_host_id, vsc.current_boot_id = (lambda: HOST), (lambda: BOOT)
        check(
            "E1",
            "the engine's identity is its own session's group on this host and boot",
            vsc._engine_identity(4242, 99)
            == pi.TrainerIdentity(
                host_id=HOST, boot_id=BOOT, pgid=4242, leader_pid=4242, leader_start_ticks=99
            ),
        )
    finally:
        vsc.current_host_id, vsc.current_boot_id = saved


# ---------------------------------------------------------------------------------------------
# K: boundaries and fail-closed branches the mutation gate found unpinned
# ---------------------------------------------------------------------------------------------


class _Clock:
    """A fake monotonic clock: `values` are returned in turn, the last one repeats."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if len(self.sleeps) > 5:
            raise RuntimeError("looping")


class _Proc:
    """A trainer that never exits: each wait sets the clock (if told to) and times out."""

    def __init__(self, clock: _Clock, after: Any = None, pid: int = FAKE_PID) -> None:
        self.clock, self.after, self.pid = clock, after, pid
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if len(self.waits) > 3:
            raise RuntimeError("looping")
        if self.after is not None:
            self.clock.values = [self.after(self.clock.values[0], timeout)]
        raise subprocess.TimeoutExpired("trainer", timeout or 0.0)


def _supervised(clock: _Clock, proc: _Proc, hook: Any, seconds: float, started: float) -> Any:
    saved = sup.time
    sup.time = cast(Any, clock)
    token = sup.RUN_HEARTBEAT.set(hook)
    try:
        return sup._wait(cast(Any, proc), seconds, started)
    except Exception as exc:  # noqa: BLE001 - the exception is the assertion
        return exc
    finally:
        sup.RUN_HEARTBEAT.reset(token)
        sup.time = saved


def _load_guard() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"guard_k_{uuid.uuid4().hex}", GUARD)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _guard_stubs(g: Any, *, pdeath: bool, go: bytes | None) -> tuple[Any, list[Any], Any]:
    """Stub the guard's process-wide effects; returns (popen calls, status read end)."""
    popened: list[Any] = []
    handlers: list[Any] = []
    g.signal = SimpleNamespace(
        SIGTERM=signal.SIGTERM,
        SIGKILL=signal.SIGKILL,
        SIGSTOP=signal.SIGSTOP,
        SIG_IGN=signal.SIG_IGN,
        SIG_DFL=signal.SIG_DFL,
        signal=lambda *args: handlers.append(args),
    )
    g._set_parent_death_signal = lambda: pdeath

    class _Child:
        def __init__(self, argv: Any, **kwargs: Any) -> None:
            popened.append((list(argv), kwargs))

        def wait(self) -> int:
            return 0

    g.subprocess = SimpleNamespace(Popen=_Child)
    status_r, status_w = os.pipe()
    go_r, go_w = os.pipe()
    if go is not None:
        os.write(go_w, go)
    os.close(go_w)
    return popened, [status_r, status_w, go_r], handlers


def _read_all(fd: int) -> bytes:
    os.set_blocking(fd, False)
    try:
        return os.read(fd, 64)
    except BlockingIOError:
        return b""
    finally:
        os.close(fd)


def part_k() -> None:
    # --- supervisor _wait: the boundaries are inclusive ---------------------------------------
    beats: list[float] = []

    def beat() -> bool:
        beats.append(1.0)
        return True

    clock = _Clock(100.0)
    proc = _Proc(clock)
    got = _supervised(clock, proc, (beat, 10.0, lambda: 100.0), 1000.0, 100.0)
    check(
        "K1",
        "a lease deadline already reached on entry is lease_lost before any wait or beat",
        code(got) == "lease_lost" and proc.waits == [] and beats == [],
    )
    clock = _Clock(100.0)
    proc = _Proc(clock, after=lambda now, timeout: now + timeout)
    got = _supervised(clock, proc, (beat, 10.0, lambda: 10_000.0), 1.0, 100.0)
    check(
        "K1",
        "a wait that ends exactly at the wall-clock budget is the budget's timeout (no beat)",
        isinstance(got, subprocess.TimeoutExpired) and proc.waits == [1.0] and beats == [],
    )
    clock = _Clock(100.0)
    proc = _Proc(clock, after=lambda now, timeout: 110.0)
    got = _supervised(clock, proc, (beat, 10.0, lambda: 110.0), 1000.0, 100.0)
    check(
        "K1",
        "a wait that ends exactly at the lease deadline is lease_lost without another beat",
        code(got) == "lease_lost" and proc.waits == [5.0] and beats == [],
    )

    # --- supervisor _guard_ready: no read once the window has closed ---------------------------
    status_r, status_w = os.pipe()
    os.write(status_w, b"ready")
    saved_time = sup.time
    sup.time = cast(Any, _Clock(0.0, sup.GUARD_READY_SECONDS))
    try:
        ready = sup._guard_ready(status_r)
    finally:
        sup.time = saved_time
        os.close(status_r)
        os.close(status_w)
    check("K2", "the guard's ready is not read once its window has closed", ready is False)

    # --- supervisor _start_guarded: an unreadable identity starts nothing ----------------------
    recorded: list[Any] = []
    go_r, go_w = os.pipe()
    supm: Any = sup
    saved = (supm._guard_ready, supm.identity_of)
    supm._guard_ready = lambda status: True
    supm.identity_of = no_identity
    token = sup.RUN_TRAINER_RECORD.set(recorded.append)
    try:
        try:
            sup._start_guarded(cast(Any, SimpleNamespace(pid=FAKE_PID)), -1, go_w)
            started: Any = None
        except sup.AxolotlRunError as exc:
            started = exc
    finally:
        sup.RUN_TRAINER_RECORD.reset(token)
        supm._guard_ready, supm.identity_of = saved
        os.close(go_w)
    check(
        "K3",
        "an unreadable trainer identity is trainer_identity_unrecorded: nothing recorded, no go",
        code(started) == "trainer_identity_unrecorded"
        and recorded == []
        and _read_all(go_r) == b"",
    )

    # --- the guard script: usage, no guard, the go byte ----------------------------------------
    for label, argv_of, pdeath, go, expect, popen in (
        (
            "exactly one trainer argument, no parent-death signal",
            lambda s, g: [s, g, "1", "--", "t"],
            False,
            None,
            70,
            [],
        ),
        ("no `--` separator", lambda s, g: [s, g, "1", "x", "t"], True, b"g", 64, []),
        ("four arguments", lambda s, g: [s, g, "1", "--"], True, b"g", 64, []),
        ("an empty go pipe", lambda s, g: [s, g, "1", "--", "t"], True, None, 0, []),
        ("a go byte that is not `g`", lambda s, g: [s, g, "1", "--", "t"], True, b"x", 0, []),
        ("the go byte", lambda s, g: [s, g, "1", "--", "t", "a"], True, b"g", 0, [["t", "a"]]),
    ):
        g = _load_guard()
        popened, fds, _handlers = _guard_stubs(g, pdeath=pdeath, go=go)
        status_r, status_w, go_r2 = fds
        try:
            rc = g.main(argv_of(str(status_w), str(go_r2)))
        finally:
            for fd in (status_w, go_r2):
                with contextlib_suppress():
                    os.close(fd)
        said = _read_all(status_r)
        check(
            "K4",
            f"the guard with {label}: exit {expect}, trainer started {popen}",
            rc == expect
            and [argv for argv, _ in popened] == popen
            and (said == b"noguard" if expect == 70 else True),
        )

    # --- the guard's group stop: the grace bound and the reap pacing ---------------------------
    for label, grace, reaped, sleeps, waits in (
        ("a zero grace", 0.0, [], [], 0),
        ("a child still running, then none", 10.0, [(0, 0)], [0.05], 2),
        ("a child reaped, then none", 10.0, [(4321, 0)], [], 2),
    ):
        g = _load_guard()
        _guard_stubs(g, pdeath=True, go=None)
        killed: list[Any] = []
        calls: list[int] = []
        script = list(reaped)

        def waitpid(pid: int, options: int, calls: Any = calls, script: Any = script) -> Any:
            calls.append(pid)
            if not script:
                raise ChildProcessError
            return script.pop(0)

        def _exit(status: int) -> None:
            raise SystemExit(status)

        clock = _Clock(50.0)
        g.time = clock
        g.os = SimpleNamespace(
            killpg=lambda pgid, sig, killed=killed: killed.append((pgid, sig)),
            waitpid=waitpid,
            WNOHANG=os.WNOHANG,
            _exit=_exit,
        )
        try:
            g._stop_group(grace)
            ended: Any = None
        except SystemExit as exc:
            ended = exc.code
        check(
            "K5",
            f"the guard's group stop with {label}: TERM, paced reap ({sleeps}), KILL, exit 1",
            ended == 1
            and killed == [(0, signal.SIGTERM), (0, signal.SIGKILL)]
            and clock.sleeps == sleeps
            and len(calls) == waits,
        )

    # --- process identity: whitespace, empty, the stat shape, the kill bound -------------------
    saved_read = pi._read
    try:
        for label, machine, boot, host_expect, boot_expect in (
            ("padded ids", "  abc  \n", "  b00t  \n", hashlib_sha256("abc"), "b00t"),
            ("blank ids", "  \n", " \n", None, None),
            ("unreadable ids", None, None, None, None),
        ):
            files = {pi.MACHINE_ID_PATH: machine, pi.BOOT_ID_PATH: boot}
            pim_read: Any = pi
            pim_read._read = lambda path, files=files: files.get(path)
            check(
                "K6",
                f"host and boot id of {label}",
                pi.current_host_id() == host_expect and pi.current_boot_id() == boot_expect,
            )
    finally:
        pi._read = saved_read
    with tempfile.TemporaryDirectory() as procdir:
        tail20 = ["S", "1", "777"] + ["0"] * 16 + ["4242"]
        lines = {
            901: "901 (x) " + " ".join(tail20),
            902: ") " + " ".join(tail20),
            903: "903 (x) " + " ".join(tail20[:19]),
        }
        for pid, line in lines.items():
            os.makedirs(f"{procdir}/{pid}")
            Path(f"{procdir}/{pid}/stat").write_text(line, encoding="ascii")
        check(
            "K6",
            "read_stat: exactly 20 fields after the command parse; no command or 19 fields do not",
            pi.read_stat(901, proc=procdir)
            == pi.ProcStat(pid=901, state="S", pgrp=777, start_ticks=4242)
            and pi.read_stat(902, proc=procdir) is None
            and pi.read_stat(903, proc=procdir) is None,
        )
    pim: Any = pi
    saved_pi = (pim.signal_members, pim.members)
    signalled: list[int] = []
    pim.signal_members = lambda identity, sig, proc="": note(signalled, sig, True)
    pim.members = lambda identity, proc="": [
        pi.ProcStat(pid=FAKE_PID, state="S", pgrp=FAKE_PID, start_ticks=100)
    ]
    clock = _Clock(7.0)
    try:
        verdict = pi.kill_group_and_verify(
            ident(),
            grace_seconds=0,
            host_id=lambda: HOST,
            boot_id=lambda: BOOT,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    except RuntimeError:
        verdict = "looped"
    finally:
        pim.signal_members, pim.members = saved_pi
    check(
        "K7",
        "a group still alive when the grace (0) is reached is unverified after TERM then KILL, no wait",
        verdict == pi.UNVERIFIED
        and signalled == [signal.SIGTERM, signal.SIGKILL]
        and clock.sleeps == [],
    )

    # --- the local provider: padded nvidia-smi, verdict and holder exactness, unknown state ----
    padded = f"  {DEVICE}  \n"
    for label, host, kill, store, want in (
        (
            "the device listed with padding",
            Host(gpus=padded, apps=f" {OTHER_DEVICE} , 7\n"),
            None,
            Store(),
            ("TERMINATED", None),
        ),
        (
            "a compute process listed with padding",
            Host(apps=f"  {DEVICE}  , 7\n"),
            None,
            Store(),
            ("BLOCKED", "device_still_in_use"),
        ),
        (
            "a verdict that only differs in case",
            Host(),
            lambda i: "ANOTHER_HOST",
            Store(),
            ("BLOCKED", "trainer_unverified"),
        ),
        (
            "a mixed-case stored holder",
            Host(),
            None,
            Store(holder="Holder-1"),
            ("TERMINATED", None),
        ),
    ):
        p = provider(store, host, Facts(trainers=[ident()]), kill)
        got = term(p, holder=store.holder)
        check("K8", f"local terminate with {label} -> {want}", outcome(got) == want)
    unknown = Store(state="RELEASED")
    got = term(provider(unknown, Host(), None))
    check(
        "K8",
        "a stored state that only looks like released (case) is verified first, never released",
        outcome(got) == ("BLOCKED", "trainer_store_not_configured") and unknown.released == [],
    )

    # --- BYOC: no store, and the bound release's refusals --------------------------------------
    import workers.training.byoc_kubernetes_provider as bkp

    byoc: Any = bkp.BYOCKubernetesProvider.__new__(bkp.BYOCKubernetesProvider)
    byoc._job_leases = None
    got = byoc._epoch_refusal(uuid.uuid4(), 3)
    check(
        "K9",
        "a BYOC terminate with no lease store is BLOCKED lease_store_not_configured",
        (got.status, got.code) == ("BLOCKED", "lease_store_not_configured"),
    )
    held = SimpleNamespace(lease_record_id=str(uuid.uuid4()), holder_ref="h", fencing_epoch=3)
    for label, refusal, cause, fenced in (
        (
            "stale_epoch after the fence found it superseded",
            "stale_epoch",
            "lease_not_active",
            True,
        ),
        (
            "lease_holder_mismatch after the fence",
            "lease_holder_mismatch",
            "lease_not_active",
            True,
        ),
        ("stale_epoch with any other cause", "stale_epoch", "image_not_allowed", False),
        ("another refusal after the fence", "lease_not_found", "lease_not_active", False),
    ):

        class _Leases:
            def release(self, *args: Any, refusal: str = refusal, **kwargs: Any) -> Any:
                raise lnp.LeaseStoreRefused(refusal)

        byoc._job_leases = _Leases()
        result = SimpleNamespace(status="BLOCKED", code=cause)
        got = byoc._release_after(result, held)
        check(
            "K9",
            f"BYOC release refused {label}: {'the fence cause stands' if fenced else 'lease_store_unavailable'}",
            got is result
            if fenced
            else (got.status, got.code) == ("BLOCKED", "lease_store_unavailable"),
        )

    # --- the CLI's epoch parser and the trainer-facts factory ----------------------------------
    import argparse

    for text, parsed_epoch in (
        ("1", 1),
        ("1000000000000000000", 10**18),
        (str(vt.MAX_FENCING_EPOCH), vt.MAX_FENCING_EPOCH),
        (str(vt.MAX_FENCING_EPOCH + 1), None),
        ("0", None),
        ("+5", None),
        ("-5", None),
        (" 5", None),
        ("５", None),
        ("00000000000000000001", None),
    ):
        try:
            value: Any = cli._positive_epoch(text)
        except argparse.ArgumentTypeError:
            value = None
        check("K10", f"--fencing-epoch {text!r} -> {parsed_epoch}", value == parsed_epoch)
    from workers.training import heartbeat_binding as hb

    asked: list[Any] = []
    facts_cls: Any = hb.SqlTrainerFacts
    saved_from = facts_cls.from_environment
    facts_cls.from_environment = classmethod(
        lambda cls, env, org, *, request_id: note(asked, (env, org, request_id), "FACTS")
    )
    try:
        none = cli._sql_trainer_facts({}, uuid.UUID(ORG))
        env = {"SOVRA_DATABASE_URL": "postgresql+psycopg://h/db"}
        made = cli._sql_trainer_facts(env, uuid.UUID(ORG))
    finally:
        facts_cls.from_environment = saved_from
    check(
        "K11",
        "trainer facts: none without a database; else built for this organization, a fresh request id",
        none is None
        and made == "FACTS"
        and len(asked) == 1
        and asked[0][0] is env
        and asked[0][1] == uuid.UUID(ORG)
        and re.fullmatch(r"trainer-facts-[0-9a-f-]{36}", asked[0][2]) is not None,
    )
    part_kb(hb)


def part_kb(hb: Any) -> None:
    """SqlTrainerFacts without a database: scoping, mapping, refusals, construction."""
    import contextlib

    from app.compute.device_lease_store import DeviceLeaseActor
    from app.compute.lease_heartbeat_store import HeartbeatSettings
    from app.compute.lease_trainer_store import LeaseTrainerError, RecordedTrainer

    org = uuid.UUID(ORG)
    scoped: list[Any] = []
    calls: list[Any] = []

    @contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        scoped.append((factory, context))
        yield "SESSION"

    names = (
        "tenant_scoped_session_for",
        "trainers_for",
        "lease_reap_due",
        "record_trainer",
        "create_platform_engine",
        "install_tenant_pool_reset_guard",
        "sessionmaker",
    )
    saved = {n: getattr(hb, n) for n in names}
    settings = HeartbeatSettings(10, 30)
    try:
        hb.tenant_scoped_session_for = session_for
        facts = hb.SqlTrainerFacts("FACTORY", org, settings=settings, request_id="req-t")
        check(
            "K12",
            "trainer facts keep the organization, the settings and the worker actor",
            facts._context.organization_id == org
            and facts._settings is settings
            and facts._actor == DeviceLeaseActor("worker", "training-worker", "req-t"),
        )
        lease = uuid.UUID(LEASE)
        hb.trainers_for = lambda s, c, lid: note(
            calls,
            ("trainers", s, c, lid),
            [
                RecordedTrainer(
                    lease_id=LEASE,
                    host_id=HOST,
                    boot_id=BOOT,
                    pgid=300,
                    leader_pid=300,
                    leader_start_ticks=9,
                )
            ],
        )
        found = facts.trainers(lease)
        check(
            "K12",
            "trainers: one tenant-scoped read, each record mapped to its identity",
            found
            == [
                pi.TrainerIdentity(
                    host_id=HOST, boot_id=BOOT, pgid=300, leader_pid=300, leader_start_ticks=9
                )
            ]
            and calls[-1] == ("trainers", "SESSION", facts._context, lease)
            and scoped[-1] == ("FACTORY", facts._context),
        )
        for answer in (True, False):
            hb.lease_reap_due = lambda s, c, lid, *, settings, a=answer: note(
                calls, ("due", s, c, lid, settings), a
            )
            check(
                "K12",
                f"reap_due returns the store's answer ({answer}) with the server settings",
                facts.reap_due(lease) is answer
                and calls[-1] == ("due", "SESSION", facts._context, lease, settings),
            )
        written: list[Any] = []
        hb.record_trainer = lambda s, c, lid, **kw: written.append((s, c, lid, kw))
        record = facts.recorder(lease, holder_ref="holder-1", fencing_epoch=7)
        out = record(ident())
        check(
            "K12",
            "the recorder writes the identity at this holder and epoch as the worker",
            out is None
            and written
            == [
                (
                    "SESSION",
                    facts._context,
                    lease,
                    {
                        "holder_ref": "holder-1",
                        "fencing_epoch": 7,
                        "identity": ident(),
                        "actor": facts._actor,
                    },
                )
            ],
        )

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise LeaseTrainerError("stale_epoch")

        hb.record_trainer = refuse
        try:
            record(ident())
            refused: Any = None
        except Exception as exc:  # noqa: BLE001 - the exception is the assertion
            refused = exc
        check(
            "K12",
            "a store refusal is HeartbeatRefused with its code (the trainer never starts)",
            isinstance(refused, wh.HeartbeatRefused) and refused.code == "stale_epoch",
        )
        built: list[Any] = []
        hb.create_platform_engine = lambda url, **kw: note(built, ("engine", url, kw), "ENGINE")
        hb.install_tenant_pool_reset_guard = lambda engine: built.append(("guard", engine))
        hb.sessionmaker = lambda **kw: note(built, ("maker", kw), "MAKER")
        for env, expect in (
            ({}, "SOVRA_DATABASE_URL is not set"),
            ({"SOVRA_DATABASE_URL": ""}, "SOVRA_DATABASE_URL is not set"),
            (
                {"SOVRA_DATABASE_URL": "u", "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "x"},
                "invalid_heartbeat_settings",
            ),
        ):
            try:
                hb.SqlTrainerFacts.from_environment(env, org, request_id="req-e")
                message: Any = None
            except ValueError as exc:
                message = str(exc)
            check(
                "K13",
                f"from_environment refuses {sorted(env)}: {expect}",
                message == expect and built == [],
            )
        made = hb.SqlTrainerFacts.from_environment(
            {
                "SOVRA_DATABASE_URL": "postgresql+psycopg://h/db",
                "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "10",
                "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "30",
            },
            org,
            request_id="req-e",
        )
        check(
            "K13",
            "from_environment builds one bounded engine with the pool guard, this organization and request id",
            built
            == [
                ("engine", "postgresql+psycopg://h/db", {"connect_args": hb.STORE_CONNECT_ARGS}),
                ("guard", "ENGINE"),
                ("maker", {"bind": "ENGINE"}),
            ]
            and made._session_factory == "MAKER"
            and made._context.organization_id == org
            and made._settings == settings
            and made._actor.request_id == "req-e",
        )
    finally:
        for n, v in saved.items():
            setattr(hb, n, v)


def part_k2() -> None:
    """Survivors of the CI-sized gate: constructor bounds, a release read-back, the pidfd
    re-check and an unreadable group."""
    for bad in (0, -1, True, "1", 1.0):
        try:
            lnp.LocalNvidiaProvider(
                approved_paths=lnp.ApprovedLocalPaths(()),
                work_dir="",
                min_free_storage_bytes=cast(Any, bad),
                object_store=None,
            )
            refused = False
        except ValueError:
            refused = True
        check("K14", f"the provider refuses min_free_storage_bytes={bad!r}", refused)

    class _Lying(Store):
        def __init__(self, state: str, released_at: Any) -> None:
            super().__init__()
            self.answer = (state, released_at)

        def release(self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int) -> Any:
            row = self.row()
            state, released_at = self.answer
            return lnp.LeaseRow(**{**vars(row), "state": state, "released_at": released_at}), False

    for label, state, released_at in (
        ("released with no release time", "released", None),
        ("a release time but still active", "active", "2026-12-02T00:01:00+00:00"),
    ):
        got = term(provider(_Lying(state, released_at), Host(), Facts()))
        check(
            "K15",
            f"a store answering {label} never reads as released",
            outcome(got) == ("REFUSED", "lease_not_found"),
        )

    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        real = pi.read_stat(child.pid)
        assert real is not None
        for label, member, proc in (
            (
                "a member whose start ticks no longer match",
                pi.ProcStat(
                    pid=child.pid, state="S", pgrp=real.pgrp, start_ticks=real.start_ticks + 1
                ),
                "/proc",
            ),
            (
                "a member in another group",
                pi.ProcStat(
                    pid=child.pid, state="S", pgrp=real.pgrp + 1, start_ticks=real.start_ticks
                ),
                "/proc",
            ),
            ("a member whose stat cannot be re-read", real, "/nonexistent-proc"),
        ):
            pi._signal_one(member, signal.SIGTERM, proc)
            time.sleep(0.2)
            check("K16", f"the pidfd re-check signals nothing for {label}", child.poll() is None)
        pi._signal_one(real, signal.SIGTERM, "/proc")
        check(
            "K16",
            "...and signals the member it still is",
            wait_until(lambda: child.poll() is not None, 5),
        )
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()

    pim: Any = pi
    saved = (pim.signal_members, pim.members)
    pim.signal_members = lambda identity, sig, proc="": True
    pim.members = lambda identity, proc="": None
    try:
        verdict = pi.kill_group_and_verify(
            ident(), grace_seconds=0, host_id=lambda: HOST, boot_id=lambda: BOOT
        )
    finally:
        pim.signal_members, pim.members = saved
    check(
        "K17",
        "a group whose members cannot be read after the signal is unverified, never gone",
        verdict == pi.UNVERIFIED,
    )
    for epoch, holder, provider_name, ok in (
        (None, "holder-1", "local_nvidia", False),
        (None, None, "byoc_kubernetes", True),
        (7, "holder-1", "local_nvidia", True),
    ):
        valid_request = valid(
            request(provider=provider_name, holder_ref=holder, fencing_epoch=epoch)
        )
        check(
            "K18",
            f"a {provider_name} request with epoch {epoch} is {'valid' if ok else 'invalid_request'}",
            valid_request is ok,
        )


def part_k3() -> None:
    """The lost first reviewer's green faults: the guard's parent re-check, the grant time, and
    the groups an in-process caller says it started."""
    for label, parents in (
        ("a parent that changed after the guard was set", [500, 600]),
        ("init as the parent", [1, 1]),
    ):
        g = _load_guard()
        popened, fds, _handlers = _guard_stubs(g, pdeath=True, go=b"g")
        status_r, status_w, go_r = fds
        seq = list(parents)
        g.os = SimpleNamespace(
            getppid=lambda seq=seq: seq.pop(0) if len(seq) > 1 else seq[0],
            write=os.write,
            close=os.close,
            read=os.read,
            getpid=os.getpid,
            kill=os.kill,
        )
        try:
            rc = g.main([str(status_w), str(go_r), "1", "--", "t"])
        finally:
            for fd in (status_w, go_r):
                with contextlib_suppress():
                    os.close(fd)
        said = _read_all(status_r)
        check(
            "K19",
            f"the guard with {label}: no guard (exit 70, noguard), trainer never started",
            rc == 70 and said == b"noguard" and popened == [],
        )
    binding = wh.LeaseBinding(
        organization_id=ORG,
        project_id=ORG,
        job_id=LEASE,
        lease_id=LEASE,
        provider="local_nvidia",
        holder_ref="holder-1",
        fencing_epoch=7,
        worker_id="worker-1",
    )
    for label, granted, expect in (
        ("granted 60 s before it was built", 40.0, 100.0),
        ("no grant time", None, 160.0),
        ("a grant time in the future (clamped to now)", 150.0, 160.0),
    ):
        hb = wh.Heartbeater(
            binding,
            b"k" * 32,
            cast(Any, None),
            interval_seconds=30,
            expiry_seconds=90,
            monotonic=lambda: 100.0,
            granted_at=granted,
        )
        check(
            "K20",
            f"the worker's deadline counts from the grant: {label} -> {expect}",
            hb.deadline() == expect,
        )
    started = ident(pgid=4242, leader_pid=4242, leader_start_ticks=5)
    for label, verdict, want in (
        ("not verified gone", pi.UNVERIFIED, ("BLOCKED", "trainer_unverified")),
        ("verified gone", pi.GONE, ("TERMINATED", None)),
    ):
        seen: list[Any] = []
        facts = Facts(trainers=[], due=False)
        p = provider(
            Store(), Host(), facts, lambda identity, v=verdict, seen=seen: note(seen, identity, v)
        )
        got = p.terminate_now(LEASE, holder_ref="holder-1", fencing_epoch=7, started=[started])
        check(
            "K21",
            f"a group the caller started, {label}, is killed and verified like a recorded one -> {want}",
            outcome(got) == want
            and seen == [started]
            and ("due", uuid.UUID(LEASE)) not in facts.calls,
        )


def part_w() -> None:
    """The lease's own first-beat window (0058): validated, stored only when given, and taken by
    the bindings from the acquiring worker's heartbeat settings."""
    from app.compute import device_lease_store as dls

    org = uuid.UUID(ORG)
    ctx = SimpleNamespace(organization_id=org)
    actor = dls.DeviceLeaseActor(actor_type="worker", actor_id="w", request_id="req-w")
    for bad in (9, 1801, 0, True, 30.0, "30"):
        with _Patched(dls, []) as p:
            got = store_code(
                lambda b=bad: dls.acquire_job_lease(
                    cast(Any, _Session()),
                    cast(Any, ctx),
                    actor,
                    holder_ref="holder-w",
                    resource_id="job-w",
                    first_beat_seconds=b,
                )
            )
        check(
            "W1",
            f"a first-beat window of {bad!r} is invalid_request before any query",
            got == "invalid_request" and p.calls == [],
        )
    for given, stored in ((None, None), (10, 10), (1800, 1800)):
        session = _Session()
        with _Patched(dls, [None]):
            dls.acquire_job_lease(
                cast(Any, session),
                cast(Any, ctx),
                actor,
                holder_ref="holder-w",
                resource_id="job-w",
                first_beat_seconds=given,
            )
        row = session.added[0]
        check(
            "W1",
            f"window {given!r}: "
            + (
                "left to the column default (never written as NULL)"
                if given is None
                else "stored on the lease"
            ),
            row.__dict__.get("first_beat_seconds") == stored,
        )
        session = _Session()
        with _Patched(dls, [None]):
            dls.acquire_device_lease(
                cast(Any, session),
                cast(Any, ctx),
                actor,
                holder_ref="holder-w",
                min_vram_bytes=1,
                candidates=[
                    dls.DeviceCandidate(
                        index=0, name="sim", uuid=DEVICE, memory_total_bytes=8, memory_free_bytes=8
                    )
                ],
                first_beat_seconds=given,
            )
        check(
            "W1",
            f"a local lease with window {given!r} stores the same",
            session.added[0].__dict__.get("first_beat_seconds") == stored,
        )
    from workers.training import device_lease_binding as _dlb

    dlb: Any = _dlb
    names = ("create_platform_engine", "install_tenant_pool_reset_guard", "sessionmaker")
    saved = {n: getattr(dlb, n) for n in names}
    try:
        dlb.create_platform_engine = lambda url, **kw: "ENGINE"
        dlb.install_tenant_pool_reset_guard = lambda engine: None
        dlb.sessionmaker = lambda **kw: "MAKER"
        for store_cls in (dlb.SqlLeaseStore, dlb.SqlJobLeaseStore):
            base = {"SOVRA_DATABASE_URL": "postgresql+psycopg://h/db"}
            made = store_cls.from_environment(
                {
                    **base,
                    "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "20",
                    "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "60",
                },
                org,
                request_id="req-w",
            )
            default = store_cls.from_environment(base, org, request_id="req-w")
            try:
                store_cls.from_environment(
                    {**base, "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "abc"}, org, request_id="req-w"
                )
                refused: Any = None
            except ValueError as exc:
                refused = str(exc)
            check(
                "W2",
                f"{store_cls.__name__}.from_environment stores the worker's own expiry as the window "
                "(60; the default settings' expiry when unset); a malformed one refuses to start",
                made._first_beat_seconds == 60
                and default._first_beat_seconds == wh_settings_default_expiry()
                and refused == "invalid_heartbeat_settings",
            )
    finally:
        for n, v in saved.items():
            setattr(dlb, n, v)


def wh_settings_default_expiry() -> int:
    from app.compute.lease_heartbeat_store import HeartbeatSettings

    return HeartbeatSettings().expiry_seconds


def part_k4() -> None:
    """The host and boot comparisons are exact: an id differing only in case or padding is
    another host (never touched) or another boot (died with it), never this one."""
    pim: Any = pi
    saved = (pim.signal_members, pim.members)
    signalled: list[int] = []
    pim.signal_members = lambda identity, sig, proc="": note(signalled, sig, True)
    pim.members = lambda identity, proc="": []
    try:
        for label, host, boot, want in (
            ("this host's id in upper case", HOST.upper(), BOOT, pi.ANOTHER_HOST),
            ("this host's id padded", f" {HOST} ", BOOT, pi.ANOTHER_HOST),
            ("this boot's id in upper case", HOST, BOOT.upper(), pi.GONE),
            ("this boot's id padded", HOST, f" {BOOT} ", pi.GONE),
        ):
            signalled.clear()
            verdict = pi.kill_group_and_verify(
                ident(), grace_seconds=0, host_id=constant(host), boot_id=constant(boot)
            )
            check(
                "K22",
                f"{label}: {want}, nothing signalled",
                verdict == want and signalled == [],
            )
    finally:
        pim.signal_members, pim.members = saved


def constant(value: str) -> Any:
    return lambda: value


def note(into: list[Any], item: Any, result: Any) -> Any:
    into.append(item)
    return result


def hashlib_sha256(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("ascii")).hexdigest()


def contextlib_suppress() -> Any:
    import contextlib

    return contextlib.suppress(OSError)


def main() -> int:
    part_p()
    part_g()
    part_l()
    part_v()
    part_c()
    part_s()
    part_m()
    part_e()
    part_k()
    part_k2()
    part_k3()
    part_w()
    part_k4()
    if FAILURES:
        print(f"{CID} local trainer kill-and-verify proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        return 1
    print(f"{CID} local trainer kill-and-verify proof: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
