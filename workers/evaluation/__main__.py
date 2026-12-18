"""Evaluation worker entry (`python -m workers.evaluation <command>`).

`run-development-suite` (FTF-0614-P2) runs one locked development evaluation suite of a project
against one pinned target through `workers.evaluation.job_runner.run_development_suite`: the
registered target runtime adapter (`--adapter`, its attested source fingerprint pinned by
`--expected-source-fingerprint`) under the FTF-R004 Inspect bridge, the limits enforced in the
runtime (`--max-steps`, `--case-seconds`, `--run-seconds`, `--allowed-tool`, repeatable), every
case's raw output and step trace written encrypted to the evaluation artifact bucket
(`SOVRA_EVALUATION_S3_*`), and the run recorded as an EvaluationRun.

Database: the app-role `SOVRA_DATABASE_URL`, with a NullPool engine so no connection stays open
while the guarded bridge runs; every database step opens its own tenant-scoped session. The
recording identity is the worker's (`SOVRA_EVALUATION_WORKER_ID`, role `evaluator`), never a
request value.

Prints the typed `JobResult` as one JSON object; exit 0 when recorded, 3 when blocked, 2 for a
usage error. Secrets are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

EXIT_RECORDED = 0
EXIT_USAGE = 2
EXIT_BLOCKED = 3
DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ID_ENV = "SOVRA_EVALUATION_WORKER_ID"
# P3 ruling (a): a route the gateway's key or DNS leaves unusable is `blocked_external`, exit 3
_EXIT_CODES = {"recorded": EXIT_RECORDED, "blocked": EXIT_BLOCKED, "blocked_external": EXIT_BLOCKED}


def _api_on_path() -> None:
    api = str(Path(__file__).resolve().parents[2] / "apps" / "api")
    if sys.path.count(api) == 0:
        sys.path.insert(0, api)


def _canonical_id(value: str) -> uuid.UUID:
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("must be a canonical lowercase UUID")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m workers.evaluation")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run-development-suite", help="run one locked development suite")
    run.add_argument("--organization-id", type=_canonical_id, required=True)
    run.add_argument("--project-id", type=_canonical_id, required=True)
    run.add_argument("--suite-id", type=_canonical_id, required=True)
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--model-version-id", type=_canonical_id)
    target.add_argument("--baseline-catalog-entry-id", type=_canonical_id)
    run.add_argument("--adapter", required=True)
    run.add_argument("--expected-source-fingerprint", required=True)
    run.add_argument("--tenant-namespace", required=True)
    run.add_argument("--bridge-run-id", required=True)
    run.add_argument("--max-steps", type=int, required=True)
    run.add_argument("--case-seconds", type=float, required=True)
    run.add_argument("--run-seconds", type=float, required=True)
    run.add_argument("--allowed-tool", action="append", required=True)
    # FTF-0614-P3: the organization's LiteLLM model route (alias) on its gateway connection
    run.add_argument("--model-route")
    run.add_argument("--gateway-connection-id", type=_canonical_id)
    # FTF-0615-F2-D: delete one organization's case artifacts no recorded run references
    sweep = commands.add_parser(
        "sweep-artifacts", help="delete unrecorded evaluation case artifacts past the grace period"
    )
    sweep.add_argument("--organization-id", type=_canonical_id, required=True)
    sweep.add_argument("--grace-seconds", type=int)
    run.set_defaults(handler=run_development_suite_command)
    sweep.set_defaults(handler=sweep_artifacts_command)
    return parser


def sweep_artifacts_command(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> tuple[int, dict[str, object]]:
    _api_on_path()
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for
    from workers.evaluation.artifact_sweep import GRACE_FLOOR_SECONDS, sweep_orphan_artifacts
    from workers.evaluation.case_artifact_writer import CaseArtifactStorage

    url = environ.get(DATABASE_URL_ENV, "")
    if not url:
        raise ValueError(f"{DATABASE_URL_ENV} must be set")
    storage = CaseArtifactStorage.from_env(environ)
    if storage is None:
        return EXIT_BLOCKED, {"status": "blocked", "code": "case_artifact_storage_not_configured"}
    engine = create_platform_engine(url, poolclass=NullPool)
    install_tenant_pool_reset_guard(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    context = TenantContext(args.organization_id)
    try:
        result = sweep_orphan_artifacts(
            storage,
            lambda: tenant_scoped_session_for(factory, context),
            args.organization_id,
            grace_seconds=GRACE_FLOOR_SECONDS if args.grace_seconds is None else args.grace_seconds,
        )
    finally:
        engine.dispose()
    # a sweep that finished carries no code; a blocked one always does
    return (EXIT_RECORDED if result.code is None else EXIT_BLOCKED), result.document()


def run_development_suite_command(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> tuple[int, dict[str, object]]:
    _api_on_path()
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for
    from app.evaluation.evaluation_run_store import EvaluationRunActor
    from workers.evaluation.case_artifact_writer import CaseArtifactStorage
    from workers.evaluation.gateway_route import openbao_credential_resolver
    from workers.evaluation.job_runner import JobRequest, RunLimits, run_development_suite

    url = environ.get(DATABASE_URL_ENV, "")
    worker_id = environ.get(WORKER_ID_ENV, "").strip()
    if not url or not worker_id:
        raise ValueError(f"{DATABASE_URL_ENV} and {WORKER_ID_ENV} must be set")
    limits = RunLimits(
        max_steps=args.max_steps,
        case_seconds=args.case_seconds,
        run_seconds=args.run_seconds,
        allowed_tools=frozenset(args.allowed_tool),
    )
    storage = CaseArtifactStorage.from_env(environ)
    engine = create_platform_engine(url, poolclass=NullPool)
    install_tenant_pool_reset_guard(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    context = TenantContext(args.organization_id)
    request = JobRequest(
        organization_id=args.organization_id,
        project_id=args.project_id,
        suite_id=args.suite_id,
        model_version_id=args.model_version_id,
        baseline_catalog_entry_id=args.baseline_catalog_entry_id,
        adapter_name=args.adapter,
        expected_source_fingerprint=args.expected_source_fingerprint,
        tenant_namespace=args.tenant_namespace,
        bridge_run_id=args.bridge_run_id,
        limits=limits,
        actor=EvaluationRunActor("worker", worker_id, "evaluator", f"eval-job-{uuid.uuid4()}"),
        model_route=args.model_route,
        gateway_connection_id=args.gateway_connection_id,
    )
    try:
        result = run_development_suite(
            request,
            open_session=lambda: tenant_scoped_session_for(factory, context),
            release_connections=engine.dispose,
            storage=storage,
            credential_resolver=openbao_credential_resolver(environ),
        )
    finally:
        engine.dispose()
    code = _EXIT_CODES[result.status]
    return code, result.document()


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    try:
        code, document = args.handler(args, os.environ if environ is None else environ)
    except ValueError as exc:
        print(json.dumps({"status": "usage_error", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps(document, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
