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
* no application role holds TRUNCATE, REFERENCES or TRIGGER on it (TRUNCATE is not subject
  to row-level security);
* each application role that holds any privilege on it is probed as that role (`SET LOCAL
  ROLE`), and the plan must carry a row filter that reads the request's context (an expression
  the planner folds to `true` leaves a bare scan). The probe is the first row-reading path the
  role holds: `SELECT *` with table-level SELECT, `SELECT <the columns it may read>` with
  column-level SELECT only (a system column such as `ctid` included), else `DELETE FROM`,
  else `UPDATE ... SET <a column it may update> = DEFAULT`. A role whose only privileges read
  no row (INSERT; TRUNCATE, REFERENCES and TRIGGER are reported anyway) is not probed on that
  table, and one with no privilege at all on it is not either: both are counted, with the
  reason, in `coverage`;
* it has no rewrite rule (a rule runs with the table owner's rights);
* a foreign table cannot carry row-level security at all and is refused.

Policies. A RESTRICTIVE policy can only narrow access and is not judged further. A PERMISSIVE
policy grants access, so each of its expressions must:

* exist (no USING on a read, update or delete, or no WITH CHECK on an insert, is allow-all);
* not be a bare `true`;
* read the request's context through `current_setting`, using only `REVIEWED_SETTINGS`, with
  the call written inline (a helper function that hides it is reported; inline it);
* admit NO row when the context is absent or empty: the expression is planned with every
  `current_setting(...)` call replaced by NULL and by '' and the whole plan must be the
  planner's "no rows" result, nothing else. This is what refuses `true OR ...`,
  `ctx IS NULL OR ...`, `COALESCE(ctx, column)` and `NOT EXISTS (...)` in any policy, for reads
  and writes alike. A call compared without `NULLIF(..., '')` cannot be planned with an empty
  context and is refused: write `NULLIF(current_setting('...', true), '')`;
* admit no row unless a row filter remains whenever some or all of the reviewed settings are
  set: the expression is also planned for every other combination of each setting absent or set
  (to a value new on every run, and again to a second value of another shape where the
  setting's type allows it), and must then either fold to no rows or keep a per-row condition
  that compares a column for equality with a value that was set (`col = '<value>'`, at most
  cast: naming the value in `(name || '<value>') <> ''`, `col <> '<value>'` or a wrapper such
  as `(...) IS TRUE` or `COALESCE(...)` restricts nothing). Nothing under an anti join, on
  either side or in its own condition, restricts or ties; a bare `SubPlan N` counts only if
  the planner's tree shows it is an EXISTS test (a scalar `(SELECT count(*) >= 0 ...)` prints
  the same). Every top-level OR branch of
  that condition must restrict the row this way (an AND needs one restricting term): a branch
  that only checks that a setting is present or that holds for every row
  (`org = <ctx> OR (<ctx> IS NOT NULL AND id IS NOT NULL)`) opens the table to any request
  that sets it, and is reported. A plan with an InitPlan never passes this way: an
  uncorrelated subquery runs once and gates the whole scan (a membership arm that forgot
  `m.organization_id = <table>.organization_id` lets every member see every tenant). Write the
  subquery correlated, or as `organization_id IN (SELECT m.organization_id ...)`. When the
  plan reads another relation, a value named on that relation counts only if the relation is
  tied to the table's rows: by an equality between a column of the table and a column of the
  relation (`=` or `IS NOT DISTINCT FROM`, at most cast), as a top-level AND term of a plan
  condition, or by a `hashed SubPlan` that is a bare AND/OR term of the table's own filter and
  whose test, read from the planner's tree (`debug_print_plan`: the text plan does not show
  it), compares a column of the row. Text in string literals is never read as a name. A
  correlation written wrong (`<table>.c = <table>.c`, `<table>.id IS NOT NULL`, an inequality,
  `COALESCE(<table>.c, m.c)`, an equality inside an OR, `('admin' || left(id::text, 0)) IN
  (SELECT m.role ...)`, `NOT IN`, `(... IN (...)) IS NOT NULL`) ties nothing and is reported.
  This refuses an arm that opens on an identity alone,
  such as `... OR subject IS NOT NULL`, `(subject IS NOT NULL AND issuer IS NULL)` or
  `(id IS NOT NULL AND length(subject) > 0)`;
* depend on no function, operator or cast a migration created: the planner folds a function
  declared IMMUTABLE when it plans, as whoever is planning, so its answer here proves nothing
  about its answer for the application role;
* and the policy must reference at least one column of its table.

Roles. The application roles are `APP_ROLES` (GOV-F13: the API's `sovra_app`, and the
restricted `sovra_worker` and `sovra_upload_sweeper` logins); `sovra_app` must exist, and one of
the others that does not exist is skipped (it cannot log in, so it leaks nothing) and named in
`coverage`. Every rule below runs for each application role that exists:

* it is not a superuser, has no BYPASSRLS, REPLICATION, CREATEROLE or
  CREATEDB, may not CREATE in any schema or in the database, holds nothing on an exempt table,
  has been granted nothing on a system function or catalog (`pg_read_binary_file`,
  `pg_authid`), and owns nothing (a function, procedure, type, operator, sequence, schema, large
  object or any other object: its owner may alter or drop it, and a policy that calls it);
* no other role created after initdb, the migration role aside, can log in (`REVIEWED_LOGIN_ROLES`),
  is a superuser or has BYPASSRLS or REPLICATION, and none of them, an application role included,
  is a member of any role: every grant is then judged through the roles that can reach the
  database, each on its own;
* no setting is stored for any role or database (a default tenant; a search path for the
  migration role), and no default privileges are defined (they would grant on tables not yet
  made).

Built-in objects: no built-in function made SECURITY DEFINER, `current_setting` still STABLE (made
IMMUTABLE, a cached plan keeps the first tenant it saw), and no application role can read a
secret-bearing catalog (`pg_authid`, `pg_statistic`, `pg_statistic_ext_data`, `pg_user_mapping`,
`pg_largeobject`, `pg_subscription.subconninfo`), whether the grant names it or PUBLIC.

Other objects: no view without `security_invoker` and no materialized view (both read with their
owner's rights), no `SECURITY DEFINER` function outside `REVIEWED_DEFINER_FUNCTIONS`, no
LEAKPROOF function (the planner may run it before the row filter), and no foreign server.

What it does not do: prove a policy's logic is right (a comparison that is true for every row,
such as `id::text <> subject`, still names the value it compares, and so does an `OR` with one
branch that names it: `id = <ctx> OR id IN (SELECT organization_id FROM memberships)`). A
per-row condition on the table's own rows that names a set value is enough, whatever else the
expression joins: `organization_id = <ctx> AND EXISTS (...)` is the plain tenant policy,
narrowed. `org = <ctx> OR EXISTS (correlated membership)` (or `... OR org IN (SELECT ...)`)
is reported although sound: with no subject the EXISTS becomes an InitPlan the no-rows rule
does not read through. Write it as two permissive policies, one per branch. The second
value for the organization is a UUID too (it is compared as one), so a test on the shape of the
organization setting (`length(<org>) <> 36`) is not caught; and a test that excludes both
shapes of a subject or issuer (`length(<subject>) NOT IN (13, 36)`) dodges the second probe.
`col = ANY (...)` against a context value is reported although it may be sound (the planner
folds `string_to_array(<ctx>, ',')` to an array literal too): write `=`. A member-and-not-banned
policy written as one permissive policy with `AND NOT EXISTS (...)` is reported although sound
(nothing under an anti join counts): put the exclusion in a separate RESTRICTIVE policy. Nor
does it see a built-in function marked LEAKPROOF by a migration: there is no record of the
initdb marks to compare with.
Nor that an expression compares the right column: it can pass every rule above and still
compare the wrong one (`m.status = t.status`), or that an OR inside a tied subquery
(`... WHERE m.subject = <ctx> OR m.role IS NOT NULL`) still filters. For wrong-column and
OR-branch logic the per-table isolation proofs are the only defence.

The hashed-SubPlan check reads the planner's tree through `debug_print_plan`, which this role can
only send at LOG. The server log would receive one tree per probe too (thousands per judged
state, millions of log lines for the integration proof, printed with the CI service container's
log): when the migration role is a superuser, as in CI, the probes set `log_min_messages` to
`panic` for their own savepoint, so the trees reach only this client. Its parsing is written for
PostgreSQL 16 and fails closed on another version: PostgreSQL 17 folds `IS NULL` on a NOT NULL
column and PostgreSQL 18 prints a hashed SubPlan as `ANY (x = (hashed SubPlan 1).col1)`, so an
image bump can turn sound policies into reported ones (false positives, never a pass). The
reviewed
sets below are Control-plane decisions: this file and its two proofs are files a [relay] pull
request may not change, and adding to a set is an ask-first change (CLAUDE.md "Ask owner first").
"""

from __future__ import annotations

import re
import secrets
import uuid
from typing import Any

# The roles that log in to read and write tenant data. `sovra_app` is the API's and must exist;
# the others are restricted logins (FTF-R008-P3c, migration 0069) judged by every same rule when
# they exist. All of them are under the same FORCE'd policies (no policy has a TO clause).
APP_ROLES = ("sovra_app", "sovra_worker", "sovra_upload_sweeper")
APP_ROLE = APP_ROLES[0]
# Tables that carry no tenant data and that the application role cannot touch at all.
EXEMPT_TABLES = frozenset({"alembic_version"})
REVIEWED_DEFINER_FUNCTIONS: frozenset[str] = frozenset()
# The request-context settings a policy may read (set per transaction by the API).
REVIEWED_SETTINGS = frozenset(
    {"app.current_organization_id", "app.current_subject", "app.current_issuer"}
)

# Roles created by a migration that may log in. Every other role is judged as unreachable.
REVIEWED_LOGIN_ROLES = frozenset(APP_ROLES)

# polcmd values (pg_policy): r SELECT, a INSERT, w UPDATE, d DELETE, * ALL.
_READS_ROWS = frozenset({"r", "w", "d", "*"})
_SETTING = re.compile(r"\bcurrent_setting\s*\(\s*'([^']*)'")
# The whole plan of a query the planner has proven to return nothing.
_NO_ROWS_PLAN = "Result\n  One-Time Filter: false"
# One whole call, as pg_get_expr prints it: current_setting('name'::text[, true]).
_CALL = re.compile(
    r"\b(?:pg_catalog\.)?current_setting\s*\(\s*'([^']*)'(?:::text)?(?:\s*,\s*(?:true|false))?\s*\)"
)
# What a request with no context, or an empty one, makes every such call return.
ABSENT_CONTEXT = (("absent", "NULL::text"), ("empty", "''::text"))
# A fixed value per reviewed setting, for the combinations where only some of them are set.
# New on every run, like the probe table's name: no migration can write one into a policy.
PRESENT_VALUES = {
    name: f"'{uuid.uuid4()}'::text"
    for name in ("app.current_organization_id", "app.current_subject", "app.current_issuer")
}
# A second value per setting, of another shape and length where the setting's type allows it
# (the organization is compared as a uuid): every partial context is planned with both, and
# must restrict the rows with both (`length(<subject>) <> 36` holds for no UUID, but for a
# real subject).
SECOND_VALUES = {
    "app.current_organization_id": f"'{uuid.uuid4()}'::text",
    "app.current_subject": f"'s{secrets.token_hex(6)}'::text",
    "app.current_issuer": f"'https://i{secrets.token_hex(3)}.example/'::text",
}
# A per-row condition in a plan (a one-time filter gates the whole scan, not a row).
_ROW_CONDITION = re.compile(
    r"^\s*(?:Filter|Index Cond|Recheck Cond|Hash Cond|Join Filter|Merge Cond):", re.M
)
# The empty copy a policy expression is planned against (_probe_absent_context names it). Its
# name is new on every run: a migration cannot create a table the plan would mistake for it.
_PROBE_TABLE = f"end_state_probe_{secrets.token_hex(8)}"
_NAME_IN_PLAN = r'(?:"(?:[^"]|"")*"|[^\s"]+)'
_SCAN_NODE = re.compile(
    rf"\bScan(?: Backward)?(?: using {_NAME_IN_PLAN})? on ({_NAME_IN_PLAN})(?: ({_NAME_IN_PLAN}))?"
)
_SUBPLAN_BLOCK = re.compile(r"SubPlan \d+")
_HASHED_SUBPLAN = re.compile(r"hashed (SubPlan \d+)")
_IDENTIFIER = r'(?:"(?:[^"]|"")*"|[a-z_][a-z0-9_]*)'
_QUALIFIER = re.compile(rf"({_IDENTIFIER})\.")
# Inside a quoted identifier, the characters the parsing below reads as structure.
_HIDDEN = {
    "(": "\x01",
    ")": "\x02",
    "'": "\x03",
    " ": "\x04",
    ".": "\x05",
    ",": "\x06",
    ":": "\x07",
    "\n": "\x08",
}
# A line break inside a literal or a quoted identifier: never a new plan line (see _mask).
_LINE_BREAK_IN_TOKEN = "\x08"
# A column, qualified or not, in parentheses or cast without loss: `m.organization_id`,
# `(workspaces.organization_id)::text`, `organization_id`.
_COLUMN = rf"\(?(?:({_IDENTIFIER})\.)?{_IDENTIFIER}\)?(?:::(?:text|character varying|uuid))?"
_EQUALITY = re.compile(rf"{_COLUMN} (?:=|IS NOT DISTINCT FROM) {_COLUMN}")
# A column compared for equality with one string literal (the set value), at most cast:
# `(organization_id = '...'::uuid)`, `((subject)::text = '...'::text)`. Naming the value in
# anything else (`(name || '...') <> ''`, `id::text <> '...'`, `(... ) IS TRUE`) does not
# restrict the row to it.
_LITERAL_CAST = r"\(?''(?:::[a-z][a-z0-9_ ]*)?\)?(?:::[a-z][a-z0-9_ ]*)?"
# PostgreSQL 16 prints `a IS NOT DISTINCT FROM b` as `NOT (a IS DISTINCT FROM b)`.
_VALUE_EQUALITY = re.compile(
    rf"{_COLUMN} (?:=|IS NOT DISTINCT FROM) {_LITERAL_CAST}"
    rf"|{_LITERAL_CAST} (?:=|IS NOT DISTINCT FROM) {_COLUMN}"
    rf"|NOT \({_COLUMN} IS DISTINCT FROM {_LITERAL_CAST}\)"
    rf"|NOT \({_LITERAL_CAST} IS DISTINCT FROM {_COLUMN}\)"
)


def partial_contexts() -> list[tuple[str, dict[str, str]]]:
    """Every combination of the reviewed settings with at least one set (all of them set
    included), as (label, {setting: SQL value}); a setting left out of the mapping is absent."""
    names = sorted(PRESENT_VALUES)
    combos: list[tuple[str, dict[str, str]]] = []
    for values, suffix in ((PRESENT_VALUES, ""), (SECOND_VALUES, ", second values")):
        for mask in range(1, 2 ** len(names)):
            present = [n for i, n in enumerate(names) if mask >> i & 1]
            label = "only " + " and ".join(n.removeprefix("app.current_") for n in present)
            combos.append((f"{label} set{suffix}", {n: values[n] for n in present}))
    return combos


_NAME = (
    "CASE WHEN n.nspname = 'public' THEN quote_ident({rel}) "
    "ELSE quote_ident(n.nspname) || '.' || quote_ident({rel}) END"
)
_TABLE_FILTER = "c.relkind IN ('r', 'p', 'f') AND c.oid >= 16384 AND c.relpersistence <> 't'"
TABLES_SQL = f"""
SELECT {_NAME.format(rel="c.relname")}, c.relkind::text, c.relrowsecurity,
       c.relforcerowsecurity, pg_get_userbyid(c.relowner)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {_TABLE_FILTER}
ORDER BY 1
"""
# What one application role may do on each table: the privileges reported outright, table-level
# SELECT, the columns it may SELECT (a column grant or the table's; system columns such as
# `ctid` included, a grant on one reads every row's), DELETE, the first column it may UPDATE,
# and every privilege it holds of any kind (table- or column-level, system columns included:
# has_any_column_privilege reads only the user columns).
_ATTRIBUTES = "pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped"
_COLUMNS = "pg_attribute a WHERE a.attrelid = c.oid AND a.attnum <> 0 AND NOT a.attisdropped"
TABLE_RIGHTS_SQL = f"""
SELECT {_NAME.format(rel="c.relname")},
       ARRAY(SELECT p FROM unnest(ARRAY['TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p
             WHERE has_table_privilege(r.oid, c.oid, p)),
       has_table_privilege(r.oid, c.oid, 'SELECT'),
       ARRAY(SELECT quote_ident(a.attname) FROM {_COLUMNS}
               AND has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT') ORDER BY a.attnum),
       has_table_privilege(r.oid, c.oid, 'DELETE'),
       (SELECT quote_ident(a.attname) FROM {_ATTRIBUTES} AND a.attgenerated = ''
          AND has_column_privilege(r.oid, c.oid, a.attnum, 'UPDATE') ORDER BY a.attnum LIMIT 1),
       ARRAY(SELECT p FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS p
             WHERE has_any_column_privilege(r.oid, c.oid, p)
                OR EXISTS (SELECT 1 FROM {_COLUMNS}
                           AND has_column_privilege(r.oid, c.oid, a.attnum, p))
             UNION
             SELECT p FROM unnest(ARRAY['DELETE', 'TRUNCATE', 'TRIGGER']) AS p
             WHERE has_table_privilege(r.oid, c.oid, p)
             ORDER BY 1),
       quote_ident(n.nspname) || '.' || quote_ident(c.relname), c.relkind::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
     (SELECT to_regrole(:role)::oid AS oid) AS r
WHERE {_TABLE_FILTER} AND r.oid IS NOT NULL
ORDER BY 1
"""
# Every object in this database (or shared) one role owns. An owner may ALTER or DROP what it
# owns whatever its grants: a function a policy calls made IMMUTABLE or dropped with CASCADE (and
# the policy with it), a type, operator, sequence, schema or large object changed under the
# tables. No application role may own anything; the migration role owns it all.
OWNED_SQL = """
SELECT pg_describe_object(s.classid, s.objid, s.objsubid) FROM pg_shdepend s
WHERE s.deptype = 'o' AND s.refclassid = 'pg_authid'::regclass
  AND s.refobjid = to_regrole(:role)
  AND s.dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
ORDER BY 1
"""
POLICIES_SQL = f"""
SELECT {_NAME.format(rel="c.relname")}, p.polname, p.polcmd::text, p.polpermissive,
       pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid),
       quote_ident(n.nspname) || '.' || quote_ident(c.relname), quote_ident(c.relname),
       ARRAY(SELECT CASE d.refclassid
                      WHEN 'pg_proc'::regclass THEN 'function ' || d.refobjid::regproc::text
                      WHEN 'pg_operator'::regclass THEN 'operator ' || d.refobjid::regoper::text
                      ELSE 'cast ' || d.refobjid::text END
             FROM pg_depend d
             WHERE d.classid = 'pg_policy'::regclass AND d.objid = p.oid
               AND d.refclassid IN ('pg_proc'::regclass, 'pg_operator'::regclass,
                                    'pg_cast'::regclass)
               AND d.refobjid >= 16384
             ORDER BY 1),
       EXISTS (SELECT 1 FROM pg_depend d
               WHERE d.classid = 'pg_policy'::regclass AND d.objid = p.oid
                 AND d.refclassid = 'pg_class'::regclass AND d.refobjid = p.polrelid
                 AND d.refobjsubid > 0)
FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
ORDER BY 1, 2
"""
ROLES_SQL = """
SELECT rolname, rolsuper, rolbypassrls, rolreplication, rolcreaterole, rolcreatedb, rolcanlogin
FROM pg_roles WHERE oid >= 16384 AND rolname <> current_user ORDER BY 1
"""
MEMBERSHIPS_SQL = """
SELECT pg_get_userbyid(member), pg_get_userbyid(roleid) FROM pg_auth_members
WHERE member >= 16384 AND pg_get_userbyid(member) <> current_user ORDER BY 1, 2
"""
SETTINGS_SQL = """
SELECT CASE WHEN s.setrole = 0 THEN 'every role' ELSE pg_get_userbyid(s.setrole) END
       || CASE WHEN s.setdatabase = 0 THEN '' ELSE ' in database ' || d.datname END
       || ': ' || c.config
FROM pg_db_role_setting s LEFT JOIN pg_database d ON d.oid = s.setdatabase,
     unnest(s.setconfig) AS c(config)
ORDER BY 1
"""
# What the application role was granted on objects that exist since initdb: a system function
# whose access list was changed and that it may now run, or a catalog that names it as grantee.
SYSTEM_GRANTS_SQL = """
SELECT 'EXECUTE on ' || p.oid::regprocedure::text FROM pg_proc p
WHERE p.oid < 16384 AND p.proacl IS NOT NULL
  AND has_function_privilege(to_regrole(:role)::oid, p.oid, 'EXECUTE')
UNION ALL
SELECT a.privilege_type || ' on ' || c.oid::regclass::text
FROM pg_class c, aclexplode(c.relacl) AS a
WHERE c.oid < 16384 AND a.grantee = to_regrole(:role)
UNION ALL
SELECT 'SELECT on ' || s.rel || COALESCE('.' || s.col, '') || ' (readable by it)'
FROM (VALUES ('pg_authid', NULL), ('pg_statistic', NULL), ('pg_statistic_ext_data', NULL),
             ('pg_user_mapping', NULL), ('pg_largeobject', NULL),
             ('pg_subscription', 'subconninfo')) AS s(rel, col)
WHERE CASE WHEN s.col IS NULL
           THEN has_any_column_privilege(to_regrole(:role)::oid, ('pg_catalog.' || s.rel)::regclass,
                                         'SELECT')
           ELSE has_column_privilege(to_regrole(:role)::oid, ('pg_catalog.' || s.rel)::regclass,
                                     s.col, 'SELECT') END
ORDER BY 1
"""
ALTERED_BUILTINS_SQL = """
SELECT p.oid::regprocedure::text
       || CASE WHEN p.prosecdef THEN ' is SECURITY DEFINER' ELSE ' is no longer STABLE' END
FROM pg_proc p
WHERE p.oid < 16384
  AND (p.prosecdef OR (p.proname = 'current_setting' AND p.provolatile <> 's'))
ORDER BY 1
"""
RULES_SQL = f"""
SELECT {_NAME.format(rel="c.relname")} || ': rule ' || r.rulename
FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE r.rulename <> '_RETURN' AND r.oid >= 16384 ORDER BY 1
"""
FOREIGN_SERVERS_SQL = "SELECT srvname FROM pg_foreign_server ORDER BY 1"
LEAKPROOF_SQL = f"""
SELECT {_NAME.format(rel="p.proname")}
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.proleakproof AND p.oid >= 16384
ORDER BY 1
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

    tables = [
        {"name": name, "kind": kind, "rls": bool(rls), "force": bool(force), "owner": owner}
        for name, kind, rls, force, owner in rows(TABLES_SQL)
    ]
    roles = rows(ROLES_SQL)
    existing = {r[0] for r in roles}
    rights = {
        role: _collect_rights(connection, rows, role) for role in APP_ROLES if role in existing
    }

    policies = []
    for t, n, c, perm, u, w, quoted, alias, depends, col in rows(POLICIES_SQL):
        policy = {
            "table": t,
            "name": n,
            "command": c,
            "permissive": bool(perm),
            "using": u,
            "with_check": w,
            "references_column": bool(col),
            "depends_on": list(depends),
            "alias": alias,
            "absent_context": [],
            "partial_context": [],
        }
        if policy["permissive"]:
            policy["absent_context"], policy["partial_context"] = _probe_absent_context(
                connection, quoted, alias, u, w
            )
        policies.append(policy)

    return {
        "migration_role": rows("SELECT current_user")[0][0],
        "tables": tables,
        "rights": rights,
        "policies": policies,
        "roles": [
            {
                "name": n,
                "superuser": bool(s),
                "bypassrls": bool(b),
                "replication": bool(r),
                "createrole": bool(cr),
                "createdb": bool(cd),
                "login": bool(login),
            }
            for n, s, b, r, cr, cd, login in roles
        ],
        "memberships": [(r[0], r[1]) for r in rows(MEMBERSHIPS_SQL)],
        "settings": [r[0] for r in rows(SETTINGS_SQL)],
        "altered_builtins": [r[0] for r in rows(ALTERED_BUILTINS_SQL)],
        "rules": [r[0] for r in rows(RULES_SQL)],
        "foreign_servers": [r[0] for r in rows(FOREIGN_SERVERS_SQL)],
        "leakproof_functions": [r[0] for r in rows(LEAKPROOF_SQL)],
        "default_privileges": [r[0] for r in rows(DEFAULT_PRIVILEGES_SQL)],
        "views": [r[0] for r in rows(VIEWS_SQL)],
        "definer_functions": [r[0] for r in rows(DEFINER_SQL)],
    }


def _probe_sql(quoted: str, right: dict[str, Any]) -> tuple[str, str] | None:
    """The first row-reading statement a role's privileges allow on a table, as (kind, SQL), or
    None when they read no row."""
    if right["select_all"]:
        return "read", f"SELECT * FROM {quoted}"
    if right["select_columns"]:
        return "read", f"SELECT {', '.join(right['select_columns'])} FROM {quoted}"
    if right["delete"]:
        return "delete", f"DELETE FROM {quoted}"
    if right["update_column"]:
        return "update", f"UPDATE {quoted} SET {right['update_column']} = DEFAULT"
    return None


def _collect_rights(connection: Any, rows: Any, role: str) -> dict[str, Any]:
    """What one application role holds, and the plan of what it may run on each table it holds
    any privilege on (run as that role, `SET LOCAL ROLE`, in a savepoint rolled back)."""
    from sqlalchemy import text

    privileges: dict[str, list[str]] = {}
    plans: dict[str, str] = {}
    probes: dict[str, str] = {}
    skipped: dict[str, str] = {}
    for name, outright, select_all, columns, delete, update, held, quoted, kind in rows(
        TABLE_RIGHTS_SQL, role=role
    ):
        privileges[name] = sorted(outright)
        if kind == "f" or name in EXEMPT_TABLES:
            continue  # reported by their own rules
        right = {
            "select_all": bool(select_all),
            "select_columns": list(columns),
            "delete": bool(delete),
            "update_column": update,
        }
        probe = _probe_sql(quoted, right)
        if probe is None:
            skipped[name] = (
                f"holds only {', '.join(held)}: no row is read through it"
                if held
                else "holds no privilege on it"
            )
            continue
        probes[name], statement = probe
        savepoint = connection.begin_nested()
        try:
            connection.execute(text(f'SET LOCAL ROLE "{role}"'))
            plan = connection.exec_driver_sql(f"EXPLAIN (COSTS OFF) {statement}")
            plans[name] = "\n".join(r[0] for r in plan)
        except Exception as exc:  # noqa: BLE001 - an unreadable plan is reported, not skipped
            plans[name] = f"PLAN-ERROR {type(exc).__name__}: {str(exc).splitlines()[0][:120]}"
        finally:
            savepoint.rollback()
    return {
        "privileges": privileges,
        "plans": plans,
        "probes": probes,
        "skipped": skipped,
        "system_grants": [r[0] for r in rows(SYSTEM_GRANTS_SQL, role=role)],
        "owned": [r[0] for r in rows(OWNED_SQL, role=role)],
        "create_grants": [r[0] for r in rows(CREATE_GRANTS_SQL, role=role)],
        "exempt_grants": [
            (table, r[0])
            for table in sorted(EXEMPT_TABLES)
            for r in rows(EXEMPT_GRANT_SQL, role=role, table=f"public.{table}")
        ],
    }


def coverage(state: dict[str, Any]) -> str:
    """One line on what was judged for each application role, and which were absent."""
    parts = []
    for role in APP_ROLES:
        right = state["rights"].get(role)
        if right is None:
            parts.append(f"{role} absent (skipped: it cannot log in)")
            continue
        kinds = sorted(set(right.get("probes", {}).values()))
        counted = ", ".join(
            f"{sum(1 for k in right.get('probes', {}).values() if k == kind)} {kind}"
            for kind in kinds
        )
        skipped = right.get("skipped", {})
        none = sum(1 for reason in skipped.values() if reason == "holds no privilege on it")
        parts.append(
            f"{role}: {len(right['plans'])} plans ({counted or 'none'}), "
            f"{none} tables with no privilege, {len(skipped) - none} with no row-reading one"
        )
    return "application roles: " + "; ".join(parts)


def with_context(expression: str, values: dict[str, str], default: str) -> str | None:
    """`expression` with each current_setting('name') call replaced by `values[name]`, or by
    `default` for a setting not in `values`; None when a call is written in a form this cannot
    replace (then nothing was proven about it)."""
    replaced = _CALL.sub(lambda m: values.get(m.group(1), default), expression)
    return None if "current_setting" in replaced else replaced


def without_context(expression: str, value: str) -> str | None:
    """`expression` with every current_setting('...') call replaced by `value`."""
    return with_context(expression, {}, value)


def _probe_absent_context(
    connection: Any, quoted_table: str, alias: str, using: str | None, with_check: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Plan each expression of a permissive policy as it reads when the request carries no
    context, or an empty one (first list), and with only some reviewed settings set (second
    list). The plan is made by the migration role against an empty copy of the table's columns,
    so only the expression decides it. The copy is named in `pg_temp` (no search path can put
    another table in its place) and aliased as the table itself, so a subquery that names the
    outer table still resolves."""
    absent: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []

    trees: list[str] = []
    driver = getattr(getattr(connection, "connection", None), "driver_connection", None)

    def keep_tree(notice: Any) -> None:
        if notice.message_primary == "plan:":
            trees.append(notice.message_detail or "")

    def plan(probe: str | None) -> tuple[str, list[str], list[str]]:
        """The text plan, the hashed SubPlans whose test compares a column of the probed row,
        and the SubPlans that are EXISTS tests (both read from the planner's own tree: the text
        plan does not show them)."""
        if probe is None:
            return "PROBE-ERROR a current_setting call in a form that cannot be replaced", [], []
        inner = connection.begin_nested()
        trees.clear()
        try:
            result = connection.exec_driver_sql(
                f"EXPLAIN (COSTS OFF) SELECT 1 FROM pg_temp.{_PROBE_TABLE} "
                f"AS {alias} WHERE {probe}"
            )
            text_plan = "\n".join(r[0] for r in result)
            ties = sorted({t for tree in trees for t in hashed_ties(tree)})
            return text_plan, ties, sorted({e for tree in trees for e in exists_subplans(tree)})
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            first = str(exc).splitlines()[0][:120]
            return f"PROBE-ERROR {type(exc).__name__}: {first}", [], []
        finally:
            inner.rollback()

    if driver is not None:
        driver.add_notice_handler(keep_tree)

    outer = connection.begin_nested()
    try:
        # The planner's trees are read from the notices; keep them out of the server log when
        # the role may say so (a superuser setting, undone with this savepoint).
        if connection.exec_driver_sql("SELECT current_setting('is_superuser')").scalar() == "on":
            connection.exec_driver_sql("SET LOCAL log_min_messages = panic")
        # Set once for every probe of this policy (each probe's own savepoint keeps them).
        connection.exec_driver_sql("SET LOCAL client_min_messages = log")
        connection.exec_driver_sql("SET LOCAL debug_pretty_print = off")
        connection.exec_driver_sql("SET LOCAL debug_print_plan = on")
        connection.exec_driver_sql(
            f"CREATE TABLE pg_temp.{_PROBE_TABLE} (LIKE {quoted_table}) ON COMMIT DROP"
        )
        for label, expression in (("USING", using), ("WITH CHECK", with_check)):
            if expression is None:
                continue
            for context, value in ABSENT_CONTEXT:
                probe_plan, _, _ = plan(without_context(expression, value))
                absent.append({"expression": label, "context": context, "plan": probe_plan})
            for context, values in partial_contexts():
                probe_plan, ties, exists = plan(with_context(expression, values, "NULL::text"))
                partial.append(
                    {
                        "expression": label,
                        "context": context,
                        "plan": probe_plan,
                        "ties": ties,
                        "exists": exists,
                    }
                )
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        first = str(exc).splitlines()[0][:120]
        absent.append({"expression": "USING", "context": "absent", "plan": f"PROBE-ERROR {first}"})
    finally:
        outer.rollback()
        if driver is not None:
            driver.remove_notice_handler(keep_tree)
    return absent, partial


def _mask(text: str) -> tuple[str, list[list[str]]]:
    """`text` read left to right as SQL tokens: each string literal ('', with '' inside) blanked
    to `''`, each quoted identifier ("", with "" inside) kept but with the characters the
    parsing reads as structure hidden, and the literals found on each line. Parentheses, names
    and operators are then only ever read outside both."""
    out: list[str] = []
    literals: list[list[str]] = [[]]
    i = 0
    while i < len(text):
        c = text[i]
        if c in "'\"":
            j, body = i + 1, []
            while j < len(text):
                if text[j] == c and text[j + 1 : j + 2] == c:
                    body.append(c if c == "'" else '""')
                    j += 2
                    continue
                if text[j] == c:
                    break
                body.append(text[j])
                j += 1
            if c == "'":
                literals[-1].append("".join(body))
                out.append("''" + _LINE_BREAK_IN_TOKEN * "".join(body).count("\n"))
            else:
                out.append('"' + "".join(_HIDDEN.get(x, x) for x in body) + '"')
            i = j + 1
        else:
            out.append(c)
            if c == "\n":
                literals.append([])
            i += 1
    return "".join(out), literals


def _plan_nodes(plan: str) -> list[dict[str, Any]]:
    """The plan's nodes in order: the relation and alias a scan reads (None for any other node),
    the per-row conditions printed under it (as (masked text, literals) pairs, see _mask), and
    the SubPlans it sits in, and whether it is an anti join or under one (its rows are the ones
    that do NOT match: nothing there restricts or ties the probed row). (A bitmap index scan's
    condition is also printed as its heap scan's Recheck Cond.)"""
    nodes: list[dict[str, Any]] = []
    subplans: list[tuple[int, str]] = []  # (indent, "SubPlan 2") blocks still open
    path: list[tuple[int, bool]] = []  # (indent, anti) of the nodes above this line
    masked, literals = _mask(plan)
    for number, line in enumerate(masked.split("\n")):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        while subplans and subplans[-1][0] >= indent:
            subplans.pop()
        if _SUBPLAN_BLOCK.fullmatch(stripped):
            subplans.append((indent, stripped))
        elif number == 0 or stripped.startswith("->"):
            while path and path[-1][0] >= indent:
                path.pop()
            scan = _SCAN_NODE.search(stripped)
            relation = scan.group(1) if scan else None
            alias = (scan.group(2) or scan.group(1)) if scan else None
            blocks = {name for _, name in subplans}
            anti = "Anti Join" in stripped or any(above for _, above in path)
            path.append((indent, anti))
            nodes.append(
                {
                    "relation": relation,
                    "alias": alias,
                    "conditions": [],
                    "blocks": blocks,
                    "anti": anti,
                }
            )
        elif _ROW_CONDITION.match(line) and nodes:
            nodes[-1]["conditions"].append((stripped, literals[number]))
    return nodes


def _node_after(tree: str, key: str) -> str | None:
    """The `{...}` node that follows `key` in a planner tree, or None."""
    at = tree.find(key)
    if at < 0:
        return None
    start = tree.find("{", at)
    depth, i = 0, start
    while 0 <= i < len(tree):
        if tree[i] == "\\":  # the tree escapes a brace inside a name
            i += 2
            continue
        depth += {"{": 1, "}": -1}.get(tree[i], 0)
        if depth == 0:
            return tree[start : i + 1]
        i += 1
    return None


def _uncast(node: str) -> str:
    """`node` without the casts around it that lose nothing: a relabel to an unconstrained type
    (`varchar` to `text`) and an output-function coercion to text or varchar (`uuid::text`). A
    cast function (`::"char"`, `::varchar(1)`, `int::boolean`) may map many values to one and
    is not removed, so the column under it does not tie the row."""
    while True:
        inner = _node_after(node, ":arg ") or ""
        rest = node[node.find(inner) + len(inner) :] if inner else ""
        if node.startswith("{RELABELTYPE ") and ":resulttypmod -1 " in rest:
            node = inner
        elif node.startswith("{COERCEVIAIO ") and re.match(r" :resulttype (?:25|1043) ", rest):
            node = inner
        else:
            return node


def hashed_ties(tree: str) -> list[str]:
    """The hashed SubPlans in a planner tree (debug_print_plan) whose test is `<column of the
    probed row> = <subquery output>`. A hash table is only built for an equality, but its left
    side can be anything (`('admin' || left(id::text, 0)) IN (SELECT m.role ...)` compares a
    constant): only a column of the outer row, at most cast, ties the subquery to the row."""
    tree = " ".join(tree.split())
    tied: list[str] = []
    for found in re.finditer(r"\{SUBPLAN ", tree):
        node = _node_after(tree[found.start() :], "{SUBPLAN ") or ""
        name = re.search(r":plan_name SubPlan\\ (\d+)", node)
        test = _node_after(node, ":testexpr ") or ""
        if not name or ":useHashTable true" not in node or not test.startswith("{OPEXPR "):
            continue
        args = test[test.find(":args (") + len(":args (") :]
        left = _node_after(args, "") or ""
        right = _node_after(args[len(left) :], "") or ""
        if _uncast(right).startswith("{PARAM ") and re.match(
            r"\{VAR :varno 1 :varattno [1-9]\d* [^{}]*:varlevelsup 0 ", _uncast(left)
        ):
            tied.append(f"SubPlan {name.group(1)}")
    return tied


def exists_subplans(tree: str) -> list[str]:
    """The SubPlans in a planner tree that are EXISTS tests (:subLinkType 0). A bare
    `SubPlan N` in a text plan can also be a scalar subquery (`(SELECT count(*) >= 0 ...)`),
    which says nothing about whether a row matched."""
    tree = " ".join(tree.split())
    found: list[str] = []
    for start in re.finditer(r"\{SUBPLAN ", tree):
        node = _node_after(tree[start.start() :], "{SUBPLAN ") or ""
        name = re.search(r":plan_name SubPlan\\ (\d+)", node)
        if name and node.startswith("{SUBPLAN :subLinkType 0 "):
            found.append(f"SubPlan {name.group(1)}")
    return found


def _split(expression: str, word: str) -> list[str]:
    """`expression` without its outer parentheses, split at `word` outside any parentheses."""
    while expression.startswith("(") and _closing(expression, 0) == len(expression) - 1:
        expression = expression[1:-1].strip()
    parts, depth, start = [], 0, 0
    for i, c in enumerate(expression):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth == 0 and expression.startswith(f" {word} ", i):
            parts.append(expression[start:i].strip())
            start = i + len(word) + 2
    return parts + [expression[start:].strip()]


def _closing(expression: str, start: int) -> int:
    depth = 0
    for i in range(start, len(expression)):
        depth += {"(": 1, ")": -1}.get(expression[i], 0)
        if depth == 0:
            return i
    return -1


def _conjuncts(condition: str) -> list[str]:
    """The top-level AND terms of a plan condition, each without its outer parentheses."""
    body = condition.split(":", 1)[1].strip()
    return [_split(term, "AND")[0] for term in _split(body, "AND")]


def _with_literals(parts: list[str], literals: list[str]) -> list[tuple[str, list[str]]]:
    """Each part of a masked expression with the literals that were blanked inside it."""
    paired, used = [], 0
    for part in parts:
        count = part.count("''")
        paired.append((part, literals[used : used + count]))
        used += count
    return paired


def _context_filters_rows(
    plan: str,
    alias: str,
    ties: frozenset[str] = frozenset(),
    exists: frozenset[str] = frozenset(),
) -> bool:
    """A plan made with some settings set whose rows still depend on what was set.

    A condition restricts rows when every top-level OR branch of it does, and an AND does when
    one of its terms does. A term restricts when one of the fixed values is in one of its string
    literals, when it is a SubPlan whose rows are restricted and tied to the probed row (a
    `hashed SubPlan` whose test, read from the planner's tree, compares a column of the row:
    `ties`; or a correlated SubPlan whose restricted relation is tied by an equality with the
    table). So
    `org = <ctx> OR (<ctx> IS NOT NULL AND id IS NOT NULL)` does not restrict: its second branch
    only checks that a setting is present. The rows restrict when a condition of the probed table
    does, or when a relation the table is joined to (outside any SubPlan) has a restricting
    condition and is tied: by an equality between a column of the table and one of its columns
    as a top-level AND term (`datasets.organization_id = m.organization_id`), or, for a join's
    own condition, when every relation it names is tied. Names, operators and parentheses are
    read outside string literals and quoted identifiers (_mask)."""
    if plan.startswith("PROBE-ERROR") or re.search(r"^\s*InitPlan\b", plan, re.M):
        return False  # an InitPlan runs once and gates the whole scan
    if _LINE_BREAK_IN_TOKEN in _mask(plan)[0]:
        return False  # a name or literal with a line break in it could fake plan lines
    values = [v.split("'")[1] for v in (*PRESENT_VALUES.values(), *SECOND_VALUES.values())]
    alias = _mask(alias)[0]
    nodes = _plan_nodes(plan)
    correlated: set[str] = set()
    for node in nodes:
        if node["anti"]:
            continue  # nothing under an anti join ties, its own condition included
        for condition, _ in node["conditions"]:
            for term in _conjuncts(condition):
                equality = _EQUALITY.fullmatch(term)
                if not equality:
                    continue
                left, right = equality.group(1), equality.group(2)
                if alias in (left, right):
                    other = (right if left == alias else left) or node["alias"]
                    if other:
                        correlated.add(other)

    def ties_node(node: dict[str, Any], condition: str) -> bool:
        names = set(_QUALIFIER.findall(condition))
        return node["alias"] in correlated or (
            node["alias"] is None and bool(names) and names <= correlated | {alias}
        )

    def subplan_restricts(name: str, hashed: bool) -> bool:
        return any(
            restricts(body, lits) and (hashed or ties_node(node, body))
            for node in nodes
            if name in node["blocks"] and not node["anti"]
            for condition, lits in node["conditions"]
            for body in [condition.split(":", 1)[1].strip()]
        )

    def restricts(expression: str, literals: list[str]) -> bool:
        for word, combine in (("OR", all), ("AND", any)):
            parts = _split(expression, word)
            if len(parts) > 1:
                return combine(restricts(p, lits) for p, lits in _with_literals(parts, literals))
        atom = _split(expression, "AND")[0]
        if any(value in literal for literal in literals for value in values):
            return bool(_VALUE_EQUALITY.fullmatch(atom))
        hashed = _HASHED_SUBPLAN.fullmatch(atom)
        if hashed:
            return hashed.group(1) in ties and subplan_restricts(hashed.group(1), True)
        return atom in exists and subplan_restricts(atom, False)

    for node in nodes:
        if node["blocks"] or (node["anti"] and node["relation"] != _PROBE_TABLE):
            continue  # inside a SubPlan: judged where it is used; under an anti join: excluded
        for condition, lits in node["conditions"]:
            body = condition.split(":", 1)[1].strip()
            if not restricts(body, lits):
                continue
            if node["relation"] == _PROBE_TABLE or ties_node(node, condition):
                return True
    return False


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
    expected = {
        (label, context)
        for label, expression in (("USING", policy["using"]), ("WITH CHECK", policy["with_check"]))
        if expression is not None
        for context, _ in ABSENT_CONTEXT
    }
    probed = {(p["expression"], p["context"]) for p in policy["absent_context"]}
    for label, context in sorted(expected - probed):
        found.append(f"{where} {label} was not planned with the context {context}")
    for probe in policy["absent_context"]:
        plan = probe["plan"]
        if plan.strip() == _NO_ROWS_PLAN:
            continue
        first = plan.splitlines()[0][:100] if plan else ""
        if plan.startswith("PROBE-ERROR"):
            found.append(
                f"{where} {probe['expression']} could not be planned with the request's context "
                f"{probe['context']} (compare through NULLIF(current_setting(...), '')): {first}"
            )
        else:
            found.append(
                f"{where} {probe['expression']} admits rows when the request's context is "
                f"{probe['context']}: {first}"
            )
    expected_partial = {
        (label, context)
        for label, expression in (("USING", policy["using"]), ("WITH CHECK", policy["with_check"]))
        if expression is not None
        for context, _ in partial_contexts()
    }
    partial = policy.get("partial_context", [])
    for label, context in sorted(
        expected_partial - {(p["expression"], p["context"]) for p in partial}
    ):
        found.append(f"{where} {label} was not planned with {context}")
    alias = policy["alias"]
    for probe in partial:
        plan = probe["plan"]
        ties = frozenset(probe.get("ties", ()))
        exists = frozenset(probe.get("exists", ()))
        if plan.strip() == _NO_ROWS_PLAN or _context_filters_rows(plan, alias, ties, exists):
            continue
        first = plan.splitlines()[0][:100] if plan else ""
        found.append(
            f"{where} {probe['expression']} admits every row with {probe['context']}: {first}"
        )
    for dependency in policy["depends_on"]:
        found.append(f"{where} depends on {dependency}, which a migration created")
    return found


def _role_problems(state: dict[str, Any]) -> list[str]:
    found: list[str] = []
    app = [r for r in state["roles"] if r["name"] == APP_ROLE]
    if not app:
        found.append(f"the application role {APP_ROLE} does not exist: its rights were not judged")
    for name in APP_ROLES:
        exists = any(r["name"] == name for r in state["roles"])
        if exists and name not in state["rights"]:
            found.append(f"the application role {name} exists but its rights were not read")
    for role in state["roles"]:
        is_app = role["name"] in APP_ROLES
        who = f"the application role {role['name']}" if is_app else f"role {role['name']}"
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
        if role["login"] and role["name"] not in REVIEWED_LOGIN_ROLES:
            found.append(f"{who} can log in and is not a reviewed login role")
    for member, group in state["memberships"]:
        who = f"the application role {member}" if member in APP_ROLES else f"role {member}"
        found.append(f"{who} is a member of {group}")
    for setting in state["settings"]:
        found.append(f"a setting is stored for {setting[:100]}")
    for name, right in state["rights"].items():
        for target in right["create_grants"]:
            found.append(f"the application role {name} may CREATE in {target}")
        for grant in right["system_grants"]:
            found.append(f"the application role {name} holds {grant}")
        for owned in right["owned"]:
            found.append(f"the application role {name} owns {owned}")
    for builtin in state["altered_builtins"]:
        found.append(f"built-in {builtin} (a migration altered it)")
    for entry in state["default_privileges"]:
        found.append(f"default privileges are defined: {entry[:120]}")
    return found


_PROBE_VERBS = {"read": "readable", "delete": "deletable", "update": "updatable"}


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
        for role, right in state["rights"].items():
            for privilege in right["privileges"].get(name, []):
                found.append(f"{name}: the application role {role} holds {privilege}")
            plan = right["plans"].get(name)
            if plan is not None and not (
                _SETTING.search(_mask(plan)[0]) or plan.strip() == _NO_ROWS_PLAN
            ):
                first = plan.splitlines()[0][:100] if plan else ""
                # sovra_app keeps the wording its proofs pin; any other role is named
                who = "the application role" + ("" if role == APP_ROLE else f" {role}")
                verb = _PROBE_VERBS[right.get("probes", {}).get(name, "read")]
                found.append(f"{name}: {verb} by {who} with no row filter in its plan: {first}")

    for policy in state["policies"]:
        found.extend(_policy_problems(policy))
    found.extend(_role_problems(state))

    for view in state["views"]:
        found.append(f"{view}: a view or materialized view that reads with its owner's rights")
    for function in state["definer_functions"]:
        if function not in REVIEWED_DEFINER_FUNCTIONS:
            found.append(f"{function}: SECURITY DEFINER function, not reviewed")
    for role, right in state["rights"].items():
        for table, privilege in right["exempt_grants"]:
            found.append(f"{table}: exempt table, but {role} holds {privilege} on it")
    for rule in state["rules"]:
        found.append(f"{rule} (a rewrite rule runs with the table owner's rights)")
    for server in state["foreign_servers"]:
        found.append(f"foreign server {server}: a path to data outside row-level security")
    for function in state["leakproof_functions"]:
        found.append(f"{function}: LEAKPROOF function (may run before the row filter)")
    return found
