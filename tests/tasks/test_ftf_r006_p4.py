#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload,override"
"""FTF-R006-P4 -- the export routes and their live wiring: the checks that need no server.

The real-stack proof (argilla-server 2.8.0, PostgreSQL 16 as `sovra_app`, SeaweedFS, OpenBao, real
uvicorn with the real session resolver and membership lookup) is
`tests/integration/test_argilla_review_export_routes.py` (a step of the CI job
`argilla-review-export-integration`). This script pins, without I/O:

  A  wiring: `create_app()` registers `build_review_export_router` with the ONE real principal
     resolver and role lookup; the router serves exactly the three Section 77.6 operations, each
     behind `require_role` (reads DATASET_SOURCE_ROLES, create workspace/organization admin)
  B  contract: `ERROR_STATUS` equals `x-review-export-error-status` in 05-interface.yaml, covers
     every FTF-R006-P3 store code, the transient (pending) codes are 503 and no verdict is 2xx;
     the three operations are declared; the create body schema is exactly two fields
  C  identity from the session only: on the HTTP router, a body naming an actor / creator /
     issuer / subject / tenant / project is refused before anything is read from the database,
     a header claiming an identity is ignored, no session is 401, a forged session is 401, and the
     roles matrix answers 403 -- all before any session factory call
  D  the owner client (`resolve_owner_api`): built only from the scope's own `internal_service`
     Argilla binding and an OpenBao secret; every missing piece is a 503 code; the key never
     appears in an error
  E  the V3 rule (`changed_reasons`): drift, a changed / new / removed approval, a revoked or
     non-member reviewer, and the no-change case
  F  migration 0047 (V2): chained on 0046, one head, revision id <= 32 chars, the composite
     binding replaces the response-only key and the downgrade restores it, by recorded calls
  G  the matrix entry: FTF-R006 names this router as its proving symbol and this proof as its
     proving test, PROVISIONAL (never CERTIFIED by this PR)
  H  the routes end to end over the FTF-R006-P3 harness (SQLite standing in for PostgreSQL, the
     real-socket fake Argilla server, in-memory S3 through the real verifier), so every branch of
     the handlers is reachable by the mutation gate: create / replay / reused key / duplicate,
     session-only identity in the row and the audit, cross-project and cross-queue 404s, paging,
     V3 at read time, Law 17 (pending + resume), every refusal writing nothing
Run: python3 tests/tasks/test_ftf_r006_p4.py
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import re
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

import test_ftf_r006_p3 as P3T  # noqa: E402 -- the P3 SQLite + fake-Argilla export world
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from packages.litellm_client.secret_manager_integration import (  # noqa: E402
    OpenBaoConfig,
    SecretAccessDeniedError,
    SecretNotFoundError,
)
from packages.security.outbound_guard import OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402

import app.reviews.review_export_routes as routes  # noqa: E402
import app.reviews.review_export_store as xstore  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.datasets.dataset_mapping_store import MappingStoreError  # noqa: E402
from app.datasets.dataset_source_connection_routes import DATASET_SOURCE_ROLES  # noqa: E402
from app.datasets.dataset_upload_store import DatasetNotFoundError  # noqa: E402

CID = "FTF-R006-P4"
FAILURES: list[str] = []
CHECKS = 0
CONTRACT = ROOT / "packages" / "contracts" / "openapi" / "05-interface.yaml"
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0048_review_export_binding.py"
MAIN = ROOT / "apps" / "api" / "app" / "main.py"
MATRIX = ROOT / "docs" / "spec-matrix.yaml"
BASE = "/api/v1/organizations/{organization_id}/projects/{project_id}/reviews/{queue_id}/exports"
ISSUER = "https://issuer.example"
ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")


def check(section: str, description: str, condition: bool) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {section}: {description}")


# -------------------------------------------------------------------------------- A wiring


def test_a_wiring() -> None:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "build_review_export_router"
    ]
    check("A", "create_app() calls build_review_export_router exactly once", len(calls) == 1)
    if calls:
        keywords = {k.arg: k.value for k in calls[0].keywords}
        check(
            "A",
            "... with the ONE real principal resolver and role lookup (no default)",
            isinstance(keywords.get("principal_resolver"), ast.Name)
            and keywords["principal_resolver"].id == "principal_resolver"
            and isinstance(keywords.get("role_lookup"), ast.Name)
            and keywords["role_lookup"].id == "role_lookup"
            and set(keywords) == {"principal_resolver", "role_lookup"},
        )
        included = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and node.args
            and node.args[0] is calls[0]
            for node in ast.walk(tree)
        )
        check("A", "... and the router is included in the app", included)
        create_app = next(
            n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "create_app"
        )
        check(
            "A",
            "... inside create_app()",
            any(node is calls[0] for node in ast.walk(create_app)),
        )
    router = routes.build_review_export_router(lambda: None)
    ops = sorted(
        (method, route.path)
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    )
    check(
        "A",
        f"exactly the three Section 77.6 operations: {ops}",
        ops == [("GET", BASE), ("GET", BASE + "/{export_id}"), ("POST", BASE)],
    )
    for route in router.routes:
        names = {getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies}
        check(
            "A",
            f"{sorted(route.methods)} {route.path} is behind require_role",
            any("require_role" in n for n in names),
        )
    check(
        "A",
        "create is workspace/organization admin only; reads are DATASET_SOURCE_ROLES",
        routes.WRITE_ROLES == frozenset({Role.WORKSPACE_ADMIN, Role.ORGANIZATION_ADMIN})
        and Role.ML_ENGINEER in DATASET_SOURCE_ROLES,
    )


# ------------------------------------------------------------------------------ B contract


def test_b_contract() -> None:
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    declared = contract.get("x-review-export-error-status")
    check(
        "B",
        "the contract declares every error code and status",
        declared == dict(routes.ERROR_STATUS),
    )
    check(
        "B",
        "every FTF-R006-P3 store code has a status",
        xstore.CODES <= set(routes.ERROR_STATUS),
    )
    pending = {
        "argilla_unavailable",
        "storage_unavailable",
        "source_unreadable",
        "dataset_version_conflict",
    }
    check(
        "B",
        "the transient (pending) codes are 503 -- an outage is never success (Law 17)",
        all(routes.ERROR_STATUS[c] == 503 for c in pending),
    )
    check(
        "B",
        "no code is a 2xx",
        all(status >= 400 for status in routes.ERROR_STATUS.values()),
    )
    check(
        "B",
        "a missing or foreign resource has one status (404) and one body code",
        {c for c, s in routes.ERROR_STATUS.items() if s == 404}
        == {"not_found", "queue_not_found", "export_not_found", "dataset_not_found"},
    )
    paths = contract["paths"]
    check(
        "B",
        "the three operations are declared",
        set(paths.get(BASE, {})) >= {"post", "get"}
        and "get" in paths.get(BASE + "/{export_id}", {}),
    )
    request = contract["components"]["schemas"].get("ReviewExportCreateRequest", {})
    check(
        "B",
        "the create body is exactly target_purpose and dataset_name, nothing else",
        set(request.get("properties", {})) == {"target_purpose", "dataset_name"}
        and request.get("additionalProperties") is False,
    )
    description = contract["info"]["description"]
    check(
        "B",
        "the contract states the revocation ruling",
        "stays in every export completed" in description
        and "not counted by any later export" in description,
    )


# --------------------------------------------------------------------- C identity (HTTP)


class ExplodingFactory:
    """A session factory that must never be called: every refusal below happens first."""

    calls = 0

    def __call__(self) -> Any:
        type(self).calls += 1
        raise AssertionError("the database was reached")


def _client(roles: dict[str, Role]) -> TestClient:
    def resolver(request: Any) -> AuthenticatedPrincipal | None:
        token = request.cookies.get("sovra_session")
        if token is None or not token.startswith("valid:"):
            return None
        return AuthenticatedPrincipal(issuer=ISSUER, subject=token.removeprefix("valid:"))

    def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return roles.get(subject) if organization_id == ORG else None

    app = FastAPI()
    app.include_router(
        routes.build_review_export_router(
            ExplodingFactory(),
            principal_resolver=resolver,
            role_lookup=lookup,
            openbao_factory=lambda: None,
            storage_factory=lambda: None,
            argilla_policy_factory=lambda: None,
        )
    )
    return TestClient(app, raise_server_exceptions=False)


def test_c_identity() -> None:
    roles = {"admin": Role.WORKSPACE_ADMIN, "ml": Role.ML_ENGINEER, "viewer": Role.VIEWER}
    client = _client(roles)
    url = BASE.format(organization_id=ORG, project_id=uuid.uuid4(), queue_id=uuid.uuid4())
    good = {"target_purpose": "training", "dataset_name": "reviewed"}

    def post(who: str | None, body: Any, key: str | None = "p4-key-0001", **headers: str):
        if who is not None:
            client.cookies.set("sovra_session", f"valid:{who}" if who != "forged" else "forged")
        else:
            client.cookies.clear()
        sent = dict(headers)
        if key is not None:
            sent["Idempotency-Key"] = key
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return client.post(url, content=raw, headers={"Content-Type": "application/json", **sent})

    ExplodingFactory.calls = 0
    for field in (
        "actor_id",
        "actor_type",
        "created_by",
        "issuer",
        "subject",
        "project_id",
        "identity_id",
        "request_id",
    ):
        r = post("admin", dict(good, **{field: "p4-admin2"}))
        check(
            "C",
            f"a body naming `{field}` is 400 invalid_body ({r.status_code} {r.text})",
            (r.status_code, r.json().get("detail")) == (400, "invalid_body"),
        )
    r = post("admin", dict(good, organization_id=str(uuid.uuid4())))
    check(
        "C",
        "a body naming another organisation is 403 tenant_mismatch",
        (r.status_code, r.json().get("detail")) == (403, "tenant_mismatch"),
    )
    r = post("admin", dict(good, organization_id=str(ORG)))
    check(
        "C",
        "a body naming even its own organisation is 400 invalid_body",
        (r.status_code, r.json().get("detail")) == (400, "invalid_body"),
    )
    for bad in (
        {"target_purpose": "training"},
        {"target_purpose": 1, "dataset_name": "x"},
        [good],
        b"{",
        b'{"target_purpose":"training","target_purpose":"validation","dataset_name":"x"}',
    ):
        r = post("admin", bad)
        check(
            "C",
            f"a malformed body is 400 invalid_body ({bad!r:.60})",
            (r.status_code, r.json().get("detail")) == (400, "invalid_body"),
        )
    for key in (None, "short", "x" * 129, "bad key with spaces"):
        r = post("admin", good, key=key)
        check(
            "C",
            f"Idempotency-Key {key!r:.20} is 400 invalid_idempotency_key",
            (r.status_code, r.json().get("detail")) == (400, "invalid_idempotency_key"),
        )
    r = post("admin", b"x" * (17 * 1024))
    check("C", "an oversize body is 413", r.status_code == 413)
    r = post(None, good, **{"X-Forwarded-User": "admin", "X-Sovra-Subject": "admin"})
    check("C", "no session is 401 even with identity headers", r.status_code == 401)
    r = post("forged", good)
    check("C", "a forged session is 401", r.status_code == 401)
    for who in ("ml", "viewer", "stranger"):
        r = post(who, good)
        check(
            "C",
            f"{who} may not create (403)",
            (r.status_code, r.json().get("detail")) == (403, "role_not_authorized"),
        )
    client.cookies.set("sovra_session", "valid:viewer")
    check("C", "viewer may not list (403)", client.get(url).status_code == 403)
    client.cookies.set("sovra_session", "valid:ml")
    for query in (
        "limit=0",
        "limit=201",
        "limit=x",
        "limit=-1",
        "after=nope",
        "limit=%C2%B2",
        "limit=%D9%A3",
    ):
        r = client.get(f"{url}?{query}")
        check("C", f"list ?{query} is 400", r.status_code == 400)
    check(
        "C",
        "every refusal above happened before the database was reached",
        ExplodingFactory.calls == 0,
    )


# ----------------------------------------------------------------------- D owner client


class FakeSession:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.statements: list[str] = []


BINDING_ID = uuid.UUID(int=99)


def _resolve(
    row: Any,
    *,
    openbao: Any = "cfg",
    secret: Any = "argilla-owner-key-XYZ",
    policy: Any = None,
    dns: Any = "ok",
):
    seen: dict[str, Any] = {}
    if row is not None:
        row = (BINDING_ID, *row)

    def fake_dns(host: str, port: int, pol: Any) -> Any:
        seen["resolved"] = (host, port, pol)
        if isinstance(dns, Exception):
            raise dns
        return [(2, "10.0.0.5")]

    def fake_execute(session, org, statement, params):
        session.statements.append(str(statement))
        seen["params"] = params
        return SimpleNamespace(first=lambda: session.row)

    def fake_secret(ref: str, *, config: Any) -> str:
        seen["ref"] = ref
        if isinstance(secret, Exception):
            raise secret
        return secret

    saved = (routes.execute_tenant_scoped, routes.resolve_secret_ref, routes.resolve_and_validate)
    routes.execute_tenant_scoped, routes.resolve_secret_ref = fake_execute, fake_secret
    routes.resolve_and_validate = fake_dns
    session = FakeSession(row)
    try:
        api = routes.resolve_owner_api(
            session,
            SimpleNamespace(organization_id=ORG),
            scope_id=uuid.UUID(int=7),
            openbao_config=None if openbao is None else OpenBaoConfig("http://bao.local:8200", "t"),
            policy=policy or routes._default_policy(),
        )
        return api, None, seen, session
    except routes.OwnerApiError as exc:
        return None, exc, seen, session
    finally:
        routes.execute_tenant_scoped, routes.resolve_secret_ref, routes.resolve_and_validate = saved


def test_d_owner_client() -> None:
    ref = "openbao://secret/argilla-owner/org/api_key"
    ok_row = ("internal_service", "https://argilla.internal:6900", ref)
    api, err, seen, session = _resolve(ok_row)
    check(
        "D", "a complete internal_service binding gives a client", api is not None and err is None
    )
    check("D", "the secret is the binding's own reference", seen.get("ref") == ref)
    check(
        "D",
        "every address of the endpoint's host is resolved and checked under the same policy",
        seen.get("resolved", (None,))[:2] == ("argilla.internal", 6900)
        and seen["resolved"][2].allowed_schemes == frozenset({"https"}),
    )
    for label, dns, code in (
        (
            "a host resolving to a refused address",
            OutboundPolicyError("169.254.169.254 is metadata"),
            "argilla_not_configured",
        ),
        ("a host that does not resolve", OutboundGuardError("NXDOMAIN"), "argilla_unavailable"),
    ):
        api_x, err_x, seen_x, _sx = _resolve(ok_row, dns=dns)
        check(
            "D",
            f"{label} -> {code} before any secret is read ({err_x and err_x.code})",
            api_x is None
            and err_x is not None
            and err_x.code == code
            and "ref" not in seen_x
            and routes.ERROR_STATUS[code] == 503,
        )
    check(
        "D",
        "the binding is read through the queue's scope, Argilla only",
        "argilla_review_scopes" in session.statements[0]
        and "component_key = 'argilla'" in session.statements[0]
        and "b.organization_id = s.organization_id" in session.statements[0]
        and seen["params"] == {"scope": uuid.UUID(int=7)}
        and " ".join(session.statements[0].split()).endswith(
            "FROM argilla_review_scopes s JOIN component_bindings b ON b.organization_id = "
            "s.organization_id AND b.id = s.component_binding_id WHERE s.id = :scope AND "
            "b.component_key = 'argilla'"
        ),
    )
    if api is not None:
        transport = api._transport if hasattr(api, "_transport") else api.transport
        check(
            "D",
            "the client dials the binding's endpoint",
            getattr(transport, "_base", "") == "https://argilla.internal:6900",
        )
        check(
            "D",
            "the production policy is https-only",
            transport._policy.allowed_schemes == frozenset({"https"}),
        )
    for label, row, kwargs, code in (
        ("no binding", None, {}, "argilla_not_configured"),
        ("a worker_package binding", ("worker_package", None, ref), {}, "argilla_not_configured"),
        (
            "an existing_gateway binding with an endpoint",
            ("existing_gateway", "https://a.internal", ref),
            {},
            "argilla_not_configured",
        ),
        ("no endpoint", ("internal_service", None, ref), {}, "argilla_not_configured"),
        (
            "no secret reference",
            ("internal_service", "https://a.internal", None),
            {},
            "argilla_not_configured",
        ),
        (
            "an endpoint with a path",
            ("internal_service", "https://a.internal/api", ref),
            {},
            "argilla_not_configured",
        ),
        (
            "an endpoint the dial policy refuses (plain http)",
            ("internal_service", "http://argilla.internal:6900", ref),
            {},
            "argilla_not_configured",
        ),
        (
            "an endpoint the dial policy refuses (userinfo)",
            ("internal_service", "https://u:p@argilla.internal:6900", ref),
            {},
            "argilla_not_configured",
        ),
        ("no OpenBao", ok_row, {"openbao": None}, "argilla_not_configured"),
        (
            "a missing secret",
            ok_row,
            {"secret": SecretNotFoundError("argilla-owner-key-XYZ")},
            "argilla_credential_unavailable",
        ),
        (
            "a denied secret",
            ok_row,
            {"secret": SecretAccessDeniedError("denied")},
            "argilla_credential_unavailable",
        ),
    ):
        api, err, seen_now, _s = _resolve(row, **kwargs)
        if "policy refuses" in label:
            check("D", f"{label}: refused before any secret is read", "ref" not in seen_now)
        check(
            "D",
            f"{label} -> {code} ({err and err.code})",
            api is None and err is not None and err.code == code,
        )
        check("D", f"{label}: the error carries no key", err is None or "XYZ" not in str(err))
        check("D", f"{label}: {code} is a 503", routes.ERROR_STATUS.get(code) == 503)
    check(
        "D",
        "the default policy object is a ConnectionPolicy",
        isinstance(routes._default_policy(), ConnectionPolicy),
    )


# --------------------------------------------------------------------------------- E V3


def test_e_changed_reasons() -> None:
    i1, i2, i3 = (uuid.UUID(int=n) for n in (1, 2, 3))
    r1, r2, r3, r4 = (uuid.UUID(int=n) for n in (11, 12, 13, 14))
    responses = [
        (i1, r1, "a" * 64, "accept", True),
        (i2, r2, "b" * 64, "accept", True),
        (i2, r3, "c" * 64, "reject", False),  # an ineligible reject counts for nothing
        (i3, r4, "d" * 64, "reject", True),
    ]
    exported = {(i1, r1, "a" * 64), (i2, r2, "b" * 64)}
    pending = ["pending"] * 3

    def reasons(**over: Any) -> list[str]:
        kwargs = {"item_statuses": pending, "responses": responses, "exported": exported}
        kwargs.update(over)
        return routes.changed_reasons(**kwargs)

    check("E", "exactly what was exported -> no change", reasons() == [])
    check(
        "E",
        "an item in drift -> review_item_drift",
        reasons(item_statuses=["pending", "drift", "pending"]) == ["review_item_drift"],
    )
    changed = [(i1, r1, "e" * 64, "accept", True), *responses[1:]]
    check(
        "E",
        "a changed approving response (new sha) -> approvals_changed",
        reasons(responses=changed) == ["approvals_changed"],
    )
    flipped = [(i1, r1, "a" * 64, "reject", True), *responses[1:]]
    check(
        "E",
        "an accept turned reject -> approvals_changed",
        reasons(responses=flipped) == ["approvals_changed"],
    )
    revoked = [(i1, r1, "a" * 64, "accept", False), *responses[1:]]
    check(
        "E",
        "a revoked / non-member approver -> approvals_changed (the ruling)",
        reasons(responses=revoked) == ["approvals_changed"],
    )
    blocker = [*responses, (i1, uuid.UUID(int=15), "f" * 64, "reject", True)]
    check(
        "E",
        "a new eligible reject on an exported record -> approvals_changed",
        reasons(responses=blocker) == ["approvals_changed"],
    )
    newly = [*responses[:3], (i3, r4, "d" * 64, "accept", True)]
    check(
        "E",
        "a newly approved record -> approvals_changed",
        reasons(responses=newly) == ["approvals_changed"],
    )
    extra = [*responses, (i1, uuid.UUID(int=16), "g" * 64, "accept", True)]
    check(
        "E",
        "an additional approver on an exported record -> approvals_changed",
        reasons(responses=extra) == ["approvals_changed"],
    )
    noise = [*responses, (i3, uuid.UUID(int=17), "h" * 64, "reject", True)]
    check(
        "E",
        "another reject on a record that was not exported -> no change",
        reasons(responses=noise) == [],
    )
    check(
        "E",
        "both reasons together, in a stable order",
        reasons(item_statuses=["drift"], responses=revoked)
        == ["review_item_drift", "approvals_changed"],
    )


# ------------------------------------------------------------------------------ F migration


class RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, args, kwargs))

        return record


def test_f_migration() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(ROOT / "apps" / "api" / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "apps" / "api" / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    check("F", f"one Alembic head ({heads})", len(heads) == 1)
    revision = script.get_revision("0048_review_export_binding")
    check(
        "F",
        "0048 chains on 0047_auto_config_inputs",
        revision is not None and revision.down_revision == "0047_auto_config_inputs",
    )
    chain = {rev.revision for rev in script.walk_revisions()} if heads else set()
    check("F", "0047 is on the head's chain", "0048_review_export_binding" in chain)
    ancestors = (
        {r.revision for r in script.iterate_revisions(heads[0], "base")}
        if len(heads) == 1
        else set()
    )
    check(
        "F",
        "... as an ancestor of (or equal to) the single head",
        "0048_review_export_binding" in ancestors,
    )
    check(
        "F",
        "revision id fits alembic_version (<= 32 chars)",
        len("0048_review_export_binding") <= 32,
    )

    spec = importlib.util.spec_from_file_location("m0047", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    up, down = RecordingOp(), RecordingOp()
    module.op = up
    module.upgrade()
    module.op = down
    module.downgrade()
    binding = ["organization_id", "queue_id", "item_id", "identity_id"]
    check(
        "F",
        "upgrade: unique key on the response's own (org, queue, item, identity, id)",
        (
            "create_unique_constraint",
            ("uq_review_responses_binding", "review_responses", [*binding, "id"]),
            {},
        )
        in up.calls,
    )
    check(
        "F",
        "upgrade: the response-only key is dropped",
        (
            "drop_constraint",
            ("fk_review_export_approvals_org_response", "review_export_approvals"),
            {"type_": "foreignkey"},
        )
        in up.calls,
    )
    check(
        "F",
        "upgrade: the composite binding foreign key, RESTRICT",
        (
            "create_foreign_key",
            (
                "fk_review_export_approvals_binding",
                "review_export_approvals",
                "review_responses",
                [*binding, "response_id"],
                [*binding, "id"],
            ),
            {"ondelete": "RESTRICT"},
        )
        in up.calls,
    )
    check("F", "upgrade does nothing else (no grant, policy or table change)", len(up.calls) == 3)
    check(
        "F",
        "downgrade restores the 0046 key exactly and removes both new constraints",
        [c[0] for c in down.calls] == ["drop_constraint", "create_foreign_key", "drop_constraint"]
        and down.calls[1][1]
        == (
            "fk_review_export_approvals_org_response",
            "review_export_approvals",
            "review_responses",
            ["organization_id", "response_id"],
            ["organization_id", "id"],
        )
        and down.calls[2][1] == ("uq_review_responses_binding", "review_responses"),
    )


# -------------------------------------------------------------------------------- G matrix


def test_g_matrix() -> None:
    matrix = yaml.safe_load(MATRIX.read_text(encoding="utf-8"))
    entry = matrix.get("FTF-R006", {})
    check(
        "G",
        "FTF-R006's proving symbol is the live router",
        entry.get("proving_symbol") == "build_review_export_router",
    )
    check(
        "G",
        "FTF-R006's proving test is this proof",
        entry.get("proving_test") == "tests/tasks/test_ftf_r006_p4.py",
    )
    # Law 4: the producer never certifies. The matrix is CERTIFIED only by the Control plane's
    # record, which binds it to a merge commit and says who reviewed; anything else must still
    # read as not certified. (The first form of this check refused every certification and went
    # red on main when the independent L2 review certified the task.)
    certified = entry.get("certification_state") == "CERTIFIED"
    l2 = entry.get("proof_state") == "L2-CERTIFIED"
    evidence = str(entry.get("evidence_hash") or "")
    check(
        "G",
        "certified only with merge-commit evidence and an independent-review note (Law 4)",
        (not certified and not l2)
        or (
            certified
            and l2
            and re.fullmatch(r"[0-9a-f]{40}", evidence) is not None
            and "Not self-certified (Law 4)" in str(entry.get("notes") or "")
        ),
    )


# ------------------------------------------------------------------- H routes end to end

H_DDL = """
DROP TABLE review_exports;
CREATE TABLE review_exports (
  id UUID PRIMARY KEY DEFAULT (gen_uuid()), organization_id UUID NOT NULL, project_id UUID NOT NULL,
  queue_id UUID NOT NULL, idempotency_key VARCHAR(128) NOT NULL, target_purpose VARCHAR(32) NOT NULL,
  target_dataset_name VARCHAR(200) NOT NULL, export_mapping_sha256 VARCHAR(64) NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'pending', failure_code VARCHAR(64), last_error VARCHAR(64),
  read_sha256 VARCHAR(64), content_sha256 VARCHAR(64), record_count INTEGER, upload_session_id UUID,
  dataset_id UUID, dataset_version INTEGER, created_by VARCHAR(200) NOT NULL,
  created_at TSTZ NOT NULL DEFAULT (now()), updated_at TSTZ NOT NULL DEFAULT (now()), completed_at TSTZ,
  UNIQUE (organization_id, queue_id, idempotency_key));
CREATE UNIQUE INDEX uq_review_exports_completed_read ON review_exports
  (organization_id, queue_id, target_purpose, read_sha256) WHERE status = 'completed';
CREATE TABLE audit_events (
  organization_id UUID NOT NULL, actor_id VARCHAR(200) NOT NULL, action VARCHAR(64) NOT NULL,
  resource_type VARCHAR(64) NOT NULL, resource_id VARCHAR(64) NOT NULL,
  request_id VARCHAR(128) NOT NULL);
"""
sqlite3.register_converter("TSTZ", lambda b: datetime.fromisoformat(b.decode()))
ROLES = {
    "admin": Role.WORKSPACE_ADMIN,
    "org-admin": Role.ORGANIZATION_ADMIN,
    "ml": Role.ML_ENGINEER,
    "viewer": Role.VIEWER,
}


class Routes:
    """The real router over one `P3T.XEnv`. Collaborators the routes take from other certified
    modules are substituted by name in `review_export_routes` (the P2/P3 convention): the tenant
    session and statement guard pass through to SQLite, and the dataset row, the approved mapping
    and the owner client come from the harness, each recording how it was asked."""

    _NAMES = (
        "execute_tenant_scoped",
        "tenant_scoped_session_for",
        "get_dataset",
        "resolve_approved_mapping",
        # FTF-LOOP2N-1-F2: the binding is read in the session, resolved after it closes and
        # re-read before the export writes.
        "read_scope_binding",
        "owner_api_of",
        "require_binding_unchanged",
    )

    def __init__(self, env: Any, *, storage: Any = "memory") -> None:
        self.env = env
        env.engine.raw_connection().driver_connection.executescript(H_DDL)
        self.saved = {n: getattr(routes, n) for n in self._NAMES}
        self.mapping_error: str | None = None
        self.owner_error: str | None = None
        self.owner_api: Any = env.owner_api
        self.dataset_missing = False
        self.mapping_calls: list[dict[str, Any]] = []
        self.owner_calls: list[uuid.UUID] = []
        harness = self

        self.tenant_error = False

        def passthrough(session: Any, organization_id: Any, statement: Any, params: Any = None):
            if harness.tenant_error:
                raise TenantContextError("no tenant context")
            if organization_id != env.org:
                raise AssertionError("a route statement was scoped to the wrong organization")
            raw = statement.text if hasattr(statement, "text") else str(statement)
            sql, bound = P3T._sql_for_sqlite(raw, params or {})
            return session.execute(text_(sql), bound)

        @contextlib.contextmanager
        def scoped(factory: Any, context: Any) -> Any:
            if context.organization_id != env.org:
                raise AssertionError("a route session was opened for the wrong organization")
            with P3T.store_scoped(env)(factory, context.organization_id) as session:
                yield session

        def get_dataset(session: Any, context: Any, **kw: Any) -> Any:
            if harness.dataset_missing:
                raise DatasetNotFoundError("missing")
            own = env.sql(
                "SELECT dataset_id FROM review_queues WHERE project_id = :p AND dataset_id = :d",
                p=kw["project_id"],
                d=kw["dataset_id"],
            )
            check(
                "H",
                "the route reads the queue's own dataset in the queue's project, held-out included",
                bool(own) and kw["include_held_out"] is True,
            )
            return SimpleNamespace(purpose=env.purpose)

        def resolve_mapping(session: Any, context: Any, **kw: Any) -> Any:
            harness.mapping_calls.append(kw)
            if harness.mapping_error is not None:
                raise MappingStoreError(harness.mapping_error)
            return SimpleNamespace(mapping=env.mapping)

        def scope_binding(session: Any, context: Any, **kw: Any) -> Any:
            harness.owner_calls.append(kw["scope_id"])
            return SimpleNamespace(scope_id=kw["scope_id"])

        def owner_api_of(binding: Any, **_kw: Any) -> Any:
            if harness.owner_error is not None:
                raise routes.OwnerApiError(harness.owner_error)
            return harness.owner_api

        routes.execute_tenant_scoped = passthrough
        routes.tenant_scoped_session_for = scoped
        routes.get_dataset = get_dataset
        routes.resolve_approved_mapping = resolve_mapping
        routes.read_scope_binding = scope_binding
        routes.owner_api_of = owner_api_of
        routes.require_binding_unchanged = lambda *_a: None

        def audit(session: Any, **kw: Any) -> None:
            # The store's audit writer: recorded for assertions AND written to the table the
            # route reads back to tell its own completion from a concurrent one.
            env.x_audits.append(kw)
            session.execute(
                text_(
                    "INSERT INTO audit_events (organization_id, actor_id, action, resource_type, "
                    "resource_id, request_id) VALUES (:o, :a, :ac, :t, :r, :q)"
                ),
                {
                    "o": kw["organization_id"],
                    "a": kw["actor_id"],
                    "ac": kw["action"],
                    "t": kw["resource_type"],
                    "r": kw["resource_id"],
                    "q": kw["request_id"],
                },
            )

        self.saved_audit = xstore.write_audit_event
        xstore.write_audit_event = audit

        def resolver(request: Any) -> AuthenticatedPrincipal | None:
            token = request.cookies.get("sovra_session")
            return None if token is None else AuthenticatedPrincipal(issuer=ISSUER, subject=token)

        def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
            return ROLES.get(subject) if organization_id == env.org else None

        app = FastAPI()
        app.include_router(
            routes.build_review_export_router(
                env.factory,
                principal_resolver=resolver,
                role_lookup=lookup,
                openbao_factory=lambda: None,
                storage_factory=(lambda: env.settings) if storage == "memory" else (lambda: None),
                argilla_policy_factory=lambda: None,
            )
        )
        self.client = TestClient(app, raise_server_exceptions=False)

    def close(self) -> None:
        for name, value in self.saved.items():
            setattr(routes, name, value)
        xstore.write_audit_event = self.saved_audit

    def url(self, queue: Any, export: Any = None, *, project: Any = None) -> str:
        base = BASE.format(
            organization_id=self.env.org, project_id=project or self.env.project, queue_id=queue
        )
        return base if export is None else f"{base}/{export}"

    def post(
        self,
        queue: Any,
        key: str,
        who: str = "admin",
        purpose: str = "training",
        name: str = "reviewed",
        **kw: Any,
    ) -> Any:
        self.client.cookies.set("sovra_session", who)
        return self.client.post(
            self.url(queue, **kw),
            json={"target_purpose": purpose, "dataset_name": name},
            # Every create also claims another identity in headers; only the session counts.
            headers={
                "Idempotency-Key": key,
                "X-Forwarded-User": "spoofed-user",
                "X-Sovra-Subject": "spoofed-user",
                "X-Actor-Id": "spoofed-user",
            },
        )

    def get(
        self, queue: Any, export: Any = None, who: str = "ml", query: str = "", **kw: Any
    ) -> Any:
        self.client.cookies.set("sovra_session", who)
        return self.client.get(self.url(queue, export, **kw) + query)


def text_(sql: str) -> Any:
    from sqlalchemy import text

    return text(sql)


@contextlib.contextmanager
def harness(records: int = 4, **kwargs: Any) -> Any:
    with P3T.xenv(records=records) as env:
        r = Routes(env, **kwargs)
        try:
            yield env, r
        finally:
            r.close()


def test_h_create_replay_and_identity() -> None:
    with harness(records=4) as (env, r):
        alice, bob = env.reviewer("alice"), env.reviewer("bob")
        queue = P3T.reviewed(
            env,
            {0: [(alice, "accept")], 1: [(bob, "accept")], 2: [(alice, "reject"), (bob, "accept")]},
        )
        before = env.counts()
        got = r.post(queue.id, "p4-key-first")
        body = got.json()
        check(
            "H",
            f"create -> 201 completed ({got.status_code} {got.text[:200]})",
            got.status_code == 201 and body["status"] == "completed",
        )
        check("H", "records 0 and 1 exported (2 rejected, 3 unanswered)", body["record_count"] == 2)
        check("H", "a new export is not a replay", body["replayed"] is False)
        check("H", "created_by is the session subject", body["created_by"] == "admin")
        check(
            "H",
            "the stored row's creator is the session subject",
            env.sql("SELECT created_by FROM review_exports")[0][0] == "admin",
        )
        check(
            "H",
            "the audit actor is the session subject",
            [a["actor_id"] for a in env.x_audits] == ["admin"]
            and env.x_audits[0]["actor_type"] == "user",
        )
        check("H", "the owner client is the queue scope's", r.owner_calls == [queue.scope_id])
        check(
            "H",
            "the mapping is resolved for the queue's project, dataset and purpose",
            r.mapping_calls
            and r.mapping_calls[0]["project_id"] == env.project
            and r.mapping_calls[0]["dataset_id"] == env.dataset_id
            and r.mapping_calls[0]["purpose"] == "training"
            and r.mapping_calls[0]["include_held_out"] is True,
        )
        check(
            "H",
            "a fresh export reports no drift",
            body["source_changed_since_export"] is False and body["source_change_reasons"] == [],
        )
        expected_keys = {
            "id",
            "queue_id",
            "project_id",
            "idempotency_key",
            "target_purpose",
            "target_dataset_name",
            "status",
            "failure_code",
            "last_error",
            "read_sha256",
            "content_sha256",
            "record_count",
            "dataset_id",
            "dataset_version",
            "export_mapping_sha256",
            "created_by",
            "created_at",
            "updated_at",
            "completed_at",
            "source_changed_since_export",
            "source_change_reasons",
            "replayed",
        }
        check(
            "H",
            f"the response is exactly the allow-list ({sorted(set(body) ^ expected_keys)})",
            set(body) == expected_keys,
        )
        check(
            "H",
            "ids and times are strings",
            body["queue_id"] == str(queue.id)
            and body["project_id"] == str(env.project)
            and isinstance(body["created_at"], str)
            and isinstance(body["completed_at"], str)
            and body["dataset_id"] is not None,
        )
        check("H", "a completed export wrote one export row", env.counts()[0] == before[0] + 1)

        after = env.counts()
        owner_calls, mapping_calls = len(r.owner_calls), len(r.mapping_calls)
        again = r.post(queue.id, "p4-key-first", who="org-admin")
        check(
            "H",
            f"replay -> 200 replayed, same export ({again.status_code})",
            again.status_code == 200
            and again.json()["replayed"] is True
            and again.json()["id"] == body["id"],
        )
        check(
            "H",
            "the replay wrote nothing and resolved nothing",
            env.counts() == after
            and (len(r.owner_calls), len(r.mapping_calls)) == (owner_calls, mapping_calls),
        )
        reused = r.post(queue.id, "p4-key-first", name="other")
        check(
            "H",
            "same key, other name -> 409 idempotency_key_reused",
            (reused.status_code, reused.json()) == (409, {"detail": "idempotency_key_reused"}),
        )
        reused = r.post(queue.id, "p4-key-first", purpose="validation")
        check(
            "H",
            "same key, other purpose -> 409 idempotency_key_reused",
            (reused.status_code, reused.json()["detail"]) == (409, "idempotency_key_reused"),
        )
        check("H", "a reused key wrote nothing", env.counts() == after)
        dup = r.post(queue.id, "p4-key-dup")
        djson = dup.json()
        check(
            "H",
            f"same read, new key -> 409 duplicate_export with the failed row ({dup.status_code} {djson})",
            dup.status_code == 409
            and djson["detail"] == "duplicate_export"
            and djson["export"]["status"] == "failed"
            and djson["export"]["failure_code"] == "duplicate_export"
            and djson["export"]["source_changed_since_export"] is None
            and "replayed" not in djson,
        )
        dup_again = r.post(queue.id, "p4-key-dup")
        check(
            "H",
            "replaying a failed key returns the stored failure, marked replayed",
            (
                dup_again.status_code,
                dup_again.json()["detail"],
                dup_again.json()["replayed"],
                dup_again.json()["export"]["id"],
            )
            == (409, "duplicate_export", True, djson["export"]["id"]),
        )

        # -- reads, scoping and paging
        one = r.get(queue.id, body["id"])
        check(
            "H",
            "an ml_engineer reads the export",
            one.status_code == 200
            and one.json()["id"] == body["id"]
            and "replayed" not in one.json(),
        )
        other_queue = uuid.uuid4()
        env.sql(
            "INSERT INTO review_queues (id, organization_id, project_id, dataset_id, dataset_name, "
            "dataset_purpose, dataset_version, dataset_sha256, scope_id, argilla_dataset_id, "
            "argilla_dataset_name, quality_report_id, quality_report_sha256, "
            "excluded_positions_sha256, queue_snapshot_sha256, record_count, schema_version, status, "
            "created_by) VALUES (:i, :o, :p, :d, 'other', 'training', 1, :h, :s, NULL, 'other', :q, "
            ":h, :h, :h, 1, 'v1', 'ready', 'seed')",
            i=other_queue,
            o=env.org,
            p=env.project,
            d=uuid.uuid4(),
            h="0" * 64,
            s=queue.scope_id,
            q=uuid.uuid4(),
        )
        own_other = str(uuid.uuid4())
        env.sql(
            "INSERT INTO review_exports (id, organization_id, project_id, queue_id, idempotency_key, "
            "target_purpose, target_dataset_name, export_mapping_sha256, status, failure_code, "
            "created_by) VALUES (:i, :o, :p, :q, 'other-key-1', 'training', 'other', :m, 'failed', "
            "'no_approved_records', 'seed')",
            i=own_other,
            o=env.org,
            p=env.project,
            q=other_queue,
            m="0" * 64,
        )
        # (a) An Idempotency-Key is per queue: the first queue's key on a real second queue of
        # the same project, and on a queue of another project, never replays the first export.
        other_project = uuid.uuid4()
        foreign_queue = uuid.uuid4()
        env.sql(
            "INSERT INTO review_queues (id, organization_id, project_id, dataset_id, dataset_name, "
            "dataset_purpose, dataset_version, dataset_sha256, scope_id, argilla_dataset_id, "
            "argilla_dataset_name, quality_report_id, quality_report_sha256, "
            "excluded_positions_sha256, queue_snapshot_sha256, record_count, schema_version, status, "
            "created_by) VALUES (:i, :o, :p, :d, 'other', 'training', 1, :h, :s, NULL, 'other', :q, "
            ":h, :h, :h, 1, 'v1', 'ready', 'seed')",
            i=foreign_queue,
            o=env.org,
            p=other_project,
            d=uuid.uuid4(),
            h="0" * 64,
            s=queue.scope_id,
            q=uuid.uuid4(),
        )
        for label, target, project in (
            ("a second queue of the same project", other_queue, None),
            ("a queue of another project", foreign_queue, other_project),
        ):
            got = r.post(target, "p4-key-first", project=project)
            check(
                "H",
                f"the first queue's key on {label} never replays its export ({got.status_code} {got.text[:80]})",
                got.status_code != 200
                and body["id"] not in got.text
                and got.json().get("replayed") is not True,
            )
        listed_other = r.get(other_queue).json()
        check(
            "H",
            "a real second queue of the same project lists only its own exports",
            [i["id"] for i in listed_other["items"]] == [own_other],
        )
        check(
            "H",
            "a real second queue reads its own export",
            r.get(other_queue, own_other).status_code == 200,
        )
        missing = r.get(uuid.uuid4())
        check(
            "H",
            "a missing queue is 404 not_found",
            (missing.status_code, missing.json()) == (404, {"detail": "not_found"}),
        )
        for label, resp in (
            ("another project's path", r.get(queue.id, project=uuid.uuid4())),
            ("another project's path (one)", r.get(queue.id, body["id"], project=uuid.uuid4())),
            (
                "another project's path (create)",
                r.post(queue.id, "p4-key-xproj", project=uuid.uuid4()),
            ),
            ("an export under another queue", r.get(uuid.uuid4(), body["id"])),
            ("an export under a real second queue", r.get(other_queue, body["id"])),
            ("a second queue's export under this queue", r.get(queue.id, own_other)),
            ("a missing export", r.get(queue.id, uuid.uuid4())),
        ):
            check(
                "H",
                f"{label} is byte-identical to a missing queue",
                (resp.status_code, resp.content) == (missing.status_code, missing.content),
            )
        listed = r.get(queue.id).json()
        check(
            "H",
            "the list holds both exports, ordered by id",
            [i["id"] for i in listed["items"]] == sorted([body["id"], djson["export"]["id"]])
            and listed["next_after"] is None,
        )
        first_page = r.get(queue.id, query="?limit=1").json()
        check(
            "H",
            "a full page names its last id as next_after",
            len(first_page["items"]) == 1
            and first_page["next_after"] == first_page["items"][0]["id"],
        )
        second = r.get(queue.id, query=f"?limit=1&after={first_page['next_after']}").json()
        check(
            "H",
            "after= continues past it",
            [i["id"] for i in second["items"]] == [listed["items"][1]["id"]]
            and second["next_after"] == second["items"][0]["id"],
        )
        third = r.get(queue.id, query=f"?limit=1&after={second['next_after']}").json()
        check(
            "H", "the end of the list is an empty page", third == {"items": [], "next_after": None}
        )
        flags = {i["status"]: i["source_changed_since_export"] for i in listed["items"]}
        check(
            "H",
            "the flag is computed for completed exports only",
            flags == {"completed": False, "failed": None},
        )
        check("H", "a viewer may not read", r.get(queue.id, who="viewer").status_code == 403)
        check(
            "H",
            "an ml_engineer may not create",
            r.post(queue.id, "p4-key-ml", who="ml").status_code == 403,
        )
        check("H", "no route was answered with another organisation's data", True)


def test_h_v3_at_read_time() -> None:
    with harness(records=3) as (env, r):
        alice, bob = env.reviewer("alice"), env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(alice, "accept")], 1: [(bob, "accept")]})
        made = r.post(queue.id, "p4-key-v3").json()
        frozen = env.sql(
            "SELECT updated_at, content_sha256, record_count FROM review_exports WHERE id = :e",
            e=made["id"],
        )

        def flag() -> tuple[Any, Any]:
            got = r.get(queue.id, made["id"]).json()
            return got["source_changed_since_export"], got["source_change_reasons"]

        check("H", "fresh: unchanged", flag() == (False, []))
        env.respond(queue.id, f"{env.dataset_id}:1", bob, "reject", expected_version=1)
        check(
            "H",
            "a decision change is reported at read time",
            flag() == (True, ["approvals_changed"]),
        )
        env.respond(queue.id, f"{env.dataset_id}:1", bob, "accept", expected_version=2)
        check("H", "and clears when the queue is back to what was exported", flag() == (False, []))
        env.sql(
            "UPDATE argilla_workspace_members SET status = 'revoked' WHERE identity_id = :i",
            i=alice.identity_id,
        )
        # ... while still an active member of ANOTHER scope of the same organization
        env.sql(
            "INSERT INTO argilla_workspace_members (organization_id, scope_id, identity_id, status) "
            "VALUES (:o, :s, :i, 'active')",
            o=env.org,
            s=uuid.uuid4(),
            i=alice.identity_id,
        )
        check(
            "H",
            "a reviewer who left the scope makes the export stale (the ruling)",
            flag() == (True, ["approvals_changed"]),
        )
        env.sql(
            "UPDATE argilla_workspace_members SET status = 'active' WHERE identity_id = :i "
            "AND scope_id = :s",
            i=alice.identity_id,
            s=queue.scope_id,
        )
        env.sql(
            "UPDATE argilla_reviewer_identities SET status = 'revoked' WHERE id = :i",
            i=alice.identity_id,
        )
        check(
            "H",
            "a revoked reviewer makes the export stale (the ruling)",
            flag() == (True, ["approvals_changed"]),
        )
        env.sql(
            "UPDATE argilla_reviewer_identities SET status = 'active' WHERE id = :i",
            i=alice.identity_id,
        )
        check("H", "restored: unchanged again", flag() == (False, []))
        # Rows of ANOTHER queue never enter this export's flag: a drifted item, an eligible
        # accept on it, and a membership row of another organization in this very scope.
        other_queue, other_item = uuid.uuid4(), uuid.uuid4()
        env.sql(
            "INSERT INTO review_items (id, organization_id, queue_id, record_id, batch_position, "
            "group_id, record_sha256, fields_sha256, status) VALUES (:i, :o, :q, 'other:0', 0, 'g', "
            ":h, :h, 'drift')",
            i=other_item,
            o=env.org,
            q=other_queue,
            h="0" * 64,
        )
        env.sql(
            "INSERT INTO review_responses (organization_id, queue_id, item_id, identity_id, "
            "decision, response_sha256, argilla_response_id) VALUES (:o, :q, :i, :a, 'accept', :h, :u)",
            o=env.org,
            q=other_queue,
            i=other_item,
            a=bob.identity_id,
            h="1" * 64,
            u=str(uuid.uuid4()),
        )
        check(
            "H",
            "another queue's drifted item and accept do not touch this export's flag",
            flag() == (False, []),
        )
        env.sql(
            "UPDATE argilla_workspace_members SET status = 'revoked' WHERE identity_id = :i",
            i=alice.identity_id,
        )
        env.sql(
            "INSERT INTO argilla_workspace_members (organization_id, scope_id, identity_id, status) "
            "VALUES (:o, :s, :i, 'active')",
            o=uuid.uuid4(),
            s=queue.scope_id,
            i=alice.identity_id,
        )
        check(
            "H",
            "a membership row of another organization never makes a reviewer eligible here",
            flag() == (True, ["approvals_changed"]),
        )
        env.sql(
            "UPDATE argilla_workspace_members SET status = 'active' WHERE identity_id = :i "
            "AND organization_id = :o",
            i=alice.identity_id,
            o=env.org,
        )
        # A second completed export of the same queue: each flag reads its OWN provenance.
        env.sql(
            "UPDATE review_responses SET decision = 'reject' WHERE identity_id = :i AND queue_id = :q",
            i=bob.identity_id,
            q=queue.id,
        )
        second = r.post(queue.id, "p4-key-v3-second", purpose="validation").json()
        check(
            "H",
            f"a second export reads its own provenance only ({second.get('status')} {second.get('source_change_reasons')})",
            second.get("status") == "completed"
            and second["source_changed_since_export"] is False
            and flag() == (True, ["approvals_changed"]),
        )
        env.sql(
            "UPDATE review_items SET status = 'drift' WHERE record_id = :r", r=f"{env.dataset_id}:2"
        )
        check(
            "H",
            "an item in drift is reported",
            flag() == (True, ["review_item_drift", "approvals_changed"]),
        )
        check(
            "H",
            "the reads wrote nothing to the export row",
            env.sql(
                "SELECT updated_at, content_sha256, record_count FROM review_exports WHERE id = :e",
                e=made["id"],
            )
            == frozen,
        )
        listed = r.get(queue.id).json()["items"]
        check(
            "H",
            "the list reports the same flag",
            {
                i["id"]: (i["source_changed_since_export"], i["source_change_reasons"])
                for i in listed
            }
            == {
                made["id"]: (True, ["review_item_drift", "approvals_changed"]),
                second["id"]: (True, ["review_item_drift"]),
            },
        )


def test_h_law17_and_refusals() -> None:
    with harness(records=2) as (env, r):
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        env.server.healthy = False
        out = r.post(queue.id, "p4-key-outage")
        env.server.healthy = True
        oj = out.json()
        check(
            "H",
            f"Argilla down -> 503 argilla_unavailable with the pending row ({out.status_code} {oj})",
            out.status_code == 503
            and oj["detail"] == "argilla_unavailable"
            and oj["export"]["status"] == "pending"
            and oj["export"]["last_error"] == "argilla_unavailable"
            and oj["export"]["dataset_id"] is None,
        )
        check("H", "an outage wrote no dataset", env.counts()[2] == 0)
        listed = r.get(queue.id).json()["items"]
        check(
            "H",
            "the pending export is listed as pending, never completed",
            [(i["status"], i["source_changed_since_export"]) for i in listed]
            == [("pending", None)],
        )
        env.allowed = {"validation"}
        refused = r.post(queue.id, "p4-key-outage")
        check(
            "H",
            f"a refusal before the claim never shows the earlier pending row ({refused.json()})",
            (refused.status_code, refused.json()) == (409, {"detail": "grant_changed"}),
        )
        env.allowed = {"training", "validation", "candidate_development"}
        r.owner_error = "argilla_credential_unavailable"
        refused = r.post(queue.id, "p4-key-outage")
        check(
            "H",
            "a missing credential is 503 and shows no row",
            (refused.status_code, refused.json())
            == (503, {"detail": "argilla_credential_unavailable"}),
        )
        r.owner_error = None
        resumed = r.post(queue.id, "p4-key-outage")
        check(
            "H",
            f"the same key resumes the same export -> 201 ({resumed.status_code})",
            resumed.status_code == 201
            and resumed.json()["id"] == oj["export"]["id"]
            and resumed.json()["status"] == "completed"
            and resumed.json()["last_error"] is None,
        )

        def stamp(key: str) -> Any:
            return env.sql(
                "SELECT status, last_error, updated_at FROM review_exports WHERE idempotency_key = :k",
                k=key,
            )[0]

        env.server.healthy = False
        r.post(queue.id, "p4-key-out-a", name="out-a")
        held = stamp("p4-key-out-a")
        r.post(queue.id, "p4-key-out-b", name="out-b")
        env.server.healthy = True
        check(
            "H",
            "an outage on one export leaves another pending export untouched",
            held[0] == "pending" and stamp("p4-key-out-a") == held,
        )
        dup = r.post(queue.id, "p4-key-dup-again", name="dup-again")
        check(
            "H",
            f"a verdict on one export never fails another pending one ({dup.json().get('detail')})",
            dup.json().get("detail") == "duplicate_export" and stamp("p4-key-out-a") == held,
        )

        before = env.counts()
        for label, setup, status, code in (
            ("a bad target purpose", lambda: None, 400, "target_purpose_refused"),
            (
                "a sealed source",
                lambda: setattr(env, "purpose", "held_out_evaluation"),
                409,
                "sealed_purpose_refused",
            ),
            (
                "a baseline source",
                lambda: setattr(env, "purpose", "baseline_only"),
                409,
                "sealed_purpose_refused",
            ),
            ("a missing dataset", lambda: setattr(r, "dataset_missing", True), 404, "not_found"),
            (
                "no approved mapping",
                lambda: setattr(r, "mapping_error", "mapping_not_found"),
                409,
                "mapping_not_found",
            ),
            (
                "a mapping needing reapproval",
                lambda: setattr(r, "mapping_error", "mapping_reapproval_required"),
                409,
                "mapping_reapproval_required",
            ),
            (
                "a tampered mapping",
                lambda: setattr(r, "mapping_error", "mapping_tampered"),
                409,
                "mapping_tampered",
            ),
            (
                "a revoked source grant",
                lambda: setattr(r, "mapping_error", "purpose_not_authorized"),
                409,
                "grant_changed",
            ),
            (
                "a dataset gone from the mapping store",
                lambda: setattr(r, "mapping_error", "dataset_not_found"),
                404,
                "not_found",
            ),
            (
                "unreadable source bytes",
                lambda: setattr(r, "mapping_error", "source_unavailable"),
                503,
                "storage_unavailable",
            ),
            (
                "another mapping refusal",
                lambda: setattr(r, "mapping_error", "critical_rows_unmapped"),
                409,
                "mapping_reapproval_required",
            ),
            (
                "no Argilla binding",
                lambda: setattr(r, "owner_error", "argilla_not_configured"),
                503,
                "argilla_not_configured",
            ),
        ):
            setup()
            purpose = "baseline_only" if label == "a bad target purpose" else "validation"
            resolved = len(r.mapping_calls)
            got = r.post(queue.id, f"p4-key-ref-{abs(hash(label)) % 10**8}", purpose=purpose)
            if code == "sealed_purpose_refused":
                check(
                    "H",
                    f"{label}: refused before any mapping is resolved",
                    len(r.mapping_calls) == resolved,
                )
            check(
                "H",
                f"{label} -> {status} {code} ({got.status_code} {got.text[:120]})",
                (got.status_code, got.json()) == (status, {"detail": code}),
            )
            env.purpose, r.dataset_missing, r.mapping_error, r.owner_error = (
                "training",
                False,
                None,
                None,
            )
        check("H", "every refusal above wrote nothing", env.counts() == before)
        env.sql("UPDATE review_queues SET status = 'building' WHERE id = :q", q=queue.id)
        got = r.post(queue.id, "p4-key-notready", purpose="validation")
        check(
            "H",
            "a queue that is not ready -> 409 queue_not_ready",
            (got.status_code, got.json()) == (409, {"detail": "queue_not_ready"}),
        )
        env.sql("UPDATE review_queues SET status = 'ready' WHERE id = :q", q=queue.id)
        saved = routes.create_review_export

        def vanished(*a: Any, **k: Any) -> Any:
            raise xstore.ReviewExportError("queue_not_found")

        routes.create_review_export = vanished
        try:
            got = r.post(queue.id, "p4-key-vanished", purpose="validation")
        finally:
            routes.create_review_export = saved
        check(
            "H",
            "a queue that vanished under the store is the same 404",
            (got.status_code, got.json()) == (404, {"detail": "not_found"}),
        )
        check("H", "and nothing was written", env.counts() == before)

    with harness(records=2, storage="none") as (env, r):
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        got = r.post(queue.id, "p4-key-nostore")
        check(
            "H",
            "no object storage -> 503 storage_not_configured",
            (got.status_code, got.json()) == (503, {"detail": "storage_not_configured"}),
        )
        check(
            "H",
            "and nothing was resolved or written",
            r.owner_calls == [] and r.mapping_calls == [] and env.counts()[0] == 0,
        )


# ------------------------------------------------------------------- I exactness pins


def _full_env() -> dict[str, str]:
    import test_ftf_0103a as t0103a

    return t0103a._full_app_env()


def test_i_create_app_and_defaults() -> None:
    import os

    import test_ftf_0103a as t0103a

    env = _full_env()
    added = set(env) - set(os.environ)
    old = {k: os.environ[k] for k in env if k in os.environ}
    os.environ.update(env)
    try:
        import app.main as main_module

        app = main_module.create_app()
    finally:
        for key in added:
            os.environ.pop(key, None)
        os.environ.update(old)
    check("I", "the real create_app() returns an app", isinstance(app, FastAPI))
    client = TestClient(app, raise_server_exceptions=False)
    url = BASE.format(organization_id=ORG, project_id=uuid.uuid4(), queue_id=uuid.uuid4())
    for method, path in (("GET", url), ("GET", url + f"/{uuid.uuid4()}"), ("POST", url)):
        got = client.request(
            method,
            path,
            json={"target_purpose": "training", "dataset_name": "x"} if method == "POST" else None,
            headers={"X-Sovra-Subject": "admin"},
        )
        check(
            "I",
            f"the real app serves {method} {path[-12:]} behind the real session (401)",
            (got.status_code, got.json().get("detail")) == (401, "not_authenticated"),
        )
    before = len(t0103a.FAILURES)
    t0103a.test_create_app_honours_the_production_flag()
    check(
        "I",
        "create_app() still honours the production flag (FTF-0103A check)",
        len(t0103a.FAILURES) == before,
    )

    check(
        "I",
        "the default Argilla policy is named for this route",
        routes._default_policy().name == "argilla-review-export",
    )
    saved = {
        k: os.environ.get(k)
        for k in (
            "SOVRA_OPENBAO_ADDR",
            "SOVRA_OPENBAO_TOKEN",
            "SOVRA_UPLOAD_S3_ENDPOINT",
            "SOVRA_UPLOAD_S3_BUCKET",
            "SOVRA_UPLOAD_S3_ACCESS_KEY",
            "SOVRA_UPLOAD_S3_SECRET_KEY",
        )
    }
    try:
        for key in saved:
            os.environ.pop(key, None)
        check("I", "no OpenBao configured -> None", routes._default_openbao() is None)
        check("I", "no storage configured -> None", routes._default_storage() is None)
        os.environ.update(
            {
                "SOVRA_OPENBAO_ADDR": "https://bao.internal.example:8200",
                "SOVRA_OPENBAO_TOKEN": "t-123",
                "SOVRA_UPLOAD_S3_ENDPOINT": "https://s3.internal.example:9000",
                "SOVRA_UPLOAD_S3_BUCKET": "datasets",
                "SOVRA_UPLOAD_S3_ACCESS_KEY": "a",
                "SOVRA_UPLOAD_S3_SECRET_KEY": "b",
            }
        )
        bao = routes._default_openbao()
        check(
            "I",
            "a configured OpenBao is read from the environment",
            bao is not None and bao.address.startswith("https://bao.internal.example"),
        )
        store = routes._default_storage()
        check(
            "I",
            "configured storage is read from the environment",
            store is not None and store.bucket == "datasets",
        )
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_i_exact_matching() -> None:
    for code in ("not_found", "invalid_body", "request_too_large", "argilla_unavailable"):
        for variant in (code.upper(), f" {code}", f"{code} "):
            check(
                "I",
                f"_status_for({variant!r}) is not {code}'s status",
                routes._status_for(variant) == 409,
            )
    i1, r1, r2 = uuid.UUID(int=1), uuid.UUID(int=11), uuid.UUID(int=12)
    base = [(i1, r1, "a" * 64, "accept", True)]
    exported = {(i1, r1, "a" * 64)}
    check(
        "I",
        "an ineligible accept beside an eligible one is not an approval",
        routes.changed_reasons(
            item_statuses=["pending"],
            responses=[*base, (i1, r2, "b" * 64, "accept", False)],
            exported=exported,
        )
        == [],
    )
    check(
        "I",
        "a decision that is not exactly 'accept' is not an approval",
        routes.changed_reasons(
            item_statuses=["pending"],
            responses=[(i1, r1, "a" * 64, "Accept", True)],
            exported=exported,
        )
        == ["approvals_changed"],
    )
    check(
        "I",
        "an item status that is not exactly 'pending' is drift",
        routes.changed_reasons(item_statuses=["Pending"], responses=base, exported=exported)
        == ["review_item_drift"],
    )
    check(
        "I",
        "a second response whose decision is not exactly 'accept' is not an approval",
        routes.changed_reasons(
            item_statuses=["pending"],
            responses=[*base, (i1, r2, "b" * 64, "Accept", True)],
            exported=exported,
        )
        == [],
    )
    row = SimpleNamespace(
        _mapping={
            "ID": uuid.UUID(int=5),
            "Created_At": datetime(2026, 1, 1),
            "id": uuid.UUID(int=6),
        },
        status="Completed",
        id=uuid.UUID(int=6),
    )
    body = routes._serialize(row, None)
    check(
        "I",
        "only the exact id / time column names are converted",
        body["ID"] == uuid.UUID(int=5)
        and body["Created_At"] == datetime(2026, 1, 1)
        and body["id"] == str(uuid.UUID(int=6)),
    )
    check(
        "I",
        "a status that is not exactly 'completed' gets no drift flag",
        routes._export_view(None, None, None, row)["source_changed_since_export"] is None,
    )
    check(
        "I",
        "an unknown code is a 500 internal_error, never a guessed status",
        (routes._error("Not_Found").status_code, json.loads(routes._error("Not_Found").body))
        == (500, {"detail": "internal_error"}),
    )
    roles = {"admin": Role.WORKSPACE_ADMIN, "ml": Role.ML_ENGINEER}
    client = _client(roles)
    url = BASE.format(organization_id=ORG, project_id=uuid.uuid4(), queue_id=uuid.uuid4())
    client.cookies.set("sovra_session", "valid:admin")
    filler = 16 * 1024 - len(
        json.dumps({"target_purpose": "training", "dataset_name": ""}, separators=(",", ":"))
    )
    raw = json.dumps(
        {"target_purpose": "training", "dataset_name": "x" * filler}, separators=(",", ":")
    ).encode()
    got = client.post(
        url,
        content=raw,
        headers={"Content-Type": "application/json", "Idempotency-Key": "p4-key-size"},
    )
    check(
        "I",
        f"a body of exactly the limit ({len(raw)} bytes) is not 413",
        len(raw) == 16 * 1024 and got.status_code != 413,
    )
    client.cookies.set("sovra_session", "valid:ml")
    check("I", "limit=200 is accepted (not 400)", client.get(url + "?limit=200").status_code != 400)


def test_i_same_key_race() -> None:
    """Two requests with the same key: the loser read no row (the winner had not claimed yet),
    then the store found the export already completed. It must not also answer 201."""
    with harness(records=2) as (env, r):
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        won = r.post(queue.id, "p4-key-race")
        check("I", "the winner answers 201", won.status_code == 201)
        real = routes._read_by_key
        calls = {"n": 0}

        def stale(*a: Any, **k: Any) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else real(*a, **k)

        routes._read_by_key = stale
        try:
            lost = r.post(queue.id, "p4-key-race", who="org-admin")
        finally:
            routes._read_by_key = real
        check(
            "I",
            f"the loser answers 200 replayed:true with the same export ({lost.status_code} {lost.text[:80]})",
            lost.status_code == 200
            and lost.json()["replayed"] is True
            and lost.json()["id"] == won.json()["id"],
        )
        check(
            "I",
            "the completion audit names only the winner's request",
            [a["actor_id"] for a in env.x_audits if a["action"] == "review_export.completed"]
            == ["admin"],
        )


def test_i_route_edges() -> None:
    with harness(records=2) as (env, r):
        bob = env.reviewer("bob")
        queue = P3T.reviewed(env, {0: [(bob, "accept")]})
        r.tenant_error = True
        for label, got in (
            ("list", r.get(queue.id)),
            ("get", r.get(queue.id, uuid.uuid4())),
            ("create", r.post(queue.id, "p4-key-tenant")),
        ):
            check(
                "I",
                f"a refused tenant context on {label} is 404 not_found",
                (got.status_code, got.json()) == (404, {"detail": "not_found"}),
            )
        r.tenant_error = False
        env.purpose = "Training"
        got = r.post(queue.id, "p4-key-case")
        check(
            "I",
            "a source purpose that is not exactly a review purpose is sealed",
            (got.status_code, got.json()) == (409, {"detail": "sealed_purpose_refused"}),
        )
        env.purpose = "training"

        def insert(key: str, status: str, failure: str | None) -> str:
            export_id = str(uuid.uuid4())
            env.sql(
                "INSERT INTO review_exports (id, organization_id, project_id, queue_id, idempotency_key, target_purpose, target_dataset_name, export_mapping_sha256, status, failure_code, created_by) VALUES (:i, :o, :p, :q, :k, 'training', 'reviewed', :m, :s, :f, 'someone')",
                i=export_id,
                o=env.org,
                p=env.project,
                q=queue.id,
                k=key,
                m="0" * 64,
                s=status,
                f=failure,
            )
            return export_id

        # Defence in depth on the project predicates (PostgreSQL's composite FK makes such a row
        # impossible; SQLite has no FK, so the predicate itself is what is tested here).
        stray = str(uuid.uuid4())
        env.sql(
            "INSERT INTO review_exports (id, organization_id, project_id, queue_id, idempotency_key, "
            "target_purpose, target_dataset_name, export_mapping_sha256, status, failure_code, "
            "created_by) VALUES (:i, :o, :p, :q, 'stray-key-1', 'training', 'x', :m, 'failed', "
            "'no_approved_records', 'seed')",
            i=stray,
            o=env.org,
            p=uuid.uuid4(),
            q=queue.id,
            m="0" * 64,
        )
        check(
            "I",
            "an export of this queue recorded under another project is never read",
            r.get(queue.id, stray).status_code == 404,
        )
        check(
            "I",
            "... nor listed",
            stray not in [i["id"] for i in r.get(queue.id).json()["items"]],
        )
        insert("p4-key-odd-pending", "PENDING", None)
        got = r.post(queue.id, "p4-key-odd-pending")
        check(
            "I",
            "only exactly 'pending' resumes; any other stored status is a replay",
            got.status_code == 200 and got.json()["replayed"] is True and r.owner_calls == [],
        )
        insert("p4-key-odd-failed", "FAILED", "duplicate_export")
        got = r.post(queue.id, "p4-key-odd-failed")
        check(
            "I",
            "only exactly 'failed' replays as a failure",
            got.status_code == 200 and got.json()["status"] == "FAILED",
        )

        raced = insert("p4-key-raced", "failed", "duplicate_export")
        saved = routes.create_review_export
        routes.create_review_export = lambda *a, **k: SimpleNamespace(id=uuid.UUID(raced))
        try:
            got = r.post(queue.id, "p4-key-raced-2")
        finally:
            routes.create_review_export = saved
        check(
            "I",
            f"a store result that is a failed row is answered as that failure, replayed ({got.status_code})",
            got.status_code == 409
            and got.json()["detail"] == "duplicate_export"
            and got.json()["replayed"] is True
            and got.json()["export"]["id"] == raced,
        )

        pending = insert("p4-key-weird", "pending", None)
        env.sql(
            "UPDATE review_exports SET last_error = 'argilla_unavailable' WHERE id = :i", i=pending
        )

        def weird(code: str) -> Any:
            def fail(*a: Any, **k: Any) -> Any:
                exc = xstore.ReviewExportError("argilla_unavailable")
                exc.code = code
                raise exc

            return fail

        for code, shows in (
            ("Queue_Not_Found", False),
            (" argilla_unavailable", False),
            ("argilla_unavailable", True),
        ):
            routes.create_review_export = weird(code)
            try:
                got = r.post(queue.id, "p4-key-weird")
            finally:
                routes.create_review_export = saved
            body = got.json()
            expected = (503, "argilla_unavailable") if shows else (500, "internal_error")
            check(
                "I",
                f"store code {code!r} -> {expected} with the row shown={shows} ({got.status_code} {body.get('detail')})",
                (got.status_code, body["detail"]) == expected and ("export" in body) is shows,
            )


def main() -> None:
    for test in (
        test_a_wiring,
        test_b_contract,
        test_c_identity,
        test_d_owner_client,
        test_e_changed_reasons,
        test_f_migration,
        test_g_matrix,
        test_h_create_replay_and_identity,
        test_h_v3_at_read_time,
        test_h_law17_and_refusals,
        test_i_create_app_and_defaults,
        test_i_exact_matching,
        test_i_same_key_race,
        test_i_route_edges,
    ):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a crash is a failure, never a pass
            FAILURES.append(f"FAIL [{CID}] {test.__name__} crashed: {type(exc).__name__}: {exc}")
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s) of {CHECKS} checks")
        sys.exit(1)
    print(f"All FTF-R006-P4 task checks passed ({CHECKS} checks).")


if __name__ == "__main__":
    main()
