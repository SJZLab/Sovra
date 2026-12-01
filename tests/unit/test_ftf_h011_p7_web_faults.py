#!/usr/bin/env python3
"""FTF-H011-P7 web fault matrix.

Every P7 wizard behaviour (worksheet picker, grouped rows, label maps, raw_rows) is broken in the
real component source, one fault at a time, and the vitest spec must go RED.

Why this is not in tests/tasks/test_ftf_h011_p4.py: the `mutation-gate` job has no Node/pnpm, so
any changed tests/tasks file that shells out to vitest fails its baseline there and the gate
cannot judge it. This file reuses P4's fault runner (same component, same spec, same byte for
byte restore) and runs in the `gate` job, which has pnpm.
Run: `uv run python3 tests/unit/test_ftf_h011_p7_web_faults.py` (`--no-vitest` skips, like P4)."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "ftf_h011_p4_runner", ROOT / "tests/tasks/test_ftf_h011_p4.py"
)
assert _SPEC is not None and _SPEC.loader is not None
p4 = importlib.util.module_from_spec(_SPEC)
sys.modules["ftf_h011_p4_runner"] = p4
_SPEC.loader.exec_module(p4)

CID = "FTF-H011-P7-WEBFAULT"

# (name, old, new, spec test-name pattern that must go RED)
FAULTS: list[tuple[str, str, str, str]] = [
    (
        "P7: the probe body drops the chosen worksheet",
        ": { xlsx: { sheet_name: d.sheetName, header_row: Number(d.headerRow) } };",
        ": { xlsx: { header_row: Number(d.headerRow) } };",
        "probe sends the chosen sheet",
    ),
    (
        "P7: no sheet chosen is not a field error",
        'out.push({ field: "sheetName", message: tr("needSheet", locale) });',
        "",
        "no sheet chosen",
    ),
    (
        "P7: a failed worksheet listing has no alert",
        'testId="sheets-failed"',
        'testId="sheets-failed-hidden"',
        "a workbook the importer refuses",
    ),
    (
        "P7: a masked listing still offers names",
        "!sheets.data.masked &&\n        sheets.data.sheets.length > 0",
        "sheets.data.sheets.length > 0",
        "masked names",
    ),
    (
        "P7: worksheets parse accepts a failed state without a code",
        'if ((v.state === "failed") !== (v.failure_code !== null)) return null;',
        "",
        "parseWorksheets is strict",
    ),
    (
        "P7: the grouping definition is not sent",
        "doc.group_rows = { group_key: groupKey, order_key: orderKey, order_type: d.orderType };",
        "",
        "grouped document with its label map is sent",
    ),
    (
        "P7: a grouped mapping also sends a top-level group_key",
        'const group = d.shape === "grouped_multi_row" ? null : slot(d.groupKey);',
        "const group = slot(d.groupKey);",
        "no top-level group_key",
    ),
    (
        "P7: the label map is not sent",
        "if (Object.keys(labels).length > 0) doc.label_enum_map = labels;",
        "",
        "grouped document with its label map is sent",
    ),
    (
        "P7: label rows are not validated",
        "labelProblems(d, locale, out);",
        "",
        "a label row without its label",
    ),
    (
        "P7: a grouped row shows only its first source row",
        "{row.rawRows !== null ? (",
        "{false ? (",
        "every source row of a conversation is shown",
    ),
    (
        "P7: a malformed raw_rows is accepted",
        "(!Array.isArray(rawRows) || rawRows.some((r) => !isObj(r) && !Array.isArray(r)))",
        "false",
        "malformed raw_rows",
    ),
    (
        "P7: switching away from CSV keeps the grouped shape",
        '...(f !== "csv" && draft.shape === "grouped_multi_row" ? { shape: "" } : {}),',
        "",
        "switching away from CSV drops the grouped shape",
    ),
    (
        "P7: the grouped role map is not validated",
        'need("contentColumn", d.contentColumn, "contentColumnLabel", true);'
        "\n    roleProblems(d, locale, out);",
        'need("contentColumn", d.contentColumn, "contentColumnLabel", true);',
        "the grouped role map is validated",
    ),
    (
        "P7: English in the label-map legend under ar",
        'ar: "قيم التسمية لـ {field}"',
        'ar: "Label values for {field}"',
        "no English system string under ar",
    ),
    (
        "P7: English in the grouped row count under ar",
        'ar: "صفوف المصدر لهذه المحادثة: {n}"',
        'ar: "{n} source rows of this conversation:"',
        "no English system string under ar",
    ),
    (
        "P7: an English string under ar",
        'needSheet: { en: "Choose the worksheet.", ar: "اختر ورقة العمل." },',
        'needSheet: { en: "Choose the worksheet.", ar: "Choose the worksheet." },',
        "no English system string under ar",
    ),
]


def test_p7_web_fault_injection() -> None:
    if "--no-vitest" in sys.argv:
        print("P7-WEBFAULT skipped (--no-vitest)")
        return
    original = p4.COMPONENT.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    src = original.decode("utf-8")
    try:
        baseline = subprocess.run(
            ["pnpm", "exec", "vitest", "run", p4.SPEC],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=900,
        )
        p4.check(
            CID,
            f"the unmodified spec is GREEN ({baseline.stdout[-800:]})",
            baseline.returncode == 0,
        )
        for name, old, new, pattern in FAULTS:
            mutated = p4._apply(src, old, new)
            p4.check(CID, f"{name}: the fault applies to the source", mutated is not None)
            if mutated is None:
                continue
            p4.COMPONENT.write_text(mutated, encoding="utf-8")
            ran = subprocess.run(
                ["pnpm", "exec", "vitest", "run", p4.SPEC, "-t", pattern],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=900,
            )
            plain = re.sub(r"\x1b\[[0-9;]*m", "", ran.stdout + ran.stderr)
            red = ran.returncode != 0 and re.search(r"\b[1-9][0-9]* failed\b", plain) is not None
            p4.check(CID, f"{name}: the spec goes RED on '{pattern}'", red)
            print(f"  fault {'RED  ' if red else 'GREEN'} {name}")
    finally:
        p4.COMPONENT.write_bytes(original)
    p4.check(
        CID,
        "the component is restored byte for byte",
        hashlib.sha256(p4.COMPONENT.read_bytes()).hexdigest() == digest,
    )


def main() -> int:
    test_p7_web_fault_injection()
    if p4.FAILURES:
        print(f"{len(p4.FAILURES)} failing check(s):")
        for failure in p4.FAILURES:
            print(f"  {failure}")
        return 1
    print(f"OK -- {len(FAULTS)} P7 web faults, 0 failing checks ({CID})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
