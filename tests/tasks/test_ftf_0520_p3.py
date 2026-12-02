#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0520-P3 -- export of approved records (the review screen's export section): contract
parity and negative checks only the Python side can make.

  P3-CODES   every code of the 05 contract's `x-review-export-error-status` (plus RBAC) has en, ar,
             next_en and next_ar text in REVIEW_ERRORS (strings_0520_review.ts).
  P3-ROUTES  the section calls GET and POST .../reviews/{queue_id}/exports of the frozen contract,
             mounted by the live app; the POST body is exactly ReviewExportCreateRequest's fields;
             the Idempotency-Key header is sent and the key matches the contract's pattern; the
             target purposes offered are exactly the contract's enum (never held-out).
  P3-NEG     no Argilla frame or link; no hardcoded completed / approved badge.
  P3-SELF    each check turns RED on an in-memory fault.

Run directly: python3 tests/tasks/test_ftf_0520_p3.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

from test_ftf_0520_p2 import error_table, rbac_codes  # noqa: E402

COMPONENT = ROOT / "apps/web/components/dataset-factory/dataset_review_export_ui.tsx"
STRINGS = ROOT / "apps/web/components/dataset-factory/strings_0520_review.ts"
OPENAPI = ROOT / "packages/contracts/openapi/05-interface.yaml"
MAIN = ROOT / "apps/api/app/main.py"
RBAC = ROOT / "apps/api/app/auth/rbac_middleware.py"
EXPORTS = "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews/{queue_id}/exports"
CID = "FTF-0520-P3"
FAILURES: list[str] = []


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{criterion}] {description}")


def codes_problems(strings_src: str, codes: set[str]) -> list[str]:
    table = error_table(strings_src)
    out = []
    for code in sorted(codes):
        missing = {"en", "ar", "next_en", "next_ar"} - table.get(code, set())
        if missing:
            out.append(f"{code} lacks {sorted(missing)}")
    return out


def routes_problems(openapi: dict, main_src: str, component: str) -> list[str]:
    out: list[str] = []
    item = openapi.get("paths", {}).get(EXPORTS, {})
    for verb in ("get", "post"):
        if verb not in item:
            out.append(f"no {verb.upper()} exports in the 05 contract")
    if "build_review_export_router(" not in main_src:
        out.append("the live app does not mount build_review_export_router")
    schema = openapi["components"]["schemas"]["ReviewExportCreateRequest"]
    body = re.search(r"body: \{ target_purpose: purpose, dataset_name: name1 \}", component)
    if body is None or set(schema["properties"]) != {"target_purpose", "dataset_name"}:
        out.append("the POST body is not exactly ReviewExportCreateRequest's fields")
    if '"Idempotency-Key": a.key' not in component:
        out.append("the Idempotency-Key header is not sent")
    header = next(
        (
            p
            for p in item.get("post", {}).get("parameters", [])
            if p.get("name") == "Idempotency-Key"
        ),
        None,
    )
    key_pattern = (header or {}).get("schema", {}).get("pattern")
    sample = "ftf0520-" + "0" * 32
    if (
        key_pattern is None
        or not re.fullmatch(key_pattern, sample)
        or "`ftf0520-${" not in component
    ):
        out.append("the generated key does not match the contract's Idempotency-Key pattern")
    offered = re.search(r"TARGET_PURPOSES = \[(.*?)\] as const", component)
    enum = set(schema["properties"]["target_purpose"]["enum"])
    if (
        offered is None
        or set(re.findall(r'"([a-z_]+)"', offered.group(1))) != enum
        or "held_out_evaluation" in enum
    ):
        out.append("the purposes offered are not exactly the contract's target_purpose enum")
    return out


def neg_problems(component: str) -> list[str]:
    out = []
    code = re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", component, flags=re.S)
    if re.search(r"<iframe|<frame|<embed|<object", code, re.I):
        out.append("the section embeds a frame")
    if re.search(r"https?://[^`\"']*argilla", code, re.I):
        out.append("the section links to an Argilla UI")
    if re.search(r'state="(approved|qualified|production)"', code):
        out.append("the section renders an Approved / Qualified / Production badge")
    return out


def main() -> None:
    openapi = yaml.safe_load(OPENAPI.read_text())
    codes = set(openapi["x-review-export-error-status"]) | rbac_codes(RBAC.read_text())
    strings_src = STRINGS.read_text()
    component = COMPONENT.read_text()
    main_src = MAIN.read_text()
    for p in codes_problems(strings_src, codes):
        check("P3-CODES", p, False)
    for p in routes_problems(openapi, main_src, component):
        check("P3-ROUTES", p, False)
    for p in neg_problems(component):
        check("P3-NEG", p, False)

    bad = yaml.safe_load(OPENAPI.read_text())
    bad["components"]["schemas"]["ReviewExportCreateRequest"]["properties"]["target_purpose"][
        "enum"
    ].append("held_out_evaluation")
    faults = [
        (
            "export code without text",
            codes_problems(strings_src, codes | {"brand_new_export_code"}),
        ),
        (
            "ar next step dropped",
            codes_problems(
                re.sub(
                    r'(no_approved_records: \{.*?)next_ar: "[^"]*"',
                    r'\1next_ar: ""',
                    strings_src,
                    flags=re.S,
                ),
                codes,
            ),
        ),
        (
            "key header removed",
            routes_problems(
                openapi, main_src, component.replace('"Idempotency-Key": a.key', '"X-Key": a.key')
            ),
        ),
        (
            "held-out purpose offered",
            routes_problems(
                openapi,
                main_src,
                component.replace(
                    '"candidate_development"] as const',
                    '"candidate_development", "held_out_evaluation"] as const',
                ),
            ),
        ),
        ("contract enum widened", routes_problems(bad, main_src, component)),
        (
            "body field added",
            routes_problems(
                openapi,
                main_src,
                component.replace(
                    "dataset_name: name1 }", "dataset_name: name1, created_by: name1 }"
                ),
            ),
        ),
        (
            "router not mounted",
            routes_problems(
                openapi, main_src.replace("build_review_export_router(", "x("), component
            ),
        ),
        (
            "approved badge",
            neg_problems(component + '\nconst z = <StatusBadge state="approved" />;'),
        ),
        ("argilla link", neg_problems(component + '\nconst y = "https://argilla.example.com";')),
    ]
    for name, problems in faults:
        check("P3-SELF", f"fault '{name}' is not detected", len(problems) > 0)
    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for f in FAILURES:
            print(f"  {f}")
        sys.exit(1)
    print(f"{CID}: all checks passed ({len(codes)} codes, {len(faults)} faults RED)")


if __name__ == "__main__":
    main()
