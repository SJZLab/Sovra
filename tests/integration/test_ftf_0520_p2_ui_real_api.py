#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="arg-type,attr-defined,assignment,call-arg,index,var-annotated,misc,union-attr,no-untyped-def,operator,return-value,call-overload"
"""FTF-0520-P2 UI -- the real dataset review screen against the REAL review-queue routes on the
REAL Argilla stack: argilla-server 2.8.0 (infra/docker/argilla), PostgreSQL 16 as `sovra_app`,
SeaweedFS and (in CI) a real OpenBao, through real uvicorn with the application's real session
resolver and DB membership lookup -- the FTF-R006-P5a world (`test_argilla_review_queue_routes`).
Only the outbound dial policy is injected (plain http to the loopback container).

`apps/web/tests/real_api/ftf_0520_p2_ui_real_api.realapi.ts` (Vitest + jsdom, the real component
and real `fetch`, the session cookie the product sets) runs in three phases:

PA  binding configured, connection internal:
    UA1 an ml_engineer queues the dataset from the screen; its records are read from Argilla
    UA2 accept with a rationale is recorded
    UA3 a decision changed elsewhere first: the screen's stale submit is 409, the conflict is shown
        and the stored decision is reloaded, nothing overwritten
    UE1 (phase PE) a workspace_admin exports the approved record from the screen: a new dataset
        version with one record, listed as completed with a link to its report
    UA4 the role is read from the real my-role route: ml_engineer sees no administration controls;
        a workspace_admin reconciles against the real server (no drift)
PB  the source connection reclassified confidential (FTF-H011 rule: values masked for ml_engineer):
    UB1 ml_engineer sees only "Hidden for your role (n characters)", no decision control, and
        none of the record text anywhere in the page; a workspace_admin sees the text
PC  the organization's Argilla binding withdrawn (worker_package, no endpoint):
    UC1 the records read is Blocked -- argilla_not_configured, with the next step

Afterwards this file checks independently: exactly one response row per decided record, the
reviewer is the session subject, the decision and rationale stored are the screen's, the
conflicting record kept the OTHER write, and the response exists on the real Argilla server.

Requires what tests/integration/test_argilla_review_queue_routes.py requires.
Run: python3 tests/integration/test_ftf_0520_p2_ui_real_api.py
"""

from __future__ import annotations

import json
import os
import re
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
import test_argilla_review_queue_routes as Q  # noqa: E402
import test_ftf_0519_p1_split_manifests as T  # noqa: E402
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.reviews.argilla_identity_store as identity_store  # noqa: E402
import app.reviews.review_export_routes as routes  # noqa: E402
import app.reviews.review_queue_store as store  # noqa: E402
from app.auth.membership_store import build_role_lookup  # noqa: E402
from app.auth.my_role_routes import build_my_role_router  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME, SessionRevocationStore  # noqa: E402
from app.auth.session_principal import SessionPrincipalResolver  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageSettings  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0520-P2-UI"

# CI-SELECT-1: what this job's UI run exercises, in the dotted form scripts/ci_policy.py
# `select_jobs` reads, so that a change to a shared web module (components/ui, a strings table, a
# sibling the component imports) selects this job. Its harness runs the FTF-0520-P2 UI spec
# (dataset_review_ui, real component in jsdom, not the Next pages) through vitest.real-api.config.ts;
# before this, no web file selected the job at all. The selector's module regex stops at a hyphen,
# so a component under dataset-factory cannot be named more narrowly than apps.web.components.
EXERCISES = ("apps.web.components",)
FAILURES: list[str] = []


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def run_phase(phase: str, env_vars: dict[str, str], names: tuple[str, ...]) -> None:
    run_env = dict(os.environ)
    run_env.update(env_vars)
    ran = subprocess.run(
        [
            "pnpm",
            "exec",
            "vitest",
            "run",
            "--reporter=verbose",
            "--config",
            "vitest.real-api.config.ts",
            "ftf_0520_p2_ui_real_api",
            "-t",
            phase,
        ],
        cwd=ROOT,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    print(ran.stdout[-6000:])
    print(ran.stderr[-2000:])
    check(f"{phase}: the Vitest real-API run exits 0 (got {ran.returncode})", ran.returncode == 0)
    plain = re.sub(r"\x1b\[[0-9;]*m", "", ran.stdout)
    for name in names:
        check(
            f"{phase}: Vitest executed and passed {name}",
            re.search(rf"✓.*\b{name} real\b", plain) is not None,
        )


def scenarios(live: Any) -> None:
    world, env = live.world, live.env
    org, project = world.org, world.project
    data = world.dataset("ui0520p2", "training", P2.rows_n(3, "ui0520p2"))
    live.approve_mapping(data)
    connection = env.scalar(
        "SELECT u.dataset_source_connection_id FROM datasets d JOIN dataset_upload_sessions u ON u.id = d.upload_session_id WHERE d.id = :d",
        d=data.id,
    )
    app = Q.app_for(live)
    # FTF-0520-P2a: the real my-role router on the same session resolver and membership lookup.
    app.include_router(
        build_my_role_router(
            live.env.factory,
            principal_resolver=SessionPrincipalResolver(
                signing_key=P4I.SIGNING_KEY,
                max_age_seconds=3600,
                revocations=SessionRevocationStore(),
            ),
            role_lookup=build_role_lookup(live.env.factory),
        )
    )
    with P4I.running_app(app) as address:
        c = P4I.Client(address)
        for name in ("ml", "admin"):
            c.login(name, live.subjects[name])
        base = {
            "FTF_0520_P2_API_BASE": f"http://{address[0]}:{address[1]}",
            "FTF_0520_P2_SEEDS": json.dumps(
                {"org": str(org), "project": str(project), "dataset": str(data.id)}
            ),
            "FTF_0520_P2_COOKIE_ML": f"{SESSION_COOKIE_NAME}={c.cookies['ml']}",
            "FTF_0520_P2_COOKIE_ADMIN": f"{SESSION_COOKIE_NAME}={c.cookies['admin']}",
        }
        run_phase("PA", base, ("UA1", "UA2", "UA3", "UA4"))
        run_phase("PE", base, ("UE1",))

        env.execute(
            "UPDATE dataset_source_connections SET security_classification = 'confidential' WHERE id = :c",
            c=connection,
        )
        run_phase("PB", base, ("UB1",))

        live.bind_argilla("worker_package")
        run_phase("PC", base, ("UC1",))
        live.bind_argilla()

    # ---- independent verification -------------------------------------------------------------
    exports = env.rows(
        "SELECT status, target_purpose, target_dataset_name, record_count, dataset_id, created_by "
        "FROM review_exports WHERE queue_id = (SELECT id FROM review_queues WHERE dataset_id = :d)",
        d=data.id,
    )
    check(
        f"UE1: exactly one export, completed, 1 record, by the admin session ({exports})",
        len(exports) == 1
        and exports[0][0] == "completed"
        and exports[0][1] == "training"
        and exports[0][2] == "ui0520p2-reviewed"
        and exports[0][3] == 1
        and exports[0][5] == live.subjects["admin"],
    )
    if exports:
        made = env.rows("SELECT name, purpose FROM datasets WHERE id = :i", i=exports[0][4])
        check(
            f"UE1: the new dataset version exists with the name and purpose sent ({made})",
            made == [("ui0520p2-reviewed", "training")],
        )
    queue_id = env.scalar("SELECT id FROM review_queues WHERE dataset_id = :d", d=data.id)
    check("a queue exists for the dataset, created through the screen", queue_id is not None)
    check(
        "the queue's creator is the ml_engineer session subject",
        env.scalar("SELECT created_by FROM review_queues WHERE id = :q", q=queue_id)
        == live.subjects["ml"],
    )
    rows = env.rows(
        "SELECT i.batch_position, r.decision, coalesce(r.rationale, ''), r.row_version, a.subject "
        "FROM review_responses r JOIN review_items i ON i.id = r.item_id "
        "JOIN argilla_reviewer_identities a ON a.id = r.identity_id "
        "WHERE i.queue_id = :q ORDER BY i.batch_position",
        q=queue_id,
    )
    by_position = {int(r[0]): r for r in rows}
    check(f"exactly two decided records (got {sorted(by_position)})", sorted(by_position) == [0, 1])
    first = by_position.get(0)
    check(
        f"UA2: record 0 holds the screen's accept with its rationale, by ml ({first})",
        first is not None
        and first[1] == "accept"
        and first[2] == "matches the support policy"
        and first[3] == 1
        and first[4] == live.subjects["ml"],
    )
    second = by_position.get(1)
    check(
        f"UA3: record 1 kept the OTHER write (reject, version 1); the stale screen submit wrote nothing ({second})",
        second is not None and second[1] == "reject" and second[3] == 1,
    )
    argilla_dataset = env.scalar(
        "SELECT argilla_dataset_id FROM review_queues WHERE id = :q", q=queue_id
    )
    on_server = [
        r
        for r in world.server.records.values()
        if str(r["dataset_id"]) == str(argilla_dataset) and r.get("responses")
    ]
    check(
        f"the two decisions exist on the real Argilla server (got {len(on_server)})",
        len(on_server) == 2,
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
    bucket = f"sovra-0520p2-{uuid.uuid4().hex[:12]}"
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
        live = P4I.Live(world, openbao, vault)
        scenarios(live)
    finally:
        identity_store.store_secret_ref, store.resolve_secret_ref, routes.resolve_secret_ref = saved
        if bao_process is not None:
            bao_process.terminate()
            try:
                bao_process.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                bao_process.kill()
                bao_process.wait(timeout=10)
    FAILURES.extend(P4I.FAILURES)
    FAILURES.extend(Q.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-0520-P2 UI real Argilla: {len(FAILURES)} failed")
        sys.exit(1)
    print("FTF-0520-P2 UI real Argilla: all checks passed")


if __name__ == "__main__":
    main()
