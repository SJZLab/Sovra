"""Structural approval-to-response binding for review exports (FTF-R006-P4, advisory V2 of the
FTF-R006-P3 review; Section 78.4 "maintain ... reviewer identity", 80.1-80.4).

0046 pinned each `review_export_approvals` row to its response by `(organization_id,
response_id)` only, while its `item_id` and `identity_id` were pinned separately (to the queue's
item and to an identity). Nothing in the database stopped a provenance row from naming response R
while claiming another item or another reviewer than R's own: the link was correct only because
the store wrote it correctly.

This migration makes it structural. `review_responses` gets the unique key
`uq_review_responses_binding (organization_id, queue_id, item_id, identity_id, id)` and the
provenance row's response foreign key becomes the composite `fk_review_export_approvals_binding`
over the same five columns, replacing `fk_review_export_approvals_org_response`. A provenance row
can now only name a response of exactly its own queue, item and reviewer identity.

No table, grant or policy changes: both tables keep ENABLE + FORCE row-level security and their
`tenant_isolation` policy from 0043 / 0046. Existing rows already satisfy the new key (the store
always wrote the response's own item and identity); the constraint is validated on creation.

Revision ID: 0048_review_export_binding
Revises: 0047_auto_config_inputs

Renumbered from 0047 on 2026-12-02: FTF-0702-P2 landed `0047_auto_config_inputs` on 0046 minutes
before this migration merged on the same parent, which left main with two heads. The two touch
unrelated tables, so this one now follows it; its DDL is unchanged.
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0048_review_export_binding"
down_revision = "0047_auto_config_inputs"
branch_labels = None
depends_on = None

_BINDING = ["organization_id", "queue_id", "item_id", "identity_id"]


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_review_responses_binding", "review_responses", [*_BINDING, "id"]
    )
    op.drop_constraint(
        "fk_review_export_approvals_org_response", "review_export_approvals", type_="foreignkey"
    )
    op.create_foreign_key(
        "fk_review_export_approvals_binding",
        "review_export_approvals",
        "review_responses",
        [*_BINDING, "response_id"],
        [*_BINDING, "id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_review_export_approvals_binding", "review_export_approvals", type_="foreignkey"
    )
    op.create_foreign_key(
        "fk_review_export_approvals_org_response",
        "review_export_approvals",
        "review_responses",
        ["organization_id", "response_id"],
        ["organization_id", "id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint("uq_review_responses_binding", "review_responses", type_="unique")
