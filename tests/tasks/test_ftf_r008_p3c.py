#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-R008-P3c -- the workers' and the upload sweeper's own restricted database roles (migration
0069), so no process but the API holds the API's grants. What this proof pins, with no database:

P3C1 packages/security/worker_role_grants.py: `migration_grant_findings` over every migration is
     empty -- 0069 grants each role exactly ROLE_GRANTS, as literal statements, and no other
     migration names either role. Each fault is RED: a LATER migration granting sovra_worker a new
     table; an extra or a missing grant in 0069; a table-level SELECT where only columns are
     declared; a grant in a formatted string; a role created without NOBYPASSRLS or with INHERIT;
     an ALTER ROLE in a migration; a GRANT of one role to the other.
P3C2 `grant_findings` judges catalog rows both ways (undeclared and missing) and ignores other
     roles; the declaration gives the upload sweeper column SELECTs only, no write, and the worker
     nothing on the API-only tables.
P3C3 0069 chains on 0068 in a single-head chain (a later migration may follow it); upgrade() and
     downgrade() run against a recording stand-in for alembic's op: the roles and exactly
     ROLE_GRANTS; the downgrade refuses while a restricted role has a session, otherwise revokes
     every privilege (no DROP OWNED, which the CREATEROLE owner may not run) and drops both.
P3C3b infra/internal/factory/upload_sweeper.sh, run with a stand-in sweep that fails: the loop stops
     with the sweep's own code at once (a swallowed failure, `|| true`, keeps looping: RED).

CI selection: this proof names apps.api.alembic.versions and packages.security.worker_role_grants,
so any pull request that adds or changes a migration runs it and its --live job (a later migration
granting either role is RED on that pull request, not on the nightly run).
P3C4 Wiring: every worker process in both placements connects as sovra_worker and the upload
     sweeper as sovra_upload_sweeper, each with its own secret only, and the API stays sovra_app
     (S09 in the compact static check, R14/R15 in the chart's; their P3c faults are RED there);
     ci.yml runs this proof, and its --live form in its own job.

With --live (a PostgreSQL superuser named by libpq's own PGHOST/PGPORT/PGUSER/PGPASSWORD; a scratch
database is created and
dropped): `alembic upgrade head`, then
P3C5 both roles: LOGIN, no SUPERUSER, BYPASSRLS, CREATEROLE, CREATEDB or REPLICATION, NOINHERIT, a
     member of no role and no role a member of them; no CREATE on any schema or on the database.
P3C6 the catalog's grants to both roles equal ROLE_GRANTS (an extra GRANT made here is RED).
P3C7 as sovra_worker: SELECT and INSERT on each of the API-only tables is refused; under one
     organisation's context it sees that organisation's project and never another's.
P3C8 as sovra_upload_sweeper: the dating columns read, every other column of the upload table is
     refused, every other table is refused, nothing is writable, and another organisation's upload
     is invisible; the upload sweeper's own expiry lookup (apps/api/app/datasets/upload_sweeper.py)
     run as this role dates its organisation's upload and not another's.
P3C9 the Law 18 end-state judge (tests/security/rls_end_state.py, unchanged) run with its probe role
     set to sovra_worker: its only findings are the two restricted roles' logins, which the judge
     does not yet review (GOV-F13 adds them); nothing else.
P3C10 `alembic downgrade` of 0069 is refused while a sovra_worker session is open, then drops both
     roles once it closes; `upgrade head` makes them again.
"""

from __future__ import annotations

import ast
import os
import secrets
import subprocess
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "apps" / "api"
for p in (str(ROOT), str(API)):
    if p not in sys.path:
        sys.path.insert(0, p)

from packages.security import worker_role_grants as wrg  # noqa: E402

VERSIONS = API / "alembic" / "versions"
MIGRATION = VERSIONS / wrg.OWNING_MIGRATION
RESULTS: list[tuple[str, str, bool]] = []
MUTANT = os.environ.get("MUTATION_GATE_MUTANT") == "1"
API_ONLY_TABLES = (
    "organizations",
    "workspaces",
    "memberships",
    "target_application_connections",
    "target_source_snapshots",
    "component_bindings",
    "component_sync_outbox",
    "discovered_agent_candidates",
    "agent_manifests",
    "manifest_evidence",
    "organization_gateway_policies",
    "organization_gateway_route_changes",
    "model_catalog_mapping_changes",
    "dataset_split_manifest_requests",
    "dataset_mapping_requests",
    "argilla_workspace_members",
    "argilla_reviewer_identities",
    "argilla_review_scopes",
    "model_role_assignments",
    "review_queues",
    "review_items",
    "review_responses",
    "review_exports",
    "review_export_approvals",
    "serving_deployments",
    "gateway_alias_bindings",
)
UPLOAD_DATING = ("id", "organization_id", "expires_at")
# The --live migration owner: a CREATEROLE login role, as factory_migrate is in the placements.
MIGRATION_OWNER = "p3c_migrate"


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append((cid, what, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")
    if MUTANT and not ok:
        sys.exit(1)


def sources() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(VERSIONS.glob("[0-9]*.py"))}


def mutated(old: str, new: str, name: str = wrg.OWNING_MIGRATION) -> dict[str, str]:
    texts = sources()
    assert texts[name].count(old) == 1, (name, old)
    texts[name] = texts[name].replace(old, new)
    return texts


def static_checks() -> None:
    real = wrg.migration_grant_findings(sources())
    check("P3C1", f"every migration judged clean against ROLE_GRANTS ({real})", real == [])
    later = sources()
    later["0070_later.py"] = (
        '"""a later table"""\n'
        'def upgrade():\n    op.execute("GRANT SELECT ON new_table TO sovra_worker")\n'
    )
    pieces = sources()
    pieces["0070_pieces.py"] = (
        '"""a later table"""\n'
        'def upgrade():\n    op.execute("GRANT SELECT ON memberships TO sovra_" "worker")\n'
    )
    faults: list[tuple[str, dict[str, str]]] = [
        ("a later migration grants sovra_worker a new table", later),
        ("a later migration spells the role in concatenated pieces", pieces),
        (
            "DROP OWNED in 0069's downgrade",
            mutated(
                '    "DROP ROLE sovra_worker",\n',
                '    "DROP OWNED BY sovra_worker",\n    "DROP ROLE sovra_worker",\n',
            ),
        ),
        (
            "an extra grant in 0069 (DELETE on audit_events)",
            mutated(
                '    "GRANT INSERT ON audit_events TO sovra_worker",\n',
                '    "GRANT INSERT ON audit_events TO sovra_worker",\n    "GRANT DELETE ON audit_events TO sovra_worker",\n',
            ),
        ),
        (
            "a missing grant in 0069 (training_run_metrics INSERT)",
            mutated('    "GRANT INSERT ON training_run_metrics TO sovra_worker",\n', ""),
        ),
        (
            "a table-level SELECT on uploads for the sweeper",
            mutated(
                '"GRANT SELECT (expires_at, id, organization_id) ON dataset_upload_sessions TO "',
                '"GRANT SELECT ON dataset_upload_sessions TO "',
            ),
        ),
        (
            "a grant in a formatted string",
            mutated(
                "def upgrade() -> None:\n",
                'ROLE = "x"\n\n\ndef upgrade() -> None:\n    op.execute(f"GRANT SELECT ON memberships TO sovra_worker{ROLE}")\n',
            ),
        ),
        (
            "the worker role created with BYPASSRLS",
            mutated(
                '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "',
                '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE "',
            ),
        ),
        (
            "the worker role created with INHERIT",
            mutated(
                '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "\n        "NOREPLICATION NOINHERIT"',
                '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "\n        "NOREPLICATION INHERIT"',
            ),
        ),
        (
            "an ALTER ROLE in a migration",
            mutated(
                "DROP_ROLES = (\n",
                'ALTERED = ("ALTER ROLE sovra_worker BYPASSRLS",)\nDROP_ROLES = (\n',
            ),
        ),
        (
            "one restricted role granted to the other",
            mutated(
                "DROP_ROLES = (\n",
                'MEMBER = ("GRANT sovra_worker TO sovra_upload_sweeper",)\nDROP_ROLES = (\n',
            ),
        ),
        (
            "0069 renamed (the owning migration missing)",
            {
                ("0069_renamed.py" if k == wrg.OWNING_MIGRATION else k): v
                for k, v in sources().items()
            },
        ),
    ]
    for label, texts in faults:
        found = wrg.migration_grant_findings(texts)
        check("P3C1", f"fault '{label}' -> RED ({found[:1]})", bool(found))

    # P3C1: the statement reader itself -- what it reads exactly, and what it refuses to read.
    W = wrg.WORKER_ROLE
    parsed_cases: list[tuple[str, list[wrg.GrantRow] | None]] = [
        (f"GRANT USAGE ON SCHEMA public TO {W}", []),
        (f"GRANT CREATE ON SCHEMA public TO {W}", None),
        (f"GRANT USAGE ON SCHEMA other TO {W}", None),
        (f"GRANT USAGE ON SCHEMA PUBLIC TO {W}", None),
        (f"GRANT SELECT (a , b) ON t TO {W}", [(W, "t", "SELECT", "a"), (W, "t", "SELECT", "b")]),
        (f"GRANT SELECT, INSERT ON t TO {W}", [(W, "t", "SELECT", None), (W, "t", "INSERT", None)]),
        (f"GRANT USAGE ON SEQUENCE s TO {W}", [(W, "sequence:s", "USAGE", None)]),
        (f"GRANT SELECT ON MEMBERSHIPS TO {W}", [(W, "MEMBERSHIPS", "SELECT", None)]),
        (f"GRANT SELECT (1a) ON t TO {W}", None),
        (f"GRANT junk SELECT ON t TO {W}", None),
        (f"GRANT SELECT junk ON t TO {W}", None),
        (f"GRANT , ON t TO {W}", None),
        ("GRANT SELECT ON t TO sovra_app", None),
    ]
    for statement, want in parsed_cases:
        got = wrg.parse_grant(statement)
        check("P3C1", f"parse_grant({statement!r}) -> {want} ({got})", got == want)
    texts = sources()
    renamed = {
        ("0069_WORKER_ROLES.py" if k == wrg.OWNING_MIGRATION else k): v for k, v in texts.items()
    }
    found = wrg.migration_grant_findings(renamed)
    check(
        "P3C1",
        f"the owning migration is named exactly: an upper-case copy is another migration ({found[:2]})",
        "0069_WORKER_ROLES.py names a restricted role (0069_worker_roles.py alone may)" in found
        and "0069_worker_roles.py is missing" in found,
    )
    probes: list[tuple[str, str, Callable[[list[str]], bool]]] = [
        (
            "a first statement that is no docstring (an import) is read, not skipped",
            'import os\n"""prose"""\nX = "GRANT SELECT ON memberships TO sovra_worker"\n',
            lambda f: "sovra_worker holds an undeclared SELECT on memberships" in f,
        ),
        (
            "a call as first statement is read too",
            'op.execute("GRANT SELECT ON memberships TO sovra_worker")\n',
            lambda f: "sovra_worker holds an undeclared SELECT on memberships" in f,
        ),
        (
            "a role constant inside a formatted string",
            'X = f"GRANT SELECT ON t TO {WORKER_ROLE}"\n',
            lambda f: any("a formatted string names a restricted role" in x for x in f),
        ),
        (
            "a role name inside a formatted string",
            'Y = 1\nX = f"GRANT SELECT ON t TO sovra_worker{Y}"\n',
            lambda f: any("a formatted string names a restricted role" in x for x in f),
        ),
    ]
    for label, prefix, judge in probes:
        mixed = dict(texts)
        mixed[wrg.OWNING_MIGRATION] = prefix + texts[wrg.OWNING_MIGRATION]
        try:
            found = wrg.migration_grant_findings(mixed)
            ok = judge(found)
        except Exception as e:  # a reader that crashes is no reader
            found, ok = [f"{type(e).__name__}: {e}"], False
        check("P3C1", f"{label} ({found[:1]})", ok)

    # P3C2: the row judge, both ways, other roles ignored.
    rows = [
        (role, obj, priv, col)
        for role, grants in wrg.ROLE_GRANTS.items()
        for obj, priv, col in grants
    ]
    check("P3C2", "the declaration judges itself clean", wrg.grant_findings(rows) == [])
    check(
        "P3C2",
        "a role name is exact (SOVRA_WORKER is another role, not judged)",
        wrg.grant_findings([*rows, ("SOVRA_WORKER", "memberships", "SELECT", None)]) == [],
    )
    both = wrg.grant_findings(
        [*rows, (wrg.WORKER_ROLE, "x", "SELECT", None), (wrg.WORKER_ROLE, "x", "SELECT", "a")]
    )
    check(
        "P3C2",
        f"a table-level and a column-level grant on one table are both reported, in order ({both})",
        both
        == [
            "sovra_worker holds an undeclared SELECT on x",
            "sovra_worker holds an undeclared SELECT on x(a)",
        ],
    )
    check(
        "P3C2",
        "another role's grants are not judged",
        wrg.grant_findings([*rows, ("sovra_app", "memberships", "SELECT", None)]) == [],
    )
    extra = wrg.grant_findings([*rows, (wrg.WORKER_ROLE, "memberships", "SELECT", None)])
    check(
        "P3C2",
        f"an undeclared worker grant -> RED ({extra})",
        extra == ["sovra_worker holds an undeclared SELECT on memberships"],
    )
    missing = wrg.grant_findings([r for r in rows if r[1] != "training_run_metrics"])
    check("P3C2", f"a missing grant -> RED ({missing[:1]})", len(missing) == 2)
    sweeper = wrg.ROLE_GRANTS[wrg.UPLOAD_SWEEPER_ROLE]
    check(
        "P3C2",
        "the upload sweeper holds column SELECTs only, on the two dating tables",
        all(priv == "SELECT" and col for _o, priv, col in sweeper)
        and {o for o, _p, _c in sweeper} == {"dataset_upload_sessions", "dataset_source_ingestions"}
        and {c for o, _p, c in sweeper if o == "dataset_upload_sessions"} == set(UPLOAD_DATING),
    )
    worker_tables = {o for o, _p, _c in wrg.ROLE_GRANTS[wrg.WORKER_ROLE]}
    check(
        "P3C2",
        "the worker holds nothing on an API-only table and DELETE on nothing",
        not worker_tables & set(API_ONLY_TABLES)
        and not any(
            p in ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
            for _o, p, _c in wrg.ROLE_GRANTS[wrg.WORKER_ROLE]
        ),
    )

    # P3C3: chained on the single head; the downgrade guard is in its text.
    heads: dict[str, str | None] = {}
    for text in sources().values():
        tree = ast.parse(text)
        values = {
            t.id: n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        heads[str(values.get("revision"))] = values.get("down_revision")
    referenced = {d for d in heads.values() if d}
    tips = sorted(r for r in heads if r not in referenced)
    check(
        "P3C3",
        f"0069 chains on 0068 in a single-head chain ({tips}, {heads.get('0069_worker_roles')})",
        len(tips) == 1 and heads.get("0069_worker_roles") == "0068_gateway_alias_bindings",
    )
    # The migration's own functions, run against a recording stand-in for alembic's `op`.
    import importlib.util

    spec = importlib.util.spec_from_file_location("p3c_migration_0069", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    class _Result:
        def __init__(self, rows: list[tuple[str, int]]) -> None:
            self.rows = rows

        def all(self) -> list[tuple[str, int]]:
            return self.rows

    class _Op:
        def __init__(self, sessions: list[tuple[str, int]]) -> None:
            self.executed: list[str] = []
            self.sessions = sessions

        def execute(self, statement: object) -> None:
            self.executed.append(str(statement))

        def get_bind(self) -> object:
            sessions = self.sessions
            return type("Bind", (), {"execute": lambda _self, _q: _Result(sessions)})()

    up = _Op([])
    migration.op = up
    migration.upgrade()
    up_rows = [r for stmt in up.executed for r in (wrg.parse_grant(stmt) or [])]
    check(
        "P3C3",
        f"upgrade() creates both roles and grants exactly ROLE_GRANTS ({len(up.executed)} statements)",
        sum(stmt.startswith("CREATE ROLE ") for stmt in up.executed) == 2
        and wrg.grant_findings(up_rows) == [],
    )
    busy = _Op([("sovra_worker", 1)])
    migration.op = busy
    try:
        migration.downgrade()
        refused = False
    except RuntimeError as e:
        refused = "0069 downgrade refused" in str(e)
    check(
        "P3C3",
        f"downgrade() refuses with a worker session open and drops nothing ({busy.executed})",
        refused and busy.executed == [],
    )
    idle = _Op([])
    migration.op = idle
    migration.downgrade()
    check(
        "P3C3",
        f"downgrade() with no session revokes and drops both roles ({idle.executed})",
        idle.executed == list(migration.DROP_ROLES),
    )
    sweeper_loop_checks()
    text = MIGRATION.read_text(encoding="utf-8")
    check(
        "P3C3",
        "the downgrade refuses while a restricted role has a session",
        "FROM pg_stat_activity" in text and 'raise RuntimeError(f"0069 downgrade refused' in text,
    )

    # P3C4: wiring (the placement checks pin the services; this pins that they run and the job).
    placement = (ROOT / "tests/integration/test_internal_placement.py").read_text(encoding="utf-8")
    production = (ROOT / "tests/integration/test_internal_production.py").read_text(
        encoding="utf-8"
    )
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    check(
        "P3C4",
        "S09 pins every Factory process's own role; R14/R15 pin the chart's",
        "FACTORY_DB_ROLES = {" in placement
        and '"upload-sweeper": UPLOAD_SWEEPER_ROLE,' in placement
        and '"upload-sweeper": {\n        ("database", "sovra_upload_sweeper"),' in production
        and '"orphan-sweeper": {("database", "sovra_worker")},' in production,
    )
    check(
        "P3C4",
        "ci.yml runs this proof in the gate and its --live form in its own job",
        "uv run python3 tests/tasks/test_ftf_r008_p3c.py\n" in ci
        and "uv run python3 tests/tasks/test_ftf_r008_p3c.py --live" in ci,
    )


SWEEPER_SCRIPT = ROOT / "infra/internal/factory/upload_sweeper.sh"


def _run_sweeper_loop(script_text: str, sweep_exit: int) -> tuple[int | None, int]:
    """Run the start script's loop with its paths moved into a scratch directory and `python` a
    stand-in whose sweep exits `sweep_exit` (it counts its calls). Returns (exit code or None if
    still looping after the bound, number of sweeps)."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        secrets_dir = root / "secrets"
        secrets_dir.mkdir()
        for name in (
            "sovra_db_sovra_upload_sweeper",
            "sovra_s3_upload_sweeper_access_key",
            "sovra_s3_upload_sweeper_secret_key",
        ):
            (secrets_dir / name).write_text("probe-value", encoding="utf-8")
        (root / "api").mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        count = root / "count"
        fake = bin_dir / "python"
        fake.write_text(f"#!/bin/sh\necho x >> {count}\nexit {sweep_exit}\n", encoding="utf-8")
        fake.chmod(0o755)
        text = script_text.replace("/run/secrets/", f"{secrets_dir}/").replace(
            "cd /srv/sovra/apps/api", f"cd {root / 'api'}"
        )
        script = root / "upload_sweeper.sh"
        script.write_text(text, encoding="utf-8")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "SOVRA_UPLOAD_SWEEP_EVERY_SECONDS": "60",
        }
        try:
            done = subprocess.run(
                ["/bin/sh", str(script)], env=env, capture_output=True, text=True, timeout=8
            )
            code: int | None = done.returncode
        except subprocess.TimeoutExpired:
            code = None
        calls = len(count.read_text().splitlines()) if count.exists() else 0
    return code, calls


def sweeper_loop_checks() -> None:
    text = SWEEPER_SCRIPT.read_text(encoding="utf-8")
    code, calls = _run_sweeper_loop(text, 3)
    check(
        "P3C3b",
        f"a failed sweep (exit 3) stops the loop at once with its code ({code}, {calls} sweep)",
        code == 3 and calls == 1,
    )
    swallowed = text.replace(
        "python -m app.datasets.upload_sweeper || code=$?",
        "python -m app.datasets.upload_sweeper || true",
    )
    assert swallowed != text
    code, calls = _run_sweeper_loop(swallowed, 3)
    check(
        "P3C3b",
        f"fault 'the failed sweep swallowed (|| true)' -> RED: it keeps looping ({code}, {calls})",
        code is None,
    )
    code, calls = _run_sweeper_loop(text, 0)
    check(
        "P3C3b",
        f"a clean sweep keeps the loop going ({code}, {calls} sweep)",
        code is None and calls == 1,
    )


# -- live -----------------------------------------------------------------------------------------


def live_checks(admin_url: str) -> None:
    import psycopg
    from psycopg import sql

    db = "p3c_" + secrets.token_hex(4)
    admin = psycopg.connect(admin_url, autocommit=True)
    # As in both placements (init-databases.sh): the migrations run as the database's owner, a
    # login role with CREATEROLE and nothing else -- never a superuser.
    owner_password = "p3c-owner-" + secrets.token_hex(12)
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}").format(
            sql.Identifier(MIGRATION_OWNER), sql.Literal(owner_password)
        )
    )
    admin.execute(
        sql.SQL("CREATE DATABASE {} OWNER {}").format(
            sql.Identifier(db), sql.Identifier(MIGRATION_OWNER)
        )
    )
    passwords = {r: "p3c-" + secrets.token_hex(12) for r in wrg.RESTRICTED_ROLES}
    try:
        _live(admin_url, db, passwords, owner_password)
    finally:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (db,)
        )
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db)))
        # Roles are cluster-wide: leave none behind for the next run (each on its own, so one
        # that another database still references does not stop the rest).
        for role in (*wrg.RESTRICTED_ROLES, "sovra_app", MIGRATION_OWNER):
            try:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
            except psycopg.Error as e:
                print(f"cleanup: role {role} left behind ({type(e).__name__})")
        admin.close()


def judge_phase(admin_url: str) -> None:
    """P3C9 on its own database, migrated the way the judge's own CI job migrates
    (rls-end-state-integration: the superuser runs alembic and is the migration role the judge
    reads as), after the owner phase has dropped its roles (roles are cluster-wide)."""
    import psycopg
    from psycopg import sql

    db = "p3c_judge_" + secrets.token_hex(4)
    admin = psycopg.connect(admin_url, autocommit=True)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    owner_url = psycopg.conninfo.make_conninfo(admin_url, dbname=db)
    try:
        done = _alembic(owner_url, "upgrade", "head")
        check(
            "P3C9",
            f"alembic upgrade head as the judge's CI job runs it ({done.stderr[-200:]!r})",
            done.returncode == 0,
        )
        if done.returncode != 0:
            return
        su = psycopg.connect(owner_url, autocommit=True)
        # P3C9 the end-state judge with its probe role set to sovra_worker (the judge's rules as they
        # are; only its probe role is chosen here).
        if str(ROOT / "tests" / "security") not in sys.path:
            sys.path.insert(0, str(ROOT / "tests" / "security"))
        import rls_end_state as es
        from sqlalchemy import create_engine

        engine = create_engine(_sa_url(owner_url))
        pending = {
            f"{who} {r} can log in and is not a reviewed login role"
            for r in wrg.RESTRICTED_ROLES
            for who in ("role", "the application role")
        }

        def judge_as_worker() -> tuple[dict[str, object], list[str]]:
            saved = es.APP_ROLE
            es.APP_ROLE = wrg.WORKER_ROLE
            try:
                with engine.connect() as connection:
                    state = es.collect(connection)
                    connection.rollback()
                return state, es.violations(state)
            finally:
                es.APP_ROLE = saved

        try:
            state, found = judge_as_worker()
            # Exactly the judge's own wording for an unreviewed login role (rls_end_state.py), for
            # these two roles and nothing else.
            unexpected = [f for f in found if f not in pending]
            print("judge findings as sovra_worker: " + "; ".join(found))
            plans = state["plans"]
            assert isinstance(plans, dict)
            check(
                "P3C9",
                f"the judge, probing as sovra_worker, read its plans ({len(plans)})",
                len(plans) >= 10
                and not any(str(p).startswith("PLAN-ERROR") for p in plans.values()),
            )
            check(
                "P3C9",
                f"its only findings are the restricted roles' logins it does not yet review ({unexpected})",
                unexpected == [],
            )
            su.execute("ALTER ROLE sovra_worker BYPASSRLS")
            try:
                _state, found = judge_as_worker()
            finally:
                su.execute("ALTER ROLE sovra_worker NOBYPASSRLS")
            extra = [f for f in found if f not in pending]
            check(
                "P3C9",
                f"fault 'sovra_worker given BYPASSRLS' -> the judge, probing as it, is RED ({extra})",
                any("BYPASSRLS" in f for f in extra),
            )
        finally:
            engine.dispose()

        su.close()
    finally:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (db,)
        )
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db)))
        for role in (*wrg.RESTRICTED_ROLES, "sovra_app"):
            try:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
            except psycopg.Error as e:
                print(f"cleanup: role {role} left behind ({type(e).__name__})")
        admin.close()


def _admin_conninfo() -> str:
    """The superuser's libpq connection string from libpq's own environment variables (the
    password is read at run time; no URL with a password is written anywhere)."""
    import psycopg

    host, user = os.environ.get("PGHOST", ""), os.environ.get("PGUSER", "")
    if not (host and user):
        return ""
    return psycopg.conninfo.make_conninfo(
        host=host,
        port=os.environ.get("PGPORT", "5432"),
        user=user,
        password=os.environ.get("PGPASSWORD", ""),
        dbname="postgres",
    )


def _sa_url(conninfo: str) -> str:
    """The SQLAlchemy URL of a libpq connection string (password included, never printed)."""
    import psycopg
    from sqlalchemy.engine import URL

    parts = psycopg.conninfo.conninfo_to_dict(conninfo)
    return URL.create(
        "postgresql+psycopg",
        username=str(parts.get("user")),
        password=str(parts.get("password")),
        host=str(parts.get("host", "localhost")),
        port=int(str(parts.get("port", 5432))),
        database=str(parts.get("dbname")),
    ).render_as_string(hide_password=False)


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": _sa_url(url),
        "SOVRA_APP_DB_PASSWORD": "p3c-app-" + secrets.token_hex(8),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("SOVRA_PRIVATE_BOUNDARY", None)
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=API, env=env, capture_output=True, text=True
    )


def _live(admin_url: str, db: str, passwords: dict[str, str], owner_password: str) -> None:
    import psycopg
    from psycopg import sql

    owner_url = psycopg.conninfo.make_conninfo(
        admin_url, dbname=db, user=MIGRATION_OWNER, password=owner_password
    )
    # The superuser, on this database, only for what no deployment does: reading pg_authid,
    # writing fixtures with foreign keys off, and one fault (BYPASSRLS).
    su = psycopg.connect(psycopg.conninfo.make_conninfo(admin_url, dbname=db), autocommit=True)
    done = _alembic(owner_url, "upgrade", "head")
    check(
        "P3C5",
        f"alembic upgrade head on a scratch database ({done.stderr[-300:]!r})",
        done.returncode == 0,
    )
    if done.returncode != 0:
        return
    owner = psycopg.connect(owner_url, autocommit=True)
    # As the placements do (init-databases.sh, migrate.py): the database is REVOKEd from PUBLIC and
    # each role is given CONNECT and its password at deploy time.
    owner.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db)))
    # Unprovisioned: 0069 gives neither role a password, so neither can log in until migrate.py
    # applies one (with CONNECT granted, to isolate the password).
    for role in wrg.RESTRICTED_ROLES:
        owner.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db), sql.Identifier(role)
            )
        )
        try:
            psycopg.connect(
                psycopg.conninfo.make_conninfo(
                    admin_url, dbname=db, user=role, password="guess-" + secrets.token_hex(4)
                ),
                connect_timeout=10,
            ).close()
            outcome = "connected"
        except psycopg.OperationalError as e:
            outcome = "refused" if "authentication failed" in str(e) else "error:" + str(e)[:80]
        nopw = su.execute(
            "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = %s", (role,)
        ).fetchone()
        check(
            "P3C5",
            f"{role}: unprovisioned (no password) it cannot log in ({outcome}, {nopw})",
            outcome == "refused" and nopw == (True,),
        )
    for role, password in passwords.items():
        owner.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db), sql.Identifier(role)
            )
        )
        owner.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
        )

    def as_role(role: str) -> psycopg.Connection:
        return psycopg.connect(
            psycopg.conninfo.make_conninfo(
                admin_url, dbname=db, user=role, password=passwords[role]
            ),
            autocommit=False,
        )

    # P3C5 role attributes, membership, CREATE.
    for role in wrg.RESTRICTED_ROLES:
        attrs = owner.execute(
            "SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolinherit FROM pg_roles WHERE rolname = %s",
            (role,),
        ).fetchone()
        check(
            "P3C5",
            f"{role}: LOGIN only, NOINHERIT ({attrs})",
            attrs == (True, False, False, False, False, False, False),
        )
        # A member of no role; and the only membership in it is the one PostgreSQL 16 gives the
        # role that created it: ADMIN (to manage it) without INHERIT or SET (it cannot act as it).
        member_of = owner.execute(
            "SELECT count(*) FROM pg_auth_members m WHERE m.member = to_regrole(%s)", (role,)
        ).fetchone()
        members = owner.execute(
            "SELECT pg_get_userbyid(m.member), m.admin_option, m.inherit_option, m.set_option "
            "FROM pg_auth_members m WHERE m.roleid = to_regrole(%s)",
            (role,),
        ).fetchall()
        check(
            "P3C5",
            f"{role}: a member of no role; only its creator administers it, without INHERIT or SET ({member_of}, {members})",
            member_of == (0,) and members == [(MIGRATION_OWNER, True, False, False)],
        )
        creates = owner.execute(
            "SELECT array_agg(nspname ORDER BY nspname) FROM pg_namespace WHERE has_schema_privilege(%s, oid, 'CREATE')",
            (role,),
        ).fetchone()
        db_create = owner.execute(
            "SELECT has_database_privilege(%s, current_database(), 'CREATE'), has_database_privilege(%s, current_database(), 'TEMP')",
            (role, role),
        ).fetchone()
        check(
            "P3C5",
            f"{role}: no CREATE on any schema or the database, no TEMP ({creates}, {db_create})",
            creates == (None,) and db_create == (False, False),
        )

    # P3C6 the catalog equals the declaration; an extra grant made here is RED.
    query = wrg.CATALOG_GRANTS_SQL.replace(":roles", "%(roles)s")

    def catalog() -> list[str]:
        rows = owner.execute(query, {"roles": list(wrg.RESTRICTED_ROLES)}).fetchall()
        return wrg.grant_findings([tuple(r) for r in rows])

    found = catalog()
    check("P3C6", f"the catalog's grants equal ROLE_GRANTS ({found})", found == [])
    owner.execute("GRANT SELECT ON memberships TO sovra_worker")
    found = catalog()
    check(
        "P3C6",
        f"fault 'a GRANT made outside 0069' -> RED ({found})",
        found == ["sovra_worker holds an undeclared SELECT on memberships"],
    )
    owner.execute("REVOKE SELECT ON memberships FROM sovra_worker")
    owner.execute("GRANT SELECT ON dataset_upload_sessions TO sovra_upload_sweeper")
    found = catalog()
    check(
        "P3C6",
        f"fault 'a table-level SELECT on uploads for the sweeper' -> RED ({found[:1]})",
        bool(found),
    )
    # A table-level REVOKE takes the column grants with it: put 0069's back.
    owner.execute("REVOKE SELECT ON dataset_upload_sessions FROM sovra_upload_sweeper")
    owner.execute(
        "GRANT SELECT (expires_at, id, organization_id) ON dataset_upload_sessions TO sovra_upload_sweeper"
    )
    check("P3C6", f"the catalog is clean again ({catalog()})", catalog() == [])

    # Two organisations, one project and one upload session each (written as the owner with
    # foreign keys off; row-level security is what is under test, not the API's insert path).
    orgs = [uuid.uuid4(), uuid.uuid4()]
    projects = [uuid.uuid4(), uuid.uuid4()]
    uploads = [uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(UTC)
    with su.transaction():
        su.execute("SET LOCAL session_replication_role = replica")
        for i in range(2):
            su.execute(
                "INSERT INTO projects (id, organization_id, workspace_id, name, project_type, status, created_by) "
                "VALUES (%s, %s, %s, %s, 'generic_model_tuning', 'active', 'p3c')",
                (projects[i], orgs[i], uuid.uuid4(), f"p3c project {i}"),
            )
            su.execute(
                "INSERT INTO dataset_upload_sessions (id, organization_id, project_id, dataset_source_connection_id, purpose, object_key, "
                "declared_size_bytes, max_bytes, declared_sha256, declared_content_type, status, created_by, created_at, expires_at, updated_at) "
                "VALUES (%s, %s, %s, %s, 'training', %s, 10, 100, %s, 'text/plain', 'open', 'p3c', %s, %s, %s)",
                (
                    uploads[i],
                    orgs[i],
                    projects[i],
                    uuid.uuid4(),
                    f"tenants/{orgs[i]}/projects/{projects[i]}/uploads/{uploads[i]}/source",
                    "a" * 64,
                    now,
                    now + timedelta(hours=2),
                    now,
                ),
            )

    def tenant(conn: psycopg.Connection, org: uuid.UUID) -> None:
        conn.execute("SELECT set_config('app.current_organization_id', %s, true)", (str(org),))

    def attempt(
        conn: psycopg.Connection,
        statement: sql.Composed | sql.SQL | str,
        params: tuple[object, ...] = (),
    ) -> str:
        try:
            with conn.transaction():
                tenant(conn, orgs[0])
                cur = conn.execute(statement, params)
                return "ok:" + str(cur.fetchall() if cur.description else cur.rowcount)
        except psycopg.errors.InsufficientPrivilege:
            return "refused"
        except psycopg.Error as e:
            return "error:" + type(e).__name__

    # P3C7 the worker.
    worker = as_role(wrg.WORKER_ROLE)
    refused = [
        t
        for t in API_ONLY_TABLES
        if attempt(worker, sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(t)))
        == "refused"
        and attempt(worker, sql.SQL("INSERT INTO {} DEFAULT VALUES").format(sql.Identifier(t)))
        == "refused"
    ]
    check(
        "P3C7",
        f"sovra_worker: SELECT and INSERT refused on all {len(API_ONLY_TABLES)} API-only tables ({sorted(set(API_ONLY_TABLES) - set(refused))})",
        refused == list(API_ONLY_TABLES),
    )
    seen = attempt(worker, "SELECT id FROM projects ORDER BY id")
    check(
        "P3C7",
        f"sovra_worker sees its organisation's project only ({seen})",
        seen == "ok:" + str([(projects[0],)]),
    )
    other = attempt(worker, "SELECT id FROM projects WHERE id = %s", (projects[1],))
    check(
        "P3C7",
        f"sovra_worker never sees another organisation's project ({other})",
        other == "ok:[]",
    )
    deleted = attempt(worker, "DELETE FROM projects")
    check("P3C7", f"sovra_worker cannot delete ({deleted})", deleted == "refused")
    worker.close()

    # P3C8 the upload sweeper.
    sweeper = as_role(wrg.UPLOAD_SWEEPER_ROLE)
    dated = attempt(sweeper, "SELECT id, organization_id, expires_at FROM dataset_upload_sessions")
    check(
        "P3C8",
        f"sovra_upload_sweeper reads the dating columns of its organisation's upload only ({dated[:80]})",
        dated.startswith("ok:[(") and str(uploads[0]) in dated and str(uploads[1]) not in dated,
    )
    columns = [
        c
        for (c,) in owner.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'dataset_upload_sessions' ORDER BY ordinal_position"
        ).fetchall()
    ]
    content = [c for c in columns if c not in UPLOAD_DATING]
    readable = [
        c
        for c in content
        if attempt(
            sweeper, sql.SQL("SELECT {} FROM dataset_upload_sessions").format(sql.Identifier(c))
        )
        != "refused"
    ]
    check(
        "P3C8",
        f"sovra_upload_sweeper is refused each of the {len(content)} other upload columns ({readable})",
        len(content) >= 10 and readable == [],
    )
    star = attempt(sweeper, "SELECT * FROM dataset_upload_sessions")
    check("P3C8", f"sovra_upload_sweeper is refused SELECT * ({star})", star == "refused")
    ingest = attempt(
        sweeper,
        "SELECT organization_id, extract_session_id, expires_at FROM dataset_source_ingestions",
    )
    ingest_other = attempt(sweeper, "SELECT created_by FROM dataset_source_ingestions")
    check(
        "P3C8",
        f"the ingestion dating columns read, another refused ({ingest}, {ingest_other})",
        ingest == "ok:[]" and ingest_other == "refused",
    )
    others = [
        t
        for (t,) in owner.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename NOT IN ('dataset_upload_sessions', 'dataset_source_ingestions', 'alembic_version') ORDER BY 1"
        ).fetchall()
        if attempt(sweeper, sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(t)))
        != "refused"
    ]
    check("P3C8", f"sovra_upload_sweeper is refused every other table ({others})", others == [])
    write = attempt(sweeper, "UPDATE dataset_upload_sessions SET expires_at = expires_at")
    check("P3C8", f"sovra_upload_sweeper cannot write ({write})", write == "refused")
    sweeper.close()
    # The product's own lookup, as this role (the code path the deployed sweeper runs).
    from app.datasets import upload_sweeper as us

    url = psycopg.conninfo.make_conninfo(
        admin_url,
        dbname=db,
        user=wrg.UPLOAD_SWEEPER_ROLE,
        password=passwords[wrg.UPLOAD_SWEEPER_ROLE],
    )
    lookup, cleanup = us._database_expiry_lookup(_sa_url(url))
    try:
        mine = lookup(orgs[0], uploads[0])
        theirs = lookup(orgs[0], uploads[1])
    finally:
        cleanup()
    check(
        "P3C8",
        f"the sweeper's own lookup, as this role, dates its upload and not another's ({mine}, {theirs})",
        mine is not None and theirs is None,
    )

    # P3C10 the downgrade is refused while a worker session is open.
    holder = as_role(wrg.WORKER_ROLE)
    holder.execute("SELECT 1")
    refused_down = _alembic(owner_url, "downgrade", "0068_gateway_alias_bindings")
    check(
        "P3C10",
        "the downgrade is refused while a sovra_worker session is open",
        refused_down.returncode != 0 and "0069 downgrade refused" in refused_down.stderr,
    )
    still = owner.execute(
        "SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (list(wrg.RESTRICTED_ROLES),)
    ).fetchone()
    check("P3C10", f"both roles still exist after the refusal ({still})", still == (2,))
    holder.close()
    down = _alembic(owner_url, "downgrade", "0068_gateway_alias_bindings")
    gone = owner.execute(
        "SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (list(wrg.RESTRICTED_ROLES),)
    ).fetchone()
    check(
        "P3C10",
        f"with no session the downgrade drops both roles ({down.returncode}, {gone})",
        down.returncode == 0 and gone == (0,),
    )
    up = _alembic(owner_url, "upgrade", "head")
    back = owner.execute(
        "SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (list(wrg.RESTRICTED_ROLES),)
    ).fetchone()
    check(
        "P3C10",
        f"upgrade head makes them again ({up.returncode}, {back})",
        up.returncode == 0 and back == (2,),
    )
    owner.close()
    su.close()


def main() -> int:
    static_checks()
    if "--live" in sys.argv[1:]:
        admin = _admin_conninfo()
        check(
            "P3C5",
            "PGHOST and PGUSER name a PostgreSQL superuser for --live (libpq's own variables)",
            bool(admin),
        )
        if admin:
            live_checks(admin)
            judge_phase(admin)
    failed = [r for r in RESULTS if not r[2]]
    total = len(RESULTS)
    if failed:
        print(f"FTF-R008-P3c: {len(failed)} of {total} checks failed")
        return 1
    print(f"FTF-R008-P3c: all {total} checks passed")
    return 0


if __name__ == "__main__":
    run: Callable[[], int] = main
    sys.exit(run())
