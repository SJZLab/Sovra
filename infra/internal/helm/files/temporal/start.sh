#!/bin/sh
# FTF-R008-P2a2b -- start the self-hosted Temporal server (the pinned production `server` image,
# never auto-setup), the chart form of infra/internal/temporal/start.sh:
#   * its own role and databases on the provided PostgreSQL, over TLS with the server's certificate
#     and name verified against the provided CA;
#   * mutual TLS on the frontend and between its own services, under Temporal's own CA
#     (/etc/sovra/temporal-tls): that CA issued this server's certificate and the Factory API's
#     client certificate and nothing else, so a client without one of those is refused;
#   * the history shard count from the chart (temporal.numHistoryShards), fixed at first start.
# Usage: start.sh | start.sh config | start.sh health
#   config -- the init container: copy the image's config directory (the template the entrypoint
#             renders) into the writable volume mounted at /sovra-config (the root is read-only);
#   health -- the readiness probe: the cluster answers SERVING over mTLS.
set -eu
T=/etc/sovra/temporal-tls
if [ "${1:-}" = config ]; then
	cp -R /etc/temporal/config/. /sovra-config/
	exit 0
fi
if [ "${1:-}" = health ]; then
	temporal operator cluster health --address 127.0.0.1:7233 --tls-ca-path $T/ca.crt \
		--tls-cert-path $T/tls.crt --tls-key-path $T/tls.key --tls-server-name temporal | grep -q SERVING
	exit $?
fi
POSTGRES_PWD=$(cat /run/secrets/sovra_db_temporal)
[ -n "$POSTGRES_PWD" ] || { echo "secret sovra_db_temporal is empty" >&2; exit 1; }
: "${SOVRA_DB_HOST:?}" "${SOVRA_DB_PORT:?}" "${NUM_HISTORY_SHARDS:?}"
export POSTGRES_PWD
export DB=postgres12 DB_PORT="$SOVRA_DB_PORT" POSTGRES_SEEDS="$SOVRA_DB_HOST" POSTGRES_USER=temporal
export DBNAME=temporal VISIBILITY_DBNAME=temporal_visibility
export SQL_TLS_ENABLED=true SQL_CA=/etc/sovra/provided-ca/ca.crt SQL_HOST_VERIFICATION=true SQL_HOST_NAME="$SOVRA_DB_HOST"
# One node: its own services (frontend, history, matching, worker) reach each other on the pod's
# loopback, so no internode traffic leaves the pod and only the frontend (7233) is a Service port.
export BIND_ON_IP=0.0.0.0 TEMPORAL_BROADCAST_ADDRESS=127.0.0.1
export TEMPORAL_ADDRESS=127.0.0.1:7233
export TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true
export TEMPORAL_TLS_SERVER_CA_CERT=$T/ca.crt TEMPORAL_TLS_SERVER_CERT=$T/tls.crt TEMPORAL_TLS_SERVER_KEY=$T/tls.key
export TEMPORAL_TLS_FRONTEND_CERT=$T/tls.crt TEMPORAL_TLS_FRONTEND_KEY=$T/tls.key
export TEMPORAL_TLS_CLIENT1_CA_CERT=$T/ca.crt TEMPORAL_TLS_CLIENT2_CA_CERT=$T/ca.crt
export TEMPORAL_TLS_INTERNODE_SERVER_NAME=temporal TEMPORAL_TLS_FRONTEND_SERVER_NAME=temporal
export TEMPORAL_CLI_TLS_CA=$T/ca.crt TEMPORAL_CLI_TLS_CERT=$T/tls.crt TEMPORAL_CLI_TLS_KEY=$T/tls.key
export TEMPORAL_CLI_TLS_SERVER_NAME=temporal
exec /etc/temporal/entrypoint.sh
