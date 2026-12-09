#!/usr/bin/env python3
"""FTF-H027-P3c-1a -- browser-surface ingress.

Control-plane ruling (2026-12-03 14:22Z):
  - the boundary's `browser` surface lists the origins a browser may call the API from: exactly
    what SOVRA_OIDC_ALLOWED_ORIGIN admits (packages/security/browser_origin.py);
  - under an enforced boundary the API refuses to start unless that origin is declared on
    `browser`, exact on scheme, host and port, no wildcard:
    browser_origin_not_permitted_by_private_boundary;
  - the compact placement's committed manifest declares the compose file's own default origin
    (pinned equal); the production chart and the private data plane take the operator's
    declaration, no default;
  - `browser` leaves NOT_YET_ROUTED and joins the zero-egress report's private_boundary_enforced
    surfaces;
  - a static scan of the built web app (HTML, JS, CSS) for absolute URLs other than the API base.

Criterion ids FTF-H027-P3C1A-ORIGIN, -START, -MANIFESTS, -SCAN. Self-injected faults (FAULTS) must
each turn it RED.

Run directly: uv run python3 tests/tasks/test_ftf_h027_p3c1a.py
Scan a real build: ... test_ftf_h027_p3c1a.py --built apps/web/.next --api-base <the build's
NEXT_PUBLIC_API_BASE_URL> (CI: web-live-build-integration).
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security import browser_origin as bo  # noqa: E402

FAILURES: list[str] = []
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")
MODULE = ROOT / "packages" / "security" / "browser_origin.py"
MAIN = ROOT / "apps" / "api" / "app" / "main.py"
REPORT = ROOT / "packages" / "security" / "zero_egress_qualification_report.py"
COMPACT = ROOT / "infra" / "internal" / "boundary.json"
COMPOSE = ROOT / "infra" / "internal" / "compose.yaml"
PLANE = ROOT / "infra" / "policies" / "private_data_plane.yaml"
HELM_BOUNDARY = ROOT / "infra" / "internal" / "helm" / "templates" / "boundary.yaml"
HELM_VALUES = ROOT / "infra" / "internal" / "helm" / "values.yaml"
HELM_TEST_VALUES = (
    ROOT / "tests" / "integration" / "internal_production_values.yaml",
    ROOT / "tests" / "integration" / "internal_production_values_provided.yaml",
)
PLACEMENT = ROOT / "tests" / "integration" / "test_internal_placement.py"
P4C_B = ROOT / "tests" / "tasks" / "test_ftf_h027_p4c_b.py"


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


def _boundary(**surfaces_in: list[dict[str, Any]]) -> pb.PrivateBoundary:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p3c-1a",
            "profile": "zero_egress",
            "deployment": {
                "account": "a",
                "cluster": "none",
                "network": "lo",
                "storage": "s",
                "region": "r",
                "operator_identities": ["op"],
            },
            "threat_model_exclusions": [
                "authorized_operator_access",
                "model_memorization",
                "privileged_host_compromise",
                "ciphertext_only_capture",
            ],
            "surfaces": surfaces,
        }
    )


def _origin(
    scheme: str, host: str, port: int, network: str = "10.0.0.0/8", name: str = "web-ui"
) -> dict[str, Any]:
    return {"name": name, "scheme": scheme, "host": host, "port": port, "network": network}


WEB = _origin("https", "ui.corp.internal", 443)


def _refused(out: Any) -> bool:
    return (
        type(out) is bo.BrowserOriginNotPermittedError
        and out.code == "browser_origin_not_permitted_by_private_boundary"
        and "corp" not in str(out)
    )


def test_origin() -> None:
    cid = "FTF-H027-P3C1A-ORIGIN"
    u = bo.origin_endpoint_url
    for origin, want in (
        ("https://ui.corp.internal", "https://ui.corp.internal:443/"),
        ("http://ui.corp.internal", "http://ui.corp.internal:80/"),
        ("https://ui.corp.internal:8443", "https://ui.corp.internal:8443/"),
        ("http://127.0.0.1:3000", "http://127.0.0.1:3000/"),
        ("http://[fd00::5]:3000", "http://[fd00::5]:3000/"),
        ("https://UI.corp.internal", "https://UI.corp.internal:443/"),
    ):
        check(cid, f"origin {origin!r} -> {want!r} ({u(origin)!r})", u(origin) == want)
    for bad in (
        "https://ui.corp.internal/",
        "https://ui.corp.internal/app",
        "https://ui.corp.internal?x=1",
        "https://ui.corp.internal#f",
        "https://user@ui.corp.internal",
        "ftp://ui.corp.internal",
        "ui.corp.internal",
        "https://",
        "https://ui.corp.internal:99999",
        "",
        None,
        7,
        "https://" + "a" * 2050,
        # one origin only: the allowed-origin setting takes a single origin, so a list is none
        "https://ui.corp.internal,https://b.corp.internal",
        "https://ui.corp.internal https://b.corp.internal",
    ):
        check(cid, f"{bad!r} is not a bare origin ({u(bad)!r})", u(bad) is None)

    # the length bound is exact: 2048 characters is still an origin, 2049 is not
    longest = "https://" + "a" * 2040
    check(
        cid,
        "an origin of exactly 2048 characters is read, one more is not",
        len(longest) == 2048
        and u(longest) == longest + ":443/"
        and u("https://" + "a" * 2041) is None,
    )
    declared = _boundary(browser=[WEB])
    # FTF-H027-P3c-2 (E1): only the spelling a browser sends is an origin; the default port
    # written out is refused (pinned in tests/tasks/test_ftf_h027_p3c2.py).
    for origin in ("https://ui.corp.internal",):
        out = _outcome(partial(bo.require_browser_origin_in_boundary, origin, declared))
        check(cid, f"declared origin {origin!r} admitted ({out!r})", out is None)
    out = _outcome(
        partial(bo.require_browser_origin_in_boundary, "https://ui.corp.internal:443", declared)
    )
    check(cid, f"the default port written out is refused ({out!r})", _refused(out))
    cases: tuple[tuple[str, str | None, pb.PrivateBoundary], ...] = (
        ("another port", "https://ui.corp.internal:8443", declared),
        ("another scheme", "http://ui.corp.internal", declared),
        ("another host", "https://other.corp.internal", declared),
        ("a mixed-case spelling", "https://UI.corp.internal", declared),
        ("a trailing dot", "https://ui.corp.internal.", declared),
        ("userinfo", "https://user@ui.corp.internal", declared),
        ("a wildcard origin", "https://*.corp.internal", declared),
        ("a subdomain of the declared host", "https://a.ui.corp.internal", declared),
        ("a path", "https://ui.corp.internal/app", declared),
        ("none configured", None, declared),
        ("nothing declared", "https://ui.corp.internal", _boundary()),
        ("declared on preview only", "https://ui.corp.internal", _boundary(preview=[WEB])),
    )
    for label, origin_or_none, boundary in cases:
        out = _outcome(partial(bo.require_browser_origin_in_boundary, origin_or_none, boundary))
        check(cid, f"{label}: refused, typed and content-free ({out!r})", _refused(out))
    # no wildcard: a `*` host on the manifest is refused by the loader, or matches nothing
    wild = _outcome(lambda: _boundary(browser=[_origin("https", "*.corp.internal", 443)]))
    if isinstance(wild, pb.PrivateBoundary):
        out = _outcome(
            partial(bo.require_browser_origin_in_boundary, "https://ui.corp.internal", wild)
        )
        check(cid, f"a wildcard entry admits no origin under it ({out!r})", _refused(out))
    else:
        check(
            cid,
            f"a wildcard entry is refused by the loader ({wild!r})",
            isinstance(wild, Exception),
        )
    out = _outcome(lambda: bo.require_browser_origin_in_boundary("ftp://x", None))
    check(cid, f"no boundary checks nothing ({out!r})", out is None)
    check(
        cid,
        "the refusal's message is the stated one",
        str(bo.BrowserOriginNotPermittedError())
        == "the browser origin is not permitted by the private boundary",
    )


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def test_start() -> None:
    """create_app's browser-origin start check, through the real app factory."""
    cid = "FTF-H027-P3C1A-START"
    from packages.litellm_client import gateway_transport
    from packages.security.boundary_database import PlatformDatabaseNotPermittedError

    idp = _origin("https", "idp.internal.example", 443, name="idp")
    gw = _origin("https", "litellm.internal.example", 443, name="litellm")
    app_env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:s3cr3t@db.internal:5432/sovra",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example:443",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": "https://idp.internal.example",
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": "https://factory.internal.example/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "https://idp.internal.example/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "https://idp.internal.example:443/token",
        "SOVRA_OIDC_JWKS_URI": "https://idp.internal.example:443/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "https://factory.internal.example",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": "not-a-real-signing-key",
    }
    factory = _origin("https", "factory.internal.example", 443)
    old = {k: os.environ.get(k) for k in app_env}
    os.environ.update(app_env)
    try:
        import app.main as main_module

        for label, boundary, refusal in (
            (
                "identity declared, no gateway",
                _boundary(identity=[idp]),
                gateway_transport.GatewayNotPermittedError,
            ),
            (
                "identity and gateway declared, no browser origin",
                _boundary(identity=[idp], gateway=[gw]),
                bo.BrowserOriginNotPermittedError,
            ),
            (
                "the origin declared on another port",
                _boundary(identity=[idp], gateway=[gw], browser=[dict(factory, port=8443)]),
                bo.BrowserOriginNotPermittedError,
            ),
            # past the browser check, the next refusal is the undeclared platform database
            (
                "identity, gateway and browser origin declared",
                _boundary(identity=[idp], gateway=[gw], browser=[factory]),
                PlatformDatabaseNotPermittedError,
            ),
        ):
            with _ProcessBoundary(boundary):
                out = _outcome(main_module.create_app)
            check(cid, f"create_app, {label}: {refusal.__name__} ({out!r})", type(out) is refusal)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    create = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_app"
    )
    order = [
        c.func.id
        for c in ast.walk(create)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
    ]
    check(
        cid,
        "create_app checks the browser origin after the gateway",
        "require_browser_origin_in_boundary" in order
        and order.index("require_gateway_in_boundary")
        < order.index("require_browser_origin_in_boundary"),
    )
    call = next(
        c
        for c in ast.walk(create)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Name)
        and c.func.id == "require_browser_origin_in_boundary"
    )
    check(
        cid,
        "create_app passes the allowed origin it grants CORS to, and the boundary",
        ast.unparse(call.args[0]) == "settings.allowed_origin"
        and ast.unparse(call.args[1]) == "boundary"
        and "allow_origins=[settings.allowed_origin]" in ast.unparse(create),
    )


def _compose_default_origin() -> str:
    web = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["factory-web"]
    m = re.fullmatch(r"\$\{SOVRA_FRONT_DOOR_ADDRESS:-([^}]+)\}:(\d+):(\d+)", web["ports"][0])
    assert m, web["ports"]
    return f"http://{m.group(1)}:{m.group(2)}"


def test_manifests() -> None:
    cid = "FTF-H027-P3C1A-MANIFESTS"
    compact = json.loads(COMPACT.read_text(encoding="utf-8"))["surfaces"]["browser"]
    default = _compose_default_origin()
    want = bo.origin_endpoint_url(default)
    got = [f"{e['scheme']}://{e['host']}:{e['port']}/" for e in compact]
    check(
        cid,
        f"the compact manifest declares exactly the compose file's default origin {default} "
        f"({got})",
        got == [want] and compact[0]["network"] == f"{compact[0]['host']}/32",
    )
    placement = PLACEMENT.read_text(encoding="utf-8")
    m = re.search(r'"SOVRA_PUBLIC_WEB_ORIGIN": "([^"]+)"', placement)
    check(
        cid,
        "the placement's live run uses that default origin",
        m is not None and m.group(1) == default,
    )
    loaded = pb.load_private_boundary(str(COMPACT))
    check(
        cid,
        "the compact manifest admits its default origin and nothing else on browser",
        _outcome(lambda: bo.require_browser_origin_in_boundary(default, loaded)) is None
        and _refused(
            _outcome(lambda: bo.require_browser_origin_in_boundary("http://127.0.0.1:3001", loaded))
        ),
    )
    plane = yaml.safe_load(PLANE.read_text(encoding="utf-8"))
    check(
        cid,
        "the private data plane declares no default browser origin (the operator's declaration)",
        plane["surfaces"]["browser"] == [],
    )
    helm = HELM_BOUNDARY.read_text(encoding="utf-8")
    block = helm[helm.index("$origin := .Values.provided.browserOrigin") :]
    block = block[: block.index("telemetry:")]
    check(
        cid,
        "the chart renders browser only from the operator's provided.browserOrigin, else []",
        "host: {{ $origin.host }}" in block
        and "port: {{ $origin.port }}" in block
        and "scheme: {{ $origin.scheme }}" in block
        and "{{- if $origin.host }}" in block
        and "browser: []" in block
        and "$api" not in block,
    )
    values = yaml.safe_load(HELM_VALUES.read_text(encoding="utf-8"))
    check(
        cid,
        "the chart's default declares no browser origin",
        values["provided"]["browserOrigin"]["host"] == "",
    )
    for path in HELM_TEST_VALUES:
        v = yaml.safe_load(path.read_text(encoding="utf-8"))
        o = v["provided"]["browserOrigin"]
        declared = f"{o.get('scheme', 'https')}://{o['host']}:{o['port']}/"
        check(
            cid,
            f"{path.name}: browserOrigin is exactly settings.publicWebOrigin ({declared})",
            declared == bo.origin_endpoint_url(v["settings"]["publicWebOrigin"]),
        )
    report = REPORT.read_text(encoding="utf-8")
    from packages.security import zero_egress_qualification_report as zeq

    check(
        cid,
        "the zero-egress report's private_boundary_enforced probe names browser",
        "browser" in zeq.PROBES["private_boundary_enforced"].surfaces and bool(report),
    )
    check(
        cid,
        "browser is no longer listed as not yet routed",
        '"browser":'
        not in P4C_B.read_text(encoding="utf-8").split("NOT_YET_ROUTED = {", 1)[1].split("}", 1)[0],
    )


# -- the built web app: no absolute URL but the API base --------------------------------------

# Literal strings in the framework's own bundles that are never a load target: XML namespace
# URIs (createElementNS), Next.js / React error-message documentation links, core-js's license
# metadata, and the dummy bases the router and core-js parse URLs against (found in the real
# build of this tree with NEXT_PUBLIC_API_BASE_URL set to a sentinel). Matched exactly or by
# these exact prefixes; anything else absolute is a finding.
INERT_EXACT = frozenset(
    {
        "http://www.w3.org/1998/Math/MathML",
        "http://www.w3.org/1999/xhtml",
        "http://www.w3.org/1999/xlink",
        "http://www.w3.org/2000/svg",
        "http://www.w3.org/XML/1998/namespace",
        "https://github.com/zloirock/core-js",
        # Dummy bases for parsing a path with the URL constructor (`new URL(path, "http://n")`
        # in the Next.js router), never requested.
        "http://n",
        "http://f",
        # core-js's URL / URLSearchParams feature detection (`new URL("https://a@b").username`),
        # parsed only, never requested.
        "https://a",
        "https://a#б",
        "https://a/c%20d?a=1&c=3",
        "https://a@b",
        "https://x",
    }
)
INERT_PREFIXES = (
    "https://nextjs.org/docs/messages/",
    "https://reactjs.org/docs/error-decoder.html?invariant=",
    "https://github.com/zloirock/core-js/blob/",
)
_ABSOLUTE = re.compile(r"(?:https?:)?//[A-Za-z0-9\[][^\s\"'`<>()\\]*", re.I)
_HTML_ATTR = re.compile(
    r"\b(src|href|srcset|action|formaction|poster|data|ping|background|content)\s*=\s*"
    r"(\"[^\"]*\"|'[^']*'|[^\s>]+)",
    re.I,
)
_CSS_REF = re.compile(r"(url\(\s*['\"]?([^'\")]+)|@import\s+['\"]([^'\"]+))", re.I)


def _files(built: Path) -> Iterator[Path]:
    for sub in ("static", "server/pages"):
        base = built / sub
        if base.is_dir():
            for f in sorted(base.rglob("*")):
                if f.suffix in (".js", ".html", ".css") and f.is_file():
                    yield f


def scan_built(built: Path, api_base: str) -> list[str]:
    """Findings: every absolute or protocol-relative URL in the built HTML, JS and CSS that is
    neither the build's API base nor an inert framework literal, and every HTML attribute or CSS
    reference that loads from another origin."""
    base = api_base.rstrip("/")
    findings: list[str] = []
    seen = 0
    for f in _files(built):
        seen += 1
        text = f.read_text(encoding="utf-8", errors="replace")
        rel = f.relative_to(built).as_posix()
        for m in _ABSOLUTE.finditer(text):
            url = m.group(0)
            start = m.start()
            if not url.lower().startswith(("http:", "https:")):
                # protocol-relative only when it opens a string or an attribute value
                if start == 0 or text[start - 1] not in "\"'`=( ":
                    continue
                # a JS line comment or regex fragment is not a host: require a dotted host
                if not re.match(r"//[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", url):
                    continue
            if url == base or url.startswith(base + "/"):
                continue
            if url in INERT_EXACT or url.startswith(INERT_PREFIXES):
                continue
            findings.append(f"{rel}: {url[:120]}")
        if f.suffix == ".html":
            for m in _HTML_ATTR.finditer(text):
                value = m.group(2).strip("\"'").strip()
                for part in re.split(r",\s*", value) if m.group(1).lower() == "srcset" else [value]:
                    target = part.split()[0] if part.split() else ""
                    if m.group(1).lower() == "content":
                        target = target.split("url=", 1)[1] if "url=" in target.lower() else ""
                    if re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", target, re.I) and not (
                        target.startswith(base) or target.lower().startswith(("data:", "#"))
                    ):
                        if target not in INERT_EXACT:
                            findings.append(f"{rel}: {m.group(1)}={target[:120]}")
        if f.suffix in (".css", ".html"):
            for m in _CSS_REF.finditer(text):
                target = (m.group(2) or m.group(3) or "").strip()
                if re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", target, re.I) and not target.startswith(
                    ("data:", base)
                ):
                    findings.append(f"{rel}: {target[:120]}")
    if seen == 0:
        findings.append(f"no built HTML, JS or CSS under {built}")
    return sorted(set(findings))


def _fake_build(dir_: Path, html: str = "", js: str = "", css: str = "") -> Path:
    (dir_ / "server" / "pages").mkdir(parents=True)
    (dir_ / "static" / "chunks").mkdir(parents=True)
    (dir_ / "server" / "pages" / "index.html").write_text(
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="/_next/static/css/a.css"/>'
        '<script src="/_next/static/chunks/main.js" defer=""></script>'
        + html
        + "</head><body></body></html>",
        encoding="utf-8",
    )
    (dir_ / "static" / "chunks" / "main.js").write_text(
        'var a="https://api.scan.invalid:8443";fetch(a+"/v1/x");'
        'document.createElementNS("http://www.w3.org/2000/svg","svg");'
        'var e="https://nextjs.org/docs/messages/gssp-export";' + js,
        encoding="utf-8",
    )
    (dir_ / "static" / "chunks" / "a.css").write_text(
        "body{background:url(/_next/static/media/x.png)}" + css, encoding="utf-8"
    )
    return dir_


def test_scan(built: Path | None, api_base: str | None) -> None:
    cid = "FTF-H027-P3C1A-SCAN"
    base = "https://api.scan.invalid:8443"
    with tempfile.TemporaryDirectory() as tmp:
        clean = scan_built(_fake_build(Path(tmp) / "clean"), base)
        check(cid, f"a build with only the API base and inert literals passes ({clean})", not clean)
        for label, kw in (
            ("an external script tag", {"html": '<script src="https://cdn.example.com/a.js">'}),
            ("a protocol-relative script", {"html": '<script src="//cdn.example.com/a.js">'}),
            ("an external stylesheet", {"html": '<link href="https://fonts.example.com/c.css">'}),
            ("a preconnect", {"html": '<link rel="preconnect" href="https://fonts.example.com">'}),
            (
                "an external image srcset",
                {"html": '<img srcset="/a.png 1x, https://i.example.com/b.png 2x">'},
            ),
            (
                "a meta refresh away",
                {"html": '<meta http-equiv="refresh" content="0;url=https://x.example.com/">'},
            ),
            ("a fetch to another origin", {"js": 'fetch("https://telemetry.example.com/c")'}),
            ("an analytics import", {"js": 'import("https://analytics.example.com/a.js")'}),
            ("a protocol-relative JS URL", {"js": 'var u="//cdn.example.com/x.js";'}),
            ("the API host on another port", {"js": 'fetch("https://api.scan.invalid:9443/x")'}),
            (
                "a look-alike of the API base",
                {"js": 'fetch("https://api.scan.invalid:8443.evil.example/x")'},
            ),
            ("a namespace look-alike", {"js": 'fetch("http://www.w3.org/2000/svg/../x")'}),
            (
                "an external CSS font",
                {"css": "@font-face{src:url(https://fonts.example.com/f.woff2)}"},
            ),
            ("a CSS import", {"css": '@import "https://fonts.example.com/c.css";'}),
            (
                "another scheme in an HTML attribute",
                {"html": '<img src="ftp://files.example.com/a.png">'},
            ),
            (
                "another scheme in CSS",
                {"css": "body{background:url(ftp://files.example.com/b.png)}"},
            ),
            (
                "a framework host outside its docs path",
                {"js": 'fetch("https://nextjs.org/telemetry")'},
            ),
        ):
            name = re.sub(r"\W+", "-", label)
            found = scan_built(_fake_build(Path(tmp) / name, **kw), base)
            check(cid, f"{label} is a finding ({found})", bool(found))
        empty = Path(tmp) / "empty"
        empty.mkdir()
        check(
            cid,
            "an empty build directory is a finding, never a pass",
            bool(scan_built(empty, base)),
        )
    if built is not None:
        assert api_base, "--api-base is required with --built"
        found = scan_built(built, api_base)
        check(
            cid,
            f"the built web app at {built} loads nothing but its API base ({found[:20]})",
            not found,
        )
        print(f"scanned {built}: {len(found)} finding(s)")


FAULTS: list[tuple[Path, str, str, str]] = [
    (
        MODULE,
        "no boundary check at all",
        r"    if boundary is None:\n        return\n",
        "    return\n",
    ),
    (
        MODULE,
        "an unparseable origin admitted",
        r"    if url is None or classify_destination",
        "    if url is None:\n        return\n    if classify_destination",
    ),
    (
        MODULE,
        "the check on another surface",
        r'BROWSER_SURFACE = "browser"',
        'BROWSER_SURFACE = "preview"',
    ),
    (
        MODULE,
        "default ports swapped",
        r'\{"http": 80, "https": 443\}',
        '{"http": 443, "https": 80}',
    ),
    # FTF-H027-P3c-2 (E1): a path, query or fragment now fails the canonical-spelling comparison.
    (
        MODULE,
        "any spelling admitted (a path, a query, a fragment)",
        r"    if origin != written or port == default or netloc\.endswith\(\":\"\):\n"
        r"        return None\n",
        "",
    ),
    (MODULE, "userinfo admitted", r'    if "@" in parsed\.netloc:\n        return None\n', ""),
    (
        MODULE,
        "the host lowercased (case-insensitive match)",
        r"    netloc = parsed\.netloc\n",
        "    netloc = parsed.netloc.lower()\n",
    ),
    # ("a trailing dot dropped from the host" is no longer a separate fault: since FTF-H027-P3c-2
    # a host rewritten in any way fails the canonical-spelling comparison; the near-miss case
    # "a trailing dot" above still asserts the refusal.)
    (
        MAIN,
        "the start check removed",
        r"    require_browser_origin_in_boundary\(settings\.allowed_origin, boundary\)\n",
        "",
    ),
    (
        COMPACT,
        "the compact manifest's origin on another port",
        r'"host": "127\.0\.0\.1", "port": 3000',
        '"host": "127.0.0.1", "port": 3001',
    ),
    (
        PLANE,
        "a default origin in the private data plane",
        r"  browser: \[\]\n",
        "  browser:\n    - {name: api, scheme: http, host: 127.0.0.1, port: 8080, "
        "network: 127.0.0.1/32}\n",
    ),
    (
        HELM_BOUNDARY,
        "the chart declares the API itself on browser",
        r"      browser: \[\]\n",
        "      browser:\n        - {name: api, scheme: https, host: {{ $api }}, port: 8443, "
        "network: {{ $svcnet }}}\n",
    ),
    (REPORT, "browser dropped from the probe's surfaces", r'            "browser",\n', ""),
    (
        COMPOSE,
        "the compose file's default origin moved off the manifest's",
        r":3000:3000\"\]",
        ':3001:3000"]',
    ),
    (
        P4C_B,
        "browser left in NOT_YET_ROUTED",
        r"NOT_YET_ROUTED = \{\n",
        'NOT_YET_ROUTED = {\n    "browser": "browser-surface ingress is not routed",\n',
    ),
]
_SCAN_FAULTS: list[tuple[str, str, str]] = [
    (
        "the API-base exemption made a prefix match",
        r"url == base or url\.startswith\(base \+ \"/\"\)",
        "url.startswith(base)",
    ),
    (
        "inert prefixes widened to the host",
        r'"https://nextjs\.org/docs/messages/",',
        '"https://nextjs.org",',
    ),
    ("HTML attributes not checked", r'        if f\.suffix == "\.html":\n', "        if False:\n"),
    (
        "CSS references not checked",
        r'        if f\.suffix in \("\.css", "\.html"\):\n',
        "        if False:\n",
    ),
    ("an empty build passes", r"    if seen == 0:\n", "    if False:\n"),
]


def run_faults() -> None:
    this = Path(__file__).resolve()
    targets = [(p, d, pat, rep) for p, d, pat, rep in FAULTS] + [
        (this, d, pat, rep) for d, pat, rep in _SCAN_FAULTS
    ]
    originals = {p: p.read_text(encoding="utf-8") for p, *_ in targets}
    try:
        for path, description, pattern, replacement in targets:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1)
            check("FTF-H027-P3C1A-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            if path == this:
                # the scanner's own faults run from a mutated copy (the running file stays intact)
                fd, copy = tempfile.mkstemp(suffix=".py", dir=this.parent)
                os.close(fd)
                Path(copy).write_text(mutated, encoding="utf-8")
                argv = [sys.executable, copy]
            else:
                path.write_text(mutated, encoding="utf-8")
                argv = [sys.executable, str(this)]
            try:
                proc = subprocess.run(
                    argv,
                    env={
                        **os.environ,
                        "FTFH027P3C1A_SUITE_FAULT": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                if path == this:
                    os.unlink(copy)
                else:
                    path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P3C1A-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            if path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")


def main(argv: list[str]) -> int:
    built = api_base = None
    if "--built" in argv:
        built = Path(argv[argv.index("--built") + 1])
    if "--api-base" in argv:
        api_base = argv[argv.index("--api-base") + 1]
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    test_origin()
    test_start()
    test_manifests()
    test_scan(built, api_base)
    if (
        os.environ.get("FTFH027P3C1A_SUITE_FAULT") != "1"
        and built is None
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-1a: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3c-1a: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
