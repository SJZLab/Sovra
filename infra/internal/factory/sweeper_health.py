"""FTF-0809-P3 -- the orphan sweeper's container healthcheck: healthy while its last pass ended
SWEPT no longer than three intervals ago (`liveness_healthy` in
workers/training/orphan_resource_sweeper.py).
A missing or unreadable liveness file, a BLOCKED pass or a stale one is unhealthy (exit 1)."""

from __future__ import annotations

import os
import sys
import time

from workers.training.orphan_resource_sweeper import liveness_healthy


def main() -> int:
    path = os.environ.get("SOVRA_SWEEP_LIVENESS_FILE", "")
    try:
        every = float(os.environ.get("SOVRA_SWEEP_EVERY_SECONDS", "60"))
        with open(path, encoding="utf-8") as handle:
            text = handle.read(4096)
    except (OSError, ValueError):
        return 1
    return 0 if liveness_healthy(text, time.time(), every) else 1


if __name__ == "__main__":
    sys.exit(main())
