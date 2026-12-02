"""Approved immutable review export (FTF-R006-P3, Section 8-10, 65, 67, 77.5-77.6, 78.4, 80.1-80.4).

FTF-R006-P2 (0043) made the review queue, its items and each reviewer's response Factory facts.
This migration adds the two tables an *export* of the approved records needs, so that what was
exported, from exactly which read of Argilla, into which new dataset version, and on whose
approval, is durable and can never be rewritten:

- `review_exports` -- one export attempt per (organization, queue, idempotency key). It is born
  `pending` (visible while it runs or after an outage, Law 17) and ends `completed` or `failed`.
  Both end states are final: a BEFORE UPDATE trigger refuses any change to a completed or failed
  row, and while pending only the progress columns may move. A completed export names the
  dataset version it created through the composite foreign key to `uq_datasets_quality_lineage`
  (0026), so the stored purpose, version and content sha256 must be exactly the dataset row's:
  the export cannot claim a dataset of another purpose, project or content. It records the
  sha256 of exactly what it read (`read_sha256`), the sha256 of the bytes it wrote
  (`content_sha256`) and the sha256 of the mapping that re-imports them
  (`export_mapping_sha256`). A partial unique index refuses a second completed export of the same
  read into the same purpose (no duplicate export).
- `review_export_approvals` -- one row per (export, approving response): the item, the reviewer
  identity, the Argilla response id and user id, the response sha256 and the exported line's
  position and sha256. This is the reviewer provenance of every exported record. Rows are
  INSERT-only for the app role, and a trigger refuses an insert once the export left `pending`, so
  a completed export's provenance can never grow, shrink or change -- even after the reviewer is
  revoked (the row stays; FTF-R006-P3 rule 3).

Both: ENABLE + FORCE row-level security with the same `tenant_isolation` policy as every prior
tenant table, composite foreign keys that carry `organization_id`, every hash pinned to 64
lowercase hex. `sovra_app` gets SELECT / INSERT / UPDATE on `review_exports` (UPDATE guarded by
the trigger) and SELECT / INSERT only on `review_export_approvals`; never DELETE (Section 65.1).

Revision ID: 0046_review_exports
Revises: 0045_dataset_mappings_p7
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0046_review_exports"
down_revision = "0045_dataset_mappings_p7"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"

_TENANT_SETTING = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_SHA = "'^[0-9a-f]{64}$'"
_UUID_SHAPE = "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
_STATUSES = ("pending", "completed", "failed")
_EXPORT_PURPOSES = ("training", "validation", "candidate_development")
# Columns a pending export may still set; everything else is frozen from the insert on.
_PROGRESS = (
    "status",
    "failure_code",
    "last_error",
    "read_sha256",
    "content_sha256",
    "record_count",
    "upload_session_id",
    "dataset_id",
    "dataset_version",
    "completed_at",
    "updated_at",
)

_EXPORT_GUARD_FUNCTION = (
    "CREATE FUNCTION review_exports_update_guard() RETURNS trigger "
    "LANGUAGE plpgsql AS $$ BEGIN "
    "IF OLD.status <> 'pending' THEN "
    "RAISE EXCEPTION 'a completed or failed review export is immutable' "
    "USING ERRCODE = 'check_violation', "
    "CONSTRAINT = 'tr_review_exports_update_guard_final'; END IF; "
    "IF (to_jsonb(NEW) - " + " - ".join(f"'{c}'" for c in _PROGRESS) + ") "
    "IS DISTINCT FROM (to_jsonb(OLD) - " + " - ".join(f"'{c}'" for c in _PROGRESS) + ") THEN "
    "RAISE EXCEPTION 'a review export is immutable except its progress columns' "
    "USING ERRCODE = 'check_violation', "
    "CONSTRAINT = 'tr_review_exports_update_guard_frozen'; END IF; "
    "RETURN NEW; END $$"
)
_APPROVAL_GUARD_FUNCTION = (
    "CREATE FUNCTION review_export_approvals_insert_guard() RETURNS trigger "
    "LANGUAGE plpgsql AS $$ BEGIN "
    "IF NOT EXISTS (SELECT 1 FROM review_exports e WHERE e.id = NEW.export_id "
    "AND e.organization_id = NEW.organization_id AND e.status = 'pending') THEN "
    "RAISE EXCEPTION 'provenance is written only while its export is pending' "
    "USING ERRCODE = 'check_violation', "
    "CONSTRAINT = 'tr_review_export_approvals_insert_guard'; END IF; "
    "RETURN NEW; END $$"
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _pk() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )


def _org(table: str) -> sa.Column:
    return sa.Column(
        "organization_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("organizations.id", ondelete="CASCADE", name=f"fk_{table}_org"),
        nullable=False,
    )


def _uuid(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable)


def _now_col(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def _sha_check(table: str, column: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"{column} IS NULL OR {column} ~ {_SHA}", name=f"ck_{table}_{column}_shape"
    )


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_review_queues_org_project_id", "review_queues", ["organization_id", "project_id", "id"]
    )
    op.create_table(
        "review_exports",
        _pk(),
        _org("review_exports"),
        _uuid("project_id"),
        _uuid("queue_id"),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("target_purpose", sa.String(32), nullable=False),
        sa.Column("target_dataset_name", sa.String(200), nullable=False),
        sa.Column("export_mapping_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("read_sha256", sa.String(64), nullable=True),
        sa.Column("content_sha256", sa.String(64), nullable=True),
        sa.Column("record_count", sa.Integer, nullable=True),
        _uuid("upload_session_id", nullable=True),
        _uuid("dataset_id", nullable=True),
        sa.Column("dataset_version", sa.Integer, nullable=True),
        sa.Column("created_by", sa.String(200), nullable=False),
        _now_col("created_at"),
        _now_col("updated_at"),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id", "queue_id"],
            ["review_queues.organization_id", "review_queues.project_id", "review_queues.id"],
            ondelete="RESTRICT",
            name="fk_review_exports_org_project_queue",
        ),
        # The created dataset version, pinned by its whole lineage: purpose, version and content
        # sha256 must be the dataset row's own (MATCH SIMPLE: all NULL while pending/failed).
        sa.ForeignKeyConstraint(
            [
                "organization_id",
                "project_id",
                "dataset_id",
                "target_dataset_name",
                "target_purpose",
                "dataset_version",
                "content_sha256",
            ],
            [
                "datasets.organization_id",
                "datasets.project_id",
                "datasets.id",
                "datasets.name",
                "datasets.purpose",
                "datasets.version",
                "datasets.verified_sha256",
            ],
            ondelete="RESTRICT",
            name="fk_review_exports_dataset_lineage",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "upload_session_id"],
            ["dataset_upload_sessions.organization_id", "dataset_upload_sessions.id"],
            ondelete="RESTRICT",
            name="fk_review_exports_org_upload_session",
        ),
        sa.UniqueConstraint("organization_id", "id", name="uq_review_exports_org_id"),
        sa.UniqueConstraint(
            "organization_id", "queue_id", "idempotency_key", name="uq_review_exports_queue_key"
        ),
        sa.UniqueConstraint("dataset_id", name="uq_review_exports_dataset_id"),
        sa.CheckConstraint(f"status IN {_in(_STATUSES)}", name="ck_review_exports_status"),
        sa.CheckConstraint(
            f"target_purpose IN {_in(_EXPORT_PURPOSES)}", name="ck_review_exports_target_purpose"
        ),
        sa.CheckConstraint(
            "(status = 'completed') = (dataset_id IS NOT NULL AND dataset_version IS NOT NULL "
            "AND read_sha256 IS NOT NULL AND content_sha256 IS NOT NULL "
            "AND record_count IS NOT NULL AND completed_at IS NOT NULL)",
            name="ck_review_exports_completed_complete",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)",
            name="ck_review_exports_failed_has_code",
        ),
        sa.CheckConstraint(
            "record_count IS NULL OR record_count BETWEEN 1 AND 100000",
            name="ck_review_exports_record_count",
        ),
        sa.CheckConstraint(
            "failure_code IS NULL OR failure_code ~ '^[a-z][a-z_]{0,63}$'",
            name="ck_review_exports_failure_code_shape",
        ),
        sa.CheckConstraint(
            "last_error IS NULL OR last_error ~ '^[a-z][a-z_]{0,63}$'",
            name="ck_review_exports_last_error_shape",
        ),
        sa.CheckConstraint(
            "idempotency_key <> '' AND target_dataset_name <> '' AND created_by <> ''",
            name="ck_review_exports_text_not_blank",
        ),
        sa.CheckConstraint(
            f"export_mapping_sha256 ~ {_SHA}", name="ck_review_exports_mapping_sha_shape"
        ),
        _sha_check("review_exports", "read_sha256"),
        _sha_check("review_exports", "content_sha256"),
    )
    op.create_index(
        "uq_review_exports_completed_read",
        "review_exports",
        ["organization_id", "queue_id", "target_purpose", "read_sha256"],
        unique=True,
        postgresql_where=sa.text("status = 'completed'"),
    )

    op.create_table(
        "review_export_approvals",
        _pk(),
        _org("review_export_approvals"),
        _uuid("export_id"),
        _uuid("queue_id"),
        _uuid("item_id"),
        _uuid("response_id"),
        _uuid("identity_id"),
        sa.Column("record_id", sa.String(300), nullable=False),
        sa.Column("record_sha256", sa.String(64), nullable=False),
        sa.Column("line_position", sa.Integer, nullable=False),
        sa.Column("line_sha256", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("response_sha256", sa.String(64), nullable=False),
        sa.Column("argilla_response_id", sa.String(36), nullable=False),
        sa.Column("argilla_user_id", sa.String(36), nullable=False),
        _now_col("created_at"),
        sa.ForeignKeyConstraint(
            ["organization_id", "export_id"],
            ["review_exports.organization_id", "review_exports.id"],
            ondelete="RESTRICT",
            name="fk_review_export_approvals_org_export",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "queue_id", "item_id"],
            ["review_items.organization_id", "review_items.queue_id", "review_items.id"],
            ondelete="RESTRICT",
            name="fk_review_export_approvals_org_queue_item",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "response_id"],
            ["review_responses.organization_id", "review_responses.id"],
            ondelete="RESTRICT",
            name="fk_review_export_approvals_org_response",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "identity_id"],
            ["argilla_reviewer_identities.organization_id", "argilla_reviewer_identities.id"],
            ondelete="RESTRICT",
            name="fk_review_export_approvals_org_identity",
        ),
        sa.UniqueConstraint(
            "export_id", "response_id", name="uq_review_export_approvals_export_response"
        ),
        sa.CheckConstraint("decision = 'accept'", name="ck_review_export_approvals_decision"),
        sa.CheckConstraint("line_position >= 0", name="ck_review_export_approvals_position"),
        sa.CheckConstraint(
            f"argilla_response_id ~ {_UUID_SHAPE} AND argilla_user_id ~ {_UUID_SHAPE}",
            name="ck_review_export_approvals_argilla_ids_shape",
        ),
        sa.CheckConstraint(
            f"record_sha256 ~ {_SHA} AND line_sha256 ~ {_SHA} AND response_sha256 ~ {_SHA}",
            name="ck_review_export_approvals_sha_shape",
        ),
    )

    # Written out literally per table so the static datastore-exposure scanner
    # (scripts/data_exposure_check.py), which greps this file for the literal table name, sees
    # each ENABLE / FORCE / CREATE POLICY directly -- the convention every prior migration uses.
    op.execute(f'GRANT SELECT, INSERT, UPDATE ON review_exports TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE review_exports ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE review_exports FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON review_exports FOR ALL "
        f"USING (organization_id = {_TENANT_SETTING}) "
        f"WITH CHECK (organization_id = {_TENANT_SETTING})"
    )

    op.execute(f'GRANT SELECT, INSERT ON review_export_approvals TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE review_export_approvals ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE review_export_approvals FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON review_export_approvals FOR ALL "
        f"USING (organization_id = {_TENANT_SETTING}) "
        f"WITH CHECK (organization_id = {_TENANT_SETTING})"
    )

    op.execute(_EXPORT_GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER tr_review_exports_update_guard BEFORE UPDATE ON review_exports "
        "FOR EACH ROW EXECUTE FUNCTION review_exports_update_guard()"
    )
    op.execute(_APPROVAL_GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER tr_review_export_approvals_insert_guard BEFORE INSERT "
        "ON review_export_approvals "
        "FOR EACH ROW EXECUTE FUNCTION review_export_approvals_insert_guard()"
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS tr_review_export_approvals_insert_guard ON review_export_approvals"
    )
    op.execute("DROP FUNCTION IF EXISTS review_export_approvals_insert_guard()")
    op.execute("DROP TRIGGER IF EXISTS tr_review_exports_update_guard ON review_exports")
    op.execute("DROP FUNCTION IF EXISTS review_exports_update_guard()")
    for table in ("review_export_approvals", "review_exports"):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f'REVOKE ALL ON {table} FROM "{APP_ROLE_NAME}"')
    op.drop_table("review_export_approvals")
    op.drop_index("uq_review_exports_completed_read", table_name="review_exports")
    op.drop_table("review_exports")
    op.drop_constraint("uq_review_queues_org_project_id", "review_queues", type_="unique")
