#!/bin/sh
# FTF-0809-P3 -- the orphan sweeper, an independent periodic process (Section 70.3): FTF-0809's
# `device-lease sweep` over the organizations in SOVRA_SWEEP_ORGANIZATIONS, one pass every
# SOVRA_SWEEP_EVERY_SECONDS (default 60). It connects to Postgres as `sovra_worker` only (FTF-R008-P3c) (tenant scope
# by row-level security per organization); it holds no device and no other credential. After each
# pass it writes the time and status to SOVRA_SWEEP_LIVENESS_FILE, which the healthcheck reads; a
# pass that overruns five intervals ends the process, so the restart policy starts a new one.
set -eu
secret() {
	value=$(cat "/run/secrets/$1")
	if [ -z "$value" ]; then
		echo "secret $1 is empty" >&2
		exit 1
	fi
	printf '%s' "$value"
}
PGPASSWORD=$(secret sovra_db_sovra_worker)
export PGPASSWORD
cd /srv/sovra
exec python -m workers.training device-lease sweep --passes 100000 \
	--every "${SOVRA_SWEEP_EVERY_SECONDS:-60}"
