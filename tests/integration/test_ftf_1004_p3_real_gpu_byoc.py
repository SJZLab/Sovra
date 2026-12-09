#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1004-P3 owed on real hardware (docs/certifications/gpu-owed.md): the pinned vLLM engine in
a BYOC serving pod on a real NVIDIA GPU node, started by the real `serving start` with
SOVRA_SERVING_PROVIDER=byoc_kubernetes, loading an approved base and its approved LoRA adapters
from the read-only weights claim and serving each adapter on its own route.

What only this run can show (the CI proof's pod runs a stand-in engine that applies no weights):
the pinned vLLM 0.34.0 loads the base and every adapter from the claim; `/v1/models` lists each
adapter as a child of the base; each adapter route's greedy answer differs from the base's and
from every other adapter's (the pod's own adapter probe reaches Ready). Still NOT shown, here or
anywhere: that a route's output equals an approved reference output (FTF-1004-F1).

Run on an operator cluster with a GPU node pool, the NVIDIA device plugin, an admitted namespace
(FTF-0805), the weights claim holding the approved model AND the approved adapters at their
recorded locations, the endpoint-key Secret and a declared client pod that has python:
  export SOVRA_DATABASE_URL=... SOVRA_APP_DB_PASSWORD=... SOVRA_OPENBAO_ADDR=... SOVRA_OPENBAO_TOKEN=...
  export SOVRA_JOB_IDENTITY_KEY_REF=openbao://...  SOVRA_SERVING_PROVIDER=byoc_kubernetes
  export SOVRA_SERVING_BYOC_*=...  (as tests/integration/test_ftf_1003_p4_real_gpu_byoc.py: the
         serving image WITH the pinned engine environment, GPU count 1)
  export SOVRA_SERVING_PORT=8100 SOVRA_SERVING_ENGINE_PORT=8000
  export SOVRA_FTF1003_ORG=... SOVRA_FTF1003_PROJECT=... SOVRA_FTF1003_MODEL_VERSION=...
  export SOVRA_FTF1004_ADAPTER_VERSIONS=<route name>=<approved adapter version id>,<name>=<id>
  export SOVRA_FTF1003_CLIENT=<namespace>/<pod> SOVRA_FTF1003_API_KEY=<the Secret's key>
  uv run --no-sync python3 tests/integration/test_ftf_1004_p3_real_gpu_byoc.py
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
    "SOVRA_FTF1004_ADAPTER_VERSIONS",
    "SOVRA_FTF1003_CLIENT",
    "SOVRA_FTF1003_API_KEY",
)
BASE = "support-agent-v7"
SERVING = {
    "served_model_name": BASE,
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
    "max_lora_rank": 64,
}
FAILURES: list[str] = []
ROUTES = """
import json, sys, urllib.request
url, key = json.loads(sys.stdin.readline())
def call(path, body=None):
    r = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode())
    r.add_header("Authorization", "Bearer " + key)
    r.add_header("Content-Type", "application/json")
    return json.loads(urllib.request.urlopen(r, timeout=600).read())
listed = {m["id"]: m.get("parent") for m in call("/v1/models")["data"]}
answers = {}
for route in listed:
    body = {"model": route, "messages": [{"role": "user", "content": "Reply with one short sentence."}], "max_tokens": 16, "temperature": 0, "seed": 0}
    answers[route] = call("/v1/chat/completions", body)["choices"][0]["message"]["content"]
print(json.dumps({"listed": listed, "answers": answers}))
"""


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
    answers = [d for d in lines if "status" in d]
    return done.returncode, (answers[-1] if answers else {})


def routes(url: str) -> dict:
    """The listing and one answer per route, read from the declared client. The script is the
    command; the address and the key go in on stdin, never on a command line."""
    namespace, pod = os.environ["SOVRA_FTF1003_CLIENT"].split("/", 1)
    context = os.environ["SOVRA_SERVING_BYOC_CONTEXT"]
    done = subprocess.run(
        [
            "kubectl",
            "--context",
            context,
            "-n",
            namespace,
            "exec",
            "-i",
            pod,
            "--",
            "python",
            "-c",
            ROUTES,
        ],
        input=json.dumps([url, os.environ["SOVRA_FTF1003_API_KEY"]]) + "\n",
        capture_output=True,
        text=True,
        timeout=900,
    )
    try:
        return dict(json.loads(done.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return {}


def main() -> None:
    for name in INPUTS:
        if not os.environ.get(name):
            blocked(f"{name} is not set")
    context = os.environ["SOVRA_SERVING_BYOC_CONTEXT"]
    nodes = subprocess.run(
        ["kubectl", "--context", context, "get", "nodes", "-o", "json"],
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
    versions = dict(
        pair.split("=", 1) for pair in os.environ["SOVRA_FTF1004_ADAPTER_VERSIONS"].split(",")
    )
    config = Path(tempfile.mkdtemp()) / "serving.json"
    config.write_text(
        json.dumps({**SERVING, "adapters": list(versions), "adapter_versions": versions})
    )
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
        "real-gpu-byoc-lora",
        "--config",
        str(config),
    )
    check(
        f"the pinned engine reached Ready in the BYOC pod with the base and every adapter ({started.get('status')} {started.get('code')})",
        rc == 0 and started.get("status") == "STARTED",
    )
    deployment = started.get("deployment") or {}
    if started.get("status") == "STARTED":
        seen = routes("http://" + deployment["endpoint"])
        check(
            f"the Service lists the base and each adapter as its child ({seen.get('listed')})",
            seen.get("listed") == {BASE: None, **dict.fromkeys(versions, BASE)},
        )
        answers = seen.get("answers", {})
        check(
            f"each adapter route answers differently from the base and from each other ({answers})",
            len(answers) == len(versions) + 1 and len(set(answers.values())) == len(answers),
        )
        rc, stopped = cli("stop", *scope, "--deployment-id", deployment["id"])
        check(
            f"stop -> TERMINATED, objects verified gone, lease released ({stopped.get('status')})",
            rc == 0 and stopped.get("status") == "TERMINATED",
        )
    if FAILURES:
        sys.exit(1)
    print(
        "FTF-1004-P3 real GPU (BYOC): the pinned engine served the base and its adapters from the claim, each on its own route"
    )


if __name__ == "__main__":
    main()
