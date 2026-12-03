#!/bin/bash
# FTF-R008-P2a2b -- start an Argilla process (the server or its background worker), the chart form
# of infra/internal/argilla/start.sh, every credential read from Secret files under /run/secrets:
#   * its own PostgreSQL role and database on the provided store (SOVRA_DB_HOST / SOVRA_DB_PORT),
#     verify-full against the provided CA (PGSSLMODE / PGSSLROOTCERT, read by asyncpg);
#   * its own Redis user over TLS (rediss://, the certificate and the name `redis` verified);
#   * its own OpenSearch user over TLS verified against the placement CA;
#   * the server answers HTTPS only, at the pod (uvicorn with the chart's certificate for `argilla`).
# Nothing comes from the chart's values or this repository. Usage: start.sh server | worker
set -euo pipefail
secret() {
	local value
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
q() { python -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }
setting() {
	local value="${!1-}"
	[ -n "$value" ] || { echo "setting $1 is not set" >&2; exit 1; }
	printf '%s' "$value"
}
CA=/etc/sovra/placement-ca/ca.crt
[ "$(setting PGSSLMODE)" = verify-full ] || { echo "PGSSLMODE must be verify-full" >&2; exit 1; }
setting PGSSLROOTCERT > /dev/null
db="$(setting SOVRA_DB_HOST):$(setting SOVRA_DB_PORT)"

ARGILLA_DATABASE_URL="postgresql://argilla:$(q "$(secret sovra_db_argilla)")@${db}/argilla"
ARGILLA_REDIS_URL="rediss://argilla:$(q "$(secret sovra_redis_argilla)")@redis:6379/0?ssl_ca_certs=$(q "$CA")&ssl_cert_reqs=required&ssl_check_hostname=true"
ARGILLA_ELASTICSEARCH="https://argilla:$(q "$(secret sovra_opensearch_argilla)")@opensearch:9200"
ARGILLA_AUTH_SECRET_KEY="$(secret sovra_argilla_auth_secret_key)"
export ARGILLA_DATABASE_URL ARGILLA_REDIS_URL ARGILLA_ELASTICSEARCH ARGILLA_AUTH_SECRET_KEY
export ARGILLA_ELASTICSEARCH_SSL_VERIFY=true ARGILLA_ELASTICSEARCH_CA_PATH="$CA"
export ARGILLA_SEARCH_ENGINE=opensearch ARGILLA_ENABLE_TELEMETRY=0 HF_HUB_DISABLE_TELEMETRY=1

case "${1:-}" in
server)
	# The owner user is created here, not by the upstream start script: that script prints the new
	# user's API key to the log. Every output of the create step is discarded; an existing owner
	# is not an error (idempotent restart), any other failure stops the start with a fixed message.
	python -m argilla_server database migrate
	if ! python -m argilla_server database users create \
		--first-name sovra-owner --username sovra-owner --role owner --workspace sovra-default \
		--password "$(secret sovra_argilla_owner_password)" \
		--api-key "$(secret sovra_argilla_owner_api_key)" > /dev/null 2> /tmp/owner-create.err; then
		if ! grep -qi "already exists" /tmp/owner-create.err; then
			: > /tmp/owner-create.err
			echo "argilla owner user could not be created" >&2
			exit 1
		fi
	fi
	: > /tmp/owner-create.err
	unset USERNAME PASSWORD API_KEY
	# HTTPS only: uvicorn reads its settings from UVICORN_* (the upstream script adds --host only).
	export UVICORN_PORT=6900 UVICORN_SSL_CERTFILE=/etc/sovra/tls/tls.crt UVICORN_SSL_KEYFILE=/etc/sovra/tls/tls.key
	exec /bin/bash /home/argilla/start_argilla_server.sh
	;;
worker)
	exec python -m argilla_server worker --num-workers 1
	;;
*)
	echo "usage: start.sh server|worker" >&2
	exit 2
	;;
esac
