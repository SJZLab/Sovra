"""Recorded AUTO configuration inputs (FTF-0702-P2; Sections 13, 14.1, 15, 19, 65.1, 70.2).

The FTF-0702 rule engine needs three inputs the API cannot compute itself. Each gets one
append-only, tenant-scoped table:

- `auto_model_facts`: the Section 13 facts the rule table consumes for one approved artifact,
  derived by the training worker from the verified `config.json` and safetensors headers (FTF-0706)
  and bound to the artifact's `weights_digest` and to the sha256 of every file they were read from.
  An insert guard refuses a row for an artifact that is not `ready` with an accepted license, or
  whose digest is not the artifact's current digest.
- `auto_token_statistics`: the FTF-0510 tokenization report of one locked split manifest's train
  records (count, p50 / p95 / max tokens, the per-bucket over-length counts), bound to the frozen
  manifest hash and the tokenizer identity it was measured with. An insert guard refuses a row for
  a manifest that is not `locked`, of another project, or whose frozen hash differs.
- `worker_hardware_profiles`: the training worker's FTF-0705 `validate-environment` result for an
  organization (a SUPPORTED profile, or BLOCKED with the failed probe), with the worker identity,
  the time it was recorded and the time it stops being usable.

All three: `sovra_app` has SELECT and INSERT only (no UPDATE, no DELETE), and a trigger refuses
UPDATE and DELETE for every role, so a recorded input is immutable. ENABLE + FORCE row-level
security with the `tenant_isolation` policy every prior migration uses (Section 65.1).

Revision ID: 0046_auto_config_inputs
Revises: 0045_dataset_mappings_p7
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0046_auto_config_inputs"
down_revision = "0045_dataset_mappings_p7"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
TABLES = ("auto_model_facts", "auto_token_statistics", "worker_hardware_profiles")
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"
_IMMUTABLE_FUNCTION = "auto_config_inputs_immutable"
_FACTS_GUARD = "auto_model_facts_insert_guard"
_TOKENS_GUARD = "auto_token_statistics_insert_guard"
_HEX64 = "'^[0-9a-f]{64}$'"


def _id() -> sa.Column[Any]:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )


def _org(table: str) -> sa.Column[Any]:
    return sa.Column(
        "organization_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("organizations.id", ondelete="RESTRICT", name=f"fk_{table}_org"),
        nullable=False,
    )


def _recorded() -> list[sa.Column[Any]]:
    return [
        sa.Column("recorded_by", sa.String(200), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    ]


def _raise(message: str, constraint: str) -> str:
    return (
        f"RAISE EXCEPTION '{message}' USING ERRCODE = 'check_violation', "
        f"CONSTRAINT = '{constraint}'; "
    )


def upgrade() -> None:
    op.create_table(
        "auto_model_facts",
        _id(),
        _org("auto_model_facts"),
        sa.Column("trainable_artifact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("weights_digest", sa.String(71), nullable=False),
        sa.Column("derivation_version", sa.String(32), nullable=False),
        sa.Column("model_family", sa.String(64), nullable=False),
        sa.Column("parameter_count", sa.BigInteger(), nullable=False),
        sa.Column("max_context_tokens", sa.Integer(), nullable=False),
        sa.Column("method_support", postgresql.JSONB(), nullable=False),
        sa.Column("quantization_support", postgresql.JSONB(), nullable=False),
        sa.Column("supports_gradient_checkpointing", sa.Boolean(), nullable=False),
        sa.Column("tokenizer_json_sha256", sa.String(64), nullable=False),
        sa.Column("chat_template_sha256", sa.String(64), nullable=False),
        sa.Column("source_files", postgresql.JSONB(), nullable=False),
        sa.Column("source_files_sha256", sa.String(64), nullable=False),
        *_recorded(),
        sa.ForeignKeyConstraint(
            ["organization_id", "trainable_artifact_id"],
            ["trainable_artifacts.organization_id", "trainable_artifacts.id"],
            ondelete="RESTRICT",
            name="fk_auto_model_facts_artifact",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "trainable_artifact_id",
            "weights_digest",
            "derivation_version",
            name="uq_auto_model_facts_artifact_digest",
        ),
        sa.CheckConstraint(
            "parameter_count > 0 AND max_context_tokens > 0", name="ck_auto_model_facts_numbers"
        ),
        sa.CheckConstraint(
            f"weights_digest ~ '^sha256:[0-9a-f]{{64}}$' AND source_files_sha256 ~ {_HEX64} "
            f"AND tokenizer_json_sha256 ~ {_HEX64} AND chat_template_sha256 ~ {_HEX64}",
            name="ck_auto_model_facts_digests",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(method_support) = 'array' AND jsonb_typeof(quantization_support) = "
            "'array' AND jsonb_typeof(source_files) = 'array' AND jsonb_array_length(source_files) "
            "> 0 AND length(model_family) > 0",
            name="ck_auto_model_facts_shape",
        ),
    )
    op.create_table(
        "auto_token_statistics",
        _id(),
        _org("auto_token_statistics"),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("split_manifest_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("frozen_manifest_sha256", sa.String(64), nullable=False),
        sa.Column("tokenizer_revision", sa.String(200), nullable=False),
        sa.Column("tokenizer_json_sha256", sa.String(64), nullable=False),
        sa.Column("chat_template_sha256", sa.String(64), nullable=False),
        sa.Column("record_count", sa.Integer(), nullable=False),
        sa.Column("p50_tokens", sa.Integer(), nullable=False),
        sa.Column("p95_tokens", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.Integer(), nullable=False),
        sa.Column("records_over", postgresql.JSONB(), nullable=False),
        sa.Column("report_sha256", sa.String(64), nullable=False),
        *_recorded(),
        sa.ForeignKeyConstraint(
            ["organization_id", "split_manifest_id"],
            ["dataset_split_manifests.organization_id", "dataset_split_manifests.id"],
            ondelete="RESTRICT",
            name="fk_auto_token_statistics_manifest",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "project_id"],
            ["projects.organization_id", "projects.id"],
            ondelete="RESTRICT",
            name="fk_auto_token_statistics_project",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "split_manifest_id",
            "tokenizer_revision",
            "tokenizer_json_sha256",
            "chat_template_sha256",
            name="uq_auto_token_statistics_manifest_tokenizer",
        ),
        sa.CheckConstraint(
            "record_count > 0 AND p50_tokens > 0 AND p50_tokens <= p95_tokens "
            "AND p95_tokens <= max_tokens AND jsonb_typeof(records_over) = 'array'",
            name="ck_auto_token_statistics_numbers",
        ),
        sa.CheckConstraint(
            f"frozen_manifest_sha256 ~ {_HEX64} AND tokenizer_json_sha256 ~ {_HEX64} "
            f"AND chat_template_sha256 ~ {_HEX64} AND report_sha256 ~ {_HEX64} "
            "AND length(tokenizer_revision) > 0",
            name="ck_auto_token_statistics_identity",
        ),
    )
    op.create_table(
        "worker_hardware_profiles",
        _id(),
        _org("worker_hardware_profiles"),
        sa.Column("worker_id", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failed_probe", sa.String(64), nullable=True),
        sa.Column("profile_json", postgresql.JSONB(), nullable=False),
        sa.Column("profile_sha256", sa.String(64), nullable=False),
        *_recorded(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'SUPPORTED' AND failed_probe IS NULL) "
            "OR (status = 'BLOCKED' AND failed_probe IS NOT NULL AND length(failed_probe) > 0)",
            name="ck_worker_hardware_profiles_status",
        ),
        sa.CheckConstraint(
            f"expires_at > recorded_at AND length(worker_id) > 0 AND profile_sha256 ~ {_HEX64} "
            "AND jsonb_typeof(profile_json) = 'object' AND profile_json->>'status' = status",
            name="ck_worker_hardware_profiles_shape",
        ),
    )
    for table in TABLES:
        op.create_index(f"ix_{table}_organization_id", table, ["organization_id"])
    op.create_index(
        "ix_worker_hardware_profiles_org_recorded",
        "worker_hardware_profiles",
        ["organization_id", "recorded_at"],
    )

    op.execute(
        f"CREATE FUNCTION {_FACTS_GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "DECLARE a_status text; a_license timestamptz; a_digest text; BEGIN "
        "SELECT status, license_accepted_at, weights_digest INTO a_status, a_license, a_digest "
        "FROM trainable_artifacts "
        "WHERE id = NEW.trainable_artifact_id AND organization_id = NEW.organization_id; "
        "IF a_status IS DISTINCT FROM 'ready' OR a_license IS NULL "
        "OR a_digest IS DISTINCT FROM NEW.weights_digest THEN "
        + _raise(
            "model facts name a ready licensed artifact at its current digest",
            "tr_auto_model_facts_artifact",
        )
        + "END IF; RETURN NEW; END $$"
    )
    op.execute(
        f"CREATE FUNCTION {_TOKENS_GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "DECLARE m_status text; m_frozen text; m_project uuid; BEGIN "
        "SELECT status, frozen_manifest_sha256, project_id INTO m_status, m_frozen, m_project "
        "FROM dataset_split_manifests "
        "WHERE id = NEW.split_manifest_id AND organization_id = NEW.organization_id; "
        "IF m_status IS DISTINCT FROM 'locked' OR m_project IS DISTINCT FROM NEW.project_id "
        "OR m_frozen IS DISTINCT FROM NEW.frozen_manifest_sha256 THEN "
        + _raise(
            "token statistics name a locked manifest of their project at its frozen hash",
            "tr_auto_token_statistics_manifest",
        )
        + "END IF; RETURN NEW; END $$"
    )
    op.execute(
        f"CREATE FUNCTION {_IMMUTABLE_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'auto_config_input_immutable' USING ERRCODE = '23514'; END $$"
    )
    op.execute(
        f"CREATE TRIGGER {_FACTS_GUARD} BEFORE INSERT ON auto_model_facts "
        f"FOR EACH ROW EXECUTE FUNCTION {_FACTS_GUARD}()"
    )
    op.execute(
        f"CREATE TRIGGER {_TOKENS_GUARD} BEFORE INSERT ON auto_token_statistics "
        f"FOR EACH ROW EXECUTE FUNCTION {_TOKENS_GUARD}()"
    )
    # One block per table, written out: the data-exposure gate reads each table's grants, ENABLE,
    # FORCE and policy statically (Law 18).
    op.execute(
        "CREATE TRIGGER auto_model_facts_immutable BEFORE UPDATE OR DELETE ON auto_model_facts "
        f"FOR EACH ROW EXECUTE FUNCTION {_IMMUTABLE_FUNCTION}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON auto_model_facts TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE auto_model_facts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE auto_model_facts FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON auto_model_facts FOR ALL "
        f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"
    )
    op.execute(
        "CREATE TRIGGER auto_token_statistics_immutable BEFORE UPDATE OR DELETE "
        f"ON auto_token_statistics FOR EACH ROW EXECUTE FUNCTION {_IMMUTABLE_FUNCTION}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON auto_token_statistics TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE auto_token_statistics ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE auto_token_statistics FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON auto_token_statistics FOR ALL "
        f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"
    )
    op.execute(
        "CREATE TRIGGER worker_hardware_profiles_immutable BEFORE UPDATE OR DELETE "
        f"ON worker_hardware_profiles FOR EACH ROW EXECUTE FUNCTION {_IMMUTABLE_FUNCTION}()"
    )
    op.execute(f'GRANT SELECT, INSERT ON worker_hardware_profiles TO "{APP_ROLE_NAME}"')
    op.execute("ALTER TABLE worker_hardware_profiles ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE worker_hardware_profiles FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON worker_hardware_profiles FOR ALL "
        f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f'REVOKE ALL ON {table} FROM "{APP_ROLE_NAME}"')
        op.execute(f"DROP TRIGGER IF EXISTS {table}_immutable ON {table}")
    op.execute(f"DROP TRIGGER IF EXISTS {_TOKENS_GUARD} ON auto_token_statistics")
    op.execute(f"DROP TRIGGER IF EXISTS {_FACTS_GUARD} ON auto_model_facts")
    op.execute(f"DROP FUNCTION IF EXISTS {_IMMUTABLE_FUNCTION}()")
    op.execute(f"DROP FUNCTION IF EXISTS {_TOKENS_GUARD}()")
    op.execute(f"DROP FUNCTION IF EXISTS {_FACTS_GUARD}()")
    op.drop_index("ix_worker_hardware_profiles_org_recorded", table_name="worker_hardware_profiles")
    for table in reversed(TABLES):
        op.drop_index(f"ix_{table}_organization_id", table_name=table)
        op.drop_table(table)
