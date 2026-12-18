#!/bin/sh
# FTF-R008 -- start the self-hosted Temporal server (the pinned production `server` image, never
# auto-setup) against its own Postgres role and databases, with mutual TLS on the frontend: a
# client without a certificate signed by the deployment's Temporal CA is refused. The database
# password comes from a Docker secret.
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
disable_archival /etc/temporal/config
exec /etc/temporal/entrypoint.sh
