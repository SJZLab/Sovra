#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,unused-ignore,assignment,attr-defined,misc,call-arg,index,union-attr"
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
- MIG: migration 0045 chains on 0044_compute_device_leases, admits xlsx, and wraps both new CHECKs in COALESCE(..., false).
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


def preview(
    data: bytes, document: dict[str, Any], *, reveal: bool = True, limits: Any = None
) -> Any:
    sha = hashlib.sha256(data).hexdigest()
    extra = {} if limits is None else {"limits": limits}
    reader = ChunkReader(iter([data]), expected_size=len(data), expected_sha256=sha, **extra)
    return review.run_mapping_preview(
        reader,
        mapping_from_object(document),
        verified_content_type="text/csv",
        dataset_sha256=sha,
        tool_schemas=None,
        reveal=reveal,
        **extra,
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
    + "F,1,u,q,English\n"  # F: accepted (a short row with a readable key poisons nothing else)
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
        # FTF-H011-P5 r3: the short row's readable key E closes D first, then E's own rejection;
        # F is not poisoned by it and is accepted.
        ("rejected", "incomplete_group", [("D", "1")]),
        ("rejected", "column_count_mismatch", []),
        ("accepted", None, [("F", "1"), ("F", "2")]),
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
        rows[4].raw_row is None and rows[4].raw_rows is None,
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
    src = (ROOT / "apps/api/alembic/versions/0045_dataset_mappings_p7.py").read_text()
    check(
        "MIG-1",
        "0045 chains on 0044_compute_device_leases",
        'down_revision = "0044_compute_device_leases"' in src,
    )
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
    row = review.MappingPreviewRow(
        "record:1",
        "rejected",
        "incomplete_group",
        None,
        {"g": "A"},
        (),
        None,
        (),
        ({"g": "A"}, ("x",)),
    )
    result = review.MappingPreviewResult(
        "completed", None, (row,), (), {"seen": 1}, True, "t" * 64, None, "p" * 64
    )
    check(
        "CON-7",
        "the preview route serializes raw_rows (a list of rows) for a grouped outcome",
        routes._serialize_preview(result, True)["rows"][0]["raw_rows"] == [{"g": "A"}, ["x"]],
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


def test_every_group_level_code_pairs_with_its_own_group() -> None:
    """Review RETURN (2): each group-level code claims its own group's rows; the next group keeps
    its own (a code missing from GROUP_LEVEL_CODES would hand B's rows to A, and A's to B)."""
    from workers.data.import_common import ImportLimits

    tail = "B,1,u,q,English\nB,2,a,r,English\n"
    for code, body, limits in (
        ("group_metadata_conflict", "A,1,u,q,Arabic\nA,2,a,r,English\n", None),
        ("canonical_schema_invalid", "A,1,a,q,Arabic\nA,2,a,r,Arabic\n", None),
        (
            "record_too_large",
            "A,1,u," + "x" * 150 + ",Arabic\nA,2,a," + "y" * 150 + ",Arabic\n",
            ImportLimits(max_record_bytes=250),
        ),
    ):
        result = preview((HEAD + body + tail).encode(), grouped_doc(), limits=limits)
        shape = [(r.outcome, r.code, raw_turns(r)) for r in result.rows]
        check(
            "PAIR-12",
            f"{code}: A's rows on A's rejection, B's on B ({shape})",
            shape
            == [
                ("rejected", code, [("A", "1"), ("A", "2")]),
                ("accepted", None, [("B", "1"), ("B", "2")]),
            ],
        )
    check(
        "PAIR-13",
        "the group-level and untapped code sets are exactly the importer's",
        review.GROUP_LEVEL_CODES
        == {
            "incomplete_group",
            "group_metadata_conflict",
            "record_too_large",
            "canonical_schema_invalid",
        }
        and review.GROUPED_UNTAPPED_CODES == {"column_count_mismatch", "nul_character"},
    )


def test_pairing_helper_edges() -> None:
    from workers.data.import_common import AcceptedRecord, RowRejection

    mapping = mapping_from_object(grouped_doc())
    check(
        "PAIR-14",
        "a group-level event with nothing buffered claims no row",
        review._grouped_pairing(mapping, RowRejection("line:2", "incomplete_group"), [])
        == (None, None, []),
    )
    check(
        "PAIR-15",
        "a row-level event with nothing buffered claims no row",
        review._grouped_pairing(mapping, RowRejection("line:2", "unmapped_role"), [])
        == (None, None, None),
    )
    rows: list[Any] = [(["A", "1", "u", "q", "x"], ["g", "o", "r", "c", "lang"])]
    folded = RowRejection("line:2", "incomplete_group")
    object.__setattr__(folded, "code", " Incomplete_Group")  # past the dataclass's own check
    got = review._grouped_pairing(mapping, folded, list(rows))
    check("PAIR-16", f"codes are matched exactly, never folded ({got})", got[2] is None)
    folded = RowRejection("line:2", "column_count_mismatch")
    object.__setattr__(folded, "code", " Column_Count_Mismatch")
    got = review._grouped_pairing(mapping, folded, list(rows))
    check(
        "PAIR-17",
        f"an untapped code is matched exactly: a folded one claims the last row seen ({got})",
        got[0] == rows[0][0] and got[2] is None,
    )
    del AcceptedRecord


def test_worksheet_state_never_echoes_source_text() -> None:
    """Review RETURN (5): a sheet `state` outside the OOXML values is source text; it is shown as
    `hidden`, never echoed, revealed or not."""
    import workers.data.dataset_mapping_review as module
    from workers.data.xlsx_importer import WorksheetInfo, WorksheetListing

    saved = module.list_worksheets
    module.list_worksheets = lambda *a, **k: WorksheetListing(  # type: ignore[assignment]
        "completed",
        None,
        (
            WorksheetInfo("A", "visible", False),
            WorksheetInfo("B", "veryHidden", True),
            WorksheetInfo("C", "Patient-John-Doe-SSN-123-45-6789", True),
        ),
    )
    try:
        for reveal in (True, False):
            got = review.run_worksheet_probe(
                None,  # type: ignore[arg-type]
                verified_content_type=review.XLSX_CONTENT_TYPE,
                dataset_sha256="a" * 64,
                reveal=reveal,
            )
            states = [sheet["state"] for sheet in got.sheets]
            check(
                "SHEETS-3",
                f"reveal={reveal}: states are OOXML values only ({states})",
                states == ["visible", "veryHidden", "hidden"]
                and "Patient" not in json.dumps(got.sheets),
            )
    finally:
        module.list_worksheets = saved


def test_worksheet_service_reveal_and_result() -> None:
    import app.datasets.dataset_mapping_service as service

    seen: dict[str, Any] = {}
    sentinel = object()
    source = type(
        "S",
        (),
        {
            "chunks": iter(()),
            "expected_size": 0,
            "expected_sha256": "a" * 64,
            "verified_content_type": "x",
        },
    )()
    saved = (service._authorize_and_open, service.run_worksheet_probe)
    service._authorize_and_open = lambda *a, **k: (None, source)  # type: ignore[assignment]

    def fake(reader: Any, **kw: Any) -> object:
        seen.update(kw)
        return sentinel

    service.run_worksheet_probe = fake  # type: ignore[assignment]
    try:
        for reveal in (True, False):
            got = service.list_dataset_worksheets(
                None,
                None,
                project_id=uuid.uuid4(),
                dataset_id=uuid.uuid4(),  # type: ignore[arg-type]
                include_held_out=False,
                storage=None,
                reveal=reveal,  # type: ignore[arg-type]
            )
            check(
                "SHEETS-4",
                f"reveal={reveal} is passed through and the listing returned",
                got is sentinel and seen["reveal"] is reveal,
            )
    finally:
        service._authorize_and_open, service.run_worksheet_probe = saved


def test_store_refusals_before_reading() -> None:
    calls: list[str] = []
    saved = (
        store._authorized_dataset,
        store._finished_preview,
        store._require_actor,
        store._require_ids,
        store.dataset_visibility,
        store.preview_dataset_mapping,
        store.list_dataset_worksheets,
    )
    store._require_actor = lambda *a, **k: None  # type: ignore[assignment]
    store._require_ids = lambda *a, **k: None  # type: ignore[assignment]
    store.dataset_visibility = lambda *a, **k: (False, True)  # type: ignore[assignment]
    store._finished_preview = lambda *a, **k: calls.append("read")  # type: ignore[assignment]
    store.preview_dataset_mapping = lambda *a, **k: calls.append("read")  # type: ignore[assignment]
    store.list_dataset_worksheets = lambda *a, **k: calls.append("read")  # type: ignore[assignment]

    def code(fn: Any) -> str | None:
        try:
            fn()
        except store.MappingStoreError as exc:
            return exc.code
        return None

    ids = {"project_id": uuid.uuid4(), "dataset_id": uuid.uuid4()}
    prompt = {"shape": "prompt_completion", "prompt": {"index": 0}, "completion": {"index": 1}}
    try:
        store._authorized_dataset = lambda *a, **k: (None, None, None, "pdf")  # type: ignore[assignment]
        got = code(
            lambda: store.propose_dataset_mapping(
                None,
                None,
                mapping_document=prompt,
                storage=None,
                actor=store.MappingActor("user", "u", "workspace_admin", "r"),
                **ids,
            )
        )  # type: ignore[arg-type]
        check(
            "FIT-4",
            f"an importer outside the table's CHECK is importer_unavailable ({got})",
            got == "importer_unavailable",
        )
        store._authorized_dataset = lambda *a, **k: (None, None, None, "jsonl")  # type: ignore[assignment]
        got = code(
            lambda: store.review_preview(
                None,
                None,
                mapping_document=grouped_doc(),
                role="workspace_admin",
                storage=None,
                **ids,
            )
        )  # type: ignore[arg-type]
        check(
            "FIT-5",
            f"a grouped preview of a JSONL dataset is mapping_unsupported ({got})",
            got == "mapping_unsupported",
        )
        for importer, expected in (("XLSX", "mapping_invalid"), (" xlsx", "mapping_invalid")):
            # names are exact: a folded importer name is not the XLSX importer
            store._authorized_dataset = lambda *a, _i=importer, **k: (None, None, None, _i)  # type: ignore[assignment]
            got = code(
                lambda: store.review_worksheets(
                    None, None, role="workspace_admin", storage=None, **ids
                )
            )  # type: ignore[arg-type]
            check(
                "SHEETS-5",
                f"importer {importer!r}: importer_unavailable ({got})",
                got == "importer_unavailable",
            )
            got = code(
                lambda _i=importer: store.check_importer_fit(mapping_from_object(prompt), _i)
            )
            check("FIT-6", f"importer {importer!r} needs no sheet: None ({got})", got is None)
            del expected
        check("FIT-7", f"nothing was read ({calls})", calls == [])
    finally:
        (
            store._authorized_dataset,
            store._finished_preview,
            store._require_actor,
            store._require_ids,
            store.dataset_visibility,
            store.preview_dataset_mapping,
            store.list_dataset_worksheets,
        ) = saved


def test_migration_offline_sql() -> None:
    """The migration's own SQL, rendered by Alembic offline (no database)."""
    import os
    import subprocess

    env = dict(os.environ, SOVRA_DATABASE_URL="postgresql+psycopg://u:p@localhost:1/x")

    def sql(revisions: str, action: str = "upgrade") -> str:
        ran = subprocess.run(
            [sys.executable, "-m", "alembic", action, revisions, "--sql"],
            cwd=str(ROOT / "apps" / "api"),
            capture_output=True,
            text=True,
            env=env,
        )
        return ran.stdout if ran.returncode == 0 else f"FAILED {ran.stderr[-300:]}"

    up = sql("0044_compute_device_leases:0045_dataset_mappings_p7")
    down = sql("0045_dataset_mappings_p7:0044_compute_device_leases", "downgrade")
    check(
        "MIG-5",
        f"upgrade drops and re-adds the importer CHECK with xlsx ({up[-400:]})",
        "DROP CONSTRAINT ck_dataset_mappings_importer" in up
        and "CHECK (importer IN ('csv', 'json', 'jsonl', 'xlsx'))" in up
        and "ck_dataset_mappings_xlsx_sheet" in up
        and "ck_dataset_mappings_grouped_csv" in up
        and up.count("COALESCE(") == 2,
    )
    check(
        "MIG-6",
        f"downgrade restores csv/json/jsonl and drops both new CHECKs ({down[-400:]})",
        "CHECK (importer IN ('csv', 'json', 'jsonl'))" in down
        and "DROP CONSTRAINT ck_dataset_mappings_xlsx_sheet" in down
        and "DROP CONSTRAINT ck_dataset_mappings_grouped_csv" in down,
    )


def test_untapped_row_inside_an_open_group_shows_no_row() -> None:
    """A short row and a NUL row of the group still open: each rejection shows no row (the mapping
    never saw it), never the open group's buffered row; the group then carries only its own rows."""
    for label, bad in (("short", "A,2,a\n"), ("nul", "A,2,a,r\x00,English\n")):
        data = HEAD + "A,1,u,q,English\n" + bad + "B,1,u,q,English\nB,2,a,r,English\n"
        result = preview(data.encode(), grouped_doc())
        shape = [(r.outcome, r.code, r.raw_row is None, raw_turns(r)) for r in result.rows]
        check(
            "PAIR-18",
            f"{label}: the untapped rejection shows nothing; A keeps its own row ({shape})",
            len(shape) == 3
            and shape[0][2] is True
            and shape[0][3] == []
            and shape[1] == ("rejected", "incomplete_group", False, [("A", "1")])
            and shape[2] == ("accepted", None, False, [("B", "1"), ("B", "2")]),
        )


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
