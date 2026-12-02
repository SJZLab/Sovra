#!/bin/sh
# FTF-R008 -- one PostgreSQL cluster shared by the components, with a separate database, a
# separate least-privilege login role and a connection limit for each (Section 79.1: "Sharing a
# PostgreSQL cluster is allowed only with separate databases or supported schema boundaries,
# separate roles and tested connection/resource quotas").
#
# Run once by the image's entrypoint (docker-entrypoint-initdb.d), as the OS user `postgres` over
# the local socket. Every password is read from a Docker secret file under /run/secrets; none is
# in this repository, in the compose file or in an environment variable of this container. A
# missing or empty secret stops the init (set -e), so a role is never created without one.
#
# No role here is a superuser, can create databases or roles, or inherits another role. Each
# database is REVOKEd from PUBLIC and only its own role(s) get CONNECT, so a component role cannot
# open another component's database even where pg_hba.conf would let the packet through.
set -eu

secret() {
	value=$(cat "/run/secrets/$1")
	if [ -z "$value" ]; then
		echo "secret $1 is empty" >&2
		exit 1
	fi
	printf '%s' "$value"
}

role() { # role_name secret_name connection_limit
	psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres \
		-v role="$1" -v pw="$(secret "$2")" -v limit="$3" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'pw' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
  NOREPLICATION NOBYPASSRLS CONNECTION LIMIT :limit;
SQL
}

database() { # database owner [extra role allowed to connect]
	psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres \
		-v db="$1" -v owner="$2" -v extra="${3:-$2}" <<'SQL'
CREATE DATABASE :"db" OWNER :"owner";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO :"owner";
GRANT CONNECT ON DATABASE :"db" TO :"extra";
SQL
}

# The maintenance databases are closed to every component role.
psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres <<'SQL'
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
REVOKE ALL ON DATABASE template1 FROM PUBLIC;
SQL

# Factory: the migration owner and the non-owner app role the API runs as (FORCE RLS applies to it).
role factory_migrate sovra_db_factory_migrate 5
role factory_app sovra_db_factory_app 40
database factory factory_migrate factory_app

# Temporal: its default and visibility stores, one role (the schema tool and the server).
role temporal sovra_db_temporal 100
database temporal temporal
database temporal_visibility temporal

# MLflow: the tracking/registry backend and, separately, its built-in auth store (the two keep their
# own Alembic version tables and cannot share a database).
role mlflow sovra_db_mlflow 30
database mlflow mlflow
database mlflow_auth mlflow

# Argilla server and its background worker.
role argilla sovra_db_argilla 20
database argilla argilla
