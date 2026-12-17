#!/usr/bin/env python3
"""FTF-1504 live harness (layer 3, part 1): the real app over a real socket,
two real tenants, real session cookies, and an observable-state digest.

This module is the *bootstrap* of the live matrix. It deliberately contains
no matrix cells and claims no coverage: `idor_suite.run_live_matrix` (not yet
written) is what turns it into evidence. Nothing here is a test double:

* the app is `app.main.create_app()` served by uvicorn;
* memberships are written with the production `grant_membership` (migrate
  role), and the session cookie is minted by the production
  `_issue_session_cookie` signer with the same signing key the app reads;
* the app reads Postgres through the restricted `sovra_app` role.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`;
otherwise exits 1 with BLOCKED_EXTERNAL (never skipped).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import uvicorn  # noqa: E402
from idor_suite import (  # noqa: E402
    ROUTE_REGISTRY,
    UNROUTABLE_UPSTREAM,
    CellVerdict,
    IdorSuiteError,
    Observed,
    StateSnapshot,
    assert_digest_covers,
    evaluate_cell,
    evaluate_positive_control,
    evaluate_refused_role,
    evidence_problems,
    unroutable_upstream_problems,
)
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

ISSUER = "https://idor-suite.invalid/"
SIGNING_KEY = "idor-suite-only-signing-key-not-a-real-secret"
TENANTS = ("alpha", "bravo")


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- the FTF-1504 live matrix needs a real "
            "Postgres (migration-owner connection). Not silently skipped.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def app_role_url(migration_url: str, app_password: str) -> str:
    from app.auth.organization_workspace_schema import APP_ROLE_NAME

    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def migrate(migration_url: str) -> None:
    env = dict(os.environ)
    env["SOVRA_DATABASE_URL"] = migration_url
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    if done.returncode != 0:
        raise IdorSuiteError(f"alembic upgrade head failed: {done.stderr[-800:]}")


#: The app object `serve_real_app` is serving (its guards are introspected for the role sets).
SERVED_APP: list[Any] = []

#: Outbound attempts observed during the run, by destination: every `guarded_fetch` /
#: `guarded_stream_fetch` (the one shared outbound guard of Section 65.4: GitHub, LiteLLM,
#: component bindings, artifact resolvers ...) by hostname, plus the LiteLLM discovery stand-in.
OUTBOUND: dict[str, int] = {}

#: Model names each LiteLLM connection's gateway lists, by the connection's secret_ref (filled by
#: `seed_model_catalog_entry`): the discovery stand-in answers per connection, so org B's model
#: name is genuinely absent from org A's catalog.
GATEWAY_CATALOG: dict[str, tuple[str, ...]] = {}
#: Every request the discovery stand-in received (destination and credential reference only).
GATEWAY_CALLS: list[dict[str, str]] = []
#: One fixed "checked at" for every stand-in answer: a per-call clock would make two otherwise
#: identical responses differ in a field the suite itself produced.
_STAND_IN_CHECKED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def install_outbound_counter() -> None:
    """Count every attempt that reaches the shared outbound guard (the call still runs and, with
    no route to `*.invalid` / the public internet here, fails like an outage). Idempotent."""
    import packages.security.outbound_guard as guard  # noqa: PLC0415

    if getattr(guard._prepare_pinned_connection, "_idor_counted", False):
        return
    original = guard._prepare_pinned_connection

    def counted(url: str, policy: Any, timeout: float) -> Any:
        host = urlsplit(url).hostname or "?"
        OUTBOUND[host] = OUTBOUND.get(host, 0) + 1
        return original(url, policy, timeout)

    counted._idor_counted = True  # type: ignore[attr-defined]
    guard._prepare_pinned_connection = counted


def discovery_stand_in(**kwargs: Any) -> Any:
    """The LiteLLM `/v1/models` answer through the routers' own `discovery_function` seam (the
    seam FTF-0308-P1's integration test uses): the connection's own catalog, counted as an
    outbound call to `litellm-gateway`."""
    from packages.litellm_client.v1_models_discovery import (  # noqa: PLC0415
        DiscoveredModel,
        DiscoveryState,
        ModelDiscoveryResult,
        ModelMetadataStatus,
    )

    OUTBOUND["litellm-gateway"] = OUTBOUND.get("litellm-gateway", 0) + 1
    GATEWAY_CALLS.append(
        {key: str(kwargs.get(key)) for key in ("base_url", "secret_ref", "secret_config")}
    )
    names = GATEWAY_CATALOG.get(str(kwargs.get("secret_ref")), ())
    status = next(iter(ModelMetadataStatus))
    return ModelDiscoveryResult(
        state=DiscoveryState.DISCOVERED,
        models=tuple(DiscoveredModel(id=name, metadata_status=status) for name in names),
        model_count=len(names),
        content_hash=hashlib.sha256("\n".join(names).encode()).hexdigest(),
        detail="idor-suite gateway stand-in",
        checked_at=_STAND_IN_CHECKED_AT,
    )


GITHUB_STAND_IN = "https://github-api.invalid"


def _with_discovery_stand_in(main_module: Any) -> list[tuple[Any, str, Any]]:
    """Route the two discovery-gated routers of the REAL create_app() through the stand-in."""
    import functools  # noqa: PLC0415

    return [
        (
            main_module,
            name,
            functools.partial(getattr(main_module, name), discovery_function=discovery_stand_in),
        )
        for name in ("build_model_capability_router", "build_model_catalog_mapping_router")
    ] + [
        # GitHub: the routers' own base-URL seam points at an unroutable host, so an own
        # positive control still makes its (counted) attempt through the outbound guard and
        # fails like an outage, and no run ever reaches the real api.github.com.
        (
            main_module,
            name,
            functools.partial(
                getattr(main_module, name), github_api_base_url_factory=lambda: GITHUB_STAND_IN
            ),
        )
        for name in (
            "build_github_repository_listing_router",
            "build_github_branch_ref_router",
            "build_github_source_snapshot_router",
        )
    ]


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@contextlib.contextmanager
def serve_real_app(app_url: str, extra_env: dict[str, str] | None = None) -> Iterator[str]:
    """The REAL `create_app()`, configured through the environment the way
    production configures it, on a real socket."""
    port = free_port()
    env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_OIDC_ISSUER": ISSUER,
        "SOVRA_OIDC_CLIENT_ID": "idor-suite",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "secret://oidc/client-secret",
        "SOVRA_OIDC_REDIRECT_URI": f"http://127.0.0.1:{port}/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": f"{ISSUER}authorization",
        "SOVRA_OIDC_TOKEN_ENDPOINT": f"{ISSUER}token",
        "SOVRA_OIDC_JWKS_URI": f"{ISSUER}jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "secret://session/signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "http://localhost:3000",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "idor-suite-client-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": SIGNING_KEY,
        "SOVRA_SESSION_TTL_SECONDS": "3600",
        # An OpenBao configuration on an unroutable host: routes that need a configured secret
        # manager reach their own row lookups (a read would fail like an outage, never succeed).
        "SOVRA_OPENBAO_ADDR": "https://openbao.invalid",
        "SOVRA_OPENBAO_TOKEN": "idor-suite-not-a-real-token",
        **(extra_env or {}),
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        import app.main as main_module

        install_outbound_counter()
        patches = _with_discovery_stand_in(main_module)
        saved_builders = [(m, n, getattr(m, n)) for m, n, _v in patches]
        for module, name, value in patches:
            setattr(module, name, value)
        try:
            app = main_module.create_app()
        finally:
            for module, name, value in saved_builders:
                setattr(module, name, value)
        SERVED_APP[:] = [app]
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.02)
        else:
            raise IdorSuiteError("the real app did not start")
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def session_cookie(subject: str) -> tuple[str, str]:
    """(cookie value, csrf token) from the production signer."""
    from app.auth.oidc_login import _issue_session_cookie

    token, csrf, _jti = _issue_session_cookie(
        SIGNING_KEY.encode(), subject=subject, issuer=ISSUER, email=None
    )
    return token, csrf


def send(
    base_url: str,
    method: str,
    path: str,
    *,
    subject: str | None = None,
    body: bytes | None = None,
    content_type: str = "application/json",
    headers: dict[str, str] | None = None,
) -> Observed:
    """One raw request; status, every header and the exact body bytes."""
    headers = dict(headers or {})
    if subject is not None:
        token, csrf = session_cookie(subject)
        headers["Cookie"] = f"sovra_session={token}"
        if method not in ("GET", "HEAD", "OPTIONS"):
            headers["X-CSRF-Token"] = csrf
            headers["Origin"] = "http://localhost:3000"
    if body is not None:
        headers["Content-Type"] = content_type
    parsed = urlsplit(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=15)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        return Observed(response.status, tuple(response.getheaders()), raw)
    finally:
        conn.close()


# -- Observable state -------------------------------------------------------


def enumerate_tables(owner: Engine) -> list[str]:
    with owner.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
                "ORDER BY table_name"
            )
        ).all()
    return [r[0] for r in rows]


def db_digest(owner: Engine, tables: list[str]) -> dict[str, str]:
    """Per-table digest of every row (migration-owner connection, so row
    level security cannot hide a write from the observer)."""
    digest: dict[str, str] = {}
    with owner.connect() as conn:
        for table in tables:
            rows = conn.execute(text(f'SELECT t::text FROM "{table}" t ORDER BY 1')).all()  # noqa: S608
            digest[table] = hashlib.sha256("\n".join(r[0] for r in rows).encode()).hexdigest()
    return digest


def snapshot(owner: Engine, tables: list[str], storage: Any = None) -> StateSnapshot:
    """`storage()` (when the run has object storage) digests the bucket: every object version,
    every in-progress multipart upload and its parts."""
    return StateSnapshot(
        db=db_digest(owner, tables),
        storage="" if storage is None else storage(),
        outbound=dict(OUTBOUND),
    )


# -- Tenants ----------------------------------------------------------------


def seed_tenants(owner: Engine) -> dict[str, dict[str, Any]]:
    """Two organisations, each with two workspaces and a project in each, and one
    organization-level member per role, created through the production
    `grant_membership` write path."""
    from app.auth.membership_store import grant_membership
    from app.auth.organization_workspace_schema import Organization, Workspace
    from app.projects.project_schema import Project  # noqa: PLC0415

    out: dict[str, dict[str, Any]] = {}
    with Session(owner) as session:
        for name in TENANTS:
            org = Organization(name=f"{name} org", slug=f"{name}-{uuid.uuid4().hex[:8]}")
            session.add(org)
            session.flush()
            ws = Workspace(organization_id=org.id, name=f"{name} ws", slug="main")
            session.add(ws)
            session.flush()
            project = Project(
                organization_id=org.id,
                workspace_id=ws.id,
                name=f"{name}-project",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            session.add(project)
            session.flush()
            ws2 = Workspace(organization_id=org.id, name=f"{name} ws two", slug="second")
            session.add(ws2)
            session.flush()
            project2 = Project(
                organization_id=org.id,
                workspace_id=ws2.id,
                name=f"{name}-project-two",
                project_type="generic_model_tuning",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            session.add(project2)
            session.flush()
            subjects: dict[str, str] = {}
            for role in (
                "organization_admin",
                "workspace_admin",
                "ml_engineer",
                "evaluator",
                "approver",
                "viewer",
            ):
                subjects[role] = (
                    f"user-{name}" if role == "organization_admin" else f"user-{name}-{role}"
                )
                grant_membership(
                    session,
                    organization_id=org.id,
                    issuer=ISSUER,
                    subject=subjects[role],
                    role=role,
                )
            subject = subjects["organization_admin"]
            out[name] = {
                "subjects": subjects,
                "organization_id": org.id,
                "workspace_id": ws.id,
                "project_id": project.id,
                "project2_id": project2.id,
                "subject": subject,
            }
        session.commit()
    return out


# -- Seeders ------------------------------------------------------------------
#
# One row per (tenant, kind), written as the migration owner with plain SQL
# (RLS cannot hide or refuse the seed). Every free-text field of a row seeded
# for tenant `bravo` carries `marker(...)`; a response to an `alpha` request
# containing it is a leak. Kinds without a seeder are reported by
# `unseeded_routes`, never skipped silently.

QUALITY_DETECTORS = (
    "record_schema",
    "tool_arguments",
    "tokenization",
    "exact_duplicate",
    "normalized_duplicate",
    "near_duplicate",
    "pii_secrets",
)
ORG_KINDS = ("trainable_artifact", "litellm_connection", "cost_profile", "component_binding")
PROJECT_KINDS = (
    "dataset_source_connection",
    "ingestion_source_connection",
    "dataset_source_ingestion",
    "upload_session",
    "dataset",
    "dataset_mapping",
    "dataset_quality_issue",
    "tool_definition",
    "model_version",
    "target_connection",
    "target_source_snapshot",
    "discovered_agent_candidate",
    "agent_manifest",
    "manifest_evidence",
    "evaluation_suite",
    "evaluation_case",
    "dataset_split_manifest",
    "model_import_job",
    "training_experiment",
    "training_run",
    "evaluation_run",
    "review_queue",
    "review_export",
    "review_item",
)


#: Every marker a seeder planted, by seed tag. The leak scan of a cell is GENERATED from this
#: (never a hand-kept word list): a new seeder's free text is scanned the moment it is written.
ISSUED_MARKERS: dict[str, set[str]] = {}


def marker(tenant: str, what: str) -> str:
    value = f"MARK-{tenant}-{what}-{uuid.uuid5(uuid.NAMESPACE_URL, tenant + what).hex[:10]}"
    ISSUED_MARKERS.setdefault(tenant, set()).add(value)
    return value


def marker_sha256(tenant: str, what: str) -> str:
    """A well-formed, deterministic sha256 hex digest per (tenant, what), for
    columns whose CHECK demands `^[0-9a-f]{64}$`; the digest itself is the
    leak marker (`marker_sha256` is scanned for in foreign responses)."""
    value = hashlib.sha256(marker(tenant, what).encode()).hexdigest()
    ISSUED_MARKERS.setdefault(tenant, set()).add(value)
    return value


def issued_markers(id_class: str) -> list[str]:
    """The markers a response to this class must never carry: org B's (every `bravo*` tag) for
    `foreign_org`, project P2's of the acting organization (`alpha-p2`) for `foreign_project`."""
    if id_class == "foreign_project":
        tags = [t for t in ISSUED_MARKERS if t == "alpha-p2"]
    else:
        tags = [t for t in ISSUED_MARKERS if t.startswith("bravo")]
    return sorted(m for t in tags for m in ISSUED_MARKERS[t])


def _insert(
    conn: Any, table: str, values: dict[str, Any], row_id: uuid.UUID | None = None
) -> uuid.UUID:
    row_id = row_id or uuid.uuid4()
    cols = {"id": row_id, **values}
    names = ", ".join(f'"{c}"' for c in cols)
    params = ", ".join(f":{c}" for c in cols)
    conn.execute(text(f'INSERT INTO "{table}" ({names}) VALUES ({params})'), cols)  # noqa: S608
    return row_id


def ensure_budget_policy(conn: Any, org: Any, project_id: Any) -> uuid.UUID:
    """The project's one budget policy (`uq_budget_policies_project_id`), created on first use
    and linked to the project; later callers (the experiment seeder, the extras) reuse it."""
    existing = conn.execute(
        text("SELECT id FROM budget_policies WHERE project_id = :p AND organization_id = :o"),
        {"p": project_id, "o": org},
    ).scalar()
    if existing is not None:
        return existing
    policy_id = _insert(
        conn,
        "budget_policies",
        {
            "organization_id": org,
            "project_id": project_id,
            "total_amount": 100,
            "currency": "USD",
            "scopes_json": "[]",
            "created_by": "seed",
        },
    )
    conn.execute(
        text("UPDATE projects SET budget_policy_id = :b WHERE id = :p AND organization_id = :o"),
        {"b": policy_id, "p": project_id, "o": org},
    )
    return policy_id


def seed_org_kind(conn: Any, kind: str, tenant: dict[str, Any], tag: str) -> uuid.UUID:
    org = tenant["organization_id"]
    if kind == "trainable_artifact":
        return _insert(
            conn,
            "trainable_artifacts",
            {
                "organization_id": org,
                "display_name": marker(tag, "artifact"),
                "source_type": "huggingface",
                "source_uri": f"hf://{marker(tag, 'uri')}",
                "model_family": "llama",
                "base_model_revision": "r1",
                "license_id": "apache-2.0",
            },
        )
    if kind == "litellm_connection":
        return _insert(
            conn,
            "litellm_connections",
            {
                "organization_id": org,
                "name": marker(tag, "gateway"),
                "base_url": "https://litellm.invalid",
                "secret_ref": marker(tag, "secretref"),
            },
        )
    if kind == "cost_profile":
        return _insert(
            conn,
            "cost_profiles",
            {
                "organization_id": org,
                "profile_type": "provider",
                "label": marker(tag, "cost"),
                "rate_unit": "per_hour",
                "rate_amount": 1,
                "currency": "USD",
                "source": "seed",
                "rate_recorded_at": datetime.now(UTC),
                "created_by": "seed",
            },
        )
    if kind == "component_binding":
        return _insert(
            conn,
            "component_bindings",
            {
                "organization_id": org,
                "component_key": "mlflow",
                "security_zone_scope": "org",
                "deployment_mode": "internal_service",
                "approved_endpoint": "https://mlflow.invalid",
                "network_policy_identity": marker(tag, "netpol"),
                "compatibility_lock_reference": "lock",
            },
        )
    raise IdorSuiteError(f"no organization-level seeder for kind {kind!r}")


def seed_ingestion_source_connection(
    conn: Any, tenant: dict[str, Any], project_id: Any, tag: str
) -> uuid.UUID:
    """A non-upload (`s3`) source connection granting `training`, created through the
    connection CRUD's own `create_dataset_source_connection`. It carries no credential and no
    connection config (nothing is written to a secret manager), so an ingestion create on it is
    refused by the service itself (`source_config_invalid`) before any source call."""
    from app.auth.organization_workspace_schema import set_tenant_context  # noqa: PLC0415
    from app.datasets import dataset_source_connection_crud as crud  # noqa: PLC0415
    from app.db.tenant_context import TenantContext  # noqa: PLC0415

    context = TenantContext(uuid.UUID(str(tenant["organization_id"])))
    with Session(bind=conn) as session:  # joins the seeding transaction, never commits it
        set_tenant_context(session, context.organization_id)
        try:
            row = crud.create_dataset_source_connection(
                session,
                context,
                project_id=uuid.UUID(str(project_id)),
                source_type="s3",
                display_name=marker(tag, "ingestsource"),
                allowed_purposes=["training"],
                security_classification="internal",
                credential=None,
                connection_config=None,
                secret_manager_config=None,
                actor=crud.ActorInfo(
                    SEED_ACTOR[0], SEED_ACTOR[1], request_id=marker(tag, "ingestsourcereq")
                ),
            )
            return row.id
        finally:
            set_tenant_context(session, None)


#: Who the ingestion seeds act as (an `UploadActor`, the store's own actor type).
SEED_ACTOR = ("system", "idor-suite-seed")


def seed_ingestion(
    conn: Any, tenant: dict[str, Any], project_id: Any, connection_id: Any, tag: str
) -> uuid.UUID:
    """A FAILED (final) ingestion of this project's own source connection, built ONLY through
    the store's own public API on the seeding transaction -- `create_ingestion` (which writes
    the real `watermark_json` shape), then `claim_step` + `record_outcome(transient=False)`,
    exactly the path a step that hits a final source error takes -- never a hand-copied row,
    so the seed cannot drift from what the store writes (certifier RETURN B1a: a literal
    `watermark_json = {}` made every own read 500). Read and run then answer 200 from the row
    alone, with no source or storage call."""
    from app.auth.organization_workspace_schema import set_tenant_context  # noqa: PLC0415
    from app.datasets import dataset_source_ingestion_store as store  # noqa: PLC0415
    from app.datasets.dataset_upload_store import UploadActor  # noqa: PLC0415
    from app.db.tenant_context import TenantContext  # noqa: PLC0415

    context = TenantContext(uuid.UUID(str(tenant["organization_id"])))
    project_id, connection_id = uuid.UUID(str(project_id)), uuid.UUID(str(connection_id))
    actor = UploadActor(SEED_ACTOR[0], SEED_ACTOR[1], request_id=marker(tag, "ingestreqid"))
    now = datetime.now(UTC)
    with Session(bind=conn) as session:  # joins the seeding transaction, never commits it
        set_tenant_context(session, context.organization_id)
        try:
            row = store.create_ingestion(
                session,
                context,
                project_id=project_id,
                connection_id=connection_id,
                purpose="training",
                dataset_name=marker(tag, "ingestname"),
                idempotency_key=marker(tag, "ingestkey"),
                request_sha256=marker_sha256(tag, "ingestreq"),
                snapshot=store.SnapshotRecord(
                    document={"objects": []},
                    sha256=marker_sha256(tag, "ingestsnap"),
                    object_count=1,
                    source_bytes=10,
                    captured_at=now,
                    content_type="application/jsonl",
                    encoding="utf-8",
                    initial_position=None,
                ),
                part_size_bytes=5242880,
                now=now,
                actor=actor,
            )
            ids = (project_id, connection_id, row.id)
            claimed, token = store.claim_step(
                session,
                context,
                project_id=project_id,
                connection_id=connection_id,
                ingestion_id=row.id,
                include_held_out=False,
                now=now,
                actor=actor,
            )
            if token is None:
                raise IdorSuiteError(f"seeded ingestion is not runnable: {claimed.status}")
            store.record_outcome(
                session,
                context,
                row_ids=ids,
                token=token,
                code="source_empty",
                transient=False,
                now=now,
                actor=actor,
            )
            return row.id
        finally:
            set_tenant_context(session, None)


def legacy_seed_ingestion(
    conn: Any, tenant: dict[str, Any], project_id: Any, connection_id: Any, tag: str
) -> uuid.UUID:
    """FAULT FIXTURE ONLY (`legacy-ingestion-watermark`): the pre-F3 hand-copied ingestion row,
    kept verbatim in shape (`watermark_json = {}`), so the run shows that seed turning every own
    ingestion cell RED. Never used by the clean run."""
    now = datetime.now(UTC)
    return _insert(
        conn,
        "dataset_source_ingestions",
        {
            "organization_id": tenant["organization_id"],
            "project_id": project_id,
            "dataset_source_connection_id": connection_id,
            "source_type": "s3",
            "purpose": "training",
            "dataset_name": marker(tag, "ingestname"),
            "idempotency_key": marker(tag, "ingestkey"),
            "request_sha256": marker_sha256(tag, "ingestreq"),
            "snapshot_json": "{}",
            "snapshot_sha256": marker_sha256(tag, "ingestsnap"),
            "snapshot_object_count": 1,
            "snapshot_source_bytes": 10,
            "captured_at": now,
            "extract_content_type": "application/jsonl",
            "extract_encoding": "utf-8",
            "part_size_bytes": 5242880,
            "extract_session_id": uuid.uuid4(),
            "watermark_json": "{}",
            "status": "failed",
            "failure_code": "source_empty",
            "created_by": marker(tag, "ingestby"),
            "created_at": now,
            "expires_at": now + timedelta(hours=1),
            "updated_at": now,
        },
    )


def seed_project_kind(
    conn: Any,
    kind: str,
    tenant: dict[str, Any],
    project_id: Any,
    tag: str,
    deps: dict[str, Any] | None = None,
) -> uuid.UUID | str:
    """`deps` holds the ids already seeded for THIS project (kinds are seeded
    in `PROJECT_KINDS` order), so a child row always hangs off its own
    project's parent, never the other project's."""
    org = tenant["organization_id"]
    deps = deps or {}
    if kind == "dataset_source_connection":
        return _insert(
            conn,
            "dataset_source_connections",
            {
                "organization_id": org,
                "project_id": project_id,
                "source_type": "upload",
                "display_name": marker(tag, "source"),
                "allowed_purposes_json": '["training"]',
                "security_classification": "internal",
                "created_by": "seed",
            },
        )
    if kind == "dataset_source_ingestion":
        return seed_ingestion(conn, tenant, project_id, deps["ingestion_source_connection"], tag)
    if kind == "ingestion_source_connection":
        return seed_ingestion_source_connection(conn, tenant, project_id, tag)
    if kind == "upload_session":
        session_id = uuid.uuid4()
        now = datetime.now(UTC)
        digest = marker_sha256(tag, "dataset")
        _insert(
            conn,
            "dataset_upload_sessions",
            {
                "organization_id": org,
                "project_id": project_id,
                "dataset_source_connection_id": deps["dataset_source_connection"],
                "purpose": "training",
                "object_key": f"tenants/{org}/projects/{project_id}/uploads/{session_id}/source",
                "declared_size_bytes": 10,
                "max_bytes": 100,
                "declared_sha256": digest,
                "declared_content_type": "text/plain",
                "expires_at": now + timedelta(hours=1),
                "created_by": "seed",
            },
            row_id=session_id,
        )
        # The insert guard only admits `open` sessions; verification is an UPDATE.
        conn.execute(
            text(
                "UPDATE dataset_upload_sessions SET status = 'verified', "
                "verified_size_bytes = 10, verified_sha256 = :sha, "
                "verified_content_type = 'text/plain', finalized_at = :now "
                "WHERE id = :id AND organization_id = :org"
            ),
            {"sha": digest, "now": now, "id": session_id, "org": org},
        )
        return session_id
    if kind == "dataset":
        return _insert(
            conn,
            "datasets",
            {
                "organization_id": org,
                "project_id": project_id,
                "name": marker(tag, "dataset"),
                "version": 1,
                "purpose": "training",
                "upload_session_id": deps["upload_session"],
                "verified_sha256": marker_sha256(tag, "dataset"),
                "verified_size_bytes": 10,
                "created_by": "seed",
            },
        )
    if kind == "dataset_mapping":
        return _insert(
            conn,
            "dataset_mappings",
            {
                "organization_id": org,
                "project_id": project_id,
                "dataset_id": deps["dataset"],
                "dataset_name": marker(tag, "dataset"),
                "dataset_purpose": "training",
                "dataset_version": 1,
                "dataset_sha256": marker_sha256(tag, "dataset"),
                "dataset_source_connection_id": deps["dataset_source_connection"],
                "mapping_version": 1,
                "mapping_document": "{}",
                "mapping_sha256": marker_sha256(tag, "mapsha"),
                "importer": "jsonl",
                "importer_version": "v1",
                "transform_version": "v1",
                "tool_definitions_sha256": marker_sha256(tag, "toolsha"),
                "preview_sha256": marker_sha256(tag, "previewsha"),
                "preview_counts": '{"seen": 1, "accepted": 1, "rejected": 0}',
                "allowed_purposes_snapshot": ["training"],
                "created_by": "seed",
            },
        )
    if kind == "dataset_quality_issue":
        dataset_sha = marker_sha256(tag, "dataset")
        report_id = _insert(
            conn,
            "dataset_quality_reports",
            {
                "organization_id": org,
                "project_id": project_id,
                "dataset_id": deps["dataset"],
                "dataset_name": marker(tag, "dataset"),
                "dataset_purpose": "training",
                "dataset_version": 1,
                "dataset_sha256": dataset_sha,
                "report_seq": 1,
                "report_sha256": marker_sha256(tag, "reportsha"),
                "detector_versions": json.dumps(dict.fromkeys(QUALITY_DETECTORS, "v1")),
                "detectors_reported": ["record_schema"],
                "issue_count": 1,
                "blocking_count": 0,
                "warning_count": 1,
                "created_by": "seed",
            },
        )
        deps["dataset_quality_report"] = report_id  # the resolve-issue body names it
        issue_hex = marker_sha256(tag, "issue")
        evidence = hashlib.sha256(f"{issue_hex}:{dataset_sha}".encode()).hexdigest()
        deps["dataset_quality_issue_evidence"] = evidence
        _insert(
            conn,
            "dataset_quality_issues",
            {
                "organization_id": org,
                "report_id": report_id,
                "dataset_sha256": dataset_sha,
                "issue_id": issue_hex,
                "detector": "record_schema",
                "category": "record_schema",
                "severity": "warning",
                "reason_code": "bad_field",
                "message_sha256": marker_sha256(tag, "messagesha"),
                "batch_positions": [],
                "record_indices": [],
                "is_detector_failure": False,
                "has_positions": False,
                "evidence_sha256": evidence,
            },
        )
        return issue_hex  # the route slot is the hex issue id
    if kind == "tool_definition":
        return _insert(
            conn,
            "tool_definitions",
            {
                "organization_id": org,
                "project_id": project_id,
                "name": marker(tag, "tool"),
                "input_schema_json": "{}",
                "output_schema_json": "{}",
                "side_effect_class": "read_only",
                "schema_hash": marker(tag, "hash"),
                "created_by": "seed",
            },
        )
    if kind == "model_version":
        return _insert(
            conn,
            "model_versions",
            {
                "organization_id": org,
                "project_id": project_id,
                "version_number": 1,
                "import_kind": "endpoint",
                "origin": "external_endpoint",
                "external_provider_model_ref": marker(tag, "modelref"),
                "endpoint_reference": f"https://{marker(tag, 'endpoint')}.invalid",
                "created_by": "seed",
            },
        )
    if kind == "target_connection":
        return _insert(
            conn,
            "target_application_connections",
            {
                "organization_id": org,
                "project_id": project_id,
                "connector_type": "github",
                "display_name": marker(tag, "target"),
                "repository_identity": marker(tag, "repo"),
                "created_by": "seed",
            },
        )
    if kind == "target_source_snapshot":
        return _insert(
            conn,
            "target_source_snapshots",
            {
                "organization_id": org,
                "target_application_connection_id": deps["target_connection"],
                "commit_sha": marker(tag, "commit"),
                "tree_hash": marker(tag, "tree"),
                "capture_method": "github_resolved_commit",
            },
        )
    if kind == "discovered_agent_candidate":
        return _insert(
            conn,
            "discovered_agent_candidates",
            {
                "organization_id": org,
                "target_source_snapshot_id": deps["target_source_snapshot"],
                "candidate_key": marker(tag, "candkey"),
                "display_name": marker(tag, "candidate"),
                "confidence_score": 0.5,
            },
        )
    if kind == "agent_manifest":
        # A second, LOCKED version: an evaluation suite binds only to a locked manifest, so the
        # suite-create reviewer slot is resolved (and exercised) against it.
        deps["agent_manifest_locked"] = _insert(
            conn,
            "agent_manifests",
            {
                "organization_id": org,
                "project_id": project_id,
                "target_source_snapshot_id": deps["target_source_snapshot"],
                "version": 2,
                "status": "locked",
                "manifest_sha256": marker_sha256(tag, "manifestsha"),
                "approved_by": marker(tag, "approver"),
                "approved_at": datetime.now(UTC),
                "created_by": "seed",
            },
        )
        return _insert(
            conn,
            "agent_manifests",
            {
                "organization_id": org,
                "project_id": project_id,
                "target_source_snapshot_id": deps["target_source_snapshot"],
                "version": 1,
                "created_by": "seed",
            },
        )
    if kind == "manifest_evidence":
        return _insert(
            conn,
            "manifest_evidence",
            {
                "organization_id": org,
                "agent_manifest_id": deps["agent_manifest"],
                "field_path": marker(tag, "fieldpath"),
                "evidence_type": "user_input",
                "evidence_json": "{}",
            },
        )
    if kind == "evaluation_suite":
        return _insert(
            conn,
            "evaluation_suites",
            {
                "organization_id": org,
                "project_id": project_id,
                "agent_manifest_id": deps["agent_manifest"],
                "version": 1,
                "purpose": "development",
                "name": marker(tag, "suite"),
                "grading_logic_version": 1,
                "created_by": "seed",
            },
        )
    if kind == "evaluation_case":
        return _insert(
            conn,
            "evaluation_cases",
            {
                "organization_id": org,
                "project_id": project_id,
                "suite_id": deps["evaluation_suite"],
                "case_key": marker(tag, "casekey"),
                "category": "general",
                "severity": "low",
                "language": "en",
                "group_key": marker(tag, "group"),
                "input_json": "{}",
                "expected_json": '{"answer": "ok"}',
                "grader_type": "exact_match",
                "created_by": "seed",
            },
        )
    if kind == "dataset_split_manifest":
        return _insert(
            conn,
            "dataset_split_manifests",
            {
                "organization_id": org,
                "project_id": project_id,
                "name": marker(tag, "split"),
                "version": 1,
                "strategy": "sha256_group_hash_v1",
                "seed": "1",
                "ratios": [70, 10, 10, 10],
                "normalization_version": "v1",
                "split_manifest_sha256": marker_sha256(tag, "splitsha"),
                "proposal_sha256": marker_sha256(tag, "proposal"),
                "leakage_report": "{}",
                "leakage_report_sha256": marker_sha256(tag, "leaksha"),
                "leakage_status": "clear",
                "created_by": "seed",
            },
        )
    if kind == "model_import_job":
        return _insert(
            conn,
            "model_import_jobs",
            {
                "organization_id": org,
                "project_id": project_id,
                "requested_origin": "imported_weights",
                "state": "queued",
                "created_by": marker(tag, "importjob"),
            },
        )
    if kind == "training_experiment":
        # The insert guard (0040) demands a LOCKED manifest of this project, a READY artifact
        # with an accepted licence and the project's own budget policy; each is seeded here
        # for this experiment alone so the other kinds' rows stay as the matrix expects them.
        manifest_id = uuid.uuid4()
        frozen = marker_sha256(tag, "frozen")
        _insert(
            conn,
            "dataset_split_manifests",
            {
                "organization_id": org,
                "project_id": project_id,
                "name": marker(tag, "split-locked"),
                "version": 1,
                "strategy": "sha256_group_hash_v1",
                "seed": "1",
                "ratios": [70, 10, 10, 10],
                "normalization_version": "v1",
                "split_manifest_sha256": marker_sha256(tag, "lsplitsha"),
                "proposal_sha256": marker_sha256(tag, "lproposal"),
                "leakage_report": "{}",
                "leakage_report_sha256": marker_sha256(tag, "lleaksha"),
                "leakage_status": "clear",
                "created_by": "seed",
            },
            manifest_id,
        )
        # A manifest is inserted as proposed (guard trigger), given its source, four roles
        # and one assignment per role, and only then locked by one UPDATE (the 0030 guard).
        dataset_id = deps["dataset"]
        report_id = conn.execute(
            text("SELECT id FROM dataset_quality_reports WHERE dataset_id = :d"),
            {"d": dataset_id},
        ).scalar_one()
        purposes = ["training", "validation", "candidate_development", "held_out_evaluation"]
        _insert(
            conn,
            "dataset_split_manifest_sources",
            {
                "organization_id": org,
                "manifest_id": manifest_id,
                "project_id": project_id,
                "dataset_id": dataset_id,
                "dataset_name": marker(tag, "dataset"),
                "dataset_purpose": "training",
                "dataset_version": 1,
                "dataset_sha256": marker_sha256(tag, "dataset"),
                "dataset_source_connection_id": deps["dataset_source_connection"],
                "allowed_purposes_snapshot": purposes,
                "quality_report_id": report_id,
                "quality_report_sha256": marker_sha256(tag, "reportsha"),
                "excluded_positions_sha256": marker_sha256(tag, "excluded"),
            },
        )
        for position, (role, purpose) in enumerate(
            zip(
                ("train", "validation", "development_eval", "final_qualification"),
                purposes,
                strict=True,
            )
        ):
            _insert(
                conn,
                "dataset_split_manifest_roles",
                {
                    "organization_id": org,
                    "manifest_id": manifest_id,
                    "role": role,
                    "purpose": purpose,
                    "record_count": 1,
                    "group_count": 1,
                    "role_sha256": marker_sha256(tag, f"role-{role}"),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO dataset_split_assignments (organization_id, manifest_id, "
                    "record_id, source_dataset_id, batch_position, role, group_id, "
                    "record_sha256, normalized_sha256) VALUES (:o, :m, :r, :d, :p, :role, "
                    ":g, :rs, :ns)"
                ),
                {
                    "o": org,
                    "m": manifest_id,
                    "r": f"{dataset_id}:{position}",
                    "d": dataset_id,
                    "p": position,
                    "role": role,
                    "g": marker(tag, f"group-{role}"),
                    "rs": marker_sha256(tag, f"rec-{role}"),
                    "ns": marker_sha256(tag, f"norm-{role}"),
                },
            )
        conn.execute(
            text(
                "UPDATE dataset_split_manifests SET status = 'locked', locked_at = now(), "
                "approved_by = 'seed', frozen_manifest_sha256 = :frozen, "
                "reviewed_leakage_report_sha256 = :reviewed WHERE id = :id"
            ),
            {"frozen": frozen, "reviewed": marker_sha256(tag, "lleaksha"), "id": manifest_id},
        )
        artifact_id = _insert(
            conn,
            "trainable_artifacts",
            {
                "organization_id": org,
                "display_name": marker(tag, "exp-artifact"),
                "source_type": "huggingface",
                "source_uri": f"hf://{marker(tag, 'exp-uri')}",
                "model_family": "llama",
                "base_model_revision": "r1",
                "license_id": "apache-2.0",
                "license_accepted_by": "seed",
                "license_accepted_at": datetime.now(UTC),
                "status": "ready",
            },
        )
        policy_id = ensure_budget_policy(conn, org, project_id)
        # A REAL resolved config document: FTF-0703's own AUTO-resolution fixture (the FTF-0702
        # engine over typed inputs), serialised exactly as the store does, with its own hash --
        # every read re-verifies the hash and the estimate reads the resolved fields.
        sys.path.insert(0, str(ROOT / "tests" / "tasks"))
        import test_ftf_0703 as t0703  # noqa: PLC0415

        from app.training.training_experiment_store import (  # noqa: PLC0415
            canonical_config_json,
        )

        # The fixture's split manifest id is a module constant of the FTF-0703/0806 fixtures;
        # resolving with it set to this project's locked manifest keeps the document consistent
        # with the row (ck_training_experiments_config_consistency).
        saved_man = (t0703.MAN, t0703.t806.MAN)
        t0703.MAN = t0703.t806.MAN = str(manifest_id)
        try:
            resolved = t0703.auto_config()
        finally:
            t0703.MAN, t0703.t806.MAN = saved_man
        config = json.loads(canonical_config_json(resolved.doc))
        return _insert(
            conn,
            "training_experiments",
            {
                "organization_id": org,
                "project_id": project_id,
                "name": marker(tag, "experiment"),
                "version": 1,
                "method": config["method"],
                "config_schema_version": config["schema_version"],
                "config_json": json.dumps(config),
                "config_sha256": resolved.config_sha256,
                "trainable_artifact_id": artifact_id,
                "split_manifest_id": manifest_id,
                "frozen_manifest_sha256": frozen,
                "budget_policy_id": policy_id,
                "max_cost": 10,
                "currency": "USD",
                "security_profile": "standard",
                "requested_by": marker(tag, "expby"),
                "request_id": marker(tag, "expreq"),
                "idempotency_key": marker(tag, "expidem"),
                "request_sha256": marker_sha256(tag, "expreqsha"),
            },
        )
    if kind == "training_run":
        # A training run is keyed by its job id (FTF-0711-P3: the job is the run until a
        # training_runs table exists). The run exists for its organization and project once a
        # lease's heartbeat binds that job: an ACTIVE byoc lease of this tenant and one beat of
        # its worker, inside the lease's first-beat window (the heartbeat guard's own rules).
        job_id = uuid.uuid4()
        holder = marker(tag, "run-holder")
        lease_id = _insert(
            conn,
            "compute_device_leases",
            {
                "organization_id": org,
                "provider": "byoc_kubernetes",
                "holder_ref": holder,
                "resource_id": marker(tag, "run-resource"),
                "state": "active",
                "created_by": "seed",
            },
        )
        epoch = conn.execute(
            text("SELECT fencing_epoch FROM compute_device_leases WHERE id = :i"), {"i": lease_id}
        ).scalar_one()
        now = datetime.now(UTC)
        conn.execute(
            text(
                "INSERT INTO compute_lease_heartbeats (lease_id, organization_id, project_id, "
                "job_id, provider, holder_ref, fencing_epoch, worker_id, seq, last_state, "
                "sent_at, valid_until, interval_seconds, expiry_seconds, beat_sha256) VALUES "
                "(:l, :o, :p, :j, 'byoc_kubernetes', :h, :e, :w, 1, 'running', :s, :v, 30, 90, :b)"
            ),
            {
                "l": lease_id,
                "o": org,
                "p": project_id,
                "j": job_id,
                "h": holder,
                "e": epoch,
                "w": marker(tag, "run-worker"),
                "s": now,
                "v": now + timedelta(seconds=60),
                "b": marker_sha256(tag, "run-beat"),
            },
        )
        return job_id
    if kind == "evaluation_run":
        from app.evaluation.evaluation_run_store import (
            EvaluationCaseResult,
            EvaluationRun,
            canonical_sha256,
            result_document,
        )

        run_id = uuid.uuid4()
        run_values: dict[str, Any] = {
            "organization_id": org,
            "project_id": project_id,
            "suite_id": deps["evaluation_suite"],
            "model_version_id": deps["model_version"],
            "purpose": "development",
            "status": "completed",
            "suite_sha256": marker_sha256(tag, "runsuite"),
            "log_sha256": marker_sha256(tag, "runlog"),
            "bridge_run_id": marker(tag, "bridge"),
            "total_cases": 1,
            "passed_cases": 1,
            "failed_cases": 0,
            "critical_failures": 0,
            "task_denominator": 1,
            "independent_group_count": 1,
            "compatibility_tuple": {},
            "blocking_codes": [],
            "created_by": marker(tag, "runby"),
        }
        case_values: dict[str, Any] = {
            "organization_id": org,
            "project_id": project_id,
            "evaluation_run_id": run_id,
            "case_id": deps["evaluation_case"],
            "status": "pass",
            "score": 1,
            "failure_reason": None,
        }
        # `result_sha256` is the hash the store recomputes on every read, so the seeded row is
        # served (200) and an unverifiable row would hide the isolation under a 500.
        run_values["result_sha256"] = canonical_sha256(
            result_document(
                EvaluationRun(id=run_id, **run_values), [EvaluationCaseResult(**case_values)]
            )
        )
        _insert(
            conn,
            "evaluation_runs",
            {**run_values, "compatibility_tuple": "{}", "blocking_codes": "[]"},
            run_id,
        )
        _insert(conn, "evaluation_case_results", case_values)
        return run_id
    if kind == "review_queue":
        binding = conn.execute(
            text(
                "SELECT id FROM component_bindings WHERE organization_id = :o ORDER BY id LIMIT 1"
            ),
            {"o": org},
        ).scalar()
        scope_id = conn.execute(
            text(
                "SELECT id FROM argilla_review_scopes "
                "WHERE organization_id = :o AND project_id = :p"
            ),
            {"o": org, "p": project_id},
        ).scalar()
        if scope_id is None:
            scope_id = _insert(
                conn,
                "argilla_review_scopes",
                {
                    "organization_id": org,
                    "project_id": project_id,
                    "component_binding_id": binding,
                    "argilla_workspace_id": str(uuid.uuid4()),
                    "argilla_workspace_name": marker(tag, "rvscope")[:64],
                },
            )
        return _insert(
            conn,
            "review_queues",
            {
                "organization_id": org,
                "project_id": project_id,
                "dataset_id": deps["dataset"],
                "dataset_name": marker(tag, "dataset"),
                "dataset_purpose": "training",
                "dataset_version": 1,
                "dataset_sha256": marker_sha256(tag, "dataset"),
                "scope_id": scope_id,
                "argilla_dataset_name": "sovra-rq-" + uuid.uuid4().hex[:24],
                "quality_report_id": uuid.uuid4(),
                "quality_report_sha256": marker_sha256(tag, "rqreport"),
                "excluded_positions_sha256": marker_sha256(tag, "rqexcluded"),
                "queue_snapshot_sha256": marker_sha256(tag, "rqsnapshot"),
                "record_count": 1,
                "schema_version": "1",
                "created_by": marker(tag, "rqby"),
            },
        )
    if kind == "review_export":
        # A `failed` export: final (0046 trigger), served by GET without any Argilla call.
        return _insert(
            conn,
            "review_exports",
            {
                "organization_id": org,
                "project_id": project_id,
                "queue_id": deps["review_queue"],
                "idempotency_key": marker(tag, "rxkey"),
                "target_purpose": "training",
                "target_dataset_name": marker(tag, "rxname"),
                "export_mapping_sha256": marker_sha256(tag, "rxmapping"),
                "status": "failed",
                "failure_code": "argilla_unavailable",
                "created_by": marker(tag, "rxby"),
            },
        )
    if kind == "review_item":
        # The queue's one item, named by its Factory record id (`{dataset_id}:{position}`, the
        # value POST .../responses takes), plus a SIBLING queue of the same project (its own
        # upload session, dataset and item): its record id is the `foreign_parent` class.
        sibling_tag = tag + "-sib"
        sibling: dict[str, Any] = dict(deps)
        for dep in ("upload_session", "dataset", "review_queue"):
            sibling[dep] = seed_project_kind(conn, dep, tenant, project_id, sibling_tag, sibling)
        for queue_key, item_tag, into in (
            ("review_queue", tag, deps),
            ("review_queue", sibling_tag, sibling),
        ):
            record_id = f"{into['dataset']}:0"
            _insert(
                conn,
                "review_items",
                {
                    "organization_id": org,
                    "queue_id": into[queue_key],
                    "record_id": record_id,
                    "batch_position": 0,
                    "group_id": marker_sha256(item_tag, "rigroup"),
                    "record_sha256": marker_sha256(item_tag, "rirecord"),
                    "fields_sha256": marker_sha256(item_tag, "rifields"),
                },
            )
        deps["review_item_sibling"] = f"{sibling['dataset']}:0"
        return f"{deps['dataset']}:0"
    raise IdorSuiteError(f"no project-level seeder for kind {kind!r}")


def seed_project_extras(
    conn: Any, tenant: dict[str, Any], project_id: Any, tag: str, ids: dict[str, Any]
) -> None:
    """Rows that make singleton/list project routes non-vacuous: without them
    an own project answers the same as a missing one (empty list / 404), so a
    positive control could not tell a working route from a missing project."""
    org = tenant["organization_id"]
    ensure_budget_policy(conn, org, project_id)
    _insert(
        conn,
        "model_import_jobs",
        {
            "organization_id": org,
            "project_id": project_id,
            "requested_origin": "external_endpoint",
            "external_provider_model_ref": marker(tag, "jobref"),
            "litellm_connection_id": ids["litellm_connection"],
            "created_by": "seed",
        },
    )


def seed_model_catalog_entry(
    conn: Any, tenant: dict[str, Any], ids: dict[str, Any], tag: str
) -> str:
    """One catalog entry (a public model name under the tenant's own LiteLLM connection, mapped
    to its own artifact) and its mapping change. The model NAME is the path slot: org B's name
    under org A's connection is the `foreign_name` probe (run as `foreign_org`)."""
    org = tenant["organization_id"]
    name = f"idor-{tag}-model"
    secret_ref = conn.execute(
        text("SELECT secret_ref FROM litellm_connections WHERE id = :c"),
        {"c": ids["litellm_connection"]},
    ).scalar_one()
    GATEWAY_CATALOG[str(secret_ref)] = (name,)
    tenant["litellm_secret_ref"] = str(secret_ref)
    now = datetime.now(UTC)
    entry_id = _insert(
        conn,
        "model_catalog_entries",
        {
            "organization_id": org,
            "litellm_connection_id": ids["litellm_connection"],
            "public_model_name": name,
            "trainable_artifact_id": ids["trainable_artifact"],
            "catalog_version": 2,
            "first_seen_at": now,
            "last_verified_accessible_at": now,
            "mapped_by": marker(tag, "mappedby"),
            "created_at": now,
            "updated_at": now,
        },
    )
    _insert(
        conn,
        "model_catalog_mapping_changes",
        {
            "organization_id": org,
            "model_catalog_entry_id": entry_id,
            "previous_trainable_artifact_id": None,
            "new_trainable_artifact_id": ids["trainable_artifact"],
            "previous_catalog_version": 1,
            "new_catalog_version": 2,
            "actor": marker(tag, "mapactor"),
            "request_id": marker(tag, "mapreq"),
            "created_at": now,
        },
    )
    return name


def seed_kinds(owner: Engine, tenants: dict[str, dict[str, Any]]) -> None:
    """Add, per tenant, one row of every seeded kind: org-level rows, and
    project-level rows in the tenant's project and in its second project
    (`project2`, the `foreign_project` class)."""
    with owner.begin() as conn:
        for name, tenant in tenants.items():
            ids: dict[str, Any] = {}
            for kind in ORG_KINDS:
                ids[kind] = seed_org_kind(conn, kind, tenant, name)
            second: dict[str, Any] = {}
            for kind in PROJECT_KINDS:
                ids[kind] = seed_project_kind(conn, kind, tenant, tenant["project_id"], name, ids)
                second[kind] = seed_project_kind(
                    conn, kind, tenant, tenant["project2_id"], name + "-p2", second
                )
            ids["model_name"] = seed_model_catalog_entry(conn, tenant, ids, name)
            tenant["ids"] = ids
            tenant["ids_project2"] = second
            seed_project_extras(conn, tenant, tenant["project_id"], name, ids)
            seed_project_extras(conn, tenant, tenant["project2_id"], name + "-p2", ids)


# -- Matrix -----------------------------------------------------------------------

SEEDED_KINDS = frozenset(
    ("organization", "project", "model_name", "model_role_assignment", *ORG_KINDS, *PROJECT_KINDS)
)

#: The org-level roles a membership can hold (`Role` of rbac_middleware). Each tenant gets one
#: organization-level member per role; a route is driven with every role its guard admits
#: (read from the guard's own closure, never hand-trimmed) and with one role it refuses.
ALL_ROLES = (
    "organization_admin",
    "workspace_admin",
    "ml_engineer",
    "evaluator",
    "approver",
    "viewer",
)

#: Request body per non-GET route-verb (default `{}`), keyed by (METHOD, template). A string
#: value "$own:<kind>" is replaced by the acting tenant's own id of that kind. A write is compared
#: exactly like a read: the own id must answer differently from a missing one (the route reached
#: its row, even if only to refuse the body), and a foreign id must answer and change state like a
#: missing one.
_ORG = "/api/v1/organizations/{organization_id}"
_ZERO_SHA = "0" * 64
WRITE_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", _ORG + "/projects/{project_id}/dataset-sources/{connection_id}/ingestions"): {
        "purpose": "training",
        "dataset_name": "idor-ingestion",
    },
    ("POST", _ORG + "/projects/{project_id}/training/estimate"): {
        "experiment_id": "$own:training_experiment",
        "cost_profile_id": "$own:cost_profile",
    },
    ("POST", _ORG + "/projects/{project_id}/model-versions/{model_version_id}/roles"): {
        "role": "candidate",
        "idempotency_key": "idor-role-1",
    },
    ("POST", _ORG + "/projects/{project_id}/target-connections/{connection_id}/snapshots"): {
        "commit_sha": "idor",
        "tree_hash": "idor",
        "capture_method": "not_a_method",
        "supersedes_snapshot_id": "$own:target_source_snapshot",
    },
    ("PATCH", _ORG + "/projects/{project_id}/manifests/{manifest_id}"): {
        "agent_name": "idor-agent",
        "target_source_snapshot_id": "$own:target_source_snapshot",
    },
    ("PATCH", _ORG + "/projects/{project_id}/evaluation-suites/{suite_id}"): {
        "reviewer_id": "$own:member_identity"
    },
    ("POST", _ORG + "/projects"): {
        "workspace_id": "$own:workspace",
        "name": "idor-probe-project",
        "project_type": "generic_model_tuning",
    },
    ("POST", _ORG + "/projects/{project_id}/model-versions"): {
        "import_kind": "not_a_kind",
        "trainable_artifact_id": "$own:trainable_artifact",
    },
    ("POST", _ORG + "/connections/litellm/{connection_id}/models/{model_name}/training-artifact"): {
        "trainable_artifact_id": "$own:trainable_artifact"
    },
    ("POST", _ORG + "/connections/litellm/{connection_id}/models/{model_id}/probe"): {
        "probe_type": "chat"
    },
    ("POST", _ORG + "/projects/{project_id}/budget-policy/reserve"): {
        "amount": "1",
        "scope": "training",
    },
    ("POST", _ORG + "/projects/{project_id}/budget-policy/release"): {
        "amount": "1",
        "scope": "training",
    },
    ("POST", _ORG + "/projects/{project_id}/dataset-sources/{connection_id}/authorize"): {
        "purpose": "training"
    },
    ("POST", _ORG + "/projects/{project_id}/upload-sessions/{upload_session_id}/finalize"): {
        "dataset_name": "idor-finalize"
    },
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/resolve-issue"): {
        "quality_report_id": "$own:dataset_quality_report",
        "resolutions": [
            {
                "issue_id": "$own:dataset_quality_issue",
                "action": "new_version",
                "reason": "idor probe",
                "expected_before_evidence_sha256": "$own:dataset_quality_issue_evidence",
                "successor_dataset_id": "$own:dataset",
            }
        ],
        "expected_resolution_version": 0,
        "idempotency_key": "idor-resolve-1",
    },
    ("PATCH", _ORG + "/component-bindings/{binding_id}"): {
        "expected_row_version": 999,
        "secret_reference": "openbao://x",
    },
    ("PATCH", _ORG + "/projects/{project_id}"): {"expected_row_version": 999, "description": "x"},
    ("PATCH", _ORG + "/projects/{project_id}/budget-policy"): {
        "expected_row_version": 999,
        "total_amount": "50",
    },
    ("PATCH", _ORG + "/projects/{project_id}/evaluation-suites/{suite_id}/cases/{case_id}"): {
        "category": "other"
    },
    ("POST", _ORG + "/projects/{project_id}/budget-policy"): {
        "total_amount": "100",
        "currency": "USD",
        "scopes": ["training"],
    },
    ("POST", _ORG + "/projects/{project_id}/dataset-sources"): {
        "source_type": "not_a_source",
        "display_name": "idor",
        "allowed_purposes": ["training"],
        "security_classification": "internal",
    },
    ("POST", _ORG + "/projects/{project_id}/dataset-splits/{manifest_id}/approve"): {
        "expected_proposal_sha256": _ZERO_SHA,
        "leakage_reviews": [],
    },
    ("POST", _ORG + "/projects/{project_id}/dataset-splits/{manifest_id}/reject"): {
        "expected_proposal_sha256": _ZERO_SHA
    },
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/mapping-preview"): {
        "mapping": {}
    },
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/mappings"): {
        "mapping": {
            "shape": "prompt_completion",
            "prompt": {"key": "prompt"},
            "completion": {"key": "completion"},
        }
    },
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/mappings/{mapping_id}/approve"): {
        "expected_preview_sha256": _ZERO_SHA,
        "purpose": "training",
        "acknowledged_ignored_keys": [],
        "rationale": "idor probe",
    },
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/mappings/{mapping_id}/reject"): {
        "rationale": "idor probe"
    },
    ("POST", _ORG + "/projects/{project_id}/evaluation-suites"): {
        "agent_manifest_id": "$own:agent_manifest_locked",
        "purpose": "development",
        "name": "idor-suite",
        "grading_logic_version": 1,
        "reviewer_id": "$own:member_identity",
    },
    ("POST", _ORG + "/projects/{project_id}/evaluation-suites/{suite_id}/cases"): {
        "cases": [
            {
                "case_key": "idor-k1",
                "category": "general",
                "severity": "low",
                "language": "en",
                "group_key": "g1",
                "input_json": {},
                "expected_json": {"answer": "ok"},
                "grader_type": "exact_match",
            }
        ]
    },
    ("POST", _ORG + "/projects/{project_id}/manifests"): {
        "target_source_snapshot_id": "$own:target_source_snapshot"
    },
    ("POST", _ORG + "/projects/{project_id}/manifests/{manifest_id}/evidence"): {
        "field_path": "agent_name",
        "evidence_type": "user_input",
        "evidence_json": {},
    },
    ("POST", _ORG + "/projects/{project_id}/model-imports"): {
        "requested_origin": "imported_adapter",
        "parent_model_version_id": "$own:model_version",
        "trainable_artifact_id": "$own:trainable_artifact",
    },
    ("POST", _ORG + "/projects/{project_id}/reviews"): {"dataset_id": "$own:dataset"},
    ("POST", _ORG + "/projects/{project_id}/reviews/{queue_id}/responses"): {
        "record_id": "$own:review_item",
        "decision": "accept",
        "expected_version": 0,
    },
    ("POST", _ORG + "/projects/{project_id}/reviews/{queue_id}/exports"): {
        "target_purpose": "training",
        "dataset_name": "idor-export",
    },
    ("POST", _ORG + "/projects/{project_id}/target-connections"): {
        "connector_type": "not_a_connector",
        "display_name": "idor",
        "repository_identity": "acme/repo",
    },
    ("POST", _ORG + "/projects/{project_id}/target-connections/github-branches"): {
        "credential": "x",
        "repository_identity": "acme/idor-repo",
        "page": 0,
    },
    ("POST", _ORG + "/projects/{project_id}/target-connections/github-repositories"): {
        "credential": "x",
        "page": 0,
    },
    ("POST", _ORG + "/projects/{project_id}/target-connections/github-resolve-ref"): {
        "credential": "x",
        "repository_identity": "acme/idor-repo",
        "ref": "main",
        "target_application_connection_id": "$own:target_connection",
    },
    (
        "POST",
        _ORG + "/projects/{project_id}/target-connections/{connection_id}/github-source-snapshot",
    ): {
        "credential": "x",
        "repository_identity": "acme/idor-repo",
        "ref": "main",
        "supersedes_snapshot_id": "$own:target_source_snapshot",
    },
    (
        "POST",
        _ORG + "/projects/{project_id}/target-connections/{connection_id}"
        "/snapshots/{snapshot_id}/candidates",
    ): {"candidate_key": "idor-cand", "display_name": "idor", "confidence_score": 0.5},
    ("POST", _ORG + "/projects/{project_id}/tools"): {
        "name": "idor_tool",
        "input_schema": {},
        "output_schema": {},
        "side_effect_class": "read_only",
    },
    ("POST", _ORG + "/projects/{project_id}/training/experiments"): {
        "name": "idor-probe",
        "idempotency_key": "idor-probe-1",
        "config": {},
    },
    ("POST", _ORG + "/projects/{project_id}/upload-sessions"): {
        "dataset_source_connection_id": "$own:dataset_source_connection",
        "purpose": "training",
        "declared_size_bytes": 10,
        "declared_sha256": _ZERO_SHA,
        "declared_content_type": "application/jsonl",
    },
    ("POST", _ORG + "/projects/{project_id}/upload-sessions/{upload_session_id}/part-urls"): {
        "part_numbers": [1]
    },
}


#: A body slot that no single valid body can reach together with the route's other slots gets
#: its own body (model-imports: only `external_endpoint` names a LiteLLM connection, and that
#: origin refuses an artifact). Keyed (METHOD, template, dotted slot).
WRITE_BODIES_BY_SLOT: dict[tuple[str, str, str], dict[str, Any]] = {
    ("POST", _ORG + "/projects/{project_id}/model-imports", "litellm_connection_id"): {
        "requested_origin": "external_endpoint",
        "litellm_connection_id": "$own:litellm_connection",
        "parent_model_version_id": "$own:model_version",
        "external_provider_model_ref": "idor-ref",
    },
}


def unseeded_routes() -> list[tuple[str, str]]:
    """Route-verbs the matrix cannot exercise: a path kind without a seeder, or a query slot
    naming a row (it needs its own driver). Destructive verbs ARE driven (their positive
    control runs on a disposable seed)."""
    out = []
    for (method, template), spec in ROUTE_REGISTRY.items():
        kinds = {slot.kind for slot in spec.path_slots}
        # A cursor query slot resolves no row (compared by value) and is optional, so the
        # runner omits it; any other query slot names a row and still needs a driver.
        row_query = [q for q in spec.query_slots if not q.cursor and q.kind != "project"]
        if not kinds <= SEEDED_KINDS or row_query:
            out.append((method, template))
    return out


def _slot_value(
    slot_kind: str,
    id_class: str,
    alpha: dict[str, Any],
    bravo: dict[str, Any],
    own_ids: dict[str, Any] | None = None,
) -> str | None:
    """Value for one path slot under an id class; None = class not defined for this slot.
    `own_ids` replaces alpha's standing rows for the `own` class (a disposable seed)."""
    if slot_kind == "model_role_assignment":
        return "candidate"  # a role name (non-row slot): the same in every class
    if slot_kind == "member_identity":
        # A reviewer is named by its identity subject, resolved against the PATH organization's
        # memberships: org B's evaluator is the foreign value; no project scoping exists.
        named = {
            "own": alpha["subjects"]["evaluator"],
            "foreign_org": bravo["subjects"]["evaluator"],
            "missing": f"user-{uuid.uuid4().hex}",
        }
        return named.get(id_class)
    if id_class == "missing" and slot_kind == "dataset_quality_issue":
        return hashlib.sha256(uuid.uuid4().bytes).hexdigest()  # issue ids are sha256 hex
    if id_class == "missing":
        return str(uuid.uuid4())
    if id_class == "own":
        ids = own_ids or {}
        if slot_kind in ids:
            return str(ids[slot_kind])
        own = {
            "organization": alpha["organization_id"],
            "project": alpha["project_id"],
            "workspace": alpha["workspace_id"],
        }
        return str(own.get(slot_kind) or alpha["ids"].get(slot_kind))
    if id_class == "foreign_org":
        foreign = {
            "organization": bravo["organization_id"],
            "project": bravo["project_id"],
            "workspace": bravo["workspace_id"],
        }
        return str(foreign.get(slot_kind) or bravo["ids"].get(slot_kind))
    if id_class == "foreign_parent":
        sibling = SIBLING_OF.get(slot_kind)
        return str(alpha["ids"][sibling]) if sibling else None
    if id_class == "foreign_project":
        if slot_kind == "project":
            return str(alpha["project2_id"])
        if slot_kind in PROJECT_KINDS:
            return str(alpha["ids_project2"][slot_kind])
        return None
    return None


#: Kinds whose row is named within a parent the path already resolved (a review item within its
#: queue): `foreign_parent` is a row of the same kind under ANOTHER parent of the acting
#: tenant's own project, seeded under this key.
SIBLING_OF: dict[str, str] = {"review_item": "review_item_sibling"}


def _all_ids(tenant: dict[str, Any]) -> list[str]:
    ids = [str(v) for v in tenant["ids"].values()] + [
        str(v) for v in tenant["ids_project2"].values()
    ]
    return ids + [
        str(tenant["organization_id"]),
        str(tenant["project_id"]),
        str(tenant["project2_id"]),
    ]


def _foreign_ids(id_class: str, alpha: dict[str, Any], bravo: dict[str, Any]) -> list[str]:
    """Ids that must never appear in a denial audit of this class."""
    if id_class == "foreign_project":
        return [str(v) for v in alpha["ids_project2"].values()] + [str(alpha["project2_id"])]
    if id_class == "foreign_parent":
        return [str(alpha["ids"][v]) for v in SIBLING_OF.values() if v in alpha["ids"]]
    return _all_ids(bravo)


def _substitute(value: Any, alpha: dict[str, Any], own_ids: dict[str, Any] | None = None) -> Any:
    """Replace every "$own:<kind>" by the acting tenant's own id of that kind (the disposable
    seed's first, when the control runs on one)."""
    if isinstance(value, str) and value.startswith("$own:"):
        kind = value[5:]
        named = {
            "organization": alpha["organization_id"],
            "project": alpha["project_id"],
            "workspace": alpha["workspace_id"],
            "member_identity": alpha["subjects"]["evaluator"],
            **(own_ids or {}),
        }
        return str(named.get(kind) or alpha["ids"][kind])
    if isinstance(value, dict):
        return {k: _substitute(v, alpha, own_ids) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, alpha, own_ids) for v in value]
    return value


_LC_MODELS = _ORG + "/connections/litellm/{connection_id}/models"

_PROBE = ("POST", _LC_MODELS + "/{model_id}/probe")


def enrichment_stand_in(**kwargs: Any) -> Any:
    """The LiteLLM `GET /model/info` answer for exactly the visible ids (a completed, metadata-
    limited enrichment), counted as an outbound call to `litellm-gateway` like discovery."""
    from types import MappingProxyType  # noqa: PLC0415

    from packages.litellm_client.v1_model_info_enrichment import (  # noqa: PLC0415
        EnrichmentState,
        ModelInfoEnrichmentResult,
        ModelMetadataEntry,
    )
    from packages.litellm_client.v1_models_discovery import ModelMetadataStatus  # noqa: PLC0415

    OUTBOUND["litellm-gateway"] = OUTBOUND.get("litellm-gateway", 0) + 1
    return ModelInfoEnrichmentResult(
        state=EnrichmentState.COMPLETED,
        entries=tuple(
            ModelMetadataEntry(
                id=name, metadata_status=ModelMetadataStatus.LIMITED, fields=MappingProxyType({})
            )
            for name in kwargs["visible_model_ids"]
        ),
        detail="idor-suite gateway stand-in",
        checked_at=_STAND_IN_CHECKED_AT,
    )


def prime_probe_catalogs(base_url: str, tenants: dict[str, dict[str, Any]]) -> None:
    """Certifier RETURN A1: the probe reads the per-connection, in-process catalog that only
    `GET .../catalog` fills (through `model_catalog_routes.discover_models` and
    `enrich_visible_models`). With both standing in for the gateway (`_patched`, the technique the
    faults use), each tenant's admin runs its own GET catalog, so each connection's catalog holds
    exactly that tenant's model name: the probe's own / foreign (org B's name under org A's
    connection) / missing model ids are then all real. Refuses unless each catalog lists its
    own name."""
    import app.litellm.model_catalog_routes as catalog_routes  # noqa: PLC0415

    with _patched(
        [
            (catalog_routes, "discover_models", discovery_stand_in),
            (catalog_routes, "enrich_visible_models", enrichment_stand_in),
        ]
    ):
        for tenant in tenants.values():
            observed = send(
                base_url,
                "GET",
                f"/api/v1/organizations/{tenant['organization_id']}/connections/litellm/"
                f"{tenant['ids']['litellm_connection']}/catalog",
                subject=tenant["subjects"]["organization_admin"],
            )
            listed = (
                [e.get("id") for e in json.loads(observed.body).get("entries", [])]
                if observed.status == 200
                else []
            )
            if tenant["ids"]["model_name"] not in listed:
                raise IdorSuiteError(
                    f"catalog priming failed ({observed.status}): the own model is not listed"
                )


#: Slots whose value is resolved BY the outbound service itself: a LiteLLM public model name
#: exists only in the gateway's live catalog (Section 3.1: discovery is authoritative), so the
#: only way to know a name is absent is to ask the gateway. For these slots the zero-outbound
#: rule is replaced by "the foreign and the never-issued request call out identically" (the
#: side-effect comparison), and the call goes to the ACTING tenant's own gateway. Every other
#: refused cell must make zero outbound calls.
OUTBOUND_IS_RESOLUTION: dict[tuple[str, str, str], str] = {
    ("GET", _LC_MODELS + "/{model_name}/capabilities", "model_name"): "gateway catalog lookup",
    ("POST", _LC_MODELS + "/{model_name}/training-artifact", "model_name"): (
        "gateway catalog lookup"
    ),
}


def gateway_resolution_verdict(
    calls: list[dict[str, str]],
    alpha: dict[str, Any],
    bravo: dict[str, Any],
    cell: tuple[str, str, str, str, str],
) -> CellVerdict:
    """The Control-plane conditions (2026-12-02) on an OUTBOUND_IS_RESOLUTION cell, which ran
    the never-issued request and then the foreign one: both reached ONLY the acting tenant's own
    gateway connection, with the same number of calls and identical requests (the typed name is
    not part of the gateway request), and no request carries anything of the other tenant. The
    byte-identical answers and the audit/marker scan are the cell's own assertions."""
    method, template, slot, id_class, role = cell
    problems: list[str] = []
    own_ref, foreign_ref = (str(t["litellm_secret_ref"]) for t in (alpha, bravo))
    if len(calls) % 2:
        problems.append(f"the two requests made different numbers of gateway calls ({len(calls)})")
    half = len(calls) // 2
    if calls[:half] != calls[half:]:
        problems.append("the foreign and the never-issued request reached the gateway differently")
    if any(call["secret_ref"] != own_ref for call in calls):
        problems.append("a call used a gateway connection that is not the acting tenant's own")
    rendered = repr(calls)
    if foreign_ref in rendered or any(i and i in rendered for i in _all_ids(bravo)):
        problems.append("a gateway request carried something of the other tenant")
    return CellVerdict(
        method, template, slot, f"{id_class}:gateway", role, len(calls), tuple(problems)
    )


#: Response fields that carry the server's own clock for THIS request (never anything the caller
#: or another tenant supplied), masked before comparing two responses, by route-verb.
VOLATILE_RESPONSE_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("POST", _ORG + "/projects/{project_id}/training/estimate"): ("as_of",),
}


def _mask_volatile(body: bytes, fields: tuple[str, ...]) -> bytes:
    for name in fields:
        body = re.sub(rb'"' + name.encode() + rb'":"[^"]*"', b'"' + name.encode() + b'":"*"', body)
    return body


#: A destructive verb whose positive control needs more of the chain than its last path slot:
#: resolve-issue names a quality report and issue of the dataset in its body.
DISPOSABLE_LEAF: dict[tuple[str, str], str] = {
    ("POST", _ORG + "/projects/{project_id}/datasets/{dataset_id}/resolve-issue"): (
        "dataset_quality_issue"
    ),
}


def foreign_project_applies(slots: list[Any], index: int) -> bool:
    """`foreign_project` on the `project` slot is an IDOR probe only when a row-resolving slot
    follows it (P2 in the path, a P1 row after it: must be 404). When the project is the last
    row the path names (`GET .../projects/{P2}`, `.../projects/{P2}/datasets`), an
    organization-level role legitimately reaches it: memberships are organization-level only
    (`lookup_org_role` admits `workspace_id IS NULL` rows), so no principal of the same
    organization is scoped out of P2. A `project_id` QUERY slot names a project the same way
    (the catalog / capability / probe routes), so it is not applicable there either."""
    slot = slots[index]
    if slot.kind != "project":
        return slot.kind in PROJECT_KINDS
    if slot.where != "path":
        return False
    return any(s.resolves_row and s.where == "path" for s in slots[index + 1 :])


def _dotted_parts(dotted: str) -> list[str]:
    return dotted.replace("[]", ".[]").split(".")


def _has_dotted(document: Any, dotted: str) -> bool:
    node = document
    for part in _dotted_parts(dotted):
        if part == "[]":
            if not isinstance(node, list) or not node:
                return False
            node = node[0]
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return False
    return True


def _get_dotted(document: Any, dotted: str) -> str:
    node = document
    for part in _dotted_parts(dotted):
        node = node[0] if part == "[]" else node[part]
    return str(node)


def _set_dotted(document: Any, dotted: str, value: str) -> None:
    """Set a registered body slot (`a.b`, `items[].c`: the first item) in a request body."""
    parts = _dotted_parts(dotted)
    node = document
    for part in parts[:-1]:
        node = node[0] if part == "[]" else node[part]
    node[parts[-1]] = value


def _slot_value_from(url: str, template: str, name: str) -> str:
    """The value a request URL carries in the path slot `name` of `template`."""
    path = urlsplit(url).path.split("/")
    for index, segment in enumerate(template.split("/")):
        if segment == "{" + name + "}":
            return unquote(path[index])
    raise IdorSuiteError(f"{name} is not a path slot of {template}")


_DISPOSABLE_COUNTER = [0]


def seed_disposable(owner: Engine, alpha: dict[str, Any], leaf: str) -> dict[str, Any]:
    """A fresh own row of kind `leaf` (with fresh own parents) for one positive control of a
    destructive verb, so the control's own effect never consumes a row another cell needs."""
    _DISPOSABLE_COUNTER[0] += 1
    tag = f"alpha-d{_DISPOSABLE_COUNTER[0]}"
    org = alpha["organization_id"]
    if leaf == "component_binding":
        # One binding per (organization, component_key): `validate` does not consume the row,
        # so its control reuses the standing own binding (destructive verbs run last).
        return {}
    with owner.begin() as conn:
        if leaf in ORG_KINDS:
            return {leaf: seed_org_kind(conn, leaf, alpha, tag)}
        # A fresh project of the acting organization, so per-project singletons and version
        # numbers never collide; the chain of parents up to `leaf` hangs off it.
        project_id = uuid.uuid4()
        _insert(
            conn,
            "projects",
            {
                "organization_id": org,
                "workspace_id": alpha["workspace_id"],
                "name": f"{tag}-project",
                "project_type": "generic_model_tuning",
                "status": "active",
                "security_profile": "standard",
                "row_version": 1,
                "created_by": "seed",
            },
            project_id,
        )
        ensure_budget_policy(conn, org, project_id)
        if leaf == "project":
            return {"project": project_id}
        chain: dict[str, Any] = {k: alpha["ids"][k] for k in ORG_KINDS}
        for kind in PROJECT_KINDS:
            chain[kind] = seed_project_kind(conn, kind, alpha, project_id, tag, chain)
            if kind == leaf:
                return {"project": project_id} | {
                    k: v for k, v in chain.items() if k not in ORG_KINDS
                }
    raise IdorSuiteError(f"no disposable seeder for kind {leaf!r}")


@dataclasses.dataclass
class MatrixReport:
    verdicts: list[CellVerdict]
    not_driven: list[tuple[str, str, str]]  # (method, template, reason)
    not_applicable: list[tuple[str, str, str, str]]  # (method, template, slot, reason)


def run_live_matrix(
    base_url: str,
    owner: Engine,
    tenants: dict[str, dict[str, Any]],
    route_roles: dict[tuple[str, str], frozenset[str]],
    storage_snapshot: Any = None,
    only: Any = None,
) -> MatrixReport:
    """Every drivable route-verb x row-resolving path slot x id class x role.

    For each allowed role: the positive control (own != missing; for a role the handler refuses
    uniformly, own == missing == the typed 403 is accepted as a uniform refusal), then
    `foreign_org` and `foreign_project` against `missing` on the response AND on the DB /
    storage digest. For one refused role: own, missing and foreign must be the same 403 with no
    state change. Destructive verbs run their positive control on a disposable seed."""
    alpha, bravo = tenants["alpha"], tenants["bravo"]
    tables = enumerate_tables(owner)
    assert_digest_covers(tables, ["audit_events"])
    skipped = set(unseeded_routes())

    def snap() -> StateSnapshot:
        return snapshot(owner, tables, storage_snapshot)

    report = MatrixReport([], [], [])
    for method, template in sorted(skipped):
        report.not_driven.append((method, template, "path kind or row query slot without driver"))
    # Destructive verbs last: their own effect then cannot change another route's control.
    ordered = sorted(ROUTE_REGISTRY.items(), key=lambda item: item[1].destructive)
    for (method, template), spec in ordered:
        if (method, template) in skipped or (only is not None and not only(method, template)):
            continue
        if (method, template) == _PROBE:
            prime_probe_catalogs(base_url, tenants)
        allowed = route_roles.get((method, template))
        if not allowed:
            raise IdorSuiteError(f"{method} {template}: no require_role guard was introspected")
        refused = [r for r in ALL_ROLES if r not in allowed][:1]
        body_template = WRITE_BODIES.get((method, template), {})
        rows = [s.kind for s in spec.path_slots if s.resolves_row]
        leaf = DISPOSABLE_LEAF.get((method, template), rows[-1])
        slots = (
            list(spec.path_slots)
            + [q for q in spec.query_slots if not q.cursor]
            + [b for b in spec.body_slots if b.resolves_row]
        )
        for index, slot in enumerate(slots):
            if not slot.resolves_row:
                continue
            slot_body = WRITE_BODIES_BY_SLOT.get((method, template, slot.name), body_template)
            if slot.where == "body" and not _has_dotted(slot_body, slot.name):
                report.not_driven.append(
                    (method, template, f"body slot {slot.name}: no WRITE_BODIES body names it")
                )
                continue

            def url_for(
                id_class: str,
                own_ids: dict[str, Any] | None = None,
                index: int = index,
                template: str = template,
                slots: list[Any] = slots,
            ) -> str:
                path, query = template, []
                for i, s in enumerate(slots):
                    if s.where == "body":
                        continue  # placed in the body by the sender
                    cls = id_class if i == index else "own"
                    value = _slot_value(s.kind, cls, alpha, bravo, own_ids)
                    if value is None:
                        raise IdorSuiteError(f"class {id_class} undefined for kind {s.kind}")
                    if s.where == "path":
                        path = path.replace("{" + s.name + "}", quote(value, safe=""), 1)
                    else:
                        query.append(f"{s.name}={quote(value, safe='')}")
                return path + ("?" + "&".join(query) if query else "")

            # Free-text identifiers the route echoes back verbatim in its answer (a model name,
            # a reviewer identity): the echo of what the caller itself sent is not a leak, so it
            # is masked before the comparison (the marker scan still sees everything else).
            echo = slot.kind in ("model_name", "member_identity")
            classes = ["foreign_org"]
            if slot.kind in SIBLING_OF:
                classes.append("foreign_parent")
            if foreign_project_applies(slots, index):
                classes.append("foreign_project")
            elif slot.kind == "project":
                report.not_applicable.append(
                    (method, template, slot.name, "foreign_project: P2 is the leaf row")
                )
            elif slot.kind == "workspace":
                report.not_applicable.append(
                    (method, template, slot.name, "foreign_project: an org-level role owns ws2")
                )
            body_slot = slot.name if slot.where == "body" else None

            def make_sender(
                subject: str,
                own_ids: dict[str, Any] | None = None,
                echo: bool = echo,
                slot_name: str = slot.name,
                template: str = template,
                method: str = method,
                url_for: Any = url_for,
                body_template: Any = slot_body,
                body_slot: str | None = body_slot,
                slot_kind: str = slot.kind,
            ) -> Any:
                def sender(cls: str) -> Observed:
                    ids = own_ids if cls == "own" else None
                    body = None
                    document: Any = None
                    if method != "GET":
                        document = _substitute(body_template, alpha, ids)
                        if body_slot is not None and cls != "own":
                            value = _slot_value(slot_kind, cls, alpha, bravo)
                            if value is None:
                                raise IdorSuiteError(f"class {cls} undefined for {slot_kind}")
                            _set_dotted(document, body_slot, value)
                        body = json.dumps(document).encode()
                    url = url_for(cls, ids)
                    observed = send(
                        base_url,
                        method,
                        url,
                        subject=subject,
                        body=body,
                        headers={"Idempotency-Key": "idor-" + uuid.uuid4().hex},
                    )
                    volatile = VOLATILE_RESPONSE_FIELDS.get((method, template))
                    if volatile:
                        observed = dataclasses.replace(
                            observed,
                            body=_mask_volatile(observed.body, volatile),
                            headers=tuple(
                                (k, v) for k, v in observed.headers if k.lower() != "content-length"
                            ),
                        )
                    if not echo:
                        return observed
                    sent = (
                        _get_dotted(document, body_slot)
                        if body_slot is not None
                        else _slot_value_from(url, template, slot_name)
                    )
                    return dataclasses.replace(
                        observed,
                        body=observed.body.replace(sent.encode(), b"{echoed}"),
                        headers=tuple(
                            (k, v) for k, v in observed.headers if k.lower() != "content-length"
                        ),
                    )

                return sender

            for role in sorted(allowed):
                subject = alpha["subjects"][role]
                # Foreign classes first: a destructive verb must not have consumed anything.
                for id_class in classes:
                    resolution = (method, template, slot.name) in OUTBOUND_IS_RESOLUTION
                    calls_before = len(GATEWAY_CALLS)
                    report.verdicts.append(
                        evaluate_cell(
                            outbound_allowed=resolution,
                            method=method,
                            template=template,
                            slot=slot.name,
                            id_class=id_class,
                            role=role,
                            send=make_sender(subject),
                            snapshot=snap,
                            markers=issued_markers(id_class),
                            forbidden=_foreign_ids(id_class, alpha, bravo),
                        )
                    )
                    if resolution:
                        report.verdicts.append(
                            gateway_resolution_verdict(
                                GATEWAY_CALLS[calls_before:],
                                alpha,
                                bravo,
                                (method, template, slot.name, id_class, role),
                            )
                        )
                own_ids = seed_disposable(owner, alpha, leaf) if spec.destructive else None
                report.verdicts.append(
                    evaluate_positive_control(
                        method=method,
                        template=template,
                        slot=slot.name,
                        role=role,
                        send=make_sender(subject, own_ids),
                        uniform_refusal_ok=role != "organization_admin",
                    )
                )
            for role in refused:
                own_ids = seed_disposable(owner, alpha, leaf) if spec.destructive else None
                report.verdicts.append(
                    evaluate_refused_role(
                        method=method,
                        template=template,
                        slot=slot.name,
                        role=role,
                        send=make_sender(alpha["subjects"][role], own_ids),
                        snapshot=snap,
                    )
                )
    return report


def write_evidence(report: MatrixReport, path: Path | None) -> dict[str, Any]:
    """Content-free per-cell `ScenarioResult`s through FTF-1501's `build_evidence`."""
    from tenant_isolation_suite import ScenarioResult, build_evidence  # noqa: PLC0415

    results = [
        ScenarioResult(
            resource_kind=v.template,
            check=f"{v.slot}:{v.id_class}:{v.role}",
            method=v.method,
            path=v.template,
            status=v.status,
            expected_denied=v.id_class != "own",
            passed=v.passed,
        )
        for v in report.verdicts
    ]
    evidence = build_evidence(results)
    document = {
        "summary": dataclasses.asdict(evidence),
        "results": [r.to_dict() for r in results],
        "not_driven": report.not_driven,
        "not_applicable": report.not_applicable,
    }
    if path is not None:
        path.write_text(json.dumps(document, indent=1, sort_keys=True, default=str))
    return document


# -- Object storage ----------------------------------------------------------------


@dataclasses.dataclass
class Storage:
    """The real SeaweedFS S3 endpoint of this run (compose `s3`, the FTF-0501 fixture) and a
    bucket created for the run; `client` is the platform storage identity, used only to seed and
    to observe."""

    endpoint: Any
    credentials: Any
    bucket: str
    client: Any

    def env(self) -> dict[str, str]:
        e = self.endpoint
        return {
            "SOVRA_UPLOAD_S3_ENDPOINT": f"{e.scheme}://{e.host}:{e.port}",
            "SOVRA_UPLOAD_S3_BUCKET": self.bucket,
            "SOVRA_UPLOAD_S3_ACCESS_KEY": self.credentials.access_key,
            "SOVRA_UPLOAD_S3_SECRET_KEY": self.credentials.secret_key,
            "SOVRA_UPLOAD_S3_REGION": e.region,
        }

    def digest(self) -> str:
        """Every object version, every in-progress multipart upload and each of its parts."""
        objects = sorted(
            (str(v.get("Key")), str(v.get("ETag")), str(v.get("Size")), str(v.get("VersionId")))
            for v in self.client.list_object_versions(self.bucket)
        )
        uploads = []
        for upload in self.client.list_multipart_uploads(self.bucket, prefix=""):
            key, upload_id = str(upload.get("Key")), str(upload.get("UploadId"))
            parts = sorted(
                (str(p.get("PartNumber")), str(p.get("ETag")), str(p.get("Size")))
                for p in self.client.list_parts(self.bucket, key, upload_id)
            )
            uploads.append((key, upload_id, parts))
        rendered = json.dumps([objects, sorted(uploads)], sort_keys=True)
        return hashlib.sha256(rendered.encode()).hexdigest()


def _s3lab() -> Any:
    import importlib.util  # noqa: PLC0415

    path = ROOT / "tests" / "integration" / "test_ftf_0501_direct_upload_s3.py"
    spec = importlib.util.spec_from_file_location("ftf0501_s3lab", path)
    if spec is None or spec.loader is None:
        raise IdorSuiteError("cannot load the FTF-0501 S3 fixture helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def object_storage() -> Iterator[Storage]:
    """The compose `s3` service (booted here when nothing answers, like FTF-0501's own
    integration test). An endpoint that never comes up is BLOCKED_EXTERNAL, never a skip."""
    from app.services.storage_semantics_client import S3Client  # noqa: PLC0415

    lab = _s3lab()
    endpoint, credentials = lab._load_endpoint_and_credentials()
    booted = False
    try:
        lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        lab.compose("up", "-d", "s3")
        booted = True
        lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    client = S3Client(endpoint, credentials, timeout_seconds=60.0)
    bucket = f"sovra-ftf1504-{uuid.uuid4().hex[:12]}"
    client.create_bucket(bucket)
    try:
        yield Storage(endpoint, credentials, bucket, client)
    finally:
        if booted:
            lab.compose("stop", "s3", check_exit=False)


def seed_objects(owner: Engine, storage: Storage) -> None:
    """A real object at every seeded upload session's server-generated key, whose content
    carries that tenant's marker (a foreign response or object read that carried it leaks)."""
    with owner.connect() as conn:
        rows = conn.execute(
            text("SELECT id, organization_id, object_key FROM dataset_upload_sessions")
        ).all()
    tags = {}
    for tag in ISSUED_MARKERS:
        tags[tag] = tag
    for session_id, _org, key in rows:
        storage.client.put_object(
            storage.bucket, key, json.dumps({"session": str(session_id)}).encode() + b"\n"
        )


def _open_upload(
    base_url: str, tenant: dict[str, Any], project_key: str, conn_kind_ids: dict[str, Any], tag: str
) -> dict[str, Any]:
    """A real open upload session through the API (its multipart upload is started in S3)."""
    content = json.dumps({"m": marker(tag, "s3part")}).encode() + b"\n"
    project_id = tenant[project_key]
    base = f"/api/v1/organizations/{tenant['organization_id']}/projects/{project_id}"
    created = send(
        base_url,
        "POST",
        base + "/upload-sessions",
        subject=tenant["subject"],
        body=json.dumps(
            {
                "dataset_source_connection_id": str(conn_kind_ids["dataset_source_connection"]),
                "purpose": "training",
                "declared_size_bytes": len(content),
                "declared_sha256": hashlib.sha256(content).hexdigest(),
                "declared_content_type": "application/jsonl",
            }
        ).encode(),
    )
    if created.status != 201:
        raise IdorSuiteError(
            f"cannot open a real upload session ({created.status} {created.body[:200]!r})"
        )
    session = json.loads(created.body)
    return {"id": session["id"], "base": base, "content": content, "project_id": project_id}


def _grant(base_url: str, tenant: dict[str, Any], upload: dict[str, Any]) -> tuple[int, dict]:
    observed = send(
        base_url,
        "POST",
        f"{upload['base']}/upload-sessions/{upload['id']}/part-urls",
        subject=tenant["subject"],
        body=b'{"part_numbers": [1]}',
    )
    return observed.status, (json.loads(observed.body) if observed.status == 200 else {})


def _unsigned(storage: Storage, method: str, key: str) -> int:
    e = storage.endpoint
    conn = http.client.HTTPConnection(e.host, e.port, timeout=15)
    try:
        conn.request(method, f"/{storage.bucket}/{key}")
        return conn.getresponse().status
    finally:
        conn.close()


def run_storage_layer(
    base_url: str, owner: Engine, tenants: dict[str, dict[str, Any]], storage: Storage
) -> list[CellVerdict]:
    """Section 65.2 at the object store itself: keys are server-generated under
    `tenants/{org}/projects/{project}/`; a pre-signed grant binds its key and upload, so a grant
    of one tenant cannot be redirected to another tenant's (or project's) key or upload; the
    store refuses unsigned and unknown-identity requests; and the API never issues a grant or
    touches storage for a foreign session."""
    from app.services.storage_semantics_client import S3Client, S3Credentials  # noqa: PLC0415

    lab = _s3lab()
    alpha, bravo = tenants["alpha"], tenants["bravo"]
    tables = enumerate_tables(owner)
    a1 = _open_upload(base_url, alpha, "project_id", alpha["ids"], "alpha-s3")
    a2 = _open_upload(base_url, alpha, "project2_id", alpha["ids_project2"], "alpha-p2-s3")
    b1 = _open_upload(base_url, bravo, "project_id", bravo["ids"], "bravo-s3")
    with owner.connect() as conn:
        keys = {
            str(r[0]): r[1]
            for r in conn.execute(text("SELECT id, object_key FROM dataset_upload_sessions"))
        }
    for upload in (a1, a2, b1):
        upload["key"] = keys[upload["id"]]
        found = storage.client.list_multipart_uploads(storage.bucket, prefix=upload["key"])
        if len(found) != 1:
            raise IdorSuiteError("an API-opened upload session has no single multipart upload")
        upload["upload_id"] = str(found[0]["UploadId"])
    verdicts: list[CellVerdict] = []

    def cell(name: str, status: int, problems: list[str]) -> None:
        verdicts.append(
            CellVerdict("S3", name, "object_key", name, "storage", status, tuple(problems))
        )

    # Bravo writes its part through its own grant (the positive control of the grant path).
    status_b, grant_b = _grant(base_url, bravo, b1)
    put_b = lab._put(grant_b["parts"][0]["url"], b1["content"]) if status_b == 200 else 0
    cell("S3-CONTROL-OWN-GRANT", put_b, [] if put_b == 200 else [f"own grant PUT answered {put_b}"])
    status_a, grant_a = _grant(base_url, alpha, a1)
    url_a = grant_a["parts"][0]["url"] if status_a == 200 else ""
    expires = grant_a["parts"][0]["expires_at"] if status_a == 200 else ""
    problems = []
    if f"/tenants/{alpha['organization_id']}/projects/{alpha['project_id']}/" not in url_a:
        problems.append("the grant's key is not under the acting tenant's own project prefix")
    if expires:
        lifetime = datetime.fromisoformat(expires) - datetime.now(UTC)
        if lifetime > timedelta(minutes=5, seconds=5):
            problems.append(f"grant lifetime {lifetime} exceeds 5 minutes")
    cell("S3-GRANT-PREFIX-AND-EXPIRY", status_a, problems if status_a == 200 else ["no own grant"])

    def tamper(name: str, url: str) -> None:
        before = storage.digest()
        status = lab._put(url, a1["content"])
        problems = [] if lab._refused(status) else [f"tampered grant answered {status}"]
        if url == url_a:
            problems.append("tamper did not change the URL")
        if storage.digest() != before:
            problems.append("the tampered grant changed the object store")
        cell(name, status, problems)

    tamper("S3-GRANT-KEY-TO-FOREIGN-ORG", url_a.replace(a1["key"], b1["key"]))
    tamper("S3-GRANT-KEY-TO-FOREIGN-PROJECT", url_a.replace(a1["key"], a2["key"]))
    tamper(
        "S3-GRANT-UPLOAD-TO-FOREIGN-ORG",
        url_a.replace(a1["key"], b1["key"]).replace(a1["upload_id"], b1["upload_id"]),
    )
    tamper("S3-GRANT-UPLOADID-SWAP", url_a.replace(a1["upload_id"], b1["upload_id"]))
    # An unsigned request and a request signed by an identity the store does not know reach
    # nothing: the identity file has no `anonymous` entry (the s3_identity backend).
    with owner.connect() as conn:
        bravo_key: str = conn.execute(
            text(
                "SELECT object_key FROM dataset_upload_sessions WHERE organization_id = :o "
                "AND status = 'verified' ORDER BY id LIMIT 1"
            ),
            {"o": bravo["organization_id"]},
        ).scalar_one()
    status = _unsigned(storage, "GET", bravo_key)
    cell(
        "S3-UNSIGNED-READ", status, [] if lab._refused_unsigned(status) else [f"answered {status}"]
    )
    before = storage.digest()
    status = _unsigned(storage, "PUT", bravo_key)
    problems = [] if lab._refused_unsigned(status) else [f"answered {status}"]
    if storage.digest() != before:
        problems.append("an unsigned PUT changed the object store")
    cell("S3-UNSIGNED-WRITE", status, problems)
    stranger = S3Client(
        storage.endpoint,
        S3Credentials("idor-unknown-identity", "idor_unknown_identity_secret_0000"),
        timeout_seconds=15.0,
    )
    try:
        stranger.get_object(storage.bucket, bravo_key)
        cell("S3-UNKNOWN-IDENTITY-READ", 200, ["an unknown identity read a tenant object"])
    except Exception as exc:  # noqa: BLE001 -- S3Error carries the refusal status
        code = int(getattr(exc, "status_code", 0))
        cell("S3-UNKNOWN-IDENTITY-READ", code, [] if code == 403 else [f"answered {exc!r}"])

    # The API never issues a grant or touches storage for another tenant's / project's session.
    def api_sender(path_suffix: str, method: str, body: bytes | None) -> Any:
        def sender(id_class: str) -> Observed:
            target = {"foreign_org": b1["id"], "foreign_project": a2["id"]}.get(
                id_class, str(uuid.uuid4())
            )
            if id_class == "own":
                target = a1["id"]
            return send(
                base_url,
                method,
                f"{a1['base']}/upload-sessions/{target}{path_suffix}",
                subject=alpha["subject"],
                body=body,
            )

        return sender

    def snap() -> StateSnapshot:
        return snapshot(owner, tables, storage.digest)

    markers = issued_markers("foreign_org") + issued_markers("foreign_project")
    for suffix, method, body in (
        ("", "GET", None),
        ("/parts", "GET", None),
        ("/part-urls", "POST", b'{"part_numbers": [1]}'),
        ("/finalize", "POST", b'{"dataset_name": "idor-finalize"}'),
    ):
        template = (
            "/api/v1/organizations/{organization_id}/projects/{project_id}/upload-sessions/{upload_session_id}"
            + suffix
        )
        for id_class in ("foreign_org", "foreign_project"):
            verdicts.append(
                evaluate_cell(
                    method=method,
                    template=template + " [open session]",
                    slot="upload_session_id",
                    id_class=id_class,
                    role="organization_admin",
                    send=api_sender(suffix, method, body),
                    snapshot=snap,
                    markers=markers,
                    forbidden=[b1["key"], a2["key"], b1["upload_id"], a2["upload_id"]],
                )
            )
        if suffix != "/finalize":  # finalize of the own session would complete it
            verdicts.append(
                evaluate_positive_control(
                    method=method,
                    template=template + " [open session]",
                    slot="upload_session_id",
                    role="organization_admin",
                    send=api_sender(suffix, method, body),
                )
            )
    return verdicts


# -- Shown able to fail: real protections broken in the served app -----------------------


@contextlib.contextmanager
def _patched(targets: list[tuple[Any, str, Any]]) -> Iterator[None]:
    saved = [(obj, name, getattr(obj, name)) for obj, name, _new in targets]
    try:
        for obj, name, new in targets:
            setattr(obj, name, new)
        yield
    finally:
        for obj, name, old in saved:
            setattr(obj, name, old)


def _importers(original: Any) -> list[Any]:
    """Every loaded `app.*` module that holds `original` under its own name (a route module
    that did `from ... import get_dataset` calls it through its own global)."""
    name = original.__name__
    return [
        module
        for key, module in list(sys.modules.items())
        if key.startswith("app.") and getattr(module, name, None) is original
    ]


def fault_patches(name: str, tenants: dict[str, dict[str, Any]]) -> list[tuple[Any, str, Any]]:
    """The monkeypatch that breaks ONE real protection, in-process, in the app being served."""
    from sqlalchemy import select  # noqa: PLC0415

    import app.auth.membership_store as membership_store  # noqa: PLC0415
    import app.datasets.dataset_upload_store as upload_store  # noqa: PLC0415
    import app.datasets.direct_object_storage_upload_routes as upload_routes  # noqa: PLC0415
    from app.auth.rbac_middleware import Role  # noqa: PLC0415
    from app.auth.tenant_isolation_query_guards import execute_tenant_scoped  # noqa: PLC0415

    lookup = membership_store.lookup_org_role
    if name == "tenant-binding":
        # The role lookup no longer binds the membership to the PATH organization: a member of
        # any organization is admitted to every organization with its home role.
        def any_org_role(factory: Any, issuer: str, subject: str, organization_id: Any) -> Any:
            role = lookup(factory, issuer, subject, organization_id)
            for tenant in tenants.values():
                role = role or lookup(factory, issuer, subject, tenant["organization_id"])
            return role

        return [(membership_store, "lookup_org_role", any_org_role)]
    if name == "role-check":
        # Every active member is treated as an organization admin: the per-route role sets
        # are bypassed.
        def admin_for_all(factory: Any, issuer: str, subject: str, organization_id: Any) -> Any:
            role = lookup(factory, issuer, subject, organization_id)
            return None if role is None else Role.ORGANIZATION_ADMIN

        return [(membership_store, "lookup_org_role", admin_for_all)]
    if name == "dataset-project-filter":
        original: Any = upload_store.get_dataset

        def get_dataset_any_project(session: Any, context: Any, **kwargs: Any) -> Any:
            row = (
                execute_tenant_scoped(
                    session,
                    context.organization_id,
                    select(upload_store.Dataset).where(
                        upload_store.Dataset.id == kwargs["dataset_id"]
                    ),
                )
                .scalars()
                .one_or_none()
            )
            if row is not None:
                kwargs["project_id"] = row.project_id
            return original(session, context, **kwargs)

        return [(m, "get_dataset", get_dataset_any_project) for m in _importers(original)]
    if name == "upload-project-filter":
        original = upload_store.get_upload_session

        def upload_any_project(session: Any, context: Any, project_id: Any, sid: Any) -> Any:
            row = (
                execute_tenant_scoped(
                    session,
                    context.organization_id,
                    select(upload_store.DatasetUploadSession).where(
                        upload_store.DatasetUploadSession.id == sid
                    ),
                )
                .scalars()
                .one_or_none()
            )
            return original(session, context, row.project_id if row else project_id, sid)

        return [(m, "get_upload_session", upload_any_project) for m in _importers(original)]
    if name == "object-key-prefix":
        # The grant is signed for a key outside the acting tenant's own prefix (here: org B's
        # project prefix) -- the server-generated, tenant-prefixed key is no longer enforced.
        original = upload_routes.presign_part_urls
        bravo = tenants["bravo"]

        def presign_foreign_prefix(settings: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
            session_part = target.object_key.split("/uploads/", 1)[1]
            foreign = dataclasses.replace(
                target,
                object_key=(
                    f"tenants/{bravo['organization_id']}/projects/{bravo['project_id']}"
                    f"/uploads/{session_part}"
                ),
            )
            return original(settings, foreign, *args, **kwargs)

        return [(upload_routes, "presign_part_urls", presign_foreign_prefix)]
    if name == "github-upstream-answers":
        # The cause of both UNROUTABLE_UPSTREAM entries is removed: GitHub now ANSWERS (a typed
        # access denial, 404) instead of being unroutable, so no own cell answers 502 and each
        # entry is hit by 0 cells -- both entries must turn RED.
        from app.target_connectors import github_branch_ref_routes as ref_routes  # noqa: PLC0415
        from app.target_connectors import (  # noqa: PLC0415
            github_source_snapshot_routes as snap_routes,
        )
        from app.target_connectors.github_app_token_read_only_secret_integration import (  # noqa: PLC0415
            GitHubRepositoryAccessDeniedError,
        )

        def github_answers(*_args: Any, **_kwargs: Any) -> Any:
            raise GitHubRepositoryAccessDeniedError("repository_access_denied")

        return [
            (ref_routes, "resolve_project_github_ref", github_answers),
            (snap_routes, "capture_and_create_github_source_snapshot", github_answers),
        ]
    if name == "legacy-ingestion-watermark":
        # The pre-F3 seed (certifier RETURN B1): ingestion rows hand-written with
        # `watermark_json = {}` instead of the store's shape, so every own read and run dies on
        # `watermark["parts"]` with a 500 -- each of those own cells must now be RED. Rows seeded
        # during the fault (the /run disposables) are legacy too; `fault_state` swaps the
        # standing ids for legacy rows and back (a final ingestion row is immutable in the DB).
        return [(sys.modules[__name__], "seed_ingestion", legacy_seed_ingestion)]
    raise IdorSuiteError(f"unknown fault {name!r}")


@contextlib.contextmanager
def fault_state(name: str, owner: Engine, tenants: dict[str, dict[str, Any]]) -> Iterator[None]:
    """Stored state a fault needs besides its in-process patch, restored afterwards."""
    if name != "legacy-ingestion-watermark":
        yield
        return
    saved = []
    with owner.begin() as conn:
        for name_, tenant in tenants.items():
            for key, project in (("ids", "project_id"), ("ids_project2", "project2_id")):
                ids = tenant[key]
                saved.append((ids, ids["dataset_source_ingestion"]))
                ids["dataset_source_ingestion"] = legacy_seed_ingestion(
                    conn,
                    tenant,
                    tenant[project],
                    ids["ingestion_source_connection"],
                    f"{name_}-{key}-legacy",
                )
    legacy = [ids["dataset_source_ingestion"] for ids, _row in saved]
    try:
        yield
    finally:
        for ids, row_id in saved:
            ids["dataset_source_ingestion"] = row_id
        # The legacy rows go too (only UPDATE of a final row is guarded; DELETE is not), so a
        # later run over these connections never lists a row the store could not have written.
        # The disposables the fault seeded live in their own throwaway projects.
        with owner.begin() as conn:
            conn.execute(
                text("DELETE FROM dataset_source_ingestions WHERE id = ANY(:ids)"),
                {"ids": legacy},
            )


_ORG_ROUTE = "/api/v1/organizations/{organization_id}"
#: fault -> (route-verbs of the matrix it is checked on, whether the storage layer runs).
FAULTS: dict[str, tuple[frozenset[tuple[str, str]], bool]] = {
    "tenant-binding": (
        frozenset(
            {
                ("GET", _ORG_ROUTE + "/artifacts"),
                ("GET", _ORG_ROUTE + "/projects/{project_id}/datasets"),
                ("GET", _ORG_ROUTE + "/projects/{project_id}"),
            }
        ),
        False,
    ),
    "role-check": (
        frozenset(
            {
                ("POST", _ORG_ROUTE + "/artifacts"),
                ("PATCH", _ORG_ROUTE + "/projects/{project_id}"),
            }
        ),
        False,
    ),
    "dataset-project-filter": (
        frozenset(
            {
                ("GET", _ORG_ROUTE + "/projects/{project_id}/datasets/{dataset_id}"),
                ("GET", _ORG_ROUTE + "/projects/{project_id}/datasets/{dataset_id}/issues"),
            }
        ),
        False,
    ),
    "upload-project-filter": (frozenset(), True),
    "object-key-prefix": (frozenset(), True),
    "github-upstream-answers": (
        frozenset(
            {
                (
                    "POST",
                    _ORG_ROUTE + "/projects/{project_id}/target-connections/github-resolve-ref",
                ),
                (
                    "POST",
                    _ORG_ROUTE
                    + "/projects/{project_id}/target-connections/{connection_id}"
                    + "/github-source-snapshot",
                ),
            }
        ),
        False,
    ),
    "legacy-ingestion-watermark": (
        frozenset(
            {
                (
                    "GET",
                    _ORG_ROUTE
                    + "/projects/{project_id}/dataset-sources/{connection_id}/ingestions",
                ),
                (
                    "GET",
                    _ORG_ROUTE
                    + "/projects/{project_id}/dataset-sources/{connection_id}"
                    + "/ingestions/{ingestion_id}",
                ),
                (
                    "POST",
                    _ORG_ROUTE
                    + "/projects/{project_id}/dataset-sources/{connection_id}"
                    + "/ingestions/{ingestion_id}/run",
                ),
            }
        ),
        False,
    ),
}


#: Faults whose RED count is exact: the legacy seed reddens exactly the 33 own ingestion cells
#: (9 GET list + 12 GET item + 12 POST run); GitHub answering reddens at least both table entries
#: and is checked by `unroutable_upstream_problems`, so only its floor is implied by RED > 0.
FAULT_EXACT_RED: dict[str, int] = {"legacy-ingestion-watermark": 33}


def run_fault(
    name: str,
    base_url: str,
    owner: Engine,
    tenants: dict[str, dict[str, Any]],
    roles: dict[tuple[str, str], frozenset[str]],
    storage: Storage,
) -> tuple[int, int]:
    """(cells, RED cells) of the fault's subset with that one protection broken."""
    routes, with_storage = FAULTS[name]
    with _patched(fault_patches(name, tenants)), fault_state(name, owner, tenants):
        verdicts: list[CellVerdict] = []
        if routes:
            report = run_live_matrix(
                base_url, owner, tenants, roles, storage.digest, only=lambda m, t: (m, t) in routes
            )
            verdicts += report.verdicts
            verdicts += unroutable_upstream_problems(report.verdicts, routes)
        if with_storage:
            try:
                verdicts += run_storage_layer(base_url, owner, tenants, storage)
            except IdorSuiteError as exc:
                verdicts.append(
                    CellVerdict("S3", name, "-", "-", "-", 0, (f"storage layer refused: {exc}",))
                )
    return len(verdicts), sum(1 for v in verdicts if not v.passed)


@contextlib.contextmanager
def live_environment(
    storage: Storage | None = None,
) -> Iterator[tuple[str, Engine, dict[str, dict[str, Any]]]]:
    migration_url = required_env("SOVRA_DATABASE_URL")
    app_password = required_env("SOVRA_APP_DB_PASSWORD")
    migrate(migration_url)
    owner = create_engine(migration_url)
    try:
        tenants = seed_tenants(owner)
        seed_kinds(owner, tenants)
        if storage is not None:
            seed_objects(owner, storage)
        extra = storage.env() if storage is not None else {}
        with serve_real_app(app_role_url(migration_url, app_password), extra) as base_url:
            yield base_url, owner, tenants
    finally:
        owner.dispose()


def main() -> None:
    with object_storage() as storage, live_environment(storage) as (base_url, owner, tenants):
        alpha = tenants["alpha"]
        own = send(
            base_url,
            "GET",
            f"/api/v1/organizations/{alpha['organization_id']}/projects/{alpha['project_id']}",
            subject=alpha["subject"],
        )
        if own.status != 200:
            raise IdorSuiteError(f"the own project is not served ({own.status}): no live app")
        app = SERVED_APP[0]
        sys.path.insert(0, str(ROOT / "tests" / "tasks"))
        import test_ftf_0103a as t0103a  # noqa: PLC0415
        from idor_suite import guard_roles  # noqa: PLC0415

        roles = guard_roles(app, t0103a._flatten_routes)
        drift = sorted(set(roles) ^ set(ROUTE_REGISTRY))
        if drift:
            # The live surface and the registry must match here too, not only in the no-DB
            # gate: a route this run cannot see is a route it cannot drive.
            raise IdorSuiteError(f"registry differs from the served app: {drift[:5]}")
        started = time.monotonic()
        report = run_live_matrix(base_url, owner, tenants, roles, storage.digest)
        report.verdicts += run_storage_layer(base_url, owner, tenants, storage)
        report.verdicts += unroutable_upstream_problems(report.verdicts)
        report.verdicts += [
            CellVerdict("-", "evidence invariant", "-", "-", "-", 0, (problem,))
            for problem in evidence_problems(report.verdicts)
        ]
        elapsed = time.monotonic() - started
        out_dir = os.environ.get("SOVRA_IDOR_EVIDENCE_DIR")
        path = Path(out_dir) / "ftf-1504-idor-evidence.json" if out_dir else None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        write_evidence(report, path)
        fault_rows = []
        for name in FAULTS:
            cells, red = run_fault(name, base_url, owner, tenants, roles, storage)
            fault_rows.append((name, cells, red))
        failed = [v for v in report.verdicts if not v.passed]
        by_class: dict[str, int] = {}
        for v in report.verdicts:
            by_class[v.id_class] = by_class.get(v.id_class, 0) + 1
        print(f"cells: {len(report.verdicts)} failed: {len(failed)} ({elapsed:.0f}s)")
        print("cells by class:", json.dumps(by_class, sort_keys=True))
        print(f"route-verbs driven: {len({(v.method, v.template) for v in report.verdicts})}")
        print(f"not applicable (foreign_project on a leaf project): {len(report.not_applicable)}")
        for (method, template), entry in UNROUTABLE_UPSTREAM.items():
            print(
                "UNROUTABLE_UPSTREAM",
                method,
                template,
                entry.status,
                entry.code,
                f"x{entry.cells} --",
                entry.reason,
            )
        print("outbound attempts this run, by destination:", json.dumps(OUTBOUND, sort_keys=True))
        for method, template, reason in report.not_driven:
            print("NOT DRIVEN", method, template, reason)
        for v in failed:
            print("FAIL", v.method, v.template, v.slot, v.id_class, v.role, v.status, v.problems)
        print("fault -> RED (each must be RED; the clean run above is the GREEN baseline):")
        for name, cells, red in fault_rows:
            print(f"FAULT {name}: {red}/{cells} cells RED -> {'RED' if red else 'GREEN (BAD)'}")
        # A fault whose exact RED count is known is asserted exactly, so a partial regression
        # (e.g. only the list cells turning RED) cannot pass as "RED".
        inexact = [
            (n, red, FAULT_EXACT_RED[n])
            for n, _c, red in fault_rows
            if n in FAULT_EXACT_RED and red != FAULT_EXACT_RED[n]
        ]
        for name, red, want in inexact:
            print(f"FAULT {name}: {red} RED cells, exactly {want} required")
        if failed or report.not_driven or inexact or any(red == 0 for _n, _c, red in fault_rows):
            sys.exit(1)


if __name__ == "__main__":
    main()
