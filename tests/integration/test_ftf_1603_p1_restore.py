#!/usr/bin/env python3
# ruff: noqa: E501, I001
"""FTF-1603-P1 -- real PostgreSQL proof of the paused restore.

A real encrypted backup of a migrated database with two organisations is restored into a clean
scratch database by `scripts/restore_automation.py`, and the restored system is proven PAUSED:

  A  a non-clean target and a restore connection that cannot bypass row-level security are
     refused before anything is restored;
  B  the restore returns RESTORED_PAUSED with a `held` row for EVERY organisation, read back;
  C  as the application role: the gate refuses a held organisation, sees only its own holds
     (row-level security), and the role can neither insert, update nor delete a hold;
  D  the hold table's guard: a privileged DELETE, a re-release and a change of identity are
     refused; releasing one organisation passes that organisation and only that one;
  E  every effect entry point (device-lease provision, training-job run, byoc-kubernetes submit,
     serving start, serving register, run-development-suite with a route) answers BLOCKED
     `effects_paused_after_restore` with exit 3 against the held system, and the SAME command
     passes the gate once the organisation is released.

Requires SOVRA_DATABASE_URL (a superuser migration role with CREATEDB), SOVRA_APP_DB_PASSWORD and
SOVRA_BACKUP_ENCRYPTION_KEY, like test_postgres_backup.py. The object-storage half of the restore
is tests/integration/test_ftf_1603_p1_restore_objects.py.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path[:0] = [str(ROOT), str(API_ROOT), str(ROOT / "scripts")]

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import restore_automation as ra  # noqa: E402
from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.operations import effect_hold_store as ehs  # noqa: E402
from scripts import postgres_backup as pgb  # noqa: E402

FAILURES: list[str] = []
CODE = "effects_paused_after_restore"


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def need(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"BLOCKED_EXTERNAL: {name} is not set", file=sys.stderr)
        sys.exit(1)
    return value


def with_database(dsn: str, name: str) -> str:
    p = urlsplit(dsn)
    return urlunsplit((p.scheme, p.netloc, f"/{name}", p.query, p.fragment))


def as_role(dsn: str, role: str, password: str) -> str:
    p = urlsplit(dsn)
    host = p.netloc.rpartition("@")[2]
    return urlunsplit((p.scheme, f"{role}:{quote(password)}@{host}", p.path, "", ""))


def refused(engine_url: str, org: uuid.UUID | None, sql: str) -> bool:
    engine = create_engine(engine_url)
    try:
        with Session(engine) as session:
            if org is not None:
                session.execute(
                    text("SELECT set_config('app.current_organization_id', :o, true)"),
                    {"o": str(org)},
                )
            session.execute(text(sql))
            session.commit()
        return False
    except DBAPIError:
        return True
    finally:
        engine.dispose()


def run_cli(target: object, argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = target(argv, env)  # type: ignore[operator]
    return code, out.getvalue() + err.getvalue()


def entry_points(
    org: uuid.UUID, project: uuid.UUID, env: dict[str, str]
) -> dict[str, tuple[int, str]]:
    from workers.deploy.__main__ import main as deploy_main
    from workers.evaluation.__main__ import main as evaluation_main
    from workers.training.__main__ import main as training_main

    o, p, u = str(org), str(project), str(uuid.uuid4())
    results: dict[str, tuple[int, str]] = {}
    results["device-lease provision"] = run_cli(
        training_main,
        [
            "device-lease",
            "provision",
            "--organization-id",
            o,
            "--holder-ref",
            "h",
            "--min-vram-gb",
            "1",
            "--min-free-storage-gb",
            "1",
        ],
        env,
    )
    results["training-job run"] = run_cli(
        training_main,
        [
            "training-job",
            "run",
            "--job-directory",
            "/tmp/j",
            "--inputs-sha256",
            "0" * 64,
            "--organization-id",
            o,
            "--project-id",
            p,
            "--job-id",
            u,
            "--lease-id",
            u,
            "--holder-ref",
            "h",
            "--worker-id",
            "w",
            "--device",
            "cpu",
        ],
        env,
    )
    results["byoc-kubernetes submit"] = run_cli(
        training_main,
        [
            "byoc-kubernetes",
            "submit",
            "--context",
            "c",
            "--namespace",
            "n",
            "--organization-id",
            o,
            "--project-id",
            p,
            "--service-account",
            "sa",
            "--job-label",
            "a=b",
            "--probe-image",
            "i",
            "--allowed-egress",
            "h:1",
            "--denied-egress",
            "h:2",
            "--holder-ref",
            "h",
            "--image",
            "i",
            "--command-json",
            "[]",
            "--cpu-millicores",
            "1",
            "--memory-mib",
            "1",
            "--ephemeral-storage-mib",
            "1",
            "--gpu-count",
            "0",
            "--active-deadline-seconds",
            "1",
        ],
        env,
    )
    results["serving start"] = run_cli(
        deploy_main,
        [
            "serving",
            "start",
            "--organization-id",
            o,
            "--project-id",
            p,
            "--model-version-id",
            u,
            "--deployment-key",
            "k",
            "--config",
            "/tmp/none.json",
        ],
        env,
    )
    results["serving register"] = run_cli(
        deploy_main,
        [
            "serving",
            "register",
            "--organization-id",
            o,
            "--project-id",
            p,
            "--deployment-id",
            u,
            "--connection-id",
            u,
            "--alias",
            "a",
        ],
        env,
    )
    results["run-development-suite"] = run_cli(
        evaluation_main,
        [
            "run-development-suite",
            "--organization-id",
            o,
            "--project-id",
            p,
            "--suite-id",
            u,
            "--model-version-id",
            u,
            "--adapter",
            "a",
            "--expected-source-fingerprint",
            "f",
            "--tenant-namespace",
            "t",
            "--bridge-run-id",
            "b",
            "--max-steps",
            "1",
            "--case-seconds",
            "1",
            "--run-seconds",
            "1",
            "--allowed-tool",
            "t",
            "--model-route",
            "route",
        ],
        {**env, "SOVRA_EVAL_WORKER_ID": "w"},
    )
    return results


def main() -> None:
    migration_url = need("SOVRA_DATABASE_URL")
    app_password = need("SOVRA_APP_DB_PASSWORD")
    key = need("SOVRA_BACKUP_ENCRYPTION_KEY")
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
    )
    check(
        f"alembic upgrade head runs (exit {migrated.returncode}) {migrated.stderr[-300:]}",
        migrated.returncode == 0,
    )
    source_db = urlsplit(migration_url.replace("+psycopg", "")).path.lstrip("/")
    owner = create_engine(migration_url)
    with Session(owner) as session:
        orgs = [
            Organization(name=f"restore {i}", slug=f"r1603-{uuid.uuid4().hex[:8]}")
            for i in range(2)
        ]
        session.add_all(orgs)
        session.commit()
        org_ids = sorted(o.id for o in orgs)
    with Session(owner) as session:
        all_orgs = session.execute(text("SELECT id::text FROM organizations")).all()
    admin_dsn = with_database(migration_url, "postgres")
    scratch = f"sovra_ftf1603_{uuid.uuid4().hex[:8]}"
    admin = create_engine(admin_dsn, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    restore_dsn = with_database(migration_url, scratch)

    with tempfile.TemporaryDirectory() as tmp:
        record = pgb.create_backup(migration_url, Path(tmp), key, database_name=source_db)
        kw = dict(
            backup_file=Path(tmp) / f"{record.backup_id}.sql.enc",
            metadata_file=Path(tmp) / f"{record.backup_id}.metadata.json",
            encryption_key=key,
            database_name=scratch,
            object_backups={r[0]: {"backup_id": "b"} for r in all_orgs},
        )
        # A: refusals before anything is restored
        try:
            ra.restore(dsn=migration_url, restore_id=uuid.uuid4(), ports=ra.Ports(), **kw)
            check("A: a non-clean target is refused", False)
        except ra.RestoreAutomationError as exc:
            check(
                "A: a non-clean target is refused `target_not_clean`",
                exc.code == "target_not_clean",
            )
        app_dsn = as_role(with_database(migration_url, scratch), "sovra_app", app_password)
        try:
            ra.restore(dsn=app_dsn, restore_id=uuid.uuid4(), ports=ra.Ports(), **kw)
            check("A: a connection that cannot bypass RLS is refused", False)
        except ra.RestoreAutomationError as exc:
            check(
                "A: an RLS-bound restore connection is refused",
                exc.code == "restore_role_cannot_bypass_rls",
            )
        check(
            "A: nothing was restored by the refusals", ra.assert_clean_target(restore_dsn) is None
        )

        # A2: an organisation with no object backup stops the restore, and the system stays held
        scratch2 = f"sovra_ftf1603_m_{uuid.uuid4().hex[:8]}"
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch2}"')
        dsn2 = with_database(migration_url, scratch2)
        short = {
            **kw,
            "database_name": scratch2,
            "object_backups": {all_orgs[0][0]: {"backup_id": "b"}},
        }
        rid2 = uuid.uuid4()
        try:
            ra.restore(dsn=dsn2, restore_id=rid2, ports=ra.Ports(), **short)
            check("A2: an organisation without an object backup is refused", False)
        except ra.RestoreAutomationError as exc:
            check("A2: refused `object_backup_missing`", exc.code == "object_backup_missing")
        held2 = ra.read_holds(dsn2, rid2)
        check(
            "A2: the half-restored system is still held for every organisation",
            len(held2) == len(all_orgs),
        )

        # B: the restore, paused
        rid = uuid.uuid4()
        result = ra.restore(dsn=restore_dsn, restore_id=rid, ports=ra.Ports(), **kw)
        check("B: RESTORED_PAUSED", result["status"] == "RESTORED_PAUSED")
        check("B: a hold for every organisation", result["held"] == result["organizations"] >= 2)
        holds = ra.read_holds(restore_dsn, rid)
        check(
            "B: every hold read back is `held`", holds and all(h["state"] == "held" for h in holds)
        )
        check(
            "B: our organisations are held",
            {h["organization_id"] for h in holds} >= {str(i) for i in org_ids},
        )

        # C: the application role
        factory = sessionmaker(bind=create_engine(app_dsn))
        org_a, org_b = org_ids[0], org_ids[1]

        def gate(org: uuid.UUID) -> bool:
            ctx = TenantContext(organization_id=org)
            with tenant_scoped_session_for(factory, ctx) as session:
                try:
                    ehs.assert_effects_released(session, ctx)
                except ehs.EffectsPausedAfterRestore:
                    return True
            return False

        check("C: the gate refuses a held organisation", gate(org_a))
        ctx = TenantContext(organization_id=org_a)
        with tenant_scoped_session_for(factory, ctx) as session:
            seen = session.execute(
                text("SELECT DISTINCT organization_id FROM restore_effect_holds")
            ).all()
        check(
            "C: row-level security shows the role only its own hold",
            [r[0] for r in seen] == [org_a],
        )
        check(
            "C: sovra_app cannot INSERT a hold",
            refused(
                app_dsn,
                org_a,
                f"INSERT INTO restore_effect_holds (organization_id, restore_id, state, created_by) VALUES ('{org_a}', gen_random_uuid(), 'held', 'x')",
            ),
        )
        check(
            "C: sovra_app cannot release a hold",
            refused(
                app_dsn,
                org_a,
                "UPDATE restore_effect_holds SET state = 'released', released_at = now(), released_by = 'x'",
            ),
        )
        check(
            "C: sovra_app cannot DELETE a hold",
            refused(app_dsn, org_a, "DELETE FROM restore_effect_holds"),
        )

        # D: the guard, then a per-organisation release
        check(
            "D: a privileged DELETE is refused by the guard",
            refused(restore_dsn, None, "DELETE FROM restore_effect_holds"),
        )
        check(
            "D: a hold cannot move to another restore id",
            refused(
                restore_dsn,
                None,
                f"UPDATE restore_effect_holds SET restore_id = gen_random_uuid() WHERE organization_id = '{org_a}'",
            ),
        )
        priv = sessionmaker(bind=create_engine(restore_dsn))
        with priv() as session:
            check("D: release returns True once", ehs.release_hold(session, rid, org_a, actor="op"))
            session.commit()
        with priv() as session:
            check(
                "D: a second release returns False",
                not ehs.release_hold(session, rid, org_a, actor="op"),
            )
        check(
            "D: a released row cannot be re-held",
            refused(
                restore_dsn,
                None,
                f"UPDATE restore_effect_holds SET state = 'held', released_at = NULL, released_by = NULL WHERE organization_id = '{org_a}'",
            ),
        )
        check("D: the released organisation passes the gate", not gate(org_a))
        check("D: the other organisation is still held", gate(org_b))

        # E: every entry point, against the held organisation, then the released one
        env = {"SOVRA_DATABASE_URL": app_dsn}
        project = uuid.uuid4()
        for name, (code, output) in entry_points(org_b, project, env).items():
            doc: dict[str, Any] = next(
                (json.loads(line) for line in output.splitlines() if line.startswith("{")), {}
            )
            check(
                f"E: {name} is BLOCKED {CODE} (exit {code})", code == 3 and doc.get("code") == CODE
            )
        for name, (_code, output) in entry_points(org_a, project, env).items():
            check(
                f"E: {name} passes the gate once released (it fails later, not on the hold)",
                CODE not in output,
            )
        # F: an unreachable database and an unreadable hold table are closed gates (never a pass)
        empty = f"sovra_ftf1603_e_{uuid.uuid4().hex[:8]}"
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{empty}"')
        for label, url, expected in (
            (
                "an unreachable database",
                "postgresql+psycopg://sovra_app:x@127.0.0.1:1/none",
                "store_unavailable",
            ),
            (
                "a database without the hold table",
                as_role(with_database(migration_url, empty), "sovra_app", app_password),
                "effect_hold_unreadable",
            ),
        ):
            for name, (code, output) in entry_points(
                org_a, project, {"SOVRA_DATABASE_URL": url}
            ).items():
                doc = next(
                    (json.loads(line) for line in output.splitlines() if line.startswith("{")), {}
                )
                check(
                    f"F: {name} with {label} is BLOCKED {expected}",
                    code == 3 and doc.get("code") == expected,
                )
    if FAILURES:
        print(f"FTF-1603-P1 restore real proof: {len(FAILURES)} failed")
        sys.exit(1)
    print("FTF-1603-P1 restore real proof: all passed")


if __name__ == "__main__":
    main()
