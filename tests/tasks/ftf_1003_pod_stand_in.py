"""TEST-ONLY entry for the FTF-1003-P4 proofs (never imported by production code).

Runs the PRODUCTION pod runner (`workers.deploy.serving_pod.run_pod`: the verified compile that
must reproduce the recorded plan, the bounded front, the supervision and the stop) with two
injected test arguments: the stand-in engine (tests/tasks/ftf_1003_stand_in_engine.py) as the
launcher, and no installed-engine identity check (the stand-in is not the pinned engine). The
production `python -m workers.deploy serving pod` passes the pinned engine and the identity check;
the kind proof also runs THAT entry on the same image and shows it refusing (no pinned engine).

Usage: python ftf_1003_pod_stand_in.py --plan-part <chunk>... [--mode serve|exit|...]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (  # noqa: E402
    HttpEngineProbe,
)
from workers.deploy.serving_pod import (  # noqa: E402
    API_KEY_ENV,
    TERMINATION_MESSAGE_PATH,
    parse_plan,
    run_pod,
    write_termination_message,
)

STAND_IN = Path(__file__).resolve().parent / "ftf_1003_stand_in_engine.py"


def stand_in_launcher(
    mode: str,
) -> Callable[[Sequence[str], Mapping[str, str], Path], subprocess.Popen[bytes]]:
    def launch(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, str(STAND_IN), mode, *argv],
            env=dict(env),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    return launch


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan-part", action="append", required=True)
    parser.add_argument("--mode", default="serve")
    parser.add_argument("--probe-interval", type=float, default=0.2)
    parser.add_argument("--startup-timeout", type=float, default=30.0)
    # in a cluster, Kubernetes' own path; a local run points it into its scratch directory
    parser.add_argument("--termination-log", default=TERMINATION_MESSAGE_PATH)
    args = parser.parse_args()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    run_dir = Path(os.environ.get("TMPDIR", "/tmp")) / "serving"  # noqa: S108
    return run_pod(
        parse_plan("".join(args.plan_part)),
        api_key=os.environ.get(API_KEY_ENV, ""),
        validate=lambda compiled: None,
        launch=stand_in_launcher(args.mode),
        probe=HttpEngineProbe(),
        stop=stop,
        run_dir=run_dir,
        events=lambda event: print(
            json.dumps({"event": event.kind, **event.fields}, sort_keys=True), file=sys.stderr
        ),
        emit=lambda document: print(json.dumps(dict(document), sort_keys=True), flush=True),
        final=lambda document: write_termination_message(document, args.termination_log),
        probe_interval_s=args.probe_interval,
        startup_timeout_s=args.startup_timeout,
        stop_grace_s=2.0,
    )


if __name__ == "__main__":
    raise SystemExit(main())
