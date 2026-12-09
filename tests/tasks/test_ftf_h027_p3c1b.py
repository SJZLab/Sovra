#!/usr/bin/env python3
"""FTF-H027-P3c-1b -- the web app's Content-Security-Policy.

Control-plane rulings (2026-12-08):
  - default-src 'self'; script-src 'self' with no 'unsafe-inline' and no 'unsafe-eval';
    style-src 'self' 'unsafe-inline' (server-rendered style attributes and Next's built-in
    404/500 inline <style>); img-src and font-src 'self'; connect-src 'self', the API origin
    (NEXT_PUBLIC_API_BASE_URL) and, when declared, one upload origin (NEXT_PUBLIC_UPLOAD_ORIGIN:
    one bare origin, no wildcard, refused at build otherwise); frame-ancestors 'none';
    base-uri 'self'; object-src 'none'; form-action 'self' (apps/web/csp.mjs);
  - sent on every path of a built app, never in `next dev` (apps/web/next.config.mjs);
  - the compact placement's default upload origin is pinned to the origin of the upload
    endpoint the API signs part URLs for (none as shipped, so empty);
  - the live-build suite (HTTP and HTTPS, CI job web-live-build-integration) fails a journey on
    any violation, never bypasses the policy, and serves upload parts from the store's own origin.

Inputs: apps/web/csp.mjs, apps/web/next.config.mjs, infra/internal/compose.yaml,
infra/internal/web/Dockerfile, apps/web/tests/live_build/styles.livebuild.ts,
apps/web/tests/support/upload_stub.ts, apps/web/tests/ftf_h027_p3c1b.spec.ts,
infra/internal/README.md,
infra/internal/helm/README.md, apps/web/README.md.

Criterion ids FTF-H027-P3C1B-POLICY, -CONFIG, -PLACEMENT, -LIVE, -DOCS. Self-injected faults
(FAULTS) must each turn it RED. Needs `node` (no package install: csp.mjs imports nothing).

Run directly: uv run python3 tests/tasks/test_ftf_h027_p3c1b.py
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
WEB = ROOT / "apps" / "web"
CSP = WEB / "csp.mjs"
CONFIG = WEB / "next.config.mjs"
COMPOSE = ROOT / "infra" / "internal" / "compose.yaml"
DOCKERFILE = ROOT / "infra" / "internal" / "web" / "Dockerfile"
LIVE = WEB / "tests" / "live_build" / "styles.livebuild.ts"
STUB = WEB / "tests" / "support" / "upload_stub.ts"
SPEC = WEB / "tests" / "ftf_h027_p3c1b.spec.ts"
RUNBOOK = ROOT / "infra" / "internal" / "README.md"
HELM_README = ROOT / "infra" / "internal" / "helm" / "README.md"
WEB_README = WEB / "README.md"
CI = ROOT / ".github" / "workflows" / "ci.yml"

FAILURES: list[str] = []
API = "https://api.corp.internal:8443"
STORE = "https://store.corp.internal"


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def expected(connect: str) -> str:
    return (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self'; font-src 'self'; connect-src {connect}; frame-ancestors 'none'; "
        "base-uri 'self'; object-src 'none'; form-action 'self'"
    )


def policy(api: str = "", upload: str = "") -> tuple[int, str]:
    """(exit code, printed policy) of csp.mjs's contentSecurityPolicy for these two settings."""
    node = shutil.which("node")
    assert node, "node is required"
    script = (
        f"import {{ contentSecurityPolicy }} from {CSP.as_uri()!r};"
        "console.log(contentSecurityPolicy({NEXT_PUBLIC_API_BASE_URL: process.env.P_API,"
        " NEXT_PUBLIC_UPLOAD_ORIGIN: process.env.P_UPLOAD}));"
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        env={"PATH": os.environ.get("PATH", ""), "P_API": api, "P_UPLOAD": upload},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, proc.stdout.strip()


def test_policy() -> None:
    cid = "FTF-H027-P3C1B-POLICY"
    for label, api, upload, connect in (
        ("no setting", "", "", "'self'"),
        ("the API base", API + "/base", "", f"'self' {API}"),
        ("the API base and the upload origin", API, STORE, f"'self' {API} {STORE}"),
        ("the upload origin equal to the API's", API, API, f"'self' {API}"),
    ):
        got = policy(api, upload)
        check(cid, f"{label}: exactly the ruled policy ({got})", got == (0, expected(connect)))
    for label, upload in (
        ("a path", STORE + "/bucket"),
        ("a trailing slash", STORE + "/"),
        ("a wildcard", "https://*.corp.internal"),
        ("a default port written out", STORE + ":443"),
        ("upper case", "https://Store.corp.internal"),
        ("credentials", "https://user@store.corp.internal"),
        ("another scheme", "ftp://store.corp.internal"),
        ("two origins", STORE + " https://b.corp.internal"),
        ("a directive smuggled in", STORE + "; script-src *"),
    ):
        code, out = policy(API, upload)
        check(cid, f"an upload origin with {label} stops the build ({code}, {out!r})", code != 0)
    for label, api in (
        ("a wildcard", "https://*.corp.internal"),
        ("an encoded wildcard", "https://%2A"),
        ("an encoded wildcard label", "https://%2a.corp.internal"),
        ("an encoded semicolon", "https://api.corp.internal%3Bsandbox"),
        ("an encoded comma", "https://api.corp.internal%2Cb.corp.internal"),
        ("no scheme", "api.corp"),
    ):
        code, out = policy(api, "")
        check(cid, f"an API base with {label} stops the build ({code}, {out!r})", code != 0)


def test_config() -> None:
    cid = "FTF-H027-P3C1B-CONFIG"
    text = CONFIG.read_text(encoding="utf-8")
    check(
        cid,
        "next.config.mjs sends csp.mjs's policy on every path",
        'import { contentSecurityPolicy } from "./csp.mjs";' in text
        and 'source: "/:path*",' in text
        and '{ key: "Content-Security-Policy", value: contentSecurityPolicy(process.env) }' in text,
    )
    check(
        cid,
        "the only exception is the development server (not a shipped mode)",
        text.count("return [\n") == 1
        and text.count("return []") == 1
        and "if (phase === PHASE_DEVELOPMENT_SERVER) return [];" in text
        and "process.env.NODE_ENV" not in text,
    )
    csp = CSP.read_text(encoding="utf-8")
    check(
        cid,
        "csp.mjs imports nothing and reads only the two build settings",
        "import " not in csp
        and set(re.findall(r"env\.([A-Z_]+)", csp))
        == {"NEXT_PUBLIC_API_BASE_URL", "NEXT_PUBLIC_UPLOAD_ORIGIN"},
    )


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def test_placement() -> None:
    cid = "FTF-H027-P3C1B-PLACEMENT"
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    args = services["factory-web"]["build"]["args"]
    arg = args.get("NEXT_PUBLIC_UPLOAD_ORIGIN")
    # FTF-R008-P2c-U: the placement now has an upload store (the third front door), so the web
    # build's upload origin is one exact, non-empty origin: a literal equal to the origin of the
    # API's own SOVRA_UPLOAD_S3_ENDPOINT (no operator variable can make the two differ).
    api_env = services["factory-api"].get("environment") or {}
    endpoint = api_env.get("SOVRA_UPLOAD_S3_ENDPOINT")
    signed = _origin(str(endpoint or ""))
    check(
        cid,
        f"compose gives the web build one exact, non-empty upload origin ({arg!r})",
        isinstance(arg, str) and arg != "" and "$" not in arg and _origin(arg) == arg,
    )
    check(
        cid,
        "the upload origin is the origin of the upload endpoint the API signs part URLs "
        f"for (API endpoint {endpoint!r} -> {signed!r}; web {arg!r})",
        signed != "" and arg == signed and "$" not in str(endpoint),
    )
    docker = DOCKERFILE.read_text(encoding="utf-8")
    check(
        cid,
        "the web image's build takes the upload origin as a build argument, empty by default",
        'ARG NEXT_PUBLIC_UPLOAD_ORIGIN=""\n' in docker
        and 'NEXT_PUBLIC_UPLOAD_ORIGIN="$NEXT_PUBLIC_UPLOAD_ORIGIN" pnpm exec next build' in docker,
    )


def test_live() -> None:
    cid = "FTF-H027-P3C1B-LIVE"
    live = LIVE.read_text(encoding="utf-8")
    helper = live.split("async function watchPolicy(", 1)[1].split("\n}\n", 1)[0]
    check(
        cid,
        "every browser context reports violations: the securitypolicyviolation event and the "
        "console message",
        "{ ...options, ignoreHTTPSErrors: HTTPS }).then(watchPolicy);" in live
        and 'exposeBinding("__cspViolation"' in helper
        and 'addEventListener("securitypolicyviolation"' in helper
        and "e.violatedDirective," in helper
        and "e.blockedURI," in helper
        and 'context.on("console"' in helper
        and "cspConsole.push" in helper
        and "return context;" in helper,
    )
    hook = live.split("const seen = [...cspViolations, ...cspConsole];", 1)
    check(
        cid,
        "afterEach fails the test on any violation seen in its journey",
        len(hook) == 2
        and hook[0].rstrip().endswith("afterEach(() => {")
        and 'expect(seen, "Content-Security-Policy violations in this journey").toEqual([]);'
        in hook[1].split("});", 1)[0],
    )
    check(
        cid,
        "no context is opened outside the helper, the hook is unconditional, and the collected "
        "violations are cleared only by the hook and by the three cases that assert them first",
        live.count("browser.newContext(") == 1
        and "browser.newPage(" not in live
        and "\nafterEach(() => {\n  const seen = [...cspViolations, ...cspConsole];" in live
        and live.count("cspViolations.length = 0;") == 4
        and "beforeEach(" not in live,
    )
    tests = "".join(
        p.read_text(encoding="utf-8")
        for p in sorted((WEB / "tests" / "live_build").glob("*.ts"))
        + sorted((WEB / "tests" / "support").glob("*.ts"))
    )
    check(
        cid,
        "the live suite never bypasses the policy and injects no inline script",
        "bypassCSP" not in tests and "addScriptTag(" not in tests and "setBypassCSP" not in tests,
    )
    stub = STUB.read_text(encoding="utf-8")
    check(
        cid,
        "upload parts are served from the store's own origin, declared to the build, not the API's",
        "url: `${partOrigin ?? storageBase}/storage/${n}`," in stub
        and "apiBase" not in stub
        and "handleUpload(req, res, storage.declared)" in live
        and "NEXT_PUBLIC_UPLOAD_ORIGIN: storage.declared," in live
        and "expect(storage.declared).not.toBe(apiOriginOfRun);" in live,
    )
    check(
        cid,
        "the served header is compared with the policy written out in full, and an undeclared "
        "upload origin is asserted as a connect-src violation",
        "expect(got.csp, path).toBe(want);" in live
        and "\"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self'; \" +"
        in live
        and "setPartOrigin(storage.undeclared);" in live
        and "`^connect-src ${storage.undeclared}/storage/" in live,
    )
    ci = CI.read_text(encoding="utf-8")
    job = ci.split("\n  web-live-build-integration:", 1)[1].split("\n  my-role-integration:", 1)[0]
    check(
        cid,
        "CI runs the live suite on `next start` and on the HTTPS front door",
        job.count("pnpm exec vitest run -c vitest.live-build.config.ts") == 2
        and "LIVE_BUILD_SERVER: https" in job,
    )
    check(cid, "the policy's unit spec exists for the vitest gate", SPEC.is_file())


def test_docs() -> None:
    cid = "FTF-H027-P3C1B-DOCS"
    runbook = RUNBOOK.read_text(encoding="utf-8")
    check(
        cid,
        "the runbook names the setting, what it must equal and how a missing one shows",
        "SOVRA_PUBLIC_UPLOAD_ORIGIN" in runbook
        and "SOVRA_UPLOAD_S3_ENDPOINT" in runbook
        and "violation of `connect-src`" in runbook
        and "no `'unsafe-inline'` and no `'unsafe-eval'`" in runbook,
    )
    for path in (RUNBOOK, WEB_README):
        text = path.read_text(encoding="utf-8")
        check(
            cid,
            f"{path.relative_to(ROOT)} states why styles keep 'unsafe-inline' (both reasons)",
            "`style` attributes" in text and "404 and 500 pages" in text,
        )
    check(
        cid,
        "the chart's README says the operator's build argument must equal the endpoint's origin",
        "--build-arg NEXT_PUBLIC_UPLOAD_ORIGIN=" in HELM_README.read_text(encoding="utf-8")
        and "SOVRA_UPLOAD_S3_ENDPOINT" in HELM_README.read_text(encoding="utf-8"),
    )


FAULTS: list[tuple[Path, str, str, str]] = [
    (
        CSP,
        "'unsafe-inline' for scripts",
        r"\"script-src 'self'\"",
        "\"script-src 'self' 'unsafe-inline'\"",
    ),
    (
        CSP,
        "'unsafe-eval' for scripts",
        r"\"script-src 'self'\"",
        "\"script-src 'self' 'unsafe-eval'\"",
    ),
    (
        CSP,
        "connect-src opened to any origin",
        r"const connect = \[\"'self'\"\];",
        'const connect = ["\'self\'", "*"];',
    ),
    (CSP, "images from data: URLs", r"\"img-src 'self'\"", "\"img-src 'self' data:\""),
    (CSP, "framing allowed", r"    \"frame-ancestors 'none'\",\n", ""),
    (CSP, "form posts to any origin", r"    \"form-action 'self'\",\n", ""),
    (
        CSP,
        "the upload origin not checked to be a bare origin",
        r"  if \(origin !== value\) \{",
        "  if (false) {",
    ),
    (
        CSP,
        "a wildcard or an encoded character accepted in an origin",
        r"  if \(!/\^https\?:[^\n]*\.test\(url\.origin\)\) \{",
        "  if (false) {",
    ),
    (
        CSP,
        "the API origin left out",
        r"\[apiOrigin\(env\), uploadOrigin\(env\)\]",
        "[uploadOrigin(env)]",
    ),
    (CONFIG, "the header only on the front page", r'source: "/:path\*",', 'source: "/",'),
    (
        CONFIG,
        "no header at all",
        r"if \(phase === PHASE_DEVELOPMENT_SERVER\) return \[\];",
        "return [];",
    ),
    (
        COMPOSE,
        "an upload origin the API does not sign for",
        r"NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:8333",
        "NEXT_PUBLIC_UPLOAD_ORIGIN: http://127.0.0.1:8333",
    ),
    (
        COMPOSE,
        "the upload origin empty again (the CSP slice's default)",
        r"NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:8333",
        "NEXT_PUBLIC_UPLOAD_ORIGIN: ${SOVRA_PUBLIC_UPLOAD_ORIGIN:-}",
    ),
    (
        COMPOSE,
        "the upload origin from an operator variable (it could differ from the API's endpoint)",
        r"NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:8333",
        "NEXT_PUBLIC_UPLOAD_ORIGIN: ${SOVRA_PUBLIC_UPLOAD_ORIGIN:-https://seaweedfs-upload:8333}",
    ),
    (
        COMPOSE,
        "the API's upload endpoint moved without the web build's upload origin",
        r"      SOVRA_UPLOAD_S3_ENDPOINT: https://seaweedfs-upload:8333\n"
        r"      SOVRA_UPLOAD_S3_BUCKET: sovra-uploads\n      SOVRA_UPLOAD_S3_REGION",
        "      SOVRA_UPLOAD_S3_ENDPOINT: https://seaweedfs-factory:8333\n"
        "      SOVRA_UPLOAD_S3_BUCKET: sovra-uploads\n      SOVRA_UPLOAD_S3_REGION",
    ),
    (
        DOCKERFILE,
        "the build argument not passed to the build",
        r' \\\n       NEXT_PUBLIC_UPLOAD_ORIGIN="\$NEXT_PUBLIC_UPLOAD_ORIGIN" pnpm',
        " pnpm",
    ),
    (
        LIVE,
        "the policy bypassed for the suite",
        r"\{ \.\.\.options, ignoreHTTPSErrors: HTTPS \}",
        "{ ...options, ignoreHTTPSErrors: HTTPS, bypassCSP: true }",
    ),
    (
        LIVE,
        "a context opened outside the helper",
        r"async function open\(",
        "export const stray = () => browser.newContext();\nasync function open(",
    ),
    (
        LIVE,
        "the hook switched off by a condition",
        r"\nafterEach\(\(\) => \{\n  const seen",
        "\nif (process.env.NEVER) afterEach(() => {\n  const seen",
    ),
    (
        LIVE,
        "contexts no longer watched",
        r"\.then\(watchPolicy\);",
        ";",
    ),
    (
        LIVE,
        "violations collected but never asserted",
        r'  expect\(seen, "Content-Security-Policy violations in this journey"\)'
        r"\.toEqual\(\[\]\);\n",
        "",
    ),
    (
        LIVE,
        "no violation event listener",
        r'addEventListener\("securitypolicyviolation"',
        'addEventListener("x"',
    ),
    (
        STUB,
        "upload parts served from the API's own origin again",
        r"storageBase: string,",
        "apiBase: string,\n  storageBase = apiBase,",
    ),
]


def _substitute(pattern: str, replacement: str, text: str) -> tuple[str, int]:
    """One literal replacement of the first match (the replacement is not a template)."""
    return re.subn(pattern, lambda _m: replacement, text, count=1)


def run_faults() -> None:
    this = Path(__file__).resolve()
    originals = {p: p.read_text(encoding="utf-8") for p, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = _substitute(pattern, replacement, originals[path])
            check("FTF-H027-P3C1B-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(this)],
                    env={
                        **os.environ,
                        "FTFH027P3C1B_SUITE_FAULT": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P3C1B-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            if path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")


def main() -> int:
    test_policy()
    test_config()
    test_placement()
    test_live()
    test_docs()
    if os.environ.get("FTFH027P3C1B_SUITE_FAULT") != "1" and not FAILURES:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-1b: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3c-1b: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
