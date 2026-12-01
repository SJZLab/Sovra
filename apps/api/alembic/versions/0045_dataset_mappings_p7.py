"""Dataset mappings admit XLSX, and a grouped mapping is bound to CSV (FTF-H011-P7; Sections 7A.10,
8-8.2, 9, 67.1-67.4; AF-15).

FTF-H011-P6 made XLSX previewable, and FTF-H011-P5 added `grouped_multi_row` mappings and
`label_enum_map` to the certified mapping grammar. Both are stored in the existing
`dataset_mappings.mapping_document` JSONB (the grouping definition in `group_rows`, the label map in
`label_enum_map`, the worksheet in `xlsx.sheet_name`), so no column is added. This migration:

- widens `ck_dataset_mappings_importer` from csv/json/jsonl to csv/json/jsonl/xlsx;
- adds `ck_dataset_mappings_xlsx_sheet`: an `xlsx` row names its worksheet (`xlsx.sheet_name` is a
  non-empty string) and its header row (`xlsx.header_row` is a number), because the XLSX importer
  reads exactly the named sheet and never guesses one;
- adds `ck_dataset_mappings_grouped_csv`: a `grouped_multi_row` document is stored only for the
  `csv` importer (the only importer that assembles groups) and carries its `group_rows` object.

Row-level security is untouched: `dataset_mappings` keeps ENABLE + FORCE row-level security, its
`tenant_isolation` policy, its grants and its update trigger (0035). Downgrade restores the 0035
CHECK and drops the two new ones; it fails closed (a check violation) while any `xlsx` row exists,
because the older schema cannot hold one.

Revision ID: 0045_dataset_mappings_p7
Revises: 0044_compute_device_leases
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op

revision = "0045_dataset_mappings_p7"
down_revision = "0044_compute_device_leases"
branch_labels = None
depends_on = None

_TABLE = "dataset_mappings"
_IMPORTERS = ("csv", "json", "jsonl", "xlsx")
_IMPORTERS_BEFORE = ("csv", "json", "jsonl")
# Each condition is wrapped in COALESCE(..., false): `jsonb_typeof` of a missing key is NULL, and a
# CHECK whose expression is NULL passes, so without it a document with no `xlsx` block (or no
# `group_rows`) would be admitted.
_XLSX_SHEET = (
    "importer <> 'xlsx' OR COALESCE("
    "jsonb_typeof(mapping_document -> 'xlsx') = 'object' "
    "AND jsonb_typeof(mapping_document -> 'xlsx' -> 'sheet_name') = 'string' "
    "AND (mapping_document -> 'xlsx' ->> 'sheet_name') <> '' "
    "AND jsonb_typeof(mapping_document -> 'xlsx' -> 'header_row') = 'number', false)"
)
_GROUPED_CSV = (
    "(mapping_document ->> 'shape') IS DISTINCT FROM 'grouped_multi_row' OR COALESCE("
    "importer = 'csv' AND jsonb_typeof(mapping_document -> 'group_rows') = 'object', false)"
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    op.drop_constraint("ck_dataset_mappings_importer", _TABLE, type_="check")
    op.create_check_constraint(
        "ck_dataset_mappings_importer", _TABLE, f"importer IN {_in(_IMPORTERS)}"
    )
    op.create_check_constraint("ck_dataset_mappings_xlsx_sheet", _TABLE, _XLSX_SHEET)
    op.create_check_constraint("ck_dataset_mappings_grouped_csv", _TABLE, _GROUPED_CSV)


def downgrade() -> None:
    op.drop_constraint("ck_dataset_mappings_grouped_csv", _TABLE, type_="check")
    op.drop_constraint("ck_dataset_mappings_xlsx_sheet", _TABLE, type_="check")
    op.drop_constraint("ck_dataset_mappings_importer", _TABLE, type_="check")
    op.create_check_constraint(
        "ck_dataset_mappings_importer", _TABLE, f"importer IN {_in(_IMPORTERS_BEFORE)}"
    )
