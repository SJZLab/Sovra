#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined"
"""FTF-0520-P2a -- GET .../projects/{project_id}/my-role (app.auth.my_role_routes), no database.

The real-database proof (real session cookie, real membership table, real projects in two
organizations, RLS as sovra_app) is tests/integration/test_ftf_0520_p2a_my_role.py. This file
drives the real router in-process with an injected principal resolver, role lookup and project
seam, and pins what must hold whatever the database:

  A-ROLES   each of the six Section 6.4 roles gets 200 with exactly {"role": "<that role>"}
  A-404     no membership, a foreign organization, and a missing or foreign project are the SAME
            404 {"detail": "not_found"} (byte-identical)
  A-401     no session is 401 not_authenticated; a malformed organization id is the 404, a
            malformed project id FastAPI's 422
  A-INPUT   no request value (query, header, body) changes the role answered
  A-GUARD   the guard closure holds `allowed` (all six roles) and `role_lookup`, as FTF-0103A's and
            FTF-1504's introspection require
  A-CONTRACT the 04 contract declares the GET with MyRole {role: enum of the six roles}, required,
            no other property; the live app mounts the router
  A-LIVE    the REAL `app.main.create_app()` (fresh process, non-production settings, no boundary)
            mounts GET my-role; with the committed private-boundary manifest (no identity surface)
            the API refuses to start with IdentityProviderNotPermittedError -- the create_app
            paths this slice's mount line sits in, judged by this file (CI's mutation gate runs a
            PR's own task tests)
  A-SELF    each check turns RED on an in-memory fault of the module (403 for no membership, role
            from a query value, project check removed, an extra response field, role set narrowed)

Run directly: python3 tests/tasks/test_ftf_0520_p2a.py
"""

from __future__ import annotations

import inspect
import re
import sys
import types
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.auth import my_role_routes  # noqa: E402
from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.projects.project_crud import ProjectNotFoundError  # noqa: E402

CID = "FTF-0520-P2a"
FAILURES: list[str] = []
SOURCE = Path(my_role_routes.__file__).read_text()
ISSUER = "https://issuer.example"
ORG1, ORG2 = uuid.uuid4(), uuid.uuid4()
PROJECT1, PROJECT2 = uuid.uuid4(), uuid.uuid4()
PROJECTS = {ORG1: {PROJECT1}, ORG2: {PROJECT2}}


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{criterion}] {description}")


class World:
    """Principals by header value; memberships (issuer, subject, org) -> Role."""

    def __init__(self) -> None:
        self.memberships: dict[tuple[str, str, uuid.UUID], Role] = {}
        for role in Role:
            self.memberships[(ISSUER, f"u-{role.value}", ORG1)] = role
        self.memberships[(ISSUER, "u-org2-admin", ORG2)] = Role.ORGANIZATION_ADMIN
        # A lookup that ever returned a value outside the six roles must still be refused.
        self.memberships[(ISSUER, "u-stray", ORG1)] = cast(Role, "superuser")
        self.memberships[(ISSUER, "u-stray-case", ORG1)] = cast(Role, " VIEWER ")

    def resolve(self, request: Any) -> AuthenticatedPrincipal | None:
        subject = request.headers.get("x-test-subject")
        return AuthenticatedPrincipal(issuer=ISSUER, subject=subject) if subject else None

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return self.memberships.get((issuer, subject, organization_id))


def load(source: str) -> types.ModuleType:
    module = types.ModuleType("my_role_routes_under_test")
    module.__file__ = my_role_routes.__file__
    exec(compile(source, my_role_routes.__file__, "exec"), module.__dict__)  # noqa: S102
    return module


def client_for(module: types.ModuleType, world: World) -> TestClient:
    # The project seam: a session-scoped lookup that knows each organization's own projects.
    @contextmanager
    def scoped(_factory: Any, context: Any) -> Any:
        yield context

    def get_project(_session: Any, context: Any, project_id: uuid.UUID) -> Any:
        if project_id not in PROJECTS.get(context.organization_id, set()):
            raise ProjectNotFoundError(str(project_id))
        return object()

    module.tenant_scoped_session_for = scoped
    module.get_project = get_project
    app = FastAPI()
    app.include_router(
        module.build_my_role_router(
            lambda: None, principal_resolver=world.resolve, role_lookup=world.role_lookup
        )
    )
    return TestClient(app)


def path(org: Any, project: Any) -> str:
    return f"/api/v1/organizations/{org}/projects/{project}/my-role"


def behaviour_problems(module: types.ModuleType) -> list[str]:
    problems: list[str] = []
    c = client_for(module, World())

    def get(subject: str | None, org: Any, project: Any, **kw: Any) -> Any:
        headers = {"x-test-subject": subject} if subject else {}
        headers.update(kw.pop("headers", {}))
        return c.get(path(org, project), headers=headers, **kw)

    for role in Role:
        r = get(f"u-{role.value}", ORG1, PROJECT1)
        if r.status_code != 200 or r.json() != {"role": role.value}:
            problems.append(f"A-ROLES: {role.value} -> {r.status_code} {r.text}")
    baseline = get("u-viewer", ORG1, uuid.uuid4())
    if baseline.status_code != 404 or baseline.json() != {"detail": "not_found"}:
        problems.append(f"A-404: a missing project -> {baseline.status_code} {baseline.text}")
    for label, response in (
        ("no membership", get("u-stranger", ORG1, PROJECT1)),
        ("a foreign organization", get("u-viewer", ORG2, PROJECT2)),
        ("a missing organization", get("u-viewer", uuid.uuid4(), PROJECT1)),
        ("another organization's project", get("u-viewer", ORG1, PROJECT2)),
        ("a member of org2 on org1's project", get("u-org2-admin", ORG1, PROJECT1)),
        ("a role value outside the six roles", get("u-stray", ORG1, PROJECT1)),
        ("a role value that is a role only after trimming", get("u-stray-case", ORG1, PROJECT1)),
    ):
        if (response.status_code, response.content) != (baseline.status_code, baseline.content):
            problems.append(
                f"A-404: {label} -> {response.status_code} {response.text}, not the missing-project 404"
            )
    anon = get(None, ORG1, PROJECT1)
    if anon.status_code != 401 or anon.json() != {"detail": "not_authenticated"}:
        problems.append(f"A-401: no session -> {anon.status_code} {anon.text}")
    bad_org = get("u-viewer", "not-a-uuid", PROJECT1)
    if (bad_org.status_code, bad_org.content) != (baseline.status_code, baseline.content):
        problems.append(f"A-404: a malformed organization id -> {bad_org.status_code}, not the 404")
    if get("u-viewer", ORG1, "not-a-uuid").status_code != 422:
        problems.append("A-401: a malformed project id is not 422")
    for label, kw in (
        ("a role query value", {"params": {"role": "organization_admin"}}),
        ("a role header", {"headers": {"x-role": "organization_admin"}}),
        ("a subject query value", {"params": {"subject": "u-organization_admin"}}),
    ):
        r = get("u-viewer", ORG1, PROJECT1, **kw)
        if r.json() != {"role": "viewer"}:
            problems.append(f"A-INPUT: {label} changed the answer: {r.text}")
    return problems


def guard_problems(module: types.ModuleType) -> list[str]:
    router = module.build_my_role_router(lambda: None)
    route = router.routes[0]
    calls = [d.call for d in route.dependant.dependencies if inspect.isfunction(d.call)]
    if len(calls) != 1:
        return [f"A-GUARD: expected one guard dependency, got {len(calls)}"]
    nonlocals = inspect.getclosurevars(calls[0]).nonlocals
    problems: list[str] = []
    if "role_lookup" not in nonlocals:
        problems.append("A-GUARD: the guard closure has no role_lookup")
    allowed = nonlocals.get("allowed")
    if allowed is None or {str(getattr(r, "value", r)) for r in allowed} != {r.value for r in Role}:
        problems.append(f"A-GUARD: the guard admits {allowed}, not all six roles")
    return problems


def contract_problems(openapi: dict, main_src: str) -> list[str]:
    problems: list[str] = []
    item = openapi.get("paths", {}).get(my_role_routes.MY_ROLE_PATH, {})
    if "get" not in item:
        problems.append("A-CONTRACT: 04-interface.yaml has no GET my-role")
    else:
        responses = item["get"].get("responses", {})
        for status in ("200", "401", "404"):
            if status not in responses:
                problems.append(f"A-CONTRACT: no {status} response")
    schema = openapi.get("components", {}).get("schemas", {}).get("MyRole", {})
    if (
        set(schema.get("properties", {})) != {"role"}
        or schema.get("required") != ["role"]
        or schema.get("additionalProperties") is not False
        or set(schema.get("properties", {}).get("role", {}).get("enum", []))
        != {r.value for r in Role}
    ):
        problems.append(f"A-CONTRACT: MyRole is not exactly {{role: the six roles}}: {schema}")
    if not re.search(r"app\.include_router\(\s*build_my_role_router\(", main_src):
        problems.append("A-CONTRACT: the live app does not mount build_my_role_router")
    return problems


_LIVE_ENV = {
    "SOVRA_ENVIRONMENT": "staging",
    "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:unused@db.internal:5432/sovra",
    "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
    "SOVRA_PRIVACY_POLICY": "standard",
    "SOVRA_TLS_VERIFY": "true",
    "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
    "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
    "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
    # Plain http: accepted only outside production (OidcSettings' scheme rule), so a create_app
    # that wrongly decided "production" refuses to start.
    "SOVRA_OIDC_ISSUER": "http://idp.internal.example",
    "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
    "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
    "SOVRA_OIDC_REDIRECT_URI": "http://factory.internal.example/auth/callback",
    "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.internal.example/authorize",
    "SOVRA_OIDC_TOKEN_ENDPOINT": "http://idp.internal.example/token",
    "SOVRA_OIDC_JWKS_URI": "http://idp.internal.example/jwks",
    "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
    "SOVRA_OIDC_ALLOWED_ORIGIN": "http://factory.internal.example",
    "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
    "SOVRA_SESSION_SIGNING_KEY_VALUE": "not-a-real-signing-key",
}
_LIVE_SCRIPT = f"""
import json, sys
sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / "apps" / "api")!r}]
try:
    from app.main import create_app
    app = create_app()
    sys.path.insert(0, {str(ROOT / "tests" / "tasks")!r})
    from test_ftf_0103a import _flatten_routes
    paths = sorted({{p for p, _ in _flatten_routes(list(app.routes))}})
    print(json.dumps({{"outcome": "started", "mounted": {my_role_routes.MY_ROLE_PATH!r} in paths}}))
except Exception as exc:  # noqa: BLE001
    print(json.dumps({{"outcome": type(exc).__name__}}))
"""


def live_problems() -> list[str]:
    import json  # noqa: PLC0415
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    base = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
    problems: list[str] = []
    for label, extra, want in (
        ("no boundary", {}, {"outcome": "started", "mounted": True}),
        (
            "the committed boundary (no identity surface)",
            {
                "SOVRA_PRIVATE_BOUNDARY": str(
                    ROOT / "infra" / "policies" / "private_data_plane.yaml"
                )
            },
            {"outcome": "IdentityProviderNotPermittedError"},
        ),
    ):
        proc = subprocess.run(
            [sys.executable, "-c", _LIVE_SCRIPT],
            env={**base, **_LIVE_ENV, **extra},
            capture_output=True,
            text=True,
            timeout=300,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
        got = json.loads(lines[-1]) if lines else {"outcome": proc.stderr[-300:]}
        if got != want:
            problems.append(f"A-LIVE: create_app with {label} -> {got}, want {want}")
    return problems


def main() -> None:
    openapi = yaml.safe_load((ROOT / "packages/contracts/openapi/04-interface.yaml").read_text())
    main_src = (ROOT / "apps/api/app/main.py").read_text()
    module = load(SOURCE)
    for p in behaviour_problems(module):
        check("BEHAVIOUR", p, False)
    for p in guard_problems(module):
        check("A-GUARD", p, False)
    for p in contract_problems(openapi, main_src):
        check("A-CONTRACT", p, False)
    for p in live_problems():
        check("A-LIVE", p, False)

    def faulted(old: str, new: str) -> types.ModuleType | None:
        if old not in SOURCE:
            check("A-SELF", f"fault anchor missing: {old!r}", False)
            return None
        return load(SOURCE.replace(old, new, 1))

    faults: list[tuple[str, Callable[[], list[str]]]] = []
    for name, old, new in (
        (
            "403 for no membership",
            "            # No membership is indistinguishable from a missing or foreign organization.\n            raise _not_found()",
            '            raise HTTPException(status_code=403, detail="role_not_authorized")',
        ),
        (
            "project check removed",
            "                get_project(session, context, project_id)\n",
            "                pass\n",
        ),
        (
            "extra response field",
            'JSONResponse({"role": ctx.role.value})',
            'JSONResponse({"role": ctx.role.value, "subject": ctx.principal.subject})',
        ),
        (
            "role set narrowed",
            "_ALL_ROLES: frozenset[Role] = frozenset(Role)",
            "_ALL_ROLES: frozenset[Role] = frozenset(Role) - {Role.VIEWER}",
        ),
        (
            "401 turned into 404",
            'raise HTTPException(status_code=401, detail="not_authenticated")',
            "raise _not_found()",
        ),
    ):
        m = faulted(old, new)
        if m is not None:
            faults.append((name, lambda m=m: behaviour_problems(m) + guard_problems(m)))
    m = faulted(
        "    async def my_role(\n        organization_id: uuid.UUID,\n        project_id: uuid.UUID,\n        ctx: AuthorizedContext = dependency,\n    ) -> JSONResponse:\n",
        '    async def my_role(\n        organization_id: uuid.UUID,\n        project_id: uuid.UUID,\n        ctx: AuthorizedContext = dependency,\n        role: str | None = None,\n    ) -> JSONResponse:\n        if role:\n            return JSONResponse({"role": role})\n',
    )
    if m is not None:
        faults.append(("role taken from a query value", lambda m=m: behaviour_problems(m)))
    bad = yaml.safe_load((ROOT / "packages/contracts/openapi/04-interface.yaml").read_text())
    bad["components"]["schemas"]["MyRole"]["properties"]["members"] = {"type": "array"}
    faults.append(("contract lists members", lambda: contract_problems(bad, main_src)))
    faults.append(
        (
            "router not mounted",
            lambda: contract_problems(openapi, main_src.replace("build_my_role_router(", "x(", 2)),
        )
    )
    for name, run in faults:
        check("A-SELF", f"fault '{name}' is not detected", len(run()) > 0)

    if FAILURES:
        print(f"{CID}: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID}: all checks passed (6 roles, 6 not-found classes, {len(faults)} faults RED)")


if __name__ == "__main__":
    main()
