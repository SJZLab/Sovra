"""Worker roles (FTF-R008-P3c, Sections 65.1 and 79).

Creates two restricted non-API roles, so a worker process no longer holds the API's grants:

* `sovra_worker` runs every worker command (training, evaluation, the orphan sweeper). It may read
  and append what those commands use and update only the lease, heartbeat and reconciliation
  columns they move; it holds nothing on the 24 API-only tables (memberships, reviews, gateway
  policy, component bindings, ...).
* `sovra_upload_sweeper` runs only the upload sweeper: SELECT on the id, tenant and expiry columns
  of the two tables that date an upload, nothing else.

Both are NOSUPERUSER NOBYPASSRLS NOINHERIT and members of nothing, so FORCE row-level security
binds them through the same tenant policies as `sovra_app` (they carry no TO clause). Neither is
given a password here: infra/internal/factory/migrate.py grants CONNECT, sets a connection limit
and applies the password from its own secret at deploy time, so until a placement supplies one the
role cannot authenticate at all.

The grant set is packages/security/worker_role_grants.py::ROLE_GRANTS, written here as literal
statements so it can be judged statically (`migration_grant_findings`): no later migration may grant
either role anything without changing that declaration.

Revision ID: 0069_worker_roles
Revises: 0068_gateway_alias_bindings
Create Date: 2026-12-17
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0069_worker_roles"
down_revision = "0068_gateway_alias_bindings"
branch_labels = None
depends_on = None

CREATE_ROLES = (
    (
        "CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "
        "NOREPLICATION NOINHERIT"
    ),
    (
        "CREATE ROLE sovra_upload_sweeper WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
        "NOCREATEROLE NOREPLICATION NOINHERIT"
    ),
)
SCHEMA_USAGE = (
    "GRANT USAGE ON SCHEMA public TO sovra_worker",
    "GRANT USAGE ON SCHEMA public TO sovra_upload_sweeper",
)
WORKER_GRANTS = (
    "GRANT INSERT ON audit_events TO sovra_worker",
    "GRANT SELECT ON audit_events TO sovra_worker",
    "GRANT INSERT ON auto_model_facts TO sovra_worker",
    "GRANT SELECT ON auto_model_facts TO sovra_worker",
    "GRANT INSERT ON auto_token_statistics TO sovra_worker",
    "GRANT SELECT ON auto_token_statistics TO sovra_worker",
    "GRANT SELECT ON budget_policies TO sovra_worker",
    "GRANT INSERT ON compute_cost_bindings TO sovra_worker",
    "GRANT SELECT ON compute_cost_bindings TO sovra_worker",
    "GRANT INSERT ON compute_cost_ledger TO sovra_worker",
    "GRANT SELECT ON compute_cost_ledger TO sovra_worker",
    (
        "GRANT INSERT (acquired_at, created_by, device_index, device_memory_total_bytes, "
        "device_name, device_uuid, first_beat_seconds, holder_ref, id, min_vram_bytes, "
        "organization_id, provider, released_at, resource_id, scope_digest, state) ON "
        "compute_device_leases TO sovra_worker"
    ),
    "GRANT SELECT ON compute_device_leases TO sovra_worker",
    "GRANT UPDATE (released_at, state) ON compute_device_leases TO sovra_worker",
    "GRANT INSERT ON compute_lease_heartbeats TO sovra_worker",
    "GRANT SELECT ON compute_lease_heartbeats TO sovra_worker",
    (
        "GRANT UPDATE (beat_sha256, expires_at, expiry_seconds, interval_seconds, last_state, "
        "reap_request_id, reaped_at, received_at, sent_at, seq, valid_until) ON "
        "compute_lease_heartbeats TO sovra_worker"
    ),
    "GRANT INSERT ON compute_lease_trainers TO sovra_worker",
    "GRANT SELECT ON compute_lease_trainers TO sovra_worker",
    "GRANT INSERT ON compute_reconciliation_records TO sovra_worker",
    "GRANT SELECT ON compute_reconciliation_records TO sovra_worker",
    (
        "GRANT UPDATE (attempts, generation, last_code, pending_charges_open, request_id, state) ON"
        " compute_reconciliation_records TO sovra_worker"
    ),
    "GRANT SELECT ON cost_profiles TO sovra_worker",
    "GRANT SELECT ON dataset_issue_resolutions TO sovra_worker",
    "GRANT SELECT ON dataset_mappings TO sovra_worker",
    "GRANT SELECT ON dataset_quality_issues TO sovra_worker",
    "GRANT SELECT ON dataset_quality_reports TO sovra_worker",
    "GRANT SELECT ON dataset_source_connections TO sovra_worker",
    "GRANT SELECT ON dataset_split_assignments TO sovra_worker",
    "GRANT SELECT ON dataset_split_manifest_roles TO sovra_worker",
    "GRANT SELECT ON dataset_split_manifest_sources TO sovra_worker",
    "GRANT SELECT ON dataset_split_manifests TO sovra_worker",
    "GRANT SELECT ON dataset_upload_sessions TO sovra_worker",
    "GRANT SELECT ON datasets TO sovra_worker",
    "GRANT INSERT ON evaluation_case_results TO sovra_worker",
    "GRANT SELECT ON evaluation_case_results TO sovra_worker",
    "GRANT SELECT ON evaluation_cases TO sovra_worker",
    "GRANT INSERT ON evaluation_runs TO sovra_worker",
    "GRANT SELECT ON evaluation_runs TO sovra_worker",
    "GRANT SELECT ON evaluation_suite_sample_plans TO sovra_worker",
    "GRANT SELECT ON evaluation_suites TO sovra_worker",
    "GRANT SELECT ON litellm_connections TO sovra_worker",
    "GRANT SELECT ON model_catalog_entries TO sovra_worker",
    "GRANT SELECT ON model_import_jobs TO sovra_worker",
    "GRANT INSERT ON model_versions TO sovra_worker",
    "GRANT SELECT ON model_versions TO sovra_worker",
    "GRANT SELECT ON projects TO sovra_worker",
    "GRANT USAGE ON SEQUENCE compute_device_lease_epoch_seq TO sovra_worker",
    "GRANT SELECT ON tool_definitions TO sovra_worker",
    "GRANT INSERT ON trainable_artifacts TO sovra_worker",
    "GRANT SELECT ON trainable_artifacts TO sovra_worker",
    "GRANT UPDATE (updated_at) ON trainable_artifacts TO sovra_worker",
    "GRANT SELECT ON training_experiments TO sovra_worker",
    "GRANT INSERT ON training_preflight_calibrations TO sovra_worker",
    "GRANT SELECT ON training_preflight_calibrations TO sovra_worker",
    "GRANT INSERT ON training_run_metrics TO sovra_worker",
    "GRANT SELECT ON training_run_metrics TO sovra_worker",
    "GRANT INSERT ON worker_hardware_profiles TO sovra_worker",
    "GRANT SELECT ON worker_hardware_profiles TO sovra_worker",
)
UPLOAD_SWEEPER_GRANTS = (
    (
        "GRANT SELECT (expires_at, extract_session_id, organization_id) ON "
        "dataset_source_ingestions TO sovra_upload_sweeper"
    ),
    (
        "GRANT SELECT (expires_at, id, organization_id) ON dataset_upload_sessions TO "
        "sovra_upload_sweeper"
    ),
)
# Revokes every privilege either role holds -- on the tables (column grants with them), the
# sequence, the schema and the database (the CONNECT migrate.py granted) -- then drops it. Each is
# a REVOKE the migration owner may make: it granted them. DROP OWNED would need the privileges of
# the dropped role, which a CREATEROLE owner (the placements' factory_migrate) does not have.
DROP_ROLES = (
    "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sovra_worker, sovra_upload_sweeper",
    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sovra_worker, sovra_upload_sweeper",
    "REVOKE ALL ON SCHEMA public FROM sovra_worker, sovra_upload_sweeper",
    (
        "DO $$ BEGIN EXECUTE format('REVOKE ALL ON DATABASE %I FROM "
        "sovra_worker, sovra_upload_sweeper', current_database()); END $$"
    ),
    "DROP ROLE sovra_worker",
    "DROP ROLE sovra_upload_sweeper",
)
LIVE_SESSIONS = (
    "SELECT usename, count(*) FROM pg_stat_activity "
    "WHERE usename IN ('sovra_worker', 'sovra_upload_sweeper') GROUP BY usename ORDER BY usename"
)


def upgrade() -> None:
    for statement in (*CREATE_ROLES, *SCHEMA_USAGE, *WORKER_GRANTS, *UPLOAD_SWEEPER_GRANTS):
        op.execute(statement)


def downgrade() -> None:
    # A worker still connected would be cut off mid-transaction by DROP OWNED, and DROP ROLE would
    # leave its session running under a role that no longer exists: refuse instead, so the
    # operator stops the workers first.
    live = op.get_bind().execute(sa.text(LIVE_SESSIONS)).all()
    if live:
        sessions = ", ".join(f"{name}: {count}" for name, count in live)
        raise RuntimeError(f"0069 downgrade refused: worker sessions are connected ({sessions})")
    for statement in DROP_ROLES:
        op.execute(statement)
