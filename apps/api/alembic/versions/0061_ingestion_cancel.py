"""Dataset source ingestion cancel (FTF-H012-P4, Section 67.1 "cancellation").

`dataset_source_ingestions` gains a fourth outcome, `cancelled`, and `cancel_requested_at`:
- `cancelled` is final like `completed` and `failed` (the BEFORE UPDATE guard refuses any later
  change), carries no failure code, no last error and no dataset.
- `cancel_requested_at` is a progress column: a cancel asked for while a step holds the lease is
  recorded here and the step ends the row `cancelled` at its next page or part boundary.
- `ck_dataset_source_ingestions_cancel`: a cancelled row always has `cancel_requested_at`, a
  completed row never does -- so a published dataset version and a requested cancel can never
  both stand on one row (exactly one of `completed` and `cancelled` wins under the row lock).
Row-level security, the `tenant_isolation` policy and the `sovra_app` grants are unchanged: the
table keeps ENABLE + FORCE RLS and SELECT / INSERT / UPDATE only.

Downgrade refuses while any row is cancelled or has a cancel requested (it would have to invent
an outcome for it).

Revision ID: 0061_ingestion_cancel
Revises: 0060_case_termination
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0061_ingestion_cancel"
down_revision = "0060_case_termination"
branch_labels = None
depends_on = None

_TABLE = "dataset_source_ingestions"
_STATUS = "ck_dataset_source_ingestions_status"
_CANCEL = "ck_dataset_source_ingestions_cancel"
_OLD_STATUSES = ("capturing", "blocked", "completed", "failed")
_NEW_STATUSES = (*_OLD_STATUSES, "cancelled")
_OLD_PROGRESS = (
    "status",
    "failure_code",
    "last_error",
    "extract_upload_id",
    "watermark_json",
    "lease_token",
    "lease_expires_at",
    "content_sha256",
    "upload_session_id",
    "dataset_id",
    "dataset_version",
    "completed_at",
    "updated_at",
)
_NEW_PROGRESS = (*_OLD_PROGRESS, "cancel_requested_at")


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _guard(final: tuple[str, ...], progress: tuple[str, ...], message: str) -> str:
    """The 0050 guard function with the given final statuses and progress columns."""
    frozen = " - ".join(f"'{c}'" for c in progress)
    return (
        "CREATE OR REPLACE FUNCTION dataset_source_ingestions_update_guard() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        f"IF OLD.status IN {_in(final)} THEN "
        f"RAISE EXCEPTION '{message}' "
        "USING ERRCODE = 'check_violation', "
        "CONSTRAINT = 'tr_dataset_source_ingestions_update_guard_final'; END IF; "
        f"IF (to_jsonb(NEW) - {frozen}) IS DISTINCT FROM (to_jsonb(OLD) - {frozen}) THEN "
        "RAISE EXCEPTION 'an ingestion is immutable except its progress columns' "
        "USING ERRCODE = 'check_violation', "
        "CONSTRAINT = 'tr_dataset_source_ingestions_update_guard_frozen'; END IF; "
        "RETURN NEW; END $$"
    )


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("cancel_requested_at", sa.DateTime(timezone=True)))
    op.drop_constraint(_STATUS, _TABLE, type_="check")
    op.create_check_constraint(_STATUS, _TABLE, f"status IN {_in(_NEW_STATUSES)}")
    op.create_check_constraint(
        _CANCEL,
        _TABLE,
        "(status <> 'cancelled' OR cancel_requested_at IS NOT NULL) "
        "AND (status <> 'completed' OR cancel_requested_at IS NULL)",
    )
    op.execute(
        _guard(
            ("completed", "failed", "cancelled"),
            _NEW_PROGRESS,
            "a completed, failed or cancelled ingestion is immutable",
        )
    )


def downgrade() -> None:
    # The check must see every tenant's rows (0054's pattern): FORCE RLS is lifted for it only.
    op.execute(f"ALTER TABLE {_TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {_TABLE} "
        "WHERE status = 'cancelled' OR cancel_requested_at IS NOT NULL) THEN "
        "RAISE EXCEPTION 'dataset_source_ingestions_cancelled_present'; END IF; END $$"
    )
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        _guard(
            ("completed", "failed"), _OLD_PROGRESS, "a completed or failed ingestion is immutable"
        )
    )
    op.drop_constraint(_CANCEL, _TABLE, type_="check")
    op.drop_constraint(_STATUS, _TABLE, type_="check")
    op.create_check_constraint(_STATUS, _TABLE, f"status IN {_in(_OLD_STATUSES)}")
    op.drop_column(_TABLE, "cancel_requested_at")
