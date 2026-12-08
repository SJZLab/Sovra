#!/bin/sh
# FTF-R008-P2a2b -- OpenSearch for Argilla's search only (Section 79.1), the chart form of
# infra/internal/opensearch/start.sh, with its security plugin ON and no demo configuration:
#   * TLS on the HTTP and transport layers from the chart's certificate for `opensearch`
#     (mounted at config/sovra-tls, its CA at config/sovra-ca); the CA key is never here;
#   * HTTP basic authentication only, no anonymous access;
#   * two internal users from Secret files: `admin` (all_access, for the operator) and `argilla`
#     (only its own `rg.*` indices and the cluster calls Argilla makes).
# Usage: start.sh config | health | (no argument: start the node).
#   config -- the init container: copy the image's own config directory into the writable volume
#             mounted at /sovra-config (the root filesystem is read-only).
#   health -- the readiness probe, as the argilla user over TLS on the pod's own loopback, the
#             certificate verified for the name `opensearch`.
set -eu
C=/usr/share/opensearch/config
S=$C/opensearch-security
case "${1:-}" in
config)
	cp -R "$C/." /sovra-config/
	exit 0
	;;
health)
	# The credential reaches curl on stdin, never on its command line.
	printf 'user = "argilla:%s"\n' "$(cat /run/secrets/sovra_opensearch_argilla)" |
		curl -sf -K - --cacert "$C/sovra-ca/ca.crt" --resolve opensearch:9200:127.0.0.1 \
			https://opensearch:9200/_cluster/health >/dev/null
	exit $?
	;;
"") ;;
*)
	echo "usage: start.sh [config|health]" >&2
	exit 2
	;;
esac
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
umask 077
# The password reaches hash.sh in its environment (-env), never on its command line.
hash() { SOVRA_HASH_INPUT="$1" /usr/share/opensearch/plugins/opensearch-security/tools/hash.sh -env SOVRA_HASH_INPUT 2>/dev/null | tail -n 1; }
admin_pw=$(secret sovra_opensearch_admin)
argilla_pw=$(secret sovra_opensearch_argilla)
admin_hash=$(hash "$admin_pw")
argilla_hash=$(hash "$argilla_pw")
unset admin_pw argilla_pw

cat > "$C/opensearch.yml" <<YML
cluster.name: sovra-argilla-search
network.host: 0.0.0.0
discovery.type: single-node
plugins.security.ssl.transport.pemcert_filepath: sovra-tls/tls.crt
plugins.security.ssl.transport.pemkey_filepath: sovra-tls/tls.key
plugins.security.ssl.transport.pemtrustedcas_filepath: sovra-ca/ca.crt
plugins.security.ssl.transport.enforce_hostname_verification: true
plugins.security.ssl.http.enabled: true
plugins.security.ssl.http.pemcert_filepath: sovra-tls/tls.crt
plugins.security.ssl.http.pemkey_filepath: sovra-tls/tls.key
plugins.security.ssl.http.pemtrustedcas_filepath: sovra-ca/ca.crt
plugins.security.allow_default_init_securityindex: true
plugins.security.authcz.admin_dn: ["CN=sovra-security-admin-never-issued"]
plugins.security.nodes_dn: ["CN=opensearch"]
plugins.security.restapi.roles_enabled: ["all_access"]
plugins.security.audit.type: internal_opensearch
YML

cat > "$S/config.yml" <<'YML'
_meta: {type: config, config_version: 2}
config:
  dynamic:
    http:
      anonymous_auth_enabled: false
    authc:
      basic_internal_auth_domain:
        http_enabled: true
        transport_enabled: true
        order: 0
        http_authenticator: {type: basic, challenge: true}
        authentication_backend: {type: intern}
YML
cat > "$S/internal_users.yml" <<YML
_meta: {type: internalusers, config_version: 2}
admin:
  hash: "${admin_hash}"
  reserved: true
  backend_roles: [admin]
argilla:
  hash: "${argilla_hash}"
  reserved: true
YML
cat > "$S/roles.yml" <<'YML'
_meta: {type: roles, config_version: 2}
sovra_argilla:
  reserved: true
  cluster_permissions: [cluster_monitor, cluster_composite_ops, "indices:data/read/scroll*"]
  index_permissions:
    - index_patterns: ["rg.*"]
      allowed_actions: [indices_all]
YML
cat > "$S/roles_mapping.yml" <<'YML'
_meta: {type: rolesmapping, config_version: 2}
all_access:
  reserved: true
  users: [admin]
sovra_argilla:
  reserved: true
  users: [argilla]
YML
unset admin_hash argilla_hash
exec /usr/share/opensearch/opensearch-docker-entrypoint.sh opensearch
