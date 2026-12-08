#!/bin/sh
# FTF-R008 -- one-shot: create or upgrade the Temporal default and visibility schemas with the pinned
# admin-tools (Control-plane ruling GAP B: schema setup is an explicit step, never the
# development-only auto-setup image). Connects as the `temporal` role, which owns exactly these two
# databases; the password comes from a Docker secret. Idempotent: an existing schema is upgraded.
set -eu
pw=$(cat /run/secrets/sovra_db_temporal)
[ -n "$pw" ] || { echo "secret sovra_db_temporal is empty" >&2; exit 1; }
# The password reaches temporal-sql-tool in its environment (SQL_PASSWORD), never on its command
# line (visible to every process in the container through /proc/<pid>/cmdline).
SQL_PASSWORD=$pw
export SQL_PASSWORD
unset pw
base=/etc/temporal/schema/postgresql/v12
for pair in temporal:temporal temporal_visibility:visibility; do
	db=${pair%%:*}
	dir=${pair#*:}
	tool="temporal-sql-tool --plugin postgres12 --ep postgres -p 5432 -u temporal --db $db"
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
