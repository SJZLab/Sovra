"""Model version tool-call parser (FTF-1006-P2, Sections 34-36, 68.3).

`model_versions` gains `tool_call_parser`: the engine tool-call parser import weights validation
inferred from the version's verified chat template, written in the same transaction as
`chat_template_sha256`. NULL means the version is served without tool calls (no template, a
template that reads no tools, unknown markup, an adapter, an endpoint, or a version imported
before this revision: there is no backfill).

`ck_model_versions_tool_call_parser`: NULL or one of the pinned parser names (the table in
`app/model_versions/tool_call_parser.py`; the names are frozen here as revisions are).

Row-level security, the `tenant_isolation` policy and the `sovra_app` grants are unchanged: the
table keeps ENABLE + FORCE RLS.

Downgrade refuses while any row records a parser (the column cannot be dropped without losing a
recorded fact).

Revision ID: 0062_tool_call_parser
Revises: 0061_ingestion_cancel
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0062_tool_call_parser"
down_revision = "0061_ingestion_cancel"
branch_labels = None
depends_on = None

_TABLE = "model_versions"
_COLUMN = "tool_call_parser"
_CHECK = "ck_model_versions_tool_call_parser"
_PARSERS = ("hermes", "llama3_json", "mistral")


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(32), nullable=True))
    names = ", ".join(f"'{parser}'" for parser in _PARSERS)
    op.create_check_constraint(_CHECK, _TABLE, f"{_COLUMN} IS NULL OR {_COLUMN} IN ({names})")


def downgrade() -> None:
    # The check must see every tenant's rows (0054's pattern): FORCE RLS is lifted for it only.
    op.execute(f"ALTER TABLE {_TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {_TABLE} WHERE {_COLUMN} IS NOT NULL) THEN "
        "RAISE EXCEPTION 'model_versions_tool_call_parser_present'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
