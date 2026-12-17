#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1003-P4 owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine in a
BYOC serving pod on a real NVIDIA GPU node, started by the real `serving start` with
SOVRA_SERVING_PROVIDER=byoc_kubernetes, serving the approved digest-verified model through the
bounded front to a declared client, under load, then stopped with every object gone.

Run on an operator cluster with a GPU node pool, the NVIDIA device plugin, an admitted namespace
(FTF-0805), the weights claim holding the approved model, the endpoint-key Secret and a declared
client pod that has python:
  export SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=...
  export SOVRA_JOB_IDENTITY_KEY_REF=openbao://...  SOVRA_SERVING_PROVIDER=byoc_kubernetes
  export SOVRA_SERVING_BYOC_*=...  (context, namespace, image -- the serving image WITH the pinned
         engine environment -- weights claim, key Secret, client labels, max serving seconds,
         service account, job labels, probe image, allowed/denied egress, GPU count 1)
  export SOVRA_SERVING_PORT=8100 SOVRA_SERVING_ENGINE_PORT=8000
  export SOVRA_FTF1003_ORG=... SOVRA_FTF1003_PROJECT=... SOVRA_FTF1003_MODEL_VERSION=...
  export SOVRA_FTF1003_CLIENT=<namespace>/<pod> SOVRA_FTF1003_API_KEY=<the Secret's key>
  uv run --no-sync python3 tests/integration/test_ftf_1003_p4_real_gpu_byoc.py
Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no GPU node or a missing input); never skipped.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
INPUTS = (
    "SOVRA_DATABASE_URL",
    "SOVRA_JOB_IDENTITY_KEY_REF",
    "SOVRA_SERVING_BYOC_CONTEXT",
    "SOVRA_SERVING_BYOC_NAMESPACE",
    "SOVRA_SERVING_BYOC_IMAGE",
    "SOVRA_FTF1003_ORG",
    "SOVRA_FTF1003_PROJECT",
    "SOVRA_FTF1003_MODEL_VERSION",
    "SOVRA_FTF1003_CLIENT",
    "SOVRA_FTF1003_API_KEY",
)
SERVING = {
    "served_model_name": "support-agent-v7",
    "max_model_len": 2048,
    "max_num_seqs": 2,
    "max_num_queued_reqs": 4,
    "max_request_bytes": 65536,
    "max_output_tokens": 256,
    "max_response_s": 120,
    "gpu_memory_utilization": 0.8,
    "dtype": "bfloat16",
    "tensor_parallel_size": 1,
    "seed": 7,
}
FAILURES: list[str] = []


def check(description: str, ok: object) -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {description}", flush=True)
    if not ok:
        FAILURES.append(description)


def blocked(reason: str) -> None:
    print(f"BLOCKED_EXTERNAL: {reason}")
    sys.exit(2)


def cli(*args: str) -> tuple[int, dict]:
    done = subprocess.run(
        [sys.executable, "-m", "workers.deploy", "serving", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (lines[-1] if lines else {})


def from_client(script: str, payload: object) -> str:
    """Run `script` in the declared client pod. The script is the command; `payload` (the address
    and the key) goes in on stdin as one JSON line, never on a command line (FTF-1003-P4-A8)."""
    namespace, pod = os.environ["SOVRA_FTF1003_CLIENT"].split("/", 1)
    done = subprocess.run(
        [
            "kubectl",
            "--context",
            os.environ["SOVRA_SERVING_BYOC_CONTEXT"],
            "-n",
            namespace,
            "exec",
            "-i",
            pod,
            "--",
            "python",
            "-c",
            script,
        ],
        input=json.dumps(payload) + "\n",
        capture_output=True,
        text=True,
        timeout=900,
    )
    return done.stdout


LOAD = """
import json, sys, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
url, key = json.loads(sys.stdin.readline())
body = json.dumps({"model": "support-agent-v7", "messages": [{"role": "user", "content": "Count to fifty in words."}], "max_tokens": 256}).encode()
def one(_):
    r = urllib.request.Request(url + "/v1/chat/completions", data=body, method="POST", headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=600) as a:
            a.read(); return a.status
    except urllib.error.HTTPError as e:
        return e.code
with ThreadPoolExecutor(12) as pool:
    print(json.dumps(sorted(pool.map(one, range(12)))))
"""


def main() -> None:
    for name in INPUTS:
        if not os.environ.get(name):
            blocked(f"{name} is not set")
    nodes = subprocess.run(
        [
            "kubectl",
            "--context",
            os.environ["SOVRA_SERVING_BYOC_CONTEXT"],
            "get",
            "nodes",
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        items = json.loads(nodes.stdout).get("items", [])
    except ValueError:
        items = []
    if not any(
        str(n.get("status", {}).get("allocatable", {}).get("nvidia.com/gpu", "0")) not in ("0", "")
        for n in items
    ):
        blocked("no node advertises nvidia.com/gpu")
    config = Path(tempfile.mkdtemp()) / "serving.json"
    config.write_text(json.dumps(SERVING))
    scope = [
        "--organization-id",
        os.environ["SOVRA_FTF1003_ORG"],
        "--project-id",
        os.environ["SOVRA_FTF1003_PROJECT"],
    ]
    rc, started = cli(
        "start",
        *scope,
        "--model-version-id",
        os.environ["SOVRA_FTF1003_MODEL_VERSION"],
        "--deployment-key",
        "real-gpu-byoc",
        "--config",
        str(config),
    )
    check(
        f"the pinned engine reached ready in the BYOC pod on a GPU node ({started})",
        rc == 0 and started.get("status") == "STARTED",
    )
    deployment = started.get("deployment") or {}
    if started.get("status") == "STARTED":
        url = "http://" + deployment["endpoint"]
        statuses = json.loads(from_client(LOAD, [url, os.environ["SOVRA_FTF1003_API_KEY"]]) or "[]")
        check(
            f"front load from the declared client: served or the front's typed 503 ({statuses})",
            bool(statuses) and set(statuses) <= {200, 503} and 200 in statuses,
        )
        rc, stopped = cli("stop", *scope, "--deployment-id", deployment["id"])
        check(
            f"stop -> TERMINATED, objects verified gone, lease released ({stopped})",
            rc == 0 and stopped.get("status") == "TERMINATED",
        )
    if FAILURES:
        sys.exit(1)
    print(
        "FTF-1003-P4 real GPU (BYOC): the pinned engine served through the front on a GPU node and stopped cleanly"
    )


if __name__ == "__main__":
    main()
