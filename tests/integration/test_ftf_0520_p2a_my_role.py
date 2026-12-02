#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc"
"""FTF-0520-P2a -- GET .../projects/{project_id}/my-role on the REAL path: real uvicorn, the
application's real session principal resolver (a signed `sovra_session` cookie), the real
membership table through `build_role_lookup`, real projects in two organizations, PostgreSQL 16
as the restricted `sovra_app` role with row-level security.

  M1  each of the six Section 6.4 roles, granted in the membership table, reads exactly its own
      role, and only {"role": ...}
  M2  a session with no membership in the organization, a foreign organization, a missing
      organization, a missing project, another organization's project (asked under the caller's
      own organization), and an org2 member asking org1: the SAME 404 bytes
  M3  no cookie, a cookie signed with another key, a revoked membership: 401 / 401 / 404
  M4  a membership changed in the table is read at request time (viewer -> workspace_admin)
  M5  the route writes nothing (every table's row count is unchanged)

Requires SOVRA_DATABASE_URL (migration owner) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_0520_p2a_my_role.py
"""

from __future__ import annotations

import http.client
import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from fastapi import FastAPI  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from test_ftf_0519_p1_split_manifests import (  # noqa: E402
    Env,
    _alembic,
    _app_role_url,
    _required_env,
    seed,
)
from test_ftf_0519_routes_postgres import running_app  # noqa: E402

from app.auth import oidc_login  # noqa: E402
from app.auth.membership_store import (  # noqa: E402
    build_role_lookup,
    grant_membership,
    revoke_membership,
)
from app.auth.my_role_routes import build_my_role_router  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME, SessionRevocationStore  # noqa: E402
from app.auth.rbac_middleware import Role  # noqa: E402
from app.auth.session_principal import SessionPrincipalResolver  # noqa: E402

CID = "FTF-0520-P2a-PG"
FAILURES: list[str] = []
ISSUER = "https://issuer.example"
KEY = b"p2a-signing-key-" + uuid.uuid4().hex.encode()
OTHER_KEY = b"p2a-other-key-" + uuid.uuid4().hex.encode()


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def cookie(subject: str, key: bytes = KEY) -> str:
    token, _csrf, _jti = oidc_login._issue_session_cookie(
        key, subject=subject, issuer=ISSUER, email=None
    )
    return f"{SESSION_COOKIE_NAME}={token}"


def get(url: str, path: str, cookie_header: str | None) -> tuple[int, bytes]:
    host, port = url.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=60)
    try:
        conn.request("GET", path, headers={"Cookie": cookie_header} if cookie_header else {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def path(org: Any, project: Any) -> str:
    return f"/api/v1/organizations/{org}/projects/{project}/my-role"


def counts(env: Env) -> dict[str, int]:
    tables = [
        r[0]
        for r in env.rows("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
    ]
    return {t: int(env.scalar(f'SELECT count(*) FROM "{t}"') or 0) for t in tables}


def grant(env: Env, org: uuid.UUID, subject: str, role: str) -> None:
    with Session(env.owner) as session:
        grant_membership(session, organization_id=org, issuer=ISSUER, subject=subject, role=role)
        session.commit()


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    migrated = _alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({migrated.stderr[-400:]})", migrated.returncode == 0)
    if migrated.returncode != 0:
        return finish()
    env = Env()
    env.owner = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    seed(env)
    w1, w2 = env.world("p2a-one"), env.world("p2a-two", org=2)
    for role in Role:
        grant(env, env.org1, f"p2a-{role.value}", role.value)
    grant(env, env.org2, "p2a-org2-admin", "organization_admin")
    grant(env, env.org1, "p2a-changing", "viewer")
    grant(env, env.org1, "p2a-revoked", "viewer")

    app = FastAPI()
    app.include_router(
        build_my_role_router(
            env.factory,
            principal_resolver=SessionPrincipalResolver(
                signing_key=KEY, max_age_seconds=3600, revocations=SessionRevocationStore()
            ),
            role_lookup=build_role_lookup(env.factory),
        )
    )
    before = counts(env)
    with running_app(app) as url:
        # M1
        for role in Role:
            status, body = get(url, path(env.org1, w1.project_id), cookie(f"p2a-{role.value}"))
            check(
                f"M1: {role.value} -> 200 {{role}} ({status} {body!r})",
                status == 200 and json.loads(body) == {"role": role.value},
            )
        # M2
        baseline = get(url, path(env.org1, uuid.uuid4()), cookie("p2a-viewer"))
        check(
            f"M2: a missing project is 404 not_found ({baseline})",
            baseline[0] == 404 and json.loads(baseline[1]) == {"detail": "not_found"},
        )
        for label, (org, project, who) in {
            "no membership": (env.org1, w1.project_id, "p2a-nobody"),
            "a foreign organization": (env.org2, w2.project_id, "p2a-viewer"),
            "a missing organization": (uuid.uuid4(), w1.project_id, "p2a-viewer"),
            "another organization's project": (env.org1, w2.project_id, "p2a-viewer"),
            "an org2 member asking org1": (env.org1, w1.project_id, "p2a-org2-admin"),
        }.items():
            got = get(url, path(org, project), cookie(who))
            check(
                f"M2: {label} -> the same 404 bytes as a missing project ({got})", got == baseline
            )
        own_org2 = get(url, path(env.org2, w2.project_id), cookie("p2a-org2-admin"))
        check(
            f"M2: the org2 admin reads its own role in org2 ({own_org2})",
            own_org2[0] == 200 and json.loads(own_org2[1]) == {"role": "organization_admin"},
        )
        # M3
        anon = get(url, path(env.org1, w1.project_id), None)
        check(
            f"M3: no cookie -> 401 not_authenticated ({anon})",
            anon[0] == 401 and json.loads(anon[1]) == {"detail": "not_authenticated"},
        )
        forged = get(
            url, path(env.org1, w1.project_id), cookie("p2a-organization_admin", OTHER_KEY)
        )
        check(f"M3: a cookie signed with another key -> 401 ({forged})", forged[0] == 401)
        with Session(env.owner) as session:
            revoke_membership(
                session, organization_id=env.org1, issuer=ISSUER, subject="p2a-revoked"
            )
            session.commit()
        revoked = get(url, path(env.org1, w1.project_id), cookie("p2a-revoked"))
        check(f"M3: a revoked membership -> the same 404 ({revoked})", revoked == baseline)
        # M4
        first = get(url, path(env.org1, w1.project_id), cookie("p2a-changing"))
        grant(env, env.org1, "p2a-changing", "workspace_admin")
        second = get(url, path(env.org1, w1.project_id), cookie("p2a-changing"))
        check(
            f"M4: the role is read at request time ({first} -> {second})",
            json.loads(first[1]) == {"role": "viewer"}
            and json.loads(second[1]) == {"role": "workspace_admin"},
        )
    # M5 (the membership edits above are the test's own; nothing else may move)
    after = counts(env)
    moved = {t for t in before if before[t] != after.get(t) and t != "memberships"}
    check(f"M5: the route wrote nothing (tables changed: {sorted(moved)})", not moved)
    app_engine.dispose()
    env.owner.dispose()
    finish()


def finish() -> None:
    if FAILURES:
        print(f"FTF-0520-P2a my-role (PG16): {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-0520-P2a my-role (PG16): all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
