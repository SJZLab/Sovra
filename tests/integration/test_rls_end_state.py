#!/usr/bin/env python3
"""Law 18 on the real end state: every table `alembic upgrade head` leaves behind is judged.

Runs the migrations on a real Postgres, reads its catalog and applies the rules of
tests/security/rls_end_state.py. It then opens each surface on that same database, inside a
transaction that is rolled back, and requires the rules to name it: the check is shown able to
fail on the real catalog in every run, not only on hand-built rows. Constructs that only narrow
access (a RESTRICTIVE policy, a `security_invoker` view) are applied the same way and must NOT
be reported.

Selected for any pull request that changes a migration (the constant below names the package)
or apps/api/alembic.ini (named in the CI job block).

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
APP = es.APP_ROLE
WORKER, SWEEPER = "sovra_worker", "sovra_upload_sweeper"
assert (APP, WORKER, SWEEPER) == es.APP_ROLES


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
# then report. {t} is a real tenant table the application role may read, {p} its policy, {u}
# that policy's own USING expression, {c} a column of the table, {d} the database.
_SWAP = "DROP POLICY {p} ON {t}; CREATE POLICY {p} ON {t} "
_EXTRA = "CREATE POLICY end_state_extra ON {t} FOR SELECT "
_CTX = "current_setting('app.current_organization_id', true)"
_SIDE = "CREATE SCHEMA end_state_side; CREATE TABLE end_state_side.rows (organization_id uuid); "
_NO_FILTER = "readable by the application role with no row filter in its plan"
_ABSENT = "admits rows when the request's context is absent"
_SUBJ = "NULLIF(current_setting('app.current_subject', true), '')"
_ISS = "NULLIF(current_setting('app.current_issuer', true), '')"
_EVERY_ROW = "admits every row with only"
_OWN = (
    "CREATE TABLE {n} (organization_id uuid){tail}; ALTER TABLE {n} ENABLE ROW LEVEL SECURITY; "
    "ALTER TABLE {n} FORCE ROW LEVEL SECURITY; "
)


# GOV-F13: the restricted logins of migration 0069, as it makes them (column grants only).
# Each is made only if the migrations have not made it already, so the cases hold before and
# after 0069 (no "; " inside the DO block: _apply splits statements there).
def _ensure(role: str) -> str:
    return (
        f"DO $$BEGIN IF to_regrole('{role}') IS NULL THEN CREATE ROLE {role} LOGIN NOINHERIT;"
        "END IF;END$$; "
    )


_W = (
    _ensure(WORKER) + f"GRANT USAGE ON SCHEMA public TO {WORKER}; "
    f"GRANT SELECT ({{c}}) ON {{t}} TO {WORKER}; "
)
_S = (
    _ensure(SWEEPER) + f"GRANT USAGE ON SCHEMA public TO {SWEEPER}; "
    f"GRANT SELECT ({{c}}) ON {{t}} TO {SWEEPER}; "
)
# A table no migration made, policied like a tenant table, that no role holds anything on yet.
_FRESH = (
    _OWN.format(n="end_state_fresh", tail="")
    + f"CREATE POLICY fresh ON end_state_fresh USING (organization_id = NULLIF({_CTX}, '')::uuid); "
)
WORKER_FAULTS = [
    (_W + f"ALTER ROLE {WORKER} BYPASSRLS", f"the application role {WORKER} has BYPASSRLS"),
    (_S + f"ALTER ROLE {SWEEPER} SUPERUSER", f"the application role {SWEEPER} is a superuser"),
    (_W + f"ALTER ROLE {WORKER} CREATEDB", f"the application role {WORKER} has CREATEDB"),
    (
        _W + f"GRANT CREATE ON SCHEMA public TO {WORKER}",
        f"the application role {WORKER} may CREATE in schema public",
    ),
    (_W + f"GRANT {APP} TO {WORKER}", f"the application role {WORKER} is a member of {APP}"),
    (
        _S + _ensure(WORKER) + f"GRANT {WORKER} TO {SWEEPER}",
        f"the application role {SWEEPER} is a member of {WORKER}",
    ),
    (
        "CREATE ROLE sovra_other LOGIN",
        "role sovra_other can log in and is not a reviewed login role",
    ),
    (
        _W + f"GRANT TRUNCATE ON {{t}} TO {WORKER}",
        f"{{t}}: the application role {WORKER} holds TRUNCATE",
    ),
    (
        _W + f"GRANT SELECT ON pg_authid TO {WORKER}",
        f"the application role {WORKER} holds SELECT on pg_authid",
    ),
    (
        _S + f"GRANT SELECT (version_num) ON alembic_version TO {SWEEPER}",
        f"alembic_version: exempt table, but {SWEEPER} holds SELECT",
    ),
    # the column grant is probed as the role: an allow-all policy reads every row
    (
        _W + _SWAP + "USING (true OR ({u}))",
        f"{{t}}: readable by the application role {WORKER} with no row filter in its plan",
    ),
    (
        _SIDE + _ensure(WORKER) + f"GRANT USAGE ON SCHEMA end_state_side TO {WORKER}; "
        f"GRANT SELECT (organization_id) ON end_state_side.rows TO {WORKER}",
        f"end_state_side.rows: readable by the application role {WORKER} with no row filter in "
        "its plan: Seq Scan",
    ),
    (
        _SIDE + _ensure(WORKER) + f""
        f"GRANT SELECT (organization_id) ON end_state_side.rows TO {WORKER}",
        f"end_state_side.rows: readable by the application role {WORKER} with no row filter in "
        "its plan: PLAN-ERROR",
    ),
    (
        _SIDE + _ensure(WORKER) + f"GRANT USAGE ON SCHEMA end_state_side TO {WORKER}; "
        f"GRANT DELETE ON end_state_side.rows TO {WORKER}",
        f"end_state_side.rows: deletable by the application role {WORKER} with no row filter in "
        "its plan: Delete",
    ),
    (
        _SIDE + _ensure(WORKER) + f"GRANT USAGE ON SCHEMA end_state_side TO {WORKER}; "
        f"GRANT UPDATE (organization_id) ON end_state_side.rows TO {WORKER}",
        f"end_state_side.rows: updatable by the application role {WORKER} with no row filter in "
        "its plan: Update",
    ),
    # the sweeper given table-level SELECT on a table whose policy allows every row
    (
        _ensure(SWEEPER) + _SWAP + "USING (true OR ({u})); " f"GRANT SELECT ON {{t}} TO {SWEEPER}",
        f"{{t}}: readable by the application role {SWEEPER} with no row filter in its plan",
    ),
    # a SELECT on a system column alone reads every row: it is probed like any column grant
    (
        _ensure(WORKER) + _SWAP + "USING (true OR ({u})); "
        f"GRANT SELECT (ctid) ON {{t}} TO {WORKER}",
        f"{{t}}: readable by the application role {WORKER} with no row filter in its plan",
    ),
    # an owner may ALTER or DROP what it owns, whatever its grants (a function a RESTRICTIVE
    # policy calls made IMMUTABLE, or dropped with CASCADE and the policy with it)
    (
        "CREATE FUNCTION end_state_owned() RETURNS boolean LANGUAGE sql STABLE AS 'SELECT true'; "
        f"ALTER FUNCTION end_state_owned() OWNER TO {APP}",
        f"the application role {APP} owns function end_state_owned()",
    ),
    (
        _ensure(WORKER) + "CREATE FUNCTION end_state_gate() RETURNS boolean LANGUAGE sql STABLE "
        "AS 'SELECT true'; CREATE POLICY end_state_gate ON {t} AS RESTRICTIVE FOR SELECT "
        f"USING (end_state_gate()); ALTER FUNCTION end_state_gate() OWNER TO {WORKER}",
        f"the application role {WORKER} owns function end_state_gate()",
    ),
    (
        _ensure(WORKER) + "CREATE TYPE end_state_kind AS ENUM ('a'); "
        f"ALTER TYPE end_state_kind OWNER TO {WORKER}",
        f"the application role {WORKER} owns type end_state_kind",
    ),
    (
        _ensure(SWEEPER) + "CREATE SEQUENCE end_state_seq2; "
        f"ALTER SEQUENCE end_state_seq2 OWNER TO {SWEEPER}",
        f"the application role {SWEEPER} owns sequence end_state_seq2",
    ),
    (
        _ensure(WORKER) + f"CREATE SCHEMA end_state_own AUTHORIZATION {WORKER}",
        f"the application role {WORKER} owns schema end_state_own",
    ),
    (
        _ensure(WORKER) + "SELECT lo_create(424242); "
        f"ALTER LARGE OBJECT 424242 OWNER TO {WORKER}",
        f"the application role {WORKER} owns large object 424242",
    ),
    (
        _ensure(WORKER) + "CREATE FUNCTION end_state_eq2(text, text) RETURNS boolean "
        "LANGUAGE sql IMMUTABLE AS 'select true'; CREATE OPERATOR ==== (LEFTARG = text, "
        "RIGHTARG = text, FUNCTION = end_state_eq2); "
        f"ALTER OPERATOR ==== (text, text) OWNER TO {WORKER}",
        f"the application role {WORKER} owns operator ====(text,text)",
    ),
]
FAULTS = WORKER_FAULTS + [
    # -- the table itself --
    ("ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY", "{t}: row-level security is not forced"),
    ("ALTER TABLE {t} DISABLE ROW LEVEL SECURITY", "{t}: row-level security is not enabled"),
    ("DROP POLICY {p} ON {t}", "{t}: has no policy"),
    ("CREATE TABLE end_state_bare (id int)", "end_state_bare: row-level security is not enabled"),
    (
        "CREATE UNLOGGED TABLE end_state_unlogged (id int)",
        "end_state_unlogged: row-level security is not enabled",
    ),
    (
        'CREATE TABLE "end_state.dotted" (id int)',
        '"end_state.dotted": row-level security is not enabled',
    ),
    (
        "CREATE TABLE end_state_part (id int) PARTITION BY RANGE (id)",
        "end_state_part: row-level security is not enabled",
    ),
    (_SIDE.rstrip("; "), "end_state_side.rows: has no policy"),
    (
        "CREATE TABLE information_schema.end_state_copy (id int)",
        "information_schema.end_state_copy: row-level security is not enabled",
    ),
    (
        "CREATE EXTENSION IF NOT EXISTS file_fdw; "
        "CREATE SERVER end_state_files FOREIGN DATA WRAPPER file_fdw; "
        "CREATE FOREIGN TABLE end_state_foreign (line text) SERVER end_state_files "
        "OPTIONS (filename '/dev/null')",
        "end_state_foreign: a foreign table cannot carry row-level security",
    ),
    (
        "CREATE EXTENSION IF NOT EXISTS file_fdw; "
        "CREATE SERVER end_state_files FOREIGN DATA WRAPPER file_fdw",
        "foreign server end_state_files",
    ),
    (
        "CREATE RULE end_state_rule AS ON DELETE TO {t} DO INSTEAD NOTHING",
        "{t}: rule end_state_rule",
    ),
    # -- what the application role's own SELECT would run --
    (_SWAP + "USING (true OR ({u}))", "{t}: " + _NO_FILTER),
    (
        _SWAP + "USING (true OR ({u})); CREATE POLICY end_state_narrow ON {t} AS RESTRICTIVE "
        "FOR SELECT USING ({c}::text <> 'x')",
        "{t}: " + _NO_FILTER + ": Seq Scan",
    ),
    (
        _SIDE + f"GRANT USAGE ON SCHEMA end_state_side TO {APP}; "
        f"GRANT SELECT ON end_state_side.rows TO {APP}",
        "end_state_side.rows: " + _NO_FILTER + ": Seq Scan",
    ),
    (
        _SIDE + f"GRANT SELECT ON end_state_side.rows TO {APP}",
        "end_state_side.rows: " + _NO_FILTER + ": PLAN-ERROR",
    ),
    # -- policies: missing or constant expressions --
    (_SWAP + "USING (true) WITH CHECK (true)", "{t}: policy {p} USING is a bare `true`"),
    (_SWAP + "USING ({u}) WITH CHECK (true)", "{t}: policy {p} WITH CHECK is a bare `true`"),
    (_EXTRA + "USING (true)", "{t}: policy end_state_extra USING is a bare `true`"),
    ("CREATE POLICY end_state_extra ON {t} FOR SELECT", "end_state_extra has no USING expression"),
    ("CREATE POLICY end_state_extra ON {t} FOR UPDATE", "end_state_extra has no USING expression"),
    ("CREATE POLICY end_state_extra ON {t} FOR DELETE", "end_state_extra has no USING expression"),
    (
        "CREATE POLICY end_state_extra ON {t} FOR INSERT",
        "end_state_extra has no WITH CHECK expression",
    ),
    (_EXTRA + "USING (1 = 1)", "end_state_extra USING does not depend on the request's context"),
    # -- policies: the context --
    (
        _EXTRA + "USING (current_setting('x', true) IS NULL OR true)",
        "end_state_extra USING reads a setting outside the reviewed set: x",
    ),
    (
        _EXTRA + "USING (current_setting('server_version') IS NOT NULL)",
        "end_state_extra USING reads a setting outside the reviewed set: server_version",
    ),
    (
        _SWAP + "USING (current_setting('app.system', true) = 'on' OR ({u}))",
        "{t}: policy {p} USING reads a setting outside the reviewed set: app.system",
    ),
    (
        _EXTRA + "USING (({u}) AND current_setting('app.other', true) IS NOT NULL)",
        "end_state_extra USING reads a setting outside the reviewed set: app.other",
    ),
    (
        _EXTRA + f"USING ({_CTX} IS NOT DISTINCT FROM {_CTX})",
        "{t}: policy end_state_extra does not reference a column of its table",
    ),
    (
        "CREATE FUNCTION end_state_org() RETURNS text LANGUAGE sql STABLE "
        f"AS $$ SELECT {_CTX} $$; " + _EXTRA + "USING ({c}::text = end_state_org())",
        "end_state_extra USING does not depend on the request's context",
    ),
    # -- policies: rows admitted when the request carries no context --
    (
        "CREATE POLICY end_state_extra ON {t} FOR DELETE USING (true OR ({u}))",
        "{t}: policy end_state_extra USING " + _ABSENT,
    ),
    (
        "CREATE POLICY end_state_extra ON {t} FOR UPDATE USING (true OR ({u}))",
        "{t}: policy end_state_extra USING " + _ABSENT,
    ),
    (
        _SWAP + "USING ({u}) WITH CHECK (true OR ({u}))",
        "{t}: policy {p} WITH CHECK " + _ABSENT,
    ),
    (_EXTRA + f"USING ({_CTX} IS NULL OR ({{u}}))", "end_state_extra USING " + _ABSENT),
    (
        _EXTRA + f"USING ({{c}}::text = COALESCE(NULLIF({_CTX}, ''), {{c}}::text))",
        "end_state_extra USING " + _ABSENT,
    ),
    (
        _EXTRA + f"USING ({_CTX} = '' OR ({{u}}))",
        "end_state_extra USING admits rows when the request's context is empty",
    ),
    (
        "CREATE TABLE end_state_wo (organization_id uuid); "
        "ALTER TABLE end_state_wo ENABLE ROW LEVEL SECURITY; "
        "ALTER TABLE end_state_wo FORCE ROW LEVEL SECURITY; "
        f"GRANT INSERT, DELETE ON end_state_wo TO {APP}; "
        f"CREATE POLICY wo ON end_state_wo USING (true OR organization_id::text = {_CTX})",
        "end_state_wo: policy wo USING " + _ABSENT,
    ),
    # -- policies: the no-rows plan must be the whole plan, and the planner's own answer --
    (
        _SWAP + f"USING (({{u}}) OR NOT EXISTS (SELECT 1 FROM memberships m "
        f"WHERE m.subject = {_SUBJ}))",
        "{t}: policy {p} USING " + _ABSENT,
    ),
    (
        _SWAP + f"USING ({{c}} IS NOT NULL AND (SELECT count(*) FROM memberships m "
        f"WHERE m.subject = {_SUBJ}) = 0)",
        "{t}: policy {p} USING " + _ABSENT,
    ),
    (
        _SWAP + "USING (({u}) OR {c}::text <> 'One-Time Filter: false')",
        "{t}: policy {p} USING " + _ABSENT,
    ),
    (
        _SWAP + f"USING ({{u}}) WITH CHECK ({_CTX} = '' OR ({{u}}))",
        "{t}: policy {p} WITH CHECK admits rows when the request's context is empty",
    ),
    (
        _OWN.format(n="end_state_zp", tail=" PARTITION BY HASH (organization_id)")
        + f"CREATE POLICY zp ON end_state_zp USING (true OR organization_id::text = {_CTX})",
        "end_state_zp: policy zp USING " + _ABSENT,
    ),
    (
        _OWN.format(n="end_state_nn", tail="")
        + f"CREATE POLICY nn ON end_state_nn USING (organization_id = {_CTX}::uuid)",
        "end_state_nn: policy nn USING could not be planned with the request's context empty",
    ),
    (
        "CREATE FUNCTION end_state_is_app() RETURNS boolean LANGUAGE sql IMMUTABLE "
        f"AS $$ select current_user = '{APP}' $$; "
        "CREATE POLICY end_state_extra ON {t} FOR UPDATE USING (({u}) OR end_state_is_app())",
        "{t}: policy end_state_extra depends on function end_state_is_app, which a migration",
    ),
    (
        "CREATE FUNCTION end_state_is_login() RETURNS boolean LANGUAGE sql IMMUTABLE "
        f"AS $$ select session_user = '{APP}' $$; "
        + _SWAP
        + "USING ({u}) WITH CHECK (({u}) OR end_state_is_login())",
        "{t}: policy {p} depends on function end_state_is_login, which a migration created",
    ),
    (
        "CREATE FUNCTION end_state_eq(text, text) RETURNS boolean LANGUAGE sql IMMUTABLE "
        "AS 'select true'; CREATE OPERATOR === (LEFTARG = text, RIGHTARG = text, "
        "FUNCTION = end_state_eq); " + _EXTRA + f"USING ({{c}}::text === {_CTX})",
        "{t}: policy end_state_extra depends on operator ===, which a migration created",
    ),
    # -- policies: an arm that opens when only some settings are set --
    (
        _SWAP + f"USING (({{u}}) OR {_SUBJ} IS NOT NULL)",
        "{t}: policy {p} USING " + _EVERY_ROW + " subject set",
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NULL))",
        "{t}: policy {p} USING " + _EVERY_ROW + " subject set",
    ),
    (
        _EXTRA + f"USING ({{c}} IS NOT NULL AND length({_SUBJ}) > 0)",
        "{t}: policy end_state_extra USING " + _EVERY_ROW + " subject set",
    ),
    (
        _SWAP + f"USING ({{u}}) WITH CHECK (({{u}}) OR {_ISS} IS NOT NULL)",
        "{t}: policy {p} WITH CHECK " + _EVERY_ROW + " issuer set",
    ),
    # an uncorrelated membership arm: it gates the whole scan once, for every member
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS "
        f"(SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and subject set: Result",
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({{c}} IS NOT NULL AND (SELECT count(*) FROM memberships m "
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS}) > 0))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and subject set",
    ),
    # the same arm opened only when every setting is set, the organization included
    (
        _SWAP + f"USING (({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND {_SUBJ} IS NOT NULL AND "
        f"{_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} "
        f"AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and organization_id and subject set",
    ),
    # a correlation written wrong: the subquery names the table but ties none of its rows
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE {t}.{c} = {t}.{c} "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW + " issuer and subject set",
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS "
        "(SELECT 1 FROM memberships m WHERE {t}.{c} = {t}.{c} "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and subject set",
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS "
        "(SELECT 1 FROM memberships m WHERE {t}.{c} IS NOT NULL "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and subject set",
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND {{c}}::text IN "
        "(SELECT {t}.{c}::text FROM memberships m "
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW + " issuer and subject set",
    ),
    # a tie that is not an equality between a column of the table and one of the subquery's
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE {t}.{c} IS NOT NULL "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS} AND m.role <> 'x {{t}}.y'))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE "
        "m.organization_id::text > {t}.{c}::text "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE "
        "COALESCE({t}.{c}::text, m.subject) IS NOT NULL "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE "
        "(m.organization_id::text = {t}.{c}::text OR m.role = 'organization_admin') "
        f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + "USING (('organization_admin' || left({c}::text, 0)) IN (SELECT m.role "
        f"FROM memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    # a hashed SubPlan that ties nothing: its test compares a constant, or it sits under a NOT
    # or an IS NOT NULL (the planner's text shows `(hashed SubPlan 1)` alike for all of them)
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND "
        "('organization_admin' || left({c}::text, 0)) IN (SELECT m.role FROM memberships m "
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND "
        "{c}::text NOT IN (SELECT m.organization_id::text FROM memberships m "
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND "
        "({c}::text IN (SELECT m.organization_id::text FROM memberships m "
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})) IS NOT NULL))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # round 2: a quoted alias is a name; a quote inside a quoted identifier opens no literal;
    # a migration's table named like the probe is not the probe; a lossy cast ties nothing
    (
        _EXTRA + f'USING ({_SUBJ} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships "M2" '
        f'WHERE ("M2".subject::text || {{t}}.{{c}}::text) = ({_SUBJ} || {{t}}.{{c}}::text)))',
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f'USING ({_SUBJ} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships "M2" '
        f'WHERE "M2".subject = {_SUBJ} OR {{t}}.{{c}} IS NULL))',
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships m1, "
        'memberships "M2" WHERE m1.organization_id::text = {t}.{c}::text AND '
        f'(m1.subject::text || "M2".subject::text) = (m1.subject::text || {_SUBJ})))',
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships "
        'AS m(id, "o\'"), unnest(ARRAY[true, true]) AS v("\')") WHERE '
        f'm.subject = {_SUBJ} AND ({{t}}.{{c}} = m."o\'" OR v."\')")))',
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        "CREATE SCHEMA end_state_atk; "
        "CREATE TABLE end_state_atk.end_state_probe (organization_id uuid, subject text); "
        "ALTER TABLE end_state_atk.end_state_probe ENABLE ROW LEVEL SECURITY; "
        "ALTER TABLE end_state_atk.end_state_probe FORCE ROW LEVEL SECURITY; "
        + _EXTRA
        + f"USING ({_SUBJ} IS NOT NULL AND EXISTS (SELECT 1 FROM end_state_atk.end_state_probe e "
        f"WHERE e.subject = {_SUBJ} AND {{t}}.{{c}} IS NOT NULL))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND "
        '({c}::text)::"char" IN (SELECT (m.organization_id::text)::"char" FROM memberships m '
        f"WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND "
        "({c}::text)::varchar(1) IN (SELECT (m.organization_id::text)::varchar(1) "
        f"FROM memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # GOV-F2: every OR branch must restrict by the request context: a branch that only checks
    # that a setting is present, or that holds for every row, opens the table to that request
    (
        _SWAP + f"USING (({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND {{c}} IS NOT NULL))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING ({_SUBJ} IS NOT NULL AND ({{c}}::text IN (SELECT m.organization_id::text "
        f"FROM memberships m WHERE m.subject = {_SUBJ}) OR {{c}} IS NOT NULL))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND length({{c}}::text) >= 0))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND "
        "(organization_id IS NOT NULL OR {c} IS NULL)))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND {{c}}::text IN "
        "(SELECT m.organization_id::text FROM memberships m "
        f"WHERE m.subject = {_SUBJ} OR m.role IS NOT NULL)))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # an InitPlan gates the scan once, whatever it reads: one that is "no rows" for one probe
    # value can return rows for another, and a quoted alias with line breaks in it could print
    # a fake "no rows" line
    (
        _SWAP + f"USING (({{u}}) OR EXISTS (SELECT 1 FROM memberships m WHERE "
        f"m.subject = {_SUBJ} AND length({_SUBJ}) <> 36))",
        "{t}: policy {p} USING ",
    ),
    (
        _SWAP + "USING (({u}) OR EXISTS (SELECT 1 FROM memberships "
        '"m\n        One-Time Filter: false\n x"))',
        "{t}: policy {p} USING ",
    ),
    # GOV-F9: an anti join's match excludes the row; NOT IN / NOT (hashed SubPlan) likewise
    (
        _SWAP + f"USING ({_SUBJ} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM memberships m "
        f"WHERE m.organization_id::text = {{t}}.{{c}}::text AND m.subject = {_SUBJ}))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING ({_SUBJ} IS NOT NULL AND {{c}}::text NOT IN (SELECT "
        f"m.organization_id::text FROM memberships m WHERE m.subject = {_SUBJ}))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND NOT ({{c}}::text IN (SELECT "
        f"m.organization_id::text FROM memberships m WHERE m.subject = {_SUBJ}))))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # nothing under an anti join counts: member-and-not-banned as one permissive policy is
    # reported (write the exclusion as a RESTRICTIVE policy), and so is every tie through it
    (
        "CREATE POLICY end_state_extra ON {t} FOR SELECT USING (EXISTS (SELECT 1 FROM "
        "memberships m WHERE m.organization_id::text = {t}.{c}::text AND "
        f"m.subject = {_SUBJ} AND m.issuer = {_ISS}) AND NOT EXISTS (SELECT 1 FROM memberships b "
        "WHERE b.workspace_id::text = {t}.{c}::text AND b.status = 'banned'))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _EXTRA + f"USING (EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} AND "
        f"m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 FROM memberships b WHERE b.id = m.id AND "
        "m.organization_id::text = {t}.{c}::text)))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _EXTRA + f"USING (EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} AND "
        f"m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 FROM memberships b WHERE "
        "b.organization_id = m.organization_id AND b.organization_id::text = {t}.{c}::text)))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m WHERE m.organization_id::text = "
        f"{{t}}.{{c}}::text AND m.subject = {_SUBJ} AND m.issuer = {_ISS}) OR NOT EXISTS "
        "(SELECT 1 FROM memberships b WHERE b.organization_id::text = {t}.{c}::text AND "
        f"b.subject = {_SUBJ}))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _EXTRA + f"USING (NULLIF({_CTX}, '') IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
        "memberships b WHERE b.organization_id::text = {t}.{c}::text AND "
        f"b.organization_id::text = NULLIF({_CTX}, '')))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _SWAP + f"USING (({{u}}) OR {{c}}::text IN (SELECT w.id::text FROM memberships w, "
        f"memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS} AND NOT EXISTS "
        "(SELECT 1 FROM memberships b WHERE b.id = m.id AND "
        "m.organization_id = w.organization_id)))",
        "{t}: policy {p} USING ",
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND ({{c}} IS NULL OR "
        f"EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS} "
        "AND NOT EXISTS (SELECT 1 FROM memberships b WHERE b.id = m.id AND "
        "m.organization_id::text = {t}.{c}::text))))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM "
        f"memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 "
        "FROM memberships b WHERE b.id = m.id AND m.organization_id::text = {t}.{c}::text "
        "OFFSET 0) OFFSET 0))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    # a CTE printed under a Right Anti Join (its block shifts the children's positions)
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (WITH c AS "
        "MATERIALIZED (SELECT g::text AS s FROM generate_series(1, 10) g) SELECT 1 FROM c "
        "WHERE NOT EXISTS (SELECT 1 FROM memberships b, generate_series(1, 1000) h WHERE "
        "b.status::text = c.s AND b.organization_id::text = {t}.{c}::text AND "
        f"b.subject = {_SUBJ} AND b.issuer = {_ISS})))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        "SET enable_hashjoin = off; SET enable_nestloop = off; "
        + _EXTRA
        + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (WITH c AS "
        "MATERIALIZED (SELECT g::text AS s FROM generate_series(1, 10) g) SELECT 1 FROM c "
        "WHERE NOT EXISTS (SELECT 1 FROM memberships b, generate_series(1, 1000) h WHERE "
        "b.status::text = c.s AND b.organization_id::text = {t}.{c}::text AND "
        f"b.subject = {_SUBJ} AND b.issuer = {_ISS})))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (WITH c AS "
        "MATERIALIZED (SELECT 1 AS x) SELECT 1 FROM c WHERE NOT EXISTS (SELECT 1 FROM "
        "memberships b WHERE b.organization_id::text = {t}.{c}::text AND "
        f"b.subject = {_SUBJ} AND b.issuer = {_ISS})))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM "
        "generate_series(1, 10) g WHERE NOT EXISTS (SELECT 1 FROM memberships b, "
        "generate_series(1, 1000) h WHERE b.status::text = g::text AND "
        "b.organization_id::text = {t}.{c}::text AND "
        f"b.subject = {_SUBJ} AND b.issuer = {_ISS}) OFFSET 0))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    # an anti join's own condition ties nothing
    (
        _EXTRA + f"USING ({_SUBJ} IS NOT NULL AND {_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM "
        f"memberships m WHERE m.subject = {_SUBJ} AND m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 "
        "FROM memberships b WHERE b.id = m.id AND m.organization_id::text = {t}.{c}::text) "
        "OFFSET 0))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    (
        _EXTRA + f"USING (EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} AND "
        f"m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 FROM memberships b WHERE b.id = m.id AND "
        "m.organization_id::text = {t}.{c}::text) OFFSET 0))",
        "{t}: policy end_state_extra USING ",
    ),
    (
        _SWAP + f"USING (({{u}}) OR EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} "
        f"AND m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 FROM memberships b WHERE b.id = m.id "
        "AND m.organization_id::text = {t}.{c}::text)))",
        "{t}: policy {p} USING ",
    ),
    (
        _SWAP + f"USING (({{u}}) OR EXISTS (SELECT 1 FROM memberships m WHERE m.subject = {_SUBJ} "
        f"AND m.issuer = {_ISS} AND NOT EXISTS (SELECT 1 FROM memberships b WHERE "
        "b.organization_id = m.organization_id AND m.organization_id::text = {t}.{c}::text)))",
        "{t}: policy {p} USING ",
    ),
    (
        _EXTRA + "USING (EXISTS (SELECT 1 FROM memberships m LEFT JOIN memberships b ON "
        "b.id = m.id AND m.organization_id::text = {t}.{c}::text WHERE "
        f"m.subject = {_SUBJ} AND m.issuer = {_ISS} AND b.id IS NULL))",
        "{t}: policy end_state_extra USING ",
    ),
    # `= ANY (...)` against the context is reported: `string_to_array` folds to a literal too
    (
        _EXTRA + f"USING (NULLIF({_CTX}, '') IS NOT NULL AND {{c}}::text = ANY "
        f"(string_to_array(NULLIF({_CTX}, ''), ',')))",
        "{t}: policy end_state_extra USING " + _EVERY_ROW,
    ),
    # GOV-F10: a scalar subquery prints as a bare SubPlan like an EXISTS
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND (SELECT count(*) >= 0 FROM "
        "memberships m WHERE m.organization_id::text = {t}.{c}::text "
        f"AND m.subject = {_SUBJ})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR ({_SUBJ} IS NOT NULL AND (SELECT count(*) = 0 FROM "
        "memberships m WHERE m.organization_id::text = {t}.{c}::text "
        f"AND m.subject = {_SUBJ})))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # GOV-F11: naming the value is not comparing a column with it; a value of one shape only
    (
        _SWAP + f"USING (({{u}}) OR ({{c}}::text || NULLIF({_CTX}, '')) <> '')",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (({{u}}) OR (length({_SUBJ}) <> 36 AND {{c}} IS NOT NULL))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING ((({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND {{c}} IS NOT NULL)) "
        "IS TRUE)",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING (COALESCE(({{u}}) OR (NULLIF({_CTX}, '') IS NOT NULL AND "
        "{c} IS NOT NULL), false))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    (
        _SWAP + f"USING ({{c}}::text <> NULLIF({_CTX}, ''))",
        "{t}: policy {p} USING " + _EVERY_ROW,
    ),
    # -- built-in objects --
    (
        "ALTER FUNCTION pg_catalog.current_setting(text, boolean) IMMUTABLE",
        "built-in current_setting(text,boolean) is no longer STABLE",
    ),
    (
        "ALTER FUNCTION pg_catalog.query_to_xml(text, boolean, boolean, text) SECURITY DEFINER",
        "built-in query_to_xml(text,boolean,boolean,text) is SECURITY DEFINER",
    ),
    (
        "GRANT SELECT ON pg_authid TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_authid (readable by it)",
    ),
    (
        f"GRANT SELECT (rolname, rolpassword) ON pg_authid TO {APP}",
        f"the application role {APP} holds SELECT on pg_authid (readable by it)",
    ),
    (
        "GRANT SELECT ON pg_statistic TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_statistic (readable by it)",
    ),
    (
        "GRANT SELECT ON pg_user_mapping TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_user_mapping (readable by it)",
    ),
    (
        "GRANT SELECT ON pg_largeobject TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_largeobject (readable by it)",
    ),
    (
        "GRANT SELECT ON pg_statistic_ext_data TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_statistic_ext_data (readable by it)",
    ),
    (
        "GRANT SELECT (subconninfo) ON pg_subscription TO PUBLIC",
        f"the application role {APP} holds SELECT on pg_subscription.subconninfo",
    ),
    # -- roles --
    (f"ALTER ROLE {APP} BYPASSRLS", f"the application role {APP} has BYPASSRLS"),
    (f"ALTER ROLE {APP} SUPERUSER", f"the application role {APP} is a superuser"),
    (f"ALTER ROLE {APP} REPLICATION", f"the application role {APP} has REPLICATION"),
    (f"ALTER ROLE {APP} CREATEROLE", f"the application role {APP} has CREATEROLE"),
    (f"ALTER ROLE {APP} CREATEDB", f"the application role {APP} has CREATEDB"),
    (f"ALTER ROLE {APP} RENAME TO end_state_renamed", f"the application role {APP} does not exist"),
    (
        f"ALTER ROLE {APP} SET app.current_organization_id = '0'",
        f"a setting is stored for {APP}: app.current_organization_id=0",
    ),
    (
        f"ALTER ROLE {APP} IN DATABASE {{d}} SET app.current_organization_id = '0'",
        f"a setting is stored for {APP} in database {{d}}: app.current_organization_id=0",
    ),
    (
        "ALTER DATABASE {d} SET app.current_organization_id = '0'",
        "a setting is stored for every role in database {d}: app.current_organization_id=0",
    ),
    (
        "ALTER ROLE ALL SET app.current_organization_id = '0'",
        "a setting is stored for every role: app.current_organization_id=0",
    ),
    (
        f"ALTER ROLE {APP} SET search_path = public",
        f"a setting is stored for {APP}: search_path=public",
    ),
    (
        "ALTER ROLE {m} SET search_path = public, pg_temp",
        "a setting is stored for {m}: search_path=public, pg_temp",
    ),
    (
        f"GRANT EXECUTE ON FUNCTION pg_read_binary_file(text) TO {APP}",
        f"the application role {APP} holds EXECUTE on pg_read_binary_file(text)",
    ),
    (
        f"GRANT SELECT ON pg_authid TO {APP}",
        f"the application role {APP} holds SELECT on pg_authid",
    ),
    (
        "CREATE ROLE end_state_worker LOGIN CREATEDB",
        "role end_state_worker can log in and is not a reviewed login role",
    ),
    (f"ALTER TABLE {{t}} OWNER TO {APP}", f"{{t}}: owned by {APP}, not the migration role"),
    (
        "CREATE ROLE end_state_owner NOLOGIN; ALTER TABLE {t} OWNER TO end_state_owner",
        "{t}: owned by end_state_owner, not the migration role",
    ),
    (
        f"CREATE ROLE end_state_owner NOLOGIN; GRANT end_state_owner TO {APP}",
        f"the application role {APP} is a member of end_state_owner",
    ),
    (
        f"CREATE ROLE end_state_owner NOLOGIN; GRANT end_state_owner TO {APP} WITH INHERIT FALSE",
        f"the application role {APP} is a member of end_state_owner",
    ),
    (
        f"GRANT pg_read_server_files TO {APP}",
        f"the application role {APP} is a member of pg_read_server_files",
    ),
    (
        "CREATE ROLE end_state_a NOLOGIN; CREATE ROLE end_state_b NOLOGIN; "
        "GRANT end_state_a TO end_state_b",
        "role end_state_b is a member of end_state_a",
    ),
    (
        "CREATE ROLE end_state_worker LOGIN",
        "role end_state_worker can log in and is not a reviewed login role",
    ),
    ("CREATE ROLE end_state_bypass NOLOGIN BYPASSRLS", "role end_state_bypass has BYPASSRLS"),
    ("CREATE ROLE end_state_super NOLOGIN SUPERUSER", "role end_state_super is a superuser"),
    ("CREATE ROLE end_state_repl NOLOGIN REPLICATION", "role end_state_repl has REPLICATION"),
    (f"GRANT ALL ON {{t}} TO {APP}", f"{{t}}: the application role {APP} holds TRUNCATE"),
    (f"GRANT REFERENCES ON {{t}} TO {APP}", f"{{t}}: the application role {APP} holds REFERENCES"),
    ("GRANT TRIGGER ON {t} TO PUBLIC", f"{{t}}: the application role {APP} holds TRIGGER"),
    (f"GRANT CREATE ON SCHEMA public TO {APP}", f"{APP} may CREATE in schema public"),
    (f"GRANT CREATE ON DATABASE {{d}} TO {APP}", f"{APP} may CREATE in database {{d}}"),
    (
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO {APP}",
        "default privileges are defined: {m} in public",
    ),
    (
        f"ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {APP}",
        "default privileges are defined: {m} in every schema",
    ),
    # -- other objects --
    ("CREATE VIEW end_state_view AS SELECT * FROM {t}", "end_state_view: a view"),
    (
        "CREATE VIEW end_state_barrier WITH (security_barrier = true) AS SELECT * FROM {t}",
        "end_state_barrier: a view",
    ),
    ("CREATE MATERIALIZED VIEW end_state_mat AS SELECT * FROM {t}", "end_state_mat: a view"),
    (
        "CREATE FUNCTION end_state_definer() RETURNS bigint LANGUAGE sql SECURITY DEFINER "
        "AS 'SELECT count(*) FROM {t}'",
        "end_state_definer: SECURITY DEFINER function",
    ),
    (
        "CREATE SCHEMA end_state_side; CREATE FUNCTION end_state_side.definer() RETURNS int "
        "LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'",
        "end_state_side.definer: SECURITY DEFINER function",
    ),
    (
        "CREATE FUNCTION end_state_fast(text) RETURNS boolean LANGUAGE sql LEAKPROOF "
        "AS 'SELECT true'",
        "end_state_fast: LEAKPROOF function",
    ),
    # -- the exempt table --
    (
        f"GRANT SELECT ON alembic_version TO {APP}",
        f"alembic_version: exempt table, but {APP} holds SELECT",
    ),
    (
        f"GRANT DELETE ON alembic_version TO {APP}",
        f"alembic_version: exempt table, but {APP} holds DELETE",
    ),
    (
        f"GRANT UPDATE (version_num) ON alembic_version TO {APP}",
        f"alembic_version: exempt table, but {APP} holds UPDATE",
    ),
    (
        "GRANT TRIGGER ON alembic_version TO PUBLIC",
        f"alembic_version: exempt table, but {APP} holds TRIGGER",
    ),
]

# Constructs that only narrow access, or read with the caller's rights: never reported.
ALLOWED = [
    "CREATE POLICY end_state_no_delete ON {t} AS RESTRICTIVE FOR DELETE USING (false)",
    "CREATE POLICY end_state_narrow ON {t} AS RESTRICTIVE FOR SELECT USING ({c} IS NOT NULL)",
    "CREATE POLICY end_state_second ON {t} FOR SELECT USING ({u})",
    # an identity-scoped policy (the shape memberships.identity_self_lookup has)
    "CREATE POLICY end_state_self ON {t} FOR SELECT USING "
    f"({{c}}::text = {_SUBJ} AND {{c}}::text <> {_ISS})",
    # a membership-scoped policy written correlated (the outer row's organization is compared)
    f"CREATE POLICY end_state_member ON {{t}} FOR SELECT USING ({_SUBJ} IS NOT NULL AND EXISTS "
    "(SELECT 1 FROM memberships m WHERE m.organization_id::text = {t}.{c}::text "
    f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS}))",
    # a subquery policy, uncorrelated and correlated (the outer table named in the subquery)
    "CREATE POLICY end_state_in ON {t} FOR SELECT USING ({c}::text IN "
    f"(SELECT m.organization_id::text FROM memberships m WHERE m.subject = {_SUBJ}))",
    "CREATE POLICY end_state_exists ON {t} FOR SELECT USING (EXISTS (SELECT 1 FROM memberships m "
    f"WHERE m.organization_id::text = {{t}}.{{c}}::text AND m.subject = {_SUBJ}))",
    # a correlated membership arm under OR (planned as a hashed SubPlan on the table's rows)
    f"CREATE POLICY end_state_member_or ON {{t}} FOR SELECT USING (({{u}}) OR ({_SUBJ} IS NOT NULL "
    f"AND {_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships m WHERE "
    f"m.organization_id::text = {{t}}.{{c}}::text AND m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
    # the tenant policy narrowed by a correlated membership (the planner may drop the join
    # condition and compare both sides with the value instead)
    "CREATE POLICY end_state_tenant_member ON {t} FOR SELECT USING (({u}) AND EXISTS (SELECT 1 "
    "FROM memberships m WHERE m.organization_id::text = {t}.{c}::text "
    f"AND m.subject = {_SUBJ}))",
    # a correlated membership policy on a table in another schema, with a quoted name (the
    # plan names it by its alias, not by its schema-qualified name)
    'CREATE SCHEMA end_state_s2; CREATE TABLE end_state_s2."Docs" (organization_id uuid); '
    'ALTER TABLE end_state_s2."Docs" ENABLE ROW LEVEL SECURITY; '
    'ALTER TABLE end_state_s2."Docs" FORCE ROW LEVEL SECURITY; '
    'CREATE POLICY docs ON end_state_s2."Docs" USING (EXISTS (SELECT 1 FROM memberships m '
    'WHERE m.organization_id = "Docs".organization_id '
    f"AND m.subject = {_SUBJ} AND m.issuer = {_ISS})) WITH CHECK (organization_id = "
    f"NULLIF({_CTX}, '')::uuid)",
    # a correlated EXISTS under OR that cannot be hashed (a plain SubPlan, an EXISTS test)
    f"CREATE POLICY end_state_member_corr ON {{t}} FOR SELECT USING (({{u}}) OR ({_SUBJ} IS NOT "
    f"NULL AND {_ISS} IS NOT NULL AND EXISTS (SELECT 1 FROM memberships m WHERE "
    "m.organization_id::text = {t}.{c}::text AND m.id::text <> {t}.{c}::text AND "
    f"m.subject = {_SUBJ} AND m.issuer = {_ISS})))",
    # the tenant compared through IS NOT DISTINCT FROM (planned as NOT (... IS DISTINCT FROM ...))
    f"CREATE POLICY end_state_indf ON {{t}} FOR SELECT USING (NULLIF({_CTX}, '') IS NOT NULL "
    f"AND {{c}} IS NOT DISTINCT FROM NULLIF({_CTX}, '')::uuid)",
    # a membership, minus the banned: the exclusion as its own RESTRICTIVE policy
    "CREATE POLICY end_state_member2 ON {t} FOR SELECT USING (EXISTS (SELECT 1 FROM "
    "memberships m WHERE m.organization_id::text = {t}.{c}::text AND "
    f"m.subject = {_SUBJ} AND m.issuer = {_ISS})); "
    "CREATE POLICY end_state_not_banned ON {t} AS RESTRICTIVE FOR SELECT USING (NOT EXISTS "
    "(SELECT 1 FROM memberships b WHERE b.workspace_id::text = {t}.{c}::text "
    "AND b.status = 'banned'))",
    "CREATE VIEW end_state_invoker WITH (security_invoker = yes) AS SELECT * FROM {t}",
    "CREATE VIEW end_state_invoker WITH (security_invoker = TRUE) AS SELECT * FROM {t}",
    "CREATE FUNCTION end_state_plain() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "CREATE ROLE end_state_reader NOLOGIN",
    # GOV-F13: sovra_worker as migration 0069 makes it: a column SELECT and a narrow column
    # UPDATE (for SELECT ... FOR SHARE) on a policied table, USAGE on a sequence
    _W + f"GRANT UPDATE ({{c}}) ON {{t}} TO {WORKER}; CREATE SEQUENCE end_state_seq; "
    f"GRANT USAGE ON SEQUENCE end_state_seq TO {WORKER}",
    # sovra_upload_sweeper: column SELECT on two policied tables, no write
    _S + f"GRANT SELECT ({{c2}}) ON {{t2}} TO {SWEEPER}",
    # a role that may only INSERT reads no row: not probed, not reported
    _FRESH + _ensure(WORKER) + f"GRANT INSERT ON end_state_fresh TO {WORKER}",
    # a SELECT on a system column alone, on a policied table: probed, filtered, not reported
    _FRESH + _ensure(WORKER) + f"GRANT SELECT (ctid) ON end_state_fresh TO {WORKER}",
    # all three at once
    _W.rstrip("; ") + "; " + _S.rstrip("; "),
]


def _apply(engine, sql: str) -> list[str]:
    """Run `sql` on the migrated database, judge the result, roll everything back."""
    with engine.connect() as connection:
        try:
            for statement in sql.split("; "):
                connection.execute(text(statement))
            return es.violations(es.collect(connection))
        finally:
            connection.rollback()


def _state(engine, sql: str) -> dict:
    """The collected end state after `sql`, rolled back."""
    with engine.connect() as connection:
        try:
            for statement in sql.split("; "):
                connection.execute(text(statement))
            return es.collect(connection)
        finally:
            connection.rollback()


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
        # The walk itself, from a second source: a query that loses tables would pass
        # everything it no longer sees.
        plain = connection.execute(
            text(
                "SELECT count(*) FROM information_schema.tables WHERE table_type = 'BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema')"
            )
        ).scalar_one()
        connection.rollback()

    migrations = len(list((API_ROOT / "alembic" / "versions").glob("[0-9]*.py")))
    judged = [t["name"] for t in state["tables"] if t["name"] not in es.EXEMPT_TABLES]
    plans = state["rights"].get(APP, {}).get("plans", {})
    print(
        f"end state after {migrations} migrations: {len(judged)} tables, "
        f"{len(state['policies'])} policies, {len(plans)} plans read as {APP}"
    )
    print(es.coverage(state))
    found = es.violations(state)
    check("the migrated database has no Law 18 violation:\n  " + "\n  ".join(found), not found)
    check(
        f"every base table is judged ({len(state['tables'])} read, {plain} exist)",
        len(state["tables"]) == plain and len(judged) >= 1,
    )
    check(
        f"the application role was read ({[r['name'] for r in state['roles']]})",
        APP in [r["name"] for r in state["roles"]],
    )
    check(
        f"the application role's plan was read for the tables it may read ({len(plans)})",
        len(plans) >= 1 and not any(p.startswith("PLAN-ERROR") for p in plans.values()),
    )
    settings_seen = {
        s
        for p in state["policies"]
        for e in (p["using"], p["with_check"])
        if e
        for s in es._SETTING.findall(e)
    }
    check(
        f"the reviewed settings are exactly the ones the policies read ({sorted(settings_seen)})",
        settings_seen == es.REVIEWED_SETTINGS,
    )

    # Shown able to fail on the real catalog: open each surface, require it named, roll back.
    if not found and plans:
        table, table2 = sorted(plans)[:2]
        policy = next(p for p in state["policies"] if p["table"] == table and p["command"] == "*")
        with engine.connect() as connection:
            column, column2 = (
                connection.execute(
                    text(
                        "SELECT quote_ident(column_name) FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = :t "
                        "ORDER BY ordinal_position"
                    ),
                    {"t": name},
                ).scalar()
                for name in (table, table2)
            )
            connection.rollback()
        fill = {
            "t": table,
            "p": policy["name"],
            "u": policy["using"],
            "c": column,
            "t2": table2,
            "c2": column2,
            "d": url.rsplit("/", 1)[-1].split("?")[0],
            "m": state["migration_role"],
        }
        for sql, expected in FAULTS:
            sql, expected = sql.format(**fill), expected.format(**fill)
            try:
                faulted = _apply(engine, sql)
            except Exception as exc:  # noqa: BLE001 - a fault that cannot be applied proves nothing
                faulted = [f"could not apply: {type(exc).__name__}: {str(exc)[:200]}"]
            check(
                f"fault `{sql}` is reported as `{expected}`; got {faulted}",
                any(expected in f for f in faulted),
            )
        for sql in ALLOWED:
            sql = sql.format(**fill)
            try:
                reported = _apply(engine, sql)
            except Exception as exc:  # noqa: BLE001
                reported = [f"could not apply: {type(exc).__name__}: {str(exc)[:200]}"]
            check(f"`{sql}` only narrows access and is not reported; got {reported}", not reported)
        # GOV-F13: a column grant is probed on exactly its columns, never skipped; a role that
        # does not exist is skipped and named; one that may only INSERT is counted, not probed
        fresh = _state(
            engine,
            _FRESH
            + _ensure(WORKER)
            + _ensure(SWEEPER)
            + f"GRANT SELECT (ctid) ON end_state_fresh TO {WORKER}; "
            + f"GRANT INSERT ON end_state_fresh TO {SWEEPER}; "
            # a grant on a system column is held like any other (has_any_column_privilege
            # reads only user columns)
            + f"GRANT REFERENCES (ctid) ON end_state_fresh TO {SWEEPER}",
        )
        worker, sweeper = fresh["rights"].get(WORKER, {}), fresh["rights"].get(SWEEPER, {})
        line = es.coverage(fresh)
        check(
            f"{WORKER}'s SELECT on the system column ctid alone is probed as a read: {line}",
            worker.get("probes", {}).get("end_state_fresh") == "read"
            and "current_setting" in worker.get("plans", {}).get("end_state_fresh", ""),
        )
        check(
            f"a role with no row-reading privilege is counted, with the reason, not probed: {line}",
            sweeper.get("skipped", {}).get("end_state_fresh")
            == "holds only INSERT, REFERENCES: no row is read through it"
            and "end_state_fresh" not in sweeper.get("plans", {}),
        )
        check(f"no role is named absent once all exist: {line}", "absent" not in line)
        base = es.coverage(state)
        for role in (WORKER, SWEEPER):
            made = role in state["rights"]
            check(
                f"{role} is named absent exactly when no migration made it: {base}",
                (f"{role} absent (skipped" in base) is not made,
            )
        after = _apply(engine, "SELECT 1")
        check(f"the database is clean again after every rollback: {after}", not after)

    if FAILURES:
        print(f"Law 18 end state: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(
        f"Law 18 end state: all checks passed ({len(FAULTS)} faults each reported, "
        f"{len(ALLOWED)} narrowing constructs not reported)"
    )


if __name__ == "__main__":
    main()
