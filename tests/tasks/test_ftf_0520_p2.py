#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0520-P2 -- dataset review screen: contract-parity (presence) and negative tests.

The screen is proven by `apps/web/tests/ftf_0520_p2.spec.ts` (jsdom), `ftf_0520_p2_browser.spec.ts`
(real Chromium), `ftf_wire_pages.spec.ts` (reached from "/") and the real-Argilla job
(`tests/integration/test_ftf_0520_p2_ui_real_api.py`). This file pins what only the Python side
knows:

  P2-CODES   every code of the 05 contract's `x-review-queue-error-status`, plus the RBAC codes,
             has en, ar, next_en and next_ar text in REVIEW_ERRORS (a missing code or language is
             RED); every code BLOCKING_CODES names is a real contract or RBAC code.
  P2-ROUTES  the screen's calls are exactly GET/POST .../reviews, GET .../items and POST
             .../responses of the frozen contract, mounted by the live app; the response body
             fields it sends are the contract's ReviewResponseRequest fields.
  P2-NEG     no Argilla URL, frame or embed; the masked value is rendered only as its length;
             no Ready / Qualified / Production badge.
  P2-DOOR    "/" registers `dataset-review` with organization, project and dataset; the page
             mounts the real component.
  P2-SELF    each check above turns RED on an in-memory fault of its input.

Run directly: python3 tests/tasks/test_ftf_0520_p2.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
COMPONENT = ROOT / "apps/web/components/dataset-factory/dataset_review_ui.tsx"
STRINGS = ROOT / "apps/web/components/dataset-factory/strings_0520_review.ts"
JOURNEYS = ROOT / "apps/web/lib/journeys.ts"
PAGE = ROOT / "apps/web/pages/dataset-review.tsx"
OPENAPI = ROOT / "packages/contracts/openapi/05-interface.yaml"
MAIN = ROOT / "apps/api/app/main.py"
RBAC = ROOT / "apps/api/app/auth/rbac_middleware.py"
FAILURES: list[str] = []
CID = "FTF-0520-P2"

_R = "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews"
CALLS = {
    (_R, "get"): "queuesUrl",
    (_R, "post"): "reviewsUrl",
    (_R + "/{queue_id}/items", "get"): "itemsUrl",
    (_R + "/{queue_id}/responses", "post"): "responsesUrl",
    (_R + "/{queue_id}/reconcile", "post"): "reconcileUrl",
    (_R + "/reviewers/sync", "post"): "syncUrl",
}
MY_ROLE = "/api/v1/organizations/{organization_id}/projects/{project_id}/my-role"


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{criterion}] {description}")


def error_table(src: str) -> dict[str, set[str]]:
    start = src.index("export const REVIEW_ERRORS")
    end = src.index("\n};", start)
    out: dict[str, set[str]] = {}
    for m in re.finditer(r"^\s{2}([a-z_]+): \{(.*?)\n\s{2}\},", src[start:end], re.S | re.M):
        fields: set[str] = set()
        for name in ("en", "next_en"):
            if re.search(rf'\b{name}:\s*"[^"]+"', m.group(2)):
                fields.add(name)
        for name in ("ar", "next_ar"):
            if re.search(rf'\b{name}:\s*"[^"]*[؀-ۿ][^"]*"', m.group(2)):
                fields.add(name)
        out[m.group(1)] = fields
    return out


def blocking_codes(src: str) -> set[str]:
    start = src.index("export const BLOCKING_CODES")
    end = src.index("]);", start)
    return set(re.findall(r'"([a-z_]+)"', src[start:end]))


def rbac_codes(rbac_src: str) -> set[str]:
    return set(re.findall(r'detail="([a-z_]+)"', rbac_src))


def codes_problems(strings_src: str, contract_codes: set[str], rbac: set[str]) -> list[str]:
    problems: list[str] = []
    table = error_table(strings_src)
    for code in sorted(contract_codes | rbac):
        missing = {"en", "ar", "next_en", "next_ar"} - table.get(code, set())
        if missing:
            problems.append(f"{code} lacks {sorted(missing)}")
    for code in sorted(blocking_codes(strings_src) - contract_codes - rbac):
        problems.append(f"BLOCKING_CODES names {code}, which no route answers")
    return problems


def routes_problems(
    openapi: dict, main_src: str, component: str, projects: dict | None = None
) -> list[str]:
    problems: list[str] = []
    # FTF-0520-P2a: the render-only role read is the 04 (Project) contract's GET my-role.
    if projects is not None and "get" not in projects.get("paths", {}).get(MY_ROLE, {}):
        problems.append("no GET my-role in the 04 contract")
    if "export const myRoleUrl" not in component or "build_my_role_router(" not in main_src:
        problems.append("the my-role read is not wired (component URL or live mount missing)")
    for (path, verb), builder in CALLS.items():
        if verb not in openapi.get("paths", {}).get(path, {}):
            problems.append(f"no {verb.upper()} {path} in the frozen contract")
        if f"export const {builder}" not in component:
            problems.append(f"the component has no {builder}")
    for builder in ("build_review_queue_router",):
        if not re.search(rf"\b{builder}\(", main_src):
            problems.append(f"the live app does not mount {builder}")
    schema = openapi["components"]["schemas"]["ReviewResponseRequest"]["properties"]
    sent = set(
        re.findall(r"\b(record_id|decision|expected_version|rationale|[a-z_]+): sent\.", component)
    )
    sent |= {"rationale"} if "body.rationale = rationale" in component else set()
    for field in sent:
        if field not in schema:
            problems.append(f"the response body sends {field}, not a ReviewResponseRequest field")
    for field in ("record_id", "decision", "expected_version"):
        if field not in sent:
            problems.append(f"the response body does not send {field}")
    return problems


def neg_problems(component: str) -> list[str]:
    problems: list[str] = []
    code = re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", component, flags=re.S)
    if re.search(r"<iframe|<frame|<embed|<object", code, re.I):
        problems.append("the screen embeds a frame")
    if re.search(r"https?://[^`\"']*argilla", code, re.I):
        problems.append("the screen links to an Argilla UI")
    if re.search(r'state="(qualified|production|approved)"', code):
        problems.append("the screen renders a Qualified / Production / Approved badge")
    masked = re.search(r"if \(item\.text\.kind === \"masked\"\)(.*?)\n    if ", code, re.S)
    if (
        not masked
        or "item.text.chars" not in masked.group(1)
        or "item.text.text" in masked.group(1)
    ):
        problems.append("a masked item is not rendered as its length only")
    return problems


def door_problems(journeys: str, page: str) -> list[str]:
    m = re.search(r'slug: "dataset-review",(.*?)\n  \},', journeys, re.S)
    if not m:
        return ["no dataset-review journey on the front door"]
    problems: list[str] = []
    names = re.findall(r'name: "([A-Za-z]+)"', m.group(1))
    if names != ["organizationId", "projectId", "datasetId"]:
        problems.append(f"dataset-review params are {names}")
    if "<DatasetReview" not in page or 'slug === "dataset-review"' not in page:
        problems.append("the page does not mount the real DatasetReview")
    return problems


def main() -> None:
    openapi = yaml.safe_load(OPENAPI.read_text())
    contract = set(openapi["x-review-queue-error-status"])
    rbac = rbac_codes(RBAC.read_text())
    strings_src = STRINGS.read_text()
    component = COMPONENT.read_text()
    main_src = MAIN.read_text()
    journeys = JOURNEYS.read_text()
    page = PAGE.read_text()

    check("P2-CODES", f"the contract lists codes ({len(contract)})", len(contract) >= 30)
    check(
        "P2-CODES",
        f"RBAC codes found ({sorted(rbac)})",
        {"not_authenticated", "role_not_authorized"} <= rbac,
    )
    for p in codes_problems(strings_src, contract, rbac):
        check("P2-CODES", p, False)
    projects = yaml.safe_load((ROOT / "packages/contracts/openapi/04-interface.yaml").read_text())
    for p in routes_problems(openapi, main_src, component, projects):
        check("P2-ROUTES", p, False)
    for p in neg_problems(component):
        check("P2-NEG", p, False)
    for p in door_problems(journeys, page):
        check("P2-DOOR", p, False)

    bad_openapi = yaml.safe_load(OPENAPI.read_text())
    del bad_openapi["paths"][_R + "/{queue_id}/responses"]["post"]
    faults: list[tuple[str, list[str]]] = [
        (
            "contract code without text",
            codes_problems(strings_src, contract | {"brand_new_code"}, rbac),
        ),
        (
            "ar next step dropped",
            codes_problems(
                re.sub(
                    r'(reviewer_revoked: \{.*?)next_ar: "[^"]*"',
                    r'\1next_ar: ""',
                    strings_src,
                    flags=re.S,
                ),
                contract,
                rbac,
            ),
        ),
        (
            "blocking code invented",
            codes_problems(
                strings_src.replace(
                    '"reviewer_revoked",\n', '"reviewer_revoked",\n  "made_up",\n', 1
                ),
                contract,
                rbac,
            ),
        ),
        ("contract POST removed", routes_problems(bad_openapi, main_src, component)),
        (
            "router not mounted",
            routes_problems(
                openapi, main_src.replace("build_review_queue_router(", "x("), component
            ),
        ),
        (
            "my-role not mounted",
            routes_problems(openapi, main_src.replace("build_my_role_router(", "x("), component),
        ),
        (
            "my-role not in the 04 contract",
            routes_problems(openapi, main_src, component, {"paths": {}}),
        ),
        (
            "body sends an extra field",
            routes_problems(
                openapi,
                main_src,
                component.replace(
                    "decision: sent.decision,",
                    "decision: sent.decision,\n        reviewer: sent.decision,",
                ),
            ),
        ),
        ("iframe added", neg_problems(component + "\nconst x = <iframe src={u} />;")),
        (
            "argilla link added",
            neg_problems(component + '\nconst y = "http://argilla.local:6900/dataset";'),
        ),
        (
            "approved badge added",
            neg_problems(component + '\nconst z = <StatusBadge state="approved" />;'),
        ),
        (
            "masked text rendered",
            neg_problems(component.replace("{num(item.text.chars)}", "{item.text.text}")),
        ),
        ("journey removed", door_problems(journeys.replace('"dataset-review"', '"dr2"'), page)),
        ("page placeholder", door_problems(journeys, page.replace("<DatasetReview", "<div"))),
    ]
    for name, problems in faults:
        check("P2-SELF", f"fault '{name}' is not detected", len(problems) > 0)

    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(
        f"{CID}: all checks passed ({len(contract | rbac)} codes, {len(CALLS)} calls, {len(faults)} faults RED)"
    )


if __name__ == "__main__":
    main()
