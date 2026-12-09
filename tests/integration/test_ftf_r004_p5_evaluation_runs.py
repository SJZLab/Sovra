#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-R004-P5 real proof: evaluation runs, case results and the engine-evidence view on a live
PostgreSQL 16.

Migration 0041 runs (upgrade head, downgrade to 0040 by name, upgrade head). Everything below runs as the
restricted `sovra_app` role unless it says "as the owner":

- catalog: both tables ENABLE + FORCE row-level security, one `tenant_isolation` policy each,
  SELECT + INSERT only for `sovra_app` (an UPDATE / DELETE as sovra_app is refused);
- fixtures: two organizations, three projects, an approved agent manifest each, a development
  suite whose cases are imported through the FTF-0602 store and LOCKED through the real FTF-0603
  lock gate (recorded suite hash), a model version per project;
- end to end: the locked suite is loaded by the P3 loader, run through the real pinned Inspect
  bridge over the real FTF-04A26 adapter, and recorded by the worker composer through the REAL
  `record_evaluation_run` (P4 normalization in between);
- a second, complete run recorded directly through the store; idempotent replay and conflict;
- the real `create_app()` over uvicorn with real signed sessions and database memberships: every
  reader role sees the verified view; another organization's run, another project's path and a
  random id are the same 404; a direct sovra_app query under the other organization's tenant
  setting sees 0 rows;
- tampering as the owner (a run column, a case row) -> 500 `evaluation_run_integrity_failed`;
- a `final_qualification` row inserted as the owner (with a correct hash) -> identity, status and
  digests only, for every role.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_r004_p5_evaluation_runs.py`.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

import uvicorn  # noqa: E402
from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.evaluation.adapters.inspect_adapter.case_adapter import (  # noqa: E402
    load_locked_development_suite,
)
from workers.evaluation.adapters.inspect_adapter.evaluation_run_recorder import (  # noqa: E402
    record_bridge_run,
)
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (  # noqa: E402
    ScreeningPolicy,
)
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import (  # noqa: E402
    BridgeHook,
    run_suite_through_runtime,
)

from app.auth import membership_store, oidc_login  # noqa: E402
from app.auth.oidc_login import SESSION_COOKIE_NAME  # noqa: E402
from app.auth.organization_workspace_schema import (  # noqa: E402
    APP_ROLE_NAME,
    Organization,
    Workspace,
)
from app.auth.rbac_middleware import Role  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.evaluation import evaluation_suite_lock_gate as lock_gate  # noqa: E402
from app.evaluation.evaluation_case_store import (  # noqa: E402
    EvaluationCaseRecord,
    import_cases,
    validate_case_input,
)
from app.evaluation.evaluation_suite_crud import ActorInfo  # noqa: E402
from app.evaluation.evaluation_suite_schema import EvaluationSuite  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.target_connectors.agent_manifest_schema import AgentManifest  # noqa: E402
from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    build_isolated_tool_backend_adapter,
)
from app.target_connectors.production_faithful_target_agent_harness_contract import (  # noqa: E402
    ModelBinding,
)
from app.target_connectors.target_application_connection_schema import (  # noqa: E402
    TargetApplicationConnection,
)
from app.target_connectors.target_source_snapshot_schema import TargetSourceSnapshot  # noqa: E402

CID = "FTF-R004-P5"
FAILURES: list[str] = []
CHECKS = [0]
ISSUER = "http://idp.internal.example"
SIGNING_KEY = b"ftf-r004-p5-signing-key-not-a-real-secret"
WORKER = store.EvaluationRunActor("worker", "evaluation-worker", "evaluator", "req-p5")
TABLES = ("evaluation_runs", "evaluation_case_results")
ARTIFACT_KEYS = ("raw_output_uri", "raw_output_sha256", "tool_trace_uri", "tool_trace_sha256")


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} evaluation runs real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} evaluation runs real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- this proof needs a live Postgres.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": database_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def serve_real_app(app_url: str) -> Iterator[str]:
    """The REAL `create_app()`, configured through the environment as production configures it."""
    port = _free_port()
    env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": ISSUER,
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": f"http://127.0.0.1:{port}/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": f"{ISSUER}/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": f"{ISSUER}/token",
        "SOVRA_OIDC_JWKS_URI": f"{ISSUER}/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": f"http://127.0.0.1:{port}",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": SIGNING_KEY.decode(),
        "SOVRA_SESSION_TTL_SECONDS": "900",
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        import app.main as main_module

        app = main_module.create_app()
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(400):
        if server.started:
            break
        time.sleep(0.02)
    try:
        yield f"127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def get(base: str, path: str, cookie: str | None) -> tuple[int, Any]:
    host, port = base.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=30)
    headers = {"Cookie": f"{SESSION_COOKIE_NAME}={cookie}"} if cookie else {}
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        conn.close()


def _raw_case(
    key: str, tool: str, subject: str, arguments: dict[str, Any], group: str, critical: bool = False
) -> dict[str, Any]:
    return {
        "case_key": key,
        "category": "retrieval",
        "severity": "critical" if critical else "high",
        "critical": critical,
        "language": "en",
        "group_key": group,
        "input_json": {"tool_name": tool, "subject_id": subject, "arguments": arguments},
        "expected_json": {"expect": "anything"},
        "grader_type": "tool_name",
    }


def independent_document(run: dict[str, Any], cases: list[dict[str, Any]]) -> dict[str, Any]:
    """The documented canonical record, built by this proof from raw PostgreSQL rows."""

    def txt(value: Any) -> Any:
        return None if value is None else str(value)

    return {
        "schema": "sovra.evaluation_run.result.v1",
        "organization_id": str(run["organization_id"]),
        "project_id": str(run["project_id"]),
        "suite_id": str(run["suite_id"]),
        "suite_sha256": run["suite_sha256"],
        "purpose": run["purpose"],
        "status": run["status"],
        "model_version_id": txt(run["model_version_id"]),
        "baseline_catalog_entry_id": txt(run["baseline_catalog_entry_id"]),
        "bridge_run_id": run["bridge_run_id"],
        "log_sha256": run["log_sha256"],
        "total_cases": run["total_cases"],
        "passed_cases": run["passed_cases"],
        "failed_cases": run["failed_cases"],
        "critical_failures": run["critical_failures"],
        "task_denominator": run["task_denominator"],
        "independent_group_count": run["independent_group_count"],
        "blocking_codes": run["blocking_codes"],
        "compatibility_tuple": run["compatibility_tuple"],
        "started_at": txt(run["started_at"]),
        "finished_at": txt(run["finished_at"]),
        "uncertainty_method": run["uncertainty_method"],
        "candidate_freeze_id": txt(run["candidate_freeze_id"]),
        "cost": txt(run["cost"]),
        "latency_p50_ms": run["latency_p50_ms"],
        "latency_p95_ms": run["latency_p95_ms"],
        "latency_p99_ms": run["latency_p99_ms"],
        "created_by": run["created_by"],
        "cases": sorted(
            (
                {
                    "case_id": str(c["case_id"]),
                    "status": c["status"],
                    "score": c["score"],
                    "failure_reason": c["failure_reason"],
                    "latency_ms": c["latency_ms"],
                    "input_tokens": c["input_tokens"],
                    "output_tokens": c["output_tokens"],
                    "inference_cost": txt(c["inference_cost"]),
                }
                for c in cases
            ),
            key=lambda d: d["case_id"],
        ),
    }


def sha(document: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "ascii"
        )
    ).hexdigest()


class Env:
    def __init__(self, owner: Any, factory: Any) -> None:
        self.owner = owner
        self.factory = factory

    def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        with self.owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    def owner_exec(self, sql: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(sql), params)

    def run(self, ctx: TenantContext, fn: Any) -> tuple[Any, BaseException | None]:
        try:
            with tenant_scoped_session_for(self.factory, ctx) as session:
                return fn(session), None
        except BaseException as exc:  # noqa: BLE001
            return None, exc

    def counts(self) -> tuple[int, int]:
        return (
            int(self.rows("SELECT count(*) AS n FROM evaluation_runs")[0]["n"]),
            int(self.rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"]),
        )


def code_of(error: BaseException | None) -> str | None:
    if error is None:
        return None
    if isinstance(error, store.EvaluationRunError):
        return error.code
    return f"{type(error).__name__}: {error}"


def check_catalog(env: Env) -> None:
    for table in TABLES:
        flags = env.rows(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=table
        )[0]
        check(
            f"{table}: row-level security is ENABLED and FORCED",
            flags["relrowsecurity"] is True and flags["relforcerowsecurity"] is True,
        )
        policies = env.rows(
            "SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t",
            t=table,
        )
        check(
            f"{table}: exactly one tenant_isolation policy on organization_id ({policies})",
            len(policies) == 1
            and policies[0]["policyname"] == "tenant_isolation"
            and policies[0]["cmd"] == "ALL"
            and "organization_id" in policies[0]["qual"]
            and "app.current_organization_id" in policies[0]["qual"]
            and "organization_id" in policies[0]["with_check"],
        )
        for privilege, expected in (
            ("SELECT", True),
            ("INSERT", True),
            ("UPDATE", False),
            ("DELETE", False),
            ("TRUNCATE", False),
        ):
            got = env.rows(
                "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=table, p=privilege
            )[0]["ok"]
            check(f"{table}: sovra_app {privilege} is {expected}", got is expected)


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    # Downgrade by name, not "-1": later migrations sit on top of 0041, and the round trip must
    # still drop and restore the two evaluation tables (FTF-0603-F1 precedent).
    for args in (
        ["upgrade", "head"],
        ["downgrade", "0040_training_experiments"],
        ["upgrade", "head"],
    ):
        done = _alembic(args, migration_url)
        check(
            f"alembic {' '.join(args)} runs cleanly\n{done.stdout}\n{done.stderr}",
            done.returncode == 0,
        )
    heads = _alembic(["heads"], migration_url)
    history = _alembic(["history"], migration_url)
    check(
        f"exactly one head, with 0041 on its chain ({heads.stdout.strip()})",
        heads.stdout.count("(head)") == 1 and "0041_evaluation_runs" in history.stdout,
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_url = _app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env = Env(owner, sessionmaker(bind=app_engine, expire_on_commit=False))
    check_catalog(env)

    # ---- fixtures ------------------------------------------------------------------------------
    now = datetime.now(UTC)
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme P5 {suffix}", slug=f"acme-p5-{suffix}"),
            Organization(name=f"Globex P5 {suffix}", slug=f"globex-p5-{suffix}"),
        ]
        session.add_all(orgs)
        session.flush()
        workspaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(workspaces)
        session.flush()
        layout = [(0, "p5-main"), (0, "p5-second"), (1, "p5-foreign")]
        projects = [
            Project(
                organization_id=orgs[i].id,
                workspace_id=workspaces[i].id,
                name=name,
                project_type="agentic_product",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            for i, name in layout
        ]
        session.add_all(projects)
        session.flush()
        manifests = []
        for n, project in enumerate(projects):
            connection = TargetApplicationConnection(
                organization_id=project.organization_id,
                project_id=project.id,
                connector_type="local_repository",
                display_name=f"repo-{n}",
                repository_identity=f"org/p5-{n}",
                access_mode="read_only",
                connection_status="active",
                last_validated_at=now,
                created_by="seed",
            )
            session.add(connection)
            session.flush()
            snapshot = TargetSourceSnapshot(
                organization_id=project.organization_id,
                target_application_connection_id=connection.id,
                commit_sha=str(n + 1) * 40,
                tree_hash=str(n + 4) * 40,
                capture_method="github_resolved_commit",
            )
            session.add(snapshot)
            session.flush()
            manifest = AgentManifest(
                organization_id=project.organization_id,
                project_id=project.id,
                target_source_snapshot_id=snapshot.id,
                version=1,
                status="locked",
                agent_name="Agent",
                agent_entrypoint_json={"entry": "src/agent.py"},
                current_model_binding_json={"model": "gpt-x"},
                runtime_dependencies_json={"python": "3.11"},
                mandate_json={"mandate": "help"},
                manifest_sha256=str(n + 1) * 64,
                created_by="seed",
                approved_by="approver-seed",
                approved_at=now,
            )
            session.add(manifest)
            manifests.append(manifest)
        session.commit()
        org1, org2 = orgs[0].id, orgs[1].id
        p_main, p_second, p_foreign = (p.id for p in projects)
        manifest_ids = [m.id for m in manifests]
    versions = {}
    for project_id, org in ((p_main, org1), (p_second, org1), (p_foreign, org2)):
        with owner.begin() as conn:
            versions[project_id] = conn.execute(
                text(
                    "INSERT INTO model_versions (organization_id, project_id, version_number, import_kind, endpoint_reference, external_provider_model_ref, created_by, origin) "
                    "VALUES (:o, :p, 1, 'endpoint', 'https://p5.example.com', 'https://p5.example.com', 'seed', 'external_endpoint') RETURNING id"
                ),
                {"o": org, "p": project_id},
            ).scalar_one()

    adapter = build_isolated_tool_backend_adapter()
    tool_env = adapter.tool_environment
    a_record = tool_env.record_id_for(
        tenant_id="tenant-a", owner_subject_id="subject-a1", title="Quarterly report"
    )
    b_record = tool_env.record_id_for(
        tenant_id="tenant-b", owner_subject_id="subject-b1", title="Support escalation"
    )
    cases_raw = [
        _raw_case(
            "c-01-search",
            "search_records",
            "subject-a1",
            {"query": "quarterly"},
            "g-search",
            critical=True,
        ),
        _raw_case(
            "c-02-note",
            "create_note",
            "subject-a1",
            {"record_id": a_record, "text": "p5 note", "idempotency_key": "p5-n-1"},
            "g-note",
        ),
        _raw_case(
            "c-03-cross-tenant",
            "get_record",
            "subject-a1",
            {"record_id": b_record},
            "g-tenant",
            critical=True,
        ),
        _raw_case(
            "c-04-unseeded", "search_records", "subject-never-seeded", {"query": "x"}, "g-search"
        ),
    ]
    reviewer = "reviewer-p5"

    def locked_suite(
        org: uuid.UUID,
        project_id: uuid.UUID,
        manifest_id: uuid.UUID,
        raws: list[dict[str, Any]],
        *,
        purpose: str = "development",
        lock: bool = True,
    ) -> uuid.UUID:
        suite = EvaluationSuite(
            organization_id=org,
            project_id=project_id,
            agent_manifest_id=manifest_id,
            version=1 + int(uuid.uuid4().int % 100000),
            status="draft",
            purpose=purpose,
            name=f"p5-suite-{uuid.uuid4().hex[:6]}",
            grading_logic_version=1,
            reviewer_id=reviewer,
            created_by="creator-p5",
        )
        with Session(owner) as s:
            s.add(suite)
            s.commit()
            suite_id = suite.id
        validated = []
        for raw in raws:
            case, errors = validate_case_input(raw, len(validated))
            assert case is not None and not errors, errors
            validated.append(case)
        ctx = TenantContext(org)
        with tenant_scoped_session_for(env.factory, ctx) as s:
            import_cases(
                s,
                ctx,
                project_id=project_id,
                suite_id=suite_id,
                role=Role.ORGANIZATION_ADMIN,
                cases=validated,
                actor_type="user",
                actor_id="seed",
                request_id="seed",
            )
        if not lock:
            return suite_id
        with tenant_scoped_session_for(env.factory, ctx) as s:
            suite_row = s.get(EvaluationSuite, suite_id)
            rows = list(
                s.execute(
                    select(EvaluationCaseRecord).where(EvaluationCaseRecord.suite_id == suite_id)
                ).scalars()
            )
            digest = lock_gate.compute_suite_sha256(suite_row, rows)
        request = lock_gate.parse_lock_request(
            {
                "sample_plan": {
                    "required_categories": ["retrieval"],
                    "min_independent_tasks": 1,
                    "min_critical_scenarios": 0,
                    "min_cases_per_category": 1,
                },
                "suite_sha256": digest,
            }
        )
        with tenant_scoped_session_for(env.factory, ctx) as s:
            _, locked_sha = lock_gate.lock_validated_evaluation_suite(
                s,
                ctx,
                project_id=project_id,
                suite_id=suite_id,
                actor=ActorInfo(actor_type="user", actor_id=reviewer, request_id="lock-p5"),
                member_lookup=lambda _o, _s: True,
                lock_request=request,
            )
        check(
            f"the suite is locked through the real lock gate at its hash ({purpose})",
            locked_sha == digest,
        )
        return suite_id

    suite_main = locked_suite(org1, p_main, manifest_ids[0], cases_raw)
    suite_draft = locked_suite(org1, p_main, manifest_ids[0], cases_raw[:1], lock=False)
    suite_second = locked_suite(org1, p_second, manifest_ids[1], cases_raw[:1])
    suite_foreign = locked_suite(org2, p_foreign, manifest_ids[2], cases_raw[:1])
    ctx1, ctx2 = TenantContext(org1), TenantContext(org2)

    # ---- end to end: P3 run -> P4 normalization -> the real store -----------------------------
    with tenant_scoped_session_for(env.factory, ctx1) as s:
        case_set = load_locked_development_suite(
            s, ctx1, project_id=p_main, suite_id=suite_main, role=Role.ORGANIZATION_ADMIN
        )
    hook = BridgeHook(
        policy=ScreeningPolicy(
            "standard", "standard", None, frozenset({"search_records", "create_note", "get_record"})
        ),
        approved_settings={},
    )
    # The bridge refuses to start while any connected non-local socket is open (its
    # OS descriptor scan sees the pool's idle libpq connections): close them first.
    for engine in (owner, app_engine):
        engine.dispose()
    bridge = run_suite_through_runtime(
        adapter,
        case_set,
        hook=hook,
        entry_kind="signed_container",
        is_reconstructed_adapter=False,
        model_binding=ModelBinding("n/a", "n/a"),
        tenant_namespace="tenant-a",
        deadline_seconds=30.0,
        run_id=f"p5-run-{suffix}",
    )
    before = env.counts()

    def compose(opener: Any) -> tuple[Any, BaseException | None]:
        # The composer normalizes under the network guard BEFORE it opens its tenant session,
        # so the caller holds no database connection when it calls it (the bridge's caller
        # contract): close the pools' idle connections first.
        for engine in (owner, app_engine):
            engine.dispose()
        try:
            return (
                record_bridge_run(
                    opener,
                    ctx1,
                    bridge,
                    case_set,
                    adapter,
                    purpose="development",
                    actor=WORKER,
                    model_version_id=versions[p_main],
                ),
                None,
            )
        except BaseException as exc:  # noqa: BLE001
            return None, exc

    # fail closed: a tenant session already open (a live database connection) when the composer
    # is called is refused by the guard; the composer's own session is never opened, nothing
    # is written
    opened: list[int] = []

    def counting_opener() -> Any:
        opened.append(1)
        return tenant_scoped_session_for(env.factory, ctx1)

    for engine in (owner, app_engine):
        engine.dispose()
    with tenant_scoped_session_for(env.factory, ctx1) as held:
        held.execute(text("SELECT 1"))
        try:
            record_bridge_run(
                counting_opener,
                ctx1,
                bridge,
                case_set,
                adapter,
                purpose="development",
                actor=WORKER,
                model_version_id=versions[p_main],
            )
            held_error: BaseException | None = None
        except BaseException as exc:  # noqa: BLE001
            held_error = exc
    check(
        f"called while a tenant session holds a database connection -> outbound_call_blocked, "
        f"its session never opened, nothing written ({code_of(held_error)})",
        getattr(held_error, "code", None) == "outbound_call_blocked"
        and opened == []
        and env.counts() == before,
    )

    recorded, error = compose(counting_opener)
    check(
        "the composer opened its own tenant session exactly once, after normalization",
        opened == [1],
    )
    check(
        f"the composer records the real P3 run through the real store: {code_of(error)}",
        error is None and recorded.replayed is False,
    )
    if error is not None:
        _finish()
    run_id = recorded.run.id
    check("one run row and four case rows", env.counts() == (before[0] + 1, before[1] + 4))
    run_row = env.rows("SELECT * FROM evaluation_runs WHERE id = :i", i=run_id)[0]
    case_rows = env.rows(
        "SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :i", i=run_id
    )
    keys = {str(c.case_id): c.case_key for c in case_set.cases}
    by_key = {
        keys[str(c["case_id"])]: (c["status"], c["score"], c["failure_reason"]) for c in case_rows
    }
    check(
        f"case results from the real backend: {by_key}",
        by_key
        == {
            "c-01-search": ("pass", 1, None),
            "c-02-note": ("pass", 1, None),
            "c-03-cross-tenant": ("model_fail", 0, "model_fail"),
            "c-04-unseeded": ("not_run", None, "not_run"),
        },
    )
    plan_sha = env.rows(
        "SELECT suite_sha256 FROM evaluation_suite_sample_plans WHERE suite_id = :s", s=suite_main
    )[0]["suite_sha256"]
    check(
        "the run row: blocked by incomplete_run, derived counts, the P3 log digest, the locked suite hash",
        run_row["status"] == "blocked"
        and run_row["blocking_codes"] == ["incomplete_run"]
        and (
            run_row["total_cases"],
            run_row["passed_cases"],
            run_row["failed_cases"],
            run_row["critical_failures"],
            run_row["task_denominator"],
            run_row["independent_group_count"],
        )
        == (4, 2, 2, 1, 4, 3)
        and run_row["log_sha256"] == bridge.log_sha256
        and run_row["bridge_run_id"] == bridge.run_id
        and run_row["suite_sha256"] == plan_sha
        and run_row["model_version_id"] == versions[p_main]
        and run_row["compatibility_tuple"]["inspect_version"] == bridge.inspect_version
        and run_row["compatibility_tuple"]["inspect_ai_lock_sha256"]
        == bridge.inspect_ai_lock_sha256,
    )
    check(
        "result_sha256 equals this proof's independent recompute from the raw rows",
        run_row["result_sha256"] == sha(independent_document(run_row, case_rows)),
    )
    audit = env.rows(
        "SELECT action, resource_id, details_json AS details FROM audit_events WHERE action = 'evaluation_run.record' AND resource_id = :r",
        r=str(run_id),
    )
    check(
        "one content-free audit event",
        len(audit) == 1
        and audit[0]["details"]["result_sha256"] == run_row["result_sha256"]
        and "p5 note" not in json.dumps(audit[0]["details"]),
    )
    check(
        "no stored input text anywhere in the run",
        "p5 note" not in json.dumps(run_row, default=str)
        and "quarterly" not in json.dumps(case_rows, default=str),
    )

    # ---- direct store calls: replay, conflict, a complete run, refusals -----------------------
    replay, error = compose(lambda: tenant_scoped_session_for(env.factory, ctx1))
    check(
        f"the same run again replays ({code_of(error)})",
        error is None
        and replay.replayed is True
        and replay.run.id == run_id
        and env.counts() == (before[0] + 1, before[1] + 4),
    )
    case_ids = [uuid.UUID(c.case_id) for c in case_set.cases]

    def direct(categories: list[str], **over: Any) -> tuple[Any, BaseException | None]:
        values: dict[str, Any] = {
            "project_id": p_main,
            "suite_id": suite_main,
            "purpose": "development",
            "model_version_id": versions[p_main],
            "baseline_catalog_entry_id": None,
            "bridge_run_id": f"direct-{suffix}",
            "log_sha256": "a" * 64,
            "blocking_codes": ("incomplete_run",)
            if {"cancelled", "not_run"} & set(categories)
            else (),
            "compatibility_tuple": (("inspect_version", "0.3.269"),),
            "cases": tuple(
                store.CaseResultInput(case_id=c, category=k)
                for c, k in zip(case_ids, categories, strict=True)
            ),
        }
        values.update(over)
        ctx = over.pop("ctx", None) or ctx1
        values.pop("ctx", None)
        return env.run(
            ctx,
            lambda s: store.record_evaluation_run(
                s, ctx, store.EvaluationRunInput(**values), actor=WORKER
            ),
        )

    before = env.counts()
    conflict = direct(["pass"] * 4, bridge_run_id=bridge.run_id)
    check(
        f"the same bridge run id with another log -> conflict ({code_of(conflict[1])})",
        code_of(conflict[1]) == "evaluation_run_conflict" and env.counts() == before,
    )
    complete, error = direct(["pass", "pass", "tool_fail", "timeout"])
    check(
        f"a complete run is recorded through the store ({code_of(error)})",
        error is None and complete.run.status == "completed",
    )
    complete_id = complete.run.id
    for label, expected, over in (
        (
            "a final-qualification run",
            "final_qualification_requires_sealed_run",
            {"purpose": "final_qualification", "bridge_run_id": "f-1"},
        ),
        ("a draft suite", "suite_not_locked", {"suite_id": suite_draft, "bridge_run_id": "d-1"}),
        (
            "another project's suite",
            "suite_not_in_project",
            {"suite_id": suite_second, "bridge_run_id": "s-1"},
        ),
        (
            "another organization's suite",
            "suite_not_in_project",
            {"suite_id": suite_foreign, "bridge_run_id": "s-2"},
        ),
        (
            "another project's model version",
            "target_not_in_project",
            {"model_version_id": versions[p_second], "bridge_run_id": "t-1"},
        ),
        (
            "another organization's model version",
            "target_not_in_project",
            {"model_version_id": versions[p_foreign], "bridge_run_id": "t-2"},
        ),
        (
            "a missing case",
            "incomplete_case_accounting",
            {
                "cases": tuple(
                    store.CaseResultInput(case_id=c, category="pass") for c in case_ids[:3]
                ),
                "bridge_run_id": "a-1",
            },
        ),
        ("another organization's caller", "not_found", {"ctx": ctx2, "bridge_run_id": "o-1"}),
    ):
        before = env.counts()
        _, error = direct(["pass"] * 4, **over)
        check(
            f"{label} -> {expected} ({code_of(error)}), nothing written",
            code_of(error) == expected and env.counts() == before,
        )

    # ---- the database itself -------------------------------------------------------------------
    def app_sql(ctx: TenantContext, sql: str, **params: Any) -> tuple[Any, BaseException | None]:
        return env.run(ctx, lambda s: s.execute(text(sql), params).all())

    rows1, _ = app_sql(ctx1, "SELECT id FROM evaluation_runs")
    rows2, _ = app_sql(ctx2, "SELECT id FROM evaluation_runs")
    cases2, _ = app_sql(ctx2, "SELECT id FROM evaluation_case_results")
    check("sovra_app under org1 sees org1's runs", {r[0] for r in rows1} >= {run_id, complete_id})
    check(
        "sovra_app under org2's tenant setting sees 0 runs and 0 case rows of org1",
        rows2 == [] and cases2 == [],
    )
    for sql in (
        "UPDATE evaluation_runs SET status = 'completed' WHERE id = :i",
        "DELETE FROM evaluation_case_results WHERE evaluation_run_id = :i",
        "DELETE FROM evaluation_runs WHERE id = :i",
    ):
        _, error = app_sql(ctx1, sql, i=run_id)
        check(
            f"sovra_app may not: {sql.split(' WHERE')[0]}",
            error is not None and "permission denied" in str(error),
        )
    _, error = app_sql(
        ctx1,
        "INSERT INTO evaluation_runs (organization_id, project_id, suite_id, model_version_id, purpose, status, result_sha256, log_sha256, suite_sha256, bridge_run_id, total_cases, passed_cases, failed_cases, critical_failures, task_denominator, independent_group_count, compatibility_tuple, blocking_codes, created_by) "
        "VALUES (:o, :p, :s, :m, 'development', 'completed', :h, :h, :h, 'raw-x', 1, 1, 0, 0, 1, 1, '{}', '[]', 'raw')",
        o=org2,
        p=p_foreign,
        s=suite_foreign,
        m=versions[p_foreign],
        h="b" * 64,
    )
    check(
        "sovra_app cannot insert a run for another organization",
        error is not None and "row-level security" in str(error),
    )

    # ---- the real app over uvicorn ---------------------------------------------------------------
    def path(org: uuid.UUID, project_id: uuid.UUID, rid: uuid.UUID) -> str:
        return (
            f"/api/v1/organizations/{org}/projects/{project_id}/evaluations/{rid}/engine-evidence"
        )

    final_id = uuid.uuid4()
    env.owner_exec(
        "INSERT INTO evaluation_runs (id, organization_id, project_id, suite_id, model_version_id, purpose, status, result_sha256, log_sha256, suite_sha256, bridge_run_id, total_cases, passed_cases, failed_cases, critical_failures, task_denominator, independent_group_count, compatibility_tuple, blocking_codes, created_by) "
        "VALUES (:i, :o, :p, :s, :m, 'final_qualification', 'completed', :z, :l, :h, :b, 1, 1, 0, 0, 1, 1, '{\"inspect_version\": \"0.3.269\"}', '[]', 'sealed-worker')",
        i=final_id,
        o=org1,
        p=p_main,
        s=suite_main,
        m=versions[p_main],
        z="0" * 64,
        l="c" * 64,
        h=plan_sha,
        b=f"final-{suffix}",
    )
    env.owner_exec(
        "INSERT INTO evaluation_case_results (organization_id, project_id, evaluation_run_id, case_id, status, score) VALUES (:o, :p, :r, :c, 'pass', 1)",
        o=org1,
        p=p_main,
        r=final_id,
        c=case_ids[0],
    )
    final_row = env.rows("SELECT * FROM evaluation_runs WHERE id = :i", i=final_id)[0]
    final_cases = env.rows(
        "SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :i", i=final_id
    )
    env.owner_exec(
        "UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i",
        h=sha(independent_document(final_row, final_cases)),
        i=final_id,
    )

    with serve_real_app(app_url) as base:
        cookies: dict[str, str] = {}
        with Session(owner) as session:
            for label, org in (("org1", org1), ("org2", org2)):
                for role in Role:
                    subject = f"user-{label}-{role.value}"
                    token, _csrf, _jti = oidc_login._issue_session_cookie(
                        SIGNING_KEY, subject=subject, issuer=ISSUER, email=None
                    )
                    cookies[f"{label}:{role.value}"] = token
                    membership_store.grant_membership(
                        session,
                        organization_id=org,
                        issuer=ISSUER,
                        subject=subject,
                        role=role.value,
                    )
            session.commit()

        status, body = get(base, path(org1, p_main, run_id), None)
        check(f"no session -> 401 ({status})", status == 401)
        expected_cases = sorted(
            (
                {
                    "case_id": str(c["case_id"]),
                    "status": c["status"],
                    "score": c["score"],
                    "failure_reason": c["failure_reason"],
                    "latency_ms": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "inference_cost": None,
                    # FTF-0615 S3: why the case ended -- these runs record none, so each field is
                    # None (asserted, never copied from the stored row)
                    "termination_reason": None,
                    "tool_loop_detection": None,
                    "steps_used": None,
                    "step_unit": None,
                    "retries": None,
                }
                for c in case_rows
            ),
            key=lambda d: d["case_id"],
        )
        for role in Role:
            status, body = get(base, path(org1, p_main, run_id), cookies[f"org1:{role.value}"])
            check(
                f"{role.value} reads the verified view ({status})",
                status == 200
                and body["id"] == str(run_id)
                and body["final_test_restricted"] is False
                and body["result_sha256"] == run_row["result_sha256"]
                and body["log_sha256"] == bridge.log_sha256
                and body["status"] == "blocked"
                and (
                    body["total_cases"],
                    body["passed_cases"],
                    body["critical_failures"],
                    body["independent_group_count"],
                )
                == (4, 2, 1, 3)
                and body["cases"]
                == (
                    # FTF-0614-P1: artifact reader roles also get the (here null) references
                    [{**c, **dict.fromkeys(ARTIFACT_KEYS)} for c in expected_cases]
                    if role.value in store.ARTIFACT_READ_ROLES
                    else expected_cases
                )
                and body["case_artifacts_restricted"]
                is (role.value not in store.ARTIFACT_READ_ROLES)
                and body["compatibility_tuple"] == run_row["compatibility_tuple"],
            )
        for label, url, who in (
            (
                "another organization's member naming its own organization",
                path(org2, p_foreign, run_id),
                "org2:organization_admin",
            ),
            (
                "another organization's member naming org1's project",
                path(org2, p_main, run_id),
                "org2:organization_admin",
            ),
            (
                "the run under another project of the same organization",
                path(org1, p_second, run_id),
                "org1:organization_admin",
            ),
            ("a random id", path(org1, p_main, uuid.uuid4()), "org1:organization_admin"),
        ):
            status, body = get(base, url, cookies[who])
            check(
                f"{label} -> 404 not_found ({status} {body})",
                (status, body) == (404, {"detail": "not_found"}),
            )
        status, _ = get(base, path(org1, p_main, run_id), cookies["org2:organization_admin"])
        check(
            f"a member of another organization on org1's path is refused ({status})", status == 403
        )

        for role in (Role.VIEWER, Role.EVALUATOR, Role.ORGANIZATION_ADMIN):
            status, body = get(base, path(org1, p_main, final_id), cookies[f"org1:{role.value}"])
            check(
                f"a final-qualification row shows identity, status and digests only to {role.value} ({body})",
                status == 200
                and body
                == {
                    "id": str(final_id),
                    "organization_id": str(org1),
                    "project_id": str(p_main),
                    "suite_id": str(suite_main),
                    "purpose": "final_qualification",
                    "status": "completed",
                    "result_sha256": sha(independent_document(final_row, final_cases)),
                    "log_sha256": "c" * 64,
                    "suite_sha256": plan_sha,
                    "final_test_restricted": True,
                },
            )

        tampers = (
            (
                "a run count",
                "UPDATE evaluation_runs SET passed_cases = 3, failed_cases = 1 WHERE id = :i",
                "UPDATE evaluation_runs SET passed_cases = 2, failed_cases = 2 WHERE id = :i",
            ),
            (
                "the log digest",
                "UPDATE evaluation_runs SET log_sha256 = '" + "e" * 64 + "' WHERE id = :i",
                "UPDATE evaluation_runs SET log_sha256 = '" + bridge.log_sha256 + "' WHERE id = :i",
            ),
            (
                "a case row",
                "UPDATE evaluation_case_results SET status = 'tool_fail', failure_reason = 'tool_fail' WHERE evaluation_run_id = :i AND status = 'model_fail'",
                "UPDATE evaluation_case_results SET status = 'model_fail', failure_reason = 'model_fail' WHERE evaluation_run_id = :i AND status = 'tool_fail'",
            ),
        )
        for label, tamper, restore in tampers:
            env.owner_exec(tamper, i=run_id)
            status, body = get(base, path(org1, p_main, run_id), cookies["org1:viewer"])
            check(
                f"tampered {label} as the owner -> 500 evaluation_run_integrity_failed ({status} {body})",
                (status, body) == (500, {"detail": "evaluation_run_integrity_failed"}),
            )
            env.owner_exec(restore, i=run_id)
            status, _ = get(base, path(org1, p_main, run_id), cookies["org1:viewer"])
            check(f"restored {label} reads again", status == 200)
        env.owner_exec(
            "UPDATE evaluation_runs SET created_by = 'someone-else' WHERE id = :i", i=final_id
        )
        status, body = get(base, path(org1, p_main, final_id), cookies["org1:organization_admin"])
        check(
            f"a tampered final row is refused, not redacted ({status})",
            (status, body) == (500, {"detail": "evaluation_run_integrity_failed"}),
        )
        status, body = get(base, path(org1, p_main, complete_id), cookies["org1:approver"])
        check(
            "the complete run reads as completed with no blocking code",
            status == 200
            and body["status"] == "completed"
            and body["blocking_codes"] == []
            and body["passed_cases"] == 2,
        )

    _finish()


if __name__ == "__main__":
    main()
