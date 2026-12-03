"""FTF-0809-P3 -- the orphan sweeper's container healthcheck: healthy while its last pass ended
SWEPT no longer than three intervals ago (`liveness_reason` in
workers/training/orphan_resource_sweeper.py).
A missing or unreadable liveness file, a BLOCKED pass, a pass that left unresolved orphan work
(ATTENTION, FTF-0809-P3-F1) or a stale one is unhealthy (exit 1). The one content-free reason
(`attention`, `blocked`, `stale`, `unreadable`) is printed, so the container's health log tells
unresolved work from a sweeper that cannot work."""

from __future__ import annotations

import os
import sys
import time

from workers.training.orphan_resource_sweeper import liveness_reason


def main() -> int:
    path = os.environ.get("SOVRA_SWEEP_LIVENESS_FILE", "")
    try:
        every = float(os.environ.get("SOVRA_SWEEP_EVERY_SECONDS", "60"))
        with open(path, encoding="utf-8") as handle:
            text = handle.read(4096)
    except (OSError, ValueError):
        reason = "unreadable"
    else:
        reason = liveness_reason(text, time.time(), every)
    print(f"sweeper {reason}")
    return 0 if (reason,) == ("healthy",) else 1


if __name__ == "__main__":
    sys.exit(main())
