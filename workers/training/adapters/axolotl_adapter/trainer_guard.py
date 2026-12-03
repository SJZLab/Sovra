"""The trainer's guard leader (FTF-0802-F1; Sections 18-19, 70.2). Standard library only; it runs
as `<python> -I trainer_guard.py <status_fd> <go_fd> <grace_seconds> -- <trainer argv...>`.

The supervisor starts THIS process in a new session (it is the session and process group leader)
instead of the trainer itself. In order:

1. It asks the kernel for a parent-death signal (prctl PR_SET_PDEATHSIG = SIGTERM) and then checks
   that its parent is still the supervisor that started it (a parent that died before the prctl
   would never send it). On any failure it writes `noguard` to the status pipe and exits 70
   without running anything: the supervisor refuses the run (`trainer_guard_unavailable`); a
   trainer never runs unguarded.
2. It writes `ready` and waits for one byte on the go pipe. The supervisor records this group's
   identity (host, boot, pgid, leader pid and start ticks) durably for the lease FIRST and only
   then sends `g`. A closed pipe or any other byte means "no record": it exits 0 and the trainer
   never starts.
3. It starts the trainer in its own process group and waits for it. Its exit code is passed
   through; a trainer killed by signal S kills the guard with S too, so the supervisor still sees
   a signal death.
4. On SIGTERM (its parent died, or the supervisor stops the run) it signals the whole group: TERM,
   the grace, then KILL, and exits. A SIGKILL of the guard itself cannot be caught; then the
   recorded identity is what lets the lease's verified termination find and kill the group.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time

PR_SET_PDEATHSIG = 1
EXIT_NO_GUARD = 70
EXIT_USAGE = 64


def _write(fd: int, text: str) -> None:
    try:
        os.write(fd, text.encode("ascii"))
    except OSError:
        pass


def _set_parent_death_signal() -> bool:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
    except (OSError, AttributeError):
        return False
    return prctl(PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0) == 0


def _stop_group(grace: float) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        os.killpg(0, signal.SIGTERM)
    except OSError:
        pass
    until = time.monotonic() + grace
    while time.monotonic() < until:
        try:
            # Reap what has exited; stop early once no child is left in the group.
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            time.sleep(0.05)
    try:
        os.killpg(0, signal.SIGKILL)  # also ends this guard
    except OSError:
        pass
    os._exit(1)


def main(argv: list[str]) -> int:
    if len(argv) < 5 or argv[3] != "--":
        return EXIT_USAGE
    try:
        status_fd, go_fd, grace = int(argv[0]), int(argv[1]), float(argv[2])
    except ValueError:
        return EXIT_USAGE
    trainer = argv[4:]
    parent = os.getppid()
    if not _set_parent_death_signal() or os.getppid() != parent or parent == 1:
        _write(status_fd, "noguard")
        return EXIT_NO_GUARD
    signal.signal(signal.SIGTERM, lambda *_: _stop_group(grace))
    _write(status_fd, "ready")
    os.close(status_fd)
    try:
        go = os.read(go_fd, 1)
    except OSError:
        go = b""
    os.close(go_fd)
    if go != b"g":
        return 0
    child = subprocess.Popen(trainer, close_fds=True)  # noqa: S603  # argument array, no shell
    code = child.wait()
    if code < 0:
        # Die of the same signal, so the supervisor still sees a signal death.
        if -code not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
        os.kill(os.getpid(), signal.SIGKILL)  # a signal whose default is to ignore it
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
