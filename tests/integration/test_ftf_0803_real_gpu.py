#!/usr/bin/env python3
"""FTF-0803 real-GPU qualification: the positive clause "Local provider controls approved host GPU
through isolated agent and returns real lease/inventory", inventory half, on a REAL NVIDIA machine.

The real `LocalNvidiaProvider` runs with no test double (FTF-0705's `RealHostAccess`).

- No NVIDIA GPU stack here: prints BLOCKED_EXTERNAL with the exact need on stderr and exits 2.
  Never a skip, never a pass.
- A GPU machine the provider reports BLOCKED: prints the result and exits 1 (a real failure).
- AVAILABLE: checks the inventory against an independent `nvidia-smi -L` listing and exits 0.

Inputs: `SOVRA_TRAINING_WORK_DIR` (default a fresh temporary directory, approved for this run
only) and, on a GPU runner, the `SOVRA_STORAGE_S3_*` / `SOVRA_TRAINING_OBJECT_STORE_BUCKET`
variables.

Run: `uv run python3 tests/integration/test_ftf_0803_real_gpu.py`
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.object_store_probe import probe_from_environment  # noqa: E402

NEED = "one machine or runner with an NVIDIA GPU, driver and CUDA; owner supplies"
EXIT_BLOCKED_EXTERNAL = 2


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        work_dir = os.environ.get("SOVRA_TRAINING_WORK_DIR") or tmp
        provider = lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((work_dir,)),
            work_dir=work_dir,
            min_free_storage_bytes=1024**3,
            object_store=probe_from_environment(os.environ),
        )
        result = asyncio.run(provider.validate())
    print(json.dumps(result.to_dict(), sort_keys=True))
    if isinstance(result, lp.ProviderBlocked) and result.blocked_external:
        message = (
            f"BLOCKED_EXTERNAL: FTF-0803 real-GPU qualification needs {NEED}. "
            f"This machine: {result.failed_probe} -> {result.code} ({result.detail}). "
            "Not a skip and not a pass: the positive clause stays unproven until this runs on "
            "a real NVIDIA GPU."
        )
        print(f"::warning::{message}")
        print(message, file=sys.stderr)
        return EXIT_BLOCKED_EXTERNAL
    if isinstance(result, lp.ProviderBlocked):
        print(
            f"FAIL [FTF-0803/GPU] GPU machine BLOCKED: {result.failed_probe} -> {result.code} "
            f"({result.detail}); all failed: {list(result.failed_probes)}",
            file=sys.stderr,
        )
        return 1
    listing = subprocess.run(
        ["nvidia-smi", "-L"], capture_output=True, text=True, timeout=30, check=False
    )
    listed = [line for line in listing.stdout.splitlines() if line.startswith("GPU ")]
    failures = []
    if listing.returncode != 0 or len(listed) != len(result.devices):
        failures.append("independent nvidia-smi -L disagrees with the inventory's device count")
    if not all(d.uuid in listing.stdout for d in result.devices):
        failures.append("an inventory device uuid is not in nvidia-smi -L")
    if not any(d.qualified for d in result.devices):
        failures.append("AVAILABLE with no qualified device")
    if failures:
        for failure in failures:
            print(f"FAIL [FTF-0803/GPU] {failure}", file=sys.stderr)
        return 1
    print(f"OK FTF-0803 real GPU inventory: {len(result.devices)} device(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
