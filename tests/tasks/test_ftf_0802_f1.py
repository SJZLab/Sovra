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


def main() -> int:
    part_p()
    part_g()
    part_l()
    part_v()
    part_c()
    if FAILURES:
        print(f"{CID} local trainer kill-and-verify proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        return 1
    print(f"{CID} local trainer kill-and-verify proof: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
