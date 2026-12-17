"""FTF-R008-P1b -- the factory-migrate one-shot: the Factory's schema, then its runtime role.

Runs in the Factory image as the migration owner `factory_migrate` (the database's owner, with
CREATEROLE only; infra/internal/postgres/init-databases.sh):

1. `alembic upgrade head` (apps/api/alembic). Migration 0001 creates the API's runtime role
   `sovra_app` (NOSUPERUSER NOBYPASSRLS, not the table owner, so FORCE row-level security binds it)
   with the password from SOVRA_APP_DB_PASSWORD.
2. Grants `sovra_app` CONNECT on the factory database (it is REVOKEd from PUBLIC), sets its
   connection limit and re-applies its password, so a rotated secret takes effect on the next run.
   FTF-R008-P3c: the same for the two restricted roles migration 0069 creates with no password --
   `sovra_worker` (every worker process) and `sovra_upload_sweeper` (the upload sweeper) -- each
   from its own secret, so neither can authenticate until its placement supplies one.

Passwords come from Docker secret files and reach libpq through PGPASSWORD and the migration
through SOVRA_APP_DB_PASSWORD, never a URL, a file in the image or a log line. Any failure exits
non-zero, so the API (which waits for this job) never starts against an unmigrated database.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg import sql

APP_ROLE = "sovra_app"
APP_ROLE_CONNECTION_LIMIT = 40
# Each runtime role, its secret file and its connection limit (FTF-R008-P3c: the workers and the
# upload sweeper no longer share the API's role).
RUNTIME_ROLES = (
    (APP_ROLE, "sovra_db_sovra_app", APP_ROLE_CONNECTION_LIMIT),
    ("sovra_worker", "sovra_db_sovra_worker", 20),
    ("sovra_upload_sweeper", "sovra_db_sovra_upload_sweeper", 2),
)
DATABASE = "factory"
MIGRATION_OWNER = "factory_migrate"
# The database host: the compact placement's `postgres` service, or the organisation's provided
# PostgreSQL in INTERNAL_PRODUCTION (SOVRA_DB_HOST). TLS comes from libpq's own PGSSLMODE /
# PGSSLROOTCERT, which both alembic (psycopg) and the connection below read.
HOST = os.environ.get("SOVRA_DB_HOST", "postgres")
if not HOST:
    # Set but empty is a misconfiguration, never "use the default" (fail closed).
    raise SystemExit("SOVRA_DB_HOST is set but empty")
# Its port (SOVRA_DB_PORT): 5432 when unset; set but empty or not a number is refused.
PORT = os.environ.get("SOVRA_DB_PORT", "5432")
if not PORT.isdigit() or not 1 <= int(PORT) <= 65535:
    raise SystemExit("SOVRA_DB_PORT must be a port number")


def _secret(name: str) -> str:
    value = Path("/run/secrets", name).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"secret {name} is empty")
    return value


def main() -> int:
    env = dict(os.environ)
    env["PGPASSWORD"] = _secret("sovra_db_factory_migrate")
    env["SOVRA_APP_DB_PASSWORD"] = _secret("sovra_db_sovra_app")
    env["SOVRA_DATABASE_URL"] = f"postgresql+psycopg://{MIGRATION_OWNER}@{HOST}:{PORT}/{DATABASE}"
    api = Path(__file__).resolve().parents[3] / "apps/api"
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=api, env=env, check=False
    )
    if done.returncode != 0:
        print("factory-migrate: alembic upgrade failed", file=sys.stderr)
        return 1
    with psycopg.connect(
        host=HOST,
        port=int(PORT),
        dbname=DATABASE,
        user=MIGRATION_OWNER,
        password=env["PGPASSWORD"],
        autocommit=True,
    ) as conn:
        for name, secret_file, limit in RUNTIME_ROLES:
            role = sql.Identifier(name)
            password = _secret(secret_file)
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(DATABASE), role)
            )
            conn.execute(
                sql.SQL("ALTER ROLE {} CONNECTION LIMIT {}").format(role, sql.Literal(limit))
            )
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(role, sql.Literal(password)))
    roles = ", ".join(f"{name} (limit {limit})" for name, _, limit in RUNTIME_ROLES)
    print(f"factory-migrate: schema at head; may connect: {roles}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
