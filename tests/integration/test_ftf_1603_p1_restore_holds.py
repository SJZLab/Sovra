#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1603-P1 -- the restore effect hold on real PostgreSQL 16 (migration 0074
`restore_effect_holds`, its guard, CHECKs, privileges and row-level security), through
`apps/api/app/operations/effect_hold_store.py` as the restricted `sovra_app` role (the gate) and
as `sovra_restore_operator` (place and release).

  - H1 the gate, as `sovra_app`: with no hold `assert_effects_released` passes; once the operator
    places a hold it raises `effects_paused_after_restore`; another organization is not paused;
    after the release it passes again; a database that cannot be read is
    `effect_hold_unreadable`, never "released".
  - H2 privileges: `sovra_app` can SELECT and nothing else (INSERT, UPDATE and DELETE are refused by
    the database); the operator can INSERT and UPDATE only the three release columns and never
    DELETE; the owner's DELETE is still refused by the guard.
  - H3 the guard: a second release, a release that changes an identity column, an insert that is
    already released, and a revived (un-released) hold are each refused.
  - H4 row-level security: another organization cannot read a hold and cannot place one for this
    organization.
  - H5 the CHECKs: a half-released row and a malformed evidence digest are refused (guard off).
  - H6 the fault list (each applied inside a rolled-back owner transaction, then the same probe run
    again): the guard removed, the second-release clause removed, an allow-all policy, DELETE
    granted to `sovra_app`, INSERT granted to `sovra_app`, UPDATE granted to `sovra_app`. Each
    turns its probe RED.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_1603_p1_restore_holds.py
"""

from __future__ import annotations

import importlib.util
import io
import secrets
import sys
import uuid
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "apps.api.app.operations.effect_hold_store",
    "apps.api.alembic.versions.0074_restore_effect_holds",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_for_1603p1", "tests/integration/test_ftf_0803_p2_device_leases.py")
MIG = _load("mig0074_for_1603p1", "apps/api/alembic/versions/0074_restore_effect_holds.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.operations import effect_hold_store as eh  # noqa: E402

CID = "FTF-1603-P1"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "restore_effect_holds"
OPERATOR = "sovra_restore_operator"
EVIDENCE = "ab" * 32


def check(label: str, ok: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    if not ok:
        FAILURES.append(label)


def finish() -> None:
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")
    sys.exit(0)


class World:
    """Two organizations seeded as the migration owner, and the three connections to the database:
    the owner, `sovra_app` and the restore operator."""

    def __init__(self, owner: Engine, app: sessionmaker[Session], operator: sessionmaker[Session]):
        self.owner, self.app, self.operator = owner, app, operator
        self.tag = secrets.token_hex(4)
        self.org: dict[str, uuid.UUID] = {}
        with Session(owner) as s:
            for label in ("a", "b"):
                org = Organization(name=f"{label} 1603 {self.tag}", slug=f"{label}-1603-{self.tag}")
                s.add(org)
                s.flush()
                self.org[label] = org.id
            s.commit()

    def ctx(self, label: str) -> TenantContext:
        return TenantContext(organization_id=self.org[label])

    def place(self, label: str = "a", restore: uuid.UUID | None = None) -> uuid.UUID:
        restore = restore or uuid.uuid4()
        with tenant_scoped_session_for(self.operator, self.ctx(label)) as s:
            eh.place_hold(s, self.org[label], restore_id=restore, backup_id="b-1", actor="operator")
        return restore

    def release(self, label: str, restore: uuid.UUID) -> None:
        with tenant_scoped_session_for(self.operator, self.ctx(label)) as s:
            eh.release_hold(
                s, self.org[label], restore_id=restore, actor="operator", evidence_sha256=EVIDENCE
            )

    def gate(self, label: str) -> str | None:
        """The gate as `sovra_app`: None when released, else the refusal code."""
        try:
            with tenant_scoped_session_for(self.app, self.ctx(label)) as s:
                eh.assert_effects_released(s, self.org[label])
        except eh.EffectsPaused as exc:
            return exc.code
        return None


def refused(conn: Connection, sql: str, params: dict[str, Any] | None = None) -> bool:
    """The statement fails in its own savepoint (so the outer transaction is unharmed)."""
    nested = conn.begin_nested()
    try:
        conn.execute(text(sql), params or {})
    except DBAPIError:
        nested.rollback()
        return True
    nested.rollback()
    return False


def as_role(conn: Connection, role: str, label_org: uuid.UUID) -> None:
    conn.execute(text(f'SET LOCAL ROLE "{role}"'))
    conn.execute(
        text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(label_org)}
    )


def _insert_sql(org: uuid.UUID, restore: uuid.UUID) -> str:
    return (
        f"INSERT INTO {TABLE} (organization_id, restore_id, backup_id, created_by) "
        f"VALUES ('{org}', '{restore}', 'b-1', 'seed')"
    )


# ----------------------------------------------------------------------------------- probes
# Each probe takes the World and returns True when the protection HOLDS.


def probe_gate_pauses(w: World) -> bool:
    restore = w.place("a")
    held = w.gate("a") == "effects_paused_after_restore"
    other = w.gate("b") is None
    w.release("a", restore)
    return held and other and w.gate("a") is None


def probe_app_cannot_write(w: World) -> bool:
    restore = w.place("a")
    with w.owner.begin() as conn:
        granted = conn.execute(
            text(
                "SELECT has_table_privilege('sovra_app', :t, 'INSERT') OR has_table_privilege('sovra_app', :t, 'UPDATE') "
                "OR has_table_privilege('sovra_app', :t, 'DELETE') OR has_table_privilege('sovra_app', :t, 'TRUNCATE')"
            ),
            {"t": TABLE},
        ).scalar()
    with w.owner.begin() as conn:
        as_role(conn, "sovra_app", w.org["a"])
        writes = [
            refused(conn, _insert_sql(w.org["a"], uuid.uuid4())),
            refused(
                conn,
                f"UPDATE {TABLE} SET released_at = now(), released_by = 'x', release_evidence_sha256 = '{EVIDENCE}' "
                f"WHERE restore_id = '{restore}'",
            ),
            refused(conn, f"DELETE FROM {TABLE} WHERE restore_id = '{restore}'"),
        ]
    still = w.gate("a") == "effects_paused_after_restore"
    w.release("a", restore)
    return not granted and all(writes) and still


def probe_second_release_refused(w: World) -> bool:
    restore = w.place("a")
    w.release("a", restore)
    try:
        w.release("a", restore)
    except Exception:  # noqa: BLE001 -- ValueError(hold_not_active) or the guard's refusal
        pass
    with w.owner.begin() as conn:
        again = refused(
            conn,
            f"UPDATE {TABLE} SET released_by = 'second' WHERE organization_id = :o AND restore_id = :r",
            {"o": str(w.org["a"]), "r": str(restore)},
        )
        revive = refused(
            conn,
            f"UPDATE {TABLE} SET released_at = NULL, released_by = NULL, release_evidence_sha256 = NULL "
            "WHERE organization_id = :o AND restore_id = :r",
            {"o": str(w.org["a"]), "r": str(restore)},
        )
    return again and revive


def probe_no_delete(w: World) -> bool:
    restore = w.place("a")
    with w.owner.begin() as conn:
        by_owner = refused(conn, f"DELETE FROM {TABLE} WHERE restore_id = :r", {"r": str(restore)})
    with w.owner.begin() as conn:
        as_role(conn, OPERATOR, w.org["a"])
        by_operator = refused(
            conn, f"DELETE FROM {TABLE} WHERE restore_id = :r", {"r": str(restore)}
        )
    w.release("a", restore)
    return by_owner and by_operator


def probe_isolation(w: World) -> bool:
    restore = w.place("a")
    with tenant_scoped_session_for(w.app, w.ctx("b")) as s:
        seen = s.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
    with w.owner.begin() as conn:
        as_role(conn, OPERATOR, w.org["b"])
        cross = refused(conn, _insert_sql(w.org["a"], uuid.uuid4()))
    w.release("a", restore)
    return seen == 0 and cross


def probe_insert_not_released(w: World) -> bool:
    with w.owner.begin() as conn:
        as_role(conn, OPERATOR, w.org["a"])
        return refused(
            conn,
            f"INSERT INTO {TABLE} (organization_id, restore_id, backup_id, created_by, released_at, released_by, release_evidence_sha256) "
            f"VALUES ('{w.org['a']}', '{uuid.uuid4()}', 'b-1', 'seed', now(), 'x', '{EVIDENCE}')",
        )


def probe_identity_change(w: World) -> bool:
    restore = w.place("a")
    with w.owner.begin() as conn:
        bad = refused(
            conn,
            f"UPDATE {TABLE} SET backup_id = 'other', released_at = now(), released_by = 'x', release_evidence_sha256 = '{EVIDENCE}' "
            "WHERE restore_id = :r",
            {"r": str(restore)},
        )
    w.release("a", restore)
    return bad


# ------------------------------------------------------------------------------------ sections


def section_gate(w: World) -> None:
    check("H1 an organization with no hold is not paused", w.gate("a") is None)
    restore = w.place("a")
    check(
        "H1 a placed hold pauses its organization: effects_paused_after_restore",
        w.gate("a") == "effects_paused_after_restore",
    )
    check("H1 another organization is not paused by it", w.gate("b") is None)
    second = w.place("a")
    w.release("a", restore)
    check(
        "H1 releasing one of two holds leaves the organization paused",
        w.gate("a") == "effects_paused_after_restore",
    )
    w.release("a", second)
    check("H1 releasing every hold lifts the pause", w.gate("a") is None)
    with tenant_scoped_session_for(w.app, w.ctx("a")) as s:
        holds = eh.holds_of(s, w.org["a"])
    done = [h for h in holds if h.restore_id == restore]
    check(
        "H1 the status read-back shows the release, who released it and the evidence digest",
        len(done) == 1
        and done[0].released
        and done[0].released_by == "operator"
        and done[0].release_evidence_sha256 == EVIDENCE,
    )
    try:
        w.place("a", restore)
        dup = False
    except eh.EffectsPaused:
        dup = True
    check("H1 a hold for the same organization and restore id cannot be placed twice", dup)
    url = make_url(str(w.app.kw["bind"].url)).set(host="127.0.0.1", port=1)
    unreachable = sessionmaker(bind=create_engine(url, connect_args={"connect_timeout": 2}))
    try:
        eh.assert_effects_released_from_environment({}, w.org["a"], session_factory=unreachable)
        unreadable = None
    except eh.EffectHoldUnreadable as exc:
        unreadable = exc.code
    check(
        "H1 an unreachable database is effect_hold_unreadable, never 'released'",
        unreadable == "effect_hold_unreadable",
    )
    check(
        "H1 a worker with no database configured has no hold to read",
        eh.assert_effects_released_from_environment({}, w.org["a"]) is None,
    )


def section_privileges(w: World) -> None:
    check(
        "H2 sovra_app can read a hold but INSERT, UPDATE and DELETE are refused",
        probe_app_cannot_write(w),
    )
    with w.owner.begin() as conn:
        row = conn.execute(
            text(
                "SELECT has_table_privilege('sovra_app', :t, 'SELECT'), has_table_privilege('sovra_app', :t, 'INSERT'), "
                "has_table_privilege('sovra_app', :t, 'UPDATE'), has_table_privilege('sovra_app', :t, 'DELETE'), "
                "has_table_privilege(:op, :t, 'DELETE'), has_column_privilege(:op, :t, 'backup_id', 'UPDATE'), "
                "has_column_privilege(:op, :t, 'released_at', 'UPDATE')"
            ),
            {"t": TABLE, "op": OPERATOR},
        ).one()
    check(
        "H2 the privilege catalog: app SELECT only; operator may UPDATE released_at and never DELETE or backup_id",
        tuple(row) == (True, False, False, False, False, False, True),
    )
    check(
        "H2 neither the operator nor the owner can DELETE a hold (the guard refuses the owner too)",
        probe_no_delete(w),
    )


def section_guard(w: World) -> None:
    check("H3 a second release and a revived hold are refused", probe_second_release_refused(w))
    check("H3 an insert that is already released is refused", probe_insert_not_released(w))
    check("H3 a release that also changes an identity column is refused", probe_identity_change(w))


def section_isolation(w: World) -> None:
    check(
        "H4 another organization cannot read a hold and cannot place one for this organization",
        probe_isolation(w),
    )
    with w.owner.begin() as conn:
        forced = conn.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": TABLE},
        ).one()
        policies = conn.execute(
            text("SELECT policyname, qual FROM pg_policies WHERE tablename = :t"), {"t": TABLE}
        ).all()
    check(
        "H4 row-level security is enabled and forced, with exactly one non-allow-all policy",
        tuple(forced) == (True, True)
        and len(policies) == 1
        and "true" != str(policies[0][1]).strip("() ").lower(),
    )


def section_checks(w: World) -> None:
    with w.owner.connect() as conn:  # never committed: the trigger is off only in this transaction
        conn.execute(text(f"ALTER TABLE {TABLE} DISABLE TRIGGER {MIG.GUARD}"))
        half = refused(
            conn,
            f"INSERT INTO {TABLE} (organization_id, restore_id, backup_id, created_by, released_at) "
            f"VALUES ('{w.org['a']}', '{uuid.uuid4()}', 'b-1', 'seed', now())",
        )
        bad_digest = refused(
            conn,
            f"INSERT INTO {TABLE} (organization_id, restore_id, backup_id, created_by, released_at, released_by, release_evidence_sha256) "
            f"VALUES ('{w.org['a']}', '{uuid.uuid4()}', 'b-1', 'seed', now(), 'x', 'NOT-A-DIGEST')",
        )
        empty_backup = refused(
            conn,
            f"INSERT INTO {TABLE} (organization_id, restore_id, backup_id, created_by) "
            f"VALUES ('{w.org['a']}', '{uuid.uuid4()}', '', 'seed')",
        )
    check(
        "H5 a half-released row, a malformed evidence digest and an empty backup id are each refused",
        half and bad_digest and empty_backup,
    )


def section_faults(w: World) -> None:
    """Each fault, applied in a rolled-back owner transaction: the same probe that is GREEN above
    turns RED."""
    guard_src = MIG.GUARD_SQL
    release_clause = "OR OLD.released_at IS NOT NULL OR NEW.released_at IS NULL"
    assert release_clause in guard_src
    faults: list[tuple[str, list[str], Callable[[World], bool]]] = [
        (
            "guard trigger removed",
            [f"DROP TRIGGER {MIG.GUARD} ON {TABLE}"],
            probe_second_release_refused,
        ),
        (
            "second-release clause removed",
            [
                guard_src.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                    release_clause, ""
                )
            ],
            probe_second_release_refused,
        ),
        (
            "guard's DELETE refusal removed",
            [
                guard_src.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                    "IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'restore_effect_hold_immutable' USING ERRCODE = '23514'; END IF; ",
                    "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; ",
                ),
                f'GRANT DELETE ON {TABLE} TO "{OPERATOR}"',
            ],
            probe_no_delete,
        ),
        (
            "allow-all policy",
            [f"CREATE POLICY allow_all ON {TABLE} FOR ALL USING (true) WITH CHECK (true)"],
            probe_isolation,
        ),
        (
            "INSERT granted to sovra_app",
            [f'GRANT INSERT ON {TABLE} TO "sovra_app"'],
            probe_app_cannot_write,
        ),
        (
            "UPDATE granted to sovra_app",
            [f'GRANT UPDATE ON {TABLE} TO "sovra_app"'],
            probe_app_cannot_write,
        ),
        (
            "DELETE granted to sovra_app",
            [f'GRANT DELETE ON {TABLE} TO "sovra_app"'],
            probe_app_cannot_write,
        ),
        (
            "insert already-released accepted",
            [
                guard_src.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                    "IF NEW.released_at IS NOT NULL OR NEW.released_by IS NOT NULL "
                    "OR NEW.release_evidence_sha256 IS NOT NULL THEN "
                    "RAISE EXCEPTION 'restore_effect_hold_release_refused' USING ERRCODE = '23514'; END IF; ",
                    "",
                )
            ],
            probe_insert_not_released,
        ),
        (
            "identity-column clause removed",
            [
                guard_src.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                    MIG._CHANGED + " OR OLD", "OLD"
                )
            ],
            probe_identity_change,
        ),
    ]
    for label, statements, probe in faults:
        green = probe(w)
        # The fault is applied in a transaction the probe's own connections cannot see, so it is
        # committed, probed and then undone explicitly.
        with w.owner.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
        try:
            red = not probe(w)
        finally:
            with w.owner.begin() as conn:
                restore_database(conn, MIG)
        check(
            f"H6 fault '{label}': its probe is GREEN unfaulted and RED with the fault"
            + ("" if green and red else f" (green={green}, red={red})"),
            green and red,
        )


def restore_database(conn: Connection, mig: Any) -> None:
    """Return the table to the migration's own definition after a fault."""
    conn.execute(text(f"DROP POLICY IF EXISTS allow_all ON {TABLE}"))
    for privilege in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(text(f'REVOKE {privilege} ON {TABLE} FROM "sovra_app"'))
    conn.execute(text(f'REVOKE DELETE ON {TABLE} FROM "{OPERATOR}"'))
    conn.execute(text(f"DROP TRIGGER IF EXISTS {mig.GUARD} ON {TABLE}"))
    conn.execute(text(f"DROP FUNCTION IF EXISTS {mig.GUARD}()"))
    conn.execute(text(mig.GUARD_SQL))
    conn.execute(
        text(
            f"CREATE TRIGGER {mig.GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
            f"FOR EACH ROW EXECUTE FUNCTION {mig.GUARD}()"
        )
    )


def _role_url(migration_url: str) -> str:
    return migration_url


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    owner = create_engine(migration_url)
    app = sessionmaker(bind=create_engine(p2._app_role_url(migration_url, app_password)))
    operator = sessionmaker(
        bind=create_engine(migration_url, connect_args={"options": f"-c role={OPERATOR}"})
    )
    world = World(owner, app, operator)
    section_gate(world)
    section_privileges(world)
    section_guard(world)
    section_isolation(world)
    section_checks(world)
    section_faults(world)
    finish()


if __name__ == "__main__":
    main()
