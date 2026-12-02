"""Dataset source ingestions (FTF-H012-P1, Section 8.1 step 1, 9, 65, 67.1, 67.3-67.5).

One row per ingestion of an approved, non-upload dataset source (S3-compatible now; PostgreSQL and
REST/trace in FTF-H012-P2/P3) into an immutable, content-hashed extract that becomes a Dataset
version through the FTF-0501 path. The row is born `capturing` with the source snapshot it pinned
(the exact object versions, its sha256 and capture time) and the planned upload-session id whose
key the extract is written to, and it carries the resume watermark. It ends `completed` (the
dataset version it created, by its whole lineage) or `failed` (a stable code). `blocked` is a
resumable outage, visible with its stable `last_error` (Law 17).

- The snapshot, the grant (connection, purpose, source type), the dataset name, the planned key
  and the idempotency key are frozen at insert; only progress columns may move, and a completed or
  failed row never changes (BEFORE UPDATE trigger).
- A completed row names its dataset through `uq_datasets_quality_lineage`, so its purpose, name,
  version and content sha256 are exactly the dataset row's, and its upload session through
  `uq_dataset_upload_sessions_org_id_id`, which must be the planned one.
- ENABLE + FORCE row-level security with the same `tenant_isolation` policy as every tenant table;
  `sovra_app` gets SELECT / INSERT / UPDATE (the trigger guards UPDATE), never DELETE.

Revision ID: 0050_dataset_source_ingestions
Revises: 0049_evaluation_case_artifacts
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0050_dataset_source_ingestions"
down_revision = "0049_evaluation_case_artifacts"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"

_TENANT_SETTING = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_SHA = "'^[0-9a-f]{64}$'"
_CODE = "'^[a-z][a-z0-9_]{0,63}$'"
_STATUSES = ("capturing", "blocked", "completed", "failed")
_SOURCE_TYPES = ("s3", "minio", "database", "api", "agent_traces", "production_conversations")
_PURPOSES = (
    "training",
    "validation",
    "held_out_evaluation",
    "candidate_development",
    "baseline_only",
)
# Columns an unfinished ingestion may still set; everything else is frozen from the insert on.
_PROGRESS = (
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

_GUARD_FUNCTION = (
    "CREATE FUNCTION dataset_source_ingestions_update_guard() RETURNS trigger "
    "LANGUAGE plpgsql AS $$ BEGIN "
    "IF OLD.status IN ('completed', 'failed') THEN "
    "RAISE EXCEPTION 'a completed or failed ingestion is immutable' "
    "USING ERRCODE = 'check_violation', "
    "CONSTRAINT = 'tr_dataset_source_ingestions_update_guard_final'; END IF; "
    "IF (to_jsonb(NEW) - " + " - ".join(f"'{c}'" for c in _PROGRESS) + ") "
    "IS DISTINCT FROM (to_jsonb(OLD) - " + " - ".join(f"'{c}'" for c in _PROGRESS) + ") THEN "
    "RAISE EXCEPTION 'an ingestion is immutable except its progress columns' "
    "USING ERRCODE = 'check_violation', "
    "CONSTRAINT = 'tr_dataset_source_ingestions_update_guard_frozen'; END IF; "
    "RETURN NEW; END $$"
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _uuid(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "dataset_source_ingestions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "organizations.id", ondelete="CASCADE", name="fk_dataset_source_ingestions_org"
            ),
            nullable=False,
        ),
        _uuid("project_id"),
        _uuid("dataset_source_connection_id"),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("dataset_name", sa.String(200), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("snapshot_json", postgresql.JSONB, nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("snapshot_object_count", sa.Integer, nullable=False),
        sa.Column("snapshot_source_bytes", sa.BigInteger, nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("extract_content_type", sa.String(255), nullable=False),
        sa.Column("extract_encoding", sa.String(16), nullable=False),
        sa.Column("part_size_bytes", sa.BigInteger, nullable=False),
        _uuid("extract_session_id"),
        sa.Column("extract_upload_id", sa.String(1024), nullable=True),
        sa.Column("watermark_json", postgresql.JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("last_error", sa.String(64), nullable=True),
        _uuid("lease_token", nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("content_sha256", sa.String(64), nullable=True),
        _uuid("upload_session_id", nullable=True),
        _uuid("dataset_id", nullable=True),
        sa.Column("dataset_version", sa.Integer, nullable=True),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id", "dataset_source_connection_id"],
            [
                "dataset_source_connections.organization_id",
                "dataset_source_connections.project_id",
                "dataset_source_connections.id",
            ],
            ondelete="RESTRICT",
            name="fk_dataset_source_ingestions_org_project_connection",
        ),
        # The created dataset version, pinned by its whole lineage (MATCH SIMPLE: all NULL until
        # completed).
        sa.ForeignKeyConstraint(
            [
                "organization_id",
                "project_id",
                "dataset_id",
                "dataset_name",
                "purpose",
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
            name="fk_dataset_source_ingestions_dataset_lineage",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "upload_session_id"],
            ["dataset_upload_sessions.organization_id", "dataset_upload_sessions.id"],
            ondelete="RESTRICT",
            name="fk_dataset_source_ingestions_org_upload_session",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "project_id",
            "dataset_source_connection_id",
            "idempotency_key",
            name="uq_dataset_source_ingestions_connection_key",
        ),
        sa.UniqueConstraint(
            "extract_session_id", name="uq_dataset_source_ingestions_extract_session_id"
        ),
        sa.UniqueConstraint("dataset_id", name="uq_dataset_source_ingestions_dataset_id"),
        sa.CheckConstraint(
            f"status IN {_in(_STATUSES)}", name="ck_dataset_source_ingestions_status"
        ),
        sa.CheckConstraint(
            f"source_type IN {_in(_SOURCE_TYPES)}", name="ck_dataset_source_ingestions_source_type"
        ),
        sa.CheckConstraint(
            f"purpose IN {_in(_PURPOSES)}", name="ck_dataset_source_ingestions_purpose"
        ),
        sa.CheckConstraint(
            "(status = 'completed') = (dataset_id IS NOT NULL AND dataset_version IS NOT NULL "
            "AND content_sha256 IS NOT NULL AND upload_session_id IS NOT NULL "
            "AND completed_at IS NOT NULL)",
            name="ck_dataset_source_ingestions_completed_complete",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)",
            name="ck_dataset_source_ingestions_failed_has_code",
        ),
        sa.CheckConstraint(
            "(status = 'blocked') = (last_error IS NOT NULL)",
            name="ck_dataset_source_ingestions_blocked_has_error",
        ),
        sa.CheckConstraint(
            "upload_session_id IS NULL OR upload_session_id = extract_session_id",
            name="ck_dataset_source_ingestions_planned_session",
        ),
        sa.CheckConstraint(
            f"(failure_code IS NULL OR failure_code ~ {_CODE}) "
            f"AND (last_error IS NULL OR last_error ~ {_CODE})",
            name="ck_dataset_source_ingestions_code_shape",
        ),
        sa.CheckConstraint(
            f"snapshot_sha256 ~ {_SHA} AND request_sha256 ~ {_SHA} "
            f"AND (content_sha256 IS NULL OR content_sha256 ~ {_SHA})",
            name="ck_dataset_source_ingestions_sha_shape",
        ),
        sa.CheckConstraint(
            "snapshot_object_count >= 1 AND snapshot_source_bytes >= 0 "
            "AND part_size_bytes >= 5242880",
            name="ck_dataset_source_ingestions_sizes",
        ),
        sa.CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '24 hours'",
            name="ck_dataset_source_ingestions_expiry_within_24h",
        ),
        sa.CheckConstraint(
            "idempotency_key <> '' AND dataset_name <> '' AND created_by <> '' "
            "AND extract_content_type <> '' AND extract_encoding <> ''",
            name="ck_dataset_source_ingestions_text_not_blank",
        ),
    )

    # Written out literally so scripts/data_exposure_check.py sees each statement for the table.
    op.execute(f'GRANT SELECT, INSERT, UPDATE ON dataset_source_ingestions TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE dataset_source_ingestions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE dataset_source_ingestions FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON dataset_source_ingestions FOR ALL "
        f"USING (organization_id = {_TENANT_SETTING}) "
        f"WITH CHECK (organization_id = {_TENANT_SETTING})"
    )
    op.execute(_GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER tr_dataset_source_ingestions_update_guard BEFORE UPDATE "
        "ON dataset_source_ingestions "
        "FOR EACH ROW EXECUTE FUNCTION dataset_source_ingestions_update_guard()"
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS tr_dataset_source_ingestions_update_guard "
        "ON dataset_source_ingestions"
    )
    op.execute("DROP FUNCTION IF EXISTS dataset_source_ingestions_update_guard()")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON dataset_source_ingestions")
    op.execute(f'REVOKE ALL ON dataset_source_ingestions FROM "{APP_ROLE_NAME}"')
    op.drop_table("dataset_source_ingestions")
