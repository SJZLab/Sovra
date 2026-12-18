#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment,no-untyped-call"
# ruff: noqa: E501
"""FTF-1006-P2b real proof, pod placement: tool-call compatibility validation in the BYOC serving
pod on a real kind + Calico cluster, started by the real `python -m workers.deploy serving start`
on real PostgreSQL.

Needs docker, kind, kubectl, the OpenBao binary and Postgres (the `byoc-tool-serving-integration`
job; the same pinned tools as FTF-1003-P4's kind proof, whose cluster, image and namespace helpers
are imported unchanged, through FTF-1004-P3's harness). Run as CI does:
  uv run python3 tests/integration/test_ftf_1006_p2b_byoc_tools.py

- positive, through the REAL command and the REAL store (tests/tasks/ftf_1004_byoc_harness.py:
  the entry's own `main` with only the pod's command replaced, because the test image holds no
  pinned engine): `serving start` of a version with a recorded parser is admitted by the real
  FTF-0805 admission (the pod spec is unchanged), the pod confirms the record against the
  template on the read-only claim, launches the engine with that parser and reaches Ready only
  after the tool-call round trip; from the declared client a tool request through the Service
  gets a structured call; `serving status` is ready and says `tool_calls: served`; `serving
  stop` leaves no object and releases the lease;
- a version with NO recorded parser is served without tool calls (`tool_calls: not_served`; a
  client's tool request is not served);
- negative, through the same command: a parser supplied by the caller and another organization's
  version are REFUSED with no Job and no record. A recorded parser the files on the claim do not
  derive can only be seen where the files are: the POD refuses it with its typed code
  `tool_parser_mismatch` before the engine is launched (FAILED, never Ready, objects gone). An
  engine that answers the auto call as text (a wrong parser behind a forced call) never reads
  Ready.

The engine in the pod is the STAND-IN (the tool protocol only). What the pinned engine's parser
makes of a real model's output on a GPU node is owed
(tests/integration/test_ftf_1006_p2b_real_gpu.py). NOT proven here: the LiteLLM half of FTF-1006.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


k3 = _load("ftf1004p3i_for_1006p2b", "tests/integration/test_ftf_1004_p3_byoc_lora.py")
local = _load("ftf1006p2bi_for_byoc", "tests/integration/test_ftf_1006_p2b_tool_serving.py")
from workers.deploy import byoc_serving as bs  # noqa: E402

p4i = k3.p4i

FAILURES: list[str] = []
# the approved model directories onto the claim, as they are
COPY_MODELS = "import shutil; shutil.copytree('/fixture/models', '/weights/models')"


def check(case: str, description: str, ok: object) -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {case}: {description}", flush=True)
    if not ok:
        FAILURES.append(f"{case}: {description}")


def start(
    env: dict[str, str], key: str, version: Any, mode: str = "serve", extra: dict | None = None
) -> tuple[int, dict[str, Any], list]:
    config = Path(tempfile.mkdtemp()) / "serving.json"
    config.write_text(json.dumps({**p4i.p2i.SERVING, **(extra or {})}))
    return k3.command(
        [
            "start",
            "--organization-id",
            p4i.ORG,
            "--project-id",
            p4i.PROJECT,
            "--model-version-id",
            str(version),
            "--deployment-key",
            key,
            "--config",
            str(config),
        ],
        env,
        mode,
    )


def tool_request(url: str) -> dict[str, Any]:
    """One tool request through the Service, from the declared client: the HTTP status and the
    structured call (name and parsed arguments), if any."""
    tools = json.dumps(local.tcv._tools())
    return k3.from_client(
        "import json, urllib.request, urllib.error\n"
        f"key = {p4i.KEY!r}\n"
        f"url = {url!r}\n"
        f"tools = json.loads({tools!r})\n"
        "body = {'model': 'support-agent-v7', 'tools': tools, 'tool_choice': 'auto', 'max_tokens': 64,\n"
        "        'messages': [{'role': 'user', 'content': 'What is the status of order A-17? Include its history.'}]}\n"
        "r = urllib.request.Request(url + '/v1/chat/completions', data=json.dumps(body).encode())\n"
        "r.add_header('Authorization', 'Bearer ' + key)\n"
        "r.add_header('Content-Type', 'application/json')\n"
        "try:\n"
        "    answer = json.loads(urllib.request.urlopen(r, timeout=20).read())\n"
        "    calls = answer['choices'][0]['message'].get('tool_calls') or [{}]\n"
        "    function = calls[0].get('function', {})\n"
        "    print(json.dumps({'status': 200, 'name': function.get('name'),\n"
        "                      'arguments': json.loads(function.get('arguments', 'null'))}))\n"
        "except urllib.error.HTTPError as exc:\n"
        "    print(json.dumps({'status': exc.code}))\n"
    )


def scope(row: dict[str, Any]) -> list[str]:
    return [
        "--organization-id",
        p4i.ORG,
        "--project-id",
        p4i.PROJECT,
        "--deployment-id",
        row["id"],
    ]


def diagnose() -> None:
    print(p4i.k("-n", p4i.NS, "get", "jobs,pods", "-o", "wide", check_rc=False).stdout)
    print(
        p4i.k(
            "-n", p4i.NS, "logs", "-l", "sovra.io/organization-id", "--tail=80", check_rc=False
        ).stdout
    )


def served(owner: Any, env: dict[str, str], ids: dict[str, Any]) -> None:
    rc, answer, _lines = start(env, "byoc-tools", ids["tools"])
    check(
        "serve",
        f"the real command starts a version with a recorded parser: STARTED, exit 0 ({rc} {answer.get('status')} {answer.get('code')})",
        rc == 0 and answer.get("status") == "STARTED",
    )
    row = answer.get("deployment") or {}
    if answer.get("status") != "STARTED":
        diagnose()
        return
    lease = row["provider_ref"]
    p4i.report_timings("byoc-tools", lease)
    name = row["endpoint"].split(".")[0]
    seen = tool_request(f"http://{name}.{p4i.NS}.svc:8100")
    check(
        "serve",
        f"from the declared client a tool request through the Service gets a structured call ({seen})",
        seen
        == {
            "status": 200,
            "name": local.tcv.TOOL_NAME,
            "arguments": {"order_id": "A-17", "include_history": True},
        },
    )
    pod = p4i.pod_of(lease)
    spec = json.loads(p4i.k("-n", p4i.NS, "get", pod, "-o", "json").stdout)["spec"]
    command = spec["containers"][0]["command"]
    plan = json.loads("".join(command[i + 1] for i, a in enumerate(command) if a == "--plan-part"))
    claims = [v for v in spec["volumes"] if "persistentVolumeClaim" in v]
    check(
        "serve",
        f"the admitted pod's plan carries the recorded parser and nothing else changed on the pod: one claim, read-only ({plan.get('tool_call_parser')} {claims})",
        plan.get("tool_call_parser") == "hermes"
        and "tool_call_parser" not in plan["request"]
        and claims
        == [
            {
                "name": "weights",
                "persistentVolumeClaim": {"claimName": "sovra-weights", "readOnly": True},
            }
        ],
    )
    rc, answer, _lines = k3.command(["status", *scope(row)], env)
    check(
        "serve",
        f"the real command: status ready, tool_calls served ({rc} {answer.get('observed_state')} {answer.get('tool_calls')})",
        rc == 0
        and answer.get("observed_state") == "ready"
        and answer.get("tool_calls") == "served",
    )
    rc, answer, _lines = k3.command(["stop", *scope(row)], env)
    check(
        "serve",
        f"the real command: stop -> TERMINATED, no object left, lease released ({rc} {answer.get('status')})",
        rc == 0
        and answer.get("status") == "TERMINATED"
        and p4i.objects_for(lease) == []
        and p4i.lease_released(owner, lease),
    )


def unrecorded(owner: Any, env: dict[str, str], ids: dict[str, Any]) -> None:
    rc, answer, _lines = start(env, "byoc-unrecorded", ids["unrecorded"])
    check(
        "unrecorded",
        f"a version with no recorded parser starts ({rc} {answer.get('status')} {answer.get('code')})",
        rc == 0 and answer.get("status") == "STARTED",
    )
    row = answer.get("deployment") or {}
    if answer.get("status") != "STARTED":
        diagnose()
        return
    lease = row["provider_ref"]
    name = row["endpoint"].split(".")[0]
    seen = tool_request(f"http://{name}.{p4i.NS}.svc:8100")
    check(
        "unrecorded",
        f"a client's tool request is not served, although the template on the claim renders tools ({seen})",
        seen.get("status") not in (200, None),
    )
    rc, answer, _lines = k3.command(["status", *scope(row)], env)
    check(
        "unrecorded",
        f"status says tool_calls not_served ({rc} {answer.get('tool_calls')})",
        rc == 0 and answer.get("tool_calls") == "not_served",
    )
    rc, answer, _lines = k3.command(["stop", *scope(row)], env)
    check(
        "unrecorded",
        f"stop -> TERMINATED, no object left, lease released ({rc} {answer.get('status')})",
        rc == 0
        and answer.get("status") == "TERMINATED"
        and p4i.objects_for(lease) == []
        and p4i.lease_released(owner, lease),
    )


def negative(owner: Any, env: dict[str, str], ids: dict[str, Any]) -> None:
    before = k3.jobs()
    for key, version, extra, code in (
        ("n-supplied", ids["tools"], {"tool_call_parser": "hermes"}, "serving_flag_not_allowed"),
        (
            "n-supplied-flag",
            ids["tools"],
            {"enable_auto_tool_choice": True},
            "serving_flag_not_allowed",
        ),
        ("n-tenant", ids["org2_tools"], None, "model_version_not_found"),
    ):
        rc, answer, _lines = start(env, key, version, extra=extra)
        check(
            "refused",
            f"{key}: REFUSED {code}, exit 3, no Job, no record ({rc} {answer.get('status')} {answer.get('code')})",
            rc == 3
            and (answer.get("status"), answer.get("code")) == ("REFUSED", code)
            and k3.jobs() == before
            and k3.rows(owner, key) == 0,
        )
    # a record the files on the claim do not derive: only the pod can see it
    rc, answer, lines = start(env, "n-mismatch", ids["wrong"])
    lease = (answer.get("deployment") or {}).get("provider_ref", "")
    check(
        "pod-refused",
        f"n-mismatch: the pod refuses with its typed code tool_parser_mismatch: FAILED, never ready ({rc} {answer.get('status')} {answer.get('code')})",
        rc != 0
        and (answer.get("status"), answer.get("code")) == ("FAILED", "tool_parser_mismatch")
        and not any(e.get("event") == "ready" for e in lines),
    )
    if lease:
        check(
            "pod-refused",
            "n-mismatch: objects gone and the lease released",
            p4i.objects_for(lease) == [] and p4i.lease_released(owner, lease),
        )
    # an engine whose parser does not parse the auto call: never Ready.
    # FTF-1006-P2b-A2-F1 (Law 15: 60 s before, the stand-in pod's own 30 s deadline ending first):
    # every margin at its default (30 s buffer, a 55 s probe round, 30 s stop grace, one poll),
    # only the controller's startup timeout shortened from 900 s to 240 s (the margin is absolute,
    # so the two deadlines keep their default order). The pod's deadline is the absolute one in its
    # plan, never the stand-in's own: the schedule and pull come out of its budget, it ends first,
    # and the controller records the pod's own code well inside its 240 s.
    short = {**env, "SOVRA_SERVING_STARTUP_TIMEOUT_S": "240"}
    short.pop("SOVRA_SERVING_POD_DEADLINE_BUFFER_S", None)
    derived = bs.settings_from_environment(short)
    began = time.monotonic()
    rc, answer, lines = start(short, "n-text-auto", ids["tools"], mode="tool_text_auto")
    took = time.monotonic() - began
    lease = (answer.get("deployment") or {}).get("provider_ref", "")
    check(
        "wrong-parser",
        f"at the default buffer the pod's deadline is set ahead of the controller's close by "
        f"its margin ({derived.pod_deadline_buffer_s} {derived.pod_deadline_margin_s})",
        derived.pod_deadline_buffer_s == 30.0
        and derived.pod_deadline_margin_s == 30.0 + 55.0 + 30.0 + derived.poll_interval_s,
    )
    check(
        "wrong-parser",
        # FTF-1006-P2b-A2 (Law 15: `startup_timeout` before): the round trip's own code
        f"an engine that answers the auto call as text never reads Ready: FAILED tool_call_in_text, the pod's own ending read before the controller's 240 s ({rc} {answer.get('status')} {answer.get('code')} after {took:.0f} s)",
        rc != 0
        and (answer.get("status"), answer.get("code")) == ("FAILED", "tool_call_in_text")
        and not any(e.get("event") == "ready" for e in lines)
        and took < 240.0,
    )
    if lease:
        check(
            "wrong-parser",
            "objects gone and the lease released",
            p4i.objects_for(lease) == [] and p4i.lease_released(owner, lease),
        )


def main() -> int:
    from app.artifacts.local_artifact_resolver import resolve_local_artifact

    fx = p4i.p1.Fixture()
    owner, bao = p4i.b804.start_backends(Path(tempfile.mkdtemp(prefix="ftf1006p2b-")))
    env = {**os.environ, **p4i.b804.BACKEND_ENV}
    try:
        digest = "sha256:" + resolve_local_artifact(fx.root, fx.model_uri).manifest_sha256
        fixture = type(
            "F",
            (),
            {
                "root": fx.root,
                "model_uri": fx.model_uri,
                "base": fx.base,
                "artifact": type("A", (), {"registry_weights_digest": digest})(),
            },
        )()
        ids = p4i.p2i.seed(owner, fixture)
        local.seed_tools(owner, fx, ids)
        p4i.ORG, p4i.PROJECT, p4i.VERSION = str(ids["org1"]), str(ids["p1"]), str(ids["tools"])
        p4i.WEIGHT_CLAIMS = {"sovra-weights": COPY_MODELS}
        p4i.create_cluster()
        image = p4i.build_image(fx)
        allowed, denied = p4i.prepare(image)
        real = k3.cli_env(env, image, allowed, denied)
        served(owner, real, ids)
        unrecorded(owner, real, ids)
        negative(owner, real, ids)
    finally:
        p4i.npt.delete_cluster(p4i.CLUSTER)
        p4i.sh("docker", "rm", "-f", p4i.REGISTRY, check_rc=False)
        bao.terminate()
        bao.wait(timeout=30)
        fx.close()
    failures = FAILURES + list(p4i.FAILURES) + list(p4i.b804._failures) + list(p4i.p2i.FAILURES)
    if failures:
        print(f"\nFTF-1006-P2b BYOC tool-call integration: {len(failures)} FAILED")
        for failure in failures:
            print("  -", failure)
        return 1
    print("\nFTF-1006-P2b BYOC tool-call integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
