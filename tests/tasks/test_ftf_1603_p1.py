# ruff: noqa: E501
"""FTF-1603-P1 -- paused restore, without a database (its behaviour on PostgreSQL is
tests/integration/test_ftf_1603_p1_restore.py).

  A  `restore` order and refusals: role, clean target, database restore, organisations, a hold for
     every organisation, read-back, then the buckets; a non-clean target, a role that cannot bypass
     row-level security, an organisation without an object backup and an incomplete hold each stop
     it with their code and no later step runs; an unvalidated database restore is still held.
  B  `parse_object_backups` accepts only canonical organisation ids with a backup id.
  C  `restore_hold_block`: held -> `effects_paused_after_restore`; any read failure ->
     `effect_hold_unreadable`; no database url -> None; released -> None.
  D  the six effect entry points print the typed BLOCKED result and exit 3 before launching.
  E  the store: the gate's statement is scoped to the organisation and to `held`, a held row raises,
     `hold_organizations` refuses an empty list, `release_hold` moves only a `held` row.
  F  migration 0074 (offline SQL): columns, constraints, SELECT-only grant for sovra_app,
     ENABLE + FORCE row-level security with one tenant policy, the guard's transitions and a
     downgrade that refuses while a hold is `held`.

Run: python3 tests/tasks/test_ftf_1603_p1.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "scripts")]

import restore_automation as ra  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.exc import InterfaceError, OperationalError  # noqa: E402

from app.db.tenant_context import TenantContext  # noqa: E402
from app.operations import effect_gate  # noqa: E402
from app.operations import effect_hold_store as ehs  # noqa: E402

FAILURES: list[str] = []
store: Any = ehs  # bound untyped: the proof passes recording doubles for sessions
ORG = uuid.uuid4()
RID = uuid.uuid4()
CODE = "effects_paused_after_restore"


def noted(log: list[str], entry: str, value: Any = None) -> Any:
    log.append(entry)
    return value


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


# --- A ----------------------------------------------------------------------------------------


def ports(log: list[str], **over: Any) -> ra.Ports:
    orgs = [str(uuid.uuid4()), str(uuid.uuid4())]
    base = dict(
        assert_role=lambda d: noted(log, "role"),
        assert_clean=lambda d: noted(log, "clean"),
        restore_database=lambda *a, **k: (
            noted(log, "database", SimpleNamespace(restoration_validated=True, backup_id="b"))
        ),
        organizations=lambda d: orgs,
        hold=lambda d, r: noted(log, "hold", len(orgs)),
        holds=lambda d, r: [{"organization_id": o, "state": "held"} for o in orgs],
        restore_objects=lambda o, e: noted(log, "objects"),
    )
    base.update(over)
    p = ra.Ports(**base)
    p._orgs = orgs
    return p


def run_restore(p: ra.Ports, backups: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    return ra.restore(
        dsn="postgresql://x",
        backup_file=Path("b"),
        metadata_file=Path("m"),
        encryption_key="k",
        database_name="d",
        object_backups=backups if backups is not None else {o: {"backup_id": "x"} for o in p._orgs},
        restore_id=RID,
        ports=p,
    )


def refusal(p: ra.Ports, backups: dict[str, dict[str, str]] | None = None) -> str | None:
    try:
        run_restore(p, backups)
    except ra.RestoreAutomationError as exc:
        return exc.code
    return None


def section_a() -> None:
    log: list[str] = []
    result = run_restore(ports(log))
    check(
        "A: the order is role, clean, database, hold, then one bucket restore per organisation",
        log == ["role", "clean", "database", "hold", "objects", "objects"],
    )
    check(
        "A: the result is RESTORED_PAUSED with every organisation held",
        result["status"] == "RESTORED_PAUSED" and result["held"] == result["organizations"] == 2,
    )

    def stop(name: str, **over: Any) -> tuple[str | None, list[str]]:
        entries: list[str] = []
        return refusal(ports(entries, **over)), entries

    def dirty(d: str) -> None:
        raise ra.RestoreAutomationError("target_not_clean")

    code, entries = stop("clean", assert_clean=dirty)
    check(
        "A: a non-clean target is refused before the database restore",
        code == "target_not_clean" and "database" not in entries,
    )

    def bypass(d: str) -> None:
        raise ra.RestoreAutomationError("restore_role_cannot_bypass_rls")

    code, entries = stop("role", assert_role=bypass)
    check(
        "A: a role that cannot bypass RLS is refused before anything else",
        code == "restore_role_cannot_bypass_rls" and entries == [],
    )
    log = []
    p = ports(log)
    code = refusal(p, {p._orgs[0]: {"backup_id": "x"}})
    check(
        "A: an organisation without an object backup is refused, held, and no bucket is restored",
        code == "object_backup_missing" and "hold" in log and "objects" not in log,
    )
    log = []
    check(
        "A: a short hold is refused `holds_incomplete` before any bucket",
        refusal(ports(log, hold=lambda d, r: noted(log, "hold", 1))) == "holds_incomplete"
        and "objects" not in log,
    )
    log = []
    check(
        "A: a hold read back as released is refused `holds_incomplete`",
        refusal(ports(log, holds=lambda d, r: [{"organization_id": "o", "state": "released"}] * 2))
        == "holds_incomplete"
        and "objects" not in log,
    )
    log = []
    p = ports(
        log,
        restore_database=lambda *a, **k: SimpleNamespace(
            restoration_validated=False, backup_id="b"
        ),
    )
    check(
        "A: an unvalidated database restore is refused and still held, no bucket restored",
        refusal(p) == "database_restore_unvalidated" and "hold" in log and "objects" not in log,
    )

    def crash(*a: Any, **k: Any) -> Any:
        raise ra.pgb.BackupError("late")

    def raised(p2: ra.Ports) -> str | None:
        try:
            run_restore(p2)
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    log = []
    check(
        "A: a database restore that raises after loading data is held, no bucket restored, error propagates",
        raised(ports(log, restore_database=crash)) == "late"
        and "hold" in log
        and "objects" not in log,
    )
    check(
        "A: a hold that itself fails does not hide the restore error",
        raised(ports([], restore_database=crash, hold=lambda d, r: 1 / 0)) == "late",
    )


# --- B ----------------------------------------------------------------------------------------


def section_b() -> None:
    org = str(uuid.uuid4())
    ok = ra.parse_object_backups(json.dumps({org: {"backup_id": "x", "manifest_sha256": "ab"}}))
    check(
        "B: a canonical organisation with a backup id parses",
        ok == {org: {"backup_id": "x", "manifest_sha256": "ab"}},
    )
    for label, raw in (
        ("not json", "{"),
        ("a list", "[]"),
        ("a non-uuid key", json.dumps({"x": {"backup_id": "b"}})),
        ("an upper-case uuid", json.dumps({org.upper(): {"backup_id": "b"}})),
        ("an entry that is not an object", json.dumps({org: "b"})),
        ("a missing backup id", json.dumps({org: {}})),
        ("a blank backup id", json.dumps({org: {"backup_id": ""}})),
        ("a numeric backup id", json.dumps({org: {"backup_id": 1}})),
    ):
        try:
            ra.parse_object_backups(raw)
            check(f"B: {label} is refused", False)
        except ra.RestoreAutomationError as exc:
            check(
                f"B: {label} is refused `object_backups_malformed`",
                exc.code == "object_backups_malformed",
            )


# --- C / D ------------------------------------------------------------------------------------

ENV = {"SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"}


def reader(outcome: BaseException | None):
    def read(environ: Any, org: uuid.UUID) -> None:
        if outcome is not None:
            raise outcome

    return read


def section_c() -> None:
    saved = effect_gate.GATE_READER
    try:
        effect_gate.GATE_READER = reader(store.EffectsPausedAfterRestore([RID]))
        check(
            "C: a held organisation is BLOCKED with the pause code",
            effect_gate.restore_hold_block(ENV, ORG)
            == {"status": "BLOCKED", "code": CODE, "launched": False},
        )
        effect_gate.GATE_READER = reader(RuntimeError("down"))
        check(
            "C: an unreadable hold table is BLOCKED `effect_hold_unreadable`",
            effect_gate.restore_hold_block(ENV, ORG)
            == {"status": "BLOCKED", "code": "effect_hold_unreadable", "launched": False},
        )
        for down in (
            OperationalError("s", {}, Exception("x")),
            InterfaceError("s", {}, Exception("x")),
        ):
            effect_gate.GATE_READER = reader(down)
            check(
                f"C: an unreachable database ({type(down).__name__}) is BLOCKED `store_unavailable`",
                effect_gate.restore_hold_block(ENV, ORG)
                == {"status": "BLOCKED", "code": "store_unavailable", "launched": False},
            )
        effect_gate.GATE_READER = reader(None)
        check("C: a released organisation passes", effect_gate.restore_hold_block(ENV, ORG) is None)
        effect_gate.GATE_READER = reader(store.EffectsPausedAfterRestore([RID]))
        check(
            "C: no database url means no hold to read",
            effect_gate.restore_hold_block({}, ORG) is None,
        )
    finally:
        effect_gate.GATE_READER = saved


def run_cli(target: Any, argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = target(argv, env)
    return code, out.getvalue() + err.getvalue()


def section_d() -> None:
    from workers.deploy.__main__ import main as deploy_main
    from workers.evaluation.__main__ import main as evaluation_main
    from workers.training.__main__ import main as training_main

    o, p, u = str(ORG), str(uuid.uuid4()), str(uuid.uuid4())
    cases = {
        "device-lease provision": (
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
        ),
        "training-job run": (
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
        ),
        "byoc-kubernetes submit": (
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
        ),
        "serving start": (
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
        ),
        "serving register": (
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
        ),
        "run-development-suite": (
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
        ),
    }
    saved = effect_gate.GATE_READER
    try:
        effect_gate.GATE_READER = reader(store.EffectsPausedAfterRestore([RID]))
        for name, (target, argv) in cases.items():
            code, output = run_cli(target, argv, {**ENV, "SOVRA_EVAL_WORKER_ID": "w"})
            doc: dict[str, Any] = next(
                (json.loads(line) for line in output.splitlines() if line.startswith("{")), {}
            )
            check(
                f"D: {name} is BLOCKED {CODE}, exit 3, nothing launched",
                code == 3 and doc.get("code") == CODE and doc.get("launched") is False,
            )
        effect_gate.GATE_READER = reader(None)
        for name, (target, argv) in cases.items():
            code, output = run_cli(target, argv, {**ENV, "SOVRA_EVAL_WORKER_ID": "w"})
            check(f"D: {name} is not stopped by the gate once released", CODE not in output)
    finally:
        effect_gate.GATE_READER = saved


# --- E ----------------------------------------------------------------------------------------


class FakeResult:
    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return self.values


class FakeSession:
    def __init__(self, found: Any = None, rows: list[Any] | None = None) -> None:
        self.added: list[Any] = []
        self.flushed = 0
        self.found = found
        self.rows = rows or []
        self.statements: list[str] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        self.flushed += 1

    def execute(self, statement: Any) -> Any:
        self.statements.append(
            str(
                statement.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
        )
        found, rows = self.found, self.rows
        return SimpleNamespace(scalar_one_or_none=lambda: found, all=lambda: rows)


def section_e() -> None:
    seen: list[Any] = []
    real = store.execute_tenant_scoped
    try:

        def scoped(s: Any, o: Any, st: Any) -> FakeResult:
            seen.append((o, st))
            return FakeResult([RID])

        store.execute_tenant_scoped = scoped
        try:
            store.assert_effects_released(FakeSession(), TenantContext(organization_id=ORG))
            check("E: a held row raises", False)
        except store.EffectsPausedAfterRestore as exc:
            check(
                "E: a held row raises with the code and the restore id",
                exc.code == CODE and exc.restore_ids == (RID,) and str(exc) == CODE,
            )
        sql = str(
            seen[0][1].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        check(
            "E: the statement is scoped to this organisation and to `held`",
            f"organization_id = '{ORG}'" in sql and "state = 'held'" in sql and seen[0][0] == ORG,
        )
        store.execute_tenant_scoped = lambda s, o, st: FakeResult([])
        check(
            "E: no held row passes",
            store.assert_effects_released(FakeSession(), TenantContext(organization_id=ORG))
            is None,
        )
    finally:
        store.execute_tenant_scoped = real
    session = FakeSession()
    a, b = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    done = store.hold_organizations(session, RID, [b, a, b], actor="op")
    check(
        "E: hold_organizations inserts one `held` row per distinct organisation, sorted, and flushes",
        done == [a, b]
        and [r.organization_id for r in session.added] == [a, b]
        and all(
            r.state == "held" and r.restore_id == RID and r.created_by == "op"
            for r in session.added
        )
        and session.flushed == 1,
    )
    try:
        store.hold_organizations(FakeSession(), RID, [], actor="op")
        check("E: an empty organisation list is refused", False)
    except ValueError:
        check("E: an empty organisation list is refused", True)
    row = SimpleNamespace(state="held", released_at=None, released_by=None)
    session = FakeSession(found=row)
    check(
        "E: release_hold moves a held row to released with actor and time",
        store.release_hold(session, RID, ORG, actor="op") is True
        and row.state == "released"
        and row.released_by == "op"
        and row.released_at is not None
        and session.flushed == 1,
    )
    sql = session.statements[0]
    check(
        "E: release_hold selects only this organisation's `held` row of this restore",
        f"organization_id = '{ORG}'" in sql
        and f"restore_id = '{RID}'" in sql
        and "state = 'held'" in sql,
    )
    rows = [(ORG, RID, "held"), (uuid.uuid4(), RID, "released")]
    listed = FakeSession(rows=rows)
    holds = store.holds_for(listed, RID)
    check(
        "E: holds_for reads one restore id, ordered by organisation, as HoldRow",
        [(h.organization_id, h.restore_id, h.state) for h in holds] == rows
        and f"restore_id = '{RID}'" in listed.statements[0]
        and "ORDER BY restore_effect_holds.organization_id" in listed.statements[0],
    )
    check(
        "E: release_hold of nothing held is False",
        store.release_hold(FakeSession(), RID, ORG, actor="op") is False,
    )


# --- F ----------------------------------------------------------------------------------------


def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check(f"F: alembic {action} --sql exits 0 ({result.stderr[-200:]})", result.returncode == 0)
    return result.stdout


def section_f() -> None:
    up = alembic_sql("upgrade", "0072_checkpoint_publications:0074_restore_effect_holds")
    up = up[
        up.find("-- Running upgrade 0072_checkpoint_publications -> 0074_restore_effect_holds") :
    ]
    down = alembic_sql("downgrade", "0074_restore_effect_holds:0072_checkpoint_publications")
    flat = " ".join(up.split())
    for line in (
        "id UUID DEFAULT gen_random_uuid() NOT NULL,",
        "organization_id UUID NOT NULL,",
        "restore_id UUID NOT NULL,",
        "state VARCHAR(16) DEFAULT 'held' NOT NULL,",
        "released_at TIMESTAMP WITH TIME ZONE,",
        "released_by VARCHAR(200),",
        "CONSTRAINT uq_restore_effect_holds_org_restore UNIQUE (organization_id, restore_id)",
        "CONSTRAINT ck_restore_effect_holds_state CHECK (state IN ('held', 'released'))",
        "FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT",
    ):
        check(f"F: upgrade declares {line[:60]}", line in flat)
    check(
        "F: sovra_app holds SELECT only",
        'GRANT SELECT ON restore_effect_holds TO "sovra_app"' in up
        and "GRANT INSERT" not in up
        and "GRANT UPDATE" not in up
        and "GRANT ALL" not in up
        and "GRANT DELETE" not in up,
    )
    check(
        "F: ENABLE and FORCE row-level security with one tenant policy",
        "ALTER TABLE restore_effect_holds ENABLE ROW LEVEL SECURITY" in up
        and "ALTER TABLE restore_effect_holds FORCE ROW LEVEL SECURITY" in up
        and up.count("CREATE POLICY") == 1
        and "tenant_isolation" in up
        and "USING (true)" not in up,
    )
    check(
        "F: the guard refuses every DELETE, a non-held insert and any update but held to released",
        "TG_OP = 'DELETE'" in flat
        and "restore_effect_hold_immutable" in flat
        and "NEW.state <> 'held'" in flat
        and "OLD.state <> 'held' OR NEW.state <> 'released'" in flat,
    )
    check(
        "F: the guard pins the identity columns",
        all(
            f"NEW.{c} IS DISTINCT FROM OLD.{c}" in flat
            for c in ("id", "organization_id", "restore_id", "created_by", "created_at")
        ),
    )
    check(
        "F: the downgrade refuses while a hold is held",
        "state = 'held'" in down
        and "restore_effect_holds_held" in down
        and "DROP TABLE restore_effect_holds" in down,
    )


def section_g() -> None:
    """`_read_gate` end to end against doubles for the engine, the tenant session and the gate."""
    import packages.security.boundary_database as boundary
    import sqlalchemy.orm as orm

    import app.auth.tenant_isolation_query_guards as guards
    import app.db.tenant_context as tenant_context

    calls: list[Any] = []
    engines: list[Any] = []

    class Engine:
        def dispose(self) -> None:
            calls.append(("dispose",))

    def run(outcome: BaseException | None) -> BaseException | None:
        calls.clear()
        engine = Engine()
        engines[:] = [engine]

        @contextlib.contextmanager
        def scoped(factory: Any, context: Any) -> Any:
            calls.append(("session", factory, context))
            yield "session"

        def gate(session: Any, context: Any) -> None:
            calls.append(("gate", session, context))
            if outcome is not None:
                raise outcome

        def make_engine(url: str, **kw: Any) -> Engine:
            calls.append(("engine", url, kw))
            return engine

        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (boundary, "create_platform_engine", make_engine),
                (guards, "install_tenant_pool_reset_guard", lambda e: calls.append(("guard", e))),
                (orm, "sessionmaker", lambda bind: ("factory", bind)),
                (tenant_context, "tenant_scoped_session_for", scoped),
                (store, "assert_effects_released", gate),
            ):
                stack.enter_context(mock.patch.object(target, name, value))
            try:
                effect_gate._read_gate({"SOVRA_DATABASE_URL": "postgresql+psycopg://u:p@h/d"}, ORG)
            except BaseException as exc:  # noqa: BLE001
                return exc
        return None

    err = run(None)
    kinds = [c[0] for c in calls]
    check(
        "G: the gate engine is built from the url with a 5 s connect and statement bound",
        err is None
        and calls[0][1] == "postgresql+psycopg://u:p@h/d"
        and calls[0][2]
        == {"connect_args": {"connect_timeout": 5, "options": "-c statement_timeout=5000"}},
    )
    check(
        "G: engine, guard, tenant session, gate, dispose - in that order",
        kinds == ["engine", "guard", "session", "gate", "dispose"],
    )
    check(
        "G: the guard and the session factory are bound to the gate engine",
        calls[1][1] is engines[0] and calls[2][1] == ("factory", engines[0]),
    )
    check(
        "G: the session is scoped to this organisation and the gate is given that session and context",
        calls[2][2].organization_id == ORG
        and calls[3][1] == "session"
        and calls[3][2] is calls[2][2],
    )
    err = run(store.EffectsPausedAfterRestore([RID]))
    check(
        "G: a held organisation raises out of the gate and the engine is still disposed",
        isinstance(err, store.EffectsPausedAfterRestore) and calls[-1] == ("dispose",),
    )


def section_h() -> None:
    """The psql helpers against a recorded `postgres_backup._run`."""
    commands: list[list[str]] = []

    def fake(stdout: str, returncode: int = 0, stderr: str = ""):
        def run(cmd: list[str], **kw: Any) -> Any:
            commands.append(cmd)
            return SimpleNamespace(
                returncode=returncode, stdout=stdout.encode(), stderr=stderr.encode()
            )

        return mock.patch.object(ra.pgb, "_run", run)

    dsn = "postgresql+psycopg://u:p@h/d"
    with fake("\nx|y\n z|w\n\n"):
        rows = ra._psql(dsn, "SELECT 1")
    check(
        "H: _psql runs psql with the libpq url, ON_ERROR_STOP and -tAc, and splits rows on `|`, trimming only newlines",
        rows == [["x", "y"], [" z", "w"]]
        and commands[-1]
        == ["psql", "postgresql://u:p@h/d", "-q", "-v", "ON_ERROR_STOP=1", "-tAc", "SELECT 1"],
    )
    with fake(""):
        check("H: no output is no rows", ra._psql(dsn, "SELECT 1") == [])
    with fake("", returncode=2, stderr="  boom \n"):
        try:
            ra._psql(dsn, "SELECT 1")
            check("H: a failing psql is refused", False)
        except ra.RestoreAutomationError as exc:
            check(
                "H: a failing psql is `restore_sql_failed` with its trimmed error",
                exc.code == "restore_sql_failed" and str(exc) == "restore_sql_failed: boom",
            )

    def refused(fn: Any, out: str) -> str | None:
        with fake(out):
            try:
                fn(dsn)
            except ra.RestoreAutomationError as exc:
                return exc.code
        return None

    with fake("true\n"):
        check("H: a bypass-RLS role passes", ra.assert_restore_role(dsn) is None)
    check(
        "H: a role that cannot bypass RLS is refused",
        refused(ra.assert_restore_role, "false\n") == "restore_role_cannot_bypass_rls",
    )
    check(
        "H: an unknown role is refused",
        refused(ra.assert_restore_role, "") == "restore_role_cannot_bypass_rls",
    )
    with fake("0\n"):
        check("H: an empty database is clean", ra.assert_clean_target(dsn) is None)
    check(
        "H: a database with tables is refused",
        refused(ra.assert_clean_target, "3\n") == "target_not_clean",
    )
    check(
        "H: an unreadable table count is refused",
        refused(ra.assert_clean_target, "") == "target_not_clean",
    )
    with fake("2\n"):
        count = ra.hold_every_organization(dsn, RID)
    sql = commands[-1][-1]
    check(
        "H: hold_every_organization is one INSERT ... SELECT of every organisation as `held` for this restore id, returning the count",
        count == 2
        and sql.count("INSERT INTO restore_effect_holds") == 1
        and "FROM organizations" in sql
        and f"'{RID}'::uuid" in sql
        and "'held'" in sql
        and f"'{ra.HOLD_ACTOR}'" in sql
        and "RETURNING" in sql,
    )
    with fake("5\n"):
        check("H: organization_count reads the count", ra.organization_count(dsn) == 5)
    with fake("o1|held\no2|released\n"):
        holds = ra.read_holds(dsn, RID)
    check(
        "H: read_holds returns each organisation and state of this restore id, ordered",
        holds
        == [
            {"organization_id": "o1", "state": "held"},
            {"organization_id": "o2", "state": "released"},
        ]
        and f"restore_id = '{RID}'::uuid" in commands[-1][-1]
        and "ORDER BY organization_id" in commands[-1][-1],
    )
    with fake("a\nb\n"):
        check(
            "H: organization_ids lists every organisation id",
            ra.organization_ids(dsn) == ["a", "b"],
        )


def section_i() -> None:
    """The result document, the bucket restorer and the command line."""
    log: list[str] = []
    p = ports(log)
    result = run_restore(p)
    check(
        "I: the result document names the status, restore id, counts and the database backup id",
        result
        == {
            "status": "RESTORED_PAUSED",
            "restore_id": str(RID),
            "organizations": 2,
            "held": 2,
            "object_restores": 2,
            "database_backup_id": "b",
        },
    )
    import object_storage_backup as osb

    seen: list[Any] = []

    class Store:
        def __init__(self, client: Any, bucket: str) -> None:
            self.client, self.bucket = client, bucket

    def restore_objects(backup: Any, dest: Any, backup_id: str, **kw: Any) -> str:
        seen.append((backup.bucket, dest.bucket, backup_id, kw))
        return "restored"

    with (
        mock.patch.object(osb, "_client_from_env", lambda: "client"),
        mock.patch.object(osb, "S3ObjectStore", Store),
        mock.patch.object(osb, "restore_backup", restore_objects),
    ):
        runner = ra._object_restorer(SimpleNamespace(target_bucket="t", restore_bucket="r"))
        out1 = runner("org-1", {"backup_id": "b1", "manifest_sha256": "m1"})
        runner("org-2", {"backup_id": "b2"})
    check(
        "I: each organisation is restored from the backup bucket into the clean bucket with its own backup id, organisation and manifest digest",
        out1 == "restored"
        and seen[0]
        == ("t", "r", "b1", {"organization_id": "org-1", "expected_manifest_sha256": "m1"})
        and seen[1]
        == ("t", "r", "b2", {"organization_id": "org-2", "expected_manifest_sha256": None}),
    )

    def cli(argv: list[str], **patches: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            for target, name, value in patches.get("patch", []):
                stack.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = ra.main(argv)
        return code, out.getvalue(), err.getvalue()

    holds = [{"organization_id": "o", "state": "held"}]
    code, out, _ = cli(
        ["restore-status", "--dsn", "d", "--restore-id", str(RID)],
        patch=[(ra, "read_holds", lambda dsn, rid: holds if (dsn, rid) == ("d", RID) else [])],
    )
    check(
        "I: restore-status prints the holds of that restore id and exits 0",
        code == 0 and json.loads(out) == {"restore_id": str(RID), "holds": holds},
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        backups = Path(tmp) / "o.json"
        org = str(uuid.uuid4())
        backups.write_text(json.dumps({org: {"backup_id": "b"}}), encoding="utf-8")
        captured: dict[str, Any] = {}

        def fake_restore(**kw: Any) -> dict[str, Any]:
            captured.update(kw)
            return {"status": "RESTORED_PAUSED"}

        argv = [
            "restore",
            "--dsn",
            "d",
            "--backup-file",
            "bf",
            "--metadata-file",
            "mf",
            "--database-name",
            "n",
            "--object-backups",
            str(backups),
            "--target-bucket",
            "t",
            "--restore-bucket",
            "r",
        ]
        patches = [
            (ra, "restore", fake_restore),
            (ra, "_object_restorer", lambda args: "restorer"),
            (ra.pgb, "required_env", lambda name: "key"),
        ]
        code, out, _ = cli(argv, patch=patches)
        check(
            "I: restore passes the dsn, files, database name, key, parsed object backups, a fresh restore id and the bucket restorer",
            code == 0
            and json.loads(out) == {"status": "RESTORED_PAUSED"}
            and captured["dsn"] == "d"
            and captured["backup_file"] == Path("bf")
            and captured["metadata_file"] == Path("mf")
            and captured["database_name"] == "n"
            and captured["encryption_key"] == "key"
            and captured["object_backups"] == {org: {"backup_id": "b"}}
            and isinstance(captured["restore_id"], uuid.UUID)
            and captured["ports"].restore_objects == "restorer",
        )

        def refuse(**kw: Any) -> Any:
            raise ra.RestoreAutomationError("target_not_clean", "x")

        code, out, err = cli(argv, patch=[*patches[1:], (ra, "restore", refuse)])
        doc = json.loads(err)
        check(
            "I: a refusal prints BLOCKED with its code on stderr and exits 3",
            code == 3
            and out == ""
            and doc["status"] == "BLOCKED"
            and doc["code"] == "target_not_clean",
        )

        def broken(**kw: Any) -> Any:
            raise ra.pgb.BackupError("bad")

        code, _, err = cli(argv, patch=[*patches[1:], (ra, "restore", broken)])
        check(
            "I: a backup error is BLOCKED `restore_failed`",
            code == 3 and json.loads(err)["code"] == "restore_failed",
        )
    check(
        "I: a sibling process pins the hold actor",
        ra.HOLD_ACTOR == "restore-operator" and ra.TABLE == "restore_effect_holds",
    )


def section_j() -> None:
    """`_restore_hold` of the deploy worker puts apps/api on the path once."""
    import workers.deploy.__main__ as deploy

    api = str(ROOT / "apps" / "api")
    saved = list(sys.path)
    try:
        sys.path[:] = [x for x in sys.path if x != api]
        saved_reader = effect_gate.GATE_READER
        effect_gate.GATE_READER = reader(None)
        try:
            deploy._restore_hold(ENV, ORG)
            first = sys.path.count(api), sys.path[0] == api
            deploy._restore_hold(ENV, ORG)
            second = sys.path.count(api)
        finally:
            effect_gate.GATE_READER = saved_reader
    finally:
        sys.path[:] = saved
    check(
        "J: the deploy gate puts apps/api first on the path, once",
        first == (1, True) and second == 1,
    )


def main() -> None:
    for section in (
        section_a,
        section_b,
        section_c,
        section_d,
        section_e,
        section_f,
        section_g,
        section_h,
        section_i,
        section_j,
    ):
        section()
    if FAILURES:
        print(f"FTF-1603-P1: {len(FAILURES)} failed")
        sys.exit(1)
    print("FTF-1603-P1: all passed")


if __name__ == "__main__":
    main()
