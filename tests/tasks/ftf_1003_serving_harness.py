"""Runs the real `python -m workers.deploy` entry (FTF-1003-P2) as its own process with FTF-0705's
recorded host double in place of the real GPU host probes (CLAUDE.md "GPU evidence until release":
the GPU-present path on a simulated GPU). Everything else is real: the database, the lease store,
the controller, the engine process and its signals. Usage: the CLI's own arguments, plus the
environment variable FTF1003_ENGINE_COMMAND (a JSON list) to name the engine command, and
FTF1003_TEST_API_KEY for a fixed endpoint key (without it the key is resolved from OpenBao by the
CLI's own source, as in production).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import test_ftf_0705 as t5  # noqa: E402
from workers.deploy.__main__ import main  # noqa: E402


class FixedSecret:
    def resolve(self, reference: str) -> str:
        return os.environ["FTF1003_TEST_API_KEY"]


if __name__ == "__main__":
    options = {}
    if "FTF1003_ENGINE_COMMAND" in os.environ:
        options["engine_command"] = json.loads(os.environ["FTF1003_ENGINE_COMMAND"])
    if os.environ.get("FTF1003_NO_ENGINE_IDENTITY") == "1":
        # a host without the pinned engine environment (a developer box): the identity check is
        # skipped HERE only; CI installs the engine environment and runs the real check
        options["validate"] = lambda compiled: None
    host = t5.Host()
    run_dir = os.path.realpath(os.environ.get("SOVRA_SERVING_RUN_DIR", "/work"))
    host.work_dirs.add(run_dir)
    host.existing.add(run_dir)
    raise SystemExit(
        main(
            sys.argv[1:],
            host=host,
            object_store=t5.Store(),
            # the fixed test key when one is given; otherwise the CLI's real OpenBao source
            secrets_source=FixedSecret() if "FTF1003_TEST_API_KEY" in os.environ else None,
            controller_options=options,
        )
    )
