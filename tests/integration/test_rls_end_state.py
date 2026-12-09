#!/usr/bin/env python3
"""Law 18 on the real end state: every table `alembic upgrade head` leaves behind is judged.

Runs the migrations on a real Postgres, reads its catalog and applies the rules of
tests/security/rls_end_state.py. It then opens each surface on that same database, inside a
transaction that is rolled back, and requires the rules to name it: the check is shown able to
fail on the real catalog in every run, not only on hand-built rows.

Selected for any pull request that changes a migration (the constant below names the package).

Run directly:
    SOVRA_DATABASE_URL=postgresql+psycopg://<migration-role>@host/db \\
    SOVRA_APP_DB_PASSWORD=<app-role-password> \\
    python3 tests/integration/test_rls_end_state.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT / "tests" / "security"))

import rls_end_state as es  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

# What this proof exercises, for CI job selection (scripts/ci_policy.py select_jobs).
EXERCISES = ("apps.api.alembic",)

FAILURES: list[str] = []


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [LAW-18-END-STATE] {description}")


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"BLOCKED_EXTERNAL: {name} is not set; this proof needs a live Postgres.")
        sys.exit(1)
    return value


# Each fault is SQL run on the migrated database and rolled back, with the text the rules must
# then report. `{t}` is a real tenant table, `{p}` one of its policies.
FAULTS = [
    ("ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY", "{t}: row-level security is not forced"),
    ("ALTER TABLE {t} DISABLE ROW LEVEL SECURITY", "{t}: row-level security is not enabled"),
    (
        "DROP POLICY {p} ON {t}; CREATE POLICY {p} ON {t} USING (true) WITH CHECK (true)",
        "{t}: policy {p} USING is a bare `true`",
    ),
    (
        "CREATE POLICY end_state_extra ON {t} FOR SELECT USING (true)",
        "{t}: policy end_state_extra USING is a bare `true`",
    ),
    (
        "CREATE POLICY end_state_open ON {t} FOR SELECT",
        "{t}: policy end_state_open has no USING expression",
    ),
    (
        "CREATE POLICY end_state_wide ON {t} FOR SELECT USING (1 = 1)",
        "{t}: policy end_state_wide USING does not depend on the request's context",
    ),
    ("DROP POLICY {p} ON {t}", "{t}: has no policy"),
    (
        "CREATE TABLE end_state_bare (id int)",
        "end_state_bare: row-level security is not enabled",
    ),
    (
        "CREATE SCHEMA end_state_side; CREATE TABLE end_state_side.rows (id int)",
        "end_state_side.rows: has no policy",
    ),
    (f"ALTER ROLE {es.APP_ROLE} BYPASSRLS", "has BYPASSRLS"),
    (f"ALTER TABLE {{t}} OWNER TO {es.APP_ROLE}", "{t}: owned by the application role"),
    ("CREATE VIEW end_state_view AS SELECT * FROM {t}", "end_state_view: a view"),
    (
        "CREATE FUNCTION end_state_definer() RETURNS bigint LANGUAGE sql SECURITY DEFINER "
        "AS 'SELECT count(*) FROM {t}'",
        "end_state_definer: SECURITY DEFINER function",
    ),
    (
        f"GRANT SELECT, UPDATE ON alembic_version TO {es.APP_ROLE}",
        f"alembic_version: exempt table, but {es.APP_ROLE} holds UPDATE",
    ),
]


def main() -> None:
    url = _required_env("SOVRA_DATABASE_URL")
    _required_env("SOVRA_APP_DB_PASSWORD")  # the first migration creates the application role

    run = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
    )
    check(f"alembic upgrade head exits 0\n{run.stdout}\n{run.stderr}", run.returncode == 0)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)

    engine = create_engine(url)
    with engine.connect() as connection:
        state = es.collect(connection)
        connection.rollback()

    migrations = len(list((API_ROOT / "alembic" / "versions").glob("[0-9]*.py")))
    tenant_tables = [t["name"] for t in state["tables"] if t["name"] not in es.EXEMPT_TABLES]
    print(
        f"end state after {migrations} migrations: {len(tenant_tables)} tables, "
        f"{len(state['policies'])} policies"
    )
    found = es.violations(state)
    check("the migrated database has no Law 18 violation:\n  " + "\n  ".join(found), not found)
    # The walk itself: a catalog query that loses tables would pass everything it no longer sees.
    with engine.connect() as connection:
        plain = connection.execute(
            text(
                "SELECT count(*) FROM information_schema.tables WHERE table_type = 'BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema')"
            )
        ).scalar_one()
        connection.rollback()
    check(
        f"every base table is judged ({len(state['tables'])} read, {plain} exist)",
        len(state["tables"]) == plain and len(tenant_tables) >= 1,
    )
    check("the application role was read", [r["name"] for r in state["roles"]] == [es.APP_ROLE])

    # Shown able to fail on the real catalog: open each surface, require it named, roll back.
    if not found and tenant_tables:
        table = tenant_tables[0]
        policy = next(p["name"] for p in state["policies"] if p["table"] == table)
        for sql, expected in FAULTS:
            sql, expected = sql.format(t=table, p=policy), expected.format(t=table, p=policy)
            with engine.connect() as connection:
                for statement in sql.split("; "):
                    connection.execute(text(statement))
                faulted = es.violations(es.collect(connection))
                connection.rollback()
            check(
                f"fault `{sql}` is reported as `{expected}`; got {faulted}",
                any(expected in f for f in faulted),
            )
        with engine.connect() as connection:
            after = es.violations(es.collect(connection))
            connection.rollback()
        check(f"the database is clean again after the faults were rolled back: {after}", not after)

    if FAILURES:
        print(f"Law 18 end state: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"Law 18 end state: all checks passed ({len(FAULTS)} faults each reported)")


if __name__ == "__main__":
    main()
