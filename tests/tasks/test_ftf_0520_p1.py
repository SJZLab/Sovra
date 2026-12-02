#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0520-P1 -- dataset report: contract-parity (presence) and negative tests.

The report is proven by `apps/web/tests/ftf_0520.spec.ts` (jsdom), `ftf_0520_browser.spec.ts` (real
Chromium), `ftf_wire_pages.spec.ts` (reached from "/") and the real-API job
(`tests/integration/test_ftf_0520_ui_real_api.py`). This file pins what only the Python side knows:

  P1-ROUTES  every route the report reads is a GET of the frozen contract
             (packages/contracts/openapi/05-interface.yaml) and is mounted by the live app
             (`app.main` includes its router builder).
  P1-CODES   every error code those GET routes and the RBAC dependency can answer has an `en` and an
             `ar` entry in the report's REPORT_ERRORS; each listed code is really emitted by the
             backend source (a renamed code is RED on both sides).
  P1-NEG     the report source sends no write (no POST/PUT/PATCH/DELETE), embeds or links no Argilla
             UI (no iframe, no argilla URL), and hardcodes no Ready / Qualified / Production badge.
  P1-DOOR    "/" registers the `dataset-report` journey with organization, project and dataset, and
             the page mounts the real component.
  P1-SELF    each check above turns RED on an in-memory fault of its input.

Run directly: python3 tests/tasks/test_ftf_0520_p1.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
COMPONENT = ROOT / "apps/web/components/dataset-factory/dataset_report_ui.tsx"
STRINGS = ROOT / "apps/web/components/dataset-factory/strings_0520.ts"
JOURNEYS = ROOT / "apps/web/lib/journeys.ts"
PAGE = ROOT / "apps/web/pages/dataset-report.tsx"
OPENAPI = ROOT / "packages/contracts/openapi/05-interface.yaml"
MAIN = ROOT / "apps/api/app/main.py"
FAILURES: list[str] = []
CID = "FTF-0520-P1"

_P = "/api/v1/organizations/{organization_id}/projects/{project_id}"
# Contract path -> the router builder the live app must mount for it.
READ_ROUTES: dict[str, str] = {
    f"{_P}/datasets/{{dataset_id}}": "build_dataset_router",
    f"{_P}/upload-sessions/{{upload_session_id}}": "build_direct_upload_router",
    f"{_P}/dataset-sources/{{connection_id}}": "build_dataset_source_connection_router",
    f"{_P}/datasets/{{dataset_id}}/quality-report": "build_dataset_quality_router",
    f"{_P}/datasets/{{dataset_id}}/mappings": "build_dataset_mapping_router",
    f"{_P}/dataset-splits": "build_dataset_split_manifest_router",
    f"{_P}/dataset-splits/{{manifest_id}}": "build_dataset_split_manifest_router",
    f"{_P}/reviews": "build_review_queue_router",
    f"{_P}/reviews/{{queue_id}}/exports": "build_review_export_router",
}
# The URL builder in the component for each contract path (its literal path tail).
COMPONENT_TAILS: dict[str, str] = {
    f"{_P}/datasets/{{dataset_id}}": "/datasets/${seg(d)}`",
    f"{_P}/upload-sessions/{{upload_session_id}}": "/upload-sessions/${seg(u)}`",
    f"{_P}/dataset-sources/{{connection_id}}": "/dataset-sources/${seg(c)}`",
    f"{_P}/datasets/{{dataset_id}}/quality-report": "/quality-report`",
    f"{_P}/datasets/{{dataset_id}}/mappings": "/mappings?limit=",
    f"{_P}/dataset-splits": "/dataset-splits?limit=",
    f"{_P}/dataset-splits/{{manifest_id}}": "/dataset-splits/${seg(m)}`",
    f"{_P}/reviews": "/reviews?limit=",
    f"{_P}/reviews/{{queue_id}}/exports": "/exports?limit=",
}
# Every code a read the report makes can answer, with the backend file that emits it.
READ_CODES: dict[str, str] = {
    "not_authenticated": "apps/api/app/auth/rbac_middleware.py",
    "role_not_authorized": "apps/api/app/auth/rbac_middleware.py",
    "tenant_mismatch": "apps/api/app/auth/rbac_middleware.py",
    "not_found": "apps/api/app/datasets/dataset_routes.py",
    "project_not_found": "apps/api/app/datasets/dataset_source_connection_routes.py",
    "quality_report_not_found": "apps/api/app/datasets/dataset_quality_store.py",
    "invalid_limit": "apps/api/app/datasets/dataset_split_manifest_routes.py",
    "invalid_after": "apps/api/app/reviews/review_queue_routes.py",
}


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{criterion}] {description}")


# ---------------------------------------------------------------------------------------------
# The checks, each a pure function of its inputs so P1-SELF can fault them in memory.
# ---------------------------------------------------------------------------------------------
def routes_problems(openapi: dict, main_src: str, component: str) -> list[str]:
    problems: list[str] = []
    paths = openapi.get("paths", {})
    for path, builder in READ_ROUTES.items():
        if "get" not in paths.get(path, {}):
            problems.append(f"no GET {path} in the frozen contract")
        if not re.search(rf"\b{builder}\(", main_src):
            problems.append(f"the live app does not mount {builder}")
        if COMPONENT_TAILS[path] not in component:
            problems.append(f"the component has no URL builder for {path}")
    return problems


def error_table(src: str) -> dict[str, tuple[bool, bool]]:
    start = src.index("export const REPORT_ERRORS")
    end = src.index("\n};", start)
    out: dict[str, tuple[bool, bool]] = {}
    for m in re.finditer(r"^\s{2}([a-z_]+): \{(.*?)\},\s*$", src[start:end], re.S | re.M):
        entry = m.group(2)
        en = re.search(r'\ben: "[^"]+"', entry) is not None
        ar = re.search(r'\bar: "[^"]*[؀-ۿ][^"]*"', entry) is not None
        out[m.group(1)] = (en, ar)
    return out


def codes_problems(strings_src: str, backend: Callable[[str], str]) -> list[str]:
    problems: list[str] = []
    table = error_table(strings_src)
    for code, path in READ_CODES.items():
        if f'"{code}"' not in backend(path):
            problems.append(f"{code} is not emitted by {path}")
        en, ar = table.get(code, (False, False))
        if not en:
            problems.append(f"{code} has no en text")
        if not ar:
            problems.append(f"{code} has no ar text")
    return problems


def neg_problems(component: str) -> list[str]:
    problems: list[str] = []
    # Comments are not code; a `//` after a scheme colon is a URL, not a comment.
    code = re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", component, flags=re.S)
    if re.search(r'method:\s*"(POST|PUT|PATCH|DELETE)"', code):
        problems.append("the report sends a write")
    if re.search(r"<iframe|<frame|<embed|<object", code, re.I):
        problems.append("the report embeds a frame")
    if re.search(r"https?://[^`\"']*argilla|argilla[^`\"'\s]*\.(io|com|local)", code, re.I):
        problems.append("the report links to an Argilla UI")
    if re.search(r'state="(qualified|production)"', code):
        problems.append("the report renders a Qualified / Production badge")
    if re.search(r'>\s*Ready\s*<|"Ready"', code):
        problems.append("the report hardcodes a Ready word")
    return problems


def door_problems(journeys: str, page: str) -> list[str]:
    problems: list[str] = []
    m = re.search(r'slug: "dataset-report",(.*?)\n  \},', journeys, re.S)
    if not m:
        return ["no dataset-report journey on the front door"]
    names = re.findall(r'name: "([A-Za-z]+)"', m.group(1))
    if names != ["organizationId", "projectId", "datasetId"]:
        problems.append(f"dataset-report params are {names}")
    if "<DatasetReport" not in page or 'slug === "dataset-report"' not in page:
        problems.append("the page does not mount the real DatasetReport")
    return problems


def main() -> None:
    openapi = yaml.safe_load(OPENAPI.read_text())
    main_src = MAIN.read_text()
    component = COMPONENT.read_text()
    strings_src = STRINGS.read_text()
    journeys = JOURNEYS.read_text()
    page = PAGE.read_text()

    def backend(path: str) -> str:
        return (ROOT / path).read_text()

    for problem in routes_problems(openapi, main_src, component):
        check("P1-ROUTES", problem, False)
    for problem in codes_problems(strings_src, backend):
        check("P1-CODES", problem, False)
    for problem in neg_problems(component):
        check("P1-NEG", problem, False)
    for problem in door_problems(journeys, page):
        check("P1-DOOR", problem, False)

    # P1-SELF: each family turns RED on an in-memory fault.
    bad_openapi = yaml.safe_load(OPENAPI.read_text())
    del bad_openapi["paths"][f"{_P}/dataset-splits"]["get"]
    faults: list[tuple[str, list[str]]] = [
        ("contract GET removed", routes_problems(bad_openapi, main_src, component)),
        (
            "router not mounted",
            routes_problems(
                openapi, main_src.replace("build_review_export_router(", "x("), component
            ),
        ),
        (
            "component URL builder removed",
            routes_problems(openapi, main_src, component.replace("/quality-report`", "/q`")),
        ),
        (
            "ar text dropped",
            codes_problems(
                re.sub(
                    r'(quality_report_not_found: \{[^}]*?)ar: "[^"]*"',
                    r'\1ar: ""',
                    strings_src,
                    flags=re.S,
                ),
                backend,
            ),
        ),
        (
            "code entry dropped",
            codes_problems(
                strings_src.replace("tenant_mismatch: {", "tenant_mismatch_x: {"), backend
            ),
        ),
        (
            "backend code renamed",
            codes_problems(
                strings_src,
                lambda p: backend(p).replace('"quality_report_not_found"', '"no_report"'),
            ),
        ),
        (
            "write added",
            neg_problems(component + '\nfetch(u, { method: "POST" });'),
        ),
        ("iframe added", neg_problems(component + "\nconst x = <iframe src={u} />;")),
        (
            "argilla link added",
            neg_problems(component + '\nconst y = "https://argilla.example.com/datasets";'),
        ),
        (
            "qualified badge added",
            neg_problems(component + '\nconst z = <StatusBadge state="qualified" />;'),
        ),
        ("Ready hardcoded", neg_problems(component + "\nconst r = <span>Ready</span>;")),
        ("journey removed", door_problems(journeys.replace('"dataset-report"', '"dr"'), page)),
        (
            "page mounts a placeholder",
            door_problems(journeys, page.replace("<DatasetReport", "<div")),
        ),
    ]
    for name, problems in faults:
        check("P1-SELF", f"fault '{name}' is not detected", len(problems) > 0)

    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(
        f"{CID}: all checks passed ({len(READ_ROUTES)} routes, {len(READ_CODES)} codes, {len(faults)} faults RED)"
    )


if __name__ == "__main__":
    main()
