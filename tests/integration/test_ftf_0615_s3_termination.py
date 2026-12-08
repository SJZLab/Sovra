#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 S3 -- real-PostgreSQL proof of the stored case termination (migration 0060).

Real service: PostgreSQL 16 (the migration owner and the restricted `sovra_app` role, row-level
security). Proves:

  - alembic upgrade / downgrade to 0059 by name (the five columns are gone) / upgrade; exactly
    one head, with 0060 on its chain (never pinned as the head itself);
  - the five nullable columns and the nine CHECK constraints exist; row-level security is still
    ENABLE + FORCE; `sovra_app` still holds SELECT and INSERT only on `evaluation_case_results`;
  - the store, as `sovra_app` under the tenant context, records a run with each case's
    termination; the row holds it, `result_sha256` covers it, the engine-evidence view serves it;
    a run recorded without terminations stores NULLs and keeps a document without them;
  - the database refuses, as the migration owner (bypassing the store): two of the three labels,
    an unknown reason, an unknown detection, retries over steps, a negative count, a loop or a
    step-limit end stored as anything but `model_fail`; `sovra_app` cannot UPDATE a termination;
  - Law 18: organization 2 reads none of organization 1's case rows (row-level security) and
    cannot insert or change one; a run read under another project or by another organization's
    principal is `not_found`;
  - an owner-level relabel of a stored loop is `evaluation_run_integrity_failed` on read.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0615_s3_termination.py
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402

CID = "FTF-0615-S3"
FAILURES: list[str] = []
CHECKS = [0]
REVISION = "0060_case_termination"
DOWN_REVISION = "0059_compute_cost_ledger"
WORKER = store.EvaluationRunActor("worker", "evaluation-worker", "evaluator", "req-0615-s3")
Term = store.CaseTermination
CONSTRAINTS = {
    "ck_evaluation_case_results_termination_complete",
    "ck_evaluation_case_results_termination_reason",
    "ck_evaluation_case_results_tool_loop_detection",
    "ck_evaluation_case_results_step_unit",
    "ck_evaluation_case_results_retries_known",
    "ck_evaluation_case_results_steps_known",
    "ck_evaluation_case_results_step_unit_source",
    "ck_evaluation_case_results_termination_counts",
    "ck_evaluation_case_results_runaway_is_failure",
}


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} case termination real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} case termination real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0614_p1_case_artifacts.py")


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    # by name, not "-1": later migrations may sit on top of this one
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    done = p1._alembic(["downgrade", DOWN_REVISION], migration_url)
    check(f"alembic downgrade {DOWN_REVISION} runs cleanly\n{done.stderr}", done.returncode == 0)
    with create_engine(migration_url).connect() as conn:
        gone = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'evaluation_case_results' AND column_name IN ('termination_reason', 'tool_loop_detection', 'steps_used', 'step_unit', 'retries')"
            )
        ).scalar_one()
    check("the downgrade drops the five termination columns", gone == 0)
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly again\n{done.stderr}", done.returncode == 0)
    heads = p1._alembic(["heads"], migration_url)
    history = p1._alembic(["history"], migration_url)
    check(
        f"exactly one head, with {REVISION} on its chain ({heads.stdout.strip()})",
        heads.stdout.count("(head)") == 1
        and (
            f"{DOWN_REVISION} -> {REVISION} " in history.stdout
            or f"{DOWN_REVISION} -> {REVISION}," in history.stdout
        ),
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_engine = create_engine(p1._app_role_url(migration_url, app_password))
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
    for name, kind, length in (
        ("termination_reason", "character varying", 32),
        ("tool_loop_detection", "character varying", 24),
        ("steps_used", "integer", None),
        ("step_unit", "character varying", 24),
        ("retries", "integer", None),
    ):
        c = cols.get(name, {})
        check(
            f"column {name} is a nullable {kind}",
            c.get("is_nullable") == "YES"
            and c.get("data_type") == kind
            and c.get("character_maximum_length") == length,
        )
    constraints = {
        r["conname"]
        for r in rows(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'evaluation_case_results'::regclass AND contype = 'c'"
        )
    }
    check("the nine termination checks exist", CONSTRAINTS <= constraints)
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

    # ---- the store as sovra_app -----------------------------------------------------------------
    w = p1.seed(owner, factory)
    org1, org2, cases = w["org1"], w["org2"], w["cases"]
    c1, c2, c3 = cases["c-01"], cases["c-02"], cases["c-03"]
    ctx1, ctx2 = TenantContext(org1), TenantContext(org2)
    terms = {
        c1: Term("loop_detected", "active", 3, "tool_dispatch", 0),
        c2: Term("completed", "state_unobservable", 2, "tool_dispatch", 1),
        c3: Term("max_steps_exceeded", "active", 5, "tool_dispatch", 3),
    }
    cats = {c1: "model_fail", c2: "pass", c3: "model_fail"}

    def run_input(bridge: str, with_terms: bool = True) -> store.EvaluationRunInput:
        return store.EvaluationRunInput(
            project_id=w["p1"],
            suite_id=w["suite"],
            purpose="development",
            model_version_id=w["v1"],
            baseline_catalog_entry_id=None,
            bridge_run_id=bridge,
            log_sha256="b" * 64,
            blocking_codes=(),
            compatibility_tuple=(("inspect_version", "0.3.269"),),
            cases=tuple(
                store.CaseResultInput(
                    case_id=c, category=k, termination=terms[c] if with_terms else None
                )
                for c, k in cats.items()
            ),
        )

    def record(data: store.EvaluationRunInput, ctx: TenantContext = ctx1) -> Any:
        with tenant_scoped_session_for(factory, ctx) as s:
            return store.record_evaluation_run(s, ctx, data, actor=WORKER)

    recorded = record(run_input(f"s3-run-{uuid.uuid4().hex[:8]}"))
    run_id = recorded.run.id
    stored = {
        r["case_id"]: r
        for r in rows(
            "SELECT * FROM evaluation_case_results WHERE evaluation_run_id = :r", r=run_id
        )
    }
    check(
        "each row stores its case's termination, as recorded",
        {
            c: Term(
                r["termination_reason"],
                r["tool_loop_detection"],
                r["steps_used"],
                r["step_unit"],
                r["retries"],
            )
            for c, r in stored.items()
        }
        == terms,
    )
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
        document = store.result_document(run_obj, case_objs)
        check(
            "result_sha256 covers the stored terminations",
            store.canonical_sha256(document) == run_obj.result_sha256
            and all("termination_reason" in c for c in document["cases"]),
        )
    with tenant_scoped_session_for(factory, ctx1) as s:
        view = store.get_evaluation_engine_evidence(s, ctx1, w["p1"], run_id)
    check(
        "the engine-evidence view serves each case's termination",
        {
            uuid.UUID(c["case_id"]): Term(
                c["termination_reason"],
                c["tool_loop_detection"],
                c["steps_used"],
                c["step_unit"],
                c["retries"],
            )
            for c in view["cases"]
        }
        == terms,
    )
    bare = record(run_input(f"s3-bare-{uuid.uuid4().hex[:8]}", with_terms=False))
    nulls = rows(
        "SELECT termination_reason, tool_loop_detection, steps_used, step_unit, retries FROM evaluation_case_results WHERE evaluation_run_id = :r",
        r=bare.run.id,
    )
    check(
        "a run recorded without terminations stores NULLs",
        nulls and all(set(r.values()) == {None} for r in nulls),
    )
    with tenant_scoped_session_for(factory, ctx2) as s:
        seen = s.execute(
            select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == run_id
            )
        ).all()
    check("organization 2 reads none of organization 1's case rows", seen == [])

    def view_as(ctx: TenantContext, project: Any) -> Any:
        def go() -> Any:
            with tenant_scoped_session_for(factory, ctx) as s:
                return store.get_evaluation_engine_evidence(s, ctx, project, run_id)

        return go

    check(
        "another project's principal reads no termination: the run under another project id is not_found",
        p1.code_of(view_as(ctx1, uuid.uuid4())) == "not_found"
        and p1.code_of(view_as(ctx1, w["p2"])) == "not_found",
    )
    check(
        "another organization's principal reads no termination: org 2 asking for org 1's run is not_found",
        p1.code_of(view_as(ctx2, w["p1"])) == "not_found"
        and p1.code_of(view_as(ctx2, w["p2"])) == "not_found",
    )

    def foreign_insert() -> None:
        with tenant_scoped_session_for(factory, ctx2) as s:
            s.execute(
                text(
                    "INSERT INTO evaluation_case_results (id, organization_id, project_id, evaluation_run_id, case_id, status, score, failure_reason, termination_reason, tool_loop_detection, steps_used, retries, created_at) "
                    "VALUES (:id, :o, :p, :r, :c, 'pass', 1, NULL, 'completed', 'active', 1, 0, now())"
                ),
                {"id": uuid.uuid4(), "o": org1, "p": w["p1"], "r": run_id, "c": uuid.uuid4()},
            )

    got = p1.code_of(foreign_insert)
    check(
        f"organization 2's principal cannot write a termination row into organization 1 (row-level security, {got})",
        got == "db:InsufficientPrivilege",
    )

    def foreign_update() -> None:
        with tenant_scoped_session_for(factory, ctx2) as s:
            s.execute(
                text(
                    "UPDATE evaluation_case_results SET termination_reason = 'completed' WHERE evaluation_run_id = :r"
                ),
                {"r": run_id},
            )

    got = p1.code_of(foreign_update)
    check(
        f"... nor change one ({got})",
        got == "db:InsufficientPrivilege",
    )

    # ---- the database itself (migration owner, bypassing the store) --------------------------------
    row = stored[c2]["id"]

    def owner_set(assignments: str, row_id: Any = row) -> Any:
        def go() -> None:
            with owner.begin() as conn:
                conn.execute(
                    text(f"UPDATE evaluation_case_results SET {assignments} WHERE id = :i"),
                    {"i": row_id},
                )

        return go

    for label, assignments, target in (
        ("two of the three labels set together", "tool_loop_detection = NULL, retries = NULL", row),
        ("no step count where calls are seen", "steps_used = NULL", row),
        (
            "no step count in model turns where no call is seen",
            "tool_loop_detection = 'calls_unobserved', step_unit = 'model_turn', steps_used = NULL, retries = NULL",
            row,
        ),
        (
            "a step count with no termination",
            "termination_reason = NULL, tool_loop_detection = NULL, step_unit = NULL, retries = NULL",
            row,
        ),
        ("a NULL step unit", "step_unit = NULL", row),
        ("unknown retries where calls are seen", "retries = NULL", row),
        (
            "a reported count where calls are seen",
            "step_unit = 'reported_tool_call', retries = NULL",
            row,
        ),
        (
            "a fabricated 0 retries where no call is seen",
            "tool_loop_detection = 'calls_unobserved', step_unit = 'reported_tool_call', retries = 0",
            row,
        ),
        (
            "a dispatched count where no call is seen",
            "tool_loop_detection = 'calls_unobserved', step_unit = 'tool_dispatch', retries = NULL",
            row,
        ),
        (
            "a reported count where calls are seen, even with known retries",
            "step_unit = 'reported_tool_call', retries = 0",
            row,
        ),
        (
            "a negative reported count where no call is seen",
            "tool_loop_detection = 'calls_unobserved', step_unit = 'reported_tool_call', steps_used = -1, retries = NULL",
            row,
        ),
        ("an unknown step unit", "step_unit = 'turn'", row),
        ("an unknown reason", "termination_reason = 'looped'", row),
        ("an upper-case reason", "termination_reason = 'COMPLETED'", row),
        ("an unknown detection", "tool_loop_detection = 'unknown'", row),
        ("retries over steps", "retries = 3", row),
        ("a negative step count", "steps_used = -1, retries = 0", row),
        ("a negative retry count", "retries = -1", row),
        ("a loop stored as pass", "termination_reason = 'loop_detected'", row),
        (
            "a step-limit end stored as cancelled",
            "status = 'cancelled', score = NULL, failure_reason = 'cancelled'",
            stored[c3]["id"],
        ),
    ):
        got = p1.code_of(owner_set(assignments, target))
        check(
            f"the database refuses {label} ({got})",
            got == "db:CheckViolation",
        )
    check(
        "the database accepts a complete, consistent termination",
        p1.code_of(owner_set("steps_used = 4, retries = 4")) is None,
    )
    check(
        "... and more retries than steps when a step is a model turn (one turn, several calls)",
        p1.code_of(owner_set("step_unit = 'model_turn', steps_used = 1, retries = 3")) is None,
    )
    check(
        "... and the adapter's reported count with unknown retries where no call is seen",
        p1.code_of(
            owner_set(
                "tool_loop_detection = 'calls_unobserved', step_unit = 'reported_tool_call', steps_used = 3, retries = NULL"
            )
        )
        is None,
    )
    check(
        "... and no count where none exists: an unobserved backend's case invoked with no result",
        p1.code_of(
            owner_set(
                "tool_loop_detection = 'calls_unobserved', step_unit = 'reported_tool_call', steps_used = NULL, retries = NULL"
            )
        )
        is None,
    )
    check(
        "... and (S4) model turns on a backend whose calls are not seen",
        p1.code_of(owner_set("step_unit = 'model_turn', steps_used = 2")) is None,
    )

    def app_update() -> None:
        with tenant_scoped_session_for(factory, ctx1) as s:
            s.execute(
                text(
                    "UPDATE evaluation_case_results SET termination_reason = 'completed' WHERE id = :i"
                ),
                {"i": stored[c1]["id"]},
            )

    got = p1.code_of(app_update)
    check(f"sovra_app cannot UPDATE a termination ({got})", got == "db:InsufficientPrivilege")

    with owner.begin() as conn:
        conn.execute(
            text("UPDATE evaluation_case_results SET termination_reason = 'error' WHERE id = :i"),
            {"i": stored[c1]["id"]},
        )

    def read() -> Any:
        with tenant_scoped_session_for(factory, ctx1) as s:
            return store.get_evaluation_engine_evidence(s, ctx1, w["p1"], run_id)

    check(
        "an owner-level relabel of a stored loop is evaluation_run_integrity_failed on read",
        p1.code_of(read) == "evaluation_run_integrity_failed",
    )
    _finish()


if __name__ == "__main__":
    main()
