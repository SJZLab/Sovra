#!/bin/sh
# FTF-R008 -- start the self-hosted Temporal server (the pinned production `server` image, never
# auto-setup) against its own Postgres role and databases, with mutual TLS on the frontend: a
# client without a certificate signed by the deployment's Temporal CA is refused. The database
# password comes from a Docker secret.
set -eu
POSTGRES_PWD=$(cat /run/secrets/sovra_db_temporal)
[ -n "$POSTGRES_PWD" ] || { echo "secret sovra_db_temporal is empty" >&2; exit 1; }
export POSTGRES_PWD
export DB=postgres12 DB_PORT=5432 POSTGRES_SEEDS=postgres POSTGRES_USER=temporal
export DBNAME=temporal VISIBILITY_DBNAME=temporal_visibility
export BIND_ON_IP=0.0.0.0
TEMPORAL_BROADCAST_ADDRESS=$(hostname -i | awk '{print $1}')
export TEMPORAL_BROADCAST_ADDRESS
export TEMPORAL_ADDRESS=temporal:7233
T=/etc/sovra/temporal-tls
export TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true
export TEMPORAL_TLS_SERVER_CA_CERT=$T/ca.pem TEMPORAL_TLS_SERVER_CERT=$T/server.pem TEMPORAL_TLS_SERVER_KEY=$T/server.key
export TEMPORAL_TLS_FRONTEND_CERT=$T/server.pem TEMPORAL_TLS_FRONTEND_KEY=$T/server.key
export TEMPORAL_TLS_CLIENT1_CA_CERT=$T/ca.pem TEMPORAL_TLS_CLIENT2_CA_CERT=$T/ca.pem
export TEMPORAL_TLS_INTERNODE_SERVER_NAME=temporal TEMPORAL_TLS_FRONTEND_SERVER_NAME=temporal
# The server's own CLI defaults (used by its internal health tooling) also present a certificate.
export TEMPORAL_CLI_TLS_CA=$T/ca.pem TEMPORAL_CLI_TLS_CERT=$T/server.pem TEMPORAL_CLI_TLS_KEY=$T/server.key
export TEMPORAL_CLI_TLS_SERVER_NAME=temporal
exec /etc/temporal/entrypoint.sh
