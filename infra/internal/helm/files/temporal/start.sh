#!/bin/sh
# FTF-R008-P2a2b -- start the self-hosted Temporal server (the pinned production `server` image,
# never auto-setup), the chart form of infra/internal/temporal/start.sh:
#   * its own role and databases on the provided PostgreSQL, over TLS with the server's certificate
#     and name verified against the provided CA;
#   * mutual TLS on the frontend, which accepts only a client certificate from Temporal's client
#     CA (it issued the Factory API's client certificate and nothing else); Temporal's own
#     services (and its internal frontend, which its system worker uses) speak mutual TLS under
#     Temporal's CA (/etc/sovra/temporal-tls), which issued only this server's certificate;
#   * authorization on the frontend (FTF-R008-P2b, Control-plane ruling D2(a)): Temporal's
#     built-in authorizer and JWT claim mapper, the signing keys from OpenBao's identity token
#     issuer (SOVRA_TEMPORAL_JWKS_URL); a call without a valid token naming its namespace and role
#     in `permissions` is refused. Until the keys are first fetched (OpenBao initialised,
#     unsealed, and the operator's OIDC key created) every call is refused; the keys are then
#     cached and refreshed each minute (a refresh against a sealed OpenBao empties them: README);
#   * the history shard count from the chart (temporal.numHistoryShards), fixed at first start.
# Usage: start.sh | start.sh config | start.sh health
#   config -- the init container: copy the image's config directory (the template the entrypoint
#             renders) into the writable volume mounted at /sovra-config (the root is read-only);
#   health -- the readiness probe: the cluster answers SERVING over mTLS on the internal frontend.
set -eu
# FTF-H027-F5 (Control-plane ruling 2026-12-18): no Temporal archival ships. The pinned image's
# config template turns cluster archival (history and visibility, a filestore provider) on; only the
# namespace defaults are off, so one namespace API call could archive histories to the container's
# disk. Cluster archival is turned off (the edit below) before the entrypoint renders the
# template. A template that is not the pinned image's, or an edit that does not give the expected
# result, stops the start (fails closed). tests/tasks/test_ftf_h027_f5.py pins this.
TEMPORAL_TEMPLATE_SHA256=80419b23c3f12a0b62c4b00e2b25644015d711e233481c19a140b7ba33846fe3
TEMPORAL_TEMPLATE_DISABLED_SHA256=717887c36e7b618f171f045da6b0d46193fae8b338dc9e1c01a375f0cbcdb3ac
# Temporal accepts a disabled archival config only with enableRead false, no provider, and no
# namespace-default URI (its own validator refuses anything else at start), so the edit is exactly:
# both cluster states disabled, both enableRead false, the two filestore provider blocks and the two
# namespace-default URIs removed. Nothing outside the archival and namespaceDefaults blocks changes.
TEMPORAL_ARCHIVAL_OFF='/^archival:$/,/^namespaceDefaults:$/ {
s/^    state: "enabled"$/    state: "disabled"/
s/^    enableRead: true$/    enableRead: false/
/^    provider:$/d
/^      filestore:$/d
/^        fileMode: "0666"$/d
/^        dirMode: "0766"$/d
 }
/^namespaceDefaults:$/,/^$/ {
/^      URI: "file:\/\/\/tmp\/temporal_archival\/development"$/d
/^      URI: "file:\/\/\/tmp\/temporal_vis_archival\/development"$/d
 }'
disable_archival() {
	t="$1/config_template.yaml"
	printf '%s  %s\n' "$TEMPORAL_TEMPLATE_SHA256" "$t" | sha256sum -c -s - || {
		echo "temporal: $t is not the pinned image's template; refusing to start with archival unknown" >&2
		exit 1
	}
	sed "$TEMPORAL_ARCHIVAL_OFF" "$t" >"$t.sovra"
	printf '%s  %s\n' "$TEMPORAL_TEMPLATE_DISABLED_SHA256" "$t.sovra" | sha256sum -c -s - || {
		rm -f "$t.sovra"
		echo "temporal: cluster archival could not be disabled in $t; refusing to start" >&2
		exit 1
	}
	mv -f "$t.sovra" "$t"
}
T=/etc/sovra/temporal-tls
if [ "${1:-}" = config ]; then
	cp -R /etc/temporal/config/. /sovra-config/
	disable_archival /sovra-config
	exit 0
fi
if [ "${1:-}" = health ]; then
	temporal operator cluster health --address 127.0.0.1:7236 --tls-ca-path $T/ca.crt \
		--tls-cert-path $T/tls.crt --tls-key-path $T/tls.key --tls-server-name temporal | grep -q SERVING
	exit $?
fi
POSTGRES_PWD=$(cat /run/secrets/sovra_db_temporal)
[ -n "$POSTGRES_PWD" ] || { echo "secret sovra_db_temporal is empty" >&2; exit 1; }
: "${SOVRA_DB_HOST:?}" "${SOVRA_DB_PORT:?}" "${NUM_HISTORY_SHARDS:?}" "${SOVRA_TEMPORAL_JWKS_URL:?}"
case "$SOVRA_TEMPORAL_JWKS_URL" in https://*) ;; *) echo "SOVRA_TEMPORAL_JWKS_URL must be https" >&2; exit 1 ;; esac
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
export TEMPORAL_TLS_CLIENT1_CA_CERT=$T/client-ca.crt TEMPORAL_TLS_CLIENT2_CA_CERT=$T/client-ca.crt
# The system worker reaches the internal frontend (no user token, mutual TLS under Temporal's CA).
export USE_INTERNAL_FRONTEND=true SERVICES=frontend:internal-frontend:history:matching:worker
export TEMPORAL_AUTH_AUTHORIZER=default TEMPORAL_AUTH_CLAIM_MAPPER=default
export TEMPORAL_JWT_KEY_SOURCE1="$SOVRA_TEMPORAL_JWKS_URL" TEMPORAL_JWT_PERMISSIONS_CLAIM=permissions
# The issuer's keys are refetched every minute. A refresh against a sealed OpenBao replaces them
# with an empty set (its 503 error body reads as no keys), so every call is refused until the
# next refresh after the unseal (README, "Limits"; L15).
export TEMPORAL_JWT_KEY_REFRESH=1m
export TEMPORAL_TLS_INTERNODE_SERVER_NAME=temporal TEMPORAL_TLS_FRONTEND_SERVER_NAME=temporal
export TEMPORAL_CLI_TLS_CA=$T/ca.crt TEMPORAL_CLI_TLS_CERT=$T/tls.crt TEMPORAL_CLI_TLS_KEY=$T/tls.key
export TEMPORAL_CLI_TLS_SERVER_NAME=temporal
exec /etc/temporal/entrypoint.sh
