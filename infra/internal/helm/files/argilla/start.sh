#!/bin/bash
# FTF-R008-P2a2b -- start an Argilla process (the server or its background worker), the chart form
# of infra/internal/argilla/start.sh, every credential read from Secret files under /run/secrets:
#   * its own PostgreSQL role and database on the provided store (SOVRA_DB_HOST / SOVRA_DB_PORT),
#     verify-full against the provided CA (PGSSLMODE / PGSSLROOTCERT, read by asyncpg);
#   * its own Redis user over TLS (rediss://, the certificate and the name `redis` verified);
#   * its own OpenSearch user over TLS verified against OpenSearch's own CA only (FTF-R008-P2b);
#   * the server answers HTTPS only, at the pod (uvicorn with the chart's certificate for `argilla`).
# Nothing comes from the chart's values or this repository. Usage: start.sh server | worker
set -euo pipefail
secret() {
	local value
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
# URL-encode a value read from the environment, never from a command line (visible to every process
# in the container through /proc/<pid>/cmdline).
q() { SOVRA_Q_VALUE="$1" python -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["SOVRA_Q_VALUE"], safe=""))'; }
setting() {
	local value="${!1-}"
	[ -n "$value" ] || { echo "setting $1 is not set" >&2; exit 1; }
	printf '%s' "$value"
}
CA=/etc/sovra/placement-ca/ca.crt
OS_CA=/etc/sovra/opensearch-ca/ca.crt
[ "$(setting PGSSLMODE)" = verify-full ] || { echo "PGSSLMODE must be verify-full" >&2; exit 1; }
setting PGSSLROOTCERT > /dev/null
db="$(setting SOVRA_DB_HOST):$(setting SOVRA_DB_PORT)"

db_pw=$(secret sovra_db_argilla)
redis_pw=$(secret sovra_redis_argilla)
search_pw=$(secret sovra_opensearch_argilla)
ARGILLA_DATABASE_URL="postgresql://argilla:$(q "$db_pw")@${db}/argilla"
ARGILLA_REDIS_URL="rediss://argilla:$(q "$redis_pw")@redis:6379/0?ssl_ca_certs=$(q "$CA")&ssl_cert_reqs=required&ssl_check_hostname=true"
ARGILLA_ELASTICSEARCH="https://argilla:$(q "$search_pw")@opensearch:9200"
unset db_pw redis_pw search_pw
ARGILLA_AUTH_SECRET_KEY="$(secret sovra_argilla_auth_secret_key)"
export ARGILLA_DATABASE_URL ARGILLA_REDIS_URL ARGILLA_ELASTICSEARCH ARGILLA_AUTH_SECRET_KEY
export ARGILLA_ELASTICSEARCH_SSL_VERIFY=true ARGILLA_ELASTICSEARCH_CA_PATH="$OS_CA"
export ARGILLA_SEARCH_ENGINE=opensearch ARGILLA_ENABLE_TELEMETRY=0 HF_HUB_DISABLE_TELEMETRY=1

# FTF-R008-P2c-MA: Argilla 2.8.0 serves from one uvicorn process and calls Redis synchronously
# inside its async handlers, so a Redis call with no bound blocks every request (the review
# queue's too), and a pooled connection to a Redis pod that is gone hangs until TCP gives up.
# redis-py's own URL options bound it: the server's commands and connects (5 s each) and a PING
# before reusing a connection idle for 10 s. The worker gets the connect bound and the health
# check only: rq sets its own socket timeout above its blocking dequeue (a 5 s one stops it).
case "${1:-}" in
server)
	ARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"
	# The owner user is created here, not by the upstream start script: that script prints the new
	# user's API key to the log. Every output of the create step is discarded; an existing owner
	# is not an error (idempotent restart), any other failure stops the start with a fixed message.
	python -m argilla_server database migrate
	# argilla_server's own user creation, called in-process: the password and API key are read from
	# their Secret files here, never passed on a command line (FTF-R008-P2a2b-F1). It skips an
	# existing owner (an idempotent restart). Its output names the key, so all of it is discarded;
	# any failure stops the start with a fixed message.
	if ! python - > /dev/null 2>&1 <<'PY'
import asyncio
from argilla_server.cli.database.users.create import _create
from argilla_server.models import UserRole
def read(name):
    # As the shell's $(cat) does: a trailing newline is not part of the value.
    value = open("/run/secrets/" + name).read().rstrip("\n")
    if not value:
        raise SystemExit(1)
    return value
asyncio.run(_create(
    first_name="sovra-owner", username="sovra-owner", role=UserRole.owner,
    password=read("sovra_argilla_owner_password"), api_key=read("sovra_argilla_owner_api_key"),
    workspace=["sovra-default"],
))
PY
	then
		echo "argilla owner user could not be created" >&2
		exit 1
	fi
	unset USERNAME PASSWORD API_KEY
	# HTTPS only: uvicorn reads its settings from UVICORN_* (the upstream script adds --host only).
	export UVICORN_PORT=6900 UVICORN_SSL_CERTFILE=/etc/sovra/tls/tls.crt UVICORN_SSL_KEYFILE=/etc/sovra/tls/tls.key
	exec /bin/bash /home/argilla/start_argilla_server.sh
	;;
worker)
	ARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&health_check_interval=10"
	exec python -m argilla_server worker --num-workers 1
	;;
*)
	echo "usage: start.sh server|worker" >&2
	exit 2
	;;
esac
