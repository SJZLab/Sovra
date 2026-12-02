#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0614-P2 -- real-service proof of the evaluation job runner through the worker entry.

Real services: PostgreSQL 16 (migration owner + the restricted `sovra_app` role the worker uses,
row-level security), the SeaweedFS S3 API (the compose `s3` service, booted when nothing answers),
the pinned Inspect AI, the certified FTF-04A26 adapter over the FTF-1702 reference backend.

Proves, through `python -m workers.evaluation run-development-suite` (`main()`, the same code the
module entry runs), as the app role:

  - a locked development suite runs end to end: exit 0, one EvaluationRun row and one case row per
    case, every case pass, each case's raw output and step trace in the evaluation bucket under the
    organization's prefix, encrypted (a GET without the key is refused), hashing to the digests
    recorded in the row; the trace holds the real dispatch with its arguments and result;
  - the engine-evidence view serves those references to an evaluator;
  - a limit in the runtime (max steps 0 is refused as a usage error; a declared tool outside the
    policy is never dispatched and the run is blocked by incomplete_run, nothing scored as pass);
  - typed refusals with exit 3 and nothing written: a final suite (`final_suite_requires_freeze`),
    an unlocked suite (`suite_not_locked`), another organization's suite (`not_found`), a changed
    target runtime (`target_identity_mismatch`), no artifact storage configured;
  - a re-run under a recorded bridge run id is refused (`evaluation_run_conflict`) and leaves the
    recorded run's artifacts intact;
  - the store refuses, under the real tenant context, a reference in another bucket.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0614_p2_job_runner.py
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import secrets
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.evaluation import __main__ as entry  # noqa: E402
from workers.evaluation import case_artifact_writer as writer  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.evaluation.evaluation_suite_schema import EvaluationSuite  # noqa: E402
from app.services.storage_semantics_client import S3Client, S3Error  # noqa: E402
from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    build_isolated_tool_backend_adapter,
)

CID = "FTF-0614-P2"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} job runner real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} job runner real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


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
    app_engine = create_engine(app_url)
    w = p1.seed(owner, sessionmaker(bind=app_engine, expire_on_commit=False))
    app_engine.dispose()
    org1, org2, p1_id, suite = w["org1"], w["org2"], w["p1"], w["suite"]

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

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
    s3 = S3Client(endpoint, credentials, timeout_seconds=60.0)
    s3.create_bucket(bucket)
    key = secrets.token_bytes(32)
    storage_env = {
        "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
        "SOVRA_EVALUATION_S3_BUCKET": bucket,
        "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
        "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(key).decode(),
        "SOVRA_EVALUATION_S3_REGION": endpoint.region,
    }
    env = {
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_EVALUATION_WORKER_ID": "eval-worker-p2",
        **storage_env,
    }
    fingerprint = build_isolated_tool_backend_adapter().attest().source_fingerprint
    app_factory_engine = create_engine(app_url)

    def argv(**over: Any) -> list[str]:
        values = {
            "organization-id": str(org1),
            "project-id": str(p1_id),
            "suite-id": str(suite),
            "model-version-id": str(w["v1"]),
            "adapter": "reference_tool_backend",
            "expected-source-fingerprint": fingerprint,
            "tenant-namespace": "tenant-a",
            "bridge-run-id": f"p2-{uuid.uuid4().hex[:8]}",
            "max-steps": "1",
            "case-seconds": "20",
            "run-seconds": "120",
            "allowed-tool": "search_records",
        }
        values.update(over)
        out: list[str] = ["run-development-suite"]
        for name, value in values.items():
            out += [f"--{name}", value]
        return out

    def run(args: list[str], environ: dict[str, str] = env) -> tuple[int, dict[str, Any] | None]:
        # the bridge refuses to start while this process holds any connected non-local socket
        # (FTF-R004-P3-F1): the proof's own pooled connections are released first
        owner.dispose()
        app_factory_engine.dispose()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = entry.main(args, environ)
        text_ = buffer.getvalue().strip()
        return code, (json.loads(text_) if text_ else None)

    def counts() -> tuple[int, int]:
        return (
            int(rows("SELECT count(*) AS n FROM evaluation_runs")[0]["n"]),
            int(rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"]),
        )

    # ---- the happy path ------------------------------------------------------------------------
    args = argv()
    before = counts()
    code, result = run(args)
    check(
        f"exit 0, recorded, completed ({code} {result})",
        code == 0
        and result
        and result["status"] == "recorded"
        and result["run_status"] == "completed",
    )
    if not result or not result.get("evaluation_run_id"):
        _finish()
    run_id = uuid.UUID(result["evaluation_run_id"])
    check("one run row and three case rows", counts() == (before[0] + 1, before[1] + 3))
    run_row = rows("SELECT * FROM evaluation_runs WHERE id = :i", i=run_id)[0]
    check(
        "the run is the worker's, development, the pinned target and suite",
        run_row["created_by"] == "eval-worker-p2"
        and run_row["purpose"] == "development"
        and run_row["model_version_id"] == w["v1"]
        and run_row["suite_id"] == suite
        and run_row["passed_cases"] == 3,
    )
    cases = rows("SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :i", i=run_id)
    check("every case passes", {c["status"] for c in cases} == {"pass"})
    storage = writer.CaseArtifactStorage.from_env(storage_env)
    for case in cases:
        for kind in ("raw_output", "tool_trace"):
            uri, digest = case[f"{kind}_uri"], case[f"{kind}_sha256"]
            check(
                f"{kind} reference in the evaluation bucket under org1 and this case",
                uri is not None
                and uri.startswith(
                    f"s3://{bucket}/organizations/{org1}/evaluation-case-artifacts/{case['case_id']}/"
                ),
            )
            object_key = uri.split(f"s3://{bucket}/", 1)[1]
            try:
                s3.get_object(bucket, object_key)
                readable = True
            except S3Error:
                readable = False
            check(
                f"{kind}: a GET without the SSE-C key is refused (encrypted at rest)", not readable
            )
            body = writer.read_case_artifact(
                storage, store.ArtifactReference(uri, digest), organization_id=org1
            )
            check(
                f"{kind}: the object decrypts with the key and hashes to the recorded digest",
                hashlib.sha256(body).hexdigest() == digest,
            )
            if kind == "tool_trace":
                trace = json.loads(body)
                check(
                    "the trace holds the real dispatch with its arguments and result",
                    trace["complete"] is True
                    and trace["outcome"] == "completed"
                    and len(trace["observed_tool_calls"]) == 1
                    and trace["observed_tool_calls"][0]["tool"] == "search_records"
                    and "records" in trace["observed_tool_calls"][0]["result"]
                    and trace["model_turns"]["status"] == "blocked_dependency",
                )
    factory = sessionmaker(bind=app_factory_engine, expire_on_commit=False)
    ctx1 = TenantContext(org1)
    with tenant_scoped_session_for(factory, ctx1) as s:
        view = store.get_evaluation_engine_evidence(s, ctx1, p1_id, run_id, role="evaluator")
    check(
        "the engine-evidence view serves the references to an evaluator",
        view["case_artifacts_restricted"] is False
        and all(c["raw_output_uri"] and c["tool_trace_uri"] for c in view["cases"]),
    )

    # ---- a re-run under the same bridge run id ---------------------------------------------------
    before = counts()
    # different limits -> different trace bytes, so an overwrite of the recorded objects shows
    code, again = run([*args, "--allowed-tool", "get_record"])
    check(
        f"a re-run under a recorded bridge run id is refused: exit 3, evaluation_run_conflict ({code} {again})",
        code == 3 and again and again["code"] == "evaluation_run_conflict" and counts() == before,
    )
    try:
        intact = all(
            hashlib.sha256(
                writer.read_case_artifact(
                    storage,
                    store.ArtifactReference(c[f"{k}_uri"], c[f"{k}_sha256"]),
                    organization_id=org1,
                )
            ).hexdigest()
            == c[f"{k}_sha256"]
            for c in cases
            for k in ("raw_output", "tool_trace")
        )
    except writer.CaseArtifactError:
        intact = False
    check("the recorded run's artifacts are untouched by the refused re-run", intact)

    # ---- limits in the runtime -------------------------------------------------------------------
    code, _ = run(argv(**{"max-steps": "0"}))
    check("max steps 0 is a usage error (exit 2), nothing run", code == 2)
    before = counts()
    code, limited = run(argv(**{"allowed-tool": "get_record"}))
    check(
        f"a declared tool outside the policy: never dispatched, the run blocked, nothing passes ({code} {limited})",
        code == 0
        and limited
        and limited["run_status"] == "blocked"
        and set(limited["case_outcomes"].values()) == {"tool_policy_denied"},
    )
    if limited and limited.get("evaluation_run_id"):
        statuses = {
            r["status"]
            for r in rows(
                "SELECT status FROM evaluation_case_results WHERE evaluation_run_id = :i",
                i=uuid.UUID(limited["evaluation_run_id"]),
            )
        }
        check(
            "its cases are not_run, with no artifact",
            statuses == {"not_run"}
            and not rows(
                "SELECT 1 FROM evaluation_case_results WHERE evaluation_run_id = :i AND raw_output_uri IS NOT NULL",
                i=uuid.UUID(limited["evaluation_run_id"]),
            ),
        )

    # ---- typed refusals --------------------------------------------------------------------------
    def refused(label: str, expected: str, args_: list[str], environ: dict[str, str] = env) -> None:
        before_ = counts()
        objects_before = _object_count(s3, bucket)
        code_, result_ = run(args_, environ)
        check(
            f"{label}: exit 3, {expected} ({code_} {result_})",
            code_ == 3
            and result_
            and result_["status"] == "blocked"
            and result_["code"] == expected,
        )
        check(
            f"{label}: nothing recorded, nothing written",
            counts() == before_ and _object_count(s3, bucket) == objects_before,
        )

    with Session(owner) as s:
        final = EvaluationSuite(
            organization_id=org1,
            project_id=p1_id,
            agent_manifest_id=w["m1"],
            version=900,
            status="draft",
            purpose="final",
            name="final-p2",
            grading_logic_version=1,
            reviewer_id="r-final",
            created_by="c-final",
        )
        draft = EvaluationSuite(
            organization_id=org1,
            project_id=p1_id,
            agent_manifest_id=w["m1"],
            version=901,
            status="draft",
            purpose="development",
            name="draft-p2",
            grading_logic_version=1,
            reviewer_id="r",
            created_by="c",
        )
        s.add_all([final, draft])
        s.commit()
        final_id, draft_id = final.id, draft.id
    refused("a final suite", "final_suite_requires_freeze", argv(**{"suite-id": str(final_id)}))
    refused("an unlocked suite", "suite_not_locked", argv(**{"suite-id": str(draft_id)}))
    refused("org1's suite named under org2", "not_found", argv(**{"organization-id": str(org2)}))
    refused(
        "a changed target runtime",
        "target_identity_mismatch",
        argv(**{"expected-source-fingerprint": "0" * 64}),
    )
    no_storage = {k: v for k, v in env.items() if not k.startswith("SOVRA_EVALUATION_S3")}
    refused("no artifact storage", "case_artifact_storage_not_configured", argv(), no_storage)

    # ---- the bucket pin under the real tenant context ----------------------------------------------
    c1 = w["cases"]["c-01"]
    other_ref = store.ArtifactReference(
        f"s3://another-bucket/organizations/{org1}/evaluation-case-artifacts/{c1}/x.raw_output.json",
        "a" * 64,
    )
    data = store.EvaluationRunInput(
        project_id=p1_id,
        suite_id=suite,
        purpose="development",
        model_version_id=w["v1"],
        baseline_catalog_entry_id=None,
        bridge_run_id="pin-check",
        log_sha256="b" * 64,
        blocking_codes=(),
        compatibility_tuple=(("inspect_version", "0.3.269"),),
        cases=tuple(
            store.CaseResultInput(
                case_id=c, category="pass", raw_output=other_ref if c == c1 else None
            )
            for c in w["cases"].values()
        ),
    )
    try:
        with tenant_scoped_session_for(factory, ctx1) as s:
            store.record_evaluation_run(
                s,
                ctx1,
                data,
                actor=store.EvaluationRunActor("worker", "w", "evaluator", "r"),
                artifact_bucket=bucket,
            )
        pinned = None
    except store.EvaluationRunError as exc:
        pinned = exc.code
    check(
        f"the store refuses a reference in another bucket ({pinned})",
        pinned == "invalid_evaluation_run",
    )

    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    _finish()


def _object_count(client: S3Client, bucket: str) -> int:
    count = len(client.list_object_versions(bucket))
    return count


if __name__ == "__main__":
    main()
