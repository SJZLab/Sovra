#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 F1 -- real-PostgreSQL proof of the status/reason pair (migration 0063).

Real service: PostgreSQL 16 (the migration owner and the restricted `sovra_app` role, row-level
security). Proves:

  - alembic upgrade / downgrade to 0062 by name (the constraint is gone, nothing else changes) /
    upgrade; exactly one head, with 0063 on its chain (never pinned as the head itself);
  - `ck_evaluation_case_results_status_reason` exists; row-level security is still ENABLE + FORCE;
    the table's policies and `sovra_app`'s grants (SELECT, INSERT) are what they were at 0062;
  - the certifier's probe: the store, as `sovra_app`, records a run with a `model_fail` +
    `tool_policy_violation` case; the migration owner's UPDATE of that row to `pass` (and its
    `result_sha256` rewritten from `result_document` in the same transaction) is refused by this
    CHECK, and the run still reads as recorded; every pair outside the table is refused, every
    pair in it accepted;
  - FTF-0615-F1-B: the runbook's pre-upgrade query (docs/operations/upgrade_preflight.md), as
    the migration owner, lists nothing where the check holds, and in the scratch copy below lists
    exactly the committed row the check refuses, which blocks adding the check;
  - with the constraint dropped in a scratch copy of the database (CREATE DATABASE ... TEMPLATE),
    the same probe commits there and the engine-evidence view, as `sovra_app`, refuses the
    self-consistent row (`evaluation_run_integrity_failed`), never serving it.

Requires `SOVRA_DATABASE_URL` (migration owner, allowed to create a database) and
`SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0615_f1_status_reason.py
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
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402

CID = "FTF-0615-F1"
FAILURES: list[str] = []
CHECKS = [0]
REVISION = "0063_case_status_reason_pair"
DOWN_REVISION = "0062_tool_call_parser"
CHECK_NAME = "ck_evaluation_case_results_status_reason"
WORKER = store.EvaluationRunActor("worker", "evaluation-worker", "evaluator", "req-0615-f1")
Term = store.CaseTermination


PREFLIGHT_DOC = ROOT / "docs" / "operations" / "upgrade_preflight.md"
PREFLIGHT_MARKER = "<!-- preflight: 0063_case_status_reason_pair -->"


def _preflight_query() -> str:
    """FTF-0615-F1-B: the runbook's 0063 query, the sql block right after its marker (the task
    proof pins it to the migration's condition; here it runs on PostgreSQL 16)."""
    doc = PREFLIGHT_DOC.read_text(encoding="utf-8")
    rest = doc[doc.index(PREFLIGHT_MARKER) + len(PREFLIGHT_MARKER) :].lstrip("\n")
    body, fence, _ = rest.removeprefix("```sql\n").partition("\n```")
    assert fence, "the runbook's 0063 block is not closed"  # noqa: S101 -- a broken runbook
    return body


def _statements() -> list[str]:
    """The block's statements in order: the role guard (a DO block, F1B-A1), then each `;`
    statement after it (`SET row_security = off;`, the query)."""
    role_guard, found, rest = _preflight_query().partition("$$;\n")
    if not found:  # a block without a role guard: its `;` statements only
        role_guard, rest = "", role_guard
    head = [f"{role_guard}$$"] if found else []
    return head + [part.strip() for part in rest.split(";\n") if part.strip()]


def _listed(engine: Any, *, separate: bool = False) -> list[Any]:
    """The block as an operator runs it: its statements in order on one session, or (`separate`)
    each on its own connection, as a client that drops session state would; the ids listed."""
    *guards, query = _statements()
    if separate:
        # a NEW connection per statement (no pool): nothing a statement set survives to the next
        apart = create_engine(engine.url, poolclass=NullPool)
        try:
            for statement in guards:
                with apart.begin() as conn:
                    conn.execute(text(statement))
            with apart.connect() as conn:
                return [row.id for row in conn.execute(text(query))]
        finally:
            apart.dispose()
    with engine.connect() as conn:
        for statement in guards:
            conn.execute(text(statement))
        return [row.id for row in conn.execute(text(query))]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} status/reason pair real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} status/reason pair real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("test_ftf_0614_p1_case_artifacts.py")


def _refused_by(fn: Any) -> str | None:
    """The CHECK constraint that refused `fn`, or its other outcome."""
    try:
        fn()
    except DBAPIError as exc:
        diag = getattr(exc.orig, "diag", None)
        return f"check:{getattr(diag, 'constraint_name', None)}"
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def _catalog(engine: Any) -> dict[str, Any]:
    with engine.connect() as conn:

        def q(sql: str) -> list[Any]:
            return [tuple(r) for r in conn.execute(text(sql)).all()]

        return {
            "checks": {
                r[0]
                for r in q(
                    "SELECT conname FROM pg_constraint WHERE conrelid = 'evaluation_case_results'::regclass AND contype = 'c'"
                )
            },
            "rls": q(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'evaluation_case_results'"
            ),
            "policies": sorted(
                q(
                    "SELECT policyname, permissive, roles::text, cmd, qual, with_check FROM pg_policies WHERE tablename = 'evaluation_case_results'"
                )
            ),
            "grants": sorted(
                q(
                    "SELECT grantee, privilege_type FROM information_schema.role_table_grants WHERE table_name = 'evaluation_case_results' AND grantee = 'sovra_app'"
                )
            ),
        }


def _probe(conn: Any, row_id: Any, run_id: Any) -> None:
    """The certifier's probe at owner level: the stored model_fail row becomes a pass, and the
    run's result_sha256 is rewritten from result_document so the row is self-consistent."""
    conn.execute(
        text(
            "UPDATE evaluation_case_results SET status = 'pass', score = 1, failure_reason = NULL "
            "WHERE id = :i"
        ),
        {"i": row_id},
    )
    session = Session(bind=conn)
    run = session.get(store.EvaluationRun, run_id)
    cases = list(
        session.execute(
            select(store.EvaluationCaseResult).where(
                store.EvaluationCaseResult.evaluation_run_id == run_id
            )
        ).scalars()
    )
    digest = store.canonical_sha256(store.result_document(run, cases))
    conn.execute(
        text("UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i"),
        {"h": digest, "i": run_id},
    )


def main() -> None:
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    owner = create_engine(migration_url)
    at_head = _catalog(owner)
    # by name, not "-1": later migrations may sit on top of this one
    done = p1._alembic(["downgrade", DOWN_REVISION], migration_url)
    check(f"alembic downgrade {DOWN_REVISION} runs cleanly\n{done.stderr}", done.returncode == 0)
    before = _catalog(owner)
    check("the downgrade drops the status/reason check", CHECK_NAME not in before["checks"])
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly again\n{done.stderr}", done.returncode == 0)
    after = _catalog(owner)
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
    check(
        "the upgrade adds exactly the status/reason check, and is repeatable",
        after["checks"] - before["checks"] == {CHECK_NAME} and after == at_head,
    )
    check(
        f"row-level security is still ENABLE + FORCE ({after['rls']})",
        after["rls"] == [(True, True)],
    )
    check(
        "the table's policies are unchanged by 0063 and none allows all",
        after["policies"] == before["policies"]
        and after["policies"]
        and all(p[4] not in (None, "true") for p in after["policies"]),
    )
    check(
        f"sovra_app still holds SELECT and INSERT only ({after['grants']})",
        after["grants"] == [("sovra_app", "INSERT"), ("sovra_app", "SELECT")]
        and after["grants"] == before["grants"],
    )
    if FAILURES:
        _finish()

    app_url = p1._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")

    w = p1.seed(owner, factory)
    org1, cases = w["org1"], w["cases"]
    c1, c2, c3 = cases["c-01"], cases["c-02"], cases["c-03"]
    ctx1 = TenantContext(org1)
    terms = {
        c1: Term("tool_policy_violation", "active", 1, "tool_dispatch", 0),
        c2: Term("completed", "active", 2, "tool_dispatch", 0),
        c3: Term("max_steps_exceeded", "active", 5, "tool_dispatch", 3),
    }
    cats = {c1: "model_fail", c2: "pass", c3: "model_fail"}
    data = store.EvaluationRunInput(
        project_id=w["p1"],
        suite_id=w["suite"],
        purpose="development",
        model_version_id=w["v1"],
        baseline_catalog_entry_id=None,
        bridge_run_id=f"f1-run-{uuid.uuid4().hex[:8]}",
        log_sha256="b" * 64,
        blocking_codes=(),
        compatibility_tuple=(("inspect_version", "0.3.269"),),
        cases=tuple(
            store.CaseResultInput(case_id=c, category=k, termination=terms[c])
            for c, k in cats.items()
        ),
    )
    with tenant_scoped_session_for(factory, ctx1) as s:
        run_id = store.record_evaluation_run(s, ctx1, data, actor=WORKER).run.id
    with owner.connect() as conn:
        row_ids = {
            r[0]: r[1]
            for r in conn.execute(
                text(
                    "SELECT case_id, id FROM evaluation_case_results WHERE evaluation_run_id = :r"
                ),
                {"r": run_id},
            ).all()
        }

    def read(factory: Any = factory) -> Any:
        def go() -> Any:
            with tenant_scoped_session_for(factory, ctx1) as s:
                return store.get_evaluation_engine_evidence(s, ctx1, w["p1"], run_id)

        return go

    def served_pairs(factory: Any = factory) -> list[tuple[Any, Any]]:
        return sorted((c["status"], c["termination_reason"]) for c in read(factory)()["cases"])

    check(
        "the store records model_fail + tool_policy_violation as sovra_app, and it reads",
        p1.code_of(read()) is None and ("model_fail", "tool_policy_violation") in served_pairs(),
    )

    def probe() -> None:
        with owner.begin() as conn:
            _probe(conn, row_ids[c1], run_id)

    got = _refused_by(probe)
    check(
        f"the certifier's probe (owner rewrites the status to pass and the hash) is refused by {CHECK_NAME} ({got})",
        got == f"check:{CHECK_NAME}",
    )
    check(
        "... nothing changed: the run still reads, as recorded",
        p1.code_of(read()) is None
        and ("model_fail", "tool_policy_violation") in served_pairs()
        and ("pass", "tool_policy_violation") not in served_pairs(),
    )

    # every pair outside the table is refused by this check, every pair in it accepted (the
    # score / failure_reason columns follow the status, as 0041's check requires)
    score_of = {
        s: (1 if s == "pass" else (None if s in ("cancelled", "not_run") else 0))
        for s in store.CATEGORIES
    }

    def owner_pair(status: str, reason: str) -> Any:
        def go() -> None:
            with owner.connect() as conn, conn.begin() as tx:
                conn.execute(
                    text(
                        "UPDATE evaluation_case_results SET status = :s, score = :sc, "
                        "failure_reason = :f, termination_reason = :r WHERE id = :i"
                    ),
                    {
                        "s": status,
                        "sc": score_of[status],
                        "f": None if status == "pass" else status,
                        "r": reason,
                        "i": row_ids[c2],
                    },
                )
                tx.rollback()  # each pair is tried alone; the row is never left changed

        return go

    wrong_refused, right_accepted = [], []
    for status in store.CATEGORIES:
        for reason in store.TERMINATION_REASONS:
            got = _refused_by(owner_pair(status, reason))
            if reason in store._REASONS_BY_STATUS[status]:
                if got is not None:
                    right_accepted.append((status, reason, got))
            elif got != f"check:{CHECK_NAME}" and not (
                # 0060's runaway check names a runaway outside model_fail first
                reason in ("loop_detected", "max_steps_exceeded")
                and got == "check:ck_evaluation_case_results_runaway_is_failure"
            ):
                wrong_refused.append((status, reason, got))
    check(
        f"every status/reason pair outside the table is refused ({wrong_refused[:4]})",
        wrong_refused == [],
    )
    check(
        f"every pair in the table is accepted ({right_accepted[:4]})",
        right_accepted == [],
    )
    check(
        "a pass with tool_policy_violation is refused by this check by name",
        _refused_by(owner_pair("pass", "tool_policy_violation")) == f"check:{CHECK_NAME}",
    )

    listed = _listed(owner)
    check(
        f"the runbook's pre-upgrade query, as the migration owner, lists nothing where the check holds ({listed})",
        listed == [],
    )

    # ---- scratch copy without the constraint: the read side alone refuses ---------------------
    app_engine.dispose()
    owner.dispose()
    source = make_url(migration_url)
    scratch_name = f"{source.database}_f1_{uuid.uuid4().hex[:8]}"
    admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{scratch_name}" TEMPLATE "{source.database}"'))
    try:
        scratch_owner = create_engine(source.set(database=scratch_name))
        scratch_app = create_engine(make_url(app_url).set(database=scratch_name))
        scratch_factory = sessionmaker(bind=scratch_app, expire_on_commit=False)
        with scratch_owner.begin() as conn:
            conn.execute(text(f"ALTER TABLE evaluation_case_results DROP CONSTRAINT {CHECK_NAME}"))
        got = _refused_by(lambda: _committed_probe(scratch_owner, row_ids[c1], run_id))
        check(f"in the scratch copy without the constraint the probe commits ({got})", got is None)
        listed = _listed(scratch_owner)
        check(
            f"... the runbook's pre-upgrade query lists exactly that stored row ({listed})",
            listed == [row_ids[c1]],
        )
        spec = importlib.util.spec_from_file_location(
            "m0063_for_preflight", API_ROOT / "alembic" / "versions" / f"{REVISION}.py"
        )
        m63 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m63)
        with scratch_owner.connect() as conn, conn.begin() as tx:
            try:
                conn.execute(
                    text(
                        f"ALTER TABLE evaluation_case_results ADD CONSTRAINT {CHECK_NAME} "
                        f"CHECK ({m63.condition()})"
                    )
                )
                added = True
            except DBAPIError:
                added = False
            tx.rollback()
        check(
            "... and while it is stored, 0063's check cannot be added (what the upgrade would do)",
            added is False,
        )
        # a table owner that is neither superuser nor BYPASSRLS: forced row-level security hides
        # every row from it, so the guard must make the query fail, never list nothing
        owner_role = f"f1b_owner_{uuid.uuid4().hex[:8]}"
        with scratch_owner.begin() as conn:
            conn.execute(
                text(
                    f"CREATE ROLE {owner_role} LOGIN PASSWORD 'f1b-ci-only' "
                    "NOSUPERUSER NOBYPASSRLS"
                )
            )
            conn.execute(text(f'GRANT CONNECT ON DATABASE "{scratch_name}" TO {owner_role}'))
            conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {owner_role}"))
            conn.execute(text(f"ALTER TABLE evaluation_case_results OWNER TO {owner_role}"))
        restricted = create_engine(
            source.set(database=scratch_name, username=owner_role, password="f1b-ci-only")
        )
        outcomes = []
        for separate in (False, True):
            try:
                outcomes.append(f"listed {_listed(restricted, separate=separate)}")
            except DBAPIError as exc:
                outcomes.append(str(exc.orig).splitlines()[0])
        try:
            # F1B-A1: the session guard alone, the role guard skipped: the query itself refuses
            *_, set_off, query = _statements()
            with restricted.connect() as conn:
                conn.execute(text(set_off))
                outcomes.append(f"listed {[row.id for row in conn.execute(text(query))]}")
        except DBAPIError as exc:
            outcomes.append(str(exc.orig).splitlines()[0])
        restricted.dispose()
        check(
            f"... as a table owner that cannot bypass row-level security the block fails in one session and statement by statement (the role guard), and without the role guard the query itself refuses: never an empty all-clear ({outcomes})",
            "upgrade preflight: run as a superuser or a BYPASSRLS role" in outcomes[0]
            and "upgrade preflight: run as a superuser or a BYPASSRLS role" in outcomes[1]
            and "row-level security" in outcomes[2],
        )
        listed_apart = _listed(scratch_owner, separate=True)
        check(
            f"... while a superuser running it statement by statement still lists exactly that row ({listed_apart})",
            listed_apart == [row_ids[c1]],
        )
        with scratch_owner.connect() as conn:
            stored = conn.execute(
                text(
                    "SELECT status, termination_reason FROM evaluation_case_results WHERE id = :i"
                ),
                {"i": row_ids[c1]},
            ).one()
            session = Session(bind=conn)
            run = session.get(store.EvaluationRun, run_id)
            rows = list(
                session.execute(
                    select(store.EvaluationCaseResult).where(
                        store.EvaluationCaseResult.evaluation_run_id == run_id
                    )
                ).scalars()
            )
            consistent = run.result_sha256 == store.canonical_sha256(
                store.result_document(run, rows)
            )
        check(
            f"... the row is pass + tool_policy_violation and self-consistent ({tuple(stored)})",
            tuple(stored) == ("pass", "tool_policy_violation") and consistent,
        )
        got = p1.code_of(read(scratch_factory))
        check(
            f"... and the engine-evidence view as sovra_app refuses it, typed, never serving it ({got})",
            got == "evaluation_run_integrity_failed",
        )
        scratch_app.dispose()
        scratch_owner.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_name}" WITH (FORCE)'))
            for (role,) in conn.execute(
                text("SELECT rolname FROM pg_roles WHERE rolname LIKE 'f1b_owner_%'")
            ):
                conn.execute(text(f"DROP ROLE IF EXISTS {role}"))
        admin.dispose()
    _finish()


def _committed_probe(engine: Any, row_id: Any, run_id: Any) -> None:
    with engine.begin() as conn:
        _probe(conn, row_id, run_id)


if __name__ == "__main__":
    main()
