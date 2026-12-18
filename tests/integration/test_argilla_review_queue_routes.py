#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload"
"""FTF-R006-P5a -- the review queue, item, response, reconcile and reviewer-sync routes on the
REAL stack: argilla-server 2.8.0, PostgreSQL 16 as `sovra_app`, SeaweedFS and (in CI) a real
OpenBao, through real uvicorn with the application's real session resolver and DB membership
lookup (the P4 suite's world: `test_argilla_review_export_routes.Live`). The Argilla endpoint and
owner key come from the organisation's FTF-R002 binding and OpenBao; only the outbound dial
policy is injected (plain http to the loopback container).

  Z1  queue creation by an ml_engineer from a dataset with an approved mapping: 201 on the real
      server (scope provisioned, records pushed), replay 200; body naming anything else 400;
      viewer 403; another organisation / project 404 identical to a missing queue
  Z2  items: the review text read from the real Argilla record, masked exactly when the
      FTF-H011 rule says so; the session's own response shown; Argilla stopped -> 503, never an
      empty text
  Z3  responses: the reviewer is the SESSION principal -- first use provisions the real Argilla
      annotator and its workspace membership; the response on the server is that user's;
      optimistic concurrency (row_version) and stale -> 409; a reviewer field in the body -> 400
  Z4  live re-sync: a member's role narrowed to viewer -> `reviewers/sync` removes the real
      workspace membership; restored -> member again; an interrupted revoke (identity revoked,
      Argilla user not deleted) is finished by the response route (403 reviewer_revoked, user
      deleted) and by `reviewers/sync`
  Z5  reconcile (admin only): an Argilla-side edit is reported as drift and blocks export
  Z6  the resolve-time pre-check (P4 certifier advisory): a binding whose host resolves to an
      address the dial policy refuses is a pre-claim 503 argilla_not_configured on the export
      route, nothing written and the key not spent

Requires what tests/integration/test_argilla_review_export_routes.py requires.
Run: python3 tests/integration/test_argilla_review_queue_routes.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

import argilla_real_support as real_argilla  # noqa: E402
import test_argilla_review_export as P3  # noqa: E402
import test_argilla_review_export_routes as P4I  # noqa: E402
import test_argilla_review_queue as P2  # noqa: E402
import test_ftf_0519_p1_split_manifests as T  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from packages.integrations.argilla import review_mapping as rm  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.reviews.argilla_identity_store as identity_store  # noqa: E402
import app.reviews.review_export_routes as routes  # noqa: E402
import app.reviews.review_queue_routes as qroutes  # noqa: E402
import app.reviews.review_queue_store as store  # noqa: E402
from app.auth.membership_store import build_role_lookup, grant_membership  # noqa: E402
from app.auth.oidc_login import SessionRevocationStore  # noqa: E402
from app.auth.session_principal import SessionPrincipalResolver  # noqa: E402
from app.datasets import dataset_mapping_store as mstore  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

# CI selection: every route here runs on the Argilla handlers' gate (FTF-LOOP2N-1-F1).
EXERCISES = ("apps.api.app.reviews.argilla_threads",)
CID = "FTF-R006-P5a"
FAILURES: list[str] = []
ISSUER = P4I.ISSUER


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def qpath(org: Any, project: Any, *rest: Any) -> str:
    base = f"/api/v1/organizations/{org}/projects/{project}/reviews"
    return "/".join([base, *[str(r) for r in rest]])


def app_for(live: Any, **over: Any) -> FastAPI:
    kwargs: dict[str, Any] = dict(
        principal_resolver=SessionPrincipalResolver(
            signing_key=P4I.SIGNING_KEY, max_age_seconds=3600, revocations=SessionRevocationStore()
        ),
        role_lookup=build_role_lookup(live.env.factory),
        openbao_factory=live.openbao_factory,
        storage_factory=live.storage_factory,
        argilla_policy_factory=live.policy_factory,
    )
    kwargs.update(over)
    app = FastAPI()
    app.include_router(qroutes.build_review_queue_router(live.env.factory, **kwargs))
    app.include_router(routes.build_review_export_router(live.env.factory, **kwargs))
    return app


def set_role(live: Any, name: str, role: str) -> None:
    with Session(live.env.owner) as session:
        grant_membership(
            session,
            organization_id=live.env.org1,
            issuer=ISSUER,
            subject=live.subjects[name],
            role=role,
        )
        session.commit()


def workspace_users(live: Any) -> set[str]:
    ws = live.world.scope.argilla_workspace_id
    found = live.world.server.raw(live.world.server.owner_key, "GET", f"/workspaces/{ws}/users")
    return {str(u["username"]) for u in found["items"]}


def identity_row(live: Any, name: str) -> Any:
    rows = live.env.rows(
        "SELECT id, argilla_user_id, status, argilla_user_deleted_at FROM argilla_reviewer_identities WHERE subject = :s AND organization_id = :o",
        s=live.subjects[name],
        o=live.env.org1,
    )
    return rows[0] if rows else None


def section_queue_and_responses(live: Any) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p5-src", "training", P2.rows_n(4, "p5"))
    live.approve_mapping(data)
    other_world = env.world("p5-other")
    with P4I.running_app(app_for(live)) as address:
        c = P4I.Client(address)
        for name, subject in live.subjects.items():
            c.login(name, subject)

        # -- Z1 queue creation -----------------------------------------------------------------
        before = (len(world.server.datasets), int(env.scalar("SELECT count(*) FROM review_queues")))
        for label, who, payload, status in (
            ("viewer", "viewer", {"dataset_id": str(data.id)}, 403),
            ("an extra field", "ml", {"dataset_id": str(data.id), "created_by": "x"}, 400),
            ("a non-uuid id", "ml", {"dataset_id": "nope"}, 400),
        ):
            r = c.call("POST", qpath(org, project), who, payload)
            check(f"Z1: {label} -> {status} ({r.status} {r.detail})", r.status == status)
        r = c.call("POST", qpath(org, other_world.project_id), "ml", {"dataset_id": str(data.id)})
        missing = c.call("POST", qpath(org, project), "ml", {"dataset_id": str(uuid.uuid4())})
        check(
            f"Z1: a dataset of another project is the same 404 as a missing one ({r.status} {missing.status})",
            (r.status, r.raw) == (missing.status, missing.raw) and missing.status == 404,
        )
        check(
            "Z1: the refusals created no queue and no Argilla dataset",
            (len(world.server.datasets), int(env.scalar("SELECT count(*) FROM review_queues")))
            == before,
        )
        r = c.call("POST", qpath(org, project), "ml", {"dataset_id": str(data.id)})
        queue = r.json or {}
        check(
            f"Z1: an ml_engineer queues the dataset on the real server -> 201 ({r.status} {r.raw[:160]!r})",
            r.status == 201 and queue.get("status") == "ready" and queue.get("record_count") == 4,
        )
        check(
            "Z1: the queue's creator is the session subject",
            queue.get("created_by") == live.subjects["ml"],
        )
        argilla_dataset = env.scalar(
            "SELECT argilla_dataset_id FROM review_queues WHERE id = :q", q=queue.get("id")
        )
        check(
            "Z1: the four records are on the real Argilla server",
            len(
                [
                    x
                    for x in world.server.records.values()
                    if str(x["dataset_id"]) == argilla_dataset
                ]
            )
            == 4,
        )
        again = c.call("POST", qpath(org, project), "admin", {"dataset_id": str(data.id)})
        check(
            f"Z1: queueing the same dataset again -> 200 replayed, same queue ({again.status})",
            again.status == 200
            and again.json.get("replayed") is True
            and again.json.get("id") == queue.get("id"),
        )
        listed = c.call("GET", qpath(org, project), "ml").json
        check(
            "Z1: the project's list holds the queue",
            queue.get("id") in [q["id"] for q in listed["items"]],
        )
        missing = c.call("GET", qpath(org, project, uuid.uuid4()), "ml")
        for label, resp in (
            (
                "another project's path",
                c.call("GET", qpath(org, other_world.project_id, queue.get("id")), "ml"),
            ),
            (
                "another organisation's admin on its own path",
                c.call("GET", qpath(env.org2, other_world.project_id, queue.get("id")), "foreign"),
            ),
        ):
            check(
                f"Z1: {label} is the same 404 as a missing queue ({resp.status})",
                (resp.status, resp.raw) == (missing.status, missing.raw) and missing.status == 404,
            )
        qid = queue["id"]

        # -- Z2 items ------------------------------------------------------------------------------
        second_data = world.dataset("p5-src-b", "training", P2.rows_n(3, "p5b"))
        world.create(second_data)  # a second queue of the same project
        items = c.call("GET", qpath(org, project, qid, "items"), "admin").json
        check(
            "Z2: the items of a queue are its own only (a second queue of the project exists)",
            [i["record_id"] for i in items["items"]] == [f"{data.id}:{p}" for p in range(4)],
        )
        texts = [i["text"] for i in items["items"]]
        check(
            f"Z2: the admin reads every item's real review text ({len(texts)})",
            len(texts) == 4 and all(type(t) is str and "p5 question" in t for t in texts),
        )
        visibility, err = env.run(
            world.ctx,
            lambda session: mstore.dataset_visibility(
                session, world.ctx, project_id=project, dataset_id=data.id, role="ml_engineer"
            ),
        )
        reveal = visibility[1] if err is None else None
        ml_items = c.call("GET", qpath(org, project, qid, "items"), "ml").json["items"]
        check(
            f"Z2: the ml_engineer's view follows the FTF-H011 rule (reveal={reveal})",
            all((type(i["text"]) is str) is reveal for i in ml_items)
            and all(
                reveal or i["text"] == {"masked": True, "chars": len(t)}
                for i, t in zip(ml_items, texts, strict=True)
            ),
        )
        # A confidential source: the ml_engineer sees lengths only, the admin still sees values.
        conn = env.scalar(
            "SELECT s.dataset_source_connection_id FROM datasets d JOIN dataset_upload_sessions s ON s.id = d.upload_session_id WHERE d.id = :d",
            d=data.id,
        )
        was = env.scalar(
            "SELECT security_classification FROM dataset_source_connections WHERE id = :c", c=conn
        )
        env.execute(
            "UPDATE dataset_source_connections SET security_classification = 'confidential' WHERE id = :c",
            c=conn,
        )
        try:
            hidden = c.call("GET", qpath(org, project, qid, "items"), "ml").json["items"]
            shown = c.call("GET", qpath(org, project, qid, "items"), "admin").json["items"]
            blind = c.call(
                "POST",
                qpath(org, project, qid, "responses"),
                "ml",
                {"record_id": f"{data.id}:3", "decision": "accept", "expected_version": 0},
            )
        finally:
            env.execute(
                "UPDATE dataset_source_connections SET security_classification = :w WHERE id = :c",
                w=was,
                c=conn,
            )
        check(
            "Z2: on a confidential source the ml_engineer sees only each text's length",
            [i["text"] for i in hidden] == [{"masked": True, "chars": len(t)} for t in texts],
        )
        check("Z2: ... while the admin still reads the values", [i["text"] for i in shown] == texts)
        check(
            f"Z2: the masked ml_engineer may not decide blind ({blind.status} {blind.detail})",
            (blind.status, blind.detail) == (403, "reviewer_not_authorized")
            and not env.rows(
                "SELECT 1 FROM review_responses r JOIN review_items i ON i.id = r.item_id WHERE i.record_id = :r",
                r=f"{data.id}:3",
            ),
        )
        page = c.call("GET", qpath(org, project, qid, "items") + "?limit=2", "ml").json
        nxt = c.call(
            "GET",
            qpath(org, project, qid, "items")
            + f"?limit=2&after_position={page['next_after_position']}",
            "ml",
        ).json
        check(
            "Z2: items page by batch position",
            [i["batch_position"] for i in page["items"] + nxt["items"]] == [0, 1, 2, 3],
        )

        # -- Z3 responses ---------------------------------------------------------------------------
        record0 = f"{data.id}:0"
        check(
            "Z3: the ml_engineer has no Argilla identity before the first response",
            identity_row(live, "ml") is None,
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {
                "record_id": record0,
                "decision": "accept",
                "rationale": "ok",
                "expected_version": 0,
                "subject": "p4-admin",
            },
        )
        check(
            f"Z3: a body naming a reviewer -> 400 ({r.status} {r.detail})",
            (r.status, r.detail) == (400, "invalid_body"),
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": record0, "decision": "accept", "rationale": "ok", "expected_version": 0},
            headers={"X-Sovra-Subject": "p4-admin"},
        )
        first = r.json or {}
        check(
            f"Z3: first response -> 201 ({r.status} {r.raw[:160]!r})",
            r.status == 201 and first.get("row_version") == 1 and first.get("decision") == "accept",
        )
        ident = identity_row(live, "ml")
        check(
            "Z3: the first use provisioned the SESSION principal's Argilla identity",
            ident is not None and ident[2] == "active",
        )
        user = world.server.users.get(str(ident[1])) if ident else None
        check(
            "Z3: ... a real annotator in the project's workspace",
            user is not None
            and user["role"] == "annotator"
            and user["username"] in workspace_users(live),
        )
        resp_user = env.scalar(
            "SELECT i.argilla_user_id FROM review_responses r JOIN argilla_reviewer_identities i ON i.id = r.identity_id WHERE r.id = :r",
            r=first.get("id"),
        )
        server_resp = [
            x
            for x in world.server.responses.values()
            if str(x["id"])
            == env.scalar(
                "SELECT argilla_response_id FROM review_responses WHERE id = :r", r=first.get("id")
            )
        ]
        check(
            "Z3: the response on the real server is that annotator's own",
            len(server_resp) == 1 and str(server_resp[0]["user_id"]) == str(resp_user),
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": record0, "decision": "reject", "expected_version": 1},
        )
        check(
            f"Z3: a change with the current version -> 200 row_version 2 ({r.status})",
            r.status == 200 and r.json.get("row_version") == 2,
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": record0, "decision": "accept", "expected_version": 1},
        )
        check(
            f"Z3: a stale version -> 409 review_version_conflict ({r.status} {r.detail})",
            (r.status, r.detail) == (409, "review_version_conflict"),
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": "nope", "decision": "accept", "expected_version": 0},
        )
        check(f"Z3: an unknown record -> 404 ({r.status} {r.detail})", r.status == 404)
        mine = c.call("GET", qpath(org, project, qid, "items") + "?limit=1", "ml").json["items"][0]
        check(
            "Z3: the items view shows the session's own response",
            mine["my_response"] == {"decision": "reject", "rationale": "", "row_version": 2},
        )
        other = c.call("GET", qpath(org, project, qid, "items") + "?limit=1", "admin").json[
            "items"
        ][0]
        check("Z3: ... and not to another principal", other["my_response"] is None)

        # -- Z4 live re-sync -------------------------------------------------------------------------
        r = c.call("POST", qpath(org, project, "reviewers", "sync"), "ml", {})
        check(
            f"Z4: an ml_engineer may not run the reviewer sync (403) ({r.status})", r.status == 403
        )
        username = world.server.users[str(ident[1])]["username"]
        set_role(live, "ml", "viewer")
        r = c.call("POST", qpath(org, project, "reviewers", "sync"), "admin", {})
        check(
            f"Z4: sync after the role was narrowed -> removed ({r.status} {r.json})",
            r.status == 200 and r.json.get("removed") == 1,
        )
        check(
            "Z4: ... the real workspace membership is gone", username not in workspace_users(live)
        )
        set_role(live, "ml", "ml_engineer")
        r = c.call("POST", qpath(org, project, "reviewers", "sync"), "admin", {})
        check(
            f"Z4: sync after the role was restored -> member again ({r.json})",
            r.status == 200 and username in workspace_users(live),
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": f"{data.id}:1", "decision": "accept", "expected_version": 0},
        )
        check(f"Z4: the restored reviewer can respond again ({r.status})", r.status == 201)
        # A reviewer of ANOTHER project's scope in the same organization is never synced here.
        baseline = c.call("POST", qpath(org, project, "reviewers", "sync"), "admin", {}).json
        other_scope = identity_store.ensure_review_scope(
            env.factory,
            organization_id=org,
            project_id=other_world.project_id,
            component_binding_id=world._binding,
            client=world.client,
        )
        outsider = identity_store.ensure_reviewer_identity(
            env.factory,
            organization_id=org,
            issuer=P2.ISSUER,
            subject="p5-outsider",
            client=world.client,
            openbao_config=live.openbao,
        )
        identity_store.sync_workspace_membership(
            env.factory,
            organization_id=org,
            issuer=P2.ISSUER,
            subject="p5-outsider",
            role=P4I.Role.ML_ENGINEER,
            scope=other_scope,
            identity=outsider,
            client=world.client,
        )
        outsider_name = world.server.users[str(outsider.argilla_user_id)]["username"]
        with Session(env.owner) as session:
            grant_membership(
                session,
                organization_id=org,
                issuer=P2.ISSUER,
                subject="p5-outsider",
                role="ml_engineer",
            )
            session.commit()
        r = c.call("POST", qpath(org, project, "reviewers", "sync"), "admin", {})
        check(
            f"Z4: the outsider does not change this project's sync counts ({baseline} -> {r.json})",
            r.json == baseline,
        )
        check(
            f"Z4: a reviewer of another project's scope is never synced into this workspace ({r.json})",
            r.status == 200 and outsider_name not in workspace_users(live),
        )
        check(
            "Z4: ... and keeps their own scope's membership",
            env.scalar(
                "SELECT status FROM argilla_workspace_members WHERE identity_id = :i AND scope_id = :s",
                i=outsider.id,
                s=other_scope.id,
            )
            == "active",
        )
        # The sync finishes an interrupted revoke of a reviewer of this scope.
        carol = world.reviewer("p5-carol")
        carol_user = str(carol.identity.argilla_user_id)
        env.execute(
            "UPDATE argilla_reviewer_identities SET status = 'revoked', revoked_at = now() WHERE id = :i",
            i=carol.identity.id,
        )
        r = c.call("POST", qpath(org, project, "reviewers", "sync"), "admin", {})
        check(
            f"Z4: the sync finishes a pending revocation on the real server ({r.json})",
            r.status == 200
            and r.json.get("revocations_completed", 0) >= 1
            and carol_user not in world.server.users
            and env.scalar(
                "SELECT argilla_user_deleted_at FROM argilla_reviewer_identities WHERE id = :i",
                i=carol.identity.id,
            )
            is not None,
        )
        # An interrupted revoke: identity revoked, real Argilla user not yet deleted.
        env.execute(
            "UPDATE argilla_reviewer_identities SET status = 'revoked', revoked_at = now() WHERE id = :i",
            i=ident[0],
        )
        r = c.call(
            "POST",
            qpath(org, project, qid, "responses"),
            "ml",
            {"record_id": f"{data.id}:2", "decision": "accept", "expected_version": 0},
        )
        after = identity_row(live, "ml")
        check(
            f"Z4: a revoked reviewer is refused 403 reviewer_revoked and the pending revocation is finished ({r.status} {r.detail} {after})",
            (r.status, r.detail) == (403, "reviewer_revoked")
            and after[3] is not None
            and str(ident[1]) not in world.server.users,
        )

        # -- Z5 reconcile ------------------------------------------------------------------------------
        r = c.call("POST", qpath(org, project, qid, "reconcile"), "ml", {})
        check(f"Z5: reconcile is admin only ({r.status})", r.status == 403)
        records = {
            x["external_id"]: x
            for x in world.server.records.values()
            if str(x["dataset_id"]) == argilla_dataset
        }
        world.server.edit_record_fields(
            records[f"{data.id}:3"]["id"], rm.FIELD_NAME, "edited behind the Factory"
        )
        r = c.call("POST", qpath(org, project, qid, "reconcile"), "admin", {})
        check(
            f"Z5: reconcile reports the Argilla-side edit as drift ({r.status} {r.json})",
            r.status == 200 and any(d["record_id"] == f"{data.id}:3" for d in r.json["drift"]),
        )
        r = c.call(
            "POST",
            P4I.path(org, project, qid),
            "admin",
            P4I.body(name="p5-after-drift"),
            key="p5-k-drift",
        )
        check(f"Z5: the drift blocks the export ({r.status} {r.detail})", r.status == 409)

        # -- Z2 outage ---------------------------------------------------------------------------------
        world.server.stop()
        try:
            r = c.call("GET", qpath(org, project, qid, "items"), "admin")
            check(
                f"Z2: Argilla stopped -> items 503 argilla_unavailable, never empty text ({r.status} {r.detail})",
                (r.status, r.detail) == (503, "argilla_unavailable"),
            )
        finally:
            world.server.start()


def section_resolve_precheck(live: Any) -> None:
    """P4 certifier advisory: a binding host that resolves to an address the dial policy refuses."""
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("p5-precheck", "training", P2.rows_n(2, "pc"))
    live.approve_mapping(data)
    queue = world.create(data)
    bob = world.reviewer("p5-bob")
    world.respond(queue, 0, data, bob, "accept")
    env.execute(
        "UPDATE component_bindings SET approved_endpoint = :u WHERE id = :b",
        u="http://localhost:6900",
        b=world._binding,
    )
    narrow = P4I.real_argilla._policy(world.server.port)  # 127.0.0.0/8 only
    import ipaddress

    from packages.security.url_policy import ConnectionPolicy

    refusing = ConnectionPolicy(
        name="p5-refuses-loopback",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({world.server.port}),
        explicit_private_allowlist=(ipaddress.ip_network("10.0.0.0/8"),),
    )
    try:
        with P4I.running_app(app_for(live, argilla_policy_factory=lambda: refusing)) as address:
            c = P4I.Client(address)
            c.login("admin", live.subjects["admin"])
            before = world.counts()
            r = c.call(
                "POST",
                P4I.path(org, project, queue.id),
                "admin",
                P4I.body(name="precheck"),
                key="p5-k-precheck",
            )
            check(
                f"Z6: a host that resolves to a refused address -> pre-claim 503 argilla_not_configured ({r.status} {r.detail})",
                (r.status, r.detail) == (503, "argilla_not_configured")
                and world.counts() == before
                and not env.rows(
                    "SELECT 1 FROM review_exports WHERE idempotency_key = 'p5-k-precheck' AND queue_id = :q",
                    q=queue.id,
                ),
            )
        # `localhost` may also resolve to ::1, which the loopback-IPv4 policy rightly refuses: the
        # allowed leg dials the binding's IPv4 literal.
        live.bind_argilla()
        with P4I.running_app(app_for(live, argilla_policy_factory=lambda: narrow)) as address:
            c = P4I.Client(address)
            c.login("admin", live.subjects["admin"])
            r = c.call(
                "POST",
                P4I.path(org, project, queue.id),
                "admin",
                P4I.body(name="precheck"),
                key="p5-k-precheck",
            )
            check(
                f"Z6: the same key is still free and completes once the address is allowed ({r.status} {r.detail})",
                r.status == 201,
            )
    finally:
        live.bind_argilla()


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
    bucket = f"sovra-r006p5-{uuid.uuid4().hex[:12]}"
    s3.create_bucket(bucket)
    settings = UploadStorageSettings(endpoint=endpoint, credentials=credentials, bucket=bucket)
    P4I._alembic_ok(["upgrade", "head"], migration_url, "alembic upgrade head")
    env = T.Env()
    env.owner = create_engine(migration_url)
    app_engine = create_engine(T._app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    T.seed(env)
    bao_process = None
    openbao: OpenBaoConfig | None = None
    vault = P2.LocalVault()
    saved = (
        identity_store.store_secret_ref,
        None,
        store.resolve_secret_ref,
        routes.resolve_secret_ref,
    )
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
        live = P4I.Live(world, openbao, vault)
        section_queue_and_responses(live)
        section_resolve_precheck(live)
    finally:
        identity_store.store_secret_ref = saved[0]
        store.resolve_secret_ref, routes.resolve_secret_ref = saved[2], saved[3]
        if bao_process is not None:
            bao_process.terminate()
            try:
                bao_process.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                bao_process.kill()
                bao_process.wait(timeout=10)
    FAILURES.extend(P4I.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("All FTF-R006-P5a integration checks passed.")


if __name__ == "__main__":
    main()
