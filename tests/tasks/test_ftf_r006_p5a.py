#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload,override"
"""FTF-R006-P5a -- review queue, item, response, reconcile and reviewer-sync routes: the checks
that need no server.

The real-stack proof (argilla-server 2.8.0, PostgreSQL 16 as `sovra_app`, SeaweedFS, OpenBao,
real uvicorn with the real session resolver and membership lookup) is
`tests/integration/test_argilla_review_queue_routes.py`. This script pins, without I/O beyond
a loopback fake Argilla server:

  A  wiring: `create_app()` registers `build_review_queue_router` with the ONE real resolver and
     role lookup; exactly the seven operations, each behind `require_role` (admin for reconcile
     and reviewer sync)
  B  contract: `ERROR_STATUS` == `x-review-queue-error-status` (05-interface.yaml), every
     review-queue store code covered, outages 503, no 2xx
  C  identity from the session only and request shape, before any database call
  H  the routes end to end over FTF-R006-P2's SQLite + real-socket fake Argilla world: queue
     creation / replay / refusals, reads and cross-project 404, items with text read from Argilla
     and masked by the FTF-H011 rule, responses with the reviewer's convergence (identity,
     membership, pending revocation) and version conflicts, reconcile and reviewer sync with
     every outcome, outages as 503
Run: python3 tests/tasks/test_ftf_r006_p5a.py
"""

from __future__ import annotations

import ast
import contextlib
import json
import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_r006_p2 as P2T  # noqa: E402
import test_ftf_r006_p3 as P3T  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from packages.integrations.argilla.client import (  # noqa: E402
    ArgillaConflictError,
    ArgillaRejectedError,
    ArgillaUnavailableError,
)
from packages.litellm_client.secret_manager_integration import SecretNotFoundError  # noqa: E402
from sqlalchemy import text  # noqa: E402

import app.reviews.argilla_identity_store as identities  # noqa: E402
import app.reviews.review_queue_routes as qr  # noqa: E402
import app.reviews.review_queue_store as qstore  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.datasets.dataset_mapping_store import MappingStoreError  # noqa: E402
from app.datasets.dataset_upload_store import DatasetNotFoundError  # noqa: E402
from app.reviews.review_export_routes import ArgillaEndpoint, OwnerApiError  # noqa: E402

CID = "FTF-R006-P5a"
FAILURES: list[str] = []
CHECKS = 0
CONTRACT = ROOT / "packages" / "contracts" / "openapi" / "05-interface.yaml"
MAIN = ROOT / "apps" / "api" / "app" / "main.py"
BASE = "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews"
ISSUER = P2T.ISSUER
ORG = uuid.UUID("22222222-2222-2222-2222-222222222222")


def check(section: str, description: str, condition: bool) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {section}: {description}")


# -------------------------------------------------------------------------------- A wiring


def test_a_wiring() -> None:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "build_review_queue_router"
    ]
    check("A", "create_app() calls build_review_queue_router exactly once", len(calls) == 1)
    if calls:
        kw = {k.arg: k.value for k in calls[0].keywords}
        check(
            "A",
            "... with the ONE real resolver and role lookup",
            set(kw) == {"principal_resolver", "role_lookup"}
            and all(isinstance(v, ast.Name) and v.id == k for k, v in kw.items()),
        )
        create_app = next(
            n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "create_app"
        )
        check(
            "A",
            "... included in the app inside create_app()",
            any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "include_router"
                and n.args
                and n.args[0] is calls[0]
                for n in ast.walk(create_app)
            ),
        )
    router = qr.build_review_queue_router(lambda: None)
    ops = sorted((m, r.path) for r in router.routes if isinstance(r, APIRoute) for m in r.methods)
    expected = sorted(
        [
            ("POST", BASE),
            ("GET", BASE),
            ("GET", BASE + "/{queue_id}"),
            ("GET", BASE + "/{queue_id}/items"),
            ("POST", BASE + "/{queue_id}/responses"),
            ("POST", BASE + "/{queue_id}/reconcile"),
            ("POST", BASE + "/reviewers/sync"),
        ]
    )
    check("A", f"exactly the seven operations: {ops}", ops == expected)
    for route in router.routes:
        names = {getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies}
        check(
            "A",
            f"{sorted(route.methods)} {route.path} is behind require_role",
            any("require_role" in n for n in names),
        )
    check(
        "A",
        "admin roles are workspace/organization admin",
        qr.ADMIN_ROLES == frozenset({Role.WORKSPACE_ADMIN, Role.ORGANIZATION_ADMIN}),
    )


# ------------------------------------------------------------------------------ B contract


def test_b_contract() -> None:
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    check(
        "B",
        "the contract declares every code and status",
        contract.get("x-review-queue-error-status") == dict(qr.ERROR_STATUS),
    )
    check("B", "every review-queue store code has a status", qstore.CODES <= set(qr.ERROR_STATUS))
    for code in (
        "argilla_unavailable",
        "argilla_not_configured",
        "argilla_credential_unavailable",
        "source_unreadable",
        "storage_not_configured",
    ):
        check("B", f"{code} is 503", qr.ERROR_STATUS[code] == 503)
    check(
        "B",
        "reviewer refusals are 403",
        qr.ERROR_STATUS["reviewer_not_authorized"] == 403
        and qr.ERROR_STATUS["reviewer_revoked"] == 403,
    )
    check(
        "B",
        "missing resources are 404",
        {c for c, s in qr.ERROR_STATUS.items() if s == 404}
        == {"not_found", "queue_not_found", "review_item_not_found", "dataset_not_found"},
    )
    check("B", "no code is 2xx", all(s >= 400 for s in qr.ERROR_STATUS.values()))
    for variant in (
        "NOT_FOUND",
        " not_found",
        "Invalid_Body",
        "Reviewer_Revoked",
        "Request_too_large",
        "Argilla_Unavailable",
    ):
        check("B", f"_status_for({variant!r}) is exact-match (409)", qr._status_for(variant) == 409)
    paths = contract["paths"]
    for path, methods in (
        (BASE, {"post", "get"}),
        (BASE + "/{queue_id}", {"get"}),
        (BASE + "/{queue_id}/items", {"get"}),
        (BASE + "/{queue_id}/responses", {"post"}),
        (BASE + "/{queue_id}/reconcile", {"post"}),
        (BASE + "/reviewers/sync", {"post"}),
    ):
        check("B", f"{path} declares {sorted(methods)}", methods <= set(paths.get(path, {})))
    body = contract["components"]["schemas"].get("ReviewResponseRequest", {})
    check(
        "B",
        "a response body names no person",
        set(body.get("properties", {}))
        == {"record_id", "decision", "rationale", "expected_version"}
        and body.get("additionalProperties") is False,
    )
    response = qr._error("Not_Found")
    check(
        "B",
        "an unknown code is a 500 internal_error",
        (response.status_code, json.loads(response.body)) == (500, {"detail": "internal_error"}),
    )


# --------------------------------------------------------------------- C identity (HTTP)


class Exploding:
    calls = 0

    def __call__(self) -> Any:
        type(self).calls += 1
        raise AssertionError("the database was reached")


def _bare_client(roles: dict[str, Role]) -> TestClient:
    def resolver(request: Any) -> AuthenticatedPrincipal | None:
        token = request.cookies.get("sovra_session")
        return None if token is None else AuthenticatedPrincipal(issuer=ISSUER, subject=token)

    def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return roles.get(subject) if organization_id == ORG else None

    app = FastAPI()
    app.include_router(
        qr.build_review_queue_router(
            Exploding(),
            principal_resolver=resolver,
            role_lookup=lookup,
            openbao_factory=lambda: None,
            storage_factory=lambda: None,
            argilla_policy_factory=lambda: None,
        )
    )
    return TestClient(app, raise_server_exceptions=False)


def test_c_identity() -> None:
    client = _bare_client(
        {"ml": Role.ML_ENGINEER, "viewer": Role.VIEWER, "admin": Role.WORKSPACE_ADMIN}
    )
    project, queue = uuid.uuid4(), uuid.uuid4()
    base = BASE.format(organization_id=ORG, project_id=project)
    Exploding.calls = 0

    def post(who: str | None, path: str, body: Any) -> Any:
        client.cookies.clear()
        if who is not None:
            client.cookies.set("sovra_session", who)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return client.post(path, content=raw, headers={"Content-Type": "application/json"})

    ok = {"record_id": "r", "decision": "accept", "expected_version": 0}
    for field in (
        "issuer",
        "subject",
        "actor_id",
        "identity_id",
        "reviewer",
        "user_id",
        "created_by",
    ):
        r = post("ml", f"{base}/{queue}/responses", dict(ok, **{field: "someone"}))
        check(
            "C",
            f"a response naming `{field}` is 400 invalid_body",
            (r.status_code, r.json()) == (400, {"detail": "invalid_body"}),
        )
    for bad in (
        {"record_id": "r", "decision": "accept"},
        dict(ok, expected_version="0"),
        dict(ok, decision=1),
        dict(ok, rationale=None),
        dict(ok, record_id=7),
        [ok],
        b"{",
    ):
        r = post("ml", f"{base}/{queue}/responses", bad)
        check("C", f"malformed response {bad!r:.50} -> 400", r.status_code == 400)
    for bad in (
        {},
        {"dataset_id": str(uuid.uuid4()), "x": 1},
        {"dataset_id": "nope"},
        {"dataset_id": 5},
        {"dataset_id": str(uuid.uuid4()).upper()},
    ):
        r = post("ml", base, bad)
        check("C", f"malformed queue body {bad!r:.60} -> 400", r.status_code == 400)
    r = post("ml", base, b"x" * (17 * 1024))
    check("C", "an oversize body is 413", r.status_code == 413)
    filler = 16 * 1024 - len(json.dumps({"dataset_id": ""}, separators=(",", ":")))
    raw = json.dumps({"dataset_id": "x" * filler}, separators=(",", ":")).encode()
    check(
        "C",
        "a body of exactly the limit is not 413",
        len(raw) == 16 * 1024 and post("ml", base, raw).status_code != 413,
    )
    check(
        "C",
        "no session is 401",
        post(None, base, {"dataset_id": str(uuid.uuid4())}).status_code == 401,
    )
    for who, path, body in (
        ("viewer", base, {"dataset_id": str(uuid.uuid4())}),
        ("viewer", f"{base}/{queue}/responses", ok),
        ("ml", f"{base}/{queue}/reconcile", {}),
        ("ml", f"{base}/reviewers/sync", {}),
    ):
        r = post(who, path, body)
        check(
            "C",
            f"{who} on {path[-20:]} -> 403",
            (r.status_code, r.json()) == (403, {"detail": "role_not_authorized"}),
        )
    client.cookies.set("sovra_session", "viewer")
    check("C", "a viewer may not read queues", client.get(base).status_code == 403)
    client.cookies.set("sovra_session", "ml")
    for query in ("limit=0", "limit=201", "limit=x", "limit=%C2%B2", "after=nope"):
        check("C", f"queues ?{query} -> 400", client.get(f"{base}?{query}").status_code == 400)
    for query in ("limit=0", "limit=51", "after_position=-1", "after_position=x"):
        check(
            "C",
            f"items ?{query} -> 400",
            client.get(f"{base}/{queue}/items?{query}").status_code == 400,
        )
    check(
        "C",
        "queues ?limit=200 is accepted (reaches the database)",
        client.get(f"{base}?limit=200").status_code == 500,
    )
    check(
        "C",
        "items ?limit=50 is accepted (reaches the database)",
        client.get(f"{base}/{queue}/items?limit=50").status_code == 500,
    )
    r = client.get(f"{base}?limit=1")
    check(
        "C",
        "the query parse error names the parameter",
        client.get(f"{base}?after=x").json() == {"detail": "invalid_after"}
        and client.get(f"{base}?limit=x").json() == {"detail": "invalid_limit"},
    )
    del r
    before = Exploding.calls
    del before


# ------------------------------------------------------------------- H routes end to end

H_DDL = """
ALTER TABLE argilla_review_scopes ADD COLUMN component_binding_id UUID;
ALTER TABLE argilla_review_scopes ADD COLUMN argilla_workspace_name VARCHAR(64);
DROP TABLE review_queues;
CREATE TABLE review_queues (
  id UUID PRIMARY KEY DEFAULT (gen_uuid()), organization_id UUID NOT NULL, project_id UUID NOT NULL,
  dataset_id UUID NOT NULL, dataset_name VARCHAR(200) NOT NULL, dataset_purpose VARCHAR(32) NOT NULL,
  dataset_version INTEGER NOT NULL, dataset_sha256 VARCHAR(64) NOT NULL, scope_id UUID NOT NULL,
  argilla_dataset_id VARCHAR(36), argilla_dataset_name VARCHAR(64) NOT NULL, quality_report_id UUID NOT NULL,
  quality_report_sha256 VARCHAR(64) NOT NULL, excluded_positions_sha256 VARCHAR(64) NOT NULL,
  queue_snapshot_sha256 VARCHAR(64) NOT NULL, record_count INTEGER NOT NULL, schema_version VARCHAR(16) NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'building', created_by VARCHAR(200) NOT NULL,
  created_at TSTZ NOT NULL DEFAULT (now()), updated_at TSTZ,
  UNIQUE (organization_id, project_id, dataset_id));
"""
sqlite3.register_converter("TSTZ", lambda b: datetime.fromisoformat(b.decode()))
ROLES: dict[str, Role] = {}


class Harness:
    """The real router over one `P2T.Env`. The certified collaborators of other modules are
    substituted by name in `review_queue_routes` (the P2/P3 convention); the queue store runs
    for real against SQLite and the fake Argilla server; the identity store is a recording fake
    so every branch of the route's convergence is reachable."""

    _NAMES = (
        "execute_tenant_scoped",
        "tenant_scoped_session_for",
        "get_dataset",
        "dataset_visibility",
        "resolve_approved_mapping",
        # FTF-LOOP2N-1-F2: the binding is read in the session and resolved after it closes.
        "read_org_binding",
        "read_scope_binding",
        "endpoint_of",
        "require_binding_unchanged",
    )
    _ID_NAMES = (
        "ensure_review_scope",
        "ensure_reviewer_identity",
        "sync_workspace_membership",
        "revocation_pending",
        "revoke_reviewer_identity",
        "_identity_row",
    )

    def __init__(self, env: Any, *, storage: bool = True) -> None:
        self.env = env
        env.engine.raw_connection().driver_connection.executescript(H_DDL)
        self.binding = uuid.uuid4()
        env.sql(
            "UPDATE argilla_review_scopes SET component_binding_id = :b, argilla_workspace_name = 'ws'",
            b=self.binding,
        )
        self.saved = {n: getattr(qr, n) for n in self._NAMES}
        self.id_saved = {n: getattr(identities, n) for n in self._ID_NAMES}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reveal = True
        self.visible = True
        self.mapping_error: str | None = None
        self.owner_error: str | None = None
        self.tenant_error = False
        self.revoked: set[str] = set()
        self.pending: set[str] = set()
        self.sync_error: Exception | None = None
        self.ensure_error: Exception | None = None
        self.scope_error: Exception | None = None
        h = self
        port = env.server.port

        def passthrough(
            session: Any, organization_id: Any, statement: Any, params: Any = None
        ) -> Any:
            if h.tenant_error:
                raise TenantContextError("no tenant")
            if organization_id != env.org:
                raise AssertionError("a route statement was scoped to the wrong organization")
            raw = statement.text if hasattr(statement, "text") else str(statement)
            sql, bound = P3T._sql_for_sqlite(raw, params or {})
            return session.execute(text(sql), bound)

        @contextlib.contextmanager
        def scoped(factory: Any, context: Any) -> Any:
            if context.organization_id != env.org:
                raise AssertionError("a route session was opened for the wrong organization")
            with P3T.store_scoped(env)(factory, context.organization_id) as session:
                yield session

        def visibility(session: Any, context: Any, **kw: Any) -> Any:
            h.calls.append(("visibility", kw))
            if not h.visible:
                raise MappingStoreError("dataset_not_found")
            return (kw["role"] in ("workspace_admin", "organization_admin"), h.reveal)

        def get_dataset(session: Any, context: Any, **kw: Any) -> Any:
            if not h.visible:
                raise DatasetNotFoundError("x")
            return SimpleNamespace(purpose=env.purpose)

        def mapping(session: Any, context: Any, **kw: Any) -> Any:
            h.calls.append(("mapping", kw))
            if h.mapping_error is not None:
                raise MappingStoreError(h.mapping_error)
            return SimpleNamespace(mapping=env.mapping)

        policy = env.owner_client.transport._policy

        def endpoint() -> ArgillaEndpoint:
            if h.owner_error is not None:
                raise OwnerApiError(h.owner_error)
            return ArgillaEndpoint(
                self.binding, f"http://127.0.0.1:{port}", policy, env.server.owner_key
            )

        def org_binding(session: Any, context: Any) -> Any:
            h.calls.append(("org_endpoint", {}))
            return SimpleNamespace(scope_id=None)

        def scope_binding(session: Any, context: Any, **kw: Any) -> Any:
            h.calls.append(("scope_endpoint", kw))
            return SimpleNamespace(scope_id=kw["scope_id"])

        def resolve(binding: Any, **_kw: Any) -> Any:
            return endpoint()

        def unchanged(session: Any, context: Any, binding: Any) -> None:
            return None

        qr.execute_tenant_scoped = passthrough
        qr.tenant_scoped_session_for = scoped
        qr.get_dataset = get_dataset
        qr.dataset_visibility = visibility
        qr.resolve_approved_mapping = mapping
        qr.read_org_binding = org_binding
        qr.read_scope_binding = scope_binding
        qr.endpoint_of = resolve
        qr.require_binding_unchanged = unchanged

        def identity_of(subject: str) -> Any:
            rows = env.sql(
                "SELECT id, argilla_user_id, credential_secret_ref, status FROM argilla_reviewer_identities WHERE subject = :s",
                s=subject,
            )
            if not rows:
                return None
            r = rows[0]
            return identities.ReviewerIdentityRecord(
                r[0], env.org, ISSUER, subject, r[1], r[2], r[3]
            )

        def ensure_scope(factory: Any, **kw: Any) -> Any:
            h.calls.append(("ensure_scope", kw))
            if h.scope_error is not None:
                raise h.scope_error
            return SimpleNamespace(id=env.scope_id)

        def ensure_identity(factory: Any, **kw: Any) -> Any:
            h.calls.append(("ensure_identity", kw))
            if h.ensure_error is not None:
                raise h.ensure_error
            if kw["subject"] in h.revoked:
                raise identities.ReviewerIdentityRevokedError("revoked")
            found = identity_of(kw["subject"])
            if found is None:
                env.reviewer(kw["subject"], member=False, scoped=False)
                found = identity_of(kw["subject"])
            return found

        def sync(factory: Any, **kw: Any) -> None:
            h.calls.append(("sync", kw))
            if h.sync_error is not None:
                raise h.sync_error
            identity = kw["identity"]
            env.sql("DELETE FROM argilla_workspace_members WHERE identity_id = :i", i=identity.id)
            if kw["role"] is not None:
                try:
                    env.owner_client.add_workspace_user(env.workspace.id, identity.argilla_user_id)
                except ArgillaConflictError:
                    pass  # already a member: the idempotent outcome the real store reads it as
                env.sql(
                    "INSERT INTO argilla_workspace_members (organization_id, scope_id, identity_id, status) VALUES (:o, :s, :i, 'active')",
                    o=env.org,
                    s=kw["scope"].id,
                    i=identity.id,
                )

        def pending(factory: Any, **kw: Any) -> bool:
            h.calls.append(("pending", kw))
            row = env.sql(
                "SELECT subject FROM argilla_reviewer_identities WHERE id = :i", i=kw["identity_id"]
            )
            return bool(row) and row[0][0] in h.pending

        def revoke(factory: Any, **kw: Any) -> None:
            h.calls.append(("revoke", kw))
            h.pending.discard(kw["subject"])

        def identity_row(session: Any, org: Any, issuer: str, subject: str) -> Any:
            h.calls.append(("identity_row", {"subject": subject}))
            return identity_of(subject)

        identities.ensure_review_scope = ensure_scope
        identities.ensure_reviewer_identity = ensure_identity
        identities.sync_workspace_membership = sync
        identities.revocation_pending = pending
        identities.revoke_reviewer_identity = revoke
        identities._identity_row = identity_row
        env.secret_refs.setdefault("owner", env.server.owner_key)

        def resolver(request: Any) -> AuthenticatedPrincipal | None:
            token = request.cookies.get("sovra_session")
            return None if token is None else AuthenticatedPrincipal(issuer=ISSUER, subject=token)

        def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
            return ROLES.get(subject) if organization_id == env.org else None

        settings = SimpleNamespace(client=lambda: object(), bucket="b")
        app = FastAPI()
        app.include_router(
            qr.build_review_queue_router(
                env.factory,
                principal_resolver=resolver,
                role_lookup=lookup,
                openbao_factory=lambda: SimpleNamespace(),
                storage_factory=(lambda: settings) if storage else (lambda: None),
                argilla_policy_factory=lambda: policy,
            )
        )
        self.client = TestClient(app, raise_server_exceptions=False)

    def close(self) -> None:
        for n, v in self.saved.items():
            setattr(qr, n, v)
        for n, v in self.id_saved.items():
            setattr(identities, n, v)

    def url(self, *rest: Any, project: Any = None) -> str:
        base = BASE.format(organization_id=self.env.org, project_id=project or self.env.project)
        return "/".join([base, *[str(r) for r in rest]])

    def post(self, who: str, path: str, body: Any) -> Any:
        # Every write also claims another identity in headers; only the session counts.
        self.client.cookies.set("sovra_session", who)
        return self.client.post(
            path,
            json=body,
            headers={
                "X-Sovra-Subject": "spoofed",
                "X-Forwarded-User": "spoofed",
                "X-Actor-Id": "spoofed",
            },
        )

    def get(self, who: str, path: str) -> Any:
        self.client.cookies.set("sovra_session", who)
        return self.client.get(path)

    def named(self, name: str) -> list[dict[str, Any]]:
        return [kw for n, kw in self.calls if n == name]


@contextlib.contextmanager
def harness(records: int = 3, **kw: Any) -> Any:
    ROLES.clear()
    ROLES.update({"ml": Role.ML_ENGINEER, "admin": Role.WORKSPACE_ADMIN, "viewer": Role.VIEWER})
    with P2T.env_of(records=records) as env:
        h = Harness(env, **kw)
        try:
            yield env, h
        finally:
            h.close()


def test_h_queues() -> None:
    with harness(records=3) as (env, h):
        body = {"dataset_id": str(env.dataset_id)}
        r = h.post("ml", h.url(), body)
        q = r.json()
        check(
            "H",
            f"create -> 201 ready ({r.status_code} {r.text[:120]})",
            r.status_code == 201 and q["status"] == "ready" and q["replayed"] is False,
        )
        check("H", "the creator is the session subject", q["created_by"] == "ml")
        check(
            "H",
            "ids are strings, the record count is the dataset's",
            q["project_id"] == str(env.project)
            and q["dataset_id"] == str(env.dataset_id)
            and q["record_count"] == 3,
        )
        check(
            "H",
            "the scope is ensured on the org binding with the owner client",
            [c["component_binding_id"] for c in h.named("ensure_scope")] == [h.binding]
            and h.named("ensure_scope")[0]["project_id"] == env.project,
        )
        check(
            "H",
            "the mapping is the dataset's approved one for its own purpose",
            h.named("mapping")[0]["dataset_id"] == env.dataset_id
            and h.named("mapping")[0]["purpose"] == "training"
            and h.named("mapping")[0]["include_held_out"] is True,
        )
        check(
            "H",
            "visibility is asked for the caller's role",
            h.named("visibility")[0]["role"] == "ml_engineer",
        )
        again = h.post("admin", h.url(), body)
        check(
            "H",
            "the same dataset again -> 200 replayed, same queue, nothing resolved",
            again.status_code == 200
            and again.json()["replayed"] is True
            and again.json()["id"] == q["id"]
            and len(h.named("ensure_scope")) == 1,
        )
        got = h.get("ml", h.url(q["id"]))
        check(
            "H",
            "get one -> 200",
            got.status_code == 200 and got.json()["id"] == q["id"] and "replayed" not in got.json(),
        )
        missing = h.get("ml", h.url(uuid.uuid4()))
        check(
            "H",
            "a missing queue is 404 not_found",
            (missing.status_code, missing.json()) == (404, {"detail": "not_found"}),
        )
        other = h.get("ml", h.url(q["id"], project=uuid.uuid4()))
        check(
            "H",
            "another project's path is byte-identical to a missing queue",
            (other.status_code, other.content) == (missing.status_code, missing.content),
        )
        listed = h.get("ml", h.url()).json()
        check(
            "H",
            "the list holds the queue",
            [i["id"] for i in listed["items"]] == [q["id"]] and listed["next_after"] is None,
        )
        check(
            "H",
            "another project's list is empty",
            h.get("ml", h.url(project=uuid.uuid4())).json() == {"items": [], "next_after": None},
        )
        second = uuid.uuid4()
        env.sql(
            "INSERT INTO review_queues (id, organization_id, project_id, dataset_id, dataset_name, dataset_purpose, dataset_version, dataset_sha256, scope_id, argilla_dataset_name, quality_report_id, quality_report_sha256, excluded_positions_sha256, queue_snapshot_sha256, record_count, schema_version, status, created_by, created_at) VALUES (:i, :o, :p, :d, 'x', 'training', 1, :h, :s, 'x', :q, :h, :h, :h, 1, 'v', 'ready', 'seed', :t)",
            i=second,
            o=env.org,
            p=env.project,
            d=uuid.uuid4(),
            h="0" * 64,
            s=env.scope_id,
            q=uuid.uuid4(),
            t=datetime(2026, 1, 1).isoformat() + "+00:00",
        )
        page = h.get("ml", h.url() + "?limit=1").json()
        nxt = h.get("ml", h.url() + f"?limit=1&after={page['next_after']}").json()
        check(
            "H",
            "queues page by id",
            len(page["items"]) == 1
            and page["next_after"] == page["items"][0]["id"]
            and [i["id"] for i in page["items"] + nxt["items"]] == sorted([q["id"], str(second)]),
        )
        h.tenant_error = True
        for label, resp in (
            ("list", h.get("ml", h.url())),
            ("get", h.get("ml", h.url(q["id"]))),
            ("create", h.post("ml", h.url(), body)),
            ("items", h.get("ml", h.url(q["id"], "items"))),
            (
                "respond",
                h.post(
                    "ml",
                    h.url(q["id"], "responses"),
                    {"record_id": "r", "decision": "accept", "expected_version": 0},
                ),
            ),
            ("reconcile", h.post("admin", h.url(q["id"], "reconcile"), {})),
            ("sync", h.post("admin", h.url("reviewers", "sync"), {})),
        ):
            check(
                "H",
                f"a refused tenant context on {label} is 404",
                (resp.status_code, resp.json()) == (404, {"detail": "not_found"}),
            )
        h.tenant_error = False

    with harness(records=2) as (env, h):
        body = {"dataset_id": str(env.dataset_id)}
        for label, setup, status, code in (
            ("an invisible dataset", lambda: setattr(h, "visible", False), 404, "not_found"),
            (
                "no approved mapping",
                lambda: setattr(h, "mapping_error", "mapping_not_found"),
                409,
                "mapping_not_found",
            ),
            (
                "a revoked grant",
                lambda: setattr(h, "mapping_error", "purpose_not_authorized"),
                409,
                "grant_changed",
            ),
            (
                "another mapping refusal",
                lambda: setattr(h, "mapping_error", "critical_rows_unmapped"),
                409,
                "mapping_reapproval_required",
            ),
            (
                "no Argilla binding",
                lambda: setattr(h, "owner_error", "argilla_not_configured"),
                503,
                "argilla_not_configured",
            ),
            (
                "Argilla down at the scope",
                lambda: setattr(h, "scope_error", ArgillaUnavailableError("x")),
                503,
                "argilla_unavailable",
            ),
            (
                "Argilla refusing the scope",
                lambda: setattr(h, "scope_error", ArgillaRejectedError("x")),
                409,
                "argilla_rejected",
            ),
            (
                "a sealed source",
                lambda: setattr(env, "purpose", "held_out_evaluation"),
                409,
                "sealed_purpose_refused",
            ),
        ):
            setup()
            r = h.post("ml", h.url(), body)
            check(
                "H",
                f"create with {label} -> {status} {code} ({r.status_code} {r.text[:80]})",
                (r.status_code, r.json()) == (status, {"detail": code}),
            )
            h.visible, h.mapping_error, h.owner_error, h.scope_error, env.purpose = (
                True,
                None,
                None,
                None,
                "training",
            )
        check(
            "H",
            "no refusal created a queue",
            env.sql("SELECT count(*) FROM review_queues")[0][0] == 0,
        )
    with harness(records=2, storage=False) as (env, h):
        r = h.post("ml", h.url(), {"dataset_id": str(env.dataset_id)})
        check(
            "H",
            "no storage -> 503 storage_not_configured, nothing resolved",
            (r.status_code, r.json()) == (503, {"detail": "storage_not_configured"})
            and h.named("mapping") == [],
        )


def _queue(env: Any, h: Harness) -> str:
    return h.post("ml", h.url(), {"dataset_id": str(env.dataset_id)}).json()["id"]


def test_h_items() -> None:
    with harness(records=3) as (env, h):
        qid = _queue(env, h)
        other_q = uuid.uuid4()
        env.sql(
            "INSERT INTO review_items (organization_id, queue_id, record_id, batch_position, group_id, record_sha256, fields_sha256, argilla_record_id) VALUES (:o, :q, 'other-queue:0', 0, 'g', :h, :h, NULL)",
            o=env.org,
            q=other_q,
            h="0" * 64,
        )
        admin = h.get("admin", h.url(qid, "items")).json()
        check(
            "H",
            "items are this queue's only (another queue's item never listed)",
            [i["record_id"] for i in admin["items"]] == [f"{env.dataset_id}:{p}" for p in range(3)],
        )
        texts = [i["text"] for i in admin["items"]]
        check(
            "H",
            f"items carry the review text read from Argilla ({texts[:1]})",
            len(texts) == 3 and all(type(t) is str and t for t in texts),
        )
        check(
            "H",
            "items in position order, no next page",
            [i["batch_position"] for i in admin["items"]] == [0, 1, 2]
            and admin["next_after_position"] is None,
        )
        check(
            "H",
            "item ids, record ids and hashes come from the queue",
            all(
                i["record_id"] == f"{env.dataset_id}:{i['batch_position']}"
                and len(i["record_sha256"]) == 64
                for i in admin["items"]
            ),
        )
        h.reveal = False
        masked = h.get("ml", h.url(qid, "items")).json()["items"]
        check(
            "H",
            "a role without value access sees only the length",
            [i["text"] for i in masked] == [{"masked": True, "chars": len(t)} for t in texts],
        )
        check(
            "H",
            "visibility is asked for the queue's own dataset and the caller's role",
            h.named("visibility")[-1]["dataset_id"] == env.dataset_id
            and h.named("visibility")[-1]["role"] == "ml_engineer",
        )
        h.reveal = True
        page = h.get("ml", h.url(qid, "items") + "?limit=2").json()
        rest = h.get(
            "ml", h.url(qid, "items") + f"?limit=2&after_position={page['next_after_position']}"
        ).json()
        check(
            "H",
            "items page by position",
            page["next_after_position"] == 1
            and [i["batch_position"] for i in rest["items"]] == [2]
            and rest["next_after_position"] is None,
        )
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {
                "record_id": f"{env.dataset_id}:0",
                "decision": "accept",
                "rationale": "fine",
                "expected_version": 0,
            },
        )
        check("H", f"a response is recorded ({r.status_code} {r.text[:100]})", r.status_code == 201)
        mine = h.get("ml", h.url(qid, "items")).json()["items"]
        check(
            "H",
            "the session's own response is shown on its item only",
            mine[0]["my_response"] == {"decision": "accept", "rationale": "fine", "row_version": 1}
            and mine[1]["my_response"] is None,
        )
        check(
            "H",
            "... and never to another principal",
            h.get("admin", h.url(qid, "items")).json()["items"][0]["my_response"] is None,
        )
        env.sql("UPDATE review_items SET argilla_record_id = NULL WHERE batch_position = 2")
        check(
            "H",
            "an item not yet in Argilla has no text",
            h.get("admin", h.url(qid, "items")).json()["items"][2]["text"] is None,
        )
        h.visible = False
        check(
            "H",
            "a dataset the role may not see -> 404",
            h.get("ml", h.url(qid, "items")).json() == {"detail": "not_found"},
        )
        h.visible = True
        h.owner_error = "argilla_not_configured"
        check(
            "H",
            "no binding -> 503",
            h.get("ml", h.url(qid, "items")).json() == {"detail": "argilla_not_configured"},
        )
        h.owner_error = None
        env.server.healthy = False
        r = h.get("ml", h.url(qid, "items"))
        env.server.healthy = True
        check(
            "H",
            "Argilla down -> 503 argilla_unavailable, never empty text",
            (r.status_code, r.json()) == (503, {"detail": "argilla_unavailable"}),
        )
        check(
            "H",
            "items of another project's path are 404",
            h.get("ml", h.url(qid, "items", project=uuid.uuid4())).status_code == 404,
        )


def test_h_responses() -> None:
    with harness(records=3) as (env, h):
        qid = _queue(env, h)
        rid = f"{env.dataset_id}:0"
        h.reveal = False
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 0},
        )
        h.reveal = True
        check(
            "H",
            "a role that would see only masked text may not decide (403), nothing provisioned",
            (r.status_code, r.json()) == (403, {"detail": "reviewer_not_authorized"})
            and h.named("ensure_identity") == [],
        )
        check(
            "H",
            "... visibility asked for the queue's dataset and the caller's role",
            h.named("visibility")[-1]["dataset_id"] == env.dataset_id
            and h.named("visibility")[-1]["role"] == "ml_engineer"
            and h.named("visibility")[-1]["project_id"] == env.project,
        )
        h.visible = False
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 0},
        )
        h.visible = True
        check(
            "H",
            "a dataset the role may not see -> 404 on responses",
            (r.status_code, r.json()) == (404, {"detail": "not_found"}),
        )
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 0},
        )
        first = r.json()
        check(
            "H",
            f"first response -> 201 row_version 1 ({r.status_code} {r.text[:100]})",
            r.status_code == 201
            and first["row_version"] == 1
            and first["decision"] == "accept"
            and first["rationale"] == ""
            and first["record_id"] == rid,
        )
        ensure = h.named("ensure_identity")
        check(
            "H",
            "the reviewer identity is the SESSION principal's",
            ensure and ensure[-1]["issuer"] == ISSUER and ensure[-1]["subject"] == "ml",
        )
        sync = h.named("sync")
        check(
            "H",
            "the membership is converged to the session role before the write",
            sync
            and sync[-1]["role"] is Role.ML_ENGINEER
            and sync[-1]["subject"] == "ml"
            and sync[-1]["scope"].id == env.scope_id
            and sync[-1]["organization_id"] == env.org,
        )
        check(
            "H",
            "the response row is the reviewer's own",
            env.sql(
                "SELECT i.subject FROM review_responses r JOIN argilla_reviewer_identities i ON i.id = r.identity_id"
            )[0][0]
            == "ml",
        )
        check(
            "H",
            "the body shape is exact",
            set(first)
            == {
                "id",
                "queue_id",
                "item_id",
                "record_id",
                "decision",
                "rationale",
                "response_sha256",
                "row_version",
            }
            and first["queue_id"] == qid,
        )
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "reject", "rationale": "no", "expected_version": 1},
        )
        check(
            "H",
            "a change -> 200 row_version 2",
            r.status_code == 200
            and r.json()["row_version"] == 2
            and r.json()["decision"] == "reject",
        )
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 1},
        )
        check(
            "H",
            "a stale version -> 409 review_version_conflict",
            (r.status_code, r.json()) == (409, {"detail": "review_version_conflict"}),
        )
        # Another queue of the SAME project, with its own item: its record id is not this queue's.
        other_queue = uuid.uuid4()
        env.sql(
            "INSERT INTO review_queues (id, organization_id, project_id, dataset_id, dataset_name, "
            "dataset_purpose, dataset_version, dataset_sha256, scope_id, argilla_dataset_name, "
            "quality_report_id, quality_report_sha256, excluded_positions_sha256, "
            "queue_snapshot_sha256, record_count, schema_version, status, created_by) SELECT "
            ":id, organization_id, project_id, :ds, dataset_name, dataset_purpose, dataset_version, "
            "dataset_sha256, scope_id, 'other-q', quality_report_id, quality_report_sha256, "
            "excluded_positions_sha256, queue_snapshot_sha256, 1, schema_version, 'ready', "
            "created_by FROM review_queues WHERE id = :q",
            id=other_queue,
            ds=uuid.uuid4(),
            q=qid,
        )
        env.sql(
            "INSERT INTO review_items (id, organization_id, queue_id, record_id, batch_position, "
            "group_id, record_sha256, fields_sha256) VALUES (:i, :o, :q, 'other-record:0', 0, "
            "'g', :h, :h)",
            i=uuid.uuid4(),
            o=env.org,
            q=other_queue,
            h="0" * 64,
        )

        def state() -> tuple[Any, ...]:
            return (
                len(env.server.review_calls),
                len(env.resolved),
                len(h.calls),
                env.sql("SELECT count(*) FROM review_responses")[0][0],
                env.sql("SELECT count(*) FROM argilla_reviewer_identities")[0][0],
            )

        answers = {}
        for label, record in (
            ("never issued", "nope"),
            ("another queue of the same project", "other-record:0"),
            ("this queue's record id with padding", f" {rid}"),
        ):
            before = state()
            r = h.post(
                "ml",
                h.url(qid, "responses"),
                {"record_id": record, "decision": "accept", "expected_version": 0},
            )
            answers[label] = (r.status_code, r.content)
            check(
                "H",
                f"a record {label} -> 404 review_item_not_found ({r.status_code} {r.text[:80]})",
                (r.status_code, r.json()) == (404, {"detail": "review_item_not_found"}),
            )
            check(
                "H",
                f"... refused before visibility, binding, secret, provisioning or any Argilla "
                f"call, nothing written ({label})",
                state() == before,
            )
        check(
            "H",
            "another queue's record answers byte-identically to one never issued",
            len(set(answers.values())) == 1,
        )
        ensures = len(h.named("ensure_identity"))
        r = h.post(
            "ml",
            h.url(uuid.uuid4(), "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 0},
        )
        check(
            "H",
            "an unknown queue -> 404 before any identity work",
            r.status_code == 404 and len(h.named("ensure_identity")) == ensures,
        )
        h.owner_error = "argilla_unavailable"
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 2},
        )
        check(
            "H",
            "an unreachable binding -> 503 before any identity work",
            (r.status_code, r.json()) == (503, {"detail": "argilla_unavailable"})
            and len(h.named("ensure_identity")) == ensures,
        )
        h.owner_error = None
        for label, attr, exc, code in (
            (
                "Argilla down while converging",
                "sync_error",
                ArgillaUnavailableError("x"),
                "argilla_unavailable",
            ),
            (
                "Argilla refusing the membership",
                "sync_error",
                ArgillaRejectedError("x"),
                "argilla_rejected",
            ),
            (
                "a missing secret",
                "ensure_error",
                SecretNotFoundError("x"),
                "argilla_credential_unavailable",
            ),
            (
                "an identity store refusal",
                "ensure_error",
                identities.ArgillaIdentityError("x"),
                "reviewer_not_authorized",
            ),
        ):
            setattr(h, attr, exc)
            r = h.post(
                "ml",
                h.url(qid, "responses"),
                {"record_id": rid, "decision": "accept", "expected_version": 2},
            )
            setattr(h, attr, None)
            check(
                "H",
                f"{label} -> {code} ({r.status_code} {r.text[:80]})",
                r.json() == {"detail": code} and r.status_code == qr.ERROR_STATUS[code],
            )
        check(
            "H",
            "no failed attempt changed the response",
            env.sql("SELECT row_version, decision FROM review_responses")[0] == (2, "reject"),
        )
        # a revoked identity: refused, and a pending Argilla-side revocation finished first
        syncs_before = len(h.named("sync"))
        h.revoked.add("ml")
        h.pending.add("ml")
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 2},
        )
        check(
            "H",
            "a revoked reviewer -> 403 reviewer_revoked",
            (r.status_code, r.json()) == (403, {"detail": "reviewer_revoked"}),
        )
        revokes = h.named("revoke")
        check(
            "H",
            "... and its pending revocation is finished for that identity",
            len(revokes) == 1
            and revokes[0]["subject"] == "ml"
            and revokes[0]["issuer"] == ISSUER
            and revokes[0]["organization_id"] == env.org,
        )
        r = h.post(
            "ml",
            h.url(qid, "responses"),
            {"record_id": rid, "decision": "accept", "expected_version": 2},
        )
        check(
            "H",
            "a revoked reviewer with nothing pending -> 403, no second revoke",
            r.json() == {"detail": "reviewer_revoked"} and len(h.named("revoke")) == 1,
        )
        check("H", "a revoked reviewer is never converged", len(h.named("sync")) == syncs_before)


def test_h_reconcile_and_sync() -> None:
    with harness(records=3) as (env, h):
        qid = _queue(env, h)
        for who in ("ml", "admin2"):
            if who == "admin2":
                ROLES["admin2"] = Role.ORGANIZATION_ADMIN
            h.post(
                who,
                h.url(qid, "responses"),
                {"record_id": f"{env.dataset_id}:0", "decision": "accept", "expected_version": 0},
            )
        r = h.post("admin", h.url(qid, "reconcile"), {})
        check(
            "H",
            f"a clean reconcile -> 200, no drift ({r.text[:100]})",
            (r.status_code, r.json()) == (200, {"queue_id": qid, "drift": []}),
        )
        record = env.server_record(f"{env.dataset_id}:1")
        env.server.edit_record_fields(record["id"], P2T.rm.FIELD_NAME, "edited")
        r = h.post("admin", h.url(qid, "reconcile"), {})
        drift = r.json()["drift"]
        check(
            "H",
            f"an Argilla-side edit is drift ({drift})",
            r.status_code == 200
            and len(drift) == 1
            and drift[0]["record_id"] == f"{env.dataset_id}:1"
            and drift[0]["item_id"] is not None
            and drift[0]["reason"],
        )
        h.owner_error = "argilla_not_configured"
        check(
            "H",
            "reconcile without a binding -> 503",
            h.post("admin", h.url(qid, "reconcile"), {}).json()
            == {"detail": "argilla_not_configured"},
        )
        h.owner_error = None
        env.server.healthy = False
        r = h.post("admin", h.url(qid, "reconcile"), {})
        env.server.healthy = True
        check(
            "H",
            "reconcile with Argilla down -> 503",
            (r.status_code, r.json()) == (503, {"detail": "argilla_unavailable"}),
        )
        check(
            "H",
            "reconcile of another project's queue -> 404",
            h.post("admin", h.url(qid, "reconcile", project=uuid.uuid4()), {}).status_code == 404,
        )

        # reviewer sync: ml stays, admin2 narrowed to viewer is removed, a revoked identity with a
        # pending revocation is finished, a revoked one without is only counted
        ROLES["admin2"] = Role.VIEWER
        ROLES["third"] = Role.ML_ENGINEER
        h.post(
            "third",
            h.url(qid, "responses"),
            {"record_id": f"{env.dataset_id}:2", "decision": "accept", "expected_version": 0},
        )
        env.reviewer("gone")
        env.sql("UPDATE argilla_reviewer_identities SET status = 'revoked' WHERE subject = 'gone'")
        h.pending.add("gone")
        env.reviewer("old")
        env.sql("UPDATE argilla_reviewer_identities SET status = 'revoked' WHERE subject = 'old'")
        # a reviewer of ANOTHER scope of the organization is never part of this project's sync
        env.reviewer("elsewhere", scoped=False)
        ROLES["elsewhere"] = Role.ML_ENGINEER
        env.sql(
            "INSERT INTO argilla_workspace_members (organization_id, scope_id, identity_id, status) SELECT organization_id, :s, id, 'active' FROM argilla_reviewer_identities WHERE subject = 'elsewhere'",
            s=uuid.uuid4(),
        )
        calls_before = len(h.calls)
        r = h.post("admin", h.url("reviewers", "sync"), {})
        check(
            "H",
            f"sync -> counts ({r.json()})",
            (r.status_code, r.json())
            == (
                200,
                {
                    "scope_id": str(env.scope_id),
                    "members": 2,
                    "removed": 1,
                    "revocations_completed": 1,
                    "revoked": 1,
                },
            ),
        )
        made = h.calls[calls_before:]
        syncs = [kw for n, kw in made if n == "sync"]
        check(
            "H",
            "the narrowed reviewer's membership is converged to nothing",
            any(s["subject"] == "admin2" and s["role"] is None for s in syncs),
        )
        check(
            "H",
            "the entitled reviewer is converged to their current role",
            any(s["subject"] == "ml" and s["role"] is Role.ML_ENGINEER for s in syncs),
        )
        check(
            "H",
            "only the pending revocation is finished",
            [kw["subject"] for n, kw in made if n == "revoke"] == ["gone"],
        )
        check(
            "H",
            "revoked identities are never converged",
            not any(s["subject"] in ("gone", "old") for s in syncs),
        )
        check(
            "H",
            "a reviewer of another scope is never converged into this one",
            not any(kw.get("subject") == "elsewhere" for n, kw in made),
        )
        check(
            "H",
            "the narrowed reviewer's identity is read, never provisioned",
            not any(kw["subject"] == "admin2" for n, kw in made if n == "ensure_identity"),
        )
        h.sync_error = ArgillaUnavailableError("x")
        r = h.post("admin", h.url("reviewers", "sync"), {})
        h.sync_error = None
        check(
            "H",
            f"an outage mid-sync -> 503 with the progress so far ({r.json()})",
            r.status_code == 503
            and r.json()["detail"] == "argilla_unavailable"
            and set(r.json()["progress"])
            == {"members", "removed", "revocations_completed", "revoked"},
        )
        h.ensure_error = SecretNotFoundError("x")
        r = h.post("admin", h.url("reviewers", "sync"), {})
        h.ensure_error = None
        check(
            "H",
            "a missing secret mid-sync -> 503 with progress",
            r.status_code == 503
            and r.json()["detail"] == "argilla_credential_unavailable"
            and "progress" in r.json(),
        )
        h.owner_error = "argilla_not_configured"
        check(
            "H",
            "sync without a binding -> 503",
            h.post("admin", h.url("reviewers", "sync"), {}).json()
            == {"detail": "argilla_not_configured"},
        )
        h.owner_error = None
        check(
            "H",
            "sync of a project with no review scope -> 404",
            h.post("admin", h.url("reviewers", "sync", project=uuid.uuid4()), {}).json()
            == {"detail": "not_found"},
        )


def test_h_converge_never_provisions_the_unentitled() -> None:
    with harness(records=2) as (env, h):
        scope = SimpleNamespace(id=env.scope_id)
        ctx = SimpleNamespace(organization_id=env.org)
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="nobody",
            role=None,
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "H",
            "an unentitled principal with no identity is refused, nothing provisioned or synced",
            refused == "reviewer_not_authorized"
            and h.named("ensure_identity") == []
            and h.named("sync") == [],
        )
        env.reviewer("someone")
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="someone",
            role=Role.VIEWER,
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "H",
            "an unentitled principal with an identity is converged to no membership and refused",
            refused == "reviewer_not_authorized" and [s["role"] for s in h.named("sync")] == [None],
        )
        env.sql(
            "UPDATE argilla_reviewer_identities SET status = 'revoked' WHERE subject = 'someone'"
        )
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="someone",
            role=None,
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "H",
            "an unentitled revoked identity is not touched",
            refused == "reviewer_not_authorized" and len(h.named("sync")) == 1,
        )
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="fresh",
            role=Role.ORGANIZATION_ADMIN,
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "H",
            "an entitled principal is provisioned and converged to its role",
            refused is None
            and h.named("sync")[-1]["role"] is Role.ORGANIZATION_ADMIN
            and h.named("ensure_identity")[-1]["subject"] == "fresh",
        )


# ----------------------------------------------------------------------- I exactness pins


def test_i_pins() -> None:
    import os

    import app.reviews.review_export_routes as xr

    # the owner endpoint and client carry the binding's key and the bounded timeout
    endpoint = ArgillaEndpoint(
        uuid.uuid4(), "http://127.0.0.1:6900", xr._default_policy(), "owner-key-XYZ"
    )
    transport = endpoint.transport()
    check(
        "I",
        "the owner transport carries the owner key and a 30 s timeout",
        transport._api_key == "owner-key-XYZ" and transport._timeout == 30.0,
    )
    check(
        "I",
        "a reviewer transport carries the reviewer key",
        endpoint.transport("rev-key")._api_key == "rev-key",
    )
    check("I", "the endpoint repr never shows the key", "owner-key-XYZ" not in repr(endpoint))
    client = qr._owner_client(endpoint)
    check(
        "I",
        "the owner client carries the owner key and a 30 s timeout",
        client.transport._api_key == "owner-key-XYZ"
        and client.transport._timeout == 30.0
        and client.transport._base == "http://127.0.0.1:6900",
    )

    # resolve_org_endpoint reads the organization's one Argilla binding
    seen: dict[str, Any] = {}
    row = (
        uuid.UUID(int=5),
        "internal_service",
        "https://argilla.internal:6900",
        "openbao://secret/a/key",
    )

    def fake_execute(session: Any, org: Any, statement: Any, params: Any) -> Any:
        seen["sql"], seen["params"], seen["org"] = " ".join(str(statement).split()), params, org
        return SimpleNamespace(first=lambda: row)

    saved = (xr.execute_tenant_scoped, xr.resolve_secret_ref, xr.resolve_and_validate)
    xr.execute_tenant_scoped = fake_execute
    xr.resolve_secret_ref = lambda ref, *, config: "k-" + ref[-3:]
    xr.resolve_and_validate = lambda host, port, pol: seen.setdefault("dns", (host, port))
    try:
        got = xr.resolve_org_endpoint(
            object(),
            SimpleNamespace(organization_id=ORG),
            openbao_config=SimpleNamespace(),
            policy=xr._default_policy(),
        )
    finally:
        xr.execute_tenant_scoped, xr.resolve_secret_ref, xr.resolve_and_validate = saved
    check(
        "I",
        f"the org binding: its id, endpoint and key, after the resolve-time check ({got!r})",
        isinstance(got, ArgillaEndpoint)
        and (got.binding_id, got.url, got.api_key)
        == (uuid.UUID(int=5), "https://argilla.internal:6900", "k-key")
        and seen["dns"] == ("argilla.internal", 6900),
    )
    check(
        "I",
        "... read as the organization's one Argilla binding",
        seen["sql"]
        == "SELECT id, deployment_mode, approved_endpoint, secret_reference FROM component_bindings WHERE organization_id = :org AND component_key = 'argilla'"
        and seen["params"] == {"org": ORG}
        and seen["org"] == ORG,
    )
    xr.resolve_and_validate = lambda host, port, pol: seen.setdefault("dns2", (host, port))
    try:
        xr._endpoint_of(
            (uuid.UUID(int=6), "internal_service", "https://a.internal", "openbao://x/y/z"),
            SimpleNamespace(),
            xr._default_policy(),
        ) if False else None
        xr.check_endpoint("https://a.internal", xr._default_policy())
    finally:
        xr.resolve_and_validate = saved[2]
    check(
        "I",
        "an endpoint with no explicit port is checked on the scheme's default port",
        seen.get("dns2") == ("a.internal", 443),
    )

    # the router's own defaults
    check(
        "I",
        "the default dial policy is https-only and named for this router",
        qr._default_policy().name == "argilla-review-queue"
        and qr._default_policy().allowed_schemes == frozenset({"https"}),
    )
    keys = (
        "SOVRA_OPENBAO_ADDR",
        "SOVRA_OPENBAO_TOKEN",
        "SOVRA_UPLOAD_S3_ENDPOINT",
        "SOVRA_UPLOAD_S3_BUCKET",
        "SOVRA_UPLOAD_S3_ACCESS_KEY",
        "SOVRA_UPLOAD_S3_SECRET_KEY",
    )
    old = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        check(
            "I",
            "no OpenBao / storage configured -> None",
            qr._default_openbao() is None and qr._default_storage() is None,
        )
        os.environ.update(
            dict(
                zip(
                    keys,
                    (
                        "https://bao.internal:8200",
                        "t",
                        "https://s3.internal:9000",
                        "datasets",
                        "a",
                        "b",
                    ),
                    strict=True,
                )
            )
        )
        bao, st = qr._default_openbao(), qr._default_storage()
        check(
            "I",
            "configured OpenBao and storage are read from the environment",
            bao is not None
            and bao.address.startswith("https://bao.internal")
            and st is not None
            and st.bucket == "datasets",
        )
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # exact column-name matching in the serializer
    row = SimpleNamespace(
        _mapping={
            "ID": uuid.UUID(int=1),
            "Created_At": datetime(2026, 1, 1),
            "id": uuid.UUID(int=2),
            "created_at": datetime(2026, 1, 2),
        }
    )
    body = qr._serialize_queue(row)
    check(
        "I",
        "only the exact id / time names are converted",
        body["ID"] == uuid.UUID(int=1)
        and body["Created_At"] == datetime(2026, 1, 1)
        and body["id"] == str(uuid.UUID(int=2))
        and body["created_at"] == "2026-01-02T00:00:00",
    )

    # exact role / status matching in the convergence
    with harness(records=2) as (env, h):
        scope = SimpleNamespace(id=env.scope_id)
        ctx = SimpleNamespace(organization_id=env.org)
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="x1",
            role=" ml_engineer",
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "I",
            "a role that is not exactly an entitled Role is not entitled",
            refused == "reviewer_not_authorized" and h.named("ensure_identity") == [],
        )
        env.reviewer("x2")
        env.sql("UPDATE argilla_reviewer_identities SET status = 'ACTIVE' WHERE subject = 'x2'")
        refused = qr._converge_reviewer(
            env.factory,
            context=ctx,
            issuer=ISSUER,
            subject="x2",
            role=None,
            scope=scope,
            client=None,
            openbao_config=None,
        )
        check(
            "I",
            "an identity status that is not exactly 'active' is never converged",
            refused == "reviewer_not_authorized" and h.named("sync") == [],
        )
        # reviewer sync: an identity status that is not exactly 'active' is not converged either
        qid = _queue(env, h)
        del qid
        h.calls.clear()
        r = h.post("admin", h.url("reviewers", "sync"), {})
        check(
            "I",
            f"sync treats a non-exact status as revoked ({r.json()})",
            r.json().get("revoked") == 1
            and not any(kw["subject"] == "x2" for n, kw in h.calls if n == "sync"),
        )


def main() -> None:
    for test in (
        test_a_wiring,
        test_b_contract,
        test_c_identity,
        test_h_queues,
        test_h_items,
        test_h_responses,
        test_h_reconcile_and_sync,
        test_h_converge_never_provisions_the_unentitled,
        test_i_pins,
    ):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a crash is a failure, never a pass
            import traceback

            traceback.print_exc()
            FAILURES.append(f"FAIL [{CID}] {test.__name__} crashed: {type(exc).__name__}: {exc}")
    FAILURES.extend(P2T.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s) of {CHECKS} checks")
        sys.exit(1)
    print(f"All FTF-R006-P5a task checks passed ({CHECKS} checks).")


if __name__ == "__main__":
    main()
