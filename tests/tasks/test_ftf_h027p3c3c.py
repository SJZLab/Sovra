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
  A3 the upload origin must be https in every placement: both shipped placements' upload stores
     serve TLS only.
- FTF-H027P3C3C-TABLE: the closure table (docs/certifications/ftf-h027-closure.md) names every
  slice, every manifest destination per placement, and every open item with its follow-up id.

Every fault is applied to a copy (csp.mjs in a temporary directory, the table text in memory) and
must be reported; nothing in the checkout is changed.

Run directly: uv run python3 tests/tasks/test_ftf_h027p3c3c.py
"""

from __future__ import annotations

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
    ("A3: an http upload origin", API, "http://store.corp.internal:8333"),
    ("A3: an http upload origin on loopback", API, "http://127.0.0.1:8333"),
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
        r'if \(!origin\.startsWith\("https://"\)\)',
        "if (false)",
    ),
    (
        "A3: http admitted for the upload origin",
        r'!origin\.startsWith\("https://"\)',
        '!origin.startsWith("http")',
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
    table = TABLE.read_text(encoding="utf-8")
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
    total = len(CSP_FAULTS) + len(TABLE_FAULTS)
    print(f"FTF-H027-P3c-3c: all checks passed ({total} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
