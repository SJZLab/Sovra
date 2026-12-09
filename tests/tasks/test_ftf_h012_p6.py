#!/usr/bin/env python3
"""FTF-H012-P6 task proof (no database, no network): the ingestion panel words every typed code.

W  every code the ingestion API can answer or record -- each `SourceIngestionError(...)` and
   `IngestionStoreError(...)` raised in apps/api/app/datasets/, each typed `HTTPException` detail of
   the ingestion routes, the runner's own outcome codes, the claim verdicts and the FTF-0501
   finalize verdicts (`_reject(..., "<code>")`) -- has a sentence in the panel's tables
   (`INGESTION_CODES` in strings_h012_p6.ts, or FTF-0501's `ERRORS_0501` for the finalize
   verdicts), in English and Arabic. A code the API gains later without a sentence is RED here,
   so the panel never shows a raw code where a sentence is owed.
S  the panel's state words cover exactly the statuses the database admits (the newest migration's
   status CHECK).

The rendered panel is proven in apps/web/tests/ftf_h012_p6.spec.ts (jsdom) and
ftf_h012_p6_browser.spec.ts (real Chromium), and on the real API by
tests/integration/test_ftf_h012_p6_ingestion_panel.py.

Run: python3 tests/tasks/test_ftf_h012_p6.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATASETS = ROOT / "apps/api/app/datasets"
WEB = ROOT / "apps/web/components/dataset-factory"
CID = "FTF-H012-P6"
FAILURES: list[str] = []

RAISED = re.compile(r"(?:SourceIngestionError|IngestionStoreError)\(\s*\"([a-z_]+)\"")
DETAIL = re.compile(r"detail=\"([a-z_]+)\"")
OUTCOME = re.compile(r"code, transient = \"([a-z_]+)\"")
VERDICT = re.compile(r"verdict = \"([a-z_]+)\"")
# The ingestion routes' code -> HTTP status table, and error classes that name their own code.
STATUS_MAP = re.compile(r"^\s+\"([a-z_]+)\": [1-5]\d\d,$", re.M)
OWN_CODE = re.compile(r"super\(\).__init__\(\"([a-z_]+)\"\)")
REJECT = re.compile(r"_reject\(client, settings, target, \"([a-z_]+)\"\)")
ENTRY = re.compile(r"^  ([a-z_]+): \{", re.M)
WITH_AR = re.compile(r"^  ([a-z_]+): \{\s*en: \"[^\"]+\",\s*ar: \"[^\"]*[؀-ۿ][^\"]*\"", re.M)


def check(label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID}] {label}")
    if not ok:
        FAILURES.append(label)


def table(path: Path, name: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(f"export const {name}")
    end = text.index("\n};\n", start)
    return text[start:end]


def api_codes() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}

    def add(code: str, where: str) -> None:
        found.setdefault(code, set()).add(where)

    for path in sorted(DATASETS.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for code in RAISED.findall(text):
            add(code, path.name)
    for name in (
        "dataset_source_ingestion_routes.py",
        "dataset_source_ingestion_service.py",
        "dataset_source_ingestion_store.py",
    ):
        text = (DATASETS / name).read_text(encoding="utf-8")
        for pattern in (DETAIL, OUTCOME, VERDICT, STATUS_MAP, OWN_CODE):
            for code in pattern.findall(text):
                add(code, name)
    upload = (DATASETS / "direct_object_storage_upload.py").read_text(encoding="utf-8")
    for code in REJECT.findall(upload):
        add(code, "direct_object_storage_upload.py")
    return found


def main() -> int:
    codes = api_codes()
    check(f"the scan finds the API's codes ({len(codes)})", len(codes) >= 50)
    p6 = table(WEB / "strings_h012_p6.ts", "INGESTION_CODES")
    m0501 = table(WEB / "strings_0501.ts", "ERRORS_0501")
    worded = set(ENTRY.findall(p6)) | set(ENTRY.findall(m0501))
    bilingual = set(WITH_AR.findall(p6)) | set(WITH_AR.findall(m0501))
    missing = sorted(set(codes) - worded)
    check(f"every API code has a sentence in the panel's tables (missing {missing})", not missing)
    unilingual = sorted((set(codes) & worded) - bilingual)
    check(f"each of those sentences has its Arabic (not: {unilingual})", not unilingual)
    # The statuses the database admits: the status CHECK of the newest migration that sets it.
    migrations = sorted((ROOT / "apps/api/alembic/versions").glob("*.py"))
    found: set[str] = set()
    for path in migrations:
        text = path.read_text(encoding="utf-8")
        if "ck_dataset_source_ingestions_status" in text and "_NEW_STATUSES" in text:
            old = re.search(r"_OLD_STATUSES = \(([^)]*)\)", text)
            new = re.search(r"_NEW_STATUSES = \(\*_OLD_STATUSES, ([^)]*)\)", text)
            if old and new:
                found = set(re.findall(r"\"([a-z_]+)\"", old.group(1) + new.group(1)))
    panel = (WEB / "dataset_source_ingestion_panel_ui.tsx").read_text(encoding="utf-8")
    worded_statuses = set(re.findall(r'view\.status === "([a-z_]+)"', panel)) | {"capturing"}
    check(
        f"the panel words exactly the statuses ({sorted(found)} vs {sorted(worded_statuses)})",
        found == worded_statuses,
    )
    accepted = re.search(r"const STATUSES = new Set\(\[([^\]]*)\]\)", panel)
    accepted_set = set(re.findall(r"\"([a-z_]+)\"", accepted.group(1))) if accepted else set()
    check(
        f"the panel accepts exactly those statuses as an import ({sorted(accepted_set)})",
        found == accepted_set,
    )
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
