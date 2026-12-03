"""FTF-1003 task proofs: how a mutant run ends at its first failed check.

The mutation gate sets MUTATION_GATE_MUTANT=1 only for a mutant run (never a baseline) and captures
each proof's output through a pipe. A proof that stops early would leave behind any process it
started (a controller subprocess, a stand-in engine) still holding that pipe, and the gate would
wait for it to close until its per-mutant timeout. So the early exit first ends every process this
proof started -- every descendant, found by its parent chain in /proc -- and only then exits 1.
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

MARKER = "MUTATION_GATE_MUTANT"


def mutant_run() -> bool:
    return os.environ.get(MARKER) == "1"


def _descendants(root: int) -> list[int]:
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="ascii")
        except (OSError, ValueError):
            continue
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) > 1 and fields[1].isdigit():
            parents[int(entry.name)] = int(fields[1])
    found: list[int] = []
    frontier = [root]
    while frontier:
        current = frontier.pop()
        children = [pid for pid, parent in parents.items() if parent == current]
        found.extend(children)
        frontier.extend(children)
    return found


def end_mutant_run(line: str) -> None:
    """Print the failure, end every process this proof started, exit 1."""
    print(line, flush=True)
    for pid in reversed(_descendants(os.getpid())):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    sys.stdout.flush()
    os._exit(1)  # no waiting on this proof's own threads either
