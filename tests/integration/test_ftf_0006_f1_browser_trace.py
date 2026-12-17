"""FTF-0006-F1 -- "a request trace crosses the web/API boundary", through a real browser.

Everything on the path is the shipped code: the production build of apps/web (`next build` into
apps/web/.next, then `next start`, the compact placement's web server) with the build's
NEXT_PUBLIC_API_BASE_URL; real
Chromium (Playwright) clicking "Load projects" on the model-catalog journey, so the built bundle's
own `fetch` (wrapped by apps/web/lib/trace_context.ts, installed in pages/_app.tsx) calls the API;
the real API (`uvicorn app.main:create_app --factory`) under an enforced private boundary that
declares the web origin on `browser` and a loopback OTLP/HTTP receiver on `telemetry`. No
database is needed: without a session the API answers 401, which the page shows.

  W1  the browser's API request carries a well-formed traceparent (that no request to another
      origin carries one is proven by apps/web/tests/ftf_0006_f1.spec.ts);
  W2  the API exports a server span in that trace whose parent is the browser's span id, so one
      trace crosses from the web app into the API;
  W3  the page shows the API's real answer (the session-required alert), the CORS preflight
      admitted the header, and the request is counted under its route template in /metrics;
  W4  the served document carries no Report-To, Reporting-Endpoints, NEL or CSP report directive
      (browser reports stay excluded, FTF-H027 C14 ruling).

Needs node, the web app's dependencies (pnpm install) and Playwright Chromium; CI runs it in the
web-live-build-integration job. Run: python3 tests/integration/test_ftf_0006_f1_browser_trace.py
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0006_f1 as proof  # noqa: E402

CRITERION = "FTF-0006-F1-WEB"
WEB = ROOT / "apps" / "web"
NEXT_BIN = WEB / "node_modules" / "next" / "dist" / "bin" / "next"
DRIVER = WEB / "tests" / "live_build" / "ftf_0006_f1_trace_driver.mjs"
SHAPE = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01")
REPORTING = re.compile(r"report-to|report-uri|reporting-endpoints|\bnel\b", re.IGNORECASE)
ORG = "11111111-1111-1111-1111-111111111111"
FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CRITERION}-{label}]{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(label)


def wait_port(port: int, proc: subprocess.Popen[str], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return True
        except OSError:
            time.sleep(0.3)
    return False


def main() -> int:
    api_port, web_port, metrics_port = proof.free_port(), proof.free_port(), proof.free_port()
    api_origin = f"http://127.0.0.1:{api_port}"
    web_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("NEXT_PUBLIC_")},
        "NEXT_PUBLIC_API_BASE_URL": api_origin,
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        build = subprocess.run(
            ["node", str(NEXT_BIN), "build"],
            cwd=WEB,
            env=web_env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        if build.returncode != 0:
            check("build", False, (build.stdout + build.stderr)[-3000:])
            return 1
        receiver = proof.Receiver()
        api = proof.Api(
            proof.api_env(
                web_port,
                SOVRA_PRIVATE_BOUNDARY=str(
                    proof.manifest(tmp / "boundary.yaml", receiver.port, web_port=web_port)
                ),
                OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.port}",
                SOVRA_METRICS_BIND=f"127.0.0.1:{metrics_port}",
            ),
            port=api_port,
        )
        web = subprocess.Popen(
            ["node", str(NEXT_BIN), "start", "-p", str(web_port), "-H", "127.0.0.1"],
            cwd=WEB,
            env=web_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            if not api.wait_ready():
                check("api-start", False, api.exit_output(5)[1][-2000:])
                return 1
            if not wait_port(web_port, web, 120):
                web.kill()
                check("web-start", False, (web.communicate()[0] or "")[-2000:])
                return 1
            page = (
                f"http://127.0.0.1:{web_port}/model-catalog?organizationId={ORG}"
                "&connectionId=22222222-2222-2222-2222-222222222222"
            )
            driven = subprocess.run(
                ["node", str(DRIVER), page, api_origin],
                cwd=WEB,
                capture_output=True,
                text=True,
                timeout=180,
            )
            if driven.returncode != 0:
                check("browser", False, (driven.stdout + driven.stderr)[-3000:])
                return 1
            seen = json.loads(driven.stdout.strip().splitlines()[-1])
            gets = [r for r in seen["requests"] if r["method"] == "GET"]
            matches = [SHAPE.fullmatch(r["traceparent"] or "") for r in gets]
            check("W1-traceparent", len(gets) == 1 and all(matches), json.dumps(seen["requests"]))
            if not (gets and matches[0]):
                return 1
            trace_id, browser_span = matches[0].group(1), matches[0].group(2)
            check(
                "W2-crosses",
                proof.wait_for(
                    lambda: any(
                        t == trace_id and p == browser_span and s.name == "http_get"
                        for t, p, s in receiver.spans()
                    ),
                    20,
                ),
                f"browser {trace_id}/{browser_span}; exported "
                f"{[(t, p, s.name) for t, p, s in receiver.spans()]}",
            )
            check(
                "W3-answer",
                any(a["status"] == 401 for a in seen["answers"]) and bool(seen["alert"]),
                json.dumps(seen),
            )
            text = proof.scrape(metrics_port)
            check(
                "W3-metrics",
                proof.sample(
                    text,
                    "sovra_http_server_requests_total",
                    method="GET",
                    route="/api/v1/organizations/{organization_id}/projects",
                    status_class="4xx",
                )
                >= 1,
            )
            check(
                "W3-preflight",
                proof.sample(
                    text,
                    "sovra_http_server_requests_total",
                    method="OPTIONS",
                    route="unmatched",
                    status_class="2xx",
                )
                >= 1,
                "\n".join(line for line in text.splitlines() if "requests_total{" in line),
            )
            headers = seen["documentHeaders"]
            check(
                "W4-no-reporting",
                "content-security-policy" in headers
                and not any(REPORTING.search(f"{k}: {v}") for k, v in headers.items()),
                json.dumps(headers),
            )
        finally:
            api.stop()
            web.terminate()
            try:
                web.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                web.kill()
            receiver.close()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED: {sorted(set(FAILURES))}")
        return 1
    print(f"\nall {CRITERION} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
