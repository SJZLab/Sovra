#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload"
"""FTF-R006-P4 -- the export routes on the live path, against the REAL stack: argilla-server 2.8.0
(the pinned compose stack), Sovra's PostgreSQL 16 migrated to head and used as the restricted
`sovra_app` role, the live SeaweedFS S3 API and, in CI, a real OpenBao built from the pinned commit.

The router is `build_review_export_router` served by real uvicorn with the application's REAL
session principal resolver (signed `sovra_session` cookies) and the REAL DB-backed membership role
lookup. The Argilla provisioning client is built by the route itself from the scope's FTF-R002
component binding (endpoint + an OpenBao secret reference); the field mapping is the source
dataset's approved FTF-H011 mapping, proposed and approved through the real mapping store. The only
test-supplied dependency is the outbound connection policy, which here allows plain http to the
loopback Argilla container (production default: https-only).

  Y1  migration 0047 (V2): upgrade / downgrade BY REVISION NAME / upgrade; one Alembic head with
      0047 on its chain; the composite approval -> response binding exists and the old key is gone;
      a provenance row naming another reviewer's response is accepted at 0046 and refused at 0047
  Y2  auth: 401 without / with a forged session, 403 for viewer (read) and ml_engineer (create),
      a foreign organisation's admin is 403 on our path; RBAC writes nothing
  Y3  create: 201, completed on the real server and storage; `created_by` and the audit actor are
      the SESSION subject; a body carrying actor / tenant fields is 400 and writes nothing; identity
      headers are ignored
  Y4  no existence leak: foreign organisation, foreign project, other queue, missing ids -> one
      byte-identical 404
  Y5  idempotency: same key and body -> 200 replayed, nothing resolved or called; same key, other
      body -> 409; same read under a new key -> 409 duplicate_export with the failed row visible
  Y6  V3 + the revocation ruling: after a decision change the completed export is byte-for-byte
      unchanged and reports source_changed_since_export; a revoked reviewer's accept stays in the
      earlier export and is not counted by a later one
  Y7  V1 on the real server: a non-member's accept is not counted at export time; a foreign record
      added to the Argilla dataset fails the export (export_source_drift), no dataset written
  Y9  A6: the REAL create_app() on the real database: list / get for a real session, 401 for a
      forged one, and its production https-only dial policy refusing the plain-http binding
      before any claim
  Y10 FTF-R006-P5b (Section 78.4 revalidation): after the queue was built on a clear report, a
      newer REAL quality report with an unresolved blocking issue makes the export 409
      quality_not_clear with nothing written (no export row, approval, dataset or session); a newer clear report
      lets the same key export 201
  Y11 FTF-R006-P5b (Section 78.4 lifecycle): the three blocks of docs/operations/argilla-lifecycle.md
      executed literally against the compose stack: the canonical export re-imports to the queued
      hashes; argilla-backup, then a real response written behind the Factory's back, then
      argilla-restore gives back exactly the backed-up records and responses, the reconcile finds
      no drift, the export reads as unchanged and the same read is still duplicate_export; a
      deleted OpenSearch index stops search and argilla-reindex restores it
  Y8  Law 17: Argilla really stopped -> 503 argilla_unavailable with the pending row; resumed with
      the same key after restart -> 201; a missing binding / storage / mapping is 503 / 409 with
      nothing written

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, ARGILLA_OWNER_API_KEY, a
`bao` binary (CI builds the pinned commit) and docker (compose `s3`). Local development without
OpenBao may set SOVRA_R006P2_LOCAL_NO_OPENBAO=1; the OpenBao leg is then NOT RUN.
Run: python3 tests/integration/test_argilla_review_export_routes.py
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

import argilla_real_support as real_argilla  # noqa: E402
import test_argilla_review_export as P3  # noqa: E402 -- the P3 real-stack world
import test_argilla_review_queue as P2  # noqa: E402
import test_ftf_0519_p1_split_manifests as T  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.integrations.argilla import review_mapping as rm  # noqa: E402
from packages.litellm_client import secret_manager_integration as smi  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.reviews.argilla_identity_store as identity_store  # noqa: E402
import app.reviews.review_export_routes as routes  # noqa: E402
import app.reviews.review_queue_store as store  # noqa: E402
from app.auth import oidc_login  # noqa: E402
from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME, SessionRevocationStore  # noqa: E402
from app.auth.rbac_middleware import Role  # noqa: E402
from app.auth.session_principal import SessionPrincipalResolver  # noqa: E402
from app.auth.tenant_isolation_query_guards import tenant_scoped_session  # noqa: E402
from app.datasets import dataset_mapping_store as mstore  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-R006-P4"
FAILURES: list[str] = []
ISSUER = P2.ISSUER
SIGNING_KEY = b"ftf-r006-p4-integration-signing-key"
REVISION = "0048_review_export_binding"
PREVIOUS = "0047_auto_config_inputs"
MAPPING_DOCUMENT = {
    "shape": "prompt_completion",
    "prompt": {"key": "prompt"},
    "completion": {"key": "completion"},
}


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("All FTF-R006-P4 integration checks passed.")
    sys.exit(0)


# ------------------------------------------------------------------------------------ http


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextlib.contextmanager
def running_app(app: FastAPI) -> Iterator[tuple[str, int]]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.02)
    try:
        yield ("127.0.0.1", port)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class Resp:
    def __init__(self, status: int, raw: bytes) -> None:
        self.status = status
        self.raw = raw
        try:
            self.json: Any = json.loads(raw) if raw else None
        except ValueError:
            self.json = None

    @property
    def detail(self) -> Any:
        return self.json.get("detail") if isinstance(self.json, dict) else None


class Client:
    def __init__(self, address: tuple[str, int]) -> None:
        self.address = address
        self.cookies: dict[str, str] = {}

    def login(self, name: str, subject: str, *, key: bytes = SIGNING_KEY) -> None:
        token, _csrf, _jti = oidc_login._issue_session_cookie(
            key, subject=subject, issuer=ISSUER, email=None
        )
        self.cookies[name] = token

    def call(
        self,
        method: str,
        path: str,
        who: str | None,
        body: Any = None,
        *,
        key: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Resp:
        sent = dict(headers or {})
        if who is not None:
            sent["Cookie"] = f"{SESSION_COOKIE_NAME}={self.cookies[who]}"
        if key is not None:
            sent["Idempotency-Key"] = key
        payload = None
        if body is not None:
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(*self.address, timeout=180)
        try:
            conn.request(method, path, body=payload, headers=sent)
            response = conn.getresponse()
            return Resp(response.status, response.read())
        finally:
            conn.close()


# ------------------------------------------------------------------------------- the world


class Counter:
    def __init__(self, fn: Any) -> None:
        self.fn, self.calls = fn, 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.fn()


class Live:
    """The P3 world plus the live-route wiring: memberships, the Argilla binding, the app."""

    def __init__(self, world: P3.World, openbao: OpenBaoConfig | None, vault: P2.LocalVault):
        self.world = world
        self.env = world.env
        self.openbao = openbao
        self.vault = vault
        env = self.env
        self.subjects = {
            "admin": "p4-admin",
            "admin2": "p4-org-admin",
            "ml": "p4-ml",
            "viewer": "p4-viewer",
            "foreign": "p4-foreign-admin",
        }
        with Session(env.owner) as session:
            for name, role, org in (
                ("admin", "workspace_admin", env.org1),
                ("admin2", "organization_admin", env.org1),
                ("ml", "ml_engineer", env.org1),
                ("viewer", "viewer", env.org1),
                ("foreign", "workspace_admin", env.org2),
            ):
                grant_membership(
                    session,
                    organization_id=org,
                    issuer=ISSUER,
                    subject=self.subjects[name],
                    role=role,
                )
            session.commit()
        # The scope's real Argilla binding: an internal service with its endpoint and the owner key
        # in OpenBao (the route resolves both itself).
        ref = env.scalar(
            "SELECT secret_reference FROM component_bindings WHERE id = :b", b=world._binding
        )
        parsed = smi.parse_secret_ref(ref)
        if openbao is not None:
            smi.store_secret_ref(
                config=openbao,
                mount=parsed.mount,
                path=parsed.path,
                field=parsed.field,
                value=world.server.owner_key,
            )
        else:
            vault.values[ref] = world.server.owner_key
        self.bind_argilla()
        self.openbao_factory = Counter(lambda: self.openbao or OpenBaoConfig("http://local", "t"))
        self.storage_factory = Counter(lambda: world.settings)
        self.policy_factory = Counter(lambda: world.server.policy)

    def bind_argilla(self, mode: str = "internal_service") -> None:
        self.env.execute(
            "UPDATE component_bindings SET deployment_mode = :m, approved_endpoint = :u WHERE id = :b",
            m=mode,
            u=None if mode == "worker_package" else self.world.server.base_url,
            b=self.world._binding,
        )

    def app(self, **over: Any) -> FastAPI:
        kwargs: dict[str, Any] = dict(
            principal_resolver=SessionPrincipalResolver(
                signing_key=SIGNING_KEY, max_age_seconds=3600, revocations=SessionRevocationStore()
            ),
            role_lookup=build_role_lookup(self.env.factory),
            openbao_factory=self.openbao_factory,
            storage_factory=self.storage_factory,
            argilla_policy_factory=self.policy_factory,
        )
        kwargs.update(over)
        app = FastAPI()
        app.include_router(routes.build_review_export_router(self.env.factory, **kwargs))
        return app

    def approve_mapping(self, dataset: Any) -> None:
        actor = mstore.MappingActor("user", "p4-mapping-admin", "workspace_admin", "req-map")
        ctx = self.world.ctx

        with tenant_scoped_session(self.env.factory, ctx.organization_id) as session:
            proposed = mstore.propose_dataset_mapping(
                session,
                ctx,
                project_id=self.world.project,
                dataset_id=dataset.id,
                mapping_document=MAPPING_DOCUMENT,
                storage=self.world.read_storage,
                actor=actor,
            )
            mstore.approve_dataset_mapping(
                session,
                ctx,
                project_id=self.world.project,
                mapping_id=proposed.id,
                expected_preview_sha256=proposed.preview_sha256,
                purpose=dataset.purpose,
                acknowledged_ignored_keys=[],
                storage=self.world.read_storage,
                actor=actor,
            )


def path(org: Any, project: Any, queue: Any, export: Any = None) -> str:
    base = f"/api/v1/organizations/{org}/projects/{project}/reviews/{queue}/exports"
    return base if export is None else f"{base}/{export}"


def body(purpose: str = "training", name: str = "reviewed-http") -> dict[str, str]:
    return {"target_purpose": purpose, "dataset_name": name}


# ---------------------------------------------------------------------------------- sections


def _alembic_ok(args: list[str], url: str, label: str) -> str:
    done = T._alembic(args, url)
    check(
        f"Y1: {label} runs cleanly ({done.returncode})\n{done.stderr[-2000:]}", done.returncode == 0
    )
    return done.stdout


def _bad_binding_insert(env: Any, ctx: Any, *, export_key: str) -> str | None:
    """As the app role: a pending export of the bound queue plus ONE provenance row that names
    response R of reviewer A while claiming reviewer B. Returns None when the database accepted it
    (always rolled back), else the violated constraint name."""
    queue_id, item_id, response_id, identity_id = env.rows(
        "SELECT r.queue_id, r.item_id, r.id, r.identity_id FROM review_responses r "
        "WHERE r.organization_id = :o ORDER BY r.created_at LIMIT 1",
        o=ctx.organization_id,
    )[0]
    other = env.scalar(
        "SELECT id FROM argilla_reviewer_identities WHERE organization_id = :o AND id <> :i LIMIT 1",
        o=ctx.organization_id,
        i=identity_id,
    )
    project = env.scalar("SELECT project_id FROM review_queues WHERE id = :q", q=queue_id)
    session = env.factory()
    try:
        session.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"),
            {"o": str(ctx.organization_id)},
        )
        export_id = session.execute(
            text(
                "INSERT INTO review_exports (organization_id, project_id, queue_id, idempotency_key, "
                "target_purpose, target_dataset_name, export_mapping_sha256, created_by) VALUES "
                "(:o, :p, :q, :k, 'training', 'bad', :m, 'p4') RETURNING id"
            ),
            {"o": ctx.organization_id, "p": project, "q": queue_id, "k": export_key, "m": "0" * 64},
        ).scalar()
        session.execute(
            text(
                "INSERT INTO review_export_approvals (organization_id, export_id, queue_id, item_id, "
                "response_id, identity_id, record_id, record_sha256, line_position, line_sha256, "
                "decision, response_sha256, argilla_response_id, argilla_user_id) VALUES (:o, :e, :q, "
                ":item, :r, :other, 'x', :h, 0, :h, 'accept', :h, :u, :u)"
            ),
            {
                "o": ctx.organization_id,
                "e": export_id,
                "q": queue_id,
                "item": item_id,
                "r": response_id,
                "other": other,
                "h": "a" * 64,
                "u": str(uuid.uuid4()),
            },
        )
        session.flush()
        return None
    except IntegrityError as exc:
        return getattr(exc.orig.diag, "constraint_name", None) or "integrity_error"
    finally:
        session.rollback()
        session.close()


def section_migration(live: Live, migration_url: str) -> None:
    env = live.env
    heads = _alembic_ok(["heads"], migration_url, "alembic heads")
    check(f"Y1: exactly one Alembic head: {heads!r}", heads.count("(head)") == 1)
    chain = _alembic_ok(["history", "-r", f"{PREVIOUS}:heads"], migration_url, "alembic history")
    check(
        f"Y1: {REVISION} is on the head's chain, directly after {PREVIOUS}: {chain!r}",
        f"{PREVIOUS} -> {REVISION}" in chain,
    )
    constraints = {
        r[0]
        for r in env.rows(
            "SELECT conname FROM pg_constraint WHERE conrelid IN ('review_export_approvals'::regclass, 'review_responses'::regclass)"
        )
    }
    check(
        "Y1: the composite binding key exists and the response-only key is gone",
        {"fk_review_export_approvals_binding", "uq_review_responses_binding"} <= constraints
        and "fk_review_export_approvals_org_response" not in constraints,
    )
    columns = env.rows(
        "SELECT a.attname FROM pg_constraint c JOIN unnest(c.conkey) WITH ORDINALITY k(n, i) ON true "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.n "
        "WHERE c.conname = 'fk_review_export_approvals_binding' ORDER BY k.i"
    )
    check(
        f"Y1: the binding is (organization, queue, item, identity, response): {columns}",
        [c[0] for c in columns]
        == ["organization_id", "queue_id", "item_id", "identity_id", "response_id"],
    )
    rls = env.rows(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname IN ('review_exports', 'review_export_approvals', 'review_responses') ORDER BY relname"
    )
    check(
        "Y1: RLS stays ENABLE + FORCE on all three tables",
        all(r[1] and r[2] for r in rls) and len(rls) == 3,
    )

    refused = _bad_binding_insert(env, env.ctx1, export_key="p4-binding-at-head")
    check(
        f"Y1/V2: at {REVISION} a provenance row naming another reviewer's response is refused ({refused})",
        refused == "fk_review_export_approvals_binding",
    )
    _alembic_ok(["downgrade", PREVIOUS], migration_url, f"alembic downgrade {PREVIOUS} (by name)")
    at_previous = _bad_binding_insert(env, env.ctx1, export_key="p4-binding-at-0046")
    check(
        f"Y1/V2 shown able to fail: at {PREVIOUS} the same row is accepted ({at_previous})",
        at_previous is None,
    )
    _alembic_ok(["upgrade", "head"], migration_url, "alembic upgrade head (again)")
    again = _bad_binding_insert(env, env.ctx1, export_key="p4-binding-again")
    check("Y1/V2: refused again after re-upgrade", again == "fk_review_export_approvals_binding")


def section_routes(live: Live) -> dict[str, Any]:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p4-src", "training", P2.rows_n(6, "p4"))
    live.approve_mapping(data)
    queue = world.create(data)
    alice, bob = world.reviewer("p4-alice"), world.reviewer("p4-bob")
    world.respond(queue, 0, data, alice, "accept", "fine")
    world.respond(queue, 1, data, bob, "accept")
    world.respond(queue, 2, data, alice, "accept")
    world.respond(queue, 3, data, bob, "reject")
    second_data = world.dataset("p4-src-2", "training", P2.rows_n(2, "p4b"))
    live.approve_mapping(second_data)
    second_queue = world.create(second_data)
    other_world = env.world("p4-other-project")
    foreign_world = env.world("p4-foreign", org=2)

    with running_app(live.app()) as address:
        c = Client(address)
        for name, subject in live.subjects.items():
            c.login(name, subject)
        c.login("forged", live.subjects["admin"], key=b"not-the-application-signing-key")
        coll = path(org, project, queue.id)

        # -- Y2 auth ------------------------------------------------------------------------
        before = world.counts()
        check(
            "Y2: no session -> 401",
            c.call("POST", coll, None, body(), key="p4-k-unauth").status == 401,
        )
        check(
            "Y2: a forged session (wrong signing key) -> 401",
            c.call("POST", coll, "forged", body(), key="p4-k-forged").status == 401,
        )
        check("Y2: viewer may not list -> 403", c.call("GET", coll, "viewer").status == 403)
        check("Y2: ml_engineer may list -> 200", c.call("GET", coll, "ml").status == 200)
        check(
            "Y2: ml_engineer may not create -> 403",
            c.call("POST", coll, "ml", body(), key="p4-k-ml").status == 403,
        )
        check(
            "Y2: another organisation's admin on our path -> 403",
            c.call("POST", coll, "foreign", body(), key="p4-k-foreign").status == 403,
        )
        spoof = dict(body(), actor_id="p4-admin2", created_by="someone-else")
        r = c.call("POST", coll, "admin", spoof, key="p4-k-spoof")
        check(
            f"Y3: a body naming the actor is 400 invalid_body ({r.status} {r.detail})",
            (r.status, r.detail) == (400, "invalid_body"),
        )
        r = c.call(
            "POST", coll, "admin", dict(body(), organization_id=str(env.org2)), key="p4-k-spoof2"
        )
        check(
            f"Y3: a body naming another organisation is refused by require_role ({r.status} {r.detail})",
            (r.status, r.detail) == (403, "tenant_mismatch"),
        )
        r = c.call("POST", coll, "admin", dict(body(), organization_id=str(org)), key="p4-k-spoof3")
        check(
            f"Y3: a body naming even its own organisation is 400 invalid_body ({r.status} {r.detail})",
            (r.status, r.detail) == (400, "invalid_body"),
        )
        check("Y2/Y3: every refusal above wrote nothing", world.counts() == before)

        # -- Y3 create -------------------------------------------------------------------------
        spoof_headers = {
            "X-Forwarded-User": "p4-admin2",
            "X-Sovra-Subject": "p4-admin2",
            "X-Actor-Id": "p4-admin2",
            "X-Created-By": "p4-admin2",
            "X-Remote-User": "p4-admin2",
            "X-Organization-Id": str(env.org2),
        }
        r = c.call(
            "POST",
            coll + "?actor_id=p4-admin2&created_by=p4-admin2&subject=p4-admin2",
            "admin",
            body(),
            key="p4-k-first",
            headers=spoof_headers,
        )
        first = r.json or {}
        check(
            f"Y3: create -> 201 completed ({r.status} {r.raw[:300]!r})",
            r.status == 201 and first.get("status") == "completed",
        )
        check(
            "Y3: records 0, 1, 2 approved (3 rejected, 4-5 unanswered)",
            first.get("record_count") == 3,
        )
        check(
            f"Y3: created_by is the SESSION subject, never a header ({first.get('created_by')})",
            first.get("created_by") == live.subjects["admin"],
        )
        actors = {
            a[0]
            for a in env.rows(
                "SELECT actor_id FROM audit_events WHERE resource_type = 'review_export' AND resource_id = :e",
                e=first.get("id"),
            )
        }
        check(
            f"Y3: the audit actor is the session subject: {actors}",
            actors == {live.subjects["admin"]},
        )
        check(
            "Y3: a fresh export reports no drift",
            first.get("source_changed_since_export") is False
            and first.get("source_change_reasons") == [],
        )
        check(
            "Y3: the response carries no key, object key or content",
            all(
                s not in r.raw
                for s in (world.server.owner_key.encode(), b"object_key", b"p4 question")
            )
            and first.get("replayed") is False,
        )
        dataset_row = env.rows(
            "SELECT name, purpose, verified_sha256 FROM datasets WHERE id = :d",
            d=first.get("dataset_id"),
        )
        check(
            "Y3: the dataset version exists with the export's content sha256",
            dataset_row == [("reviewed-http", "training", first.get("content_sha256"))],
        )

        # -- Y4 no existence leak -----------------------------------------------------------
        missing = c.call("GET", path(org, project, uuid.uuid4()), "admin")
        leaks = {
            "foreign project": c.call("GET", path(org, other_world.project_id, queue.id), "admin"),
            "foreign project (create)": c.call(
                "POST",
                path(org, other_world.project_id, queue.id),
                "admin",
                body(),
                key="p4-k-xproj",
            ),
            "foreign organisation": c.call(
                "GET", path(env.org2, foreign_world.project_id, queue.id), "foreign"
            ),
            "foreign organisation (one)": c.call(
                "GET",
                path(env.org2, foreign_world.project_id, queue.id, first.get("id")),
                "foreign",
            ),
            "export under another queue": c.call(
                "GET", path(org, project, uuid.uuid4(), first.get("id")), "admin"
            ),
            "missing export": c.call("GET", path(org, project, queue.id, uuid.uuid4()), "admin"),
            "export under a real second queue of the same project": c.call(
                "GET", path(org, project, second_queue.id, first.get("id")), "admin"
            ),
        }
        for label, resp in leaks.items():
            check(
                f"Y4: {label} answers exactly like a missing queue ({resp.status} {resp.raw!r})",
                (resp.status, resp.raw) == (missing.status, missing.raw) and missing.status == 404,
            )
        second_list = c.call("GET", path(org, project, second_queue.id), "admin")
        check(
            f"Y4: a real second queue of the same project lists none of the first queue's exports ({second_list.raw[:120]!r})",
            second_list.status == 200 and second_list.json["items"] == [],
        )
        one = c.call("GET", path(org, project, queue.id, first.get("id")), "ml")
        check(
            "Y4: the owner project reads its export (200)",
            one.status == 200 and one.json.get("id") == first.get("id"),
        )

        # -- Y5 idempotency -----------------------------------------------------------------
        before = world.counts()
        resolved = (
            live.openbao_factory.calls,
            live.policy_factory.calls,
            live.storage_factory.calls,
        )
        r = c.call("POST", coll, "admin2", body(), key="p4-k-first")
        check(
            f"Y5: same key and body -> 200 replayed, same export ({r.status})",
            r.status == 200
            and r.json.get("replayed") is True
            and r.json.get("id") == first.get("id"),
        )
        check("Y5: the replay wrote nothing", world.counts() == before)
        check(
            "Y5: the replay resolved no secret, storage or Argilla client",
            (live.openbao_factory.calls, live.policy_factory.calls, live.storage_factory.calls)
            == resolved,
        )
        r = c.call("POST", coll, "admin", body(name="another-name"), key="p4-k-first")
        check(
            "Y5: same key, other body -> 409 idempotency_key_reused",
            (r.status, r.detail) == (409, "idempotency_key_reused"),
        )
        r = c.call("POST", coll, "admin", body(), key="p4-k-dup")
        check(
            f"Y5: the same read under a new key -> 409 duplicate_export with its failed row ({r.status} {r.detail})",
            (r.status, r.detail) == (409, "duplicate_export")
            and r.json.get("export", {}).get("status") == "failed"
            and r.json["export"].get("failure_code") == "duplicate_export",
        )
        check("Y5: the duplicate created no dataset", world.counts()[2] == before[2])
        r = c.call("POST", coll, "admin", body(), key="p4-k-dup")
        check(
            f"Y5: replaying the failed key returns the stored failure, marked replayed ({r.status} {r.detail})",
            (r.status, r.detail) == (409, "duplicate_export")
            and r.json.get("replayed") is True
            and r.json["export"]["status"] == "failed",
        )
        r = c.call("POST", coll, "admin", body(), key="k" * 129)
        check(
            f"Y5: a 129-character Idempotency-Key is 400 ({r.status} {r.detail})",
            (r.status, r.detail) == (400, "invalid_idempotency_key"),
        )
        r = c.call("POST", coll, "admin", body(), key="k" * 128)
        check(
            f"Y5: a 128-character Idempotency-Key is accepted as a key ({r.status} {r.detail})",
            r.status != 400,
        )
        counts = world.counts()
        r = c.call("POST", path(org, project, second_queue.id), "admin", body(), key="p4-k-first")
        check(
            f"Y5: the first queue's key on a real second queue of the project never replays its export ({r.status} {r.detail})",
            r.status != 200
            and first["id"] not in r.raw.decode()
            and (r.json or {}).get("replayed") is not True,
        )
        own = (r.json or {}).get("export") or {}
        check(
            f"Y5: ... it is that queue's own attempt (its own failed row, nothing approved) ({r.detail} {own.get('queue_id')})",
            (r.detail, own.get("queue_id")) == ("no_approved_records", str(second_queue.id))
            and world.counts()[2] == counts[2],
        )

        # -- Y6 V3 and the revocation ruling -------------------------------------------------
        frozen = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        world.respond(queue, 1, data, bob, "reject", expected_version=1)  # bob changes his mind
        after = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        stable = {k: v for k, v in after.items() if not k.startswith("source_change")}
        check(
            "Y6/V3: the completed export is unchanged after a decision change",
            stable == {k: v for k, v in frozen.items() if not k.startswith("source_change")},
        )
        check(
            f"Y6/V3: ... and reports source_changed_since_export ({after.get('source_change_reasons')})",
            after.get("source_changed_since_export") is True
            and after.get("source_change_reasons") == ["approvals_changed"],
        )
        updated_at = env.scalar(
            "SELECT updated_at FROM review_exports WHERE id = :e", e=first["id"]
        )
        check(
            "Y6/V3: nothing was written to the export row by the read",
            updated_at.isoformat() == frozen["updated_at"],
        )
        world.respond(queue, 1, data, bob, "accept", expected_version=2)  # and back
        back = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        check(
            "Y6/V3: the flag clears when the queue is back to exactly what was exported",
            back.get("source_changed_since_export") is False,
        )
        # Another queue of the same project moving (an accept, then a drifted item) never touches
        # this export's flag.
        world.respond(second_queue, 0, second_data, bob, "accept")
        env.execute(
            "UPDATE review_items SET status = 'drift', drift_reason = 'record_edited' "
            "WHERE queue_id = :q AND batch_position = 1",
            q=second_queue.id,
        )
        isolated = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        check(
            f"Y6/V3: another queue's accept and drifted item do not touch this flag ({isolated.get('source_change_reasons')})",
            isolated.get("source_changed_since_export") is False,
        )
        prov_before = P3.provenance(env, first["id"])
        identity_store.revoke_reviewer_identity(
            env.factory,
            organization_id=org,
            issuer=ISSUER,
            subject=alice.subject,
            client=world.client,
        )
        kept = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        check(
            "Ruling: alice's accepts stay in the export completed before her revocation",
            P3.provenance(env, first["id"]) == prov_before
            and str(alice.identity.id) in set().union(*prov_before.values())
            and kept.get("record_count") == 3
            and kept.get("content_sha256") == first.get("content_sha256"),
        )
        check(
            "Ruling: ... and that export now reports the change (her approvals no longer count)",
            kept.get("source_changed_since_export") is True,
        )
        # An interrupted revoke: identity revoked, membership row still active. The identity
        # status alone must keep her approvals out of the flag (and out of a later export).
        env.execute(
            "UPDATE argilla_workspace_members SET status = 'active' WHERE identity_id = :i AND scope_id = :s",
            i=alice.identity.id,
            s=world.scope.id,
        )
        interrupted = c.call("GET", path(org, project, queue.id, first["id"]), "admin").json
        check(
            f"Y6/V3: a revoked identity with an active membership is still not eligible ({interrupted.get('source_change_reasons')})",
            interrupted.get("source_changed_since_export") is True,
        )
        env.execute(
            "UPDATE argilla_workspace_members SET status = 'revoked' WHERE identity_id = :i AND scope_id = :s",
            i=alice.identity.id,
            s=world.scope.id,
        )
        r = c.call(
            "POST",
            coll,
            "admin",
            body(purpose="validation", name="after-revoke"),
            key="p4-k-after-revoke",
        )
        later = r.json or {}
        prov_later = P3.provenance(env, later.get("id"))
        check(
            f"Ruling: a later export does not count her accepts ({r.status} {sorted(prov_later)})",
            r.status == 201
            and later.get("record_count") == 1
            and set(prov_later) == {f"{data.id}:1"}
            and str(alice.identity.id) not in set().union(*prov_later.values()),
        )
        own = c.call("GET", path(org, project, queue.id, later.get("id")), "admin").json
        check(
            f"Y6/V3: the later export's flag reads its own provenance only ({own.get('source_change_reasons')})",
            own.get("source_changed_since_export") is False,
        )

    return {"data": data, "queue": queue, "bob": bob}


def section_v1(live: Live) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p4-v1", "training", P2.rows_n(4, "v1"))
    live.approve_mapping(data)
    queue = world.create(data)
    carol, dave = world.reviewer("p4-carol"), world.reviewer("p4-dave")
    world.respond(queue, 0, data, carol, "accept")
    world.respond(queue, 1, data, dave, "accept")
    with running_app(live.app()) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        before = c.call(
            "POST",
            path(org, project, queue.id),
            "admin",
            body(name="v1-before"),
            key="p4-k-v1-before",
        )
        check(
            f"Y7/V1: with carol a member, her accept counts ({before.status} {(before.json or {}).get('record_count')})",
            before.status == 201 and before.json.get("record_count") == 2,
        )
    # carol joins the scope of ANOTHER project of the same organization (a real workspace) ...
    other = env.world("p4-v1-other-scope")
    other_scope = identity_store.ensure_review_scope(
        env.factory,
        organization_id=org,
        project_id=other.project_id,
        component_binding_id=world._binding,
        client=world.client,
    )
    identity_store.sync_workspace_membership(
        env.factory,
        organization_id=org,
        issuer=ISSUER,
        subject=carol.subject,
        role=Role.ML_ENGINEER,
        scope=other_scope,
        identity=carol.identity,
        client=world.client,
    )
    # ... and leaves this queue's scope (membership removed, identity still active)
    identity_store.sync_workspace_membership(
        env.factory,
        organization_id=org,
        issuer=ISSUER,
        subject=carol.subject,
        role=None,
        scope=world.scope,
        identity=carol.identity,
        client=world.client,
    )
    member = env.scalar(
        "SELECT status FROM argilla_workspace_members WHERE identity_id = :i AND scope_id = :s",
        i=carol.identity.id,
        s=world.scope.id,
    )
    elsewhere = env.scalar(
        "SELECT status FROM argilla_workspace_members WHERE identity_id = :i AND scope_id = :s",
        i=carol.identity.id,
        s=other_scope.id,
    )
    check(
        f"Y7/V1: carol left this scope ({member}) but is active in another scope of the org ({elsewhere})",
        member != "active" and elsewhere == "active",
    )
    with running_app(live.app()) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        coll = path(org, project, queue.id)
        stale = c.call("GET", path(org, project, queue.id, before.json["id"]), "admin").json
        check(
            f"Y7/V3: the earlier export now reports the change, though carol is active elsewhere ({stale.get('source_change_reasons')})",
            stale.get("source_changed_since_export") is True
            and stale.get("source_change_reasons") == ["approvals_changed"]
            and stale.get("record_count") == 2,
        )
        r = c.call("POST", coll, "admin", body(name="v1-nonmember"), key="p4-k-v1-nonmember")
        prov = P3.provenance(env, (r.json or {}).get("id"))
        check(
            f"Y7/V1: on the real server a non-member's accept is not counted at export time ({r.status} {r.raw[:200]!r} {sorted(prov)})",
            r.status == 201 and set(prov) == {f"{data.id}:1"} and r.json.get("record_count") == 1,
        )
        # A record added to the Argilla dataset behind the Factory's back.
        records = world.queue_records(queue)
        template = records[f"{data.id}:0"]
        world.api.create_records(
            queue.argilla_dataset_id,
            [
                {
                    "fields": {rm.FIELD_NAME: "foreign"},
                    "metadata": dict(template["metadata"], record_id="p4-foreign-1"),
                    "external_id": "p4-foreign-1",
                }
            ],
        )
        world.respond(queue, 2, data, dave, "accept")  # a new read, so not a duplicate
        before = world.counts()
        r = c.call(
            "POST",
            coll,
            "admin",
            body(purpose="validation", name="v1-foreign"),
            key="p4-k-v1-foreign",
        )
        check(
            f"Y7/V1: a foreign record at export time fails the export ({r.status} {r.detail})",
            (r.status, r.detail) == (409, "export_source_drift")
            and r.json.get("export", {}).get("status") == "failed",
        )
        after = world.counts()
        check(
            "Y7/V1: ... with the failed row visible and no dataset, upload session or provenance",
            after == (before[0] + 1, before[1], before[2], before[3]),
        )


def section_law17(live: Live) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p4-outage", "training", P2.rows_n(3, "out"))
    live.approve_mapping(data)
    unmapped = world.dataset("p4-unmapped", "training", P2.rows_n(2, "un"))
    queue = world.create(data)
    queue_unmapped = world.create(unmapped)
    erin = world.reviewer("p4-erin")
    world.respond(queue, 0, data, erin, "accept")
    world.respond(queue_unmapped, 0, unmapped, erin, "accept")
    with running_app(live.app()) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        coll = path(org, project, queue.id)

        before = world.counts()
        r = c.call(
            "POST",
            path(org, project, queue_unmapped.id),
            "admin",
            body(name="unmapped"),
            key="p4-k-unmapped",
        )
        check(
            f"Y8: no approved mapping -> 409 mapping_not_found ({r.status} {r.detail})",
            (r.status, r.detail) == (409, "mapping_not_found"),
        )
        live.bind_argilla("worker_package")
        r = c.call("POST", coll, "admin", body(name="unbound"), key="p4-k-unbound")
        live.bind_argilla()
        check(
            f"Y8: no internal Argilla endpoint -> 503 argilla_not_configured ({r.status} {r.detail})",
            (r.status, r.detail) == (503, "argilla_not_configured"),
        )
        check("Y8: both refusals wrote nothing", world.counts() == before)

        world.server.stop()
        try:
            r = c.call("POST", coll, "admin", body(name="outage"), key="p4-k-outage")
            check(
                f"Y8/Law 17: Argilla really stopped -> 503 argilla_unavailable with the pending row ({r.status} {r.detail})",
                (r.status, r.detail) == (503, "argilla_unavailable")
                and r.json.get("export", {}).get("status") == "pending"
                and r.json["export"].get("last_error") == "argilla_unavailable",
            )
            pending_id = (r.json or {}).get("export", {}).get("id")
            listed = c.call("GET", coll, "admin").json
            check(
                "Y8/Law 17: the pending export is listed, never shown as completed",
                [i["status"] for i in listed["items"] if i["id"] == pending_id] == ["pending"]
                and all(
                    i["source_changed_since_export"] is None
                    for i in listed["items"]
                    if i["status"] != "completed"
                ),
            )
            check(
                "Y8/Law 17: no dataset was written during the outage",
                world.counts()[2] == before[2],
            )
        finally:
            world.server.start()
        # A refusal before the claim, on a key that holds an earlier pending row: the row is not
        # this request's outcome and is never attached to the error.
        r = c.call("POST", coll, "admin", body(name="outage-renamed"), key="p4-k-outage")
        check(
            f"Y8: a pre-claim refusal on a key with a pending row shows no row ({r.status} {r.raw[:120]!r})",
            (r.status, r.detail) == (409, "idempotency_key_reused")
            and "export" not in (r.json or {}),
        )
        r = c.call("POST", coll, "admin", body(name="outage"), key="p4-k-outage")
        check(
            f"Y8/Law 17: the same key resumes the same export after the restart -> 201 ({r.status} {r.detail})",
            r.status == 201
            and r.json.get("id") == pending_id
            and r.json.get("status") == "completed",
        )

        # The store's state updates are per export: an outage on one export never touches another
        # pending one, and a verdict on one never fails another.
        def stamp(key: str) -> Any:
            return env.rows(
                "SELECT status, last_error, updated_at FROM review_exports WHERE idempotency_key = :k",
                k=key,
            )[0]

        world.server.stop()
        try:
            c.call("POST", coll, "admin", body(name="out-a"), key="p4-k-out-a")
            held = stamp("p4-k-out-a")
            c.call("POST", coll, "admin", body(name="out-b"), key="p4-k-out-b")
            check(
                f"Y8: an outage on one export leaves another pending export untouched ({held} -> {stamp('p4-k-out-a')})",
                held[0] == "pending" and stamp("p4-k-out-a") == held,
            )
        finally:
            world.server.start()
        r = c.call("POST", coll, "admin", body(name="dup-again"), key="p4-k-dup-again")
        check(
            f"Y8: a verdict on one export never fails another pending one ({r.detail} {stamp('p4-k-out-a')})",
            r.detail == "duplicate_export" and stamp("p4-k-out-a") == held,
        )

        # Six concurrent requests with one new key over a new read: one completion, the rest
        # replays or a typed conflict -- never two 201s.
        world.respond(queue, 1, data, erin, "accept")
        before = world.counts()

        def same_key(_: int) -> Resp:
            return c.call("POST", coll, "admin", body(name="race"), key="p4-k-race")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(same_key, range(6)))
        fresh = [x for x in results if x.status == 201]
        others = [
            (x.status, x.detail, (x.json or {}).get("replayed")) for x in results if x.status != 201
        ]
        check(
            f"Y8: same key x6 -> exactly one 201 replayed:false ({[x.status for x in results]} {others})",
            len(fresh) == 1
            and fresh[0].json.get("replayed") is False
            and all(o in ((200, None, True), (409, "export_in_progress", None)) for o in others),
        )
        check(
            "Y8: ... one export and one dataset",
            world.counts()[0] == before[0] + 1 and world.counts()[2] == before[2] + 1,
        )

    # A4: the production dial policy (https-only) against this binding's plain-http endpoint is a
    # pre-claim 503: nothing written, the key not spent.
    with running_app(live.app(argilla_policy_factory=routes._default_policy)) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        before = world.counts()
        r = c.call(
            "POST", path(org, project, queue.id), "admin", body(name="https-only"), key="p4-k-https"
        )
        check(
            f"Y8/A4: an endpoint the dial policy refuses -> 503 argilla_not_configured before any claim ({r.status} {r.detail})",
            (r.status, r.detail) == (503, "argilla_not_configured")
            and world.counts() == before
            and not env.rows(
                "SELECT 1 FROM review_exports WHERE idempotency_key = 'p4-k-https' AND queue_id = :q",
                q=queue.id,
            ),
        )

    with running_app(live.app(storage_factory=lambda: None)) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        r = c.call(
            "POST", path(org, project, queue.id), "admin", body(name="nostore"), key="p4-k-nostore"
        )
        check(
            f"Y8: no object storage -> 503 storage_not_configured ({r.status} {r.detail})",
            (r.status, r.detail) == (503, "storage_not_configured"),
        )


def section_quality(live: Live) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p5b-q", "training", P2.rows_n(3, "p5bq"))
    live.approve_mapping(data)
    queue = world.create(data)
    erin = world.reviewer("p5b-erin")
    world.respond(queue, 0, data, erin, "accept")
    env.quality(world.w, data, clean=False)
    with running_app(live.app()) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        coll = path(org, project, queue.id)
        before = world.counts()
        for purpose in ("training", "validation"):
            r = c.call(
                "POST", coll, "admin", body(purpose, f"p5b-q-{purpose}"), key=f"p5b-k-q-{purpose}"
            )
            check(
                f"Y10: a blocking newer quality report refuses a {purpose} export: 409 quality_not_clear ({r.status} {r.detail})",
                (r.status, r.detail) == (409, "quality_not_clear"),
            )
            check(
                f"Y10: ... with no export row in the body ({sorted((r.json or {}).keys())})",
                "export" not in (r.json or {}),
            )
        check("Y10: the refusals wrote nothing", world.counts() == before)
        listed = c.call("GET", coll, "admin")
        check(
            f"Y10: the queue lists no export ({listed.status})",
            listed.status == 200 and (listed.json or {}).get("items") == [],
        )
        env.quality(world.w, data)
        r = c.call(
            "POST", coll, "admin", body("training", "p5b-q-training"), key="p5b-k-q-training"
        )
        check(
            f"Y10: a newer clear report lets the same key export: 201 completed ({r.status} {r.detail})",
            r.status == 201 and (r.json or {}).get("status") == "completed",
        )


RUNBOOK = ROOT / "docs" / "operations" / "argilla-lifecycle.md"
COMPOSE = ROOT / "infra" / "docker" / "argilla" / "docker-compose.yml"


def runbook(label: str, **extra: str) -> subprocess.CompletedProcess[str]:
    """Runs one labelled block of the runbook exactly as written (bash, repository root)."""
    blocks = dict(
        re.findall(
            r"<!-- runbook:([a-z-]+) -->\n```sh\n(.*?)```",
            RUNBOOK.read_text(encoding="utf-8"),
            re.S,
        )
    )
    return subprocess.run(
        ["bash", "-c", blocks[label]],
        cwd=ROOT,
        env={**os.environ, "ARGILLA_COMPOSE": str(COMPOSE), **extra},
        capture_output=True,
        text=True,
        timeout=900,
    )


def _argilla_view(world: Any, queue: Any) -> dict[str, Any]:
    """The queue's real Argilla records with their responses, as the server returns them."""
    return {
        ext: {
            **{k: v for k, v in record.items() if k != "responses"},
            "responses": sorted(record.get("responses") or [], key=lambda r: str(r["id"])),
        }
        for ext, record in world.queue_records(queue).items()
    }


def _search_hits(world: Any, queue: Any, q: str) -> int | str:
    try:
        found = world.server.raw(
            world.server.owner_key,
            "POST",
            f"/me/datasets/{queue.argilla_dataset_id}/records/search",
            body={"query": {"text": {"q": q}}},
        )
    except Exception as exc:  # noqa: BLE001 - the failure itself is the observation
        return f"error:{type(exc).__name__}"
    return len(found.get("items") or [])


def section_lifecycle(live: Live) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p5b-life", "training", P2.rows_n(4, "p5blife"))
    live.approve_mapping(data)
    queue = world.create(data)
    frank, gina = world.reviewer("p5b-frank"), world.reviewer("p5b-gina")
    world.respond(queue, 0, data, frank, "accept")
    world.respond(queue, 1, data, gina, "accept")
    world.respond(queue, 2, data, frank, "reject")
    with running_app(live.app()) as address:
        c = Client(address)
        c.login("admin", live.subjects["admin"])
        coll = path(org, project, queue.id)
        r = c.call("POST", coll, "admin", body(name="p5b-life"), key="p5b-k-life")
        done = r.json or {}
        check(
            f"Y11: the export completes ({r.status} {r.detail})",
            r.status == 201 and done.get("record_count") == 2,
        )
        hashes = P3.item_hashes(env, queue)
        candidates = P3.reimport(world.object_bytes(done.get("dataset_id")))
        check(
            "Y11: the canonical export re-imports through the real importer to the queued hashes",
            [c_.get("normalized_sha256") for c_ in candidates]
            == [hashes[f"{data.id}:{p}"] for p in (0, 1)],
        )
        before = _argilla_view(world, queue)
        check("Y11: the queue's four records are in Argilla", len(before) == 4)
        with tempfile.TemporaryDirectory() as tmp:
            dump = str(Path(tmp) / "argilla.dump")
            out = runbook("argilla-backup", ARGILLA_BACKUP_FILE=dump)
            check(
                f"Y11: argilla-backup ran ({out.returncode} {out.stderr[-300:]!r})",
                out.returncode == 0 and Path(dump).stat().st_size > 0,
            )
            third = world.queue_records(queue)[f"{data.id}:3"]
            world.server.inject_response(third["id"], world.server.OWNER_USER_ID, "accept")
            check(
                "Y11: a response written behind the Factory's back is really in Argilla",
                _argilla_view(world, queue) != before,
            )
            out = runbook("argilla-restore", ARGILLA_BACKUP_FILE=dump)
            check(
                f"Y11: argilla-restore ran ({out.returncode} {out.stderr[-300:]!r})",
                out.returncode == 0,
            )
        world.server.start()  # waits until the restored server answers with the owner key
        after = _argilla_view(world, queue)
        check(
            "Y11: the restore gives back exactly the backed-up records and responses",
            after == before,
        )
        check(
            f"Y11: the reconcile finds no drift after the restore ({world.reconcile(queue)})",
            world.reconcile(queue) == (),
        )
        got = c.call("GET", f"{coll}/{done.get('id')}", "admin")
        check(
            f"Y11: the completed export reads as unchanged ({(got.json or {}).get('source_change_reasons')})",
            got.status == 200 and (got.json or {}).get("source_changed_since_export") is False,
        )
        again = c.call("POST", coll, "admin", body(name="p5b-life-2"), key="p5b-k-life-2")
        check(
            f"Y11: the restored read is the same read: duplicate_export ({again.status} {again.detail})",
            (again.status, again.detail) == (409, "duplicate_export"),
        )
    check("Y11: search finds the queue's records", _search_hits(world, queue, "p5blife") == 4)
    deleted = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE),
            "exec",
            "-T",
            "opensearch",
            "curl",
            "-sf",
            "-X",
            "DELETE",
            f"http://localhost:9200/rg.{queue.argilla_dataset_id}",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    check(
        f"Y11: the dataset's OpenSearch index is deleted ({deleted.returncode})",
        deleted.returncode == 0,
    )
    lost = _search_hits(world, queue, "p5blife")
    check(f"Y11: without its index search finds nothing ({lost})", lost != 4)
    out = runbook("argilla-reindex")
    check(f"Y11: argilla-reindex ran ({out.returncode} {out.stderr[-300:]!r})", out.returncode == 0)
    check(
        "Y11: the rebuilt index finds the records again",
        _search_hits(world, queue, "p5blife") == 4,
    )


def section_create_app(live: Live, migration_url: str, app_password: str) -> None:
    """A6: the REAL `create_app()` (its own engine on the app role, its own session resolver
    keyed by SOVRA_SESSION_SIGNING_KEY_VALUE, its own DB membership lookup, OpenBao and storage
    from the environment, the production https-only Argilla dial policy) on the real database."""
    import test_ftf_0103a as t0103a

    world, env = live.world, live.env
    org, project = world.org, world.project
    queue_id, export_id = env.rows(
        "SELECT queue_id, id FROM review_exports WHERE organization_id = :o AND project_id = :p "
        "AND status = 'completed' ORDER BY created_at LIMIT 1",
        o=org,
        p=project,
    )[0]
    st = world.settings
    overrides = {
        **t0103a._full_app_env(),
        "SOVRA_DATABASE_URL": T._app_role_url(migration_url, app_password),
        "SOVRA_SESSION_SIGNING_KEY_VALUE": SIGNING_KEY.decode(),
        "SOVRA_UPLOAD_S3_ENDPOINT": f"{st.endpoint.scheme}://{st.endpoint.host}:{st.endpoint.port}",
        "SOVRA_UPLOAD_S3_BUCKET": st.bucket,
        "SOVRA_UPLOAD_S3_ACCESS_KEY": st.credentials.access_key,
        "SOVRA_UPLOAD_S3_SECRET_KEY": st.credentials.secret_key,
    }
    if live.openbao is not None:
        overrides["SOVRA_OPENBAO_ADDR"] = live.openbao.address
        overrides["SOVRA_OPENBAO_TOKEN"] = live.openbao.token
    saved = {k: os.environ.get(k) for k in overrides}
    # Kept for the whole leg: the app reads storage and OpenBao settings per request.
    os.environ.update(overrides)
    try:
        _real_app_checks(live, org, project, queue_id, export_id)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _real_app_checks(live: Live, org: Any, project: Any, queue_id: Any, export_id: Any) -> None:
    import app.main as main_module

    world = live.world
    app = main_module.create_app()
    with running_app(app) as address:
        c = Client(address)
        c.login("ml", live.subjects["ml"])
        c.login("admin", live.subjects["admin"])
        c.login("forged", live.subjects["admin"], key=b"not-the-application-signing-key")
        listed = c.call("GET", path(org, project, queue_id), "ml")
        check(
            f"Y9/A6: the real create_app() lists the queue's exports for a real session ({listed.status})",
            listed.status == 200 and str(export_id) in [i["id"] for i in listed.json["items"]],
        )
        one = c.call("GET", path(org, project, queue_id, export_id), "ml")
        check(
            "Y9/A6: ... and reads one with its read-time flag",
            one.status == 200 and one.json["source_changed_since_export"] in (True, False),
        )
        check(
            "Y9/A6: a forged session is 401 on the real app",
            c.call("GET", path(org, project, queue_id), "forged").status == 401,
        )
        before = world.counts()
        r = c.call(
            "POST",
            path(org, project, queue_id),
            "admin",
            body(name="real-app"),
            key="p4-k-real-app",
        )
        check(
            f"Y9/A6: the real app's https-only default refuses the plain-http binding before any claim ({r.status} {r.detail})",
            (r.status, r.detail) == (503, "argilla_not_configured") and world.counts() == before,
        )


def main() -> None:
    migration_url = T._required_env("SOVRA_DATABASE_URL")
    app_password = T._required_env("SOVRA_APP_DB_PASSWORD")
    binary = P2._bao_binary()
    local_only = os.environ.get("SOVRA_R006P2_LOCAL_NO_OPENBAO") == "1"
    if binary is None and not local_only:
        print(
            "BLOCKED_EXTERNAL: no 'bao' binary on PATH and SOVRA_BAO_BINARY is not set",
            file=sys.stderr,
        )
        sys.exit(1)
    endpoint, credentials = P3.s3lab._load_endpoint_and_credentials()
    try:
        P3.s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        P3.s3lab.compose("up", "-d", "s3")
        P3.s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    P3.s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    s3 = S3Client(endpoint, credentials, timeout_seconds=60.0)
    bucket = f"sovra-r006p4-{uuid.uuid4().hex[:12]}"
    s3.create_bucket(bucket)
    settings = UploadStorageSettings(endpoint=endpoint, credentials=credentials, bucket=bucket)

    _alembic_ok(["upgrade", "head"], migration_url, "alembic upgrade head")
    env = T.Env()
    env.owner = create_engine(migration_url)
    app_engine = create_engine(T._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    T.seed(env)

    bao_process = None
    openbao: OpenBaoConfig | None = None
    vault = P2.LocalVault()
    saved = (identity_store.store_secret_ref, store.resolve_secret_ref, routes.resolve_secret_ref)
    server = real_argilla.from_env()
    try:
        if binary is not None:
            bao_process = subprocess.Popen(
                [
                    binary,
                    "server",
                    "-dev",
                    f"-dev-listen-address={P2.BAO_ADDRESS.removeprefix('http://')}",
                    f"-dev-root-token-id={P2.BAO_ROOT_TOKEN}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            P2._wait_for_bao()
            openbao = OpenBaoConfig(address=P2.BAO_ADDRESS, token=P2.BAO_ROOT_TOKEN)
        else:
            print("NOT RUN: the OpenBao leg (local development only; CI always runs it)")
            identity_store.store_secret_ref = vault.store
            store.resolve_secret_ref = vault.resolve
            routes.resolve_secret_ref = vault.resolve
        world = P3.World(env, openbao, server, s3, settings)
        live = Live(world, openbao, vault)
        section_routes(live)
        section_migration(live, migration_url)
        section_v1(live)
        section_law17(live)
        section_quality(live)
        section_create_app(live, migration_url, app_password)
        section_lifecycle(live)
    finally:
        identity_store.store_secret_ref, store.resolve_secret_ref, routes.resolve_secret_ref = saved
        if bao_process is not None:
            bao_process.terminate()
            try:
                bao_process.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                bao_process.kill()
                bao_process.wait(timeout=10)
    _finish()


if __name__ == "__main__":
    main()
