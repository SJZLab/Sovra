# ruff: noqa: E501 -- the driver's lines and the step labels read best on one line each
"""FTF-R008-P2c-MA -- a real browser's dataset upload under the web UI's shipped CSP.

Headless Chromium (Playwright, the web workspace's own test dependency) loads the real web UI page
that uploads a dataset (`/dataset-upload`, the ResumableDatasetUploadUI component) from the web
front door's own origin, so the CSP header the web server sends applies to every request the page
makes. The page picks a file, uploads its parts straight to the upload store's origin through the
API's presigned URLs and finalizes; then it tries a PUT to an origin outside `connect-src`.

The browser runs on the host. `--host-resolver-rules` maps the placement's names (the web, the API,
the upload store and the outside origin) to the loopback addresses the caller forwards, so every
origin the page sees is exactly the deployed one. The session is the API's own cookie (minted with
its signing key, as its login does), set for the API's host. TLS errors are ignored for the
placement's private CAs only by the browser context; the CSP does not depend on them.

`run_driver(params)` returns what the browser observed (no verdict); `browser_verdict(observed,
expect)` turns it into steps, each [ok, detail]. The verdict is pure, so its faults are shown RED
without a browser (tests/tasks/test_ftf_r008_p2c_ma.py).

params (a dict, written to a 0600 file, never a command line: it carries the session cookie):
  page_url        the upload page's URL on the web origin, with the tenant's query parameters
  resolver        Chromium's --host-resolver-rules value
  cookie          {"name", "value", "domain", "secure"}
  body            the file's text
  dataset_name    the dataset name typed into the page
  outside_url     a URL on an origin outside connect-src (the negative)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "apps" / "web"
CSP_CONSOLE = re.compile(r"Content Security Policy|Refused to (connect|load|execute)", re.I)

# Runs with `node --input-type=module` in apps/web (where @playwright/test resolves). Prints one
# line, BROWSER=<json>, of observations only.
DRIVER = r"""
import { chromium } from "@playwright/test";
import { readFileSync } from "node:fs";

const P = JSON.parse(readFileSync(process.env.SOVRA_BROWSER_PARAMS, "utf8"));
const obs = { console: [], puts: [], outside: { requests: 0, responses: 0 } };
const outsideOrigin = new URL(P.outside_url).origin;
// Straight to the placement: no proxy from the environment, the names mapped to the loopback.
const launch = { args: [`--host-resolver-rules=${P.resolver}`, "--no-proxy-server"] };
if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
  launch.executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
}
const browser = await chromium.launch(launch);
try {
  const context = await browser.newContext({ ignoreHTTPSErrors: true });
  await context.addCookies([{
    name: P.cookie.name, value: P.cookie.value, domain: P.cookie.domain, path: "/",
    secure: P.cookie.secure, httpOnly: true, sameSite: "Lax",
  }]);
  const page = await context.newPage();
  page.on("console", (m) => obs.console.push(`${m.type()}: ${m.text()}`));
  page.on("pageerror", (e) => obs.console.push(`pageerror: ${e.message}`));
  page.on("request", (r) => {
    if (new URL(r.url()).origin === outsideOrigin) obs.outside.requests += 1;
  });
  page.on("response", async (r) => {
    const req = r.request();
    const origin = new URL(r.url()).origin;
    if (origin === outsideOrigin) obs.outside.responses += 1;
    if (req.method() === "PUT") obs.puts.push({ origin, status: r.status() });
    if (req.method() === "POST" && r.url().endsWith("/finalize")) {
      let body = null;
      try { body = await r.json(); } catch { body = null; }
      obs.finalize = { status: r.status(), body };
    }
  });
  await page.addInitScript(() => {
    window.__violations = [];
    document.addEventListener("securitypolicyviolation", (e) => {
      window.__violations.push({
        directive: e.effectiveDirective || e.violatedDirective, blocked: e.blockedURI,
      });
    });
  });
  const response = await page.goto(P.page_url, { waitUntil: "load" });
  obs.status = response ? response.status() : 0;
  obs.origin = new URL(page.url()).origin;
  obs.csp = response ? (response.headers()["content-security-policy"] ?? "") : "";
  try {
    await page.getByTestId("upload-content-type-select").selectOption("application/jsonl");
    await page.getByTestId("upload-file-input").setInputFiles({
      name: "browser-upload.jsonl", mimeType: "application/jsonl", buffer: Buffer.from(P.body, "utf8"),
    });
    await page.getByTestId("upload-start-button").click();
    await page.getByTestId("upload-all-parts-uploaded").waitFor({ timeout: 120000 });
    await page.getByTestId("upload-dataset-name-input").fill(P.dataset_name);
    await page.getByTestId("upload-finalize-button").click();
    await page.getByTestId("upload-accepted").waitFor({ timeout: 120000 });
    obs.accepted = (await page.getByTestId("upload-accepted-text").textContent()) ?? "";
  } catch (e) {
    obs.error = String(e).slice(0, 600);
    obs.page_text = ((await page.locator("main").textContent().catch(() => "")) ?? "").slice(0, 600);
  }
  obs.violations = await page.evaluate(() => window.__violations.slice());
  obs.console_during = obs.console.length;
  // The negative: a PUT to an origin outside connect-src, from the same page.
  obs.negative = await page.evaluate(async (url) => {
    const before = window.__violations.length;
    let error = "";
    try {
      await fetch(url, { method: "PUT", body: "outside" });
      error = "sent";
    } catch (e) {
      error = e && e.name ? e.name : String(e);
    }
    await new Promise((r) => setTimeout(r, 1000));
    return { error, violations: window.__violations.slice(before) };
  }, P.outside_url);
  await page.waitForTimeout(500);
} finally {
  await browser.close();
}
console.log("BROWSER=" + JSON.stringify(obs));
"""


def run_driver(params: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
    """Run the driver in apps/web with `params`; its observations, or {"driver_error": ...}."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "params.json"
        path.write_text(json.dumps(params), encoding="utf-8")
        path.chmod(0o600)
        # Straight to the placement: Chromium would otherwise send a mapped name through a proxy
        # from the environment.
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env["SOVRA_BROWSER_PARAMS"] = str(path)
        try:
            out = subprocess.run(
                ["node", "--input-type=module"],
                input=DRIVER,
                cwd=WEB,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"driver_error": f"{type(exc).__name__}: {exc}"[:600]}
    for line in out.stdout.splitlines():
        if line.startswith("BROWSER="):
            try:
                return dict(json.loads(line[len("BROWSER=") :]))
            except ValueError:
                break
    return {"driver_error": (out.stdout[-600:] + out.stderr[-1200:]).strip()}


def _origin(url: str) -> str:
    m = re.match(r"^(https?://[^/?#]+)", url or "")
    return m.group(1) if m else ""


def browser_verdict(observed: dict[str, Any], expect: dict[str, Any]) -> dict[str, list[Any]]:
    """The browser's observations against what the shipped page must do. `expect`: web_origin,
    api_origin, upload_origin, outside_origin, sha256, size."""
    steps: dict[str, list[Any]] = {}

    def step(name: str, ok: object, detail: object = "") -> None:
        steps[name] = [bool(ok), str(detail)[:500]]

    if "driver_error" in observed:
        step("a real browser ran the upload page", False, observed["driver_error"])
        return steps
    step("a real browser ran the upload page", True)
    connect = next(
        (
            d.strip()
            for d in str(observed.get("csp", "")).split(";")
            if d.strip().startswith("connect-src ")
        ),
        "",
    )
    want = f"connect-src 'self' {expect['api_origin']} {expect['upload_origin']}"
    step(
        "the page is served from the web origin (200) with the shipped CSP: connect-src exactly itself, the API and the upload origin",
        observed.get("status") == 200
        and observed.get("origin") == expect["web_origin"]
        and connect == want,
        f"{observed.get('status')} {observed.get('origin')} {connect!r}",
    )
    puts = observed.get("puts") or []
    step(
        "the browser PUT every part straight to the upload origin, each stored (2xx)",
        bool(puts)
        and all(
            p.get("origin") == expect["upload_origin"] and 200 <= int(p.get("status", 0)) < 300
            for p in puts
        ),
        puts,
    )
    final = observed.get("finalize") or {}
    raw = final.get("body")
    body: dict[str, Any] = raw if isinstance(raw, dict) else {}
    step(
        "the upload finalized and verified: 201, the verified sha256 and size are the file's, the page shows it created",
        final.get("status") == 201
        and body.get("verified_sha256") == expect["sha256"]
        and body.get("verified_size_bytes") == expect["size"]
        and observed.get("accepted") == "Dataset created.",
        {k: observed.get(k) for k in ("finalize", "accepted", "error", "page_text")},
    )
    during = (observed.get("console") or [])[: int(observed.get("console_during") or 0)]
    step(
        "no CSP violation and no CSP console message while the page uploaded",
        not observed.get("violations") and not any(CSP_CONSOLE.search(c) for c in during),
        {
            "violations": observed.get("violations"),
            "console": [c for c in during if CSP_CONSOLE.search(c)],
        },
    )
    negative = observed.get("negative") or {}
    outside = expect["outside_origin"]
    after = (observed.get("console") or [])[int(observed.get("console_during") or 0) :]
    step(
        "a PUT to an origin outside connect-src is blocked by the CSP: the fetch fails, a connect-src violation names that origin, the console reports the refusal",
        negative.get("error") == "TypeError"
        and any(
            v.get("directive") == "connect-src" and str(v.get("blocked", "")).startswith(outside)
            for v in negative.get("violations") or []
        )
        and any("Refused to connect" in c and outside in c for c in after),
        {"negative": negative, "console": after[-3:]},
    )
    step(
        "the blocked PUT never got an answer from that origin",
        (observed.get("outside") or {}).get("responses") == 0,
        observed.get("outside"),
    )
    return steps
