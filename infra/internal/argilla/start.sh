#!/bin/bash
# FTF-R008 -- start an Argilla process (the server or its background worker) with every credential
# read from Docker secrets: its own Postgres role and database, its own Redis user, its own
# OpenSearch user over TLS verified against the search node's CA. Nothing comes from the compose
# file or this repository. Usage: start.sh server | worker
set -euo pipefail
secret() {
	local value
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
q() { python -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }

ARGILLA_DATABASE_URL="postgresql://argilla:$(q "$(secret sovra_db_argilla)")@postgres:5432/argilla"
ARGILLA_REDIS_URL="redis://argilla:$(q "$(secret sovra_redis_argilla)")@redis:6379/0"
ARGILLA_ELASTICSEARCH="https://argilla:$(q "$(secret sovra_opensearch_argilla)")@opensearch:9200"
ARGILLA_AUTH_SECRET_KEY="$(secret sovra_argilla_auth_secret_key)"
export ARGILLA_DATABASE_URL ARGILLA_REDIS_URL ARGILLA_ELASTICSEARCH ARGILLA_AUTH_SECRET_KEY
export ARGILLA_ELASTICSEARCH_SSL_VERIFY=true
export ARGILLA_ELASTICSEARCH_CA_PATH=/etc/sovra/opensearch-ca/ca.pem
export ARGILLA_SEARCH_ENGINE=opensearch ARGILLA_ENABLE_TELEMETRY=0 HF_HUB_DISABLE_TELEMETRY=1

case "${1:-}" in
server)
	export USERNAME=sovra-owner WORKSPACE=sovra-default
	PASSWORD="$(secret sovra_argilla_owner_password)"
	API_KEY="$(secret sovra_argilla_owner_api_key)"
	export PASSWORD API_KEY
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
