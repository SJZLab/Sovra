#!/usr/bin/env python3
"""Law 18 judged on the database a migration run really leaves behind.

`scripts/data_exposure_check.py` reads the statements that CREATE a table. It cannot see what a
later migration does to that table: `DROP POLICY` plus `CREATE POLICY ... USING (true)`,
`NO FORCE ROW LEVEL SECURITY`, `DISABLE ROW LEVEL SECURITY`, a second permissive policy, a table
created by raw SQL in another schema, or the application role being given `BYPASSRLS`. On
2026-12-09 a certifier showed the first two pass that gate.

This module reads the catalog of a database that `alembic upgrade head` has just built
(`collect`) and judges it (`violations`, a pure function so its rules have a database-free
proof in tests/unit/test_rls_end_state_rules.py). tests/integration/test_rls_end_state.py runs both
on a real Postgres in CI whenever a migration changes.

Rules, for every ordinary or partitioned table outside the system schemas:

* row-level security is ENABLED and FORCED, and the table has at least one policy;
* every policy expression depends on the request's context (`current_setting(...)`) and is not a
  bare `true`; a policy with no USING (reads, updates, deletes) or no WITH CHECK (inserts) is
  allow-all in Postgres and is refused;
* the application role is not a superuser, has no `BYPASSRLS`, owns no table, and holds no
  privilege on a table that is exempt from the rules (`EXEMPT_TABLES`);
* no view reads with its owner's rights (a view needs `security_invoker`), and no
  `SECURITY DEFINER` function exists outside `REVIEWED_DEFINER_FUNCTIONS`.

What it does not do: prove a policy's logic is right (an expression can mention the context and
still be too wide). The per-table isolation proofs do that. Both lists below are Control-plane
decisions; adding to either is an ask-first change (CLAUDE.md "Ask owner first").
"""

from __future__ import annotations

import re
from typing import Any

APP_ROLE = "sovra_app"
# Tables that carry no tenant data and that the application role cannot touch at all.
EXEMPT_TABLES = frozenset({"alembic_version"})
REVIEWED_DEFINER_FUNCTIONS: frozenset[str] = frozenset()

# polcmd values (pg_policy): r SELECT, a INSERT, w UPDATE, d DELETE, * ALL.
_READS_ROWS = frozenset({"r", "w", "d", "*"})
_CONTEXT = re.compile(r"\bcurrent_setting\s*\(")

TABLES_SQL = """
SELECT CASE WHEN n.nspname = 'public' THEN c.relname ELSE n.nspname || '.' || c.relname END,
       c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
ORDER BY 1
"""
POLICIES_SQL = """
SELECT CASE WHEN n.nspname = 'public' THEN c.relname ELSE n.nspname || '.' || c.relname END,
       p.polname, p.polcmd::text, pg_get_expr(p.polqual, p.polrelid),
       pg_get_expr(p.polwithcheck, p.polrelid)
FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
ORDER BY 1, 2
"""
ROLE_SQL = "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :role"
VIEWS_SQL = """
SELECT CASE WHEN n.nspname = 'public' THEN c.relname ELSE n.nspname || '.' || c.relname END
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE (c.relkind = 'm' OR (c.relkind = 'v' AND NOT COALESCE(
        (SELECT bool_or(o IN ('security_invoker=true', 'security_invoker=on', 'security_invoker=1'))
         FROM unnest(c.reloptions) AS o), false)))
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
ORDER BY 1
"""
DEFINER_SQL = """
SELECT CASE WHEN n.nspname = 'public' THEN p.proname ELSE n.nspname || '.' || p.proname END
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
ORDER BY 1
"""
EXEMPT_GRANT_SQL = """
SELECT priv FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS priv
WHERE to_regclass(CAST(:table AS text)) IS NOT NULL
  AND has_table_privilege(CAST(:role AS name), CAST(:table AS text), priv)
ORDER BY 1
"""


def collect(connection: Any) -> dict[str, Any]:
    """The catalog facts `violations` judges, read over an open SQLAlchemy connection."""
    from sqlalchemy import text

    def rows(sql: str, **params: str) -> list[tuple[Any, ...]]:
        return [tuple(r) for r in connection.execute(text(sql), params)]

    return {
        "tables": [
            {"name": n, "rls": bool(r), "force": bool(f), "owner": o}
            for n, r, f, o in rows(TABLES_SQL)
        ],
        "policies": [
            {"table": t, "name": n, "command": c, "using": u, "with_check": w}
            for t, n, c, u, w in rows(POLICIES_SQL)
        ],
        "roles": [
            {"name": n, "superuser": bool(s), "bypassrls": bool(b)}
            for n, s, b in rows(ROLE_SQL, role=APP_ROLE)
        ],
        "views": [r[0] for r in rows(VIEWS_SQL)],
        "definer_functions": [r[0] for r in rows(DEFINER_SQL)],
        "exempt_grants": [
            (table, r[0])
            for table in sorted(EXEMPT_TABLES)
            for r in rows(EXEMPT_GRANT_SQL, role=APP_ROLE, table=table)
        ],
    }


def _is_bare_true(expression: str) -> bool:
    return re.sub(r"[\s()]", "", expression).lower() in {"true", "true::boolean"}


def _expression_problem(expression: str | None) -> str | None:
    if expression is None:
        return None
    if _is_bare_true(expression):
        return "is a bare `true` (allow-all)"
    if not _CONTEXT.search(expression):
        return f"does not depend on the request's context: {expression[:80]}"
    return None


def violations(state: dict[str, Any]) -> list[str]:
    """Every Law 18 problem in a collected end state. Empty list = clean."""
    found: list[str] = []
    tables = [t for t in state["tables"] if t["name"] not in EXEMPT_TABLES]
    if not tables:
        return ["no table was read from the catalog: nothing was judged"]
    by_table: dict[str, list[dict[str, Any]]] = {}
    for policy in state["policies"]:
        by_table.setdefault(policy["table"], []).append(policy)

    for table in tables:
        name = table["name"]
        if not table["rls"]:
            found.append(f"{name}: row-level security is not enabled")
        if not table["force"]:
            found.append(f"{name}: row-level security is not forced")
        if table["owner"] == APP_ROLE:
            found.append(f"{name}: owned by the application role {APP_ROLE}")
        if not by_table.get(name):
            found.append(f"{name}: has no policy")

    for policy in state["policies"]:
        where = f"{policy['table']}: policy {policy['name']}"
        command = policy["command"]
        if command in _READS_ROWS and policy["using"] is None:
            found.append(f"{where} has no USING expression (allow-all)")
        if command == "a" and policy["with_check"] is None:
            found.append(f"{where} has no WITH CHECK expression (allow-all inserts)")
        for label, expression in (("USING", policy["using"]), ("WITH CHECK", policy["with_check"])):
            problem = _expression_problem(expression)
            if problem:
                found.append(f"{where} {label} {problem}")

    roles = [r for r in state["roles"] if r["name"] == APP_ROLE]
    if not roles:
        found.append(f"the application role {APP_ROLE} does not exist: its rights were not judged")
    for role in roles:
        if role["superuser"]:
            found.append(f"the application role {APP_ROLE} is a superuser")
        if role["bypassrls"]:
            found.append(f"the application role {APP_ROLE} has BYPASSRLS")

    for view in state["views"]:
        found.append(f"{view}: a view or materialized view that reads with its owner's rights")
    for function in state["definer_functions"]:
        if function not in REVIEWED_DEFINER_FUNCTIONS:
            found.append(f"{function}: SECURITY DEFINER function, not reviewed")
    for table, privilege in state["exempt_grants"]:
        found.append(f"{table}: exempt table, but {APP_ROLE} holds {privilege} on it")
    return found
