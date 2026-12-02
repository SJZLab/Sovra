#!/usr/bin/env python3
# mypy: disable-error-code="misc"
"""FTF-1005 -- serving health checks: the liveness/readiness adapter around the pinned vLLM engine.

Acceptance: "Own liveness/readiness adapter uses real supported native health plus loaded-model
inference smoke."
Negative: "Process alive is not model-ready; assumed unsupported native endpoint cannot pass health
checks."

The engine here is a real HTTP server on a loopback port that answers per mode (a SIMULATED engine:
real pinned-engine health on a GPU is owed on real hardware, docs/certifications/gpu-owed.md).

Run: uv run python3 tests/tasks/test_ftf_1005.py
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_health_checks as shc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-1005"
SERVED = "support-agent-v7"
KEY = "k-ftf1005-" + "0123456789abcdef"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def good_answer(body: dict[str, Any], **change: Any) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "id": "chatcmpl-1",
        "model": body["model"],
        "choices": [
            {
                "index": 0,
                "finish_reason": "length",
                "message": {"role": "assistant", "content": "x"},
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
    }
    answer.update(change)
    return answer


def serve(**mode: Any) -> tuple[HTTPServer, str, list[Any]]:
    seen: list[Any] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def _send(self, status: int, body: object) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _auth(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {KEY}"

        def do_GET(self) -> None:  # noqa: N802
            seen.append(("GET", self.path))
            if self.path == "/health":
                self._send(mode.get("health", 200), {})
            elif self.path == "/v1/models":
                if not self._auth() and not mode.get("no_auth"):
                    self._send(401, {})
                else:
                    self._send(200, {"data": [{"id": i} for i in mode.get("ids", [SERVED])]})
            elif mode.get("catch_all"):
                self._send(200, {})
            else:
                self._send(404, {})

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(("POST", self.path, body))
            if self.path != "/v1/chat/completions" or not self._auth():
                self._send(401, {})
            elif "chat" in mode:
                self._send(*mode["chat"](body))
            else:
                self._send(200, good_answer(body))

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"127.0.0.1:{server.server_port}", seen


def run(checker: Any = None, **mode: Any) -> tuple[shc.HealthReport, list[Any]]:
    server, endpoint, seen = serve(**mode)
    try:
        return (checker or shc.ServingHealthChecks()).check(endpoint, SERVED, KEY), seen
    finally:
        server.shutdown()
        server.server_close()


def verdict(label: str, expected: tuple[bool, bool, str], **mode: Any) -> shc.HealthReport:
    report, _ = run(**mode)
    check(
        f"{label}: (live, ready, code) {expected} (got {(report.live, report.ready, report.code)})",
        (report.live, report.ready, report.code) == expected,
    )
    return report


def smoke(label: str, code: str, answer: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    verdict(label, (True, False, code), chat=lambda body: (200, answer(body)))


def main() -> int:
    # --- the native endpoint is a recorded fact of the pinned release, never assumed -----------
    check(
        "the pinned release has /health",
        shc.native_health_path(sc.VLLM_PINNED_VERSION) == "/health",
    )
    for version in ("0.0.1", "", "0.34", "latest", "0.34.0 "):
        try:
            shc.ServingHealthChecks(engine_version=version)
            check(f"engine version {version!r} without a recorded endpoint is refused", False)
        except shc.NativeHealthUnsupported as exc:
            check(
                f"engine version {version!r}: native_health_unsupported",
                str(exc) == "native_health_unsupported",
            )
    check(
        "the table holds exactly the pinned release",
        set(shc.NATIVE_HEALTH_PATHS) == {sc.VLLM_PINNED_VERSION},
    )

    # --- ready: native health + model loaded + inference smoke ---------------------------------
    report, seen = run()
    check(
        "good engine: live and ready",
        (report.live, report.ready, report.code) == (True, True, "ready"),
    )
    gets = [r[1] for r in seen if r[0] == "GET"]
    check(
        "good engine: only the pinned native path is probed as health (no invented endpoint)",
        gets[0] == "/health"
        and not any(
            p in ("/healthz", "/ping", "/ready", "/health/live", "/health/ready") for p in gets
        ),
    )
    posts = [r[2] for r in seen if r[0] == "POST"]
    check(
        "good engine: one bounded uncached completion",
        len(posts) == 1
        and posts[0]["max_tokens"] == 1
        and posts[0]["temperature"] == 0
        and posts[0]["model"] == SERVED,
    )
    _, seen2 = run()
    check(
        "two probes use different nonces",
        [r[2] for r in seen2 if r[0] == "POST"][0]["messages"] != posts[0]["messages"],
    )
    steps = [name for name, _ in report.steps]
    check(
        "report: timed steps in order",
        steps
        == [
            "native_health",
            "models_unauthenticated",
            "models",
            "inference_smoke",
            "native_health_discrimination",
        ],
    )
    text = json.dumps(report.to_dict())
    check(
        "report is content-free",
        KEY not in text and "readiness probe" not in text and "chatcmpl" not in text,
    )

    clock = iter([0.0, 0.25, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5])
    timed, _ = run(shc.ServingHealthChecks(clock=lambda: next(clock)))
    check(
        "timings come from the clock (milliseconds)",
        [ms for _, ms in timed.steps] == [250, 500, 500, 500, 500],
    )

    # --- process alive is not model-ready -------------------------------------------------------
    alive = verdict(
        "alive, model not loaded (empty listing)", (True, False, "served_model_missing"), ids=[]
    )
    check("alive, model not loaded: the process IS live", alive.live and not alive.ready)
    verdict("alive, another model loaded", (True, False, "served_model_missing"), ids=["other"])
    verdict(
        "alive, extra models listed", (True, False, "served_model_missing"), ids=[SERVED, "extra"]
    )
    verdict(
        "alive, inference fails", (True, False, "inference_probe_failed"), chat=lambda b: (500, {})
    )
    verdict("alive, no authentication", (True, False, "authentication_not_enforced"), no_auth=True)
    check("no authentication is flagged unsafe", run(no_auth=True)[0].unsafe)
    check("a refused model route is never unsafe", not run(ids=[])[0].unsafe)

    # --- an unsupported or absent native endpoint cannot pass -----------------------------------
    verdict("native health 503", (False, False, "engine_health_unavailable"), health=503)
    verdict(
        "native health 404 (an engine that only has some other route)",
        (False, False, "engine_health_unavailable"),
        health=404,
    )
    verdict(
        "a front answering 200 for any route",
        (False, False, "native_health_not_discriminating"),
        catch_all=True,
    )
    down = shc.ServingHealthChecks().check("127.0.0.1:1", SERVED, KEY)
    check(
        "engine down: not live, not ready",
        (down.live, down.ready, down.code) == (False, False, "engine_health_unavailable"),
    )

    # --- the smoke must look like an engine that ran the model ---------------------------------
    smoke(
        "wrong model in the answer",
        "inference_probe_failed",
        lambda b: good_answer(b, model="other"),
    )
    smoke(
        "no model in the answer",
        "inference_probe_failed",
        lambda b: {k: v for k, v in good_answer(b).items() if k != "model"},
    )
    smoke("no choices", "inference_probe_failed", lambda b: good_answer(b, choices=[]))
    smoke(
        "two choices",
        "inference_probe_failed",
        lambda b: good_answer(b, choices=good_answer(b)["choices"] * 2),
    )
    smoke("choice not an object", "inference_probe_failed", lambda b: good_answer(b, choices=["x"]))
    smoke(
        "no assistant message",
        "inference_probe_failed",
        lambda b: good_answer(b, choices=[{"finish_reason": "stop"}]),
    )
    smoke(
        "not an assistant",
        "inference_probe_failed",
        lambda b: good_answer(b, choices=[{"finish_reason": "stop", "message": {"role": "user"}}]),
    )
    smoke(
        "no finish reason",
        "inference_probe_failed",
        lambda b: good_answer(b, choices=[{"message": {"role": "assistant"}}]),
    )
    smoke(
        "unknown finish reason",
        "inference_probe_failed",
        lambda b: good_answer(
            b, choices=[{"finish_reason": "error", "message": {"role": "assistant"}}]
        ),
    )
    smoke(
        "no usage",
        "inference_probe_failed",
        lambda b: {k: v for k, v in good_answer(b).items() if k != "usage"},
    )
    smoke(
        "zero completion tokens",
        "inference_probe_failed",
        lambda b: good_answer(b, usage={"prompt_tokens": 9, "completion_tokens": 0}),
    )
    smoke(
        "zero prompt tokens",
        "inference_probe_failed",
        lambda b: good_answer(b, usage={"prompt_tokens": 0, "completion_tokens": 1}),
    )
    smoke(
        "boolean token counts",
        "inference_probe_failed",
        lambda b: good_answer(b, usage={"prompt_tokens": True, "completion_tokens": True}),
    )
    smoke(
        "a cached prompt",
        "inference_probe_cached",
        lambda b: good_answer(
            b,
            usage={
                "prompt_tokens": 9,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 8},
            },
        ),
    )
    check(
        "a reported zero cached tokens is ready",
        run(
            chat=lambda b: (
                200,
                good_answer(
                    b,
                    usage={
                        "prompt_tokens": 9,
                        "completion_tokens": 1,
                        "prompt_tokens_details": {"cached_tokens": 0},
                    },
                ),
            )
        )[0].ready,
    )
    verdict(
        "a finish reason stop is ready",
        (True, True, "ready"),
        chat=lambda b: (
            200,
            good_answer(
                b,
                choices=[
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": ""}}
                ],
            ),
        ),
    )

    # --- boundary and report-shape faults found by the mutation gate ----------------------------
    one = {"prompt_tokens": 1, "completion_tokens": 1}
    check(
        "one prompt and one completion token is ready",
        run(chat=lambda b: (200, good_answer(b, usage=one)))[0].ready,
    )
    smoke(
        "served name compared exactly (case)",
        "inference_probe_failed",
        lambda b: good_answer(b, model=SERVED.upper()),
    )
    smoke(
        "served name compared exactly (padding)",
        "inference_probe_failed",
        lambda b: good_answer(b, model=f" {SERVED} "),
    )
    mixed = "Support-Agent-V7"
    server, endpoint, _ = serve(ids=[mixed])
    try:
        mixed_report = shc.ServingHealthChecks().check(endpoint, mixed, KEY)
    finally:
        server.shutdown()
        server.server_close()
    check(
        "a mixed-case served name is ready when answered exactly",
        (mixed_report.ready, mixed_report.code) == (True, "ready"),
    )

    # the absent-route check runs once per endpoint, then steady-state probes stay at four requests
    server, endpoint, seen3 = serve()
    server2, endpoint2, _ = serve(catch_all=True)
    try:
        once = shc.ServingHealthChecks()
        first = once.check(endpoint, SERVED, KEY)
        second = once.check(endpoint, SERVED, KEY)
        other = once.check(endpoint2, SERVED, KEY)
    finally:
        for srv in (server, server2):
            srv.shutdown()
            srv.server_close()
    check(
        "first probe of an endpoint runs the absent-route check",
        [n for n, _ in first.steps][-1] == "native_health_discrimination" and first.ready,
    )
    check(
        "a later probe of the same endpoint does not repeat it",
        len(second.steps) == 4 and second.ready and len(seen3) == 9,
    )
    check(
        "another endpoint is checked afresh (a catch-all there is not live)",
        (other.live, other.code) == (False, "native_health_not_discriminating"),
    )

    # the per-endpoint memory is exact: endpoints differing only by case are different endpoints
    absent_probes: list[str] = []

    def scripted(method: str, url: str, **kw: Any) -> tuple[int, bytes]:
        path = url.split("/", 3)[3]
        if path.startswith("health-"):
            absent_probes.append(url)
        catch_all = "host-a" in url  # only the lower-case spelling is a catch-all front
        if path == "health":
            return 200, b""
        if path.startswith("health-"):
            return (200 if catch_all else 404), b""
        if path == "v1/models":
            auth = kw.get("headers") or {}
            return (200, json.dumps({"data": [{"id": SERVED}]}).encode()) if auth else (401, b"")
        return 200, json.dumps(good_answer(json.loads(kw["body"]))).encode()

    memory = shc.ServingHealthChecks(http=scripted)
    check(
        "exact-case endpoint passes the absent-route check",
        memory.check("Host-A:1", SERVED, KEY).ready,
    )
    again = memory.check("Host-A:1", SERVED, KEY)
    check(
        "the same exact endpoint is remembered: no second absent-route probe",
        again.ready and len(absent_probes) == 1,
    )
    lowered = memory.check("host-a:1", SERVED, KEY)
    check(
        "a differently-cased endpoint is not covered by that memory",
        (lowered.live, lowered.code) == (False, "native_health_not_discriminating"),
    )

    # the discrimination probe must get a real "no such route" (404); silence proves nothing
    def silent_absent(method: str, url: str, **kw: Any) -> tuple[int, bytes]:
        if method == "GET" and url.rsplit("/", 1)[-1].startswith("health-"):
            return 0, b""
        return vc._http(method, url, **kw)

    server, endpoint, _ = serve()
    try:
        quiet = shc.ServingHealthChecks(http=silent_absent).check(endpoint, SERVED, KEY)
        no_model = shc.ServingHealthChecks().probe(endpoint, "other-model", KEY)
    finally:
        server.shutdown()
        server.server_close()
    check(
        "a silent absent route is not proof: not ready",
        (quiet.live, quiet.ready, quiet.code) == (False, False, "native_health_not_discriminating"),
    )
    check(
        "probe() for an alive engine without the model is not ready",
        no_model == vc.ProbeResult(False, "served_model_missing"),
    )
    expected = shc.HealthReport(True, False, "served_model_missing", False, (("models", 3),))
    check(
        "report to_dict is exactly the content-free shape",
        expected.to_dict()
        == {
            "live": True,
            "ready": False,
            "code": "served_model_missing",
            "unsafe": False,
            "steps": [{"step": "models", "elapsed_ms": 3}],
        },
    )
    check(
        "an unsafe report says so",
        shc.HealthReport(True, False, "x", True).to_dict()["unsafe"] is True,
    )

    # --- the controller's own probe is this adapter (live caller) -------------------------------
    nothing: Any = None  # the probe choice happens at construction; nothing else is touched
    org = uuid.uuid4()
    controller = vc.ServingController(
        organization_id=org,
        settings=nothing,
        store=nothing,
        secrets_source=nothing,
        provider=nothing,
    )
    check(
        "ServingController's default probe is ServingHealthChecks",
        type(controller._probe) is shc.ServingHealthChecks,
    )
    probe = shc.ServingHealthChecks()
    custom = vc.ServingController(
        organization_id=org,
        settings=nothing,
        store=nothing,
        secrets_source=nothing,
        provider=nothing,
        probe=probe,
    )
    check("an explicit probe is kept", custom._probe is probe)
    server, endpoint, _ = serve()
    try:
        as_probe = probe.probe(endpoint, SERVED, KEY)
    finally:
        server.shutdown()
        server.server_close()
    check(
        "probe() is the readiness verdict as a ProbeResult",
        as_probe == vc.ProbeResult(True, "ready"),
    )

    for line in FAILURES:
        print(line)
    print(f"{CID}: {'FAIL' if FAILURES else 'PASS'} ({len(FAILURES)} failures)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
