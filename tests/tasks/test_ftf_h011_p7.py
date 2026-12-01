#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-H011-P7 -- task proof (pure; the PostgreSQL proof is
tests/integration/test_ftf_h011_p7_postgres.py).

Grouped, label-mapped and XLSX mappings are stored, previewed and approved through the API:

- PAIR: the preview of a `grouped_multi_row` mapping runs the real CSV importer (FTF-H011-P5's
  `GroupAssembler`) and shows, for each group-level outcome, every source row of that group in
  order (`raw_rows`); a row-level rejection shows its own row; a row the mapping never saw shows
  none; a quarantined group shows its rows. Masking covers `raw_rows`, and the preview digest is
  the same masked or not.
- SAME: a non-grouped preview has `raw_rows` None on every row (the P1 result is unchanged).
- ROLES: the raw role values of a grouped source are observed from its role column.
- CRIT: the grouped critical checks (`user` and `assistant` targets; no `tool` target).
- FIT: a grouped mapping runs on CSV only; an XLSX mapping must name its worksheet.
- MIG: migration 0041 chains on 0040, admits xlsx, and wraps both new CHECKs in COALESCE(..., false).
- CON: the 05 contract carries the grouped shape, `label_enum_map`, `raw_rows` (not required) and the
  `mapping-worksheets` path; the routes serialize `raw_rows` and the worksheet listing.
- SHEETS: the worksheet listing refuses a non-XLSX dataset before any byte is read.

Run: python3 tests/tasks/test_ftf_h011_p7.py
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.data import dataset_mapping_review as review  # noqa: E402
from workers.data.import_common import ChunkReader, mapping_from_object  # noqa: E402

import app.datasets.dataset_mapping_routes as routes  # noqa: E402
import app.datasets.dataset_mapping_store as store  # noqa: E402

FAILURES: list[str] = []


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [FTF-H011-P7 {criterion}] {description}")


CSV_BLOCK = {"encoding": "utf-8", "delimiter": ",", "has_header": True, "header_row": 0}


def grouped_doc(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "shape": "grouped_multi_row",
        "csv": CSV_BLOCK,
        "group_rows": {
            "group_key": {"header": "g"},
            "order_key": {"header": "o"},
            "order_type": "int",
        },
        "role": {"header": "r"},
        "content": {"header": "c"},
        "role_map": {"u": "user", "a": "assistant"},
        "metadata": {"language": {"header": "lang"}},
        "label_enum_map": {"language": {"Arabic": "ar", "English": "en"}},
    }
    document.update(overrides)
    return document


def preview(data: bytes, document: dict[str, Any], *, reveal: bool = True) -> Any:
    sha = hashlib.sha256(data).hexdigest()
    reader = ChunkReader(iter([data]), expected_size=len(data), expected_sha256=sha)
    return review.run_mapping_preview(
        reader,
        mapping_from_object(document),
        verified_content_type="text/csv",
        dataset_sha256=sha,
        tool_schemas=None,
        reveal=reveal,
    )


HEAD = "g,o,r,c,lang\n"
SOURCE = (
    HEAD
    + "A,1,u,مرحبا,Arabic\n"  # A: two rows, accepted
    + "A,2,a,أهلا,Arabic\n"
    + "C,1,zz,x,English\n"  # a row with an unmapped role: row-level, readable key C
    + "B,1,u,q,English\n"  # B: accepted
    + "B,2,a,r,English\n"
    + "D,1,u,q,English\n"  # D: no assistant turn -> incomplete_group
    + "E,1,u,q\n"  # a short row: column_count_mismatch, never seen by the mapping
    + "F,1,u,q,English\n"  # F: three rows, accepted (after the poison it is quarantined)
    + "F,2,a,r,English\n"
)


def raw_turns(row: Any) -> list[tuple[str, str]]:
    return [(dict(x)["g"], dict(x)["o"]) for x in row.raw_rows or ()]


def test_pairing() -> None:
    result = preview(SOURCE.encode(), grouped_doc())
    shape = [(r.outcome, r.code, raw_turns(r)) for r in result.rows]
    check(
        "PAIR-0",
        f"the preview completes ({result.state}, {result.failure_code})",
        result.state == "completed",
    )
    expected = [
        ("accepted", None, [("A", "1"), ("A", "2")]),
        ("rejected", "unmapped_role", []),
        ("accepted", None, [("B", "1"), ("B", "2")]),
        # the short row is rejected at once, while D is still open (D closes when F starts)
        ("rejected", "column_count_mismatch", []),
        ("rejected", "incomplete_group", [("D", "1")]),
        ("rejected", "incomplete_group", [("F", "1"), ("F", "2")]),
    ]
    check("PAIR-1", f"every outcome carries exactly its group's rows: {shape}", shape == expected)
    rows = result.rows
    if len(rows) != 6:
        return
    check(
        "PAIR-2",
        "a group-level outcome's raw_row is its first source row",
        dict(rows[0].raw_row) == dict(rows[0].raw_rows[0]) and dict(rows[2].raw_row)["g"] == "B",
    )
    check(
        "PAIR-3",
        "a row-level rejection shows its own row and no raw_rows",
        rows[1].raw_rows is None and dict(rows[1].raw_row)["r"] == "zz",
    )
    check(
        "PAIR-4",
        "a row the mapping never saw shows no row at all (never a neighbour's)",
        rows[3].raw_row is None and rows[3].raw_rows is None,
    )
    check(
        "PAIR-5",
        "an accepted conversation's Arabic text is kept exactly, and the label map applied",
        [m["content"][0]["text"] for m in rows[0].candidate["content"]["messages"]]
        == ["مرحبا", "أهلا"]
        and rows[0].candidate["content"]["metadata"]["language"] == "ar",
    )
    cells = {c.slot: c for c in rows[0].comparison}
    check(
        "PAIR-6",
        f"the comparison counts one message per source row ({rows[0].comparison})",
        cells.get("messages") is not None
        and cells["messages"].identical is True
        and cells["messages"].raw_type == "rows",
    )
    check(
        "PAIR-7",
        f"the grouped columns are not reported as not mapped ({rows[0].not_mapped})",
        rows[0].not_mapped == (),
    )


def test_non_contiguous_stays_fail_closed() -> None:
    data = (
        HEAD
        + "A,1,u,q,English\nA,2,a,r,English\nC,1,zz,x,English\nB,1,u,q,English\nB,2,a,r,English\nC,2,u,q,English\nC,3,a,r,English\n"
    )
    result = preview(data.encode(), grouped_doc())
    check(
        "PAIR-8",
        f"the P5 L2 scenario still fails the preview non_contiguous_group ({result.state}, {result.failure_code})",
        result.state == "failed" and result.failure_code == "non_contiguous_group",
    )


def test_masking() -> None:
    open_ = preview(SOURCE.encode(), grouped_doc(), reveal=True)
    masked = preview(SOURCE.encode(), grouped_doc(), reveal=False)
    text = json.dumps(
        [[routes._jsonable(r.raw_row), routes._jsonable(r.raw_rows)] for r in masked.rows],
        ensure_ascii=False,
    )
    check(
        "PAIR-9",
        "masked raw_rows carry no source value or header",
        all(word not in text for word in ("مرحبا", "أهلا", "Arabic", '"g"', '"lang"', "zz")),
    )
    check(
        "PAIR-10",
        "masked raw_rows keep their row count",
        [len(r.raw_rows or ()) for r in masked.rows] == [len(r.raw_rows or ()) for r in open_.rows],
    )
    check(
        "PAIR-11",
        "the preview digest is the same masked or not",
        masked.preview_sha256 == open_.preview_sha256,
    )


def test_non_grouped_unchanged() -> None:
    data = b"q,a\nhi,there\nx\nok,fine\n"
    result = preview(
        data,
        {
            "shape": "prompt_completion",
            "csv": CSV_BLOCK,
            "prompt": {"header": "q"},
            "completion": {"header": "a"},
        },
    )
    check(
        "SAME-1",
        "a non-grouped preview has raw_rows None on every row",
        len(result.rows) == 3 and all(r.raw_rows is None for r in result.rows),
    )
    check(
        "SAME-2",
        "and still pairs each row with its own raw row",
        [None if r.raw_row is None else dict(r.raw_row).get("q") for r in result.rows]
        == ["hi", None, "ok"],
    )


def test_observed_roles() -> None:
    result = preview(SOURCE.encode(), grouped_doc())
    check(
        "ROLES-1",
        f"every raw role of a grouped source is observed, the unmapped one included ({result.observed_role_values})",
        result.observed_role_values == ("a", "u", "zz"),
    )


def test_critical() -> None:
    def code(document: dict[str, Any]) -> str | None:
        try:
            store.check_critical_mapping(mapping_from_object(document))
        except store.MappingStoreError as exc:
            return exc.code
        return None

    for label, role_map, expected in (
        ("user and assistant", {"u": "user", "a": "assistant"}, None),
        ("no assistant", {"u": "user"}, "critical_role_unmapped"),
        ("no user", {"a": "assistant", "s": "system"}, "critical_role_unmapped"),
        ("a tool target", {"u": "user", "a": "assistant", "t": "tool"}, "tool_id_unmapped"),
    ):
        got = code(grouped_doc(role_map=role_map))
        check("CRIT-1", f"grouped {label}: {expected} (got {got})", got == expected)


def test_fit() -> None:
    def fit(document: dict[str, Any], importer: str) -> str | None:
        try:
            store.check_importer_fit(mapping_from_object(document), importer)
        except store.MappingStoreError as exc:
            return exc.code
        return None

    prompt = {"shape": "prompt_completion", "prompt": {"index": 0}, "completion": {"index": 1}}
    for label, document, importer, expected in (
        ("grouped on csv", grouped_doc(), "csv", None),
        ("grouped on xlsx", grouped_doc(), "xlsx", "mapping_unsupported"),
        ("grouped on jsonl", grouped_doc(), "jsonl", "mapping_unsupported"),
        (
            "xlsx naming its sheet",
            {**prompt, "xlsx": {"sheet_name": "S", "header_row": 0}},
            "xlsx",
            None,
        ),
        ("xlsx naming no sheet", prompt, "xlsx", "mapping_invalid"),
        ("csv with no csv block", prompt, "csv", None),
        (
            "a label map on jsonl",
            {
                **prompt,
                "metadata": {"language": {"key": "l"}},
                "label_enum_map": {"language": {"x": "y"}},
            },
            "jsonl",
            None,
        ),
    ):
        got = fit(document, importer)
        check("FIT-1", f"{label}: {expected} (got {got})", got == expected)
    check(
        "FIT-2",
        "STORABLE_IMPORTERS admits xlsx; grouped mappings belong to CSV only",
        store.STORABLE_IMPORTERS == {"csv", "json", "jsonl", "xlsx"}
        and store.GROUPED_IMPORTERS == {"csv"},
    )
    check(
        "FIT-3",
        "an approval is reused only csv -> csv and xlsx -> xlsx",
        store._REUSABLE_PAIRS == {("csv", "csv"), ("xlsx", "xlsx")},
    )


def test_migration() -> None:
    src = (ROOT / "apps/api/alembic/versions/0041_dataset_mappings_p7.py").read_text()
    check("MIG-1", "0041 chains on 0040", 'down_revision = "0040_training_experiments"' in src)
    check(
        "MIG-2",
        "the importer CHECK admits xlsx",
        '_IMPORTERS = ("csv", "json", "jsonl", "xlsx")' in src,
    )
    check(
        "MIG-3",
        "both new CHECKs are COALESCE(..., false) (a NULL CHECK would pass)",
        src.count("OR COALESCE(") == 2 and src.count(', false)"') == 2,
    )
    check(
        "MIG-4",
        "the migration touches no row-level security, policy or grant",
        not re.search(r"ROW LEVEL SECURITY|POLICY|GRANT|REVOKE", src.split('"""', 2)[2]),
    )


def test_contract() -> None:
    root = yaml.safe_load((ROOT / "packages/contracts/openapi/05-interface.yaml").read_text())
    schemas = root["components"]["schemas"]
    variants = schemas["DatasetMappingSpec"]["oneOf"]
    shapes = [v["properties"]["shape"]["const"] for v in variants]
    check(
        "CON-1",
        f"the spec has the grouped shape ({shapes})",
        shapes == ["messages", "messages_json", "prompt_completion", "grouped_multi_row"],
    )
    check(
        "CON-2",
        "every shape may carry label_enum_map",
        all(
            v["properties"].get("label_enum_map")
            == {"$ref": "#/components/schemas/DatasetMappingLabelMap"}
            for v in variants
        ),
    )
    label = schemas["DatasetMappingLabelMap"]
    check(
        "CON-3",
        "only language and task_category may be label-mapped",
        set(label["properties"]) == {"language", "task_category"}
        and label["additionalProperties"] is False,
    )
    row = schemas["DatasetMappingPreviewRow"]
    check(
        "CON-4",
        "raw_rows is declared and not required (additive)",
        "raw_rows" in row["properties"] and "raw_rows" not in row["required"],
    )
    base = "/api/v1/organizations/{organization_id}/projects/{project_id}/datasets/{dataset_id}"
    op = root["paths"].get(base + "/mapping-worksheets", {}).get("post", {})
    check(
        "CON-5",
        "the mapping-worksheets operation exists",
        op.get("operationId") == "listDatasetMappingWorksheets",
    )
    out = routes._serialize_worksheets(
        review.WorksheetProbeResult(
            "completed", None, ({"name": "ورقة", "state": "hidden", "hidden": True},)
        ),
        True,
    )
    check(
        "CON-6",
        f"the worksheet listing serializes exactly ({out})",
        out
        == {
            "state": "completed",
            "failure_code": None,
            "masked": False,
            "sheets": [{"name": "ورقة", "state": "hidden", "hidden": True}],
        },
    )


def test_worksheets_refuse_non_xlsx_before_reading() -> None:
    calls: list[str] = []
    saved = (store.dataset_visibility, store._authorized_dataset, store.list_dataset_worksheets)
    store.dataset_visibility = lambda *a, **k: (False, True)  # type: ignore[assignment]
    store.list_dataset_worksheets = lambda *a, **k: calls.append("read")  # type: ignore[assignment]
    try:
        for importer, expected in (
            ("csv", "importer_unavailable"),
            ("jsonl", "importer_unavailable"),
            ("json", "importer_unavailable"),
        ):
            store._authorized_dataset = lambda *a, _i=importer, **k: (None, None, None, _i)  # type: ignore[assignment]
            got = None
            try:
                store.review_worksheets(
                    None,
                    None,
                    project_id=uuid.uuid4(),
                    dataset_id=uuid.uuid4(),
                    role="workspace_admin",
                    storage=None,
                )  # type: ignore[arg-type]
            except store.MappingStoreError as exc:
                got = exc.code
            check("SHEETS-1", f"a {importer} dataset is {expected} (got {got})", got == expected)
        check("SHEETS-2", f"no byte was read ({calls})", calls == [])
    finally:
        store.dataset_visibility, store._authorized_dataset, store.list_dataset_worksheets = saved


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 -- a crash is a failed test, reported by name
            FAILURES.append(f"FAIL [FTF-H011-P7] {name} raised {type(exc).__name__}: {exc}")
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("FTF-H011-P7 task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
