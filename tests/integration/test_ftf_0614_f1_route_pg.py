#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0614-F1 -- the evaluation model route on PostgreSQL 16 under row-level security.

The FTF-0614-P3-F1 route derivation (`target_model_route`, `_resolve_route`) was proven only on
SQLite with the tenant guard replaced. This proof runs the production code as the restricted
`sovra_app` role on real PostgreSQL 16, through the live caller
`python -m workers.evaluation run-development-suite` -> `run_development_suite` ->
`_resolve_route` -> `target_model_route`:

  - two organisations x two projects each, with a model version (and the import job whose result
    it is) and a baseline catalog entry, all seeded by the migration owner;
  - the own target's route resolves (a version, and a baseline catalog entry);
  - another project's version -> `target_not_found`; another organisation's version or catalog
    entry -> `target_not_found` (and a raw SELECT as the app role sees none of its rows);
  - a version with no import recording a connection -> `target_route_not_recorded`;
  - a request whose alias or connection differs from the target's record -> `model_route_target_mismatch`,
    decided before any secret is read (the credential resolver is never called);
  - the row-level-security policies of the four tables read are forced and none allows all;
  - one recorded run on PostgreSQL carries `model_route`, its connection and the model request
    counts in its stored `compatibility_tuple`, with the model's requests made through the
    production transport to a loopback OpenAI-compatible server (a separate process).

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`; the recorded run also
needs the SeaweedFS S3 API (the compose `s3` service, booted when nothing answers).

Run: uv run python3 tests/integration/test_ftf_0614_f1_route_pg.py
"""

from __future__ import annotations

import base64
import importlib.util
import ipaddress
import json
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.boundary_database import create_platform_engine  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402
from workers.evaluation import case_artifact_writer as writer  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.auth.tenant_isolation_query_guards import (  # noqa: E402
    TenantContextError,
    install_tenant_pool_reset_guard,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation.evaluation_run_store import EvaluationRunActor  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0614-F1"
FAILURES: list[str] = []
CHECKS = [0]
STAND_IN = ROOT / "tests" / "support" / "openai_compatible_stand_in.py"
ALIAS = "eval-route"
SECRET_REF = "openbao://secret/litellm/f1/key"
CREDENTIAL = f"cred-{uuid.uuid4().hex}"


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} route on PostgreSQL: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} route on PostgreSQL: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _support(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        f"sovra_f1_support_{name}", ROOT / "tests" / "support" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_stand_in(work: Path, log: Path) -> tuple[subprocess.Popen[bytes], int]:
    """The loopback OpenAI-compatible server, a separate process (the run's guard refuses an
    in-process server's accepted sockets, correctly)."""
    port_file = work / "port"
    proc = subprocess.Popen(
        [sys.executable, str(STAND_IN), "--port-file", str(port_file), "--log", str(log)]
    )
    deadline = time.monotonic() + 20
    while not port_file.exists() or not port_file.read_text():
        if time.monotonic() > deadline or proc.poll() is not None:
            proc.terminate()
            raise RuntimeError("the loopback server did not start")
        time.sleep(0.05)
    return proc, int(port_file.read_text())


def _object_storage() -> tuple[writer.CaseArtifactStorage, Any]:
    """The evaluation bucket on the SeaweedFS S3 API (booted when nothing answers), and the
    function that stops it again."""
    s3lab = _load("test_ftf_0501_direct_upload_s3.py")
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    booted = False
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        booted = True
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-eval-{uuid.uuid4().hex[:12]}"
    S3Client(endpoint, credentials, timeout_seconds=60.0).create_bucket(bucket)
    storage = writer.CaseArtifactStorage.from_env(
        {
            "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
            "SOVRA_EVALUATION_S3_BUCKET": bucket,
            "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
            "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
            "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
            "SOVRA_EVALUATION_S3_REGION": endpoint.region,
        }
    )

    def stop() -> None:
        if booted:
            s3lab.compose("stop", "s3", check_exit=False)

    return storage, stop


def main() -> None:
    p1 = _load("test_ftf_0614_p1_case_artifacts.py")
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stderr[-600:]}", done.returncode == 0)
    if FAILURES:
        _finish()
    app_url = p1._app_role_url(migration_url, app_password)
    owner = create_engine(migration_url)
    seed_engine = create_engine(app_url)
    w = p1.seed(owner, sessionmaker(bind=seed_engine, expire_on_commit=False))
    seed_engine.dispose()
    org1, org2, p1a, p2a, suite = w["org1"], w["org2"], w["p1"], w["p2"], w["suite"]

    work = Path(tempfile.mkdtemp(prefix="sovra-f1-"))
    log = work / "log.jsonl"
    proc, port = _start_stand_in(work, log)
    try:
        _prove(
            p1, owner, app_url, port, log, (org1, org2, p1a, p2a, suite), w["cases"], migration_url
        )
    finally:
        proc.terminate()
        proc.wait(10)
    _finish()


def _prove(
    p1: Any,
    owner: Any,
    app_url: str,
    port: int,
    log: Path,
    ids: tuple[uuid.UUID, ...],
    cases: dict[str, uuid.UUID],
    migration_url: str,
) -> None:
    org1, org2, p1a, p2a, suite = ids

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    def execute(sql: str, **params: Any) -> Any:
        with owner.begin() as conn:
            return conn.execute(text(sql), params).scalar_one_or_none()

    # ---- seed: two organisations x two projects, targets, imports, catalog entries -------------
    def second_project(org: uuid.UUID) -> uuid.UUID:
        return execute(
            "INSERT INTO projects (organization_id, workspace_id, name, project_type, status, security_profile, row_version, created_by) "
            "SELECT organization_id, id, 'p-second', 'agentic_product', 'active', 'standard', 1, 'seed' "
            "FROM workspaces WHERE organization_id = :o LIMIT 1 RETURNING id",
            o=org,
        )

    p1b, p2b = second_project(org1), second_project(org2)
    base_url = f"http://127.0.0.1:{port}"
    conn1 = execute(
        "INSERT INTO litellm_connections (organization_id, name, base_url, secret_ref) VALUES (:o, 'gw-f1', :u, :s) RETURNING id",
        o=org1,
        u=base_url,
        s=SECRET_REF,
    )
    conn2 = execute(
        "INSERT INTO litellm_connections (organization_id, name, base_url, secret_ref) VALUES (:o, 'gw-f1', :u, :s) RETURNING id",
        o=org2,
        u=base_url,
        s=SECRET_REF,
    )
    numbers: dict[tuple[uuid.UUID, uuid.UUID], int] = {(org1, p1a): 1}

    def version(org: uuid.UUID, project: uuid.UUID, alias: str) -> uuid.UUID:
        number = numbers.get((org, project), 0) + 1
        numbers[(org, project)] = number
        return execute(
            "INSERT INTO model_versions (organization_id, project_id, version_number, import_kind, endpoint_reference, external_provider_model_ref, created_by, origin) "
            "VALUES (:o, :p, :n, 'endpoint', 'https://m.example.com/x', :a, 'seed', 'external_endpoint') RETURNING id",
            o=org,
            p=project,
            n=number,
            a=alias,
        )

    def imported(
        org: uuid.UUID, project: uuid.UUID, version_id: uuid.UUID, conn: uuid.UUID
    ) -> None:
        # the import state machine (migration 0028) admits only queued -> validating -> succeeded
        job = execute(
            "INSERT INTO model_import_jobs (id, organization_id, project_id, requested_origin, external_provider_model_ref, litellm_connection_id, claim_epoch, state, created_by) "
            "VALUES (gen_random_uuid(), :o, :p, 'external_endpoint', 'vendor/model', :c, 0, 'queued', 'seed') RETURNING id",
            o=org,
            p=project,
            c=conn,
        )
        execute(
            "UPDATE model_import_jobs SET state = 'validating', claim_epoch = 1, lease_expires_at = now() + interval '1 hour' WHERE id = :j RETURNING id",
            j=job,
        )
        execute(
            "UPDATE model_import_jobs SET state = 'succeeded', lease_expires_at = NULL, result_model_version_id = :v WHERE id = :j RETURNING id",
            j=job,
            v=version_id,
        )

    def catalog_entry(org: uuid.UUID, conn: uuid.UUID, name: str) -> uuid.UUID:
        return execute(
            "INSERT INTO model_catalog_entries (id, organization_id, litellm_connection_id, public_model_name, catalog_version, first_seen_at, last_verified_accessible_at, created_at, updated_at) "
            "VALUES (gen_random_uuid(), :o, :c, :n, 1, now(), now(), now(), now()) RETURNING id",
            o=org,
            c=conn,
            n=name,
        )

    v_a = version(org1, p1a, ALIAS)  # org 1, project 1: the run's target
    imported(org1, p1a, v_a, conn1)
    v_b = version(org1, p1b, ALIAS)  # org 1, project 2
    imported(org1, p1b, v_b, conn1)
    v_bare = version(org1, p1a, ALIAS)  # no import recording a connection
    v_c = version(org2, p2a, ALIAS)  # org 2, project 1
    imported(org2, p2a, v_c, conn2)
    v_d = version(org2, p2b, ALIAS)  # org 2, project 2
    imported(org2, p2b, v_d, conn2)
    e1 = catalog_entry(org1, conn1, ALIAS)
    e2 = catalog_entry(org2, conn2, ALIAS)

    # ---- the app role, tenant-scoped sessions ---------------------------------------------------
    engine = create_platform_engine(app_url, poolclass=NullPool)
    install_tenant_pool_reset_guard(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    ctx1 = TenantContext(org1)

    def route_of(
        project: uuid.UUID, *, version_id: uuid.UUID | None = None, entry: uuid.UUID | None = None
    ) -> Any:
        try:
            with tenant_scoped_session_for(factory, ctx1) as session:
                return gr.target_model_route(
                    session,
                    ctx1,
                    project_id=project,
                    model_version_id=version_id,
                    baseline_catalog_entry_id=entry,
                )
        except gr.GatewayRouteBlocked as exc:
            return exc.code

    check(
        "the own version's route resolves from its model ref and its import's connection",
        route_of(p1a, version_id=v_a) == gr.TargetRoute(conn1, ALIAS),
    )
    check(
        "the own baseline catalog entry's route resolves",
        route_of(p1a, entry=e1) == gr.TargetRoute(conn1, ALIAS),
    )
    check(
        "another project's version (same organisation) is target_not_found",
        route_of(p1a, version_id=v_b) == gr.CODE_TARGET_NOT_FOUND
        and route_of(p1b, version_id=v_a) == gr.CODE_TARGET_NOT_FOUND,
    )
    check(
        "another organisation's version is target_not_found, whichever project is named",
        route_of(p2a, version_id=v_c) == gr.CODE_TARGET_NOT_FOUND
        and route_of(p1a, version_id=v_c) == gr.CODE_TARGET_NOT_FOUND
        and route_of(p2b, version_id=v_d) == gr.CODE_TARGET_NOT_FOUND,
    )
    check(
        "another organisation's catalog entry is target_not_found",
        route_of(p1a, entry=e2) == gr.CODE_TARGET_NOT_FOUND,
    )
    check(
        "a version with no import recording a connection has no route (target_route_not_recorded)",
        route_of(p1a, version_id=v_bare) == gr.CODE_TARGET_ROUTE_NOT_RECORDED,
    )

    # the query guard: a session whose active tenant context is another organisation's is refused
    # (never answered, not even with "not found"), on both target kinds
    guarded: dict[str, str] = {}
    for kind, kwargs in (
        ("version", {"model_version_id": v_a}),
        ("entry", {"baseline_catalog_entry_id": e1}),
    ):
        try:
            with tenant_scoped_session_for(factory, TenantContext(org2)) as session:
                found = gr.target_model_route(
                    session,
                    ctx1,
                    project_id=p1a,
                    **{"model_version_id": None, "baseline_catalog_entry_id": None, **kwargs},
                )
            guarded[kind] = f"answered:{found}"
        except TenantContextError:
            guarded[kind] = "refused"
        except gr.GatewayRouteBlocked as exc:
            guarded[kind] = f"answered:{exc.code}"
    check(
        f"a read under another organisation's tenant context is refused, never answered ({guarded})",
        guarded == {"version": "refused", "entry": "refused"},
    )

    # row-level security as the app role: another organisation's rows are invisible to a raw
    # SELECT, and none of the four tables carries an allow-all policy
    foreign = {
        "model_versions": (v_c, v_d),
        "model_import_jobs": None,
        "model_catalog_entries": (e2,),
        "litellm_connections": (conn2,),
    }
    seen: dict[str, int] = {}
    with tenant_scoped_session_for(factory, ctx1) as session:
        for table in foreign:
            seen[table] = session.execute(
                text(f"SELECT count(*) FROM {table} WHERE organization_id = :o"), {"o": org2}
            ).scalar_one()
        own = session.execute(
            text("SELECT count(*) FROM model_versions WHERE organization_id = :o"), {"o": org1}
        ).scalar_one()
    check(
        f"the app role sees none of another organisation's rows ({seen})", set(seen.values()) == {0}
    )
    check(f"... and does see its own ({own})", own >= 3)
    for table in foreign:
        flags = rows(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=table
        )
        policies = rows(
            "SELECT policyname, qual, with_check FROM pg_policies WHERE tablename = :t", t=table
        )
        check(
            f"{table}: row-level security enabled and forced ({flags})",
            bool(flags) and flags[0]["relrowsecurity"] and flags[0]["relforcerowsecurity"],
        )
        check(
            f"{table}: at least one policy and none allows every row ({[p['policyname'] for p in policies]})",
            bool(policies)
            and all(
                str(p["qual"]).strip().lower() not in ("true", "(true)", "none")
                and str(p["with_check"]).strip().lower() not in ("true", "(true)")
                for p in policies
            ),
        )

    # ---- the live caller: mismatch decided before any secret read --------------------------------
    adapters = _support("model_route_adapter")
    adapter_name = "ftf0614_f1_model_turn"
    fingerprint = adapters.build_model_turn_adapter().attest().source_fingerprint
    registry = {
        **jr.ADAPTERS,
        adapter_name: jr.RegisteredAdapter(
            build=adapters.build_model_turn_adapter, entry_kind="signed_container"
        ),
    }
    secrets_read: list[str] = []

    def credential_resolver(ref: str) -> str:
        secrets_read.append(ref)
        return CREDENTIAL

    policy = ConnectionPolicy(
        name="f1-loopback",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({port}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )
    storage, stop_storage = _object_storage()

    def request(**over: Any) -> jr.JobRequest:
        values: dict[str, Any] = {
            "organization_id": org1,
            "project_id": p1a,
            "suite_id": suite,
            "model_version_id": v_a,
            "baseline_catalog_entry_id": None,
            "adapter_name": adapter_name,
            "expected_source_fingerprint": fingerprint,
            "tenant_namespace": "tenant-a",
            "bridge_run_id": f"f1-{uuid.uuid4().hex[:8]}",
            "limits": jr.RunLimits(
                max_steps=1,
                case_seconds=20.0,
                run_seconds=120.0,
                allowed_tools=frozenset({"search_records"}),
            ),
            "actor": EvaluationRunActor(
                "worker", "eval-worker-f1", "evaluator", f"eval-{uuid.uuid4()}"
            ),
            "model_route": ALIAS,
            "gateway_connection_id": conn1,
        }
        values.update(over)
        return jr.JobRequest(**values)

    def counts() -> tuple[int, int]:
        return (
            int(rows("SELECT count(*) AS n FROM evaluation_runs")[0]["n"]),
            int(rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"]),
        )

    def requests_seen() -> int:
        return len(log.read_text().splitlines()) if log.exists() else 0

    def run(req: jr.JobRequest) -> jr.JobResult:
        # the bridge refuses to start while this process holds a connected non-local socket
        owner.dispose()
        engine.dispose()
        return jr.run_development_suite(
            req,
            open_session=lambda: tenant_scoped_session_for(
                factory, TenantContext(req.organization_id)
            ),
            release_connections=engine.dispose,
            storage=storage,
            adapters=registry,
            credential_resolver=credential_resolver,
            route_policy=policy,
        )

    before = counts()
    for label, over in (
        ("another alias", {"model_route": "other-route"}),
        ("another organisation's connection", {"gateway_connection_id": conn2}),
        ("a connection that is not the target's", {"gateway_connection_id": uuid.uuid4()}),
    ):
        result = run(request(**over))
        check(
            f"a request with {label} -> blocked model_route_target_mismatch ({result.status}, {result.code})",
            (result.status, result.code) == ("blocked", jr.CODE_ROUTE_TARGET_MISMATCH),
        )
    check(
        f"... the secret was never read, nothing was sent to the gateway and nothing was recorded ({secrets_read}, {counts()})",
        secrets_read == [] and requests_seen() == 0 and counts() == before,
    )
    result = run(request(model_version_id=v_b))
    check(
        f"the same request for another project's version -> blocked target_not_found, no secret read ({result.status}, {result.code})",
        (result.status, result.code) == ("blocked", gr.CODE_TARGET_NOT_FOUND)
        and secrets_read == [],
    )

    # ---- one recorded run on PostgreSQL ----------------------------------------------------------
    result = run(request())
    check(
        f"the run is recorded and completed ({result.status}, {result.code}, {result.run_status}, failures {result.model_request_failures})",
        (result.status, result.run_status) == ("recorded", "completed")
        and result.model_request_failures == (),
    )
    check(
        f"the secret reference was read once, after the target matched ({secrets_read})",
        secrets_read == [SECRET_REF],
    )
    if result.evaluation_run_id is None:
        stop_storage()
        return
    stored = rows(
        "SELECT compatibility_tuple FROM evaluation_runs WHERE id = :i", i=result.evaluation_run_id
    )[0]["compatibility_tuple"]
    if isinstance(stored, str):
        stored = json.loads(stored)
    if isinstance(stored, list):
        stored = {str(k): v for k, v in stored}
    case_count = len(cases)
    check(
        f"the stored compatibility tuple carries the route and the model request counts ({ {k: v for k, v in stored.items() if k.startswith('model_')} })",
        stored.get("model_route") == ALIAS
        and stored.get("model_route_connection_id") == str(conn1)
        and stored.get("model_requests_succeeded") == str(case_count)
        and stored.get("model_requests_failed") == "0"
        and stored.get("model_requests_refused") == "0",
    )
    sent = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    check(
        f"the gateway answered {case_count} requests through the production transport, with the route's credential and alias ({len(sent)})",
        len(sent) == case_count
        and all(json.loads(r["body"]).get("model") == ALIAS for r in sent)
        and all(r.get("authorization") == f"Bearer {CREDENTIAL}" for r in sent),
    )
    stop_storage()


if __name__ == "__main__":
    main()
