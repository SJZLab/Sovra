"""Argilla review scope, reviewer identity and workspace-membership store
(FTF-R006-P1b, Section 8-10, 65, 67, 77.3-77.6, 78.4, 81).

Backed by `argilla_review_scopes` / `argilla_reviewer_identities` /
`argilla_workspace_members` (`apps/api/alembic/versions/0034_argilla_review_identity.py`).

This module is the one place that turns "a principal holds a
DATASET_SOURCE_ROLES membership" into real Argilla-server state, through
FTF-R006-P1a's `ArgillaClient` (`packages/integrations/argilla/client.py`,
untouched here) and FTF-0202's OpenBao integration
(`packages/litellm_client/secret_manager_integration.py`, also untouched).
Three operations, each independently idempotent and safe to retry:

- `ensure_review_scope` -- one Argilla workspace per (organization, project),
  named `sovra-` + sha256(org|project)[:24] so two projects can never collide
  and the name never carries anything readable about the project itself.
- `ensure_reviewer_identity` -- one Argilla user per (organization, Sovra
  principal), `annotator` only. The server's own plaintext `api_key`
  response is sent straight to OpenBao (`store_secret_ref`) and only the
  `openbao://` reference is ever written to this database or returned by
  this module -- Law 16/Section 65.4's "no secret value in this database."
  A revoked identity (`status='revoked'`) is a dead end: this function and
  every other one below refuse to touch it again
  (`ReviewerIdentityRevokedError`), never silently reactivating it.
- `sync_workspace_membership` -- the one function a caller re-runs whenever
  a principal's `DATASET_SOURCE_ROLES` membership changes (granted,
  widened, narrowed or revoked): adds the identity to the project's
  workspace when entitled, removes it the moment it is not. A removed
  `DATASET_SOURCE_ROLES` membership therefore always converges to a
  removed Argilla workspace membership, even if this function is only
  re-run later (eventual, not instantaneous, consistency -- there is no
  live webhook from `memberships` yet).
- `revoke_reviewer_identity` -- an explicit, final revoke: marks the
  identity `revoked`, removes every workspace membership the identity still
  holds (`active` or `removal_pending`), then DELETES the real Argilla user,
  which is the only way Argilla v2.8.0 offers to make the user's API key stop
  working (there is no key-rotation endpoint). The Factory keeps the
  reviewer's provenance (`argilla_reviewer_identities`, P2's
  `review_responses`); Argilla's cascade removes the user's own responses
  there. Until the deletion is confirmed the identity reads back as
  "revocation pending" (`argilla_user_deleted_at IS NULL`), and a retry
  finishes it (FTF-R006-P2, certifier advisory 2 of FTF-R006-P1b).

Every real network outcome from `ArgillaClient` is surfaced through this
module's own `ArgillaIdentityError` subclasses or re-raised from
`packages.integrations.argilla.client`'s own `ArgillaClientError` family
unchanged (Law 17): a transient `ArgillaUnavailableError` is never
swallowed into "already done," and `ArgillaConflictError`/
`ArgillaNotFoundError` are read as the specific idempotent outcome each
call site expects (already a member / already removed), never as a
generic failure.

No API key, password or raw Argilla response body is ever logged, stored
outside OpenBao, or included in any exception message this module raises.
"""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from packages.integrations.argilla.client import (
    ArgillaClient,
    ArgillaConflictError,
    ArgillaNotFoundError,
    ArgillaRejectedError,
    ArgillaUser,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig, store_secret_ref
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.organization_workspace_schema import set_tenant_context
from app.auth.rbac_middleware import Role
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped, tenant_scoped_session

__all__ = [
    "ARGILLA_COMPONENT_KEY",
    "MEMBERSHIP_STATUSES",
    "DATASET_SOURCE_ROLES",
    "ArgillaIdentityError",
    "ReviewScopeRecord",
    "ReviewerIdentityRecord",
    "ReviewerIdentityRevokedError",
    "ensure_review_scope",
    "ensure_reviewer_identity",
    "revocation_pending",
    "revoke_reviewer_identity",
    "sync_workspace_membership",
    "workspace_name_for",
]

# Mirrors apps/api/app/datasets/dataset_source_connection_routes.py::DATASET_SOURCE_ROLES
# exactly (not imported from there, to avoid a dataset-feature module depending on a
# reviews-feature one for a frozenset three lines long; both read Section 45's same role
# list, so a future change to one is a visible same-class-sweep prompt for the other).
DATASET_SOURCE_ROLES: frozenset[Role] = frozenset(
    {Role.ML_ENGINEER, Role.WORKSPACE_ADMIN, Role.ORGANIZATION_ADMIN}
)

ARGILLA_COMPONENT_KEY = "argilla"
# `removal_pending` (migration 0042): the real Argilla-side removal was started and has not been
# confirmed. Never read as "removed"; `revoke_reviewer_identity` re-drives it.
MEMBERSHIP_STATUSES = ("active", "removal_pending", "revoked")
# Matches tests/integration/test_ftf_0202_secret_manager.py / test_ftf_0500's own convention:
# the single default `secret` KV v2 mount, namespaced by a path prefix -- never a new mount
# (which would need its own infra-side `bao secrets enable` step this module cannot perform).
_OPENBAO_MOUNT = "secret"
_OPENBAO_PATH_PREFIX = "argilla-reviewers"
_PASSWORD_BYTES = 32  # secrets.token_urlsafe(32) -> 43 chars, inside ArgillaClient's 8..100 bound.
# A real Argilla username conflict on create_user can only mean a concurrent caller is
# provisioning the exact same (organization, issuer, subject) identity -- the username is a
# deterministic hash of exactly that triple (_username_for), never reused across identities.
# The race is bounded: the winner commits its own DB row immediately after its own successful
# create_user call, so a short, bounded poll always converges.
_CONFLICT_POLL_ATTEMPTS = 20
_CONFLICT_POLL_DELAY_SECONDS = 0.05


class ArgillaIdentityError(Exception):
    """Base for every failure this store raises itself (never for a real
    `ArgillaClientError`, which always propagates as-is -- Law 17)."""


class ReviewerIdentityOrphanedError(ArgillaIdentityError):
    """Argilla holds a user under this identity's own username that the Factory cannot bind: not
    the role the Factory creates, or gone again after a second create conflicted. Not
    retryable: the caller answers a typed 409 naming the condition (FTF-LOOP2N-1-F4)."""


class ReviewerIdentityRevokedError(ArgillaIdentityError):
    """The (organization, issuer, subject) identity exists but is
    `revoked` -- refused for any further use, never silently reactivated."""


@dataclass(frozen=True)
class ReviewScopeRecord:
    id: uuid.UUID
    organization_id: uuid.UUID
    project_id: uuid.UUID
    component_binding_id: uuid.UUID
    argilla_workspace_id: str
    argilla_workspace_name: str


@dataclass(frozen=True)
class ReviewerIdentityRecord:
    id: uuid.UUID
    organization_id: uuid.UUID
    issuer: str
    subject: str
    argilla_user_id: str
    credential_secret_ref: str
    status: str
    # Set once the real Argilla user (and so its API key) is deleted; NULL on a revoked identity
    # means the revocation is still pending on the Argilla side (migration 0042).
    argilla_user_deleted_at: datetime | None = None


def workspace_name_for(organization_id: uuid.UUID, project_id: uuid.UUID) -> str:
    """Deterministic, collision-free, content-free Argilla workspace name:
    `sovra-` + sha256(org|project)[:24]. Matches `ArgillaClient`'s own
    `_WORKSPACE_NAME` identifier shape (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`)
    by construction -- a hex digest prefixed with a letter.

    Every real caller already validated both ids as real `uuid.UUID`
    values before reaching here (`tenant_scoped_session`'s own
    `TenantContextError` guard runs first in `ensure_review_scope`) -- the
    checks below are defense in depth, not the only guard, so this
    function never silently hashes a non-UUID into a deterministic-looking
    but meaningless name."""
    if not isinstance(organization_id, uuid.UUID) or not isinstance(project_id, uuid.UUID):
        raise TypeError("workspace_name_for requires real uuid.UUID values")
    digest = hashlib.sha256(f"{organization_id}|{project_id}".encode("ascii")).hexdigest()
    return f"sovra-{digest[:24]}"


def _username_for(organization_id: uuid.UUID, issuer: str, subject: str) -> str:
    """Deterministic, content-free Argilla username for one Sovra identity.
    Never the real issuer/subject text (which could be an email-shaped
    value) -- only a digest, matching `workspace_name_for`'s own rule."""
    if not isinstance(organization_id, uuid.UUID):
        raise TypeError("_username_for requires a real uuid.UUID organization_id")
    if not isinstance(issuer, str) or not issuer or not isinstance(subject, str) or not subject:
        raise TypeError("_username_for requires non-empty string issuer/subject")
    digest = hashlib.sha256(f"{organization_id}|{issuer}\x00{subject}".encode()).hexdigest()
    return f"sovra-{digest[:24]}"


def _scope_row(
    session: Session, organization_id: uuid.UUID, project_id: uuid.UUID
) -> ReviewScopeRecord | None:
    row = execute_tenant_scoped(
        session,
        organization_id,
        text(
            "SELECT id, component_binding_id, argilla_workspace_id, argilla_workspace_name "
            "FROM argilla_review_scopes WHERE organization_id = :org AND project_id = :project"
        ),
        {"org": organization_id, "project": project_id},
    ).first()
    if row is None:
        return None
    return ReviewScopeRecord(
        id=row[0],
        organization_id=organization_id,
        project_id=project_id,
        component_binding_id=row[1],
        argilla_workspace_id=row[2],
        argilla_workspace_name=row[3],
    )


def ensure_review_scope(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    component_binding_id: uuid.UUID,
    client: ArgillaClient,
) -> ReviewScopeRecord:
    """Idempotent: returns the existing scope for (organization, project),
    or provisions the real Argilla workspace and persists it. A concurrent
    create-race (two callers provisioning the same project at once) is
    resolved by one re-select on the table's own UNIQUE (organization_id,
    project_id) constraint, never by retrying the Argilla create -- the
    same discipline `ArgillaClient.ensure_workspace` already uses one
    layer down."""
    with tenant_scoped_session(session_factory, organization_id) as session:
        existing = _scope_row(session, organization_id, project_id)
        if existing is not None:
            return existing

    name = workspace_name_for(organization_id, project_id)
    workspace = client.ensure_workspace(name)

    with tenant_scoped_session(session_factory, organization_id) as session:
        try:
            row = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "INSERT INTO argilla_review_scopes "
                    "(organization_id, project_id, component_binding_id, argilla_workspace_id, "
                    "argilla_workspace_name) "
                    "VALUES (:org, :project, :binding, :workspace_id, :workspace_name) "
                    "RETURNING id"
                ),
                {
                    "org": organization_id,
                    "project": project_id,
                    "binding": component_binding_id,
                    "workspace_id": workspace.id,
                    "workspace_name": workspace.name,
                },
            ).first()
            session.flush()
        except IntegrityError:
            session.rollback()
            set_tenant_context(session, organization_id)
            existing = _scope_row(session, organization_id, project_id)
            if existing is None:
                raise  # pragma: no cover -- the row that caused the conflict must exist
            return existing
        assert row is not None
        return ReviewScopeRecord(
            id=row[0],
            organization_id=organization_id,
            project_id=project_id,
            component_binding_id=component_binding_id,
            argilla_workspace_id=workspace.id,
            argilla_workspace_name=workspace.name,
        )


def _identity_row(
    session: Session, organization_id: uuid.UUID, issuer: str, subject: str
) -> ReviewerIdentityRecord | None:
    row = execute_tenant_scoped(
        session,
        organization_id,
        text(
            "SELECT id, argilla_user_id, credential_secret_ref, status, argilla_user_deleted_at "
            "FROM argilla_reviewer_identities "
            "WHERE organization_id = :org AND issuer = :issuer AND subject = :subject"
        ),
        {"org": organization_id, "issuer": issuer, "subject": subject},
    ).first()
    if row is None:
        return None
    return ReviewerIdentityRecord(
        id=row[0],
        organization_id=organization_id,
        issuer=issuer,
        subject=subject,
        argilla_user_id=row[1],
        credential_secret_ref=row[2],
        status=row[3],
        argilla_user_deleted_at=row[4],
    )


def _require_active(identity: ReviewerIdentityRecord) -> ReviewerIdentityRecord:
    if identity.status == "revoked":
        raise ReviewerIdentityRevokedError(
            f"reviewer identity {identity.id} is revoked and may not be reused"
        )
    return identity


def ensure_reviewer_identity(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    issuer: str,
    subject: str,
    client: ArgillaClient,
    openbao_config: OpenBaoConfig,
) -> ReviewerIdentityRecord:
    """Idempotent: returns the existing identity for (organization, issuer,
    subject), or provisions a real Argilla `annotator` user and persists
    it. Raises `ReviewerIdentityRevokedError` for an existing but revoked
    identity -- never silently reactivates one (a revoked identity must be
    re-provisioned under a fresh decision, not resurrected by a caller
    that merely calls this function again)."""
    with tenant_scoped_session(session_factory, organization_id) as session:
        existing = _identity_row(session, organization_id, issuer, subject)
        if existing is not None:
            return _require_active(existing)

    username = _username_for(organization_id, issuer, subject)
    user = _create_or_adopt(session_factory, organization_id, issuer, subject, username, client)
    if isinstance(user, ReviewerIdentityRecord):
        return user
    credential_secret_ref = store_secret_ref(
        config=openbao_config,
        mount=_OPENBAO_MOUNT,
        path=f"{_OPENBAO_PATH_PREFIX}/{organization_id}/{user.id}",
        field="api_key",
        value=user.api_key,
    )

    with tenant_scoped_session(session_factory, organization_id) as session:
        try:
            row = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "INSERT INTO argilla_reviewer_identities "
                    "(organization_id, issuer, subject, argilla_user_id, credential_secret_ref) "
                    "VALUES (:org, :issuer, :subject, :argilla_user_id, :secret_ref) "
                    "RETURNING id, status"
                ),
                {
                    "org": organization_id,
                    "issuer": issuer,
                    "subject": subject,
                    "argilla_user_id": user.id,
                    "secret_ref": credential_secret_ref,
                },
            ).first()
            session.flush()
        except IntegrityError:
            session.rollback()
            set_tenant_context(session, organization_id)
            existing = _identity_row(session, organization_id, issuer, subject)
            if existing is None:
                raise  # pragma: no cover -- the row that caused the conflict must exist
            return _require_active(existing)
        assert row is not None
        return ReviewerIdentityRecord(
            id=row[0],
            organization_id=organization_id,
            issuer=issuer,
            subject=subject,
            argilla_user_id=user.id,
            credential_secret_ref=credential_secret_ref,
            status=row[1],
        )


def _create_or_adopt(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    issuer: str,
    subject: str,
    username: str,
    client: ArgillaClient,
) -> ArgillaUser | ReviewerIdentityRecord:
    """The Argilla user to bind to this identity: a new `annotator`, or -- when Argilla already
    holds the identity's own username -- the row a concurrent winner commits (a short poll), else
    that existing user ADOPTED (FTF-LOOP2N-1-F4). The username is a deterministic hash of exactly
    (organization, issuer, subject) and only the Factory creates such users, so the user found is
    this identity's: a concurrent winner still writing its key, or one a failed key write left
    without a row. Adoption writes the same key to the same OpenBao path and inserts the row; a
    winner that lands first is returned by the insert's conflict. A user that is not an
    `annotator`, or already belongs to a workspace (the Factory creates its users with none), is
    never adopted; one gone again is created once more; else `ReviewerIdentityOrphanedError`."""
    for _attempt in range(2):
        password = secrets.token_urlsafe(_PASSWORD_BYTES)
        try:
            return client.create_user(username=username, role="annotator", password=password)
        except ArgillaConflictError:
            pass
        finally:
            del password  # never keep the plaintext password alive past the create call.
        for attempt in range(_CONFLICT_POLL_ATTEMPTS):
            with tenant_scoped_session(session_factory, organization_id) as session:
                existing = _identity_row(session, organization_id, issuer, subject)
            if existing is not None:
                return _require_active(existing)
            if attempt + 1 < _CONFLICT_POLL_ATTEMPTS:
                time.sleep(_CONFLICT_POLL_DELAY_SECONDS)
        found = client.find_user(username)
        if found is None:
            continue  # gone between the conflict and the lookup: create it once more
        if found.role != "annotator":
            raise ReviewerIdentityOrphanedError(
                f"Argilla user {username!r} has role {found.role!r}, not the annotator the "
                "Factory creates; it is not adopted"
            )
        if client.workspaces_of(found):
            # The Factory creates its users with no workspace and adds memberships only after the
            # identity row exists: a member is someone else's user -- unless a winner bound it
            # and added its membership just now, which its row shows.
            with tenant_scoped_session(session_factory, organization_id) as session:
                existing = _identity_row(session, organization_id, issuer, subject)
            if existing is not None:
                return _require_active(existing)
            raise ReviewerIdentityOrphanedError(
                f"Argilla user {username!r} already belongs to a workspace; the Factory creates "
                "its users with none, so it is not adopted"
            )
        return found
    raise ReviewerIdentityOrphanedError(
        f"Argilla user {username!r} conflicts on create but cannot be found to adopt"
    )


def _membership_row(
    session: Session, organization_id: uuid.UUID, scope_id: uuid.UUID, identity_id: uuid.UUID
) -> tuple[uuid.UUID, str] | None:
    row = execute_tenant_scoped(
        session,
        organization_id,
        text(
            "SELECT id, status FROM argilla_workspace_members "
            "WHERE organization_id = :org AND scope_id = :scope AND identity_id = :identity"
        ),
        {"org": organization_id, "scope": scope_id, "identity": identity_id},
    ).first()
    return (row[0], row[1]) if row is not None else None


def _identity_is_active(
    session_factory: Callable[[], Session], organization_id: uuid.UUID, identity_id: uuid.UUID
) -> bool:
    """Fresh read (own transaction) of whether the identity is still 'active' right now."""
    with tenant_scoped_session(session_factory, organization_id) as session:
        row = execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT status FROM argilla_reviewer_identities "
                "WHERE id = :id AND organization_id = :org"
            ),
            {"id": identity_id, "org": organization_id},
        ).first()
    return row is not None and row[0] == "active"


def _require_current_scope(
    session: Session, organization_id: uuid.UUID, scope: ReviewScopeRecord
) -> None:
    """Refuses a `scope` argument that is not, right now, a real row of
    `argilla_review_scopes` owned by `organization_id` -- the same
    stale-or-foreign-reference discipline `sync_workspace_membership`
    already applies to its `identity` argument. Without this check the
    function would trust `scope.argilla_workspace_id` blindly and tell the
    real Argilla server to add a member to that workspace before any
    database check ever confirms the scope belongs to this organization at
    all -- the exact gap an org1 caller holding (or constructing) a
    `ReviewScopeRecord` for org2's project could use to gain real,
    external access to org2's review workspace."""
    found = execute_tenant_scoped(
        session,
        organization_id,
        text(
            "SELECT argilla_workspace_id FROM argilla_review_scopes "
            "WHERE organization_id = :org AND id = :id"
        ),
        {"org": organization_id, "id": scope.id},
    ).first()
    if found is None or found[0] != scope.argilla_workspace_id:
        raise ArgillaIdentityError(
            f"review scope {scope.id} no longer matches (organization, id) -- refusing to "
            "sync a workspace membership for a stale or foreign scope reference"
        )


def sync_workspace_membership(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    issuer: str,
    subject: str,
    role: Role | None,
    scope: ReviewScopeRecord,
    identity: ReviewerIdentityRecord,
    client: ArgillaClient,
) -> None:
    """Converges this identity's real Argilla workspace membership to
    exactly what `role` entitles: a member while `role` is in
    `DATASET_SOURCE_ROLES`, not a member the moment it is not (membership
    narrowed, revoked, or never granted). Call this again whenever the
    principal's own `DATASET_SOURCE_ROLES` membership changes -- there is
    no live trigger from `memberships` yet, so convergence is only as
    fresh as the caller's own re-sync cadence (disclosed UNWIRED gap, same
    class as every other P1-P3 slice of this task).

    `identity`'s own `status` field is never trusted as-is: a caller may
    be holding a reference captured before a concurrent
    `revoke_reviewer_identity` call, so this function re-reads the
    identity's *current* status from the database on every call, not the
    possibly-stale value on the object the caller passed in.

    `scope` is checked the same way: it must still name a real
    `argilla_review_scopes` row owned by `organization_id` whose
    `argilla_workspace_id` matches, checked before any real Argilla call
    -- a stale or foreign scope reference is refused up front, not trusted
    into telling the real server to add a member to whatever workspace id
    the caller happened to pass in."""
    entitled = role in DATASET_SOURCE_ROLES

    with tenant_scoped_session(session_factory, organization_id) as session:
        current = _identity_row(session, organization_id, issuer, subject)
        if current is None or current.id != identity.id:
            raise ArgillaIdentityError(
                f"reviewer identity {identity.id} no longer matches (organization, issuer, "
                "subject) -- refusing to sync a membership for a stale identity reference"
            )
        _require_active(current)
        _require_current_scope(session, organization_id, scope)
        membership = _membership_row(session, organization_id, scope.id, identity.id)

    if entitled:
        if membership is not None and membership[1] == "active":
            return
        try:
            client.add_workspace_user(scope.argilla_workspace_id, identity.argilla_user_id)
        except ArgillaConflictError:
            pass  # already a member on the real server -- idempotent outcome, not a failure.
        except ArgillaRejectedError:
            # A concurrent revoke already deleted the real user (argilla-server 2.8.0 answers the
            # add with HTTP 422 "User with id ... not found"): no access was gained. Report it as
            # the revocation it is; for a still-active identity the rejection propagates as-is.
            if not _identity_is_active(session_factory, organization_id, identity.id):
                raise ReviewerIdentityRevokedError(
                    f"reviewer identity {identity.id} was revoked while its workspace "
                    "membership was being synced"
                ) from None
            raise
        # A single atomic, conditional UPSERT, not a read-then-write: a concurrent
        # `revoke_reviewer_identity` call may have revoked this identity in the window since the
        # check above (the real Argilla call just made takes real wall-clock time). The INSERT and
        # the ON CONFLICT UPDATE both carry the SAME "identity is still active, right now" guard,
        # so the row can only ever be written 'active' if that is still true at write time --
        # never a stale "it was active when we checked." If the guard fails, `written` comes back
        # empty and the real add made above is undone below (Law 17/revoke race, never leaving a
        # revoked identity with real external access).
        with tenant_scoped_session(session_factory, organization_id) as session:
            written = execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "INSERT INTO argilla_workspace_members "
                    "(organization_id, scope_id, identity_id, status) "
                    "SELECT :org, :scope, :identity, 'active' "
                    "WHERE EXISTS (SELECT 1 FROM argilla_reviewer_identities "
                    "WHERE id = :identity AND organization_id = :org AND status = 'active') "
                    "ON CONFLICT (scope_id, identity_id) DO UPDATE "
                    "SET status = 'active', updated_at = now() "
                    "WHERE EXISTS (SELECT 1 FROM argilla_reviewer_identities "
                    "WHERE id = :identity AND organization_id = :org AND status = 'active') "
                    "RETURNING id"
                ),
                {"org": organization_id, "scope": scope.id, "identity": identity.id},
            ).first()
        # Second, post-commit liveness check (FTF-R006-P1b r3, REVOKE-SYNC-RACE): the guard inside
        # the UPSERT reads a snapshot that a concurrent revoke's not-yet-committed (or just-
        # committed) status write may not be part of, and that revoke's own membership read may
        # have missed this not-yet-committed row. Re-reading the identity AFTER our write is
        # durable closes the window: revoke marks the identity revoked FIRST, so any sync whose
        # write revoke could not see necessarily sees 'revoked' here and undoes its own add.
        if written is not None and not _identity_is_active(
            session_factory, organization_id, identity.id
        ):
            written = None
        if written is None:
            # UNDO (FTF-R006-P2, certifier advisory 1 of FTF-R006-P1b): the row is written
            # `removal_pending` BEFORE the real removal and becomes `revoked` only AFTER it
            # returned. The old order (mark `revoked`, then remove) left a `revoked` row next to a
            # real, live Argilla membership whenever an outage hit the removal, and a revoke retry
            # (which re-drives `active` rows) then had nothing to re-drive. Now an outage
            # propagates (Law 17) with the row `removal_pending`, which revoke re-drives.
            _set_membership_status(
                session_factory, organization_id, scope.id, identity.id, "removal_pending"
            )
            try:
                client.remove_workspace_user(scope.argilla_workspace_id, identity.argilla_user_id)
            except ArgillaNotFoundError:
                pass  # the real add above never landed (already raced away) -- fine either way.
            _set_membership_status(
                session_factory, organization_id, scope.id, identity.id, "revoked"
            )
            raise ReviewerIdentityRevokedError(
                f"reviewer identity {identity.id} was revoked while its workspace membership "
                "was being synced -- the real Argilla-side add has been undone"
            )
    else:
        if membership is None or membership[1] == "revoked":
            return
        # `active` or `removal_pending`: the real membership may exist, so remove it for real
        # and only then record `revoked`; an outage leaves the row as it was (Law 17).
        try:
            client.remove_workspace_user(scope.argilla_workspace_id, identity.argilla_user_id)
        except ArgillaNotFoundError:
            pass  # already not a member on the real server -- idempotent outcome.
        with tenant_scoped_session(session_factory, organization_id) as session:
            execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE argilla_workspace_members SET status = 'revoked', "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": membership[0]},
            )


def _set_membership_status(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    scope_id: uuid.UUID,
    identity_id: uuid.UUID,
    status: str,
) -> None:
    """Upserts the (scope, identity) membership row to `status` in its own committed
    transaction (so the state is durable before the next real Argilla call)."""
    if status not in MEMBERSHIP_STATUSES:
        raise ValueError("unknown membership status")
    with tenant_scoped_session(session_factory, organization_id) as session:
        execute_tenant_scoped(
            session,
            organization_id,
            text(
                "INSERT INTO argilla_workspace_members "
                "(organization_id, scope_id, identity_id, status) "
                "VALUES (:org, :scope, :identity, :status) "
                "ON CONFLICT (scope_id, identity_id) DO UPDATE "
                "SET status = EXCLUDED.status, updated_at = now()"
            ),
            {"org": organization_id, "scope": scope_id, "identity": identity_id, "status": status},
        )


def revocation_pending(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    identity_id: uuid.UUID,
) -> bool:
    """True while a revoked identity's Argilla-side revocation is unfinished: the real user (and
    so its API key) is not yet deleted, or a membership is still `active` / `removal_pending`.
    Law 17: an interrupted revoke stays visible as pending here until a retry completes it."""
    with tenant_scoped_session(session_factory, organization_id) as session:
        row = execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT i.status, i.argilla_user_deleted_at, EXISTS (SELECT 1 FROM "
                "argilla_workspace_members m WHERE m.organization_id = i.organization_id "
                "AND m.identity_id = i.id AND m.status IN ('active', 'removal_pending')) "
                "FROM argilla_reviewer_identities i WHERE i.organization_id = :org AND i.id = :id"
            ),
            {"org": organization_id, "id": identity_id},
        ).first()
    if row is None:
        raise ArgillaIdentityError(f"no reviewer identity {identity_id} in this organization")
    return row[0] == "revoked" and (row[1] is None or bool(row[2]))


def revoke_reviewer_identity(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    issuer: str,
    subject: str,
    client: ArgillaClient,
) -> None:
    """Final, explicit revoke: marks the identity `revoked` FIRST, then removes
    every `active` or `removal_pending` workspace membership it still holds on
    the real Argilla server, then deletes the real Argilla user so its API key
    stops working. Idempotent -- a completed revoke (no such membership left,
    `argilla_user_deleted_at` set) makes zero Argilla calls. An Argilla outage
    at any step propagates (Law 17) with the unfinished part still visible
    (`revocation_pending`), and a retry finishes the job."""
    with tenant_scoped_session(session_factory, organization_id) as session:
        identity = _identity_row(session, organization_id, issuer, subject)
        if identity is None:
            raise ArgillaIdentityError(f"no reviewer identity for organization {organization_id}")
        # REVOKE-FIRST (FTF-R006-P1b r3, REVOKE-SYNC-RACE): the identity is marked 'revoked'
        # BEFORE its memberships are read or removed. A concurrent `sync_workspace_membership`
        # therefore either (a) wrote its membership row before this commit -- the read below sees
        # it and removes it -- or (b) writes after it, where its own liveness guard and post-write
        # re-check see 'revoked' and undo the real add. The old order (read memberships, remove,
        # THEN mark revoked) left a window in which a sync passed the guard and the revoked
        # identity kept real workspace access. `AND status <> 'revoked'` keeps a second revoke
        # from re-stamping `revoked_at` or touching a row the terminal-state trigger would refuse.
        execute_tenant_scoped(
            session,
            organization_id,
            text(
                "UPDATE argilla_reviewer_identities SET status = 'revoked', revoked_at = :now, "
                "updated_at = :now WHERE id = :id AND status <> 'revoked'"
            ),
            {"id": identity.id, "now": datetime.now(UTC)},
        )
    with tenant_scoped_session(session_factory, organization_id) as session:
        memberships = execute_tenant_scoped(
            session,
            organization_id,
            text(
                "SELECT m.id, s.argilla_workspace_id FROM argilla_workspace_members m "
                "JOIN argilla_review_scopes s ON s.id = m.scope_id "
                "AND s.organization_id = m.organization_id "
                "WHERE m.organization_id = :org AND m.identity_id = :identity "
                "AND m.status IN ('active', 'removal_pending')"
            ),
            {"org": organization_id, "identity": identity.id},
        ).all()

    for membership_id, argilla_workspace_id in memberships:
        try:
            client.remove_workspace_user(argilla_workspace_id, identity.argilla_user_id)
        except ArgillaNotFoundError:
            pass
        with tenant_scoped_session(session_factory, organization_id) as session:
            execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE argilla_workspace_members SET status = 'revoked', "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": membership_id},
            )

    if identity.argilla_user_deleted_at is None:
        # Argilla v2.8.0 has no API-key rotation endpoint; deleting the user is what makes the key
        # stop working (FTF-R006-P2, certifier advisory 2 of FTF-R006-P1b). 404 = already deleted
        # by an earlier attempt whose stamp below never committed.
        try:
            client.delete_user(identity.argilla_user_id)
        except ArgillaNotFoundError:
            pass
        with tenant_scoped_session(session_factory, organization_id) as session:
            execute_tenant_scoped(
                session,
                organization_id,
                text(
                    "UPDATE argilla_reviewer_identities SET argilla_user_deleted_at = now() "
                    "WHERE id = :id AND organization_id = :org "
                    "AND argilla_user_deleted_at IS NULL"
                ),
                {"id": identity.id, "org": organization_id},
            )
