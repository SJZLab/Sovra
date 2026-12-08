#!/bin/sh
# FTF-R008 -- OpenSearch for Argilla's search only (Section 79.1), with its security plugin ON:
#   * TLS on the transport and HTTP layers, from a CA and node certificate made here on first start
#     with the JDK's keytool (no demo certificate, no demo user: DISABLE_INSTALL_DEMO_CONFIG);
#   * HTTP basic authentication only, no anonymous access;
#   * two internal users from Docker secrets: `admin` (all_access, for the operator) and `argilla`
#     (only its own `rg.*` indices and the cluster calls Argilla makes).
# The CA's private key exists only in this container's /tmp while the node certificate is signed;
# it is never written to a volume. Argilla mounts only the sovra-ca volume, which holds ca.pem.
# The security index is initialised from these files on the first start only.
set -eu
C=/usr/share/opensearch/config
S=$C/opensearch-security
T=$C/sovra-tls
# `health`: the compose health check, as the argilla user over TLS (the secret is read here,
# never written into the compose file; FTF-0803 refuses a shell substitution in a service).
if [ "${1:-}" = health ]; then
	# The credential reaches curl on stdin (printf is a shell builtin), never on its command line,
	# so the process list and `docker inspect` of the health check never show it.
	printf 'user = "argilla:%s"\n' "$(cat /run/secrets/sovra_opensearch_argilla)" |
		curl -sf -K - --cacert "$T/ca.pem" https://opensearch:9200/_cluster/health >/dev/null
	exit $?
fi
# Only the CA certificate is shared (Argilla runs as the same uid as this node).
CA=$C/sovra-ca
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
umask 077
if [ ! -s "$T/node.p12" ]; then
	head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$T/.storepass"
	KS=$(cat "$T/.storepass")
	# keytool reads the store password from its environment (-storepass:env), never its arguments.
	export KS
	keytool -genkeypair -alias ca -keyalg RSA -keysize 3072 -dname "CN=sovra-opensearch-ca" \
		-ext bc:c -ext KU:c=keyCertSign,cRLSign -validity 825 -keystore /tmp/ca.p12 -storetype PKCS12 -storepass:env KS
	keytool -exportcert -rfc -alias ca -keystore /tmp/ca.p12 -storepass:env KS > "$T/ca.pem"
	keytool -genkeypair -alias node -keyalg RSA -keysize 3072 -dname "CN=opensearch" \
		-validity 825 -keystore "$T/node.p12" -storetype PKCS12 -storepass:env KS
	keytool -certreq -alias node -keystore "$T/node.p12" -storepass:env KS \
		| keytool -gencert -alias ca -keystore /tmp/ca.p12 -storepass:env KS -rfc -validity 825 \
			-ext SAN=dns:opensearch,dns:localhost,ip:127.0.0.1 \
			-ext KU=digitalSignature,keyEncipherment -ext EKU=serverAuth,clientAuth > /tmp/node.pem
	keytool -importcert -noprompt -alias ca -file "$T/ca.pem" -keystore "$T/node.p12" -storepass:env KS
	keytool -importcert -noprompt -alias node -file /tmp/node.pem -keystore "$T/node.p12" -storepass:env KS
	keytool -importcert -noprompt -alias ca -file "$T/ca.pem" -keystore "$T/trust.p12" \
		-storetype PKCS12 -storepass:env KS
	# The CA key is needed only to sign the node certificate above; delete it now.
	rm -f /tmp/ca.p12 /tmp/node.pem
	chmod 644 "$T/ca.pem"
	cp "$T/ca.pem" "$CA/ca.pem"
	chmod 644 "$CA/ca.pem"
fi
KS=$(cat "$T/.storepass")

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
plugins.security.ssl.transport.keystore_type: PKCS12
plugins.security.ssl.transport.keystore_filepath: sovra-tls/node.p12
plugins.security.ssl.transport.keystore_password: "${KS}"
plugins.security.ssl.transport.truststore_type: PKCS12
plugins.security.ssl.transport.truststore_filepath: sovra-tls/trust.p12
plugins.security.ssl.transport.truststore_password: "${KS}"
plugins.security.ssl.transport.enforce_hostname_verification: true
plugins.security.ssl.http.enabled: true
plugins.security.ssl.http.keystore_type: PKCS12
plugins.security.ssl.http.keystore_filepath: sovra-tls/node.p12
plugins.security.ssl.http.keystore_password: "${KS}"
plugins.security.ssl.http.truststore_type: PKCS12
plugins.security.ssl.http.truststore_filepath: sovra-tls/trust.p12
plugins.security.ssl.http.truststore_password: "${KS}"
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
