#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index"
"""FTF-R004-P5 negative-test proof: EvaluationRun + case results + the engine-evidence view, no
database or network.

M  migration 0041, statically: revision chain, every constraint, SELECT+INSERT-only grants,
   ENABLE + FORCE row-level security and the `tenant_isolation` policy on both tables; each
   protection removed from a copy of the source turns the findings non-empty (fault -> RED). The
   offline `alembic upgrade --sql` rendering is pinned too.
S  `app.evaluation.evaluation_run_store` over SQLite stand-in tables (the only replaced calls are
   `execute_tenant_scoped` -> a recording pass-through and `write_audit_event` -> a recorder):
   authorization, every validation code, the server-side facts, complete accounting, derived
   counts, idempotent replay / conflict / race, the final-qualification refusal, the read
   integrity check (run field and case row tampering), the final-row redaction and the canonical
   hash recomputed independently by this test.
R  the router over a stand-in store: the reader roles, 401/403, every store code with its status,
   the identical 404, the final view passed through unchanged, exactly one GET.
C  the 06 contract declares exactly this path and its view schemas match the store's view keys.
W  `main.py` imports and mounts the router; the real `create_app()` serves it behind
   authentication.
K  the worker composer over a real FTF-R004-P3 run (real pinned Inspect, real FTF-04A26 adapter)
   with a recording sink: the store input it builds, and P4 refusals propagating.

The real PostgreSQL 16 proof (RLS, grants, cross-tenant reads, tampering as the migration owner,
the real router over uvicorn) is `tests/integration/test_ftf_r004_p5_evaluation_runs.py`.

Run: `uv run python3 tests/tasks/test_ftf_r004_p5.py`
"""

# ruff: noqa: E501
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from scripts.product_truth_check import SOURCE_ROOTS, find_callers  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.auth.tenant_isolation_query_guards import TenantContextError  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.evaluation import evaluation_run_routes as routes  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.evaluation.evaluation_suite_routes import EVALUATION_SUITE_READ_ROLES  # noqa: E402

CID = "FTF-R004-P5"
FAILURES: list[str] = []
CHECKS = [0]
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0041_evaluation_runs.py"
MAIN_PATH = ROOT / "apps" / "api" / "app" / "main.py"
OPENAPI_PATH = ROOT / "packages" / "contracts" / "openapi" / "06-interface.yaml"
SCHEMA_PATH = ROOT / "packages" / "contracts" / "jsonschema" / "06-domain.schema.json"
PATH = "/api/v1/organizations/{organization_id}/projects/{project_id}/evaluations/{evaluation_run_id}/engine-evidence"
ORG1 = uuid.UUID("aaaaaaaa-0000-4000-8000-00000000a001")
ORG2 = uuid.UUID("bbbbbbbb-0000-4000-8000-00000000b002")
CATEGORIES = ("pass", "model_fail", "tool_fail", "infra_error", "timeout", "cancelled", "not_run")


def check(criterion_id: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {criterion_id}] {description}")


# ---------------------------------------------------------------------------------------------
# M: migration 0041
# ---------------------------------------------------------------------------------------------

CONSTRAINTS = (
    "fk_evaluation_runs_organization_id",
    "fk_evaluation_runs_project",
    "fk_evaluation_runs_suite",
    "fk_evaluation_runs_model_version",
    "fk_evaluation_runs_baseline_catalog_entry",
    "uq_evaluation_runs_org_project_id",
    "uq_evaluation_runs_bridge_run",
    "ck_evaluation_runs_one_target",
    "ck_evaluation_runs_purpose",
    "ck_evaluation_runs_status",
    "ck_evaluation_runs_result_sha256",
    "ck_evaluation_runs_log_sha256",
    "ck_evaluation_runs_suite_sha256",
    "ck_evaluation_runs_bridge_run_id",
    "ck_evaluation_runs_counts",
    "ck_evaluation_runs_measurements",
    "ck_evaluation_runs_compatibility_tuple",
    "ck_evaluation_runs_blocking_codes",
    "ck_evaluation_runs_created_by",
    "fk_evaluation_case_results_organization_id",
    "fk_evaluation_case_results_run",
    "fk_evaluation_case_results_case",
    "uq_evaluation_case_results_run_case",
    "ck_evaluation_case_results_status",
    "ck_evaluation_case_results_score",
    "ck_evaluation_case_results_measurements",
)
MIGRATION_NEEDLES: dict[str, str] = {
    "revision": 'revision = "0041_evaluation_runs"',
    "down revision": 'down_revision = "0040_training_experiments"',
    "runs table": 'op.create_table(\n        "evaluation_runs",',
    "case results table": 'op.create_table(\n        "evaluation_case_results",',
    "one target": '"num_nonnulls(model_version_id, baseline_catalog_entry_id) = 1"',
    "purpose set": "\"purpose IN ('development', 'final_qualification', 'runtime_probe')\"",
    "status set": "\"status IN ('completed', 'blocked')\"",
    "categories": "\"'pass', 'model_fail', 'tool_fail', 'infra_error', 'timeout', 'cancelled', 'not_run'\"",
    "hex": "_HEX64 = \"'^[0-9a-f]{64}$'\"",
    "result hex": 'f"result_sha256 ~ {_HEX64}"',
    "log hex": 'f"log_sha256 ~ {_HEX64}"',
    "suite hex": 'f"suite_sha256 ~ {_HEX64}"',
    "counts sum": '"AND passed_cases + failed_cases = total_cases "',
    "counts critical": '"AND critical_failures BETWEEN 0 AND failed_cases "',
    "counts denominator": '"AND task_denominator = total_cases "',
    "counts groups": '"AND independent_group_count BETWEEN 1 AND total_cases"',
    "blocked iff codes": "\"AND (status = 'blocked') = (jsonb_array_length(blocking_codes) > 0)\"",
    "score pass": "\"(status = 'pass' AND score = 1 AND failure_reason IS NULL) \"",
    "score failure": 'f"OR (status IN ({_SCORED_FAILURES}) AND score = 0 AND failure_reason = status) "',
    "score incomplete": "\"OR (status IN ('cancelled', 'not_run') AND score IS NULL AND failure_reason = status)\"",
    "suite fk cols": '["organization_id", "project_id", "suite_id"],',
    "model version fk cols": '["organization_id", "project_id", "model_version_id"],',
    "catalog fk cols": '["organization_id", "baseline_catalog_entry_id"],',
    "run fk cols": '["organization_id", "project_id", "evaluation_run_id"],',
    "case fk cols": '["organization_id", "case_id"],',
    "grant runs": "op.execute(f'GRANT SELECT, INSERT ON evaluation_runs TO \"{APP_ROLE_NAME}\"')",
    "grant results": "op.execute(f'GRANT SELECT, INSERT ON evaluation_case_results TO \"{APP_ROLE_NAME}\"')",
    "enable runs": 'op.execute("ALTER TABLE evaluation_runs ENABLE ROW LEVEL SECURITY")',
    "force runs": 'op.execute("ALTER TABLE evaluation_runs FORCE ROW LEVEL SECURITY")',
    "enable results": 'op.execute("ALTER TABLE evaluation_case_results ENABLE ROW LEVEL SECURITY")',
    "force results": 'op.execute("ALTER TABLE evaluation_case_results FORCE ROW LEVEL SECURITY")',
    "policy runs": '"CREATE POLICY tenant_isolation ON evaluation_runs FOR ALL "',
    "policy results": '"CREATE POLICY tenant_isolation ON evaluation_case_results FOR ALL "',
    "tenant setting": "_TENANT = \"NULLIF(current_setting('app.current_organization_id', true), '')::uuid\"",
    "using": 'f"USING (organization_id = {_TENANT}) "',
    "with check": 'f"WITH CHECK (organization_id = {_TENANT})"',
    "downgrade policy": 'op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")',
    "downgrade revoke": "op.execute(f'REVOKE ALL ON {table} FROM \"{APP_ROLE_NAME}\"')",
    "downgrade results": 'op.drop_table("evaluation_case_results")',
    "downgrade runs": 'op.drop_table("evaluation_runs")',
}
FORBIDDEN_BEFORE_DOWNGRADE = (
    "USING (true)",
    "WITH CHECK (true)",
    "GRANT ALL",
    "GRANT UPDATE",
    "GRANT DELETE",
    "UPDATE ON",
    "DELETE ON",
    "TRUNCATE",
    "DATA-EXPOSURE-REVIEWED",
    "NO FORCE",
    "DISABLE ROW LEVEL SECURITY",
    "SECURITY DEFINER",
    "BYPASSRLS",
    'ondelete="CASCADE"',
    'ondelete="SET NULL"',
    "raw_output",
    "tool_trace",
)


def migration_findings(src: str) -> list[str]:
    """Every broken rule of the migration source, as text. Empty = compliant."""
    findings = [label for label, needle in MIGRATION_NEEDLES.items() if needle not in src]
    upgrade = src.split('"""', 2)[-1].split("def downgrade()", 1)[0]
    findings += [f"forbidden: {bad}" for bad in FORBIDDEN_BEFORE_DOWNGRADE if bad in upgrade]
    findings += [f"constraint: {name}" for name in CONSTRAINTS if f'"{name}"' not in src]
    if len(re.findall(r"\bGRANT\b", upgrade)) != 2:
        findings.append("exactly two GRANTs")
    for needle in (
        'f"USING (organization_id = {_TENANT}) "',
        'f"WITH CHECK (organization_id = {_TENANT})"',
    ):
        if upgrade.count(needle) != 2:
            findings.append(f"both policies hold {needle}")
    if len(re.findall(r"CREATE POLICY", upgrade)) != 2:
        findings.append("exactly two policies")
    if len(re.findall(r"sa\.CheckConstraint\(", upgrade)) != 15:
        findings.append("fifteen CHECK constraints")
    if upgrade.count('ondelete="RESTRICT"') != 8:
        findings.append("eight RESTRICT foreign keys")
    if len(re.findall(r"nullable=True", upgrade)) != 16:
        findings.append("exactly the sixteen documented nullable columns")
    return findings


MIGRATION_FAULTS: dict[str, tuple[str, str]] = {
    "FORCE dropped (runs)": (
        '"ALTER TABLE evaluation_runs FORCE ROW LEVEL SECURITY"',
        '"SELECT 1"',
    ),
    "FORCE dropped (results)": (
        '"ALTER TABLE evaluation_case_results FORCE ROW LEVEL SECURITY"',
        '"SELECT 1"',
    ),
    "ENABLE dropped (runs)": (
        '"ALTER TABLE evaluation_runs ENABLE ROW LEVEL SECURITY"',
        '"SELECT 1"',
    ),
    "ENABLE dropped (results)": (
        '"ALTER TABLE evaluation_case_results ENABLE ROW LEVEL SECURITY"',
        '"SELECT 1"',
    ),
    "allow-all USING": ('f"USING (organization_id = {_TENANT}) "', '"USING (true) "'),
    "allow-all WITH CHECK": ('f"WITH CHECK (organization_id = {_TENANT})"', '"WITH CHECK (true)"'),
    "policy on project_id": (
        'f"USING (organization_id = {_TENANT}) "',
        'f"USING (project_id = {_TENANT}) "',
    ),
    "UPDATE granted": (
        "GRANT SELECT, INSERT ON evaluation_runs",
        "GRANT SELECT, INSERT, UPDATE ON evaluation_runs",
    ),
    "DELETE granted": (
        "GRANT SELECT, INSERT ON evaluation_case_results",
        "GRANT SELECT, INSERT, DELETE ON evaluation_case_results",
    ),
    "ALL granted": ("GRANT SELECT, INSERT ON evaluation_runs", "GRANT ALL ON evaluation_runs"),
    "second grant": (
        '    op.execute("ALTER TABLE evaluation_runs ENABLE',
        '    op.execute(\'GRANT UPDATE (status) ON evaluation_runs TO "sovra_app"\')\n    op.execute("ALTER TABLE evaluation_runs ENABLE',
    ),
    "two targets allowed": (
        '"num_nonnulls(model_version_id, baseline_catalog_entry_id) = 1"',
        '"num_nonnulls(model_version_id, baseline_catalog_entry_id) >= 1"',
    ),
    "purpose widened": (
        "'final_qualification', 'runtime_probe')\"",
        "'final_qualification', 'runtime_probe', 'other')\"",
    ),
    "status widened": (
        "\"status IN ('completed', 'blocked')\"",
        "\"status IN ('completed', 'blocked', 'running')\"",
    ),
    "hex loosened": ("_HEX64 = \"'^[0-9a-f]{64}$'\"", "_HEX64 = \"'^[0-9a-fA-F]{64}$'\""),
    "counts sum dropped": ('"AND passed_cases + failed_cases = total_cases "', '""'),
    "blocked iff dropped": (
        "\"AND (status = 'blocked') = (jsonb_array_length(blocking_codes) > 0)\"",
        '""',
    ),
    "score rule loosened": (
        "\"(status = 'pass' AND score = 1 AND failure_reason IS NULL) \"",
        "\"(status = 'pass') \"",
    ),
    "case FK dropped": (
        '            name="fk_evaluation_case_results_case",',
        '            name="fk_other",',
    ),
    "suite FK without project": (
        '["organization_id", "project_id", "suite_id"],',
        '["organization_id", "suite_id"],',
    ),
    "CASCADE": (
        'name="fk_evaluation_runs_suite",',
        'name="fk_evaluation_runs_suite", ondelete="CASCADE",',
    ),
    "raw output column": (
        'sa.Column("score", sa.Integer(), nullable=True),',
        'sa.Column("score", sa.Integer(), nullable=True),\n        sa.Column("raw_output_uri", sa.Text(), nullable=False),',
    ),
    "extra nullable": (
        'sa.Column("purpose", sa.String(32), nullable=False),',
        'sa.Column("purpose", sa.String(32), nullable=True),',
    ),
    "review marker added": (
        "def upgrade() -> None:",
        "# DATA-EXPOSURE-REVIEWED: evaluation_runs\ndef upgrade() -> None:",
    ),
    "downgrade keeps the grant": (
        "op.execute(f'REVOKE ALL ON {table} FROM",
        "op.execute(f'GRANT SELECT ON {table} TO",
    ),
    "chain broken": (
        'down_revision = "0040_training_experiments"',
        'down_revision = "0039_eval_suite_sample_plans"',
    ),
}


def part_m() -> None:
    src = MIGRATION.read_text(encoding="utf-8")
    findings = migration_findings(src)
    check("LAW18-MIGRATION", f"migration 0041 is compliant: {findings}", findings == [])
    for label, (old, new) in MIGRATION_FAULTS.items():
        present = old in src
        check("LAW18-FAULT", f"fault text present: {label}", present)
        if present:
            check(
                "LAW18-FAULT",
                f"fault {label} -> RED",
                migration_findings(src.replace(old, new, 1)) != [],
            )


def part_m_sql() -> None:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"}
    for action, revisions in (
        ("upgrade", "0040_training_experiments:0041_evaluation_runs"),
        ("downgrade", "0041_evaluation_runs:0040_training_experiments"),
    ):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", action, revisions, "--sql"],
            cwd=str(ROOT / "apps" / "api"),
            capture_output=True,
            text=True,
            env=env,
        )
        check(
            "LAW18-MIGRATION",
            f"alembic {action} --sql exits 0 ({result.stderr[-200:]})",
            result.returncode == 0,
        )
        flat = " ".join(result.stdout.split())
        if action == "downgrade":
            for needle in (
                "DROP TABLE evaluation_case_results;",
                "DROP TABLE evaluation_runs;",
                "DROP POLICY IF EXISTS tenant_isolation ON evaluation_runs",
            ):
                check("LAW18-MIGRATION", f"downgrade SQL holds {needle}", needle in flat)
            continue
        for needle in (
            "CREATE TABLE evaluation_runs (",
            "CREATE TABLE evaluation_case_results (",
            "project_id UUID NOT NULL, suite_id UUID NOT NULL, model_version_id UUID, baseline_catalog_entry_id UUID,",
            "candidate_freeze_id UUID, cost NUMERIC(18, 6),",
            "project_id UUID NOT NULL, evaluation_run_id UUID NOT NULL, case_id UUID NOT NULL,",
            "created_by VARCHAR(200) NOT NULL, created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,",
            "inference_cost NUMERIC(18, 6), created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,",
            "CONSTRAINT ck_evaluation_runs_one_target CHECK (num_nonnulls(model_version_id, baseline_catalog_entry_id) = 1)",
            "CONSTRAINT fk_evaluation_runs_suite FOREIGN KEY(organization_id, project_id, suite_id) REFERENCES evaluation_suites (organization_id, project_id, id) ON DELETE RESTRICT",
            "CONSTRAINT fk_evaluation_runs_model_version FOREIGN KEY(organization_id, project_id, model_version_id) REFERENCES model_versions (organization_id, project_id, id) ON DELETE RESTRICT",
            "CONSTRAINT fk_evaluation_runs_baseline_catalog_entry FOREIGN KEY(organization_id, baseline_catalog_entry_id) REFERENCES model_catalog_entries (organization_id, id) ON DELETE RESTRICT",
            "CONSTRAINT fk_evaluation_case_results_run FOREIGN KEY(organization_id, project_id, evaluation_run_id) REFERENCES evaluation_runs (organization_id, project_id, id) ON DELETE RESTRICT",
            "CONSTRAINT fk_evaluation_case_results_case FOREIGN KEY(organization_id, case_id) REFERENCES evaluation_cases (organization_id, id) ON DELETE RESTRICT",
            "CONSTRAINT uq_evaluation_runs_bridge_run UNIQUE (organization_id, project_id, bridge_run_id)",
            "CONSTRAINT uq_evaluation_case_results_run_case UNIQUE (evaluation_run_id, case_id)",
            'GRANT SELECT, INSERT ON evaluation_runs TO "sovra_app";',
            'GRANT SELECT, INSERT ON evaluation_case_results TO "sovra_app";',
            "ALTER TABLE evaluation_runs FORCE ROW LEVEL SECURITY;",
            "ALTER TABLE evaluation_case_results FORCE ROW LEVEL SECURITY;",
            "CREATE POLICY tenant_isolation ON evaluation_case_results FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
        ):
            check("LAW18-MIGRATION", f"upgrade SQL holds {needle[:90]}", needle in flat)
        check(
            "LAW18-MIGRATION",
            "no raw-output or tool-trace column",
            "raw_output" not in flat and "tool_trace" not in flat,
        )


# ---------------------------------------------------------------------------------------------
# S: the store over SQLite
# ---------------------------------------------------------------------------------------------

WRITER = store.EvaluationRunActor("worker", "evaluation-worker", "evaluator", "req-1")
LOG_SHA = "1" * 64
SUITE_SHA = "2" * 64
PASSTHROUGH_ORGS: list[uuid.UUID] = []


class Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, session: Session, **kwargs: Any) -> None:
        self.events.append(kwargs)


def passthrough(
    session: Session, organization_id: uuid.UUID, statement: Any, params: Any = None
) -> Any:
    PASSTHROUGH_ORGS.append(organization_id)
    return session.execute(statement)


class World:
    """One SQLite session with stand-in rows for every table the store reads."""

    def __init__(self, session: Session, audit: Audit) -> None:
        self.session = session
        self.audit = audit
        self.ctx = TenantContext(organization_id=ORG1)
        self.ctx2 = TenantContext(organization_id=ORG2)
        self.project = uuid.uuid4()
        self.other_project = uuid.uuid4()
        self.foreign_project = uuid.uuid4()
        for project, org in (
            (self.project, ORG1),
            (self.other_project, ORG1),
            (self.foreign_project, ORG2),
        ):
            self.insert("projects", id=project, organization_id=org)
        self.suite = self.make_suite(self.project)
        # (critical, group): c1 c3 c5 critical; groups g1 g1 g2 g3 g4 g4 -> 4 groups
        layout = [
            (True, "g1"),
            (False, "g1"),
            (True, "g2"),
            (False, "g3"),
            (True, "g4"),
            (False, "g4"),
        ]
        self.cases = [
            self.make_case(self.suite, self.project, critical, group) for critical, group in layout
        ]
        self.draft_suite = self.make_suite(self.project, status="draft", plan=None)
        self.locked_no_plan = self.make_suite(self.project, plan=None)
        self.draft_with_plan = self.make_suite(self.project, status="draft")
        self.bad_plan = self.make_suite(self.project, plan="Z" * 64)
        self.final_suite = self.make_suite(self.project, purpose="final")
        self.other_project_suite = self.make_suite(self.other_project)
        self.foreign_suite = self.make_suite(self.foreign_project, org=ORG2)
        self.stray_case = self.make_case(self.other_project_suite, self.other_project, False, "g9")
        self.model_version = self.make_model_version(self.project)
        self.other_project_version = self.make_model_version(self.other_project)
        self.foreign_version = self.make_model_version(self.foreign_project, org=ORG2)
        self.catalog = self.make_catalog(ORG1)
        self.foreign_catalog = self.make_catalog(ORG2)

    def insert(self, table: str, **values: Any) -> None:
        cols = ", ".join(values)
        marks = ", ".join(f":{k}" for k in values)
        params = {k: (v.hex if isinstance(v, uuid.UUID) else v) for k, v in values.items()}
        self.session.execute(text(f"INSERT INTO {table} ({cols}) VALUES ({marks})"), params)

    def make_suite(
        self,
        project: uuid.UUID,
        *,
        org: uuid.UUID = ORG1,
        status: str = "locked",
        purpose: str = "development",
        plan: str | None = SUITE_SHA,
    ) -> uuid.UUID:
        suite = uuid.uuid4()
        self.insert(
            "evaluation_suites",
            id=suite,
            organization_id=org,
            project_id=project,
            status=status,
            purpose=purpose,
        )
        if plan is not None:
            self.insert(
                "evaluation_suite_sample_plans",
                id=uuid.uuid4(),
                organization_id=org,
                project_id=project,
                suite_id=suite,
                suite_sha256=plan,
            )
        return suite

    def make_case(
        self,
        suite: uuid.UUID,
        project: uuid.UUID,
        critical: bool,
        group: str,
        org: uuid.UUID = ORG1,
    ) -> uuid.UUID:
        case = uuid.uuid4()
        self.insert(
            "evaluation_cases",
            id=case,
            organization_id=org,
            project_id=project,
            suite_id=suite,
            critical=critical,
            group_key=group,
        )
        return case

    def make_model_version(self, project: uuid.UUID, org: uuid.UUID = ORG1) -> uuid.UUID:
        version = uuid.uuid4()
        self.insert("model_versions", id=version, organization_id=org, project_id=project)
        return version

    def make_catalog(self, org: uuid.UUID) -> uuid.UUID:
        entry = uuid.uuid4()
        self.insert("model_catalog_entries", id=entry, organization_id=org)
        return entry

    def counts(self) -> tuple[int, int, int]:
        runs = self.session.execute(text("SELECT count(*) FROM evaluation_runs")).scalar_one()
        rows = self.session.execute(
            text("SELECT count(*) FROM evaluation_case_results")
        ).scalar_one()
        return int(runs), int(rows), len(self.audit.events)

    def raw_run(self, run_id: uuid.UUID) -> dict[str, Any]:
        row = (
            self.session.execute(
                text("SELECT * FROM evaluation_runs WHERE id = :i"), {"i": run_id.hex}
            )
            .mappings()
            .one()
        )
        return dict(row)

    def raw_cases(self, run_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            self.session.execute(
                text("SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :i"),
                {"i": run_id.hex},
            )
            .mappings()
            .all()
        )
        return [dict(r) for r in rows]


CATEGORIES_HAPPY = ("pass", "pass", "model_fail", "tool_fail", "infra_error", "timeout")
CATEGORIES_BLOCKED = ("pass", "pass", "model_fail", "tool_fail", "cancelled", "not_run")


def compat() -> tuple[tuple[str, str | None], ...]:
    return (
        ("inspect_version", "0.3.269"),
        ("retrieval_index_fingerprint", None),
        ("source_fingerprint", "sha256:abc"),
    )


def run_input(
    w: World, categories: tuple[str, ...] = CATEGORIES_HAPPY, **over: Any
) -> store.EvaluationRunInput:
    values: dict[str, Any] = {
        "project_id": w.project,
        "suite_id": w.suite,
        "purpose": "development",
        "model_version_id": w.model_version,
        "baseline_catalog_entry_id": None,
        "bridge_run_id": "run-1",
        "log_sha256": LOG_SHA,
        "blocking_codes": ("incomplete_run",) if {"cancelled", "not_run"} & set(categories) else (),
        "compatibility_tuple": compat(),
        "cases": tuple(
            store.CaseResultInput(case_id=c, category=k)
            for c, k in zip(w.cases, categories, strict=True)
        ),
    }
    values.update(over)
    return store.EvaluationRunInput(**values)


@contextlib.contextmanager
def sqlite_world() -> Iterator[World]:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for ddl in (
            "CREATE TABLE projects (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL)",
            "CREATE TABLE evaluation_suites (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL, project_id CHAR(32) NOT NULL, status VARCHAR(32) NOT NULL, purpose VARCHAR(32) NOT NULL)",
            "CREATE TABLE evaluation_suite_sample_plans (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL, project_id CHAR(32) NOT NULL, suite_id CHAR(32) NOT NULL, suite_sha256 VARCHAR(64) NOT NULL)",
            "CREATE TABLE evaluation_cases (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL, project_id CHAR(32) NOT NULL, suite_id CHAR(32) NOT NULL, critical BOOLEAN NOT NULL, group_key VARCHAR(200) NOT NULL)",
            "CREATE TABLE model_versions (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL, project_id CHAR(32) NOT NULL)",
            "CREATE TABLE model_catalog_entries (id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL)",
        ):
            conn.execute(text(ddl))
    store.EvaluationRun.__table__.create(engine)
    store.EvaluationCaseResult.__table__.create(engine)
    audit = Audit()
    saved = (store.execute_tenant_scoped, store.write_audit_event)
    with Session(engine) as session:
        world = World(session, audit)
        store.execute_tenant_scoped = passthrough
        store.write_audit_event = audit
        try:
            yield world
        finally:
            store.execute_tenant_scoped, store.write_audit_event = saved
    engine.dispose()


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except store.EvaluationRunError as exc:
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def refuses(w: World, label: str, code: str, fn: Any) -> None:
    before = w.counts()
    got = code_of(fn)
    check("REFUSE", f"{label}: refused with {code} (got {got})", got == code)
    check("REFUSE", f"{label}: wrote nothing", w.counts() == before)


def record(
    w: World, data: Any, actor: store.EvaluationRunActor = WRITER, ctx: TenantContext | None = None
) -> Any:
    return store.record_evaluation_run(w.session, ctx or w.ctx, data, actor=actor)


def _uuid_text(value: Any) -> str | None:
    return None if value is None else str(uuid.UUID(hex=str(value).replace("-", "")))


def independent_document(raw: dict[str, Any], raw_cases: list[dict[str, Any]]) -> dict[str, Any]:
    """The documented canonical record, built by this test from raw SQLite rows."""

    def js(value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    def txt(value: Any) -> Any:
        return None if value is None else str(value)

    return {
        "schema": "sovra.evaluation_run.result.v1",
        "organization_id": _uuid_text(raw["organization_id"]),
        "project_id": _uuid_text(raw["project_id"]),
        "suite_id": _uuid_text(raw["suite_id"]),
        "suite_sha256": raw["suite_sha256"],
        "purpose": raw["purpose"],
        "status": raw["status"],
        "model_version_id": _uuid_text(raw["model_version_id"]),
        "baseline_catalog_entry_id": _uuid_text(raw["baseline_catalog_entry_id"]),
        "bridge_run_id": raw["bridge_run_id"],
        "log_sha256": raw["log_sha256"],
        "total_cases": raw["total_cases"],
        "passed_cases": raw["passed_cases"],
        "failed_cases": raw["failed_cases"],
        "critical_failures": raw["critical_failures"],
        "task_denominator": raw["task_denominator"],
        "independent_group_count": raw["independent_group_count"],
        "blocking_codes": js(raw["blocking_codes"]),
        "compatibility_tuple": js(raw["compatibility_tuple"]),
        "started_at": txt(raw["started_at"]),
        "finished_at": txt(raw["finished_at"]),
        "uncertainty_method": raw["uncertainty_method"],
        "candidate_freeze_id": _uuid_text(raw["candidate_freeze_id"]),
        "cost": txt(raw["cost"]),
        "latency_p50_ms": raw["latency_p50_ms"],
        "latency_p95_ms": raw["latency_p95_ms"],
        "latency_p99_ms": raw["latency_p99_ms"],
        "created_by": raw["created_by"],
        "cases": sorted(
            (
                {
                    "case_id": _uuid_text(c["case_id"]),
                    "status": c["status"],
                    "score": c["score"],
                    "failure_reason": c["failure_reason"],
                    "latency_ms": c["latency_ms"],
                    "input_tokens": c["input_tokens"],
                    "output_tokens": c["output_tokens"],
                    "inference_cost": txt(c["inference_cost"]),
                }
                for c in raw_cases
            ),
            key=lambda d: d["case_id"],
        ),
    }


def independent_sha(document: dict[str, Any]) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def part_s_constants() -> None:
    check("CONST", "the seven P4 categories, in order", store.CATEGORIES == CATEGORIES)
    check(
        "CONST",
        "three purposes",
        store.PURPOSES == ("development", "final_qualification", "runtime_probe"),
    )
    check(
        "CONST",
        "writers: evaluator, workspace admin, organization admin",
        store.WRITER_ROLES == frozenset({"evaluator", "workspace_admin", "organization_admin"}),
    )
    check(
        "CONST",
        "the stable code table",
        dict(store.STORE_ERROR_CODES)
        == {
            "not_found": 404,
            "actor_not_permitted": 403,
            "invalid_evaluation_run": 400,
            "final_qualification_requires_sealed_run": 409,
            "suite_not_in_project": 409,
            "suite_not_locked": 409,
            "suite_purpose_mismatch": 409,
            "target_not_in_project": 409,
            "incomplete_case_accounting": 409,
            "evaluation_run_conflict": 409,
            "evaluation_run_integrity_failed": 500,
        },
    )
    err = store.EvaluationRunError("suite_not_locked")
    check(
        "CONST",
        "an error's text is its code; status from the table",
        (str(err), err.code, err.status) == ("suite_not_locked", "suite_not_locked", 409),
    )
    check(
        "CONST",
        "an unknown code is refused",
        code_of(lambda: store.EvaluationRunError("nope"))
        == "ValueError: unknown evaluation run error code",
    )
    check(
        "CONST",
        "a code is matched exactly (no case or whitespace folding)",
        all(
            code_of(lambda c=c: store.EvaluationRunError(c))
            == "ValueError: unknown evaluation run error code"
            for c in ("Suite_Not_Locked", " not_found", "NOT_FOUND")
        ),
    )

    check(
        "CONST",
        "canonical_sha256 is sorted, compact, ascii",
        store.canonical_sha256({"b": 1, "a": "é"})
        == hashlib.sha256(b'{"a":"\\u00e9","b":1}').hexdigest(),
    )


def part_s_record() -> None:
    with sqlite_world() as w:
        PASSTHROUGH_ORGS.clear()
        got = record(w, run_input(w))
        check(
            "RECORD", "a complete development run is recorded, not replayed", got.replayed is False
        )
        check(
            "RECORD",
            "every query ran under the caller's organization",
            PASSTHROUGH_ORGS != [] and set(PASSTHROUGH_ORGS) == {ORG1},
        )
        run_id = got.run.id
        raw = w.raw_run(run_id)
        cases = w.raw_cases(run_id)
        check("RECORD", "one run row, six case rows, one audit event", w.counts() == (1, 6, 1))
        check(
            "RECORD",
            f"derived counts: 6 total, 2 passed, 4 failed, 2 critical failures, 4 groups ({raw})",
            (
                raw["total_cases"],
                raw["passed_cases"],
                raw["failed_cases"],
                raw["critical_failures"],
                raw["task_denominator"],
                raw["independent_group_count"],
            )
            == (6, 2, 4, 2, 6, 4),
        )
        check(
            "RECORD",
            "identity columns",
            _uuid_text(raw["organization_id"]) == str(ORG1)
            and _uuid_text(raw["project_id"]) == str(w.project)
            and _uuid_text(raw["suite_id"]) == str(w.suite)
            and _uuid_text(raw["model_version_id"]) == str(w.model_version)
            and raw["baseline_catalog_entry_id"] is None
            and raw["purpose"] == "development"
            and raw["status"] == "completed"
            and raw["bridge_run_id"] == "run-1"
            and raw["log_sha256"] == LOG_SHA
            and raw["suite_sha256"] == SUITE_SHA
            and raw["created_by"] == "evaluation-worker",
        )
        check(
            "RECORD",
            "blocking codes empty, compatibility tuple stored as an object",
            json.loads(raw["blocking_codes"]) == []
            and json.loads(raw["compatibility_tuple"])
            == {
                "inspect_version": "0.3.269",
                "retrieval_index_fingerprint": None,
                "source_fingerprint": "sha256:abc",
            },
        )
        check(
            "RECORD",
            "measurements the run does not carry stay NULL",
            all(
                raw[k] is None
                for k in (
                    "started_at",
                    "finished_at",
                    "uncertainty_method",
                    "candidate_freeze_id",
                    "cost",
                    "latency_p50_ms",
                    "latency_p95_ms",
                    "latency_p99_ms",
                )
            ),
        )
        by_case = {_uuid_text(c["case_id"]): c for c in cases}
        expected = dict(zip((str(c) for c in w.cases), CATEGORIES_HAPPY, strict=True))
        check(
            "SCORE",
            "score 1 for pass, 0 for scored failures; failure_reason is the category for non-pass, NULL for pass",
            all(
                by_case[cid]["status"] == cat
                and by_case[cid]["score"] == (1 if cat == "pass" else 0)
                and by_case[cid]["failure_reason"] == (None if cat == "pass" else cat)
                for cid, cat in expected.items()
            ),
        )
        check(
            "SCORE",
            "case rows carry the run's org, project and id; measurements NULL",
            all(
                _uuid_text(c["organization_id"]) == str(ORG1)
                and _uuid_text(c["project_id"]) == str(w.project)
                and _uuid_text(c["evaluation_run_id"]) == str(run_id)
                and all(
                    c[k] is None
                    for k in ("latency_ms", "input_tokens", "output_tokens", "inference_cost")
                )
                for c in cases
            ),
        )
        doc = independent_document(raw, cases)
        check(
            "HASH",
            "result_sha256 equals this test's independent recompute of the documented record",
            raw["result_sha256"] == independent_sha(doc),
        )
        check(
            "HASH",
            "result_document equals the documented record",
            store.result_document(got.run, got_cases(w, run_id)) == doc,
        )
        event = w.audit.events[0]
        check(
            "AUDIT",
            f"one content-free audit event ({event})",
            event
            == {
                "organization_id": ORG1,
                "actor_type": "worker",
                "actor_id": "evaluation-worker",
                "action": "evaluation_run.record",
                "resource_type": "evaluation_run",
                "resource_id": str(run_id),
                "request_id": "req-1",
                "details": {
                    "project_id": str(w.project),
                    "suite_id": str(w.suite),
                    "purpose": "development",
                    "status": "completed",
                    "total_cases": 6,
                    "result_sha256": raw["result_sha256"],
                    "log_sha256": LOG_SHA,
                },
            },
        )

        # idempotency
        again = record(w, run_input(w))
        check(
            "IDEMPOTENT",
            "the same run replays the stored row with nothing written",
            again.replayed is True and again.run.id == run_id and w.counts() == (1, 6, 1),
        )
        refuses(
            w,
            "same bridge run id, another log",
            "evaluation_run_conflict",
            lambda: record(w, run_input(w, log_sha256="3" * 64)),
        )
        refuses(
            w,
            "same bridge run id and log, another result",
            "evaluation_run_conflict",
            lambda: record(w, run_input(w, CATEGORIES_HAPPY[:-1] + ("model_fail",))),
        )
        refuses(
            w,
            "same bridge run id, another actor",
            "evaluation_run_conflict",
            lambda: record(
                w, run_input(w), actor=dataclasses.replace(WRITER, actor_id="someone-else")
            ),
        )
        refuses(
            w,
            "same bridge run id, another target",
            "evaluation_run_conflict",
            lambda: record(
                w, run_input(w, model_version_id=None, baseline_catalog_entry_id=w.catalog)
            ),
        )
        # the same bridge run id in another project of the same organization is its own run
        other_case_set = (store.CaseResultInput(case_id=w.stray_case, category="pass"),)
        other = record(
            w,
            run_input(
                w,
                project_id=w.other_project,
                suite_id=w.other_project_suite,
                model_version_id=w.other_project_version,
                cases=other_case_set,
            ),
        )
        check(
            "IDEMPOTENT",
            "the same bridge run id in another project is a new run",
            other.replayed is False and other.run.id != run_id and w.counts()[0] == 2,
        )

        # a replay of a stored row that no longer matches its hash is refused
        w.session.execute(
            text("UPDATE evaluation_runs SET passed_cases = 3, failed_cases = 3 WHERE id = :i"),
            {"i": run_id.hex},
        )
        w.session.expire_all()
        refuses(
            w,
            "replay of a tampered row",
            "evaluation_run_integrity_failed",
            lambda: record(w, run_input(w)),
        )

    with sqlite_world() as w:
        got = record(w, run_input(w, CATEGORIES_BLOCKED, bridge_run_id="run-blocked"))
        raw = w.raw_run(got.run.id)
        by_id = {_uuid_text(c["case_id"]): c for c in w.raw_cases(got.run.id)}
        check(
            "BLOCKED",
            "a run with cancelled / not_run cases is blocked with incomplete_run",
            raw["status"] == "blocked" and json.loads(raw["blocking_codes"]) == ["incomplete_run"],
        )
        check(
            "BLOCKED",
            "critical failures count every non-pass critical case (incl. cancelled); failed = total - passed",
            (raw["passed_cases"], raw["failed_cases"], raw["critical_failures"]) == (2, 4, 2),
        )
        check(
            "BLOCKED",
            "cancelled / not_run: no score, failure_reason is the category",
            (by_id[str(w.cases[4])]["score"], by_id[str(w.cases[4])]["failure_reason"])
            == (None, "cancelled")
            and (by_id[str(w.cases[5])]["score"], by_id[str(w.cases[5])]["failure_reason"])
            == (None, "not_run"),
        )
        check(
            "BLOCKED",
            "the blocked run's hash is the independent recompute",
            raw["result_sha256"]
            == independent_sha(independent_document(raw, list(by_id.values()))),
        )
        probe = record(
            w,
            run_input(
                w,
                purpose="runtime_probe",
                model_version_id=None,
                baseline_catalog_entry_id=w.catalog,
                bridge_run_id="probe-1",
            ),
        )
        raw = w.raw_run(probe.run.id)
        check(
            "TARGET",
            "a runtime probe against the organization's baseline catalog entry",
            raw["purpose"] == "runtime_probe"
            and _uuid_text(raw["baseline_catalog_entry_id"]) == str(w.catalog)
            and raw["model_version_id"] is None,
        )
        all_pass = record(w, run_input(w, ("pass",) * 6, bridge_run_id="run-all-pass"))
        raw = w.raw_run(all_pass.run.id)
        check(
            "RECORD",
            "all pass: no failures, no critical failures",
            (raw["passed_cases"], raw["failed_cases"], raw["critical_failures"], raw["status"])
            == (6, 0, 0, "completed"),
        )


def got_cases(w: World, run_id: uuid.UUID) -> list[Any]:
    from sqlalchemy import select

    return list(
        w.session.execute(
            select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == run_id
            )
        ).scalars()
    )


def part_s_refusals() -> None:
    with sqlite_world() as w:
        for role in (
            "viewer",
            "ml_engineer",
            "approver",
            "",
            "Evaluator",
            " evaluator",
            "ORGANIZATION_ADMIN",
        ):
            refuses(
                w,
                f"actor role {role!r}",
                "actor_not_permitted",
                lambda r=role: record(w, run_input(w), actor=dataclasses.replace(WRITER, role=r)),
            )
        for role in ("workspace_admin", "organization_admin"):
            ok = record(
                w,
                run_input(w, bridge_run_id=f"run-{role}"),
                actor=dataclasses.replace(WRITER, role=role),
            )
            check("AUTHZ", f"role {role} may record", ok.replayed is False)
        refuses(
            w,
            "not an EvaluationRunInput",
            "invalid_evaluation_run",
            lambda: record(
                w,
                SimpleNamespace(
                    **{
                        f.name: getattr(run_input(w, bridge_run_id="ns-1"), f.name)
                        for f in dataclasses.fields(store.EvaluationRunInput)
                    }
                ),
            ),
        )
        refuses(
            w,
            "final qualification",
            "final_qualification_requires_sealed_run",
            lambda: record(w, run_input(w, purpose="final_qualification", bridge_run_id="final-1")),
        )
        bad: list[tuple[str, dict[str, Any]]] = [
            ("unknown purpose", {"purpose": "final"}),
            ("final purpose with whitespace", {"purpose": "final_qualification "}),
            ("final purpose in another case", {"purpose": "Final_Qualification"}),
            ("purpose with whitespace", {"purpose": "development "}),
            ("project id as text", {"project_id": str(w.project)}),
            ("suite id as text", {"suite_id": str(w.suite)}),
            ("no target", {"model_version_id": None}),
            ("two targets", {"baseline_catalog_entry_id": w.catalog}),
            ("target as text", {"model_version_id": str(w.model_version)}),
            (
                "catalog target as text",
                {"model_version_id": None, "baseline_catalog_entry_id": str(w.catalog)},
            ),
            ("empty bridge run id", {"bridge_run_id": ""}),
            ("bridge run id with a space", {"bridge_run_id": "run 1"}),
            ("bridge run id of 129 chars", {"bridge_run_id": "r" * 129}),
            ("bridge run id not text", {"bridge_run_id": 7}),
            ("uppercase log digest", {"log_sha256": "A" * 64}),
            ("short log digest", {"log_sha256": "1" * 63}),
            ("log digest with a newline", {"log_sha256": "1" * 64 + "\n"}),
            ("log digest not text", {"log_sha256": None}),
            ("empty compatibility tuple", {"compatibility_tuple": ()}),
            ("compatibility tuple as a list", {"compatibility_tuple": list(compat())}),
            ("compatibility pair of three", {"compatibility_tuple": (("a", "b", "c"),)}),
            ("compatibility pair as a list", {"compatibility_tuple": (["a", "b"],)}),
            ("compatibility key uppercase", {"compatibility_tuple": (("Source", "x"),)}),
            ("compatibility key not text", {"compatibility_tuple": ((1, "x"),)}),
            ("compatibility key repeated", {"compatibility_tuple": (("a", "x"), ("a", "y"))}),
            ("compatibility value empty", {"compatibility_tuple": (("a", ""),)}),
            ("compatibility value too long", {"compatibility_tuple": (("a", "x" * 513),)}),
            ("compatibility value not text", {"compatibility_tuple": (("a", 3),)}),
            (
                "compatibility tuple of 33",
                {"compatibility_tuple": tuple((f"k{i}", "v") for i in range(33))},
            ),
            ("no cases", {"cases": ()}),
            ("cases as a list", {"cases": list(run_input(w).cases)}),
            (
                "a case of another type",
                {
                    "cases": (SimpleNamespace(case_id=w.cases[0], category="pass"),)
                    + run_input(w).cases[1:]
                },
            ),
            (
                "a case id as text",
                {
                    "cases": (store.CaseResultInput(case_id=str(w.cases[0]), category="pass"),)
                    + run_input(w).cases[1:]
                },
            ),
            ("a repeated case", {"cases": run_input(w).cases + run_input(w).cases[:1]}),
            (
                "an unknown category",
                {
                    "cases": (store.CaseResultInput(case_id=w.cases[0], category="skipped"),)
                    + run_input(w).cases[1:]
                },
            ),
            (
                "a category with whitespace",
                {
                    "cases": (store.CaseResultInput(case_id=w.cases[0], category="pass "),)
                    + run_input(w).cases[1:]
                },
            ),
            (
                "incomplete run without its blocking code",
                {"cases": run_input(w, CATEGORIES_BLOCKED).cases, "blocking_codes": ()},
            ),
            ("complete run with a blocking code", {"blocking_codes": ("incomplete_run",)}),
            (
                "blocking codes as a list",
                {
                    "cases": run_input(w, CATEGORIES_BLOCKED).cases,
                    "blocking_codes": ["incomplete_run"],
                },
            ),
            (
                "an unknown blocking code",
                {
                    "cases": run_input(w, CATEGORIES_BLOCKED).cases,
                    "blocking_codes": ("incomplete_run", "other"),
                },
            ),
        ]
        for label, over in bad:
            refuses(
                w,
                label,
                "invalid_evaluation_run",
                lambda o=over: record(w, run_input(w, **{"bridge_run_id": "run-bad", **o})),
            )
        ok = record(
            w,
            run_input(
                w,
                bridge_run_id="r" * 128,
                compatibility_tuple=(("a", "x" * 512),) + tuple((f"k{i}", "v") for i in range(31)),
            ),
        )
        check(
            "SHAPE",
            "boundaries accepted: 128-char bridge run id, 512-char value, 32 entries",
            ok.replayed is False,
        )
        one = record(
            w,
            run_input(
                w, bridge_run_id="one-pair", compatibility_tuple=(("inspect_version", "0.3.269"),)
            ),
        )
        check("SHAPE", "a one-entry compatibility tuple is accepted", one.replayed is False)
        upper = record(w, run_input(w, bridge_run_id="Run-UPPER"))
        upper_again = record(w, run_input(w, bridge_run_id="Run-UPPER"))
        check(
            "IDEMPOTENT",
            "a bridge run id is matched exactly (mixed case replays itself)",
            upper.replayed is False
            and upper_again.replayed is True
            and upper_again.run.id == upper.run.id,
        )
        refuses(
            w,
            "unknown project",
            "not_found",
            lambda: record(w, run_input(w, project_id=uuid.uuid4())),
        )
        refuses(
            w,
            "another organization's project",
            "not_found",
            lambda: record(
                w,
                run_input(
                    w,
                    project_id=w.foreign_project,
                    suite_id=w.foreign_suite,
                    model_version_id=w.foreign_version,
                ),
            ),
        )
        refuses(
            w,
            "unknown suite",
            "suite_not_in_project",
            lambda: record(w, run_input(w, suite_id=uuid.uuid4())),
        )
        refuses(
            w,
            "a suite of another project",
            "suite_not_in_project",
            lambda: record(w, run_input(w, suite_id=w.other_project_suite)),
        )
        refuses(
            w,
            "another organization's suite",
            "suite_not_in_project",
            lambda: record(w, run_input(w, suite_id=w.foreign_suite)),
        )
        refuses(
            w,
            "a draft suite",
            "suite_not_locked",
            lambda: record(w, run_input(w, suite_id=w.draft_suite)),
        )
        refuses(
            w,
            "a locked suite with no recorded hash",
            "suite_not_locked",
            lambda: record(w, run_input(w, suite_id=w.locked_no_plan)),
        )
        refuses(
            w,
            "a draft suite with a plan row",
            "suite_not_locked",
            lambda: record(w, run_input(w, suite_id=w.draft_with_plan)),
        )
        refuses(
            w,
            "a recorded hash that is not hex64",
            "suite_not_locked",
            lambda: record(w, run_input(w, suite_id=w.bad_plan)),
        )
        refuses(
            w,
            "a development run of a final suite",
            "suite_purpose_mismatch",
            lambda: record(w, run_input(w, suite_id=w.final_suite)),
        )
        refuses(
            w,
            "a runtime probe of a final suite",
            "suite_purpose_mismatch",
            lambda: record(w, run_input(w, suite_id=w.final_suite, purpose="runtime_probe")),
        )
        refuses(
            w,
            "unknown model version",
            "target_not_in_project",
            lambda: record(w, run_input(w, model_version_id=uuid.uuid4())),
        )
        refuses(
            w,
            "a model version of another project",
            "target_not_in_project",
            lambda: record(w, run_input(w, model_version_id=w.other_project_version)),
        )
        refuses(
            w,
            "another organization's model version",
            "target_not_in_project",
            lambda: record(w, run_input(w, model_version_id=w.foreign_version)),
        )
        refuses(
            w,
            "another organization's catalog entry",
            "target_not_in_project",
            lambda: record(
                w, run_input(w, model_version_id=None, baseline_catalog_entry_id=w.foreign_catalog)
            ),
        )
        refuses(
            w,
            "unknown catalog entry",
            "target_not_in_project",
            lambda: record(
                w, run_input(w, model_version_id=None, baseline_catalog_entry_id=uuid.uuid4())
            ),
        )
        full = run_input(w).cases
        refuses(
            w,
            "a missing case",
            "incomplete_case_accounting",
            lambda: record(w, run_input(w, cases=full[:-1])),
        )
        refuses(
            w,
            "an extra case of another suite",
            "incomplete_case_accounting",
            lambda: record(
                w,
                run_input(
                    w, cases=full + (store.CaseResultInput(case_id=w.stray_case, category="pass"),)
                ),
            ),
        )
        refuses(
            w,
            "a case swapped for another suite's",
            "incomplete_case_accounting",
            lambda: record(
                w,
                run_input(
                    w,
                    cases=full[:-1]
                    + (store.CaseResultInput(case_id=w.stray_case, category="pass"),),
                ),
            ),
        )
        refuses(
            w,
            "an unknown case",
            "incomplete_case_accounting",
            lambda: record(
                w,
                run_input(
                    w,
                    cases=full[:-1]
                    + (store.CaseResultInput(case_id=uuid.uuid4(), category="pass"),),
                ),
            ),
        )
        refuses(
            w,
            "the caller's organization is not the suite's",
            "not_found",
            lambda: record(w, run_input(w), ctx=w.ctx2),
        )


class _Diag:
    def __init__(self, name: Any) -> None:
        self.constraint_name = name


class _Orig(Exception):
    def __init__(self, name: Any) -> None:
        super().__init__("database detail")
        self.diag = _Diag(name)


def part_s_race() -> None:
    def raced(
        w: World, constraint: str | None, *, lose_row: bool = False, data: Any = None
    ) -> str | None:
        """The idempotency lookup misses (a concurrent writer is just committing), the INSERT hits
        the named unique constraint."""
        real_find = store._find_by_bridge_run
        real_flush = w.session.flush
        calls = [0]

        def find(*args: Any) -> Any:
            calls[0] += 1
            if calls[0] == 1 or lose_row:
                return None
            return real_find(*args)

        def flush(*args: Any, **kwargs: Any) -> None:
            if w.session.new:  # the INSERT: fails as the database would, nothing stays pending
                for obj in list(w.session.new):
                    w.session.expunge(obj)
                raise IntegrityError(
                    "INSERT", {}, _Orig(constraint) if constraint else Exception("x")
                )
            real_flush(*args, **kwargs)

        store._find_by_bridge_run = find
        w.session.flush = flush
        try:
            got = record(w, data or run_input(w))
            return f"replayed={got.replayed}"
        except store.EvaluationRunError as exc:
            return exc.code
        except IntegrityError:
            return "IntegrityError"
        finally:
            store._find_by_bridge_run = real_find
            w.session.flush = real_flush

    with sqlite_world() as w:
        first = record(w, run_input(w))
        check(
            "RACE",
            "a lost insert race on the bridge run id replays the winner",
            raced(w, "uq_evaluation_runs_bridge_run") == "replayed=True"
            and w.counts() == (1, 6, 1),
        )
        check(
            "RACE",
            "a lost race against a different result is a conflict",
            raced(w, "uq_evaluation_runs_bridge_run", data=run_input(w, log_sha256="4" * 64))
            == "evaluation_run_conflict",
        )
        check(
            "RACE",
            "a race whose winner cannot be read propagates the database error",
            raced(w, "uq_evaluation_runs_bridge_run", lose_row=True) == "IntegrityError",
        )
        check(
            "RACE",
            "any other constraint propagates as itself",
            raced(w, "fk_evaluation_case_results_case") == "IntegrityError",
        )
        check(
            "RACE",
            "an error without diagnostics propagates as itself",
            raced(w, None) == "IntegrityError",
        )
        check(
            "RACE",
            "the first run is untouched",
            w.counts() == (1, 6, 1) and first.replayed is False,
        )


def view_expected(w: World, run_id: uuid.UUID) -> dict[str, Any]:
    raw = w.raw_run(run_id)
    cases = w.raw_cases(run_id)
    return {
        "id": str(run_id),
        "organization_id": _uuid_text(raw["organization_id"]),
        "project_id": _uuid_text(raw["project_id"]),
        "suite_id": _uuid_text(raw["suite_id"]),
        "purpose": raw["purpose"],
        "status": raw["status"],
        "result_sha256": raw["result_sha256"],
        "log_sha256": raw["log_sha256"],
        "suite_sha256": raw["suite_sha256"],
        "final_test_restricted": False,
        "case_artifacts_restricted": True,  # FTF-0614-P1: no role given -> no artifact references
        "model_version_id": _uuid_text(raw["model_version_id"]),
        "baseline_catalog_entry_id": _uuid_text(raw["baseline_catalog_entry_id"]),
        "bridge_run_id": raw["bridge_run_id"],
        "started_at": None,
        "finished_at": None,
        "total_cases": raw["total_cases"],
        "passed_cases": raw["passed_cases"],
        "failed_cases": raw["failed_cases"],
        "critical_failures": raw["critical_failures"],
        "task_denominator": raw["task_denominator"],
        "independent_group_count": raw["independent_group_count"],
        "blocking_codes": json.loads(raw["blocking_codes"]),
        "compatibility_tuple": json.loads(raw["compatibility_tuple"]),
        "uncertainty_method": None,
        "candidate_freeze_id": None,
        "cost": None,
        "latency_p50_ms": None,
        "latency_p95_ms": None,
        "latency_p99_ms": None,
        "created_by": raw["created_by"],
        "created_at": datetime.fromisoformat(str(raw["created_at"]))
        .replace(tzinfo=None)
        .astimezone(UTC)
        .isoformat(),
        "cases": sorted(
            (
                {
                    "case_id": _uuid_text(c["case_id"]),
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
                for c in cases
            ),
            key=lambda d: d["case_id"],
        ),
    }


def insert_final_row(w: World, *, good_hash: bool = True) -> uuid.UUID:
    """A final-qualification run as only a database-level insert can create one in P5."""
    run_id = uuid.uuid4()
    compat_json = json.dumps({"inspect_version": "0.3.269"})
    values = {
        "id": run_id.hex,
        "organization_id": ORG1.hex,
        "project_id": w.project.hex,
        "suite_id": w.suite.hex,
        "model_version_id": w.model_version.hex,
        "purpose": "final_qualification",
        "status": "completed",
        "log_sha256": "5" * 64,
        "suite_sha256": SUITE_SHA,
        "bridge_run_id": f"final-{run_id.hex[:6]}",
        "total_cases": 1,
        "passed_cases": 1,
        "failed_cases": 0,
        "critical_failures": 0,
        "task_denominator": 1,
        "independent_group_count": 1,
        "compatibility_tuple": compat_json,
        "blocking_codes": "[]",
        "created_by": "sealed-worker",
        "created_at": "2026-12-01 10:00:00.000000",
        "result_sha256": "0" * 64,
    }
    w.session.execute(
        text(
            f"INSERT INTO evaluation_runs ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})"
        ),
        values,
    )
    w.session.execute(
        text(
            "INSERT INTO evaluation_case_results (id, organization_id, project_id, evaluation_run_id, case_id, status, score, created_at) VALUES (:i, :o, :p, :r, :c, 'pass', 1, '2026-12-01 10:00:00.000000')"
        ),
        {
            "i": uuid.uuid4().hex,
            "o": ORG1.hex,
            "p": w.project.hex,
            "r": run_id.hex,
            "c": w.cases[0].hex,
        },
    )
    if good_hash:
        sha = independent_sha(independent_document(w.raw_run(run_id), w.raw_cases(run_id)))
        w.session.execute(
            text("UPDATE evaluation_runs SET result_sha256 = :s WHERE id = :i"),
            {"s": sha, "i": run_id.hex},
        )
    return run_id


def part_s_reads() -> None:
    with sqlite_world() as w:
        got = record(w, run_input(w))
        run_id = got.run.id
        w.session.expire_all()

        def view(
            ctx: TenantContext | None = None,
            project: uuid.UUID | None = None,
            rid: uuid.UUID | None = None,
        ) -> Any:
            return store.get_evaluation_engine_evidence(
                w.session, ctx or w.ctx, project or w.project, rid or run_id
            )

        PASSTHROUGH_ORGS.clear()
        body = view()
        check(
            "READ",
            "the full view equals the stored row and its case rows, exactly",
            body == view_expected(w, run_id),
        )
        check("READ", "reads ran under the caller's organization", set(PASSTHROUGH_ORGS) == {ORG1})
        check(
            "READ",
            "the view is JSON-serializable and content-free",
            json.loads(json.dumps(body)) == body,
        )
        for label, kwargs in (
            ("unknown id", {"rid": uuid.uuid4()}),
            ("another project of the organization", {"project": w.other_project}),
            ("another organization", {"ctx": w.ctx2}),
            (
                "another organization naming its own project",
                {"ctx": w.ctx2, "project": w.foreign_project},
            ),
        ):
            check(
                "READ-404",
                f"{label} -> not_found",
                code_of(lambda k=kwargs: view(**k)) == "not_found",
            )

        final_id = insert_final_row(w)
        w.session.expire_all()
        restricted = view(rid=final_id)
        raw = w.raw_run(final_id)
        check(
            "FINAL-VIEW",
            f"a final-qualification row shows identity, status and digests only ({sorted(restricted)})",
            restricted
            == {
                "id": str(final_id),
                "organization_id": str(ORG1),
                "project_id": str(w.project),
                "suite_id": str(w.suite),
                "purpose": "final_qualification",
                "status": "completed",
                "result_sha256": raw["result_sha256"],
                "log_sha256": "5" * 64,
                "suite_sha256": SUITE_SHA,
                "final_test_restricted": True,
            },
        )
        check(
            "FINAL-VIEW",
            "no count, compatibility tuple or case row in it",
            not {"cases", "total_cases", "passed_cases", "compatibility_tuple", "bridge_run_id"}
            & set(restricted),
        )
        bad_final = insert_final_row(w, good_hash=False)
        check(
            "FINAL-VIEW",
            "a final row is verified before it is redacted",
            code_of(lambda: view(rid=bad_final)) == "evaluation_run_integrity_failed",
        )

        tampers = [
            (
                "passed_cases",
                "UPDATE evaluation_runs SET passed_cases = 3, failed_cases = 3 WHERE id = :i",
            ),
            (
                "status",
                "UPDATE evaluation_runs SET status = 'blocked', blocking_codes = '[\"incomplete_run\"]' WHERE id = :i",
            ),
            (
                "log_sha256",
                "UPDATE evaluation_runs SET log_sha256 = '" + "9" * 64 + "' WHERE id = :i",
            ),
            (
                "suite_sha256",
                "UPDATE evaluation_runs SET suite_sha256 = '" + "8" * 64 + "' WHERE id = :i",
            ),
            ("purpose", "UPDATE evaluation_runs SET purpose = 'runtime_probe' WHERE id = :i"),
            (
                "compatibility tuple",
                'UPDATE evaluation_runs SET compatibility_tuple = \'{"inspect_version": "0.3.270"}\' WHERE id = :i',
            ),
            ("created_by", "UPDATE evaluation_runs SET created_by = 'someone' WHERE id = :i"),
            ("cost", "UPDATE evaluation_runs SET cost = 1 WHERE id = :i"),
            ("latency", "UPDATE evaluation_runs SET latency_p99_ms = 5 WHERE id = :i"),
            ("critical failures", "UPDATE evaluation_runs SET critical_failures = 0 WHERE id = :i"),
            ("groups", "UPDATE evaluation_runs SET independent_group_count = 1 WHERE id = :i"),
            (
                "target",
                "UPDATE evaluation_runs SET model_version_id = NULL, baseline_catalog_entry_id = '"
                + w.catalog.hex
                + "' WHERE id = :i",
            ),
            (
                "stored hash",
                "UPDATE evaluation_runs SET result_sha256 = '" + "7" * 64 + "' WHERE id = :i",
            ),
            (
                "a case status",
                "UPDATE evaluation_case_results SET status = 'pass', score = 1, failure_reason = NULL WHERE evaluation_run_id = :i AND status = 'model_fail'",
            ),
            (
                "a case score",
                "UPDATE evaluation_case_results SET score = 1 WHERE evaluation_run_id = :i AND status = 'tool_fail'",
            ),
            (
                "a case failure reason",
                "UPDATE evaluation_case_results SET failure_reason = 'timeout' WHERE evaluation_run_id = :i AND status = 'infra_error'",
            ),
            (
                "a case latency",
                "UPDATE evaluation_case_results SET latency_ms = 3 WHERE evaluation_run_id = :i AND status = 'pass'",
            ),
            (
                "a case tokens",
                "UPDATE evaluation_case_results SET input_tokens = 3 WHERE evaluation_run_id = :i AND status = 'timeout'",
            ),
            (
                "a case row deleted",
                "DELETE FROM evaluation_case_results WHERE evaluation_run_id = :i AND status = 'timeout'",
            ),
            (
                "a case row moved to another case",
                "UPDATE evaluation_case_results SET case_id = '"
                + w.stray_case.hex
                + "' WHERE evaluation_run_id = :i AND status = 'timeout'",
            ),
        ]
        for label, sql in tampers:
            w.session.execute(text("SAVEPOINT tamper"))
            w.session.execute(text(sql), {"i": run_id.hex})
            w.session.expire_all()
            check(
                "INTEGRITY",
                f"tampered {label} -> evaluation_run_integrity_failed",
                code_of(view) == "evaluation_run_integrity_failed",
            )
            w.session.execute(text("ROLLBACK TO SAVEPOINT tamper"))
            w.session.expire_all()
        check("INTEGRITY", "the untampered row reads again", view() == view_expected(w, run_id))
        w.session.execute(
            text(
                "INSERT INTO evaluation_case_results (id, organization_id, project_id, evaluation_run_id, case_id, status, score, created_at) VALUES (:i, :o, :p, :r, :c, 'pass', 1, '2026-12-01 10:00:00.000000')"
            ),
            {
                "i": uuid.uuid4().hex,
                "o": ORG1.hex,
                "p": w.project.hex,
                "r": run_id.hex,
                "c": w.stray_case.hex,
            },
        )
        w.session.expire_all()
        check(
            "INTEGRITY",
            "an added case row -> evaluation_run_integrity_failed",
            code_of(view) == "evaluation_run_integrity_failed",
        )


def part_s_hash_properties() -> None:
    with sqlite_world() as w:
        a = record(w, run_input(w))
        reversed_input = run_input(
            w,
            cases=tuple(reversed(run_input(w).cases)),
            compatibility_tuple=tuple(reversed(compat())),
            bridge_run_id="run-2",
        )
        b = record(w, reversed_input)
        doc_a = independent_document(w.raw_run(a.run.id), w.raw_cases(a.run.id))
        doc_b = independent_document(w.raw_run(b.run.id), w.raw_cases(b.run.id))
        check(
            "HASH",
            "case order and compatibility order do not change the record (only the bridge run id does)",
            {**doc_a, "bridge_run_id": "x"} == {**doc_b, "bridge_run_id": "x"},
        )
        check(
            "HASH",
            "each stored hash is the independent recompute",
            w.raw_run(b.run.id)["result_sha256"] == independent_sha(doc_b),
        )
        check(
            "HASH",
            "different bridge run ids hash differently",
            w.raw_run(a.run.id)["result_sha256"] != w.raw_run(b.run.id)["result_sha256"],
        )


# ---------------------------------------------------------------------------------------------
# R: the router over a stand-in store
# ---------------------------------------------------------------------------------------------

ISSUER = "https://idp.example"
PROJECT = uuid.UUID("cccccccc-0000-4000-8000-00000000c003")
RUN = uuid.UUID("dddddddd-0000-4000-8000-00000000d004")
URL = f"/api/v1/organizations/{ORG1}/projects/{PROJECT}/evaluations/{RUN}/engine-evidence"
VIEW = {"id": str(RUN), "purpose": "development", "final_test_restricted": False, "cases": []}


class Stub:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.roles: list[Any] = []
        self.raise_exc: BaseException | None = None
        self.body: dict[str, Any] = dict(VIEW)
        self.principals = {
            f"{label}:{role.value}": AuthenticatedPrincipal(
                issuer=ISSUER, subject=f"user-{label}-{role.value}"
            )
            for label in ("org1", "org2")
            for role in Role
        }
        self.memberships = {
            (ISSUER, f"user-{label}-{role.value}", org): role
            for label, org in (("org1", ORG1), ("org2", ORG2))
            for role in Role
        }

    def principal_resolver(self, request: Any) -> AuthenticatedPrincipal | None:
        return self.principals.get(request.headers.get("x-test-principal", ""))

    def role_lookup(self, issuer: str, subject: str, organization_id: uuid.UUID) -> Role | None:
        return self.memberships.get((issuer, subject, organization_id))

    @contextlib.contextmanager
    def session_for(self, factory: Any, context: Any) -> Iterator[Any]:
        yield SimpleNamespace(factory=factory, context=context)

    def get(
        self, session: Any, context: Any, project_id: Any, run_id: Any, *, role: Any = None
    ) -> Any:
        # FTF-0614-P1: the route passes the caller's role (case artifact references)
        self.roles.append(role)
        self.calls.append((session, context, project_id, run_id))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.body


SESSION_FACTORY = object()


@contextlib.contextmanager
def served(mod: ModuleType) -> Iterator[tuple[TestClient, Stub]]:
    stub = Stub()
    saved = (mod.tenant_scoped_session_for, mod.get_evaluation_engine_evidence)
    mod.tenant_scoped_session_for = stub.session_for
    mod.get_evaluation_engine_evidence = stub.get
    app = FastAPI()
    app.include_router(
        mod.build_evaluation_run_router(
            SESSION_FACTORY,
            principal_resolver=stub.principal_resolver,
            role_lookup=stub.role_lookup,
        )
    )
    try:
        with TestClient(app) as client:
            yield client, stub
    finally:
        mod.tenant_scoped_session_for, mod.get_evaluation_engine_evidence = saved


def part_r() -> None:
    check(
        "ROUTER",
        "readers are exactly the evaluation-suite GET's readers",
        routes.READ_ROLES is EVALUATION_SUITE_READ_ROLES and set(routes.READ_ROLES) == set(Role),
    )
    check("ROUTER", "the path", routes.ENGINE_EVIDENCE_PATH == PATH)
    with served(routes) as (client, stub):
        for role in Role:
            stub.calls.clear()
            r = client.get(URL, headers={"x-test-principal": f"org1:{role.value}"})
            ok = r.status_code == 200 and r.json() == VIEW and len(stub.calls) == 1
            call = stub.calls[0] if stub.calls else None
            check("ROUTER", f"{role.value} reads ({r.status_code})", ok)
            check(
                "ROUTER",
                f"{role.value}: the store gets the session, the path's organization context, project and run",
                call is not None
                and call[0].factory is SESSION_FACTORY
                and call[1] == TenantContext(organization_id=ORG1)
                and call[2] == PROJECT
                and call[3] == RUN,
            )
        stub.calls.clear()
        r = client.get(URL)
        check(
            "ROUTER",
            f"no session -> 401 ({r.status_code})",
            (r.status_code, r.json()) == (401, {"detail": "not_authenticated"})
            and stub.calls == [],
        )
        r = client.get(URL, headers={"x-test-principal": "org2:organization_admin"})
        check(
            "ROUTER",
            f"a member of another organization is refused before the store ({r.status_code})",
            r.status_code == 403 and stub.calls == [],
        )
        for code, status in store.STORE_ERROR_CODES.items():
            stub.raise_exc = store.EvaluationRunError(code)
            r = client.get(URL, headers={"x-test-principal": "org1:viewer"})
            check(
                "ROUTER",
                f"store {code} -> {status}",
                (r.status_code, r.json()) == (status, {"detail": code}),
            )
        stub.raise_exc = TenantContextError("no tenant")
        r = client.get(URL, headers={"x-test-principal": "org1:viewer"})
        check(
            "ROUTER",
            "a tenant context error is the same 404 not_found",
            (r.status_code, r.json()) == (404, {"detail": "not_found"}),
        )
        stub.raise_exc = None
        stub.body = {"id": str(RUN), "final_test_restricted": True}
        r = client.get(URL, headers={"x-test-principal": "org1:organization_admin"})
        check(
            "ROUTER",
            "the final view is served exactly as the store shaped it",
            r.json() == {"id": str(RUN), "final_test_restricted": True},
        )
        for method in ("post", "put", "patch", "delete"):
            r = client.request(
                method.upper(), URL, headers={"x-test-principal": "org1:organization_admin"}
            )
            check("ROUTER", f"no {method} route ({r.status_code})", r.status_code == 405)
        r = client.get(
            f"/api/v1/organizations/{ORG1}/projects/{PROJECT}/evaluations/not-a-uuid/engine-evidence",
            headers={"x-test-principal": "org1:viewer"},
        )
        check("ROUTER", "a malformed run id never reaches the store", r.status_code == 422)
    router = routes.build_evaluation_run_router(lambda: None)
    mounted = {
        (route.path, m)
        for route in router.routes
        for m in route.methods
        if m not in ("HEAD", "OPTIONS")
    }
    check("ROUTER", f"exactly one GET is mounted: {mounted}", mounted == {(PATH, "GET")})


# ---------------------------------------------------------------------------------------------
# C: the 06 contract
# ---------------------------------------------------------------------------------------------


def part_c() -> None:
    spec = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    paths = spec["paths"]
    engine = [p for p in paths if "/evaluations/" in p]
    check("CONTRACT", f"exactly one evaluations path, the router's: {engine}", engine == [PATH])
    operations = {m for m in paths[PATH] if m != "parameters"}
    check("CONTRACT", "it declares GET only", operations == {"get"})
    responses = set(paths[PATH]["get"]["responses"])
    check(
        "CONTRACT", "200/401/403/404/500 declared", responses == {"200", "401", "403", "404", "500"}
    )
    schemas = spec["components"]["schemas"]
    with sqlite_world() as w:
        got = record(w, run_input(w))
        full = store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, got.run.id)
        final_id = insert_final_row(w)
        restricted = store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, final_id)
    check(
        "CONTRACT",
        "the full schema's properties are the store's view keys",
        set(schemas["EvaluationEngineEvidenceFull"]["properties"])
        == set(full)
        == set(schemas["EvaluationEngineEvidenceFull"]["required"]),
    )
    check(
        "CONTRACT",
        "the restricted schema's properties are the restricted view keys",
        set(schemas["EvaluationEngineEvidenceRestricted"]["properties"])
        == set(restricted)
        == set(schemas["EvaluationEngineEvidenceRestricted"]["required"]),
    )
    # FTF-0614-P1: the four case-artifact fields are optional (served to artifact reader roles)
    artifact_keys = {f"{k}_{p}" for k in ("raw_output", "tool_trace") for p in ("uri", "sha256")}
    check(
        "CONTRACT",
        "the case schema's properties are the case view keys",
        set(schemas["EvaluationCaseResult"]["properties"]) == set(full["cases"][0]) | artifact_keys
        and set(schemas["EvaluationCaseResult"]["required"]) == set(full["cases"][0]),
    )
    check(
        "CONTRACT",
        "the category enum is the store's",
        schemas["EvaluationCaseResultStatus"]["enum"] == list(CATEGORIES),
    )
    check(
        "CONTRACT",
        "the purpose enum is the store's",
        schemas["EvaluationRunPurpose"]["enum"] == list(store.PURPOSES),
    )
    domain = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["$defs"]
    check(
        "CONTRACT",
        "the domain schema mirrors the enums",
        domain["EvaluationCaseResultStatus"]["enum"] == list(CATEGORIES)
        and domain["EvaluationRunPurpose"]["enum"] == list(store.PURPOSES)
        and domain["EvaluationRunStatus"]["enum"] == ["completed", "blocked"],
    )
    check(
        "CONTRACT",
        "raw output / tool trace appear only as the optional FTF-0614-P1 reference fields",
        all(k not in schemas["EvaluationCaseResult"]["required"] for k in artifact_keys)
        and "raw_output_text" not in OPENAPI_PATH.read_text()
        and '"raw_output"' not in SCHEMA_PATH.read_text(),
    )


# ---------------------------------------------------------------------------------------------
# W: wiring
# ---------------------------------------------------------------------------------------------


def _full_app_env() -> dict[str, str]:
    return {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:s3cr3t@db.internal:5432/sovra",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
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


def part_w() -> None:
    main = MAIN_PATH.read_text(encoding="utf-8")
    check(
        "WIRED",
        "main.py imports the router factory",
        "from app.evaluation.evaluation_run_routes import build_evaluation_run_router\n" in main,
    )
    check(
        "WIRED",
        "main.py mounts it once with the shared resolver and lookup",
        len(
            re.findall(
                r"app\.include_router\(\s*build_evaluation_run_router\(\s*session_factory, principal_resolver=principal_resolver, role_lookup=role_lookup\s*\)\s*\)",
                main,
            )
        )
        == 1
        and main.count("build_evaluation_run_router") == 2,
    )
    callers = find_callers("build_evaluation_run_router", SOURCE_ROOTS)
    check(
        "WIRED",
        f"the live caller is main.py: {callers}",
        any(str(c).endswith("apps/api/app/main.py") for c in callers),
    )
    env = _full_app_env()
    added = set(env) - set(os.environ)
    old = {k: os.environ[k] for k in env if k in os.environ}
    os.environ.update(env)
    try:
        import app.main as main_module

        app = main_module.create_app()
    finally:
        for key in added:
            os.environ.pop(key, None)
        os.environ.update(old)

    def flatten(items: Any, context: Any = None) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        for route in items:
            if type(route).__name__ == "_IncludedRouter":
                child = (
                    route.include_context
                    if context is None
                    else context.combine(route.include_context)
                )
                out.extend(flatten(route.original_router.routes, child))
            elif getattr(route, "methods", None):
                out.append((context.path_for(route) if context is not None else route.path, route))
        return out

    served_ops = {
        (p, m)
        for p, r in flatten(list(app.routes))
        for m in r.methods
        if "/evaluations/" in p and m not in ("HEAD", "OPTIONS")
    }
    check(
        "WIRED",
        f"the real app serves exactly the engine-evidence GET: {served_ops}",
        served_ops == {(PATH, "GET")},
    )
    with TestClient(app) as client:
        r = client.get(URL)
        check(
            "WIRED",
            f"the real app answers without a session with 401 ({r.status_code})",
            (r.status_code, r.json()) == (401, {"detail": "not_authenticated"}),
        )
        r = client.get(URL, headers={"x-test-principal": "org1:organization_admin"})
        check("WIRED", "the real app ignores a forged test-principal header", r.status_code == 401)


# ---------------------------------------------------------------------------------------------
# K: the worker composer over a real P3 run
# ---------------------------------------------------------------------------------------------


def part_k() -> None:
    spec = importlib.util.spec_from_file_location(
        "ftf_r004_p3_fixtures_p5", ROOT / "tests" / "tasks" / "test_ftf_r004_p3.py"
    )
    assert spec and spec.loader
    p3 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p3)
    from workers.evaluation.adapters.inspect_adapter import evaluation_run_recorder as recorder
    from workers.evaluation.adapters.inspect_adapter.result_reader import (
        ResultReaderError,
        normalize_bridge_run,
    )

    from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (
        build_isolated_tool_backend_adapter,
    )

    adapter = build_isolated_tool_backend_adapter()
    case_set = p3._case_set()
    result = p3._run(adapter, case_set, run_id="run-p5-k")
    sink_calls: list[tuple[Any, ...]] = []
    sentinel = object()

    def sink(session: Any, context: Any, record_: Any, *, actor: Any) -> Any:
        sink_calls.append((session, context, record_, actor))
        return sentinel

    session, ctx = object(), TenantContext(organization_id=ORG1)
    version = uuid.uuid4()
    opened: list[Any] = []
    held: list[Any] = []

    @contextlib.contextmanager
    def open_session() -> Iterator[Any]:
        # stands in for a tenant session: it holds a connected inet socket while open, so the
        # composer only succeeds if it opens the session AFTER the guarded normalization
        listener = socket.create_server(("127.0.0.1", 0))
        conn = socket.create_connection(listener.getsockname())
        held.append(conn)
        opened.append(session)
        try:
            yield session
        finally:
            conn.close()
            listener.close()

    got = recorder.record_bridge_run(
        open_session,
        ctx,
        result,
        case_set,
        adapter,
        purpose="development",
        actor=WRITER,
        model_version_id=version,
        recorder=sink,
    )
    check(
        "COMPOSE",
        "the sink's result is returned, called once with the session (opened once, after the "
        "guarded normalization, while it holds a connection), context and actor",
        got is sentinel
        and opened == [session]
        and len(held) == 1
        and len(sink_calls) == 1
        and sink_calls[0][0] is session
        and sink_calls[0][1] is ctx
        and sink_calls[0][3] is WRITER,
    )
    rec = sink_calls[0][2]
    normalized = normalize_bridge_run(result, case_set, adapter)
    attestation = dataclasses.asdict(result.pinned_attestation)
    attestation.pop("observed_at_epoch_seconds")
    expected_compat = tuple(
        sorted(
            {
                **attestation,
                "inspect_version": result.inspect_version,
                "inspect_ai_lock_sha256": result.inspect_ai_lock_sha256,
            }.items()
        )
    )
    check(
        "COMPOSE",
        "the store input is the normalized run: project/suite from the set, P3 run id and log digest, blocking codes, every case",
        type(rec) is store.EvaluationRunInput
        and rec.project_id == uuid.UUID(case_set.project_id)
        and rec.suite_id == uuid.UUID(case_set.suite_id)
        and rec.purpose == "development"
        and rec.model_version_id == version
        and rec.baseline_catalog_entry_id is None
        and rec.bridge_run_id == "run-p5-k" == result.run_id
        and rec.log_sha256 == result.log_sha256
        and rec.blocking_codes == normalized.blocking_codes == ()
        and rec.cases
        == tuple(
            store.CaseResultInput(case_id=uuid.UUID(c.case_id), category=c.category)
            for c in normalized.cases
        )
        and [c.category for c in rec.cases] == ["pass", "pass"],
    )
    check(
        "COMPOSE",
        f"the compatibility tuple is the pinned attestation (no observation time) plus the pinned Inspect version and the P6 lock digest: {rec.compatibility_tuple}",
        rec.compatibility_tuple == expected_compat
        and ("inspect_version", "0.3.269") in rec.compatibility_tuple
        and len(result.inspect_ai_lock_sha256) == 64
        and all(k != "observed_at_epoch_seconds" for k, _ in rec.compatibility_tuple),
    )
    check(
        "COMPOSE",
        "the composed input is valid for the store's own shape check",
        code_of(lambda: store._checked(rec)) is None,
    )
    catalog = uuid.uuid4()
    recorder.record_bridge_run(
        open_session,
        ctx,
        result,
        case_set,
        adapter,
        purpose="runtime_probe",
        actor=WRITER,
        baseline_catalog_entry_id=catalog,
        recorder=sink,
    )
    rec2 = sink_calls[-1][2]
    check(
        "COMPOSE",
        "purpose and a baseline target pass through",
        (rec2.purpose, rec2.model_version_id, rec2.baseline_catalog_entry_id)
        == ("runtime_probe", None, catalog),
    )
    original = Path(result.log_path).read_bytes()
    Path(result.log_path).write_bytes(original + b"x")
    calls_before = len(sink_calls)
    opened_before = len(opened)
    try:
        recorder.record_bridge_run(
            open_session,
            ctx,
            result,
            case_set,
            adapter,
            purpose="development",
            actor=WRITER,
            model_version_id=version,
            recorder=sink,
        )
        refused = "NO_RAISE"
    except ResultReaderError as exc:
        refused = exc.code
    finally:
        Path(result.log_path).write_bytes(original)
    check(
        "COMPOSE",
        f"a tampered log is refused by P4, the session is never opened and nothing reaches the "
        f"store ({refused})",
        refused == "score_log_tampered"
        and len(sink_calls) == calls_before
        and len(opened) == opened_before,
    )
    # a connection already open when the composer is called (a pooled or open database
    # connection) is refused by the network guard: no session opened, nothing written
    from workers.evaluation.adapters.inspect_adapter.runtime_bridge import BridgeError

    proc, port = p3._external_peer()
    open_conn = socket.create_connection(("127.0.0.1", port))
    try:
        recorder.record_bridge_run(
            open_session,
            ctx,
            result,
            case_set,
            adapter,
            purpose="development",
            actor=WRITER,
            model_version_id=version,
            recorder=sink,
        )
        blocked = "NO_RAISE"
    except BridgeError as exc:
        blocked = exc.code
    finally:
        open_conn.close()
        p3._peer_received(proc)
    check(
        "COMPOSE",
        f"called while a connection is open -> outbound_call_blocked, the session is never opened "
        f"and nothing reaches the store ({blocked})",
        blocked == "outbound_call_blocked"
        and len(sink_calls) == calls_before
        and len(opened) == opened_before,
    )
    check(
        "COMPOSE",
        "the default recorder is the real store call",
        recorder.record_bridge_run.__kwdefaults__["recorder"] is store.record_evaluation_run,
    )
    src = (ROOT / "apps" / "api" / "app" / "evaluation" / "evaluation_run_store.py").read_text() + (
        ROOT / "apps" / "api" / "app" / "evaluation" / "evaluation_run_routes.py"
    ).read_text()
    check(
        "COMPOSE",
        "the API modules never import inspect_ai",
        "import inspect_ai" not in src and "from inspect_ai" not in src,
    )


def main() -> None:
    part_m()
    part_m_sql()
    part_s_constants()
    part_s_record()
    part_s_refusals()
    part_s_race()
    part_s_reads()
    part_s_hash_properties()
    part_r()
    part_c()
    part_w()
    part_k()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} evaluation runs: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
