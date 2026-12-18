#!/usr/bin/env python3
"""FTF-H027-P3c-3c -- FTF-H027's closure: the parent's closure table and the folded advisories.

Criteria:
- FTF-H027P3C3C-CSP (advisories P3c-1b-A1..A3, apps/web/csp.mjs):
  A1 credentials in the API base stop the build. The API base is compiled into the client
     bundle as written and the parsed origin drops credentials, so the explicit check is the only
     one that sees them: pinned here on the API base (on the upload origin the bare-origin
     comparison refuses them too, which is why the certified P3c-1b fault on it stayed GREEN).
  A2 a host written with its trailing dot (another origin to a browser) stops the build, for the
     API base and the upload origin alike.
  A3 with an https API base the upload origin must be https: both shipped placements serve the
     app and the upload store over TLS. Only an all-plain-http build (the live-build proof's http
     run, a local build) may name an http upload origin; that configuration is pinned as building.
- FTF-H027P3C3C-DNSADV (P3c-3a's certified advisories): the chart's resolver address check is one
  anchored alternation (IPv4 octets 0-255, IPv6 with two or more colons), applied here to the
  template's own pattern; the render refusals include near-miss host names and addresses; PB10
  asks MLflow (a reused engine on internal networks only, no resolver option) as well; the
  runbook states the engine version the loopback resolver relies on.
- FTF-H027P3C3C-PINS (certifier advisory J1): the table's section 3 "Pinned unreached" column for
  each placement equals the evidence pins the placement tests carry (EVIDENCE_UNREACHED in
  test_internal_placement.py and test_internal_production.py), and the compact row lists
  `secrets` as empty exactly when infra/internal/boundary.json declares nothing there.
- FTF-H027P3C3C-TABLE: the closure table (docs/certifications/ftf-h027-closure.md) names every
  slice, every manifest destination per placement, and every open item with its follow-up id.

Every fault is applied to a copy (csp.mjs in a temporary directory, the table text in memory) and
must be reported; nothing in the checkout is changed.

Run directly: uv run python3 tests/tasks/test_ftf_h027p3c3c.py
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CSP = ROOT / "apps" / "web" / "csp.mjs"
TABLE = ROOT / "docs" / "certifications" / "ftf-h027-closure.md"
HELPERS = ROOT / "infra" / "internal" / "helm" / "templates" / "_helpers.tpl"
PRODUCTION = ROOT / "tests" / "integration" / "test_internal_production.py"
PLACEMENT = ROOT / "tests" / "integration" / "test_internal_placement.py"
RUNBOOK = ROOT / "infra" / "internal" / "README.md"
ADDRESSES = ("10.96.0.53", "0.0.0.0", "255.255.255.255", "fd00::53", "::1", "2001:db8::1:53")
NOT_ADDRESSES = (
    "dns10.0.0.1",
    "10.0.0.1.attacker.example",
    "999.1.1.1",
    "256.0.0.1",
    ":",
    "dns.corp.internal",
    "10.0.0.1:53",
    "10.0.0",
    "host::1",
    "::1 10.0.0.1",
)

SLICES = (
    "P1",
    "P2",
    "P3a",
    "P3b",
    "P3c-1a",
    "P3c-1b",
    "P3c-2",
    "P3c-3a",
    "P3c-3b",
    "P3c-3c",
    "P4a",
    "P4b",
    "P4c-A (gateway)",
    "P4c-1",
    "P4c-B",
    "P4c-B2",
    "P4c-B3",
    "P4c-C (+F1)",
)
SURFACES = (
    "source",
    "preview",
    "data",
    "training",
    "embedding",
    "judge",
    "registry",
    "history",
    "browser",
    "telemetry",
    "identity",
    "gateway",
    "secrets",
    "review",
)
FOLLOW_UPS = tuple(f"FTF-H027-F{n}" for n in range(4, 13))

FAILURES: list[str] = []

API = "https://api.corp.internal"
STORE = "https://store.corp.internal:8333"


def check(cid: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def policy(module: Path, api: str, upload: str) -> tuple[int, str]:
    node = shutil.which("node")
    assert node, "node is required"
    script = (
        f"import {{ contentSecurityPolicy }} from {module.as_uri()!r};"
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


# (label, API base, upload origin): each must stop the build.
REFUSED: list[tuple[str, str, str]] = [
    ("A1: a user in the API base", "https://user@api.corp.internal/base", ""),
    ("A1: a user and password in the API base", "https://user:pw@api.corp.internal", ""),
    ("A1: an empty user in the API base", "https://@api.corp.internal", ""),
    ("A2: the API host with a trailing dot", "https://api.corp.internal./base", ""),
    ("A2: the API host with a trailing dot and a port", "https://api.corp.internal.:8443", ""),
    ("A2: the upload host with a trailing dot", API, "https://store.corp.internal.:8333"),
    ("A3: an http upload origin under an https API base", API, "http://store.corp.internal:8333"),
    ("A3: an http loopback upload origin under an https API base", API, "http://127.0.0.1:8333"),
]
# (label, API base, upload origin, connect-src): each must build exactly this.
ADMITTED: list[tuple[str, str, str, str]] = [
    ("an https API base and upload origin", API, STORE, f"'self' {API} {STORE}"),
    (
        "an http API base (the compact API behind the organisation's terminator)",
        "http://127.0.0.1:8080",
        "",
        "'self' http://127.0.0.1:8080",
    ),
    ("a dot inside the host", "https://api.corp.internal", "", f"'self' {API}"),
    (
        "the live-build proof's all-http run (apps/web/tests/live_build/styles.livebuild.ts)",
        "http://127.0.0.1:41001",
        "http://127.0.0.1:41002",
        "'self' http://127.0.0.1:41001 http://127.0.0.1:41002",
    ),
]


def csp_problems(module: Path) -> list[str]:
    found: list[str] = []
    for label, api, upload in REFUSED:
        code, out = policy(module, api, upload)
        if code == 0:
            found.append(f"{label} was admitted ({out!r})")
    for label, api, upload, connect in ADMITTED:
        code, out = policy(module, api, upload)
        if code != 0 or f"connect-src {connect};" not in out:
            found.append(f"{label}: {code} {out!r}")
    return found


CSP_FAULTS: list[tuple[str, str, str]] = [
    (
        "A1: the credentials check removed",
        r'  if \(url\.username \|\| url\.password \|\| value\.includes\("@"\)\) \{\n'
        r"    throw new Error\(`\$\{name\} must not carry credentials`\);\n  \}\n",
        "",
    ),
    (
        "A1: only a password counted as a credential",
        r'url\.username \|\| url\.password \|\| value\.includes\("@"\)',
        "url.password",
    ),
    ("A2: the trailing-dot check removed", r'if \(url\.hostname\.endsWith\("\."\)\)', "if (false)"),
    (
        "A3: the https requirement removed",
        r'if \(apiOrigin\(env\)\.startsWith\("https://"\) && !origin\.startsWith\("https://"\)\)',
        "if (false)",
    ),
    (
        "A3: http admitted for the upload origin",
        r'!origin\.startsWith\("https://"\)\)',
        '!origin.startsWith("http"))',
    ),
    (
        "A3: https required whatever the API base (the live-build http run stops building)",
        r'apiOrigin\(env\)\.startsWith\("https://"\) && ',
        "",
    ),
]


def dns_problems(helpers: str, production: str, placement: str, runbook: str) -> list[str]:
    found: list[str] = []
    octet = re.search(r'\{\{- \$octet := "([^"]+)" -\}\}\n\{\{- \$ip := printf', helpers)
    shape = re.search(r'\{\{- \$ip := printf "([^"]+)" \$octet \$octet -\}\}', helpers)
    if not octet or not shape or "regexMatch $ip (toString .)" not in helpers:
        return ["the resolver address check is not the one anchored pattern"]
    pattern = shape.group(1).replace("\\\\", "\\") % (octet.group(1), octet.group(1))
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return [f"the resolver address pattern does not compile: {exc}"]
    found += [f"{a!r} refused" for a in ADDRESSES if not compiled.search(a)]
    found += [f"{a!r} admitted" for a in NOT_ADDRESSES if compiled.search(a)]
    cases = '        for value in ("dns10.0.0.1", "10.0.0.1.attacker.example", "999.1.1.1", ":")\n'
    if production.count(cases) != 1:
        found.append("the render refusals lack the near-miss resolver values")
    if 'DNS_ENGINE_NAMES = {"mlflow": ("postgres",)}' not in placement or (
        "for service, own in {**DNS_OWN_NAMES, **DNS_ENGINE_NAMES}.items():" not in placement
    ):
        found.append("PB10 does not ask MLflow")
    if (
        "- **Engine version.** The loopback resolver relies on Docker Engine 28.0 or later"
        not in runbook
    ):
        found.append("the runbook does not state the engine version")
    return found


# FTF-H027-J2 / J3: the chart's address rules, compiled from the template and judged in Python.
UNSPECIFIED = ("0.0.0.0", "::", "::0", "0::", "0:0:0:0:0:0:0:0", "0000::0000", "::0:0")
SPECIFIED = ("10.96.0.53", "::1", "fd00::53", "0.0.0.1", "100.0.0.0", "::10", "2001:db8::1:53")
# FTF-H027-J2-F1: IPv4-mapped resolvers, refused in every spelling (the dotted one by the shape).
MAPPED = (
    "::ffff:0:0",
    "::ffff:0000:0000",
    "::FFFF:0:0",
    "::ffff:7f00:1",
    "0:0:0:0:0:ffff:0:0",
    "0::ffff:a00:1",
    "0000:0000:0000:0000:0000:ffff:0:0",
    "::ffff:0.0.0.0",
)
NOT_MAPPED = ("fd00::53", "::1", "2001:db8::ffff:1:2", "fd00:ffff::1", "10.96.0.53")
THIS_NETWORK = ("0.0.0.0/8", "0.0.0.0/32", "0.1.2.3/32", "0.255.255.255/32", "0.128.0.0/9")
OTHER_NETWORKS = ("1.0.0.0/8", "1.0.0.0/32", "10.0.0.0/8", "255.255.255.255/32")
NETWORKS = ("10.0.0.0/8", "192.168.1.0/24", "10.20.0.0/16", "255.255.255.255/32", "1.2.3.4/32")
NOT_NETWORKS = (
    "256.0.0.0/8",
    "10.256.0.0/16",
    "10.0.0.01/32",
    "010.0.0.0/8",
    "10.00.0.0/16",
    "1.2.3/24",
    "10.0.0.0/7",
    "10.0.0.0/33",
    "10.0.0.0/08",
    "10.0.0.0",
    " 10.0.0.0/8",
    "10.0.0.0/8 ",
)


def address_problems(helpers: str, production: str) -> list[str]:
    """J2: the resolver may not be an unspecified address in any spelling (render rows too);
    J3: sovra.network's CIDR pattern takes octets 0-255 without leading zeros, /8 to /32 only."""
    found: list[str] = []
    unspecified = re.search(
        r'\{\{- range \$servers \}\}\{\{ if regexMatch "([^"]+)" \(toString \.\) \}\}'
        r'\{\{ fail \(printf "clusterDns\.nameservers must not be an unspecified address',
        helpers,
    )
    if not unspecified:
        found.append("the resolver has no unspecified-address refusal")
    else:
        rule = re.compile(unspecified.group(1).replace("\\\\", "\\"))
        found += [f"resolver {a!r} admitted" for a in UNSPECIFIED if not rule.search(a)]
        found += [f"resolver {a!r} refused as unspecified" for a in SPECIFIED if rule.search(a)]
    network = re.search(
        r'\{\{- define "sovra\.network" -\}\}.*?\{\{- \$octet := "([^"]+)" -\}\}\n'
        r'\{\{- if not \(regexMatch \(printf "([^"]+)" \$octet \$octet\) \$c\) -\}\}',
        helpers,
        re.S,
    )
    if not network:
        found.append("sovra.network has no octet-checked CIDR pattern")
    else:
        octet = network.group(1)
        cidr = re.compile(network.group(2).replace("\\\\", "\\") % (octet, octet))
        found += [f"network {n!r} refused" for n in NETWORKS if not cidr.search(n)]
        found += [f"network {n!r} admitted" for n in NOT_NETWORKS if cidr.search(n)]
    # J2-F1: every IPv4-mapped resolver is refused (judged on the whole admission: the shape,
    # the unspecified rule and the mapped rule together).
    shape = re.search(r'\{\{- \$ip := printf "([^"]+)" \$octet \$octet -\}\}', helpers)
    octet_rs = re.search(r'\{\{- \$octet := "([^"]+)" -\}\}\n\{\{- \$ip := printf', helpers)
    mapped = re.search(
        r'\{\{- range \$servers \}\}\{\{ if regexMatch "([^"]+)" \(toString \.\) \}\}'
        r'\{\{ fail \(printf "clusterDns\.nameservers must not be an IPv4-mapped address',
        helpers,
    )
    if not (shape and octet_rs and unspecified and mapped):
        found.append("the resolver has no IPv4-mapped refusal")
    else:
        o = octet_rs.group(1)
        admit_shape = re.compile(shape.group(1).replace("\\\\", "\\") % (o, o))
        refuse = [re.compile(r.group(1).replace("\\\\", "\\")) for r in (unspecified, mapped)]

        def admitted(value: str) -> bool:
            return bool(admit_shape.search(value)) and not any(r.search(value) for r in refuse)

        found += [f"resolver {a!r} admitted (IPv4-mapped)" for a in MAPPED if admitted(a)]
        found += [f"resolver {a!r} refused" for a in (*SPECIFIED, *NOT_MAPPED) if not admitted(a)]
    # J2-F1: sovra.network refuses all of 0.0.0.0/8 (the template's bound, judged here).
    bound = re.search(
        r"\{\{- if lt \$ip (\d+) -\}\}\n" r'\{\{- fail \(printf "%s must not overlap 0\.0\.0\.0/8',
        helpers,
    )
    if not bound:
        found.append("sovra.network has no 0.0.0.0/8 refusal")
    else:
        limit = int(bound.group(1))

        def refused(cidr: str) -> bool:
            a, b, c, d = (int(x) for x in cidr.split("/")[0].split("."))
            return a * 16777216 + b * 65536 + c * 256 + d < limit

        found += [f"network {n!r} admitted (0.0.0.0/8)" for n in THIS_NETWORK if not refused(n)]
        found += [f"network {n!r} refused" for n in OTHER_NETWORKS if refused(n)]
    rows = '        for value in ("0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0")\n'
    if production.count(rows) != 1:
        found.append("the render refusals lack the unspecified resolver values")
    if '"provided.network=0.0.0.0/8"' not in production:
        found.append("no render row for the network 0.0.0.0/8")
    if '"provided.network=0.1.2.3/32"' not in production:
        found.append("no render row for the network 0.1.2.3/32")
    mapped_rows = (
        '        for value in ("::ffff:0:0", "::ffff:0000:0000", "::FFFF:7f00:1", '
        '"0:0:0:0:0:ffff:0:0")\n'
    )
    if production.count(mapped_rows) != 1:
        found.append("the render refusals lack the IPv4-mapped resolver values")
    return found


ADDRESS_FAULTS: list[tuple[str, str, str, str]] = [
    (
        "helpers",
        "the unspecified resolver check removed",
        r'\{\{ if regexMatch "\^\(\[0:\]\+',
        '{{ if regexMatch "^(x',
    ),
    ("helpers", "IPv6 unspecified spellings admitted", r"\^\(\[0:\]\+\|", "^(::|"),
    ("helpers", "0.0.0.0 admitted as a resolver", r"\|0\\\\\.0\\\\\.0\\\\\.0\)\$", ")$"),
    (
        "helpers",
        "J3: any three digits as a network octet (256 accepted)",
        r'(?s)(\{\{- define "sovra\.network" -\}\}.*?\{\{- \$octet := )"[^"]+"',
        r'\1"[0-9]{1,3}"',
    ),
    (
        "helpers",
        "J3: a leading zero accepted in a network octet",
        r'(?s)(\{\{- define "sovra\.network" -\}\}.*?\{\{- \$octet := )"[^"]+"',
        r'\1"0?(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"',
    ),
    (
        "helpers",
        "J3: a /7 prefix accepted",
        r"/\(8\|9\|\[12\]\[0-9\]\|3\[0-2\]\)\$",
        "/(7|8|9|[12][0-9]|3[0-2])$",
    ),
    (
        "helpers",
        "J2-F1: the 0.0.0.0/8 network check removed",
        r"\{\{- if lt \$ip 16777216 -\}\}",
        "{{- if false -}}",
    ),
    (
        "production",
        "J2: a resolver render row dropped",
        r'for value in \("0\.0\.0\.0", ',
        "for value in (",
    ),
    (
        "helpers",
        "J2-F1: only the unspecified address refused (0.1.2.3/32 accepted)",
        r"if lt \$ip 16777216",
        "if lt $ip 1",
    ),
    (
        "helpers",
        "J2-F1: the IPv4-mapped resolver refusal removed",
        r'\{\{ if regexMatch "\^\[0:\]\*:\[fF\]\{4\}:"',
        '{{ if regexMatch "^$"',
    ),
    (
        "helpers",
        "J2-F1: the mapped refusal case-sensitive (::FFFF: admitted)",
        r"\[fF\]\{4\}:",
        "ffff:",
    ),
    (
        "production",
        "J2-F1: the 0.1.2.3/32 render row dropped",
        r'"provided\.network=0\.1\.2\.3/32"',
        '"provided.network=0.1.2.4/32"',
    ),
]


DNS_FAULTS: list[tuple[str, str, str, str]] = [
    ("helpers", "the alternation anchored on one side only", r'printf "\^\(%s', 'printf "(^%s'),
    (
        "helpers",
        "any octet of three digits",
        r"\$octet \$octet -\}\}",
        '"[0-9]{1,3}" "[0-9]{1,3}" -}}',
    ),
    ("helpers", "an IPv6 address with one colon", r"\{2,7\}\)\$", "{1,7})$"),
    (
        "helpers",
        "the check not applied",
        r"regexMatch \$ip \(toString \.\)",
        'regexMatch ".*" (toString .)',
    ),
    ("production", "a near-miss render case dropped", r'"999\.1\.1\.1", ":"\)', '"999.1.1.1")'),
    (
        "placement",
        "MLflow not asked",
        r"\{\*\*DNS_OWN_NAMES, \*\*DNS_ENGINE_NAMES\}",
        "DNS_OWN_NAMES",
    ),
    ("runbook", "the engine version unstated", r"- \*\*Engine version\.\*\*", "- Version."),
]


COMPACT_MANIFEST = ROOT / "infra" / "internal" / "boundary.json"


def _pins(text: str) -> dict[str, dict[str, str]] | None:
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "EVIDENCE_UNREACHED":
            pins: dict[str, dict[str, str]] = ast.literal_eval(value)
            return pins
    return None


def _row(text: str, placement: str) -> list[str] | None:
    for line in text.splitlines():
        if line.startswith(f"| {placement} |"):
            return [c.strip() for c in line.strip().strip("|").split("|")]
    return None


def pins_problems(table: str, placement: str, production: str, manifest: str) -> list[str]:
    found: list[str] = []
    for name, test_text in (("compact", placement), ("chart", production)):
        row = _row(table, name)
        pins = _pins(test_text)
        if row is None or len(row) < 4 or pins is None:
            found.append(f"{name}: no section 3 row or no EVIDENCE_UNREACHED pin")
            continue
        column = row[3]
        stated = set(re.findall(r"\b([a-z]+)/([a-z][a-z0-9-]*)\b", column))
        pinned = {
            (check.removesuffix("_routed"), dest) for check, dests in pins.items() for dest in dests
        }
        if stated != pinned:
            found.append(
                f"{name}: the table states {sorted(stated)}, the pins are {sorted(pinned)}"
            )
        if not pinned and not column.startswith("none"):
            found.append(f"{name}: nothing is pinned but the table does not say none")
    try:
        secrets = json.loads(manifest)["surfaces"]["secrets"]
    except (ValueError, KeyError, TypeError):
        secrets = None
    row = _row(table, "compact")
    empty = re.search(r"Empty: ([^|]*)", row[2]) if row and len(row) > 2 else None
    listed = empty is not None and re.search(r"\bsecrets\b", empty.group(1)) is not None
    if (secrets == []) != listed:
        found.append(
            f"compact: boundary.json secrets is {secrets!r}, the table's empty list says {listed}"
        )
    return found


PINS_FAULTS: list[tuple[str, str, str, str]] = [
    (
        "table",
        "the chart row names a destination nothing pins",
        r"\| secrets/openbao at L05 only",
        "| secrets/openbao and identity/identity-provider at L05 only",
    ),
    (
        "table",
        "the chart row drops the OpenBao pin",
        r"\| secrets/openbao at L05 only",
        "| none at L05",
    ),
    ("table", "the compact row claims a pin", r"\| none \(PB9,", "| secrets/openbao (PB9,"),
    (
        "placement",
        "the compact test pins OpenBao again",
        r"EVIDENCE_UNREACHED: dict\[str, dict\[str, str\]\] = \{\}",
        'EVIDENCE_UNREACHED = {"secrets_routed": {"openbao": "unreachable:name_not_resolved"}}',
    ),
    (
        "production",
        "the chart test pins the gateway again",
        r'    "secrets_routed": \{"openbao": "unreachable:timed_out"\},\n',
        '    "secrets_routed": {"openbao": "unreachable:timed_out"},\n'
        '    "gateway_routed": {"litellm": "unreachable:tls_other"},\n',
    ),
    (
        "manifest",
        "the compact manifest declares OpenBao again",
        r'"secrets": \[\],',
        '"secrets": [{"name": "openbao", "scheme": "http", "host": "openbao", "port": 8200,'
        ' "network": "10.231.4.0/24"}],',
    ),
]


def table_problems(text: str) -> list[str]:
    found: list[str] = []
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    for slice_id in SLICES:
        if not any(line.startswith(f"| {slice_id} |") for line in rows):
            found.append(f"slice {slice_id} has no row")
    for n in range(1, 24):
        if sum(1 for line in rows if line.startswith(f"| C{n} |")) != 1:
            found.append(f"clause C{n} has no single row")
    for line in rows:
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) >= 3 and re.fullmatch(r"C\d+", cells[0]):
            status = cells[2]
            if status.startswith(("OPEN", "PARTIAL")) and not re.search(r"F\d+", status):
                found.append(f"{cells[0]} is {status!r} with no follow-up id")
            if not status.startswith(("PROVEN", "OPEN", "PARTIAL")):
                found.append(f"{cells[0]} has no status")
    for follow_up in FOLLOW_UPS:
        if follow_up not in text:
            found.append(f"{follow_up} is not named")
    for n in range(4, 12):
        if not any(line.startswith(f"| FTF-H027-F{n} |") for line in rows):
            found.append(f"FTF-H027-F{n} has no exercise row")
    for surface in SURFACES:
        if f"`{surface}`" not in text:
            found.append(f"surface {surface} is not covered")
    for placement in ("| compact |", "| chart |", "| local stack |"):
        if not any(line.startswith(placement) for line in rows):
            found.append(f"placement {placement} has no row")
    for advisory in ("A1:", "A2:", "A3:", "**F1 (upload journey):**", "**F2 (`data` is a shared"):
        if advisory not in text:
            found.append(f"advisory {advisory} is not stated")
    return found


TABLE_FAULTS: list[tuple[str, str, str]] = [
    ("a slice row deleted", r"(?m)^\| P4c-1 \|.*\n", ""),
    ("a clause row deleted", r"(?m)^\| C11 \|.*\n", ""),
    ("an open clause without its follow-up", r"\| OPEN as F4 \|", "| OPEN |"),
    ("a partial clause without its follow-up", r"\| PARTIAL, OPEN as F8 \|", "| PARTIAL |"),
    ("an open item's exercise row deleted", r"(?m)^\| FTF-H027-F10 \|.*\n", ""),
    ("a placement row deleted", r"(?m)^\| chart \|.*\n", ""),
    ("the F2 statement deleted", r"- \*\*F2 \(`data` is a shared surface\):\*\*", "- F2"),
    ("a clause row with no status", r"\| C2 \| (.*?) \| PROVEN \|", r"| C2 | \1 | see P1 |"),
]


def main() -> int:
    dns = {
        "helpers": HELPERS.read_text(encoding="utf-8"),
        "production": PRODUCTION.read_text(encoding="utf-8"),
        "placement": PLACEMENT.read_text(encoding="utf-8"),
        "runbook": RUNBOOK.read_text(encoding="utf-8"),
    }
    found = dns_problems(**dns)
    check("FTF-H027P3C3C-DNSADV", f"P3c-3a's advisories folded ({found})", not found)
    for which, description, pattern, replacement in DNS_FAULTS:
        mutated, count = re.subn(pattern, replacement, dns[which])
        reported = dns_problems(**{**dns, which: mutated}) if count == 1 else []
        check(
            "FTF-H027P3C3C-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    found = address_problems(dns["helpers"], dns["production"])
    check("FTF-H027-J2J3", f"the chart's address rules hold ({found})", not found)
    for which, description, pattern, replacement in ADDRESS_FAULTS:
        mutated, count = re.subn(pattern, replacement, dns[which])
        texts = {"helpers": dns["helpers"], "production": dns["production"], which: mutated}
        reported = address_problems(**texts) if count == 1 else []
        check(
            "FTF-H027-J2J3-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    table = TABLE.read_text(encoding="utf-8")
    pin_texts = {
        "table": table,
        "placement": dns["placement"],
        "production": dns["production"],
        "manifest": COMPACT_MANIFEST.read_text(encoding="utf-8"),
    }
    found = pins_problems(**pin_texts)
    check("FTF-H027P3C3C-PINS", f"section 3 equals the placement pins ({found})", not found)
    for which, description, pattern, replacement in PINS_FAULTS:
        mutated, count = re.subn(pattern, replacement, pin_texts[which])
        reported = pins_problems(**{**pin_texts, which: mutated}) if count == 1 else []
        check(
            "FTF-H027P3C3C-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    found = table_problems(table)
    check("FTF-H027P3C3C-TABLE", f"the closure table is complete ({found})", not found)
    for description, pattern, replacement in TABLE_FAULTS:
        mutated, count = re.subn(pattern, replacement, table)
        reported = table_problems(mutated) if count == 1 else []
        check(
            "FTF-H027P3C3C-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    found = csp_problems(CSP)
    check("FTF-H027P3C3C-CSP", f"A1-A3 refused, plain settings admitted ({found})", not found)
    text = CSP.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        for description, pattern, replacement in CSP_FAULTS:
            mutated, count = re.subn(pattern, replacement, text)
            copy = Path(tmp) / f"csp_{abs(hash(description))}.mjs"
            copy.write_text(mutated, encoding="utf-8")
            reported = csp_problems(copy) if count == 1 else []
            check(
                "FTF-H027P3C3C-FAULT",
                f"fault -> RED: {description} ({count} match; {reported[:1]})",
                count == 1 and bool(reported),
            )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-3c: {len(FAILURES)} failure(s)")
        return 1
    total = (
        len(CSP_FAULTS)
        + len(DNS_FAULTS)
        + len(ADDRESS_FAULTS)
        + len(PINS_FAULTS)
        + len(TABLE_FAULTS)
    )
    print(f"FTF-H027-P3c-3c: all checks passed ({total} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
