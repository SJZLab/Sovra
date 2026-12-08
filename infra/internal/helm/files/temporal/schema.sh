#!/bin/sh
# FTF-R008-P2a2b -- one-shot: create or upgrade the Temporal default and visibility schemas with the
# pinned admin-tools (Control-plane ruling GAP B: schema setup is an explicit step, never the
# development-only auto-setup image), the chart form of infra/internal/temporal/schema.sh. Connects
# as the `temporal` role (it owns exactly these two databases) to the provided PostgreSQL over TLS,
# the server's certificate and name verified against the provided CA. Idempotent.
# Usage: schema.sh            -- the temporal-schema Job: create or upgrade both schemas.
#        schema.sh wait       -- the Temporal server's init container (FTF-R008-P2b): exit 0 only
#                                once both databases record the newest schema version this image
#                                ships (the server's own version); fail visibly after a bounded
#                                wait (SOVRA_SCHEMA_WAIT_SECONDS, default 600), so the server never
#                                starts on a missing or old schema.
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
if [ "${1:-}" = wait ]; then
	# psql reads the password from its environment (PGPASSWORD), never its command line.
	PGPASSWORD=$SQL_PASSWORD
	export PGPASSWORD
	unset SQL_PASSWORD
	limit=${SOVRA_SCHEMA_WAIT_SECONDS:-600}
	start=$(date +%s)
	for pair in temporal:temporal temporal_visibility:visibility; do
		db=${pair%%:*}
		dir=${pair#*:}
		want=$(ls "$base/$dir/versioned" | sed 's/^v//' | sort -t. -k1,1n -k2,2n | tail -n 1)
		[ -n "$want" ] || { echo "$db: no schema versions in this image" >&2; exit 1; }
		conn="host=$SOVRA_DB_HOST port=$SOVRA_DB_PORT user=temporal dbname=$db sslmode=verify-full sslrootcert=/etc/sovra/provided-ca/ca.crt connect_timeout=5"
		while :; do
			have=$(psql "$conn" -tAc "SELECT curr_version FROM schema_version WHERE version_partition = 0 AND db_name = '$db'" 2>/tmp/wait.log || true)
			if [ "$have" = "$want" ]; then
				echo "$db: schema version $have present"
				break
			fi
			if [ $(($(date +%s) - start)) -ge "$limit" ]; then
				echo "$db: schema version ${have:-none} after ${limit}s, the server needs $want (is the temporal-schema Job failing?)" >&2
				cat /tmp/wait.log >&2
				exit 1
			fi
			sleep 5
		done
	done
	exit 0
fi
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
