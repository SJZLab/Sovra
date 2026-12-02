#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0614-P1 -- real-service proof of evaluation case artifact references.

Real services: PostgreSQL 16 (migration owner + the restricted `sovra_app` role, row-level
security) and the SeaweedFS S3 API (the compose `s3` service, booted here when nothing answers),
through the certified FTF-R017 `S3Client`.

Proves, end to end:

  - alembic upgrade / downgrade to the previous revision by name / upgrade; one head with this
    migration on its chain; the four nullable columns
    and three CHECK constraints exist; row-level security is still ENABLE + FORCE and `sovra_app`
    still holds SELECT and INSERT only on `evaluation_case_results`;
  - `write_case_artifact` writes a raw output and a tool trace to SeaweedFS under
    `organizations/<org>/evaluation-case-artifacts/<case>/`, encrypted with SSE-C: a GET without
    the customer key and a GET with another key are refused by the store, the stored bytes are
    returned only with the key and hash to the reference's digest;
  - the store, as `sovra_app` under the tenant context, records the run with those references;
    the stored row holds the reference and digest only, and `result_sha256` covers them;
  - the database refuses, as the migration owner (bypassing the store): another organization's
    prefix, another case's prefix, free text, a reference without its digest, a malformed digest,
    a reference on a `not_run` case; `sovra_app` cannot UPDATE a reference; organization 2 reads
    none of organization 1's case rows;
  - the store refuses a reference under another organization's prefix and writes nothing;
  - the engine-evidence view serves the references to evaluator / ml_engineer / workspace_admin /
    organization_admin, not to approver / viewer, and never for a final_qualification run;
    an owner-level change of a stored reference is `evaluation_run_integrity_failed`.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0614_p1_case_artifacts.py
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import secrets
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.evaluation import case_artifact_writer as writer  # noqa: E402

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
from app.services.storage_semantics_client import S3Client, S3Error  # noqa: E402
from app.target_connectors.agent_manifest_schema import AgentManifest  # noqa: E402
from app.target_connectors.target_application_connection_schema import (  # noqa: E402
    TargetApplicationConnection,
)
from app.target_connectors.target_source_snapshot_schema import TargetSourceSnapshot  # noqa: E402

CID = "FTF-0614-P1"
FAILURES: list[str] = []
CHECKS = [0]
# the one place the chain position lives (rechained when main gains a migration first)
REVISION = "0049_evaluation_case_artifacts"
DOWN_REVISION = "0048_review_export_binding"
WORKER = store.EvaluationRunActor("worker", "evaluation-worker", "evaluator", "req-0614-p1")
KEYS = {f"{k}_{p}" for k in ("raw_output", "tool_trace") for p in ("uri", "sha256")}


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} case artifacts real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} case artifacts real proof: all {CHECKS[0]} checks passed")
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
        check=False,
    )


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except store.EvaluationRunError as exc:
        return exc.code
    except writer.CaseArtifactError as exc:
        return exc.code
    except DBAPIError as exc:
        return f"db:{type(exc.orig).__name__}"
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def _raw_case(key: str, group: str, critical: bool = False) -> dict[str, Any]:
    return {
        "case_key": key,
        "category": "retrieval",
        "severity": "critical" if critical else "high",
        "critical": critical,
        "language": "en",
        "group_key": group,
        "input_json": {
            "tool_name": "search_records",
            "subject_id": "subject-a1",
            "arguments": {"query": key},
        },
        "expected_json": {"expect": "anything"},
        "grader_type": "tool_name",
    }


def seed(owner: Any, factory: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme A {suffix}", slug=f"acme-a-{suffix}"),
            Organization(name=f"Globex A {suffix}", slug=f"globex-a-{suffix}"),
        ]
        session.add_all(orgs)
        session.flush()
        workspaces = [Workspace(organization_id=o.id, name="Main", slug="main") for o in orgs]
        session.add_all(workspaces)
        session.flush()
        projects = [
            Project(
                organization_id=o.id,
                workspace_id=w.id,
                name=f"p-{i}",
                project_type="agentic_product",
                status="active",
                security_profile="standard",
                row_version=1,
                created_by="seed",
            )
            for i, (o, w) in enumerate(zip(orgs, workspaces, strict=True))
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
                repository_identity=f"org/a-{n}",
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
        out = {
            "org1": orgs[0].id,
            "org2": orgs[1].id,
            "p1": projects[0].id,
            "p2": projects[1].id,
            "m1": manifests[0].id,
        }
    with owner.begin() as conn:
        out["v1"] = conn.execute(
            text(
                "INSERT INTO model_versions (organization_id, project_id, version_number, import_kind, endpoint_reference, external_provider_model_ref, created_by, origin) VALUES (:o, :p, 1, 'endpoint', 'https://a.example.com', 'https://a.example.com', 'seed', 'external_endpoint') RETURNING id"
            ),
            {"o": out["org1"], "p": out["p1"]},
        ).scalar_one()
    suite = EvaluationSuite(
        organization_id=out["org1"],
        project_id=out["p1"],
        agent_manifest_id=out["m1"],
        version=1,
        status="draft",
        purpose="development",
        name=f"a-suite-{suffix}",
        grading_logic_version=1,
        reviewer_id="reviewer-a",
        created_by="creator-a",
    )
    with Session(owner) as s:
        s.add(suite)
        s.commit()
        out["suite"] = suite.id
    ctx = TenantContext(out["org1"])
    validated = []
    for raw in (
        _raw_case("c-01", "g1"),
        _raw_case("c-02", "g2"),
        _raw_case("c-03", "g3", critical=True),
    ):
        case, errors = validate_case_input(raw, len(validated))
        assert case is not None and not errors, errors
        validated.append(case)
    with tenant_scoped_session_for(factory, ctx) as s:
        import_cases(
            s,
            ctx,
            project_id=out["p1"],
            suite_id=out["suite"],
            role=Role.ORGANIZATION_ADMIN,
            cases=validated,
            actor_type="user",
            actor_id="seed",
            request_id="seed",
        )
    with tenant_scoped_session_for(factory, ctx) as s:
        rows = list(
            s.execute(
                select(EvaluationCaseRecord).where(EvaluationCaseRecord.suite_id == out["suite"])
            ).scalars()
        )
        digest = lock_gate.compute_suite_sha256(s.get(EvaluationSuite, out["suite"]), rows)
        out["cases"] = {r.case_key: r.id for r in rows}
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
    with tenant_scoped_session_for(factory, ctx) as s:
        lock_gate.lock_validated_evaluation_suite(
            s,
            ctx,
            project_id=out["p1"],
            suite_id=out["suite"],
            actor=ActorInfo(actor_type="user", actor_id="reviewer-a", request_id="lock-a"),
            member_lookup=lambda _o, _s: True,
            lock_request=request,
        )
    return out


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    # Downgrade by name, not "-1": later migrations may sit on top of this one.
    done = _alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    done = _alembic(["downgrade", DOWN_REVISION], migration_url)
    check(f"alembic downgrade {DOWN_REVISION} runs cleanly\n{done.stderr}", done.returncode == 0)
    with create_engine(migration_url).connect() as conn:
        gone = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'evaluation_case_results' AND column_name LIKE '%\\_uri'"
            )
        ).scalar_one()
    check("the downgrade drops the reference columns", gone == 0)
    done = _alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly again\n{done.stderr}", done.returncode == 0)
    heads = _alembic(["heads"], migration_url)
    history = _alembic(["history"], migration_url)
    check(
        f"exactly one head, with {REVISION} on its chain ({heads.stdout.strip()})",
        heads.stdout.count("(head)") == 1
        and f"{DOWN_REVISION} -> {REVISION} " in history.stdout
        or f"{DOWN_REVISION} -> {REVISION}," in history.stdout,
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    # ---- catalog ----------------------------------------------------------------------------
    cols = {
        r["column_name"]: r
        for r in rows(
            "SELECT column_name, is_nullable, data_type, character_maximum_length FROM information_schema.columns WHERE table_name = 'evaluation_case_results'"
        )
    }
    for name, length in (
        ("raw_output_uri", 512),
        ("raw_output_sha256", 64),
        ("tool_trace_uri", 512),
        ("tool_trace_sha256", 64),
    ):
        c = cols.get(name, {})
        check(
            f"column {name} is a nullable varchar({length})",
            c.get("is_nullable") == "YES" and c.get("character_maximum_length") == length,
        )
    constraints = {
        r["conname"]
        for r in rows(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'evaluation_case_results'::regclass AND contype = 'c'"
        )
    }
    check(
        "the three case-artifact checks exist",
        {
            "ck_evaluation_case_results_raw_output_reference",
            "ck_evaluation_case_results_tool_trace_reference",
            "ck_evaluation_case_results_not_run_artifacts",
        }
        <= constraints,
    )
    rls = rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'evaluation_case_results'"
    )[0]
    check(
        "row-level security is still ENABLE + FORCE",
        rls == {"relrowsecurity": True, "relforcerowsecurity": True},
    )
    grants = {
        r["privilege_type"]
        for r in rows(
            "SELECT privilege_type FROM information_schema.role_table_grants WHERE table_name = 'evaluation_case_results' AND grantee = 'sovra_app'"
        )
    }
    check(
        f"sovra_app still holds SELECT and INSERT only ({sorted(grants)})",
        grants == {"SELECT", "INSERT"},
    )
    col_grants = rows(
        "SELECT privilege_type FROM information_schema.column_privileges WHERE table_name = 'evaluation_case_results' AND grantee = 'sovra_app' AND privilege_type = 'UPDATE'"
    )
    check("sovra_app has no column-level UPDATE", col_grants == [])

    # ---- object store -------------------------------------------------------------------------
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
    key = secrets.token_bytes(32)
    env = {
        "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
        "SOVRA_EVALUATION_S3_BUCKET": bucket,
        "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
        "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(key).decode(),
        "SOVRA_EVALUATION_S3_REGION": endpoint.region,
    }
    storage = writer.CaseArtifactStorage.from_env(env)
    client = storage.client()

    w = seed(owner, factory)
    org1, org2, cases = w["org1"], w["org2"], w["cases"]
    c1, c2, c3 = cases["c-01"], cases["c-02"], cases["c-03"]
    bridge_run_id = f"a-run-{uuid.uuid4().hex[:8]}"
    run_key = writer.artifact_run_key(w["p1"], bridge_run_id)
    raw_doc = {
        "model_turns": [
            {
                "role": "assistant",
                "content": "the quarterly report is ready",
                "input_tokens": 12,
                "output_tokens": 7,
            }
        ]
    }
    trace_doc = {
        "steps": [
            {
                "type": "tool_call",
                "name": "search_records",
                "arguments": {"query": "quarterly"},
                "result": {"records": []},
                "elapsed_ms": 3,
            }
        ]
    }
    raw_ref = writer.write_case_artifact(
        storage,
        organization_id=org1,
        case_id=c1,
        run_key=run_key,
        kind="raw_output",
        document=raw_doc,
    )
    trace_ref = writer.write_case_artifact(
        storage,
        organization_id=org1,
        case_id=c1,
        run_key=run_key,
        kind="tool_trace",
        document=trace_doc,
    )
    raw2 = writer.write_case_artifact(
        storage,
        organization_id=org1,
        case_id=c2,
        run_key=run_key,
        kind="raw_output",
        document={"model_turns": []},
    )
    object_key = f"organizations/{org1}/evaluation-case-artifacts/{c1}/{run_key}.raw_output.json"
    check(
        "the reference is the tenant-prefixed key in the evaluation bucket",
        raw_ref.uri == f"s3://{bucket}/{object_key}",
    )
    body = writer.read_case_artifact(storage, raw_ref, organization_id=org1)
    check(
        "the stored object is returned only with the key, and hashes to the reference digest",
        hashlib.sha256(body).hexdigest() == raw_ref.sha256 and b"quarterly report" in body,
    )
    check(
        "a GET without the SSE-C key is refused by SeaweedFS (encrypted at rest)",
        code_of(lambda: client.get_object(bucket, object_key)) is not None
        and isinstance(_err(lambda: client.get_object(bucket, object_key)), S3Error),
    )
    other = writer.CaseArtifactStorage(
        storage.endpoint, storage.credentials, bucket, secrets.token_bytes(32)
    )
    check(
        "a GET with another SSE-C key is refused",
        code_of(lambda: writer.read_case_artifact(other, raw_ref, organization_id=org1))
        == writer.CODE_STORAGE_UNAVAILABLE,
    )
    check(
        "a reference read as organization 2 is refused before any call",
        code_of(lambda: writer.read_case_artifact(storage, raw_ref, organization_id=org2))
        == writer.CODE_INVALID_REQUEST,
    )
    check(
        "a wrong digest is verify_failed against the real object",
        code_of(
            lambda: writer.read_case_artifact(
                storage, store.ArtifactReference(raw_ref.uri, "0" * 64), organization_id=org1
            )
        )
        == writer.CODE_VERIFY_FAILED,
    )

    # ---- the store as sovra_app -----------------------------------------------------------------
    ctx1, ctx2 = TenantContext(org1), TenantContext(org2)

    def run_input(
        refs: dict[uuid.UUID, dict[str, Any]],
        bridge: str = bridge_run_id,
        categories: dict[uuid.UUID, str] | None = None,
    ) -> store.EvaluationRunInput:
        cats = categories or {c1: "pass", c2: "model_fail", c3: "pass"}
        return store.EvaluationRunInput(
            project_id=w["p1"],
            suite_id=w["suite"],
            purpose="development",
            model_version_id=w["v1"],
            baseline_catalog_entry_id=None,
            bridge_run_id=bridge,
            log_sha256="a" * 64,
            blocking_codes=("incomplete_run",) if "not_run" in cats.values() else (),
            compatibility_tuple=(("inspect_version", "0.3.269"),),
            cases=tuple(
                store.CaseResultInput(case_id=c, category=k, **refs.get(c, {}))
                for c, k in cats.items()
            ),
        )

    def record(data: store.EvaluationRunInput, ctx: TenantContext = ctx1) -> Any:
        with tenant_scoped_session_for(factory, ctx) as s:
            return store.record_evaluation_run(s, ctx, data, actor=WORKER, artifact_bucket=bucket)

    def count() -> int:
        return int(rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"])

    foreign = store.ArtifactReference(raw_ref.uri.replace(str(org1), str(org2)), raw_ref.sha256)
    before = count()
    check(
        "the store refuses another organization's prefix",
        code_of(lambda: record(run_input({c1: {"raw_output": foreign}})))
        == "invalid_evaluation_run",
    )
    check("... and writes nothing", count() == before)
    recorded = record(
        run_input({c1: {"raw_output": raw_ref, "tool_trace": trace_ref}, c2: {"raw_output": raw2}})
    )
    run_id = recorded.run.id
    stored = {
        r["case_id"]: r
        for r in rows(
            "SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :r", r=run_id
        )
    }
    check(
        "case 1 stores both references and digests, as written",
        (
            stored[c1]["raw_output_uri"],
            stored[c1]["raw_output_sha256"],
            stored[c1]["tool_trace_uri"],
            stored[c1]["tool_trace_sha256"],
        )
        == (raw_ref.uri, raw_ref.sha256, trace_ref.uri, trace_ref.sha256),
    )
    check("case 3 stores no reference", all(stored[c3][k] is None for k in KEYS))
    check("no column holds the model's text", "quarterly report" not in repr(stored))
    with owner.connect() as conn:
        run_obj = Session(bind=conn).get(store.EvaluationRun, run_id)
        case_objs = list(
            Session(bind=conn)
            .execute(
                select(store.EvaluationCaseResult).where(
                    store.EvaluationCaseResult.evaluation_run_id == run_id
                )
            )
            .scalars()
        )
        check(
            "result_sha256 covers the stored references",
            store.canonical_sha256(store.result_document(run_obj, case_objs))
            == run_obj.result_sha256,
        )

    # ---- the database itself (migration owner, bypassing the store) --------------------------------
    case_row = stored[c3]["id"]

    def owner_update(sql: str, **params: Any) -> Any:
        def go() -> None:
            with owner.begin() as conn:
                conn.execute(text(sql), params)

        return go

    def set_ref(kind: str, value: str | None, sha: str | None, row: Any = case_row) -> Any:
        return owner_update(
            f"UPDATE evaluation_case_results SET {kind}_uri = :u, {kind}_sha256 = :d WHERE id = :i",
            u=value,
            d=sha,
            i=row,
        )

    c3_uri = raw_ref.uri.replace(str(c1), str(c3))
    for kind in ("raw_output", "tool_trace"):
        for label, value, sha in (
            ("another organization's prefix", c3_uri.replace(str(org1), str(org2)), "b" * 64),
            ("another case's prefix", raw_ref.uri, "b" * 64),
            ("free text", "the model said hello", "b" * 64),
            ("a reference without its digest", c3_uri, None),
            ("a digest without its reference", None, "b" * 64),
            ("an upper-case digest", c3_uri, "B" * 64),
            (
                "another resource type",
                c3_uri.replace("evaluation-case-artifacts", "datasets"),
                "b" * 64,
            ),
        ):
            check(
                f"the database refuses {label} ({kind})",
                code_of(set_ref(kind, value, sha)) == "db:CheckViolation",
            )
        check(
            f"the database accepts this case's own prefix ({kind})",
            code_of(set_ref(kind, c3_uri, "b" * 64)) is None,
        )
        set_ref(kind, None, None)()
    nr = rows(
        "SELECT id FROM evaluation_case_results WHERE evaluation_run_id = :r AND case_id = :c",
        r=run_id,
        c=c2,
    )[0]["id"]
    owner_update(
        "UPDATE evaluation_case_results SET raw_output_uri = NULL, raw_output_sha256 = NULL WHERE id = :i",
        i=nr,
    )()
    check(
        "the database refuses a reference on a not_run case",
        code_of(
            owner_update(
                "UPDATE evaluation_case_results SET status = 'not_run', score = NULL, failure_reason = 'not_run', raw_output_uri = :u, raw_output_sha256 = :d WHERE id = :i",
                u=raw2.uri,
                d=raw2.sha256,
                i=nr,
            )
        )
        == "db:CheckViolation",
    )
    owner_update(
        "UPDATE evaluation_case_results SET raw_output_uri = :u, raw_output_sha256 = :d WHERE id = :i",
        u=raw2.uri,
        d=raw2.sha256,
        i=nr,
    )()

    def app_update() -> None:
        with tenant_scoped_session_for(factory, ctx1) as s:
            s.execute(
                text(
                    "UPDATE evaluation_case_results SET raw_output_uri = NULL, raw_output_sha256 = NULL WHERE id = :i"
                ),
                {"i": stored[c1]["id"]},
            )

    check("sovra_app cannot UPDATE a reference", code_of(app_update) == "db:InsufficientPrivilege")
    with tenant_scoped_session_for(factory, ctx2) as s:
        seen = s.execute(
            text("SELECT count(*) FROM evaluation_case_results WHERE evaluation_run_id = :r"),
            {"r": run_id},
        ).scalar_one()
    check("organization 2 reads none of organization 1's case rows (RLS)", seen == 0)

    # ---- the view -------------------------------------------------------------------------------
    def view(role: str | None, rid: uuid.UUID = run_id) -> Any:
        with tenant_scoped_session_for(factory, ctx1) as s:
            return store.get_evaluation_engine_evidence(s, ctx1, w["p1"], rid, role=role)

    for role in Role:
        v = view(role.value)
        case1 = next(c for c in v.get("cases", []) if c["case_id"] == str(c1))
        if role.value in store.ARTIFACT_READ_ROLES:
            check(
                f"{role.value} is served the references",
                case1.get("raw_output_uri") == raw_ref.uri
                and case1.get("tool_trace_sha256") == trace_ref.sha256
                and v["case_artifacts_restricted"] is False,
            )
        else:
            check(
                f"{role.value} is served no reference",
                not KEYS & set(case1) and v["case_artifacts_restricted"] is True,
            )
    other_view = code_of(lambda: _view_as(factory, ctx2, w["p1"], run_id))
    check("organization 2 gets not_found for the run", other_view == "not_found")
    swapped = raw_ref.uri.replace(run_key, "f" * 32)
    owner_update(
        "UPDATE evaluation_case_results SET raw_output_uri = :u WHERE id = :i",
        u=swapped,
        i=stored[c1]["id"],
    )()
    check(
        "an owner-level change of a stored reference is evaluation_run_integrity_failed",
        code_of(lambda: view("evaluator")) == "evaluation_run_integrity_failed",
    )
    owner_update(
        "UPDATE evaluation_case_results SET raw_output_uri = :u WHERE id = :i",
        u=raw_ref.uri,
        i=stored[c1]["id"],
    )()
    check("restored -> served again", code_of(lambda: view("evaluator")) is None)

    # a final_qualification run (written as the owner: the store refuses final runs) with references
    final_bridge = f"final-{uuid.uuid4().hex[:8]}"
    with owner.begin() as conn:
        final_run = conn.execute(
            text(
                "INSERT INTO evaluation_runs (organization_id, project_id, suite_id, model_version_id, purpose, status, result_sha256, log_sha256, suite_sha256, bridge_run_id, total_cases, passed_cases, failed_cases, critical_failures, task_denominator, independent_group_count, compatibility_tuple, blocking_codes, created_by) "
                "SELECT organization_id, project_id, suite_id, model_version_id, 'final_qualification', status, result_sha256, log_sha256, suite_sha256, :b, total_cases, passed_cases, failed_cases, critical_failures, task_denominator, independent_group_count, compatibility_tuple, blocking_codes, created_by FROM evaluation_runs WHERE id = :r RETURNING id"
            ),
            {"b": final_bridge, "r": run_id},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO evaluation_case_results (organization_id, project_id, evaluation_run_id, case_id, status, score, failure_reason, raw_output_uri, raw_output_sha256, tool_trace_uri, tool_trace_sha256) "
                "SELECT organization_id, project_id, :f, case_id, status, score, failure_reason, raw_output_uri, raw_output_sha256, tool_trace_uri, tool_trace_sha256 FROM evaluation_case_results WHERE evaluation_run_id = :r"
            ),
            {"f": final_run, "r": run_id},
        )
        fr = Session(bind=conn).get(store.EvaluationRun, final_run)
        fc = list(
            Session(bind=conn)
            .execute(
                select(store.EvaluationCaseResult).where(
                    store.EvaluationCaseResult.evaluation_run_id == final_run
                )
            )
            .scalars()
        )
        conn.execute(
            text("UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i"),
            {"h": store.canonical_sha256(store.result_document(fr, fc)), "i": final_run},
        )
    for role in Role:
        v = view(role.value, final_run)
        check(
            f"a final_qualification run serves no reference to {role.value}",
            v.get("final_test_restricted") is True and "cases" not in v and "s3://" not in repr(v),
        )

    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    _finish()


def _err(fn: Any) -> BaseException | None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


def _view_as(factory: Any, ctx: TenantContext, project: uuid.UUID, run_id: uuid.UUID) -> Any:
    with tenant_scoped_session_for(factory, ctx) as s:
        return store.get_evaluation_engine_evidence(s, ctx, project, run_id, role="evaluator")


if __name__ == "__main__":
    main()
