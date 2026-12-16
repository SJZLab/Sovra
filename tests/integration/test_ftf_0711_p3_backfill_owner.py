#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0711-P3 (P2-A2, from the FTF-0711-P2 certification) -- migration 0067's backfill and its
downgrade run as a table OWNER that is NOSUPERUSER NOBYPASSRLS, on PostgreSQL 16.

CI's migration role (`sovra_migrate`, the service container's POSTGRES_USER) is a superuser, and a
superuser bypasses row-level security: 0067's transaction-scoped FORCE lift was then proven only by
its text. Here a throwaway database is copied from the migrated one and taken down to 0065 by that role, legacy rows of two
organizations are stored, and the table, its guard function and the alembic version row are handed
to a fresh owner that is neither superuser nor BYPASSRLS. That owner then runs 0067 and its
downgrade itself.

  - O0 the owner is NOSUPERUSER NOBYPASSRLS and owns the table; with FORCE on and no tenant set it
    sees none of the stored rows, and 0067's backfill statement run WITHOUT the lift (rolled back)
    updates none of them: the lift is what makes the backfill reach the rows.
  - O1 `alembic upgrade 0067_training_metric_attempts` as that owner succeeds; every legacy row has
    an attempt, one attempt per (organization, job, generation), in both organizations; no row is
    lost; row-level security is enabled and FORCED afterwards, and the owner again sees no row.
  - O2 with a second attempt (and its `end` row) stored for one generation, `alembic downgrade
    0065_training_run_metrics` as that owner succeeds; per (organization, job, generation) only the
    attempt recorded last is kept, no `end` row is left, FORCE is on, and the owner sees no row.

Requires SOVRA_DATABASE_URL: a SUPERUSER migration role (CI's `sovra_migrate`). The proof brings
that database to head, copies it (CREATE DATABASE ... TEMPLATE), works only in the copy and drops
the copy and its owner role at the end.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0711_p3_backfill_owner.py
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = ("apps.api.alembic.versions.0067_training_metric_attempts",)

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection, make_url  # noqa: E402

CID = "FTF-0711-P3"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "training_run_metrics"
GUARD = "training_run_metrics_guard"
R0065 = "0065_training_run_metrics"
R0067 = "0067_training_metric_attempts"
# Each alembic subprocess carries its own bound (a hung migration fails the proof, never waits).
ALEMBIC_SECONDS = 300


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def alembic(args: list[str], url: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["SOVRA_DATABASE_URL"] = url
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=ALEMBIC_SECONDS,
    )


@contextmanager
def connect(url: str) -> Iterator[Connection]:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            yield conn
    finally:
        engine.dispose()


def _train(
    org: uuid.UUID, project: uuid.UUID, job: uuid.UUID, gen: int, step: int, lease: uuid.UUID
) -> dict[str, Any]:
    return {
        "o": org,
        "p": project,
        "j": job,
        "g": gen,
        "k": 1,
        "s": step,
        "d": 0,
        "l": lease,
        "h": "holder-m0",
        "f": 1,
        "ep": step / 10,
        "lo": 1.0 / step,
        "lr": 0.0001,
        "gn": 0.5,
        "tt": 64 * step,
        "el": None,
        "pm": None,
    }


def _eval(
    org: uuid.UUID, project: uuid.UUID, job: uuid.UUID, gen: int, step: int, lease: uuid.UUID
) -> dict[str, Any]:
    return {
        "o": org,
        "p": project,
        "j": job,
        "g": gen,
        "k": 2,
        "s": step,
        "d": 0,
        "l": lease,
        "h": "holder-m0",
        "f": 1,
        "ep": None,
        "lo": None,
        "lr": None,
        "gn": None,
        "tt": None,
        "el": 0.75,
        "pm": None,
    }


COLUMNS = (
    "organization_id, project_id, job_id, publication_generation, kind, step, device_index, "
    "lease_id, holder_ref, fencing_epoch, epoch, loss, learning_rate, grad_norm, "
    "trainable_tokens, eval_loss, peak_memory_bytes"
)
VALUES = ":o, :p, :j, :g, :k, :s, :d, :l, :h, :f, :ep, :lo, :lr, :gn, :tt, :el, :pm"


def seed(
    conn: Connection, rows: list[dict[str, Any]], extra_cols: str = "", extra_vals: str = ""
) -> None:
    """Stores rows as the superuser with triggers and foreign-key checks off for this session
    (`session_replication_role = replica`): the legacy rows stand for 0065-era writes; only the
    table's CHECK constraints apply."""
    conn.execute(text("SET session_replication_role = replica"))
    try:
        for row in rows:
            conn.execute(
                text(f"INSERT INTO {TABLE} ({COLUMNS}{extra_cols}) VALUES ({VALUES}{extra_vals})"),
                row,
            )
    finally:
        conn.execute(text("SET session_replication_role = origin"))


def forced(conn: Connection) -> bool:
    return bool(
        conn.execute(
            text(
                "SELECT relforcerowsecurity AND relrowsecurity FROM pg_class "
                "WHERE relname = :t AND relkind = 'r'"
            ),
            {"t": TABLE},
        ).scalar()
    )


def main() -> None:
    admin_url = os.environ.get("SOVRA_DATABASE_URL")
    if not admin_url:
        print(f"FAIL [{CID}] SOVRA_DATABASE_URL (a superuser migration role) is required")
        sys.exit(1)
    suffix = secrets.token_hex(4)
    database = f"sovra_m0_owner_{suffix}"
    owner = f"sovra_m0_owner_{suffix}"
    password = secrets.token_hex(16)
    base = make_url(admin_url)
    with connect(admin_url) as conn:
        is_super = conn.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ).scalar()
        if not is_super:
            print(
                f"FAIL [{CID}] SOVRA_DATABASE_URL must be a superuser role (it creates the owner role and seeds with replica mode)"
            )
            sys.exit(1)
    # Roles are cluster-wide and 0001 creates `sovra_app`, so a second database cannot be migrated
    # from nothing: the source database is brought to head (a no-op where it already is) and
    # copied, and the copy is taken down to 0065 by name (never by pinning head).
    done = alembic(["upgrade", "head"], admin_url)
    if done.returncode != 0:
        print(
            f"FAIL [{CID}] setup: `alembic upgrade head` on the source database\n{done.stderr[-1500:]}"
        )
        sys.exit(1)
    # CREATE / DROP DATABASE run from the maintenance database: a template must have no session.
    maintenance = base.set(database="postgres").render_as_string(hide_password=False)
    with connect(maintenance) as conn:
        conn.execute(text(f'CREATE DATABASE "{database}" TEMPLATE "{base.database}"'))
        conn.execute(
            text(
                f'CREATE ROLE "{owner}" LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE '
                f"PASSWORD '{password}'"
            )
        )
    db_admin = base.set(database=database).render_as_string(hide_password=False)
    db_owner = base.set(database=database, username=owner, password=password).render_as_string(
        hide_password=False
    )
    try:
        run(db_admin, db_owner, owner)
    finally:
        with connect(maintenance) as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{owner}"'))
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} 0067's backfill and downgrade as a NOSUPERUSER NOBYPASSRLS owner: all {CHECKS[0]} checks passed"
    )


def run(db_admin: str, db_owner: str, owner: str) -> None:
    done = alembic(["downgrade", R0065], db_admin)
    check(
        f"setup: `alembic downgrade {R0065}` of the copy as the migration role\n{done.stderr[-1500:]}",
        done.returncode == 0,
    )
    if done.returncode != 0:
        return
    with connect(db_admin) as conn:
        # The copy's own rows (other proofs' runs) are not this proof's legacy rows.
        conn.execute(text(f"TRUNCATE {TABLE}"))

    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    proj_a, proj_b = uuid.uuid4(), uuid.uuid4()
    job_a, job_b = uuid.uuid4(), uuid.uuid4()
    lease_a, lease_b = uuid.uuid4(), uuid.uuid4()
    legacy = [
        _train(org_a, proj_a, job_a, 1, 1, lease_a),
        _train(org_a, proj_a, job_a, 1, 2, lease_a),
        _eval(org_a, proj_a, job_a, 1, 2, lease_a),
        _train(org_a, proj_a, job_a, 2, 1, lease_a),
        _train(org_b, proj_b, job_b, 1, 1, lease_b),
        _eval(org_b, proj_b, job_b, 1, 1, lease_b),
    ]
    with connect(db_admin) as conn:
        seed(conn, legacy)
        conn.execute(text(f'ALTER TABLE {TABLE} OWNER TO "{owner}"'))
        conn.execute(text(f'ALTER FUNCTION {GUARD}() OWNER TO "{owner}"'))
        conn.execute(text(f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner}"'))
        conn.execute(text(f'GRANT SELECT, UPDATE ON alembic_version TO "{owner}"'))
        stored = conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
        attrs = conn.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": owner}
        ).one()
        table_owner = conn.execute(
            text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = :t AND relkind = 'r'"
            ),
            {"t": TABLE},
        ).scalar()
    check(
        f"setup: the 6 legacy rows of two organizations are stored ({stored})",
        stored == len(legacy),
    )
    check(
        f"O0 the owner is NOSUPERUSER NOBYPASSRLS ({tuple(attrs)})", tuple(attrs) == (False, False)
    )
    check(f"O0 ...and owns {TABLE} ({table_owner})", table_owner == owner)

    with connect(db_owner) as conn:
        seen = conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
        check(
            f"O0 with FORCE on and no tenant set, the owner sees none of the rows ({seen})",
            seen == 0,
        )
        # The backfill without the lift, rolled back: it reaches no row.
        r0067 = _load_0067()
        conn.execute(text("BEGIN"))
        try:
            conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN attempt_id uuid"))
            unlifted = conn.execute(text(r0067.BACKFILL)).rowcount
        finally:
            conn.execute(text("ROLLBACK"))
        check(
            f"O0 0067's backfill WITHOUT the FORCE lift updates no row as this owner ({unlifted})",
            unlifted == 0,
        )

    done = alembic(["upgrade", R0067], db_owner)
    check(
        f"O1 `alembic upgrade {R0067}` as the NOSUPERUSER NOBYPASSRLS owner succeeds\n{done.stderr[-1500:]}",
        done.returncode == 0,
    )
    if done.returncode != 0:
        return
    with connect(db_admin) as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        rows = conn.execute(
            text(f"SELECT organization_id, job_id, publication_generation, attempt_id FROM {TABLE}")
        ).all()
        is_forced = forced(conn)
    check(f"O1 ...the database is at {R0067} ({version})", version == R0067)
    check(f"O1 no legacy row is lost ({len(rows)})", len(rows) == len(legacy))
    check(
        "O1 every legacy row has an attempt", rows and all(r.attempt_id is not None for r in rows)
    )
    groups: dict[tuple[Any, Any, Any], set[Any]] = {}
    for r in rows:
        groups.setdefault((r.organization_id, r.job_id, r.publication_generation), set()).add(
            r.attempt_id
        )
    check(
        f"O1 one attempt per (organization, job, generation), three groups across both organizations ({ {k[2]: len(v) for k, v in groups.items()} })",
        len(groups) == 3 and all(len(v) == 1 for v in groups.values()),
    )
    check(
        "O1 the three groups' attempts are distinct",
        len({a for v in groups.values() for a in v}) == 3,
    )
    check(
        "O1 both organizations' rows were backfilled",
        {k[0] for k in groups} == {org_a, org_b},
    )
    check("O1 after the upgrade row-level security is enabled and FORCED", is_forced)
    with connect(db_owner) as conn:
        seen = conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
    check(f"O1 ...and the owner again sees no row ({seen})", seen == 0)

    # A second attempt of org A / job A / generation 1, recorded later, with its `end` row.
    first = next(iter(groups[(org_a, job_a, 1)]))
    second = uuid.uuid4()
    later = [
        {**_train(org_a, proj_a, job_a, 1, 1, lease_a), "a": second},
        {**_train(org_a, proj_a, job_a, 1, 2, lease_a), "a": second},
        {
            **_train(org_a, proj_a, job_a, 1, 2, lease_a),
            "a": second,
            "k": 4,
            "ep": None,
            "lo": None,
            "lr": None,
            "gn": None,
            "tt": None,
        },
    ]
    with connect(db_admin) as conn:
        seed(conn, later, ", attempt_id, recorded_at", ", :a, now() + interval '1 hour'")
    done = alembic(["downgrade", R0065], db_owner)
    check(
        f"O2 `alembic downgrade {R0065}` as the NOSUPERUSER NOBYPASSRLS owner succeeds\n{done.stderr[-1500:]}",
        done.returncode == 0,
    )
    with connect(db_admin) as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        kept = conn.execute(
            text(
                f"SELECT kind, count(*) AS n FROM {TABLE} WHERE organization_id = :o AND job_id = :j "
                "AND publication_generation = 1 GROUP BY kind ORDER BY kind"
            ),
            {"o": org_a, "j": job_a},
        ).all()
        has_attempt = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = :t AND column_name = 'attempt_id'"
            ),
            {"t": TABLE},
        ).scalar()
        total = conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
        ends = conn.execute(text(f"SELECT count(*) FROM {TABLE} WHERE kind = 4")).scalar()
        is_forced = forced(conn)
    check(f"O2 ...the database is at {R0065} ({version})", version == R0065)
    check(
        f"O2 org A / job A / generation 1 keeps only the attempt recorded last: its two train rows, none of the first attempt's eval ({[tuple(k) for k in kept]}; first attempt {first})",
        [tuple(k) for k in kept] == [(1, 2)],
    )
    check(f"O2 no `end` row is left ({ends})", ends == 0)
    check(f"O2 the other groups' rows stay: 2 + 1 + 2 rows ({total})", total == 5)
    check(f"O2 attempt_id is dropped ({has_attempt})", has_attempt == 0)
    check("O2 after the downgrade row-level security is enabled and FORCED", is_forced)
    with connect(db_owner) as conn:
        seen = conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar()
    check(f"O2 ...and the owner sees no row ({seen})", seen == 0)


def _load_0067() -> Any:
    import importlib.machinery
    from types import ModuleType

    path = API_ROOT / "alembic" / "versions" / f"{R0067}.py"
    loader = importlib.machinery.SourceFileLoader("_sovra_0067_m0", str(path))
    module = ModuleType(loader.name)
    module.__file__ = loader.path
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


if __name__ == "__main__":
    main()
