"""Runs the real `python -m workers.deploy` entry (FTF-1003-P2) as its own process with FTF-0705's
recorded host double in place of the real GPU host probes (CLAUDE.md "GPU evidence until release":
the GPU-present path on a simulated GPU). Everything else is real: the database, the lease store,
the trainer facts (FTF-0802-F1), the controller, the engine process and its signals. Usage: the
CLI's own arguments, plus the environment variable FTF1003_ENGINE_COMMAND (a JSON list) to name the
engine command, and FTF1003_TEST_API_KEY for a fixed endpoint key (without it the key is resolved
from OpenBao by the CLI's own source, as in production); FTF1003_COMPUTE_APPS / FTF1003_GPU_LIST
(raw nvidia-smi stdout) script the two termination queries instead of deriving them.

`ServingHost` also answers the two nvidia-smi queries a local terminate makes (FTF-0802-F1): the
device list (`--query-gpu=uuid`) is the recorded host's own nvidia-smi devices, and the compute
apps (`--query-compute-apps=gpu_uuid,pid`) list every engine recorded in the run directory that
is still alive, on the device its environment names, so a release is only possible once the
engine is really gone.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import test_ftf_0705 as t5  # noqa: E402
from workers.deploy.__main__ import main  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

GPU_QUERY = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
APPS_QUERY = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader")
_GPU_UUID = re.compile(r"GPU-[0-9A-Fa-f-]+")


def _engine_device(pid: int) -> str | None:
    """The device the engine was given (its CUDA_VISIBLE_DEVICES), read from /proc."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for entry in raw.split(b"\0"):
        if entry.startswith(b"CUDA_VISIBLE_DEVICES="):
            return entry.split(b"=", 1)[1].decode("ascii", "replace") or None
    return None


class ServingHost:
    """The recorded host (`base`) plus the two termination queries (simulated nvidia-smi).

    `gpus` / `apps`, when set to an `nv.CommandResult`, override the derived answers (a test
    scripts a device absent from this host, a busy device or an unreadable probe)."""

    def __init__(self, base: Any, run_dir: str | Path | None = None) -> None:
        self.base = base
        self.run_dir = None if run_dir is None else Path(run_dir)
        self.gpus: Any = None
        self.apps: Any = None
        self.termination_calls: list[tuple[str, ...]] = []

    def live_engines(self) -> list[tuple[int, str | None]]:
        """(pid, device) of every engine recorded in the run directory that is still alive."""
        found: list[tuple[int, str | None]] = []
        if self.run_dir is None or not self.run_dir.is_dir():
            return found
        for path in sorted(self.run_dir.glob("*.json")):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid, start = doc.get("engine_pid"), doc.get("engine_start_time")
            if isinstance(pid, int) and isinstance(start, int) and vc._alive(pid, start):
                found.append((pid, _engine_device(pid)))
        return found

    def run(self, argv: Any, timeout: float) -> Any:
        argv = tuple(argv)
        if argv == GPU_QUERY:
            self.termination_calls.append(argv)
            if self.gpus is not None:
                return self.gpus
            listed = self.base.run(("nvidia-smi",), timeout)
            if listed.returncode != 0:
                return listed
            uuids = _GPU_UUID.findall(listed.stdout)
            return t5.nv.CommandResult(0, "".join(f"{u}\n" for u in uuids), "")
        if argv == APPS_QUERY:
            self.termination_calls.append(argv)
            if self.apps is not None:
                return self.apps
            listed = self.base.run(("nvidia-smi",), timeout)
            uuids = _GPU_UUID.findall(listed.stdout) if listed.returncode == 0 else []
            rows = [
                f"{device or (uuids[0] if uuids else 'GPU-unknown')}, {pid}\n"
                for pid, device in self.live_engines()
            ]
            return t5.nv.CommandResult(0, "".join(rows), "")
        return self.base.run(argv, timeout)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)


class FixedSecret:
    def resolve(self, reference: str) -> str:
        return os.environ["FTF1003_TEST_API_KEY"]

    def deployment_key(self, reference: str, deployment_id: str) -> tuple[str, str]:
        head, _, field = reference.rpartition("/")
        return f"{head}/deployments/{deployment_id}/{field}", self.resolve(reference)

    def delete(self, reference: str) -> None:
        return None


def ftf_1005_problems(report: Any) -> list[str]:
    """FTF-1005's real-engine row, as checks on one fresh probe round (a new ServingHealthChecks):
    ready with code `ready`, nothing unsafe, and every PROBE_STEPS step ran in order -- the native
    health discrimination and the inference smoke included. Empty means the row holds."""
    from workers.deploy.adapters.vllm_adapter.serving_health_checks import PROBE_STEPS

    problems = []
    if not (report.live and report.ready):
        problems.append(f"not live and ready ({report.live}, {report.ready})")
    if report.code != "ready":
        problems.append(f"code {report.code}")
    if report.unsafe:
        problems.append("unsafe")
    ran = tuple(step for step, _ in report.steps)
    if ran != PROBE_STEPS:
        problems.append(f"steps {ran}")
    return problems


if __name__ == "__main__":
    options = {}
    if "FTF1003_ENGINE_COMMAND" in os.environ:
        options["engine_command"] = json.loads(os.environ["FTF1003_ENGINE_COMMAND"])
    if os.environ.get("FTF1003_NO_ENGINE_IDENTITY") == "1":
        # a host without the pinned engine environment (a developer box): the identity check is
        # skipped HERE only; CI installs the engine environment and runs the real check
        options["validate"] = lambda compiled: None
    base = t5.Host()
    run_dir = os.path.realpath(os.environ.get("SOVRA_SERVING_RUN_DIR", "/work"))
    base.work_dirs.add(run_dir)
    base.existing.add(run_dir)
    host = ServingHost(base, run_dir)
    # a proof may script the termination queries' answers (a busy device, a foreign device)
    if "FTF1003_COMPUTE_APPS" in os.environ:
        host.apps = t5.nv.CommandResult(0, os.environ["FTF1003_COMPUTE_APPS"], "")
    if "FTF1003_GPU_LIST" in os.environ:
        host.gpus = t5.nv.CommandResult(0, os.environ["FTF1003_GPU_LIST"], "")
    gateway_options: dict[str, Any] = {}
    if os.environ.get("FTF1006_TEST_GATEWAY_PORT"):
        # FTF-1006-P3a-F2 (ADV-4): the live proof's LiteLLM proxy listens on loopback, which the
        # production default policy refuses; HERE only, the gateway calls of this process (the
        # unregister that ends a start) get a policy admitting that one loopback port
        import ipaddress

        from packages.security.url_policy import ConnectionPolicy

        gateway_options["policy"] = ConnectionPolicy(
            name="ftf1006-test-loopback-gateway",
            allowed_schemes=frozenset({"https"}),
            allowed_ports=frozenset({int(os.environ["FTF1006_TEST_GATEWAY_PORT"])}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
        )
    raise SystemExit(
        main(
            sys.argv[1:],
            host=host,
            object_store=t5.Store(),
            # the fixed test key when one is given; otherwise the CLI's real OpenBao source
            secrets_source=FixedSecret() if "FTF1003_TEST_API_KEY" in os.environ else None,
            controller_options=options,
            gateway_options=gateway_options,
        )
    )
