#!/usr/bin/env python3
"""Law 18 judged on the database a migration run really leaves behind.

`scripts/data_exposure_check.py` reads the statements that CREATE a table. It cannot see what a
later migration does to that table: `DROP POLICY` plus `CREATE POLICY ... USING (true)`,
`NO FORCE ROW LEVEL SECURITY`, `DISABLE ROW LEVEL SECURITY`, a second permissive policy, a table
created by raw SQL in another schema, or a role being given `BYPASSRLS`. On 2026-12-09 a
certifier showed the first two pass that gate.

This module reads the catalog of a database that `alembic upgrade head` has just built
(`collect`) and judges it (`violations`, a pure function so its rules have a database-free
proof in tests/unit/test_rls_end_state_rules.py). tests/integration/test_rls_end_state.py runs
both on a real Postgres in CI whenever a migration changes.

Every object is found by `oid >= 16384` (created after initdb), whatever schema it sits in.

Tables (ordinary and partitioned; `EXEMPT_TABLES` aside):

* row-level security is ENABLED and FORCED, and the table has at least one policy;
* the owner is the migration role, so no other role can lift FORCE or drop a policy;
* the application role holds no TRUNCATE, REFERENCES or TRIGGER on it (TRUNCATE is not subject
  to row-level security);
* where the application role may SELECT, the plan of `SELECT *` run as that role carries a row
  filter that reads the request's context (an expression the planner folds to `true` leaves a
  bare scan);
* a foreign table cannot carry row-level security at all and is refused.

Policies. A RESTRICTIVE policy can only narrow access and is not judged further. A PERMISSIVE
policy grants access, so each of its expressions must:

* exist (no USING on a read, update or delete, or no WITH CHECK on an insert, is allow-all);
* not be a bare `true`;
* read the request's context through `current_setting`, using only `REVIEWED_SETTINGS`;
* and the policy must reference at least one column of its table.

Roles:

* the application role exists, is not a superuser, has no BYPASSRLS, REPLICATION, CREATEROLE or
  CREATEDB, is a member of no other role, has no stored setting (a default tenant), may not
  CREATE in any schema or in the database, and holds nothing on an exempt table;
* no other role created after initdb, the migration role aside, is a superuser or has BYPASSRLS
  or REPLICATION;
* no default privileges are defined (they would grant on tables that do not exist yet).

Other objects: no view without `security_invoker` and no materialized view (both read with their
owner's rights), and no `SECURITY DEFINER` function outside `REVIEWED_DEFINER_FUNCTIONS`.

What it does not do: prove a policy's logic is right (an expression can pass every rule above
and still compare the wrong column). The per-table isolation proofs do that. The three reviewed
sets below are Control-plane decisions: this file and its two proofs are files a [relay] pull
request may not change, and adding to a set is an ask-first change (CLAUDE.md "Ask owner first").
"""

from __future__ import annotations

import re
from typing import Any

APP_ROLE = "sovra_app"
# Tables that carry no tenant data and that the application role cannot touch at all.
EXEMPT_TABLES = frozenset({"alembic_version"})
REVIEWED_DEFINER_FUNCTIONS: frozenset[str] = frozenset()
# The request-context settings a policy may read (set per transaction by the API).
REVIEWED_SETTINGS = frozenset(
    {"app.current_organization_id", "app.current_subject", "app.current_issuer"}
)

# polcmd values (pg_policy): r SELECT, a INSERT, w UPDATE, d DELETE, * ALL.
_READS_ROWS = frozenset({"r", "w", "d", "*"})
_SETTING = re.compile(r"\bcurrent_setting\s*\(\s*'([^']*)'")
_NO_ROWS_PLAN = "One-Time Filter: false"

_NAME = "CASE WHEN n.nspname = 'public' THEN {rel} ELSE n.nspname || '.' || {rel} END"
TABLES_SQL = f"""
SELECT {_NAME.format(rel="c.relname")}, c.relkind::text, c.relrowsecurity,
       c.relforcerowsecurity, pg_get_userbyid(c.relowner),
       ARRAY(SELECT p FROM unnest(ARRAY['TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p
             WHERE has_table_privilege(to_regrole(:role)::oid, c.oid, p)),
       COALESCE(has_table_privilege(to_regrole(:role)::oid, c.oid, 'SELECT'), false),
       quote_ident(n.nspname) || '.' || quote_ident(c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'f') AND c.oid >= 16384 AND c.relpersistence <> 't'
ORDER BY 1
"""
POLICIES_SQL = f"""
SELECT {_NAME.format(rel="c.relname")}, p.polname, p.polcmd::text, p.polpermissive,
       pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid),
       EXISTS (SELECT 1 FROM pg_depend d
               WHERE d.classid = 'pg_policy'::regclass AND d.objid = p.oid
                 AND d.refclassid = 'pg_class'::regclass AND d.refobjid = p.polrelid
                 AND d.refobjsubid > 0)
FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
ORDER BY 1, 2
"""
ROLES_SQL = """
SELECT rolname, rolsuper, rolbypassrls, rolreplication, rolcreaterole, rolcreatedb
FROM pg_roles WHERE oid >= 16384 AND rolname <> current_user ORDER BY 1
"""
MEMBERSHIPS_SQL = """
SELECT pg_get_userbyid(roleid) FROM pg_auth_members WHERE member = to_regrole(:role) ORDER BY 1
"""
SETTINGS_SQL = """
SELECT unnest(s.setconfig) FROM pg_db_role_setting s
WHERE s.setrole = to_regrole(:role) ORDER BY 1
"""
CREATE_GRANTS_SQL = """
SELECT 'schema ' || nspname FROM pg_namespace
WHERE has_schema_privilege(to_regrole(:role)::oid, oid, 'CREATE')
UNION ALL
SELECT 'database ' || datname FROM pg_database
WHERE datname = current_database()
  AND has_database_privilege(to_regrole(:role)::oid, oid, 'CREATE')
ORDER BY 1
"""
DEFAULT_PRIVILEGES_SQL = """
SELECT pg_get_userbyid(d.defaclrole) || ' in ' || COALESCE(n.nspname, 'every schema') || ': '
       || d.defaclacl::text
FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace ORDER BY 1
"""
VIEWS_SQL = f"""
SELECT {_NAME.format(rel="c.relname")}
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid >= 16384 AND c.relpersistence <> 't'
  AND (c.relkind = 'm' OR (c.relkind = 'v' AND NOT EXISTS (
        SELECT 1 FROM unnest(c.reloptions) AS o
        WHERE lower(o) IN ('security_invoker=true', 'security_invoker=on',
                           'security_invoker=yes', 'security_invoker=1'))))
ORDER BY 1
"""
DEFINER_SQL = f"""
SELECT {_NAME.format(rel="p.proname")}
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef AND p.oid >= 16384
ORDER BY 1
"""
EXEMPT_GRANT_SQL = """
SELECT priv FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS priv
WHERE has_any_column_privilege(to_regrole(:role)::oid, to_regclass(:table)::oid, priv)
UNION ALL
SELECT priv FROM unnest(ARRAY['DELETE', 'TRUNCATE', 'TRIGGER']) AS priv
WHERE has_table_privilege(to_regrole(:role)::oid, to_regclass(:table)::oid, priv)
ORDER BY 1
"""


def collect(connection: Any) -> dict[str, Any]:
    """The catalog facts `violations` judges, read over an open SQLAlchemy connection whose
    user is the migration role. Nothing it does outlives the caller's transaction."""
    from sqlalchemy import text

    def rows(sql: str, **params: str) -> list[tuple[Any, ...]]:
        return [tuple(r) for r in connection.execute(text(sql), params)]

    tables = []
    readable: list[tuple[str, str]] = []
    for name, kind, rls, force, owner, privileges, selectable, quoted in rows(
        TABLES_SQL, role=APP_ROLE
    ):
        tables.append(
            {
                "name": name,
                "kind": kind,
                "rls": bool(rls),
                "force": bool(force),
                "owner": owner,
                "app_privileges": sorted(privileges),
            }
        )
        if selectable and kind != "f" and name not in EXEMPT_TABLES:
            readable.append((name, quoted))

    # What the application role's own SELECT would run: the row filter, or its absence.
    plans: dict[str, str] = {}
    for name, quoted in readable:
        savepoint = connection.begin_nested()
        try:
            connection.execute(text(f'SET LOCAL ROLE "{APP_ROLE}"'))
            plan = connection.execute(text(f"EXPLAIN (COSTS OFF) SELECT * FROM {quoted}"))
            plans[name] = "\n".join(r[0] for r in plan)
        except Exception as exc:  # noqa: BLE001 - an unreadable plan is reported, not skipped
            plans[name] = f"PLAN-ERROR {type(exc).__name__}: {str(exc).splitlines()[0][:120]}"
        finally:
            savepoint.rollback()

    return {
        "migration_role": rows("SELECT current_user")[0][0],
        "tables": tables,
        "policies": [
            {
                "table": t,
                "name": n,
                "command": c,
                "permissive": bool(perm),
                "using": u,
                "with_check": w,
                "references_column": bool(col),
            }
            for t, n, c, perm, u, w, col in rows(POLICIES_SQL)
        ],
        "roles": [
            {
                "name": n,
                "superuser": bool(s),
                "bypassrls": bool(b),
                "replication": bool(r),
                "createrole": bool(cr),
                "createdb": bool(cd),
            }
            for n, s, b, r, cr, cd in rows(ROLES_SQL)
        ],
        "memberships": [r[0] for r in rows(MEMBERSHIPS_SQL, role=APP_ROLE)],
        "settings": [r[0] for r in rows(SETTINGS_SQL, role=APP_ROLE)],
        "create_grants": [r[0] for r in rows(CREATE_GRANTS_SQL, role=APP_ROLE)],
        "default_privileges": [r[0] for r in rows(DEFAULT_PRIVILEGES_SQL)],
        "plans": plans,
        "views": [r[0] for r in rows(VIEWS_SQL)],
        "definer_functions": [r[0] for r in rows(DEFINER_SQL)],
        "exempt_grants": [
            (table, r[0])
            for table in sorted(EXEMPT_TABLES)
            for r in rows(EXEMPT_GRANT_SQL, role=APP_ROLE, table=f"public.{table}")
        ],
    }


def _is_bare_true(expression: str) -> bool:
    return re.sub(r"[\s()]", "", expression).lower() in {"true", "true::boolean"}


def _expression_problem(expression: str | None) -> str | None:
    if expression is None:
        return None
    if _is_bare_true(expression):
        return "is a bare `true` (allow-all)"
    settings = set(_SETTING.findall(expression))
    if not settings:
        return f"does not depend on the request's context: {expression[:80]}"
    unknown = sorted(settings - REVIEWED_SETTINGS)
    if unknown:
        return f"reads a setting outside the reviewed set: {', '.join(unknown)}"
    return None


def _policy_problems(policy: dict[str, Any]) -> list[str]:
    if not policy["permissive"]:
        return []  # a restrictive policy can only narrow what the permissive ones grant
    where = f"{policy['table']}: policy {policy['name']}"
    found: list[str] = []
    command = policy["command"]
    if command in _READS_ROWS and policy["using"] is None:
        found.append(f"{where} has no USING expression (allow-all)")
    if command == "a" and policy["with_check"] is None:
        found.append(f"{where} has no WITH CHECK expression (allow-all inserts)")
    for label, expression in (("USING", policy["using"]), ("WITH CHECK", policy["with_check"])):
        problem = _expression_problem(expression)
        if problem:
            found.append(f"{where} {label} {problem}")
    if not policy["references_column"]:
        found.append(f"{where} does not reference a column of its table")
    return found


def _role_problems(state: dict[str, Any]) -> list[str]:
    found: list[str] = []
    app = [r for r in state["roles"] if r["name"] == APP_ROLE]
    if not app:
        found.append(f"the application role {APP_ROLE} does not exist: its rights were not judged")
    for role in state["roles"]:
        is_app = role["name"] == APP_ROLE
        who = f"the application role {APP_ROLE}" if is_app else f"role {role['name']}"
        if role["superuser"]:
            found.append(f"{who} is a superuser")
        if role["bypassrls"]:
            found.append(f"{who} has BYPASSRLS")
        if role["replication"]:
            found.append(f"{who} has REPLICATION")
        if is_app and role["createrole"]:
            found.append(f"{who} has CREATEROLE")
        if is_app and role["createdb"]:
            found.append(f"{who} has CREATEDB")
    for group in state["memberships"]:
        found.append(f"the application role {APP_ROLE} is a member of {group}")
    for setting in state["settings"]:
        found.append(f"the application role {APP_ROLE} has a stored setting: {setting[:80]}")
    for target in state["create_grants"]:
        found.append(f"the application role {APP_ROLE} may CREATE in {target}")
    for entry in state["default_privileges"]:
        found.append(f"default privileges are defined: {entry[:120]}")
    return found


def violations(state: dict[str, Any]) -> list[str]:
    """Every Law 18 problem in a collected end state. Empty list = clean."""
    found: list[str] = []
    tables = [t for t in state["tables"] if t["name"] not in EXEMPT_TABLES]
    if not tables:
        return ["no table was read from the catalog: nothing was judged"]
    migration_role = state["migration_role"]
    with_policy = {p["table"] for p in state["policies"]}

    for table in tables:
        name = table["name"]
        if table["kind"] == "f":
            found.append(f"{name}: a foreign table cannot carry row-level security")
            continue
        if not table["rls"]:
            found.append(f"{name}: row-level security is not enabled")
        if not table["force"]:
            found.append(f"{name}: row-level security is not forced")
        if table["owner"] != migration_role:
            found.append(f"{name}: owned by {table['owner']}, not the migration role")
        if name not in with_policy:
            found.append(f"{name}: has no policy")
        for privilege in table["app_privileges"]:
            found.append(f"{name}: the application role {APP_ROLE} holds {privilege}")
        plan = state["plans"].get(name)
        if plan is not None and not (_SETTING.search(plan) or _NO_ROWS_PLAN in plan):
            first = plan.splitlines()[0][:100] if plan else ""
            found.append(
                f"{name}: readable by the application role with no row filter in its plan: {first}"
            )

    for policy in state["policies"]:
        found.extend(_policy_problems(policy))
    found.extend(_role_problems(state))

    for view in state["views"]:
        found.append(f"{view}: a view or materialized view that reads with its owner's rights")
    for function in state["definer_functions"]:
        if function not in REVIEWED_DEFINER_FUNCTIONS:
            found.append(f"{function}: SECURITY DEFINER function, not reviewed")
    for table, privilege in state["exempt_grants"]:
        found.append(f"{table}: exempt table, but {APP_ROLE} holds {privilege} on it")
    return found
