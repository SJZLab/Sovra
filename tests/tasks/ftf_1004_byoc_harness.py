"""A harness for the FTF-1004-P3 kind proof only: the REAL `python -m workers.deploy` entry
(`workers.deploy.__main__.main`: real settings from the environment, real PostgreSQL store, real
cluster access, real admission), with ONE thing replaced -- the command the serving pod runs.

The proof's image holds no pinned vLLM engine, so the production pod entry would refuse it
(`component_lock_mismatch`, proven by FTF-1003-P4's identity case). Here the pod runs the
PRODUCTION pod runner (`serving_pod.run_pod`) through tests/tasks/ftf_1003_pod_stand_in.py, which
launches the stand-in engine. FTF1004_POD_MODE picks the stand-in's mode (default `serve`).

Invoked exactly like the entry: `python ftf_1004_byoc_harness.py serving start ...`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from workers.deploy.__main__ import main  # noqa: E402

POD_ENTRY = ("python", "tests/tasks/ftf_1003_pod_stand_in.py")

if __name__ == "__main__":
    mode = os.environ.get("FTF1004_POD_MODE", "serve")
    raise SystemExit(
        main(sys.argv[1:], controller_options={"pod_entry": (*POD_ENTRY, "--mode", mode)})
    )
