"""The checkpoint pointer: one insert-only row per published checkpoint, the head row is the
pointer (FTF-0712-P2; Sections 16, 17, 70, 77, 81).

`training_checkpoint_publications`: for one job, each row says "checkpoint `step` of publication
`generation` has its signed manifest under `manifest_prefix`, and the manifest's sha256 is
`manifest_sha256`". The row with the largest (generation, step) of a job is the pointer (the
head). A resume reads the head and compares the manifest's sha with the head's: a manifest that
no row points to is never resumable, and whoever can write a `publication.json` cannot move the
pointer.

Content-free: ids, the holder reference, integers, an object-store prefix and two sha256 hex
digests; no column can carry a prompt, an example or a message.

The BEFORE INSERT guard (the 0065 pattern) accepts a row only when:
- the row's lease belongs to the row's organization (else `lease_not_found`) and is ACTIVE, not
  claimed for reaping and its heartbeat has not expired (`lease_not_active`);
- the lease is at the row's holder and fencing epoch, and no lease of a LARGER fencing epoch is
  bound to the same job (`stale_epoch`: a replaced worker);
- the lease's heartbeat binds it to the row's project and job (`not_this_job`);
- `generation` is not below the head's (`stale_generation`); within the head's generation `step`
  is above the head's (`stale_step`);
- `previous_manifest_sha256` is the head's `manifest_sha256` -- NULL for a job's first row -- a
  compare-and-swap (`previous_mismatch`). Writers of one job are serialised by a transaction-scoped
  advisory lock taken before the head is read, so two writers that saw the same head cannot both
  advance it.
It stamps `published_at` with the database clock; `sovra_app` has no INSERT privilege on that
column, so a client-supplied timestamp is refused (insufficient privilege), not just overwritten.

Insert-only: `sovra_app` has SELECT and INSERT (without `published_at`), no UPDATE, no DELETE.
ENABLE + FORCE row-level security with the `tenant_isolation` policy.

Revision ID: 0072_checkpoint_publications
Revises: 0073_deployment_stagings
Create Date: 2026-12-17
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0072_checkpoint_publications"
# Chains on main's head when re-homed (0073; the number is the Control plane's, so 0072 follows
# 0073): the Control plane re-points this to whatever head it merges after.
down_revision = "0073_deployment_stagings"
branch_labels = None
depends_on = None

APP_ROLE_NAME = "sovra_app"
LEASES = "compute_device_leases"
HEARTBEATS = "compute_lease_heartbeats"
TABLE = "training_checkpoint_publications"
GUARD = "training_checkpoint_publications_guard"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"

MAX_STEP = 10_000_000
MAX_GENERATION = 1_000_000
MAX_PREFIX = 1024
SHA_PATTERN = "^[0-9a-f]{64}$"
INSERT_COLUMNS = (
    "organization_id",
    "project_id",
    "job_id",
    "lease_id",
    "holder_ref",
    "fencing_epoch",
    "generation",
    "step",
    "manifest_prefix",
    "manifest_sha256",
    "previous_manifest_sha256",
)


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION 'checkpoint_pointer_{code}' USING ERRCODE = '23514';"


IDENTITY_CHECK = (
    f"fencing_epoch > 0 AND length(holder_ref) > 0 AND generation BETWEEN 1 AND {MAX_GENERATION} "
    f"AND step BETWEEN 1 AND {MAX_STEP}"
)
MANIFEST_CHECK = (
    f"manifest_sha256 ~ '{SHA_PATTERN}' "
    f"AND (previous_manifest_sha256 IS NULL OR previous_manifest_sha256 ~ '{SHA_PATTERN}') "
    "AND previous_manifest_sha256 IS DISTINCT FROM manifest_sha256 "
    f"AND length(manifest_prefix) BETWEEN 1 AND {MAX_PREFIX}"
)

GUARD_SQL = (
    f"CREATE FUNCTION {GUARD}() RETURNS trigger AS $$ "
    "DECLARE l record; h record; BEGIN "
    "SELECT organization_id, holder_ref, fencing_epoch, state INTO l "
    f"FROM {LEASES} WHERE id = NEW.lease_id; "
    "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN "
    + _raise("lease_not_found")
    + " END IF; "
    "IF l.state IS DISTINCT FROM 'active' THEN " + _raise("lease_not_active") + " END IF; "
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.reaped_at IS NOT NULL) THEN " + _raise("lease_not_active") + " END IF; "
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.expires_at <= now()) THEN " + _raise("lease_not_active") + " END IF; "
    "IF l.holder_ref IS DISTINCT FROM NEW.holder_ref "
    "OR l.fencing_epoch IS DISTINCT FROM NEW.fencing_epoch THEN "
    + _raise("stale_epoch")
    + " END IF; "
    f"IF EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.organization_id = NEW.organization_id "
    "AND hb.job_id = NEW.job_id AND hb.fencing_epoch > NEW.fencing_epoch) THEN "
    + _raise("stale_epoch")
    + " END IF; "
    f"IF NOT EXISTS (SELECT 1 FROM {HEARTBEATS} hb WHERE hb.lease_id = NEW.lease_id "
    "AND hb.organization_id = NEW.organization_id AND hb.project_id = NEW.project_id "
    "AND hb.job_id = NEW.job_id) THEN " + _raise("not_this_job") + " END IF; "
    # One writer per job at a time: the head is read only after the lock, so the compare-and-swap
    # below cannot be raced by two writers that saw the same head.
    # Holds under READ COMMITTED (the tenant session's default): FTF-0712-P3 must not open a
    # REPEATABLE READ or SERIALIZABLE session for advance_pointer.
    "PERFORM pg_advisory_xact_lock(hashtextextended("
    "NEW.organization_id::text || ':' || NEW.job_id::text, 0)); "
    "SELECT generation, step, manifest_sha256 INTO h "
    f"FROM {TABLE} WHERE organization_id = NEW.organization_id AND job_id = NEW.job_id "
    "ORDER BY generation DESC, step DESC LIMIT 1; "
    "IF FOUND THEN "
    "IF NEW.generation < h.generation THEN " + _raise("stale_generation") + " END IF; "
    "IF NEW.generation = h.generation AND NEW.step <= h.step THEN "
    + _raise("stale_step")
    + " END IF; "
    "IF NEW.previous_manifest_sha256 IS DISTINCT FROM h.manifest_sha256 THEN "
    + _raise("previous_mismatch")
    + " END IF; "
    "ELSIF NEW.previous_manifest_sha256 IS NOT NULL THEN " + _raise("previous_mismatch") + " "
    "END IF; "
    "NEW.published_at := now(); RETURN NEW; END; $$ LANGUAGE plpgsql"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("holder_ref", sa.String(128), nullable=False),
        sa.Column("fencing_epoch", sa.BigInteger(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("manifest_prefix", sa.String(MAX_PREFIX), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("previous_manifest_sha256", sa.String(64), nullable=True),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint(
            "organization_id", "job_id", "generation", "step", name="pk_training_checkpoint_pubs"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "lease_id"],
            [f"{LEASES}.organization_id", f"{LEASES}.id"],
            ondelete="RESTRICT",
            name="fk_training_checkpoint_pubs_lease",
        ),
        sa.CheckConstraint(IDENTITY_CHECK, name="ck_training_checkpoint_pubs_identity"),
        sa.CheckConstraint(MANIFEST_CHECK, name="ck_training_checkpoint_pubs_manifest"),
    )
    op.create_index(f"ix_{TABLE}_organization_id", TABLE, ["organization_id"])
    op.create_index(f"ix_{TABLE}_lease_id", TABLE, ["lease_id"])
    op.execute(GUARD_SQL)
    op.execute(
        f"CREATE TRIGGER {GUARD} BEFORE INSERT ON {TABLE} FOR EACH ROW EXECUTE FUNCTION {GUARD}()"
    )
    op.execute(f'GRANT SELECT ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f'GRANT INSERT ({", ".join(INSERT_COLUMNS)}) ON {TABLE} TO "{APP_ROLE_NAME}"')
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} FOR ALL "
        f"USING (organization_id = {_TENANT}) "
        f"WITH CHECK (organization_id = {_TENANT})"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f'REVOKE ALL ON {TABLE} FROM "{APP_ROLE_NAME}"')
    op.execute(f"DROP TRIGGER IF EXISTS {GUARD} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {GUARD}()")
    op.drop_index(f"ix_{TABLE}_lease_id", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
