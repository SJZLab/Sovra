#!/bin/sh
# FTF-R008-P2a2b -- one-shot: create or upgrade the Temporal default and visibility schemas with the
# pinned admin-tools (Control-plane ruling GAP B: schema setup is an explicit step, never the
# development-only auto-setup image), the chart form of infra/internal/temporal/schema.sh. Connects
# as the `temporal` role (it owns exactly these two databases) to the provided PostgreSQL over TLS,
# the server's certificate and name verified against the provided CA. Idempotent.
set -eu
pw=$(cat /run/secrets/sovra_db_temporal)
[ -n "$pw" ] || { echo "secret sovra_db_temporal is empty" >&2; exit 1; }
# The password reaches temporal-sql-tool in its environment (SQL_PASSWORD), never on its command
# line (visible to every process in the container through /proc/<pid>/cmdline).
SQL_PASSWORD=$pw
export SQL_PASSWORD
unset pw
: "${SOVRA_DB_HOST:?}" "${SOVRA_DB_PORT:?}"
base=/etc/temporal/schema/postgresql/v12
for pair in temporal:temporal temporal_visibility:visibility; do
	db=${pair%%:*}
	dir=${pair#*:}
	tool="temporal-sql-tool --plugin postgres12 --ep $SOVRA_DB_HOST -p $SOVRA_DB_PORT -u temporal --db $db --tls --tls-ca-file /etc/sovra/provided-ca/ca.crt"
	if $tool setup-schema -v 0.0 > /tmp/setup.log 2>&1; then
		echo "$db: schema version table created"
	elif grep -qi "already exists" /tmp/setup.log; then
		echo "$db: schema version table already present"
	else
		# temporal-sql-tool is not given the password on its command line and does not print it.
		cat /tmp/setup.log >&2
		exit 1
	fi
	$tool update-schema -d "$base/$dir/versioned"
	echo "$db: schema up to date"
done
